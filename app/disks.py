"""Menager le disque des medias (hub 1.45.0) : mode « disques fragiles » et surveillance du pool ZFS.

Mode « disques fragiles » (reglage fragile), pour des disques fatigues en attendant leur remplacement :
  - un seul fichier lu a la fois : un host ne recoit un fichier que si aucune autre source n'est en cours de lecture
    (telechargement, verification, scan). La lecture directe du partage par un agent est coupee : elle durerait tout
    l'encodage, sans plafond ;
  - debit plafonne (max_mbs), commun a toutes les lectures et ecritures de fichiers entiers passant par le hub ;
  - horaires choisis (hours) : hors de la plage, plus aucun fichier n'est distribue ; ceux deja partis se terminent ;
  - le test d'avance des sources est coupe : il lirait chaque source une fois de plus.

Surveillance du pool (reglage pool) : le hub lit l'etat du pool sur le TrueNAS toutes les 5 min. Pendant une
reconstruction (resilver) ou un controle (scrub), plus aucun fichier n'est distribue, un message WhatsApp part, et la
distribution reprend quand le pool est de nouveau ONLINE sans operation en cours. C'est un frein separe de la pause de
l'utilisateur (reglage paused), qui n'est jamais modifiee : une file en pause le reste.
"""
import asyncio
import json
import os
import re
import shutil
import threading
import time

from . import bandwidth, config, db, journal, truenas

HOURS = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)-([01]\d|2[0-3]):([0-5]\d)$')
EVERY = 5 * 60              # chaque lecture ouvre une session sur le TrueNAS : inutile d'insister
STALE_S = 30 * 60           # TrueNAS muet depuis plus longtemps : alerte
STATE_FILE = os.path.join(config.DATA_DIR, 'pool-state.json')
# busy : operation en cours sur le pool, la file est retenue ; seen : derniere lecture reussie
POOL = {'busy': None, 'since': 0.0, 'pct': None, 'status': '', 'seen': 0.0, 'error': '', 'first_error': 0.0}
BUCKET = bandwidth.Bucket()
SCANS = {'n': 0}            # relectures de la bibliotheque en cours (library._scan_worker)
_CONF = {'t': 0.0, 'v': {}}


# ------------------------------------------------------------------ mode « disques fragiles »
def fragile(s=None):
    """Reglages du mode s'il est actif, sinon None."""
    f = (s or db.get_settings()).get('fragile') or {}
    return f if f.get('enabled') else None


def _rate():
    """Plafond en octets/s (0 = aucun), garde 2 s en memoire : demande pour chaque bloc transfere."""
    now = time.monotonic()
    if not _CONF['t'] or now - _CONF['t'] > 2:
        _CONF.update(t=now, v=fragile() or {})
    return int(float(_CONF['v'].get('max_mbs') or 0) * 1e6)


async def throttle(n):
    wait = BUCKET.delay(n, _rate())
    if wait > 0:
        await asyncio.sleep(wait)


def copy(src, dst, block=1 << 20):
    """shutil.copyfile au debit permis."""
    if not _rate():
        shutil.copyfile(src, dst)
        return
    with open(src, 'rb') as a, open(dst, 'wb') as b:
        while True:
            data = a.read(block)
            if not data:
                break
            b.write(data)
            wait = BUCKET.delay(len(data), _rate())
            if wait > 0:
                time.sleep(wait)


def in_hours(h, now=None):
    if not h or not HOURS.match(h):
        return True
    lt = time.localtime(now)
    a, b = [int(x[:2]) * 60 + int(x[3:]) for x in h.split('-')]
    m = lt.tm_hour * 60 + lt.tm_min
    return a <= m < b if a < b else (m >= a or m < b)


_READING = "(status='claimed' OR (status='encoding' AND phase IN ('','download')))"


def source_reading(c=None):
    """Une source est-elle en cours de lecture pour un agent ?"""
    sql = 'SELECT 1 FROM jobs WHERE %s LIMIT 1' % _READING
    return bool(c.execute(sql).fetchone() if c else db.one(sql))


def reading(c=None):
    """Un fichier entier est-il en cours de lecture (source, verification, scan) ?"""
    sql = "SELECT 1 FROM jobs WHERE status='verifying' AND COALESCE(phase,'')!='en lecture' LIMIT 1"
    return SCANS['n'] > 0 or source_reading(c) or bool(c.execute(sql).fetchone() if c else db.one(sql))


def wait_turn(max_s=30 * 60):
    """Avant une verification : laisse finir la lecture de source en cours (mode fragile seulement)."""
    end = time.time() + max_s
    while fragile() and source_reading() and time.time() < end:
        time.sleep(2)


def scan_wait():
    """Un scan de la bibliotheque doit-il patienter ? Pool en reconstruction, ou autre lecture en mode fragile."""
    return bool(POOL['busy']) or bool(fragile() and (SCANS['n'] > 0 or source_reading()))


# ------------------------------------------------------------------ frein commun
LABEL = {'RESILVER': 'reconstruction', 'SCRUB': 'contrôle', 'EXPAND': 'agrandissement'}


def pool_name(s=None):
    return ((s or db.get_settings()).get('pool') or {}).get('name') or 'DATA2'


def pool_hold(s=None):
    """Raison de retenir la file a cause du pool, sinon ''."""
    s = s or db.get_settings()
    if not POOL['busy'] or not (s.get('pool') or {}).get('hold', True):
        return ''
    if POOL['pct'] is None and POOL['status'] not in ('', 'ONLINE'):
        return '%s : pas encore revenu à la normale (%s)' % (pool_name(s), POOL['status'])
    pct = ' (%.0f %%)' % POOL['pct'] if POOL['pct'] is not None else ''
    return '%s : %s en cours%s' % (pool_name(s), LABEL.get(POOL['busy'], 'opération'), pct)


def hold(s=None, now=None):
    """Raison pour laquelle aucun nouveau fichier n'est distribue, sinon '' (la pause de l'utilisateur est a part)."""
    s = s or db.get_settings()
    why = pool_hold(s)
    if why:
        return why
    f = fragile(s)
    if f and not in_hours(f.get('hours'), now):
        return 'disques fragiles : la file travaille de %s' % f['hours'].replace('-', ' à ')
    return ''


def status(s=None):
    """Pour l'interface."""
    s = s or db.get_settings()
    f = fragile(s)
    p = s.get('pool') or {}
    return {'hold': hold(s), 'fragile': {'max_mbs': f.get('max_mbs'), 'hours': f.get('hours')} if f else None,
            'pool': {'configured': truenas.configured(p), 'name': pool_name(s), 'busy': POOL['busy'],
                     'pct': POOL['pct'], 'status': POOL['status'], 'seen': POOL['seen'] or None,
                     'error': POOL['error']}}


def alerts(now=None):
    out = []
    why = pool_hold()
    if why:
        out.append(why + ', la file attend la fin')
    if POOL['error'] and (now or time.time()) - POOL['first_error'] > STALE_S:
        out.append('État de %s illisible sur le TrueNAS : %s' % (pool_name(), POOL['error']))
    return out


# ------------------------------------------------------------------ surveillance du pool
def _save():
    try:
        with open(STATE_FILE + '.tmp', 'w') as f:
            json.dump({'busy': POOL['busy'], 'since': POOL['since']}, f)
        os.replace(STATE_FILE + '.tmp', STATE_FILE)
    except OSError as e:
        journal.warn('pool', 'etat du pool non enregistre : %s' % e)


def load():
    """Au demarrage du hub : une reconstruction deja en cours retient la file sans attendre la premiere lecture, et
    son message n'est pas renvoye."""
    try:
        with open(STATE_FILE) as f:
            d = json.load(f)
        POOL.update(busy=d.get('busy') or None, since=float(d.get('since') or 0))
    except (OSError, ValueError, TypeError, AttributeError):
        pass


def operation(p):
    """(operation, %) en cours sur un pool decrit par pool.query, ou (None, None)."""
    for key in ('scan', 'expand'):
        sc = p.get(key) or {}
        if str(sc.get('state') or '').upper() in ('SCANNING', 'ACTIVE'):
            op = 'EXPAND' if key == 'expand' else str(sc.get('function') or 'SCRUB').upper()
            try:
                pct = round(float(sc.get('percentage')), 1)
            except (TypeError, ValueError):
                pct = None
            return op, pct
    return None, None


def _tell(key, bullet, title, text):
    from . import notify
    notify.send('pool-%s' % key, notify.fmt('💽', 'Disques', bullet, title, text))


def apply(p, now=None):
    """Suite a donner a une lecture de l'etat du pool."""
    now = now or time.time()
    s = db.get_settings()
    name, op, pct = pool_name(s), *operation(p)
    st = str(p.get('status') or '?').upper()
    was = POOL['busy']
    holds = (s.get('pool') or {}).get('hold', True)
    POOL.update(seen=now, status=st, pct=pct)
    if op:
        POOL['busy'] = op
        if not was:
            POOL['since'] = now
            _save()
            journal.warn('pool', '%s : %s en cours, plus aucun fichier distribue' % (name, op.lower()))
            if holds:
                _tell('%s-%d' % (op.lower(), now), '🟠', '%s : %s en cours' % (name, LABEL.get(op, 'opération')),
                      'La file était déjà en pause : elle y reste.' if s.get('paused') else
                      'La file s\'arrête seule. Les fichiers déjà en cours se terminent, puis elle reprendra quand '
                      '%s sera redevenu normal.' % name)
        elif was != op:
            _save()
        return
    if was and st == 'ONLINE':
        POOL.update(busy=None, pct=None)
        _save()
        journal.info('pool', '%s : operation terminee, pool %s' % (name, st))
        if holds:
            _tell('fin-%d' % now, '🟢', '%s est redevenu normal' % name,
                  'La file reste en pause, comme tu l\'avais laissée.' if s.get('paused') else 'La file reprend.')


def tick(now=None):
    now = now or time.time()
    p = db.get_settings().get('pool') or {}
    if not truenas.configured(p):
        if POOL['busy'] or POOL['error']:       # surveillance retiree : rien ne doit rester bloque
            POOL.update(busy=None, pct=None, error='', first_error=0.0)
            _save()
        return
    try:
        apply(truenas.pool(p, pool_name()), now)
        if POOL['error']:
            journal.info('pool', 'etat du pool de nouveau lisible')
        POOL.update(error='', first_error=0.0)
    except Exception as e:      # TrueNAS muet : le dernier etat connu est garde
        msg = str(e)[:200] or type(e).__name__
        if not POOL['error']:
            POOL['first_error'] = now
            journal.warn('pool', 'etat de %s illisible : %s' % (pool_name(), msg))
        POOL['error'] = msg


def loop():
    while True:
        try:
            tick()
        except Exception as e:
            print('pool :', e, flush=True)
        time.sleep(EVERY)


def start_background():
    load()
    threading.Thread(target=loop, daemon=True, name='pool').start()
