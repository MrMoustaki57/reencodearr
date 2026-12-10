"""Alertes sur le telephone (hub 1.28.0) : messages envoyes a un notifier HTTP, par defaut le notifier WhatsApp de
Niaflyx (POST /events {category, recipient, key, message}). Le notifier deduplique sur key : chaque alerte porte donc
l'instant de l'evenement dans sa cle, pour partir une fois par evenement et non une fois pour toujours.

Surveille chaque minute :
  - host hors ligne depuis plus de 30 min (et son retour) ; un PC endormi par le service de reveil n'est pas hors
    ligne (hub 1.43.0), un PC qui ne se reveille pas est signale (une fois par jour au plus) ;
  - GPU NVIDIA en panne sur un host en ligne (une fois par jour au plus) ;
  - pic d'echecs : 10 echecs ou plus dans l'heure ;
  - dossier de transit indisponible (et son retour) ;
  - quarantaine au-dela du seuil (une fois par jour au plus) ;
  - bilan de la semaine, le dimanche a partir de 20 h (hub 1.32.0) ;
  - disque des medias au-dela du seuil (hub 1.40.0, une fois par jour) ;
  - agent en ligne reste sur une ancienne version plus de 2 h (hub 1.39.0, une fois par version) ;
  - serie ou film entierement traite (hub 1.39.0) : un message, regroupe avec ceux qui finissent dans le quart
    d'heure, avec la place gagnee et la note VMAF moyenne ; une seule fois par lot de mise en file.
"""
import json
import os
import threading
import time
import urllib.request

from . import config, db, journal, jobs, library, vmaf, wake

OFFLINE_S = 30 * 60
FAIL_SPIKE = 10
EVERY = 60
_STATE = {'staging_down': None, 'offline': {}, 'last_error': '', 'weekly': None}
WEEKLY_HOUR = 20
FINISH_GROUP_S = 15 * 60
_FINISH = {}            # serie / film peut-etre termine -> heure du dernier fichier
_FINISH_LOCK = threading.Lock()
FINISH_FILE = os.path.join(config.DATA_DIR, 'notify-finished.json')


def _gb(n):
    return '%.1f Go' % ((n or 0) / 1e9) if abs(n or 0) < 1e12 else '%.2f To' % (n / 1e12)


def weekly_text(now=None):
    """Bilan des 7 derniers jours."""
    now = now or time.time()
    since = now - 7 * 86400
    d = db.one("SELECT COUNT(*) n, COALESCE(SUM(src_size-out_size),0) saved FROM jobs WHERE status='done' "
               "AND src_size>0 AND out_size>0 AND finished>?", (since,))
    sk = db.one("SELECT COUNT(*) n FROM jobs WHERE status='skipped' AND finished>?", (since,))['n']
    fl = db.one("SELECT COUNT(*) n FROM jobs WHERE status='failed' AND finished>?", (since,))['n']
    top = db.one("SELECT COALESCE(h.name,'?') name, COUNT(*) n, SUM(j.src_size-j.out_size) saved FROM jobs j "
                 "LEFT JOIN hosts h ON h.id=j.host_id WHERE j.status='done' AND j.out_size>0 AND j.finished>? "
                 "GROUP BY j.host_id ORDER BY saved DESC LIMIT 1", (since,))
    queued = db.one("SELECT COUNT(*) n FROM jobs WHERE status='queued'")['n']
    rate = jobs.throughput(7 * 86400)
    eta = ''
    if queued and rate:
        days = jobs.queue_remaining() / rate / 86400
        eta = ', fin estimée dans %s' % ('%.0f jours' % days if days >= 1.5 else '%.0f h' % (days * 24))
    lines = ['%d fichier(s) réencodé(s), %s gagnés' % (d['n'], _gb(d['saved']))]
    if top and top['n']:
        lines.append('Machine la plus efficace : %s (%d fichiers, %s)' % (top['name'], top['n'], _gb(top['saved'])))
    lines.append('%d déjà compact(s), %d échec(s)%s' % (sk, fl, ' : voir l\'onglet Échecs' if fl else ''))
    q = vmaf.summary(since)
    if q['n']:
        lines.append('Qualité (VMAF, %d échantillon(s)) : moyenne %.1f, minimum %.1f%s' % (
            q['n'], q['avg'], q['min'], ', %d sous le seuil' % q['low'] if q['low'] else ''))
    lines.append('File : %d fichier(s) en attente%s' % (queued, eta))
    return fmt('📊', 'Bilan de la semaine', '🟢', '%s gagnés cette semaine' % _gb(d['saved']), '\n'.join(lines))


# ------------------------------------------------------------------ serie / film termine (hub 1.39.0)
def finished_candidate(key):
    """Appelee apres chaque fichier traite (remplace ou garde) : la serie / le film est peut-etre fini."""
    with _FINISH_LOCK:
        _FINISH[key] = time.time()


def _announced():
    try:
        with open(FINISH_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def finished_stats(key):
    """Bilan du dernier lot de mise en file d'une serie / d'un film."""
    st = db.one('SELECT batch FROM series_state WHERE series=?', (key,))
    batch = st['batch'] if st else None
    r = db.one("SELECT COUNT(*) n, COALESCE(SUM(CASE WHEN out_size>0 THEN src_size-out_size END),0) saved, "
               "AVG(vmaf) v FROM jobs WHERE series=? AND batch IS ? AND status='done'", (key, batch))
    k = db.one("SELECT COUNT(*) n FROM jobs WHERE series=? AND batch IS ? AND status='skipped'", (key, batch))['n']
    return {'batch': batch, 'done': r['n'], 'saved': r['saved'] or 0, 'vmaf': r['v'], 'kept': k}


def finished_text(items):
    """items : [(cle, stats)]. Un seul message pour tout ce qui a fini dans le meme quart d'heure."""
    lines, total = [], 0
    for key, s in items:
        total += s['saved']
        extra = []
        if s['vmaf'] is not None:
            extra.append('VMAF moyen %.0f' % s['vmaf'])
        if s['kept']:
            extra.append('%d déjà compact(s)' % s['kept'])
        lines.append('%s %s : %d fichier(s), %s gagnés%s' % (
            '🎬' if library.is_movie(key) else '📺', library.display(key), s['done'], _gb(s['saved']),
            ' (%s)' % ', '.join(extra) if extra else ''))
    head = ('%s terminé' % library.display(items[0][0]) if len(items) == 1
            else '%d séries / films terminés' % len(items))
    return fmt('✅', 'Terminé', '🟢', '%s : %s gagnés' % (head, _gb(total)), '\n'.join(lines))


def check_finished(now=None, alert=None):
    """Envoie le message des series / films finis quand le plus ancien attend depuis FINISH_GROUP_S."""
    now = now or time.time()
    if not (db.get_settings().get('notify') or {}).get('finished', True):
        with _FINISH_LOCK:
            _FINISH.clear()
        return None
    with _FINISH_LOCK:
        if not _FINISH or now - min(_FINISH.values()) < FINISH_GROUP_S:
            return None
        keys = sorted(_FINISH)
        _FINISH.clear()
    done = _announced()
    items = []
    for key in keys:
        ok, _ = library.group_complete(key)
        if not ok:
            continue
        s = finished_stats(key)
        if not s['done'] or done.get(key) == s['batch']:
            continue
        items.append((key, s))
    if not items:
        return None
    key = 'fin-%d' % now
    (alert or send)(key, finished_text(items))
    for k, s in items:
        done[k] = s['batch']
    tmp = FINISH_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(done, f)
    os.replace(tmp, FINISH_FILE)
    return key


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
                if not (res.get('reason') or res.get('detail')) and res.get('key'):
                    # le notifier refuse sans motif une cle deja recue (dedoublonnage) : alerte deja partie, par
                    # exemple « host hors ligne » renvoye au redemarrage du hub ; rien d'anormal
                    _STATE['last_error'] = ''
                    return
                raise RuntimeError('refuse : %s' % (res.get('reason') or res.get('detail') or json.dumps(res)[:150]))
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

    for h in db.q('SELECT id,name,enabled,last_seen,info,policy FROM hosts WHERE enabled=1'):
        seen = h['last_seen'] or 0
        off = seen and now - seen > OFFLINE_S and not wake.asleep(h, now)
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
        if not off and not wake.asleep(h, now) and info.get('nvenc') is False and nvidia:      # pas d'alerte pour un PC sans carte NVIDIA
            alert('gpu-%d-%s' % (h['id'], _day()), fmt('🎮', 'GPU', '🟠', 'GPU en panne sur %s' % h['name'],
                  (info.get('nvenc_error') or 'NVENC ne fonctionne pas')[:200]))

    if wake.failed(now):
        alert('wake-%s' % _day(), fmt('💤', 'Hosts', '🔴', 'Le PC GPU ne se réveille pas',
              'Le service de réveil n\'a pas eu de réponse du PC après 3 min. Ses fichiers attendent ; '
              'vérifiez qu\'il est branché, ou le bouton « Réveiller » de l\'onglet Services.'))

    hour = int(now // 3600)
    # les sources abimees reperees d'avance (test des sources) ne sont pas une panne : pas d'alerte pour elles
    real = "status='failed' AND finished>? AND COALESCE(error,'') NOT LIKE 'source abimee%'"
    n = db.one("SELECT COUNT(*) n FROM jobs WHERE " + real, (now - 3600,))['n']
    if n >= FAIL_SPIKE:
        causes = db.q("SELECT error, COUNT(*) n FROM jobs WHERE " + real + " GROUP BY error "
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

    lt = time.localtime(now)
    week = time.strftime('%G-%V', lt)
    if lt.tm_wday == 6 and lt.tm_hour >= WEEKLY_HOUR and _STATE['weekly'] != week:
        _STATE['weekly'] = week
        alert('weekly-%s' % week, weekly_text(now))
    from . import agents, space
    sp = space.alert()
    if sp:
        alert('space-%s' % _day(), fmt('💾', 'Stockage', '🟠', 'Disque des médias presque plein', sp + '.'))
    for name, cur, to in agents.late_hosts(now):
        alert('late-%s-%s' % (name, to), fmt('🔄', 'Hosts', '🟠', 'Agent en retard sur %s' % name,
              'Toujours en %s depuis plus de 2 h alors que la %s est disponible. Vérifiez la machine ou cliquez '
              '« Mettre à jour l\'agent » dans l\'onglet Hosts.' % (cur, to)))
    check_finished(now, alert)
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
