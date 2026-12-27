"""Debit des hosts a distance (hub 1.31.0).

Chaque host a distance (case « Machine a distance ») recoit ses sources par la ligne montante de la maison, celle qui
sert aussi Jellyfin aux spectateurs exterieurs. Le hub plafonne donc le total de ces envois (reglage
transfer.remote_max_mbs, en Mo/s, partage entre tous les hosts a distance) et le reduit encore (transfer.jellyfin_pct)
tant que quelqu'un regarde Jellyfin de l'exterieur. Les envois vers les hosts du reseau local et les resultats
qui reviennent (ligne descendante) ne sont pas limites.

Jellyfin est interroge toutes les 20 s (GET /Sessions, cle API en lecture ; jusqu'a deux serveurs). Une lecture compte comme exterieure si
l'adresse du spectateur n'est pas privee, ou si elle figure dans transfer.relay_ips (adresse du relais par lequel
arrivent les spectateurs exterieurs quand Jellyfin ne voit pas leur vraie adresse).
"""
import asyncio
import ipaddress
import json
import os
import re
import threading
import time
import urllib.request

from . import config, db, journal, retry

EVERY = 20
BURST_S = 0.5           # avance tolérée du seau : un court a-coup, pas une rafale de plusieurs secondes
STATE = {'watching': 0, 'checked': 0.0, 'error': '', 'sent': 0, 'since': time.time(), 'fails': {}}
SESSIONS_TIMEOUT_S = 20    # Jellyfin prod met parfois plus de 10 s a repondre quand il reanalyse des fichiers
FAILS_BEFORE_WARN = 3      # une reponse lente isolee n'est pas une panne : on ne signale qu'apres 3 echecs d'affilee


def conf():
    return db.get_settings().get('transfer') or {}


def night(c=None, now=None):
    """Heures creuses (heure locale du hub) : de night_from a night_to, le plafond devient night_mbs."""
    c = c or conf()
    try:
        a, b, mbs = int(c.get('night_from') or 0), int(c.get('night_to') or 0), float(c.get('night_mbs') or 0)
    except (TypeError, ValueError):
        return False
    if mbs <= 0 or a == b:
        return False
    h = time.localtime(now).tm_hour
    return a <= h < b if a < b else (h >= a or h < b)


def rate(c=None):
    """Debit permis pour l'ensemble des hosts a distance, en octets/s ; 0 = pas de limite."""
    c = c or conf()
    try:
        mbs = float(c.get('remote_max_mbs') or 0)
    except (TypeError, ValueError):
        mbs = 0
    if night(c):
        try:
            mbs = float(c.get('night_mbs') or 0) or mbs
        except (TypeError, ValueError):
            pass
    if mbs <= 0:
        return 0
    if STATE['watching']:
        mbs = mbs * max(5, min(100, int(c.get('jellyfin_pct') or 0))) / 100
    return int(mbs * 1e6)


class Bucket:
    """Seau a jetons partage par tous les envois vers les hosts a distance."""

    def __init__(self):
        self.t = time.monotonic()
        self.lock = threading.Lock()

    def delay(self, n, bps):
        if bps <= 0:
            return 0.0
        with self.lock:
            now = time.monotonic()
            self.t = max(self.t, now - BURST_S) + n / bps
            return self.t - now


BUCKET = Bucket()


async def throttle(n):
    STATE['sent'] += n
    wait = BUCKET.delay(n, rate())
    if wait > 0:
        await asyncio.sleep(wait)


def parse_range(header, size):
    """'bytes=a-b' ou 'bytes=a-' -> (debut, fin incluse) ; None sans en-tete ; ValueError si la plage est invalide."""
    if not header:
        return None
    unit, _, spec = header.partition('=')
    if unit.strip() != 'bytes' or ',' in spec:
        raise ValueError('plage non geree')
    a, _, b = spec.strip().partition('-')
    if not a:          # 'bytes=-N' : les N derniers octets
        n = int(b)
        if n <= 0:
            raise ValueError('plage vide')
        return max(0, size - n), size - 1
    start = int(a)
    end = int(b) if b else size - 1
    if start >= size or end < start:
        raise ValueError('plage hors du fichier')
    return start, min(end, size - 1)


async def stream_file(path, start, end, block=1 << 20, limits=(throttle,)):
    """Lit [start, end] par blocs de 1 Mo et respecte chaque debit permis (limits)."""
    with open(path, 'rb') as f:
        await asyncio.to_thread(f.seek, start)
        left = end - start + 1
        while left > 0:
            data = await asyncio.to_thread(f.read, min(block, left))
            if not data:
                break
            left -= len(data)
            for limit in limits:
                await limit(len(data))
            yield data


def _outside(ip, relay):
    ip = (ip or '').strip().strip('[]')
    if not ip:
        return False
    if ip in relay:
        return True
    try:
        a = ipaddress.ip_address(ip.split('%')[0])
    except ValueError:
        return False
    if a.version == 6 and a.ipv4_mapped:
        a = a.ipv4_mapped
        if str(a) in relay:
            return True
    # Tailscale (100.64.0.0/10) compte comme exterieur : un ami qui regarde par Tailscale passe aussi par la box
    return not (a.is_private or a.is_loopback or a.is_link_local)


def count_watching(sessions, relay=()):
    """Lectures en cours (pas en pause) depuis l'exterieur."""
    n = 0
    for s in sessions or []:
        if not s.get('NowPlayingItem') or (s.get('PlayState') or {}).get('IsPaused'):
            continue
        if _outside(s.get('RemoteEndPoint'), relay):
            n += 1
    return n


def servers(c=None):
    c = c or conf()
    out = []
    for p in ('jellyfin', 'jellyfin2'):
        url, key = (c.get(p + '_url') or '').rstrip('/'), c.get(p + '_key') or ''
        if url and key:
            out.append((url, key))
    return out


def _relay(c):
    return {x.strip() for x in str(c.get('relay_ips') or '').split(',') if x.strip()}


def sessions(url, key):
    req = urllib.request.Request(url.rstrip('/') + '/Sessions?activeWithinSeconds=120',
                                 headers={'Authorization': 'MediaBrowser Token="%s"' % key, 'Accept': 'application/json'})
    with urllib.request.urlopen(req, timeout=SESSIONS_TIMEOUT_S) as r:
        return json.loads(r.read() or b'[]')


def _norm(s):
    return re.sub(r'[^a-z0-9]+', ' ', str(s or '').lower()).strip()


def _matches(item, path):
    """Le media lu par une session Jellyfin est-il ce fichier ? Par le nom du fichier si Jellyfin donne son chemin
    (les chemins different d'une machine a l'autre), sinon par serie + SxxEyy, ou par titre pour un film. Dans le
    doute on repond oui : le remplacement attend, rien n'est perdu."""
    name = os.path.basename(path).lower()
    p = item.get('Path')
    if p:
        return os.path.basename(str(p).replace('\\', '/')).lower() == name
    low = _norm(path)
    if item.get('Type') == 'Episode' or item.get('SeriesName'):
        s, e = item.get('ParentIndexNumber'), item.get('IndexNumber')
        if s is None or e is None:
            return _norm(item.get('SeriesName')) in low
        return (_norm(item.get('SeriesName')) in low and
                re.search(r'(?i)s0*%d\s*e0*%d(?!\d)' % (int(s), int(e)), os.path.basename(path)) is not None)
    title = _norm(item.get('Name'))
    return bool(title) and title in _norm(name)


def is_playing(path):
    """True si quelqu'un lit ce fichier sur un des serveurs Jellyfin (en pause compris), False sinon, None si
    aucun serveur n'est regle ou si aucun n'a repondu."""
    answered = False
    for url, key in servers():
        try:
            ss = sessions(url, key)
        except Exception:
            continue
        answered = True
        for s in ss:
            item = s.get('NowPlayingItem')
            if item and _matches(item, path):
                return True
    return False if answered else None


# ------------------------------------------------------------------ rafraichissement cible (hub 1.32.0)
# Apres un remplacement, chaque serveur Jellyfin regle est prevenu par POST /Library/Media/Updated (cle dediee
# « Reencodearr », reglage jellyfin_refresh_key / jellyfin2_refresh_key) : il relit ce seul fichier, sans scan
# complet. Les chemins different d'une machine a l'autre : jellyfin_paths donne la correspondance
# « dossier du hub=dossier vu par Jellyfin », par exemple « /movies=/movies, /series=/tvshows ».

def parse_paths(text):
    """'/a=/b, /c=/d' -> [('/a', '/b'), ('/c', '/d')], les prefixes les plus longs d'abord."""
    out = []
    for part in re.split(r'[,;\n]+', str(text or '')):
        a, sep, b = part.partition('=')
        a, b = a.strip().rstrip('/'), b.strip().rstrip('/')
        if sep and a.startswith('/') and b.startswith('/'):
            out.append((a, b))
    return sorted(out, key=lambda x: -len(x[0]))


def map_path(path, pairs):
    """Chemin du hub -> chemin vu par Jellyfin ; inchange sans correspondance."""
    for a, b in pairs:
        if path == a or path.startswith(a + '/'):
            return b + path[len(a):]
    return path


def refresh_targets(c=None):
    c = c or conf()
    out = []
    for p in ('jellyfin', 'jellyfin2'):
        url, key = (c.get(p + '_url') or '').rstrip('/'), c.get(p + '_refresh_key') or ''
        if url and key:
            out.append((url, key, parse_paths(c.get(p + '_paths'))))
    return out


def paths_alert(c=None):
    """Un serveur a sa cle « Reencodearr » mais aucune correspondance de dossiers : ses chemins ne collent
    probablement pas a ceux du hub, et Jellyfin accepte l'avis sans rien relire (il ne signale pas d'erreur)."""
    c = c or conf()
    names = []
    for p, label in (('jellyfin', 'premier'), ('jellyfin2', 'second')):
        if c.get(p + '_url') and c.get(p + '_refresh_key') and not parse_paths(c.get(p + '_paths')):
            names.append(label)
    if not names:
        return None
    return ('Jellyfin (%s serveur) : clé « Reencodearr » sans dossiers. Indiquez dans Paramètres les dossiers vus '
            'par Jellyfin (dossier du hub=dossier Jellyfin), sinon il ne relit peut-être pas les fichiers remplacés.'
            % ' et '.join(names))


def media_updated(url, key, updates):
    body = json.dumps({'Updates': updates}).encode()
    req = urllib.request.Request(url.rstrip('/') + '/Library/Media/Updated', data=body, method='POST',
                                 headers={'Authorization': 'MediaBrowser Token="%s"' % key,
                                          'Content-Type': 'application/json'})
    # Jellyfin charge peut mettre plus de 15 s a accuser reception (il relit quand meme) : on attend jusqu'a 60 s,
    # en arriere-plan, sans jamais retarder le remplacement
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.status


def refresh_now(old, new, pairs_list=None):
    """Previent chaque serveur : 'Modified' si le nom n'a pas change, sinon 'Deleted' pour l'ancien chemin et
    'Created' pour le nouveau, dans le meme appel. pairs_list : plusieurs fichiers (old, new) d'un coup (annonces
    groupees par serie). Renvoie le nombre de serveurs prevenus."""
    files = pairs_list or [(old, new)]
    label = os.path.basename(files[0][1]) if len(files) == 1 else '%d fichiers de %s' % (len(files), _group(files[0][1]))
    done = 0
    for url, key, pairs in refresh_targets():
        ups = []
        for o, n in files:
            if o == n:
                ups.append({'Path': map_path(n, pairs), 'UpdateType': 'Modified'})
            else:
                ups += [{'Path': map_path(o, pairs), 'UpdateType': 'Deleted'},
                        {'Path': map_path(n, pairs), 'UpdateType': 'Created'}]
        try:
            media_updated(url, key, ups)
            done += 1
        except Exception as e:
            journal.warn('jellyfin', 'rafraichissement de %s impossible sur %s : %s (nouvel essai plus tard)' % (
                label, url, str(e)[:150]))
            retry.later('jellyfin', 'annonce de %s a %s' % (label, url), media_updated, url, key, ups)
    return done


# Annonces groupees par serie / film (hub 1.42.0, reglage transfer.jellyfin_group) : Jellyfin prod ralentissait sous
# une annonce par episode (relectures en rafale). Les fichiers remplaces d'une meme serie partent ensemble, une fois
# la serie calme depuis GROUP_QUIET_S (ou au plus tard GROUP_MAX_S apres le premier).
GROUP_QUIET_S = 120
GROUP_MAX_S = 900
_pending = {}           # serie -> {'first': t, 'last': t, 'files': [(old, new)]}
_pending_lock = threading.Lock()


def _group(path):
    """Dossier de la serie ou du film d'un chemin absolu du hub."""
    for root in (config.SERIES_DIR, config.MOVIES_DIR):
        root = root.rstrip('/')
        if path.startswith(root + '/'):
            return path[len(root) + 1:].split('/', 1)[0]
    return os.path.basename(os.path.dirname(path))


def flush_refresh(now=None, force=False):
    """Envoie les annonces groupees dont la serie est calme. Renvoie le nombre de series annoncees."""
    now = now or time.time()
    with _pending_lock:
        due = [k for k, v in _pending.items()
               if force or now - v['last'] >= GROUP_QUIET_S or now - v['first'] >= GROUP_MAX_S]
        batches = [_pending.pop(k)['files'] for k in due]
    for files in batches:
        try:
            refresh_now(None, None, files)
        except Exception as e:
            journal.warn('jellyfin', 'annonce groupee impossible : %s' % e)
    return len(batches)


def pending_refresh():
    with _pending_lock:
        return sum(len(v['files']) for v in _pending.values())


def refresh(old, new):
    """En arriere-plan : un Jellyfin lent ou eteint ne retarde jamais le remplacement."""
    if refresh_targets() and conf().get('jellyfin_group', True):
        now = time.time()
        with _pending_lock:
            g = _pending.setdefault(_group(new), {'first': now, 'last': now, 'files': []})
            g['last'] = now
            g['files'].append((old, new))
        return
    if refresh_targets():
        threading.Thread(target=refresh_now, args=(old, new), daemon=True, name='jellyfin-refresh').start()


def check():
    c = conf()
    relay = _relay(c)
    n, errors, last, fails = 0, [], STATE.setdefault('last', {}), STATE.setdefault('fails', {})
    for url, key in servers(c):
        try:
            last[url] = count_watching(sessions(url, key), relay)
            fails[url] = 0
        except Exception as e:
            fails[url] = fails.get(url, 0) + 1
            if fails[url] >= FAILS_BEFORE_WARN:
                errors.append('%s : %s' % (url, str(e)[:150]))
            # serveur muet : on garde la prudence d'avant (une lecture en cours reste supposee en cours)
        n += last.get(url, 0)
    err = ' ; '.join(errors)
    if err and err != STATE['error']:
        journal.warn('transfer', 'Jellyfin injoignable (%s)' % err)
    elif STATE['error'] and not err:
        journal.info('transfer', 'Jellyfin repond de nouveau')
    if (n > 0) != (STATE['watching'] > 0):
        journal.info('transfer', ('%d lecture(s) Jellyfin depuis l exterieur : envois vers les hosts a distance '
                                  'ralentis' % n) if n else 'plus de lecture Jellyfin exterieure : debit normal')
    STATE.update(watching=n, error=err, checked=time.time())


def test(url, key):
    """Pour le bouton « Tester » : (nombre de sessions, lectures exterieures) ; leve une exception sinon."""
    s = sessions(url, key)
    return len(s), count_watching(s, _relay(conf()))


def status():
    c = conf()
    now = time.time()
    span = max(1.0, now - STATE['since'])
    out = {'limit_mbs': float(c.get('remote_max_mbs') or 0), 'rate_mbs': round(rate(c) / 1e6, 1), 'night': night(c),
           'watching': STATE['watching'], 'jellyfin': bool(c.get('jellyfin_url') and c.get('jellyfin_key')),
           'jellyfin_error': STATE['error'], 'avg_mbs': round(STATE['sent'] / span / 1e6, 1)}
    if span > 300:      # moyenne glissante sur environ 5 minutes
        STATE.update(sent=0, since=now)
    return out


def loop():
    while True:
        try:
            check()
        except Exception as e:      # jamais d'arret de la boucle
            journal.warn('transfer', 'surveillance Jellyfin : %s' % str(e)[:200])
        try:
            flush_refresh()
        except Exception as e:
            journal.warn('jellyfin', 'annonces groupees : %s' % str(e)[:200])
        time.sleep(EVERY)


def start_background():
    threading.Thread(target=loop, daemon=True, name='bandwidth').start()
