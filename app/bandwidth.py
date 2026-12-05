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
import threading
import time
import urllib.request

from . import db, journal

EVERY = 20
BURST_S = 0.5           # avance tolérée du seau : un court a-coup, pas une rafale de plusieurs secondes
STATE = {'watching': 0, 'checked': 0.0, 'error': '', 'sent': 0, 'since': time.time()}


def conf():
    return db.get_settings().get('transfer') or {}


def rate(c=None):
    """Debit permis pour l'ensemble des hosts a distance, en octets/s ; 0 = pas de limite."""
    c = c or conf()
    try:
        mbs = float(c.get('remote_max_mbs') or 0)
    except (TypeError, ValueError):
        mbs = 0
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


async def stream_file(path, start, end, block=1 << 20):
    """Lit [start, end] par blocs de 1 Mo et respecte le debit permis."""
    with open(path, 'rb') as f:
        await asyncio.to_thread(f.seek, start)
        left = end - start + 1
        while left > 0:
            data = await asyncio.to_thread(f.read, min(block, left))
            if not data:
                break
            left -= len(data)
            await throttle(len(data))
            yield data


_CGNAT = ipaddress.ip_network('100.64.0.0/10')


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
    # 100.64.0.0/10 : adresses Tailscale (et CGNAT) = machines de la maison ou invitees, pas le public
    if a.version == 4 and a in _CGNAT:
        return False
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
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b'[]')


def check():
    c = conf()
    relay = _relay(c)
    n, errors, last = 0, [], STATE.setdefault('last', {})
    for url, key in servers(c):
        try:
            last[url] = count_watching(sessions(url, key), relay)
        except Exception as e:
            errors.append('%s : %s' % (url, str(e)[:150]))
            # serveur muet : on garde la prudence d'avant (une lecture en cours reste supposee en cours)
        n += last.get(url, 0)
    err = ' ; '.join(errors)
    if err and err != STATE['error']:
        journal.warn('transfer', 'Jellyfin injoignable (%s)' % err)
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
    out = {'limit_mbs': float(c.get('remote_max_mbs') or 0), 'rate_mbs': round(rate(c) / 1e6, 1),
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
        time.sleep(EVERY)


def start_background():
    threading.Thread(target=loop, daemon=True, name='bandwidth').start()
