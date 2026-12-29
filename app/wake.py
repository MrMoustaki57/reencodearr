"""PC reveille a la demande (hub 1.43.0) : service de reveil partage (niaflyx-reveil sur le TrueNAS).

Un PC GPU partage entre plusieurs programmes dort quand personne n'en a besoin. Un service unique decide : chaque
programme lui dit « j'ai besoin du PC » (POST /besoin) puis « j'ai fini » (POST /fini) ; le PC ne s'endort que
quand plus personne n'en a besoin. Le hub ne l'endort jamais lui-meme et n'envoie pas de Wake-on-LAN : c'est le
travail du service.

C'est le hub qui demande, pas l'agent : un PC endormi ne peut rien demander. Les hosts concernes ont la case
« PC gere par le service de reveil » (politique 'wake') ; la case « Reveiller ce PC quand il y a du travail »
(politique 'wake_auto', hub 1.49.0) dit si la file peut l'allumer. Chaque tour (30 s) :
  - besoin si un de ces hosts a un fichier en cours (reserve, encodage ou envoi : les transferts seuls
    n'empechent pas la veille, d'ou le besoin tenu jusqu'a la fin du dernier envoi), ou si la file a un fichier
    qu'il pourrait prendre (file non en pause, host actif avec un GPU coche, dans sa plage horaire, taille
    acceptee) ;
  - besoin : POST /besoin tout de suite, puis renouvele toutes les RENEW_S (il expire seul apres DUREE_S) ;
  - plus de besoin : POST /fini, une fois ;
  - GET /api/status : etat du PC (allume, veille, reveil, echec), affiche dans l'onglet Hosts ; un PC en veille
    n'est pas « hors ligne » pour les alertes, ni pendant GRACE_S apres son reveil (reveil de verification toutes
    les 2 h, reveil demande par un autre programme) : l'agent met un moment a redonner signe de vie.
L'agent reprend seul quand le PC se reveille : il redemande du travail au hub, rien a attendre de ce cote.
"""
import json
import threading
import time
import urllib.request

from . import db, disks, jobs, journal

EVERY = 30
RENEW_S = 5 * 60
DUREE_S = 900
TIMEOUT = 8
ETATS = ('allume', 'veille', 'reveil', 'echec')
SLEEPING = ('veille', 'reveil')
# apres un reveil, l'agent met un moment a redonner signe de vie (reprise du systeme, du conteneur, du reseau) :
# pas d'alerte « hors ligne » pendant ce delai (hub 1.43.1)
GRACE_S = 10 * 60

_LOCK = threading.Lock()
_STATE = {'need': None, 'sent': 0.0, 'why': '', 'etat': None, 'etat_t': 0.0, 'error': '', 'errors': {}, 'checked': 0.0,
          'woke': 0.0}


def conf(s=None):
    w = (s or db.get_settings()).get('wake') or {}
    return (w.get('url') or '').rstrip('/'), (w.get('client') or 'reencodearr')


def is_wake_host(h):
    try:
        return bool(json.loads(h['policy'] or '{}').get('wake'))
    except (ValueError, TypeError, IndexError, KeyError):
        return False


def wake_hosts():
    return [h for h in db.q('SELECT * FROM hosts') if is_wake_host(h)]


def _in_hours(pol, now):
    """Plage horaire de la politique du host (HH:MM-HH:MM, toute la journee le week-end si weekend_all_day)."""
    h = (pol.get('hours') or '').strip()
    if not h:
        return True
    lt = time.localtime(now)
    if lt.tm_wday >= 5 and pol.get('weekend_all_day', True):
        return True
    a, b = h.split('-')
    start, end = int(a[:2]) * 60 + int(a[3:]), int(b[:2]) * 60 + int(b[3:])
    cur = lt.tm_hour * 60 + lt.tm_min
    return start <= cur < end if start < end else (cur >= start or cur < end)


def auto(h):
    """Case « Reveiller ce PC quand il y a du travail » (politique 'wake_auto', cochee par defaut)."""
    try:
        return bool(json.loads(h['policy'] or '{}').get('wake_auto', True))
    except (ValueError, TypeError, IndexError, KeyError):
        return True


def host_need(h, s=None, now=None):
    """(besoin, raison) pour un host : fichier en cours, ou fichier en file qu'il pourrait prendre. Case de reveil
    decochee : seul un fichier deja en cours compte, pour que le PC ne s'endorme pas en plein travail."""
    s = s or db.get_settings()
    now = now or time.time()
    busy = db.one("SELECT COUNT(*) n FROM jobs WHERE host_id=? AND status IN " + jobs.RUNNING_SQL, (h['id'],))['n']
    if busy:
        return True, '%d fichier(s) en cours sur %s' % (busy, h['name'])
    if not auto(h):
        return False, ''
    n = takeable(h, s, now)
    return (True, '%d vidéo(s) en file' % n) if n else (False, '')


def takeable(h, s, now):
    """Nombre de fichiers en file que ce host pourrait prendre maintenant."""
    try:
        pol = json.loads(h['policy'] or '{}')
    except (ValueError, TypeError):
        pol = {}
    trial = bool(s.get('paused') or disks.hold(s, now))      # file retenue : seuls les essais comptent
    if disks.pool_hold(s) or not h['enabled'] or not jobs.STAGING['ok']:
        return 0
    if not json.loads(h['gpus_enabled'] or '[]') or not _in_hours(pol, now):
        return 0
    max_bytes, _ = jobs._limits(h)
    sql = "SELECT COUNT(*) n FROM jobs WHERE status='queued' AND NOT COALESCE(hold_until,0) > ?"
    args = [now]
    if max_bytes:
        sql += ' AND src_size <= ?'
        args.append(max_bytes)
    if trial:
        sql += ' AND trial=1'
    return db.one(sql, args)['n']


def idle_why(h, s=None, now=None):
    """Pourquoi ce host ne recoit aucun fichier en ce moment, pour l'onglet Hosts ; '' si rien ne le retient cote hub."""
    s = s or db.get_settings()
    now = now or time.time()
    if not h['enabled'] or not json.loads(h['gpus_enabled'] or '[]'):
        return ''                       # deja dit par la pastille du host
    if not jobs.STAGING['ok']:
        return "le dossier de travail du hub est injoignable"
    why = disks.pool_hold(s)
    if why:
        return why
    if takeable(h, s, now):
        return ''
    if not db.one("SELECT 1 FROM jobs WHERE status='queued' LIMIT 1"):
        return 'la file est vide'
    if s.get('paused'):
        return 'la file est en pause'
    why = disks.hold(s, now)
    if why:
        return why
    pol = json.loads(h['policy'] or '{}')
    if not _in_hours(pol, now):
        return 'ce host travaille de %s' % pol['hours'].replace('-', ' à ')
    return 'aucun fichier de la file ne lui convient pour le moment (taille, ou fichier en attente)'


def _call(method, url, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method,
                                 headers={'Content-Type': 'application/json'} if data else {})
    with urllib.request.urlopen(req, timeout=TIMEOUT) as r:
        raw = r.read()
    return json.loads(raw or b'{}')


def _etat_of(st):
    """Champ etat de GET /api/status : a la racine, ou dans un objet (pc, gpu-veille...)."""
    if not isinstance(st, dict):
        return None
    if st.get('etat') in ETATS:
        return st['etat']
    for v in st.values():
        if isinstance(v, dict) and v.get('etat') in ETATS:
            return v['etat']
    return None


def _error(kind, msg):
    """Une ligne de journal par panne, pas une par tour ; kind : 'call' (besoin / fini) ou 'status'."""
    errs = _STATE['errors']
    if msg != errs.get(kind, ''):
        if msg:
            journal.warn('wake', msg)
        elif kind == 'call':
            journal.info('wake', 'service de reveil de nouveau joignable')
    errs[kind] = msg
    _STATE['error'] = errs.get('call') or errs.get('status') or ''


def tick(now=None):
    """Un tour ; renvoie l'appel fait ('besoin', 'fini' ou None), pour les tests."""
    now = now or time.time()
    s = db.get_settings()
    url, client = conf(s)
    hosts = wake_hosts()
    if not url or not hosts:
        return None
    needs = [host_need(h, s, now) for h in hosts]
    need = any(n for n, _ in needs)
    why = '; '.join(w for n, w in needs if n)[:200]
    done = None
    with _LOCK:
        try:
            if need and (not _STATE['need'] or now - _STATE['sent'] >= RENEW_S):
                _call('POST', url + '/besoin', {'client': client, 'raison': why or 'travail en file',
                                                'duree': DUREE_S})
                if not _STATE['need']:
                    journal.info('wake', 'besoin du PC declare (%s)' % why)
                _STATE.update(need=True, sent=now, why=why)
                done = 'besoin'
            elif not need and _STATE['need'] is not False:
                # au demarrage du hub (need None) aussi : efface un besoin laisse par le hub precedent
                _call('POST', url + '/fini', {'client': client})
                if _STATE['need']:
                    journal.info('wake', 'fin du besoin du PC (file vide pour lui)')
                _STATE.update(need=False, sent=now, why='')
                done = 'fini'
            elif need:
                _STATE['why'] = why
            _error('call', '')
        except Exception as e:
            _error('call', 'service de reveil injoignable (%s) : %s' % (url, str(e)[:150]))
        try:
            etat = _etat_of(_call('GET', url + '/api/status'))
            if etat != _STATE['etat']:
                _STATE['etat_t'] = now
                if etat == 'allume' and _STATE['etat'] in SLEEPING + ('echec',):
                    _STATE['woke'] = now
                if _STATE['etat'] is not None:
                    journal.info('wake', 'PC : %s -> %s' % (_STATE['etat'], etat))
            _STATE.update(etat=etat, checked=now)
            _error('status', '')
        except Exception as e:
            _STATE.update(etat=None, checked=now)
            _error('status', 'etat du PC illisible (%s/api/status) : %s' % (url, str(e)[:150]))
    return done


def waking(now=None):
    """PC reveille depuis moins de GRACE_S : son agent n'a peut-etre pas encore redonne signe de vie."""
    now = now or time.time()
    return _STATE['etat'] == 'allume' and bool(_STATE['woke']) and now - _STATE['woke'] < GRACE_S


def asleep(h, now=None):
    """Host endormi par le service, en train de se reveiller, ou reveille depuis moins de GRACE_S : pas une panne.
    Etat recent seulement. Un PC allume depuis plus de GRACE_S dont l'agent reste muet est bien signale."""
    now = now or time.time()
    if not is_wake_host(h):
        return False
    if not _STATE['checked']:
        # hub tout juste redemarre, etat pas encore lu : on attend la premiere lecture (30 s au plus)
        return bool(conf()[0])
    if now - _STATE['checked'] >= 5 * 60:
        return False
    return _STATE['etat'] in SLEEPING or waking(now)


def failed(now=None):
    now = now or time.time()
    return _STATE['etat'] == 'echec' and now - _STATE['checked'] < 5 * 60


def view(h):
    if not is_wake_host(h):
        return None
    url, _ = conf()
    return {'configured': bool(url), 'auto': auto(h), 'etat': _STATE['etat'], 'since': _STATE['etat_t'] or None,
            'waking': waking(), 'need': bool(_STATE['need']), 'why': _STATE['why'], 'error': _STATE['error']}


def reset():
    """Etat remis a zero (tests)."""
    _STATE.update(need=None, sent=0.0, why='', etat=None, etat_t=0.0, error='', errors={}, checked=0.0, woke=0.0)


def loop():
    while True:
        try:
            tick()
        except Exception as e:
            print('wake :', e, flush=True)
        time.sleep(EVERY)


def start_background():
    threading.Thread(target=loop, daemon=True, name='wake').start()
