"""Mise a jour d'un agent depuis l'onglet Hosts.

L'agent (agent/agent.py) est servi par le hub : « mettre a jour » veut dire faire tourner sur la machine
la version que le hub sert. Le hub note la demande dans hosts.agent_update (JSON), puis au heartbeat suivant :
  - un agent >= 1.4.0 (info.self_update) recoit {'update': true} : il finit ses envois, telecharge agent.py,
    remplace son fichier et redemarre tout seul ;
  - un agent plus ancien ne sait pas le faire : le hub lui repond 401 une seule fois, l'agent s'arrete.
    En conteneur, Docker le relance et l'entrypoint telecharge agent.py depuis le hub : il repart a jour.
    Installe en service systemd, il repart avec le meme fichier : le hub l'indique avec la commande a lancer.
Pendant la mise a jour, le host ne recoit plus de job ; ses encodages en cours sont remis en file sans
compter de tentative (jobs.cancel = 3).
"""
import json
import os
import re
import shlex
import time

from . import db, jobs, journal

AGENT_FILE = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), 'agent', 'agent.py')
TIMEOUT = 600          # sans nouvelle version au bout de 10 min, la mise a jour est consideree en echec
_latest = {'mtime': None, 'version': None}
LATE_S = 2 * 3600       # agent en ligne reste sur une ancienne version plus de 2 h : badge et alerte (hub 1.39.0)
_outdated_since = {}    # host id -> (version visee, depuis quand le host est vu en retard)


def vtuple(v):
    try:
        return tuple(int(x) for x in str(v).split('.'))
    except ValueError:
        return ()


def latest():
    """Version de l'agent servi par le hub (lue dans agent/agent.py)."""
    try:
        m = os.path.getmtime(AGENT_FILE)
    except OSError:
        return None
    if _latest['mtime'] != m:
        with open(AGENT_FILE, encoding='utf-8') as f:
            found = re.search(r"^VERSION = '([^']+)'", f.read(), re.M)
        _latest.update(mtime=m, version=found.group(1) if found else None)
    return _latest['version']


def state(host):
    try:
        return json.loads(host['agent_update'] or 'null')
    except (TypeError, ValueError):
        return None


def _save(host_id, st):
    db.run('UPDATE hosts SET agent_update=? WHERE id=?', (json.dumps(st) if st else None, host_id))


def pending(host):
    st = state(host)
    return bool(st) and not st.get('error') and time.time() - st['ts'] <= TIMEOUT


def request(host, user):
    """Demande la mise a jour du host. Les telechargements et encodages en cours s'arretent et repartent en file ;
    un envoi de resultat ou un controle final deja commence va a son terme."""
    cur = json.loads(host['info'] or '{}').get('version')
    to = latest()
    _save(host['id'], {'ts': time.time(), 'from': cur, 'to': to, 'kicked': False})
    where = ("host_id=? AND status IN ('claimed','encoding') AND cancel=0 AND phase!='check'", (host['id'],))
    n = db.one('SELECT COUNT(*) n FROM jobs WHERE ' + where[0], where[1])['n']
    db.run('UPDATE jobs SET cancel=3 WHERE ' + where[0], where[1])
    journal.info('agent', '%s demande la mise a jour de %s (agent %s -> %s)%s' % (
        user, host['name'], cur or '?', to or '?', ', %d encodage(s) remis en file' % n if n else ''))
    return {'from': cur, 'to': to}


def _orphans(host, before):
    """Jobs restes au nom de l'ancien processus de l'agent : remis en file sans penalite."""
    for j in db.q("SELECT id FROM jobs WHERE host_id=? AND status IN %s AND started<=?" % jobs.RUNNING_SQL,
                  (host['id'], before)):
        db.run('UPDATE jobs SET cancel=3 WHERE id=?', (j['id'],))
        jobs.fail(j['id'], host['id'], 'mise a jour de l agent')


def on_heartbeat(host, info):
    """Suite a donner a un heartbeat : 'update' (l'agent se met a jour), 'kick' (repondre 401 : ancien agent)
    ou None."""
    st = state(host)
    if not st or st.get('error'):
        return None
    ver = info.get('version')
    if ver != st.get('from'):
        _save(host['id'], None)
        _orphans(host, st['ts'])
        journal.info('agent', '%s : agent mis a jour (%s -> %s)' % (host['name'], st.get('from') or '?', ver or '?'))
        return None
    if time.time() - st['ts'] > TIMEOUT:
        st['error'] = "pas de nouvelle version au bout de %d minutes ; l'agent n'a pas pu se mettre a jour" % (
            TIMEOUT // 60)
        _save(host['id'], st)
        journal.error('agent', '%s : mise a jour de l agent en echec : %s' % (host['name'], st['error']))
        return None
    if info.get('self_update'):
        return 'update'
    if not st.get('kicked'):
        st['kicked'] = True
        _save(host['id'], st)
        journal.info('agent', '%s : agent %s, arret demande pour qu il redemarre avec la nouvelle version' % (
            host['name'], ver or '?'))
        return 'kick'
    # ancien agent arrete puis relance avec le meme fichier : installation systemd (hors conteneur)
    _orphans(host, st['ts'])
    st['error'] = 'restart'
    _save(host['id'], st)
    journal.warn('agent', '%s : l agent a redemarre mais est reste en %s (installation hors conteneur)' % (
        host['name'], ver or '?'))
    return None


def draining(host, info=None):
    """Mise a jour automatique attendue (reglage du host, active par defaut) : agent en retard et capable de se
    mettre a jour seul. Le host ne recoit plus de nouveau fichier, finit ceux en cours, puis se met a jour.
    Une mise a jour en echec n'est pas retentee automatiquement : le bouton de l'onglet Hosts reste la."""
    if info is None:
        info = json.loads(host['info'] or '{}')
    if state(host) or not policy(host).get('auto_update') or not info.get('self_update'):
        return False
    cur, to = info.get('version'), latest()
    return bool(cur and to and vtuple(cur) < vtuple(to))


def maybe_auto(host, info):
    """Host en attente de mise a jour automatique et sans aucun fichier en cours (ni encodage, ni envoi, ni
    fichier telecharge d'avance) : la mise a jour part."""
    if not draining(host, info):
        return False
    if db.one('SELECT 1 FROM jobs WHERE host_id=? AND status IN %s' % jobs.RUNNING_SQL, (host['id'],)):
        return False
    request(host, 'mise a jour automatique')
    return True


def late(host, info, now=None):
    """Secondes depuis lesquelles ce host en ligne garde une ancienne version de l'agent (0 s'il est a jour)."""
    now = now or time.time()
    cur, to = info.get('version'), latest()
    if not (cur and to and vtuple(cur) < vtuple(to)) or now - (host['last_seen'] or 0) > 120:
        _outdated_since.pop(host['id'], None)
        return 0
    ver, since = _outdated_since.get(host['id'], (None, None))
    if ver != to:
        _outdated_since[host['id']] = (to, now)
        return 0
    return now - since


def late_hosts(now=None):
    """[(nom, version, version servie)] des hosts en retard depuis plus de LATE_S."""
    out = []
    for h in db.q('SELECT id,name,last_seen,info FROM hosts WHERE enabled=1'):
        info = json.loads(h['info'] or '{}')
        if late(h, info, now) >= LATE_S:
            out.append((h['name'], info.get('version'), latest()))
    return out


def view(host, info, hub_url):
    """Etat affiche dans l'onglet Hosts."""
    st = state(host)
    cur, to = info.get('version'), latest()
    out = {'latest': to, 'outdated': bool(cur and to and vtuple(cur) < vtuple(to)),
           'late': late(host, info) >= LATE_S,
           'updating': bool(st) and not st.get('error'), 'error': None, 'draining': draining(host, info)}
    if st and not st.get('error') and time.time() - st['ts'] > TIMEOUT:      # agent arrete et jamais revenu
        st = dict(st, error="l'agent ne s'est pas reconnecté depuis la demande ; vérifiez qu'il tourne sur la machine")
        out['updating'] = False
    if st and st.get('error'):
        if st['error'] == 'restart':
            out['error'] = ("L'agent a redémarré mais est resté en %s : il est installé comme service (hors Docker) "
                            "et cette version ne sait pas se mettre à jour seule. Lancez une fois sur la machine la "
                            "commande ci-dessous ; les mises à jour suivantes se feront depuis ce bouton." % (cur or '?'))
            out['command'] = ('sudo curl -fsSL %s -o /opt/reencodearr-agent/agent.py '
                              '&& sudo systemctl restart reencodearr-agent' % shlex.quote(hub_url + '/agent/agent.py'))
        else:
            out['error'] = st['error']
    return out


# ------------------------------------------------------------------ conditions de travail d'un host
# evaluees par l'agent (agent >= 1.8.0) avant de prendre un fichier ; utiles surtout sur les portables de bureau
POLICY_DEFAULT = {'ac_only': False, 'idle_only': False, 'idle_minutes': 10, 'hours': '', 'weekend_all_day': True,
                  'max_temp': 0, 'interrupt': True, 'low_priority': False,
                  # lecture directe : racines des series et des films vues depuis la machine de l'agent
                  # (\\\\nas\\series, /mnt/films...) ; vide = la source est telechargee depuis le hub
                  'series_root': '', 'movies_root': '',
                  # host a distance (ami, famille) : il joint le hub par remote_url, jamais par l'adresse locale
                  'remote': False,
                  # limites des fichiers pris : taille de la source en Go, hauteur d'image (1080 = pas de 4K) ; 0 = aucune
                  'max_source_gb': 0, 'max_height': 0,
                  # mise a jour automatique de l'agent quand il ne traite aucun fichier (hub 1.30.0)
                  'auto_update': True,
                  # pause pendant les jeux (agent >= 1.17.0) ; games : programmes en plus, separes par des virgules
                  'game_pause': True, 'games': '',
                  # carte partagee (agent >= 1.18.0) : laissee a un autre programme qui y occupe plus de gpu_share_mb Mo
                  # (Freyja sur gpu-veille) ; 0 = pas de surveillance
                  'gpu_share_mb': 0,
                  # PC endormi quand personne n'en a besoin, reveille par le service de reveil (hub 1.43.0, voir wake)
                  'wake': False,
                  # case « Reveiller ce PC quand il y a du travail » (hub 1.49.0) ; decochee, le PC reste suivi par le
                  # service de reveil, mais la file seule ne l'allume plus
                  'wake_auto': True,
                  # note de qualite (VMAF) mesuree par ce PC sur son processeur (agent >= 1.20.0), sinon par le hub
                  'vmaf_here': True}
GAME_NAME = re.compile(r'^[\w .+\-()]{1,60}$')
HOURS = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$')


def policy(host):
    try:
        p = json.loads(host['policy'] or '{}')
    except (ValueError, TypeError, IndexError, KeyError):
        p = {}
    return dict(POLICY_DEFAULT, **{k: v for k, v in p.items() if k in POLICY_DEFAULT})


def check_policy(b):
    """Valide des conditions envoyees par l'interface ; renvoie la politique complete ou leve ValueError."""
    if not isinstance(b, dict):
        raise ValueError('objet attendu')
    p = dict(POLICY_DEFAULT)
    for k in ('ac_only', 'idle_only', 'weekend_all_day', 'interrupt', 'low_priority', 'remote', 'auto_update',
              'game_pause', 'wake', 'wake_auto', 'vmaf_here'):
        if k in b:
            p[k] = bool(b[k])
    if 'idle_minutes' in b:
        if not isinstance(b['idle_minutes'], int) or not 1 <= b['idle_minutes'] <= 240:
            raise ValueError('inactivite : entre 1 et 240 minutes')
        p['idle_minutes'] = b['idle_minutes']
    if 'games' in b:
        names = [g.strip() for g in str(b['games'] or '').split(',') if g.strip()]
        if len(names) > 40 or any(not GAME_NAME.match(g) for g in names):
            raise ValueError('jeux : noms de programmes separes par des virgules (eldenring.exe, cs2.exe), 40 au plus')
        p['games'] = ', '.join(names)
    if 'hours' in b:
        h = str(b['hours'] or '').replace(' ', '')
        if h and (not HOURS.match(h) or h[:5] == h[6:]):
            raise ValueError('plage horaire : format HH:MM-HH:MM, par exemple 18:00-08:00')
        p['hours'] = h
    if 'max_temp' in b:
        t = b['max_temp'] or 0
        if not isinstance(t, int) or (t and not 50 <= t <= 110):
            raise ValueError('temperature maximale : entre 50 et 110 degres, ou 0 pour aucune limite')
        p['max_temp'] = t
    if 'gpu_share_mb' in b:
        m = b['gpu_share_mb'] or 0
        if not isinstance(m, int) or isinstance(m, bool) or (m and not 300 <= m <= 100000):
            raise ValueError('carte partagee : au moins 300 Mo, ou 0 pour ne pas surveiller')
        p['gpu_share_mb'] = m
    if 'max_source_gb' in b:
        g = b['max_source_gb'] or 0
        if not isinstance(g, (int, float)) or isinstance(g, bool) or not 0 <= g <= 1000:
            raise ValueError('taille maximale : entre 0 (aucune limite) et 1000 Go')
        p['max_source_gb'] = round(float(g), 1) if g % 1 else int(g)
    if 'max_height' in b:
        h = b['max_height'] or 0
        if h not in (0, 480, 576, 720, 1080, 1440):
            raise ValueError('definition maximale : 0 (aucune limite), 480, 576, 720, 1080 ou 1440')
        p['max_height'] = h
    for k in ('series_root', 'movies_root'):
        if k in b:
            v = str(b[k] or '').strip()
            if len(v) > 300 or any(ord(ch) < 32 for ch in v):
                raise ValueError('chemin des medias invalide')
            p[k] = v
    return p
