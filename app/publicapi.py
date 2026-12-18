"""API en lecture pour les outils tiers (hub 1.44.0) : Leanarr, Homepage, scripts...

Une cle d'API « lecture », comme dans Sonarr / Radarr, generee au premier demarrage et affichee dans les reglages
(bouton « Regenerer »). Elle est acceptee dans l'en-tete X-Api-Key ou le parametre ?apikey=, et seulement sur les
routes GET /api/v1/* : jamais sur les actions, les reglages ni les autres routes de l'interface.

Les fichiers reencodes sont relies a leur fiche Sonarr (episodeFileId) ou Radarr (movieId) par une passe de fond
(table arr_links) : un outil tiers peut ainsi demander « ce fichier a-t-il ete reencode ? » avec l'identifiant qu'il
connait. Le lien est relu apres chaque remplacement (Sonarr donne un nouvel episodeFileId au fichier reencode) et
toutes les 6 h. Une erreur de Sonarr / Radarr n'arrete jamais rien : le fichier reste liste, sans identifiant.
"""
import hmac
import json
import os
import secrets
import threading
import time
from datetime import datetime, timezone

from . import config, db, journal, library, naming, radarr, sonarr

KEY_READ = 'api_read_key'       # rangee dans la table settings, hors DEFAULTS : ni exportee ni importee
PASS_S = 600                    # passe de liaison Sonarr / Radarr
FIRST_PASS_S = 60
RECHECK_S = 6 * 3600            # un lien deja connu est revu au bout de 6 h
MISS_S = 3600                   # fichier pas encore trouve dans Sonarr / Radarr : nouvel essai au bout d'1 h
SETTLE_S = 300                  # fichier remplace il y a moins de 5 min : Sonarr / Radarr ne l'ont pas encore relu
STATUS = {'last': 0, 'linked': 0, 'errors': 0, 'msg': ''}
_lock = threading.Lock()


# ------------------------------------------------------------------ cle d'API
def read_key():
    r = db.one('SELECT value FROM settings WHERE key=?', (KEY_READ,))
    try:
        return json.loads(r['value']) if r else ''
    except ValueError:
        return ''


def _store(key):
    db.run('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
           (KEY_READ, json.dumps(key)))


def ensure_key():
    """Cle creee au premier demarrage (et apres une base vide). Renvoie True si elle vient d'etre creee."""
    if read_key():
        return False
    _store(secrets.token_hex(16))
    return True


def regenerate():
    key = secrets.token_hex(16)
    _store(key)
    journal.info('auth', "cle d'API lecture regeneree : l'ancienne est refusee")
    return key


def given_key(request):
    return request.headers.get('x-api-key') or request.query_params.get('apikey') or ''


def key_ok(given):
    key = read_key()
    return bool(key and given) and hmac.compare_digest(given.encode(), key.encode())


# ------------------------------------------------------------------ fichiers reencodes
def _ts(t):
    return datetime.fromtimestamp(t, timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ') if t else None


def parse_since(v):
    """Date ISO 8601 (2026-12-01, 2026-12-01T20:00:00Z, avec fuseau...) ou horodatage Unix. Sans fuseau : heure du
    hub. Renvoie None si la valeur est illisible."""
    v = (v or '').strip()
    if not v:
        return 0.0
    try:
        return float(v)
    except ValueError:
        pass
    try:
        d = datetime.fromisoformat(v.replace('Z', '+00:00').replace('z', '+00:00'))
    except ValueError:
        return None
    return d.timestamp()


def resolution(w, h):
    w, h = w or 0, h or 0
    if not (w or h):
        return None
    # largeur d'abord : un film en 1920x800 (cinemascope) reste du 1080p
    if w >= 3200 or h >= 1800:
        return '2160p'
    if w >= 1800 or h >= 1000:
        return '1080p'
    if w >= 1200 or h >= 700:
        return '720p'
    return '%dp' % h


_ITEMS_SQL = """
SELECT j.id, j.path src_path, j.out_path, j.src_size, j.out_size, j.src_codec, j.vmaf, j.finished,
       e.codec, e.probe, l.source, l.arr_id, l.arr_path
FROM jobs j
JOIN (SELECT out_path, MAX(id) m FROM jobs WHERE status='done' AND out_path IS NOT NULL GROUP BY out_path) x ON x.m=j.id
JOIN episodes e ON e.path=j.out_path AND e.size=j.out_size
LEFT JOIN arr_links l ON l.path=j.out_path
"""
# e.size=j.out_size : un fichier remplace depuis par Sonarr / Radarr (autre version) n'est plus « reencode »


def _item(r):
    p = json.loads(r['probe']) if r['probe'] else {}
    movie = library.is_movie(r['out_path'])
    src = r['src_size'] or 0
    return {'source': r['source'] or ('radarr' if movie else 'sonarr'), 'arrId': r['arr_id'],
            'type': 'movie' if movie else 'episode',
            'title': library.display(library.group_of(r['out_path'])),
            'path': library.abs_path(r['out_path']), 'arrPath': r['arr_path'],
            'originalPath': library.abs_path(r['src_path']) if r['src_path'] != r['out_path'] else None,
            'sizeBefore': src, 'sizeAfter': r['out_size'],
            'savedPercent': round(100 * (1 - r['out_size'] / src), 1) if src else None,
            'codecBefore': r['src_codec'], 'codecAfter': r['codec'] or 'hevc',
            'resolution': resolution(p.get('width'), p.get('height')), 'width': p.get('width'),
            'height': p.get('height'), 'audioLanguages': [x for x in (p.get('alangs') or []) if x],
            'vmaf': round(r['vmaf'], 2) if r['vmaf'] is not None else None, 'finishedAt': _ts(r['finished'])}


def items(kind=None, since=0.0):
    sql, args = _ITEMS_SQL + ' WHERE j.finished>=?', [since or 0]
    if kind == 'movie':
        sql += ' AND j.out_path LIKE ?'
        args.append(config.MOVIE_PREFIX + '%')
    elif kind == 'episode':
        sql += ' AND j.out_path NOT LIKE ?'
        args.append(config.MOVIE_PREFIX + '%')
    return [_item(r) for r in db.q(sql + ' ORDER BY j.finished, j.id', args)]


def item(source, arr_id):
    r = db.one(_ITEMS_SQL + ' WHERE l.source=? AND l.arr_id=? ORDER BY j.finished DESC LIMIT 1', (source, arr_id))
    return _item(r) if r else None


def stats():
    t = db.one("SELECT COUNT(*) n, COALESCE(SUM(src_size),0) a, COALESCE(SUM(out_size),0) b, "
               "SUM(path LIKE ?) movies, AVG(vmaf) vmaf, COUNT(vmaf) nv "
               "FROM jobs WHERE status='done' AND src_size>0 AND out_size>0", (config.MOVIE_PREFIX + '%',))
    n, a, b = t['n'] or 0, t['a'] or 0, t['b'] or 0
    return {'items': n, 'movies': t['movies'] or 0, 'episodes': n - (t['movies'] or 0),
            'sizeBefore': a, 'sizeAfter': b, 'saved': a - b,
            'savedPercent': round(100 * (1 - b / a), 1) if a else None,
            'vmafAverage': round(t['vmaf'], 2) if t['vmaf'] is not None else None, 'vmafMeasured': t['nv'] or 0}


# ------------------------------------------------------------------ fichiers d'avant 1.44.0
def backfill():
    """Les jobs termines avant 1.44.0 n'ont pas garde le nom du fichier reencode : on le retrouve (nom de
    remplacement avec les reglages actuels, ceux d'origine, sans renommage, ou meme nom) parmi les fichiers connus
    ayant la taille du resultat. Le codec d'origine n'etait pas garde : il reste inconnu (null)."""
    rename = db.get_settings()['rename']
    variants = [rename, {'enabled': True, 'strip_tag': True, 'pad3': False}, {'enabled': False}]
    n = 0
    for j in db.q("SELECT j.id, j.path, j.out_size FROM jobs j JOIN (SELECT path, MAX(id) m FROM jobs "
                  "WHERE status='done' GROUP BY path) x ON x.m=j.id WHERE j.out_path IS NULL AND j.out_size>0"):
        d, base = os.path.split(j['path'])
        cands = [j['path']] + [(d + '/' if d else '') + naming.new_name(base, v) for v in variants]
        for c in dict.fromkeys(cands):
            if db.one('SELECT 1 FROM episodes WHERE path=? AND size=?', (c, j['out_size'])):
                db.run('UPDATE jobs SET out_path=? WHERE id=?', (c, j['id']))
                n += 1
                break
    return n


# ------------------------------------------------------------------ liaison Sonarr / Radarr
def _norm(p):
    return (p or '').replace('\\', '/').strip('/').lower()


def _due(now):
    """Fichiers reencodes a (re)lier, par serie / film (pas ceux remplaces depuis par Sonarr / Radarr)."""
    rows = db.q("SELECT j.out_path, l.checked, l.arr_id FROM jobs j JOIN (SELECT out_path, MAX(id) m FROM jobs "
                "WHERE status='done' AND out_path IS NOT NULL GROUP BY out_path) x ON x.m=j.id "
                "JOIN episodes e ON e.path=j.out_path AND e.size=j.out_size "
                "LEFT JOIN arr_links l ON l.path=j.out_path WHERE j.finished<?", (now - SETTLE_S,))
    groups = {}
    for r in rows:
        if r['checked'] is None or r['checked'] < now - (MISS_S if r['arr_id'] is None else RECHECK_S):
            groups.setdefault(library.group_of(r['out_path']), []).append(r['out_path'])
    return groups


def _save(path, source, arr_id, arr_path, now):
    db.run('INSERT INTO arr_links(path,source,arr_id,arr_path,checked) VALUES(?,?,?,?,?) ON CONFLICT(path) DO '
           'UPDATE SET source=excluded.source, arr_id=excluded.arr_id, arr_path=excluded.arr_path, '
           'checked=excluded.checked', (path, source, arr_id, arr_path, now))


def _miss(paths, source, now):
    """Fichier introuvable dans Sonarr / Radarr (serie absente, bonus d'un film...) : liste sans identifiant."""
    for p in paths:
        _save(p, source, None, None, now)
    return 0


def _link_series(group, paths, now):
    s = sonarr.find_series(group)
    if not s:
        return _miss(paths, 'sonarr', now)
    files = sonarr._req('/api/v3/episodefile?seriesId=%d' % s['id']) or []
    by_rel = {_norm(f.get('relativePath')): f for f in files}
    by_name = {}
    for f in files:
        by_name.setdefault(_norm(f.get('relativePath')).rsplit('/', 1)[-1], []).append(f)
    n = 0
    for p in paths:
        sub = _norm(p.split('/', 1)[1] if '/' in p else p)
        f = by_rel.get(sub)
        if f is None:
            same = by_name.get(sub.rsplit('/', 1)[-1]) or []
            f = same[0] if len(same) == 1 else None
        if f is None:
            _miss([p], 'sonarr', now)
            continue
        _save(p, 'sonarr', f['id'], f.get('path'), now)
        n += 1
    return n


def _link_movie(group, paths, now):
    m = radarr.find_movie(library.display(group))
    if not m:
        return _miss(paths, 'radarr', now)
    mf = m.get('movieFile') or {}
    name = _norm(mf.get('relativePath')).rsplit('/', 1)[-1]
    n = 0
    for p in paths:
        if name and _norm(p).rsplit('/', 1)[-1] == name:
            _save(p, 'radarr', m['id'], mf.get('path'), now)
            n += 1
        else:       # bonus, extrait... : pas le fichier du film pour Radarr
            _miss([p], 'radarr', now)
    return n


def link_pass(now=None):
    now = now or time.time()
    groups = _due(now)
    linked = errors = 0
    use_s, use_r = sonarr.configured(), radarr.configured()
    if use_r and any(library.is_movie(g) for g in groups):
        try:
            radarr.movie_list(0)        # fichiers des films a jour (le cache de 10 min ne suit pas les remplacements)
        except Exception:
            use_r = False
            errors += 1
    if use_s and any(not library.is_movie(g) for g in groups):
        try:
            sonarr.series_list(0)
        except Exception:
            use_s = False
            errors += 1
    for g, paths in groups.items():
        movie = library.is_movie(g)
        if not (use_r if movie else use_s):
            continue
        try:
            linked += (_link_movie if movie else _link_series)(g, paths, now)
        except Exception as e:
            errors += 1
            STATUS['msg'] = '%s : %s' % (library.display(g), e)
    STATUS.update(last=now, linked=linked, errors=errors)
    return linked, errors


def loop():
    time.sleep(FIRST_PASS_S)
    try:
        n = backfill()
        if n:
            journal.info('api', '%d fichier(s) reencode(s) avant 1.44.0 retrouve(s) pour l API' % n)
    except Exception as e:
        print('api backfill :', e, flush=True)
    while True:
        try:
            with _lock:
                link_pass()
        except Exception as e:
            print('api liaison :', e, flush=True)
        time.sleep(PASS_S)


def start_background():
    threading.Thread(target=loop, daemon=True, name='api-links').start()
