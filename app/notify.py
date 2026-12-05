"""Alertes sur le telephone (hub 1.28.0) : messages envoyes a un notifier HTTP, par defaut le notifier WhatsApp de
Niaflyx (POST /events {category, recipient, key, message}). Le notifier deduplique sur key : chaque alerte porte donc
l'instant de l'evenement dans sa cle, pour partir une fois par evenement et non une fois pour toujours.

Surveille chaque minute :
  - host hors ligne depuis plus de 30 min (et son retour) ;
  - GPU NVIDIA en panne sur un host en ligne (une fois par jour au plus) ;
  - pic d'echecs : 10 echecs ou plus dans l'heure ;
  - dossier de transit indisponible (et son retour) ;
  - quarantaine au-dela du seuil (une fois par jour au plus).
"""
import json
import threading
import time
import urllib.request

from . import db, journal, jobs

OFFLINE_S = 30 * 60
FAIL_SPIKE = 10
EVERY = 60
_STATE = {'staging_down': None, 'offline': {}, 'last_error': ''}


def configured():
    return bool((db.get_settings().get('notify') or {}).get('url'))


def fmt(emoji, title, bullet, headline, text):
    """Style maison : en-tete, ligne, puce de couleur et titre en gras, texte court."""
    return '%s *REENCODEARR · %s*\n━━━━━━━━━━━━\n%s *%s*\n%s' % (emoji, title.upper(), bullet, headline, text)


def send(key, message, wait=False):
    """Envoie (en arriere-plan) ; True/False si wait. Rien si aucune adresse n'est reglee."""
    conf = db.get_settings().get('notify') or {}
    url = (conf.get('url') or '').rstrip('/')
    if not url:
        return False
    body = json.dumps({'category': 'reencodearr', 'recipient': conf.get('recipient') or 'admin',
                       'key': 'reencodearr-' + key, 'message': message}).encode()
    box = {}

    def post():
        try:
            req = urllib.request.Request(url + '/events', data=body, method='POST',
                                         headers={'Content-Type': 'application/json'})
            with urllib.request.urlopen(req, timeout=15) as r:
                res = json.loads(r.read() or b'{}')
            box['ok'] = res.get('accepted', True) is not False
            if not box['ok']:
                raise RuntimeError(res.get('reason') or res.get('detail') or 'refuse')
            _STATE['last_error'] = ''
        except Exception as e:
            box['ok'] = False
            err = str(e)[:200]
            if err != _STATE['last_error']:        # une ligne de journal par panne, pas une par minute
                journal.warn('notify', 'alerte non envoyee (%s) : %s' % (url, err))
            _STATE['last_error'] = err
    if wait:
        post()
        return box.get('ok', False)
    threading.Thread(target=post, daemon=True, name='notify').start()
    return True


def _day():
    return time.strftime('%Y%m%d')


def check():
    """Un tour de surveillance ; renvoie les cles des alertes envoyees (pour les tests)."""
    if not configured():
        return []
    sent = []
    now = time.time()

    def alert(key, msg):
        if send(key, msg):
            sent.append(key)

    for h in db.q('SELECT id,name,enabled,last_seen,info FROM hosts WHERE enabled=1'):
        seen = h['last_seen'] or 0
        off = seen and now - seen > OFFLINE_S
        was = _STATE['offline'].get(h['id'])
        if off and not was:
            _STATE['offline'][h['id']] = seen
            alert('off-%d-%d' % (h['id'], seen), fmt('🔌', 'Hosts', '🔴', '%s hors ligne' % h['name'],
                  'Aucun signe de vie depuis %s. Ses fichiers sont repartis sur les autres machines.'
                  % time.strftime('%H:%M', time.localtime(seen))))
        elif not off and was and now - seen < 60:
            _STATE['offline'].pop(h['id'], None)
            alert('on-%d-%d' % (h['id'], was), fmt('🔌', 'Hosts', '🟢', '%s de nouveau en ligne' % h['name'],
                  'Il reprend des fichiers.'))
        info = json.loads(h['info'] or '{}')
        nvidia = any(str(g.get('id')).isdigit() for g in info.get('gpus', [])) or 'carte' in (info.get('nvenc_error') or '')
        if not off and info.get('nvenc') is False and nvidia:      # pas d'alerte pour un PC sans carte NVIDIA
            alert('gpu-%d-%s' % (h['id'], _day()), fmt('🎮', 'GPU', '🟠', 'GPU en panne sur %s' % h['name'],
                  (info.get('nvenc_error') or 'NVENC ne fonctionne pas')[:200]))

    hour = int(now // 3600)
    n = db.one("SELECT COUNT(*) n FROM jobs WHERE status='failed' AND finished>?", (now - 3600,))['n']
    if n >= FAIL_SPIKE:
        causes = db.q("SELECT error, COUNT(*) n FROM jobs WHERE status='failed' AND finished>? GROUP BY error "
                      "ORDER BY n DESC LIMIT 2", (now - 3600,))
        alert('fail-%d' % hour, fmt('⚠️', 'Échecs', '🔴', '%d échecs dans la dernière heure' % n,
              'Surtout : ' + ' ; '.join('%s (%d)' % ((c['error'] or '?')[:80], c['n']) for c in causes)
              + '. Voir l\'onglet Échecs.'))

    down = not jobs.STAGING['ok']
    if down and not _STATE['staging_down']:
        _STATE['staging_down'] = int(now)
        alert('staging-%d' % now, fmt('💾', 'Stockage', '🔴', 'Dossier de transit indisponible',
              '%s. Plus aucun fichier n\'est distribué ; tout reprend seul à son retour.' % jobs.STAGING['why']))
    elif not down and _STATE['staging_down']:
        alert('staging-ok-%d' % _STATE['staging_down'], fmt('💾', 'Stockage', '🟢', 'Dossier de transit revenu',
              'La file reprend.'))
        _STATE['staging_down'] = None

    q = jobs.quarantine_alert()
    if q:
        alert('quarantine-%s' % _day(), fmt('🗑️', 'Quarantaine', '🟠', 'Quarantaine à vider', q))
    return sent


def loop():
    while True:
        try:
            check()
        except Exception as e:
            print('notify :', e, flush=True)
        time.sleep(EVERY)


def start_background():
    threading.Thread(target=loop, daemon=True, name='notify-loop').start()
