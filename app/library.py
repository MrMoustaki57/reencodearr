"""Bibliotheque : inventaire des series/episodes et des films, sondage ffprobe, scan d'integrite.

Les films vivent dans les memes tables que les series : leur chemin et leur groupe commencent par
config.MOVIE_PREFIX (voir abs_path, group_of)."""
import json
import os
import re
import subprocess
import threading
import time
from collections import deque
from concurrent.futures import ThreadPoolExecutor

from . import config, db, disks, journal

_scan_lock = threading.Lock()
scan_queue = deque()            # chemins relatifs en attente
_probe_pool = ThreadPoolExecutor(max_workers=4, thread_name_prefix='probe')
# Un fichier de la bibliotheque vient d'un telechargement : ffmpeg ne doit ouvrir que des fichiers locaux, meme si
# le contenu (liste de lecture deguisee en video, par exemple) designe une adresse reseau.
LOCAL_ONLY = ['-protocol_whitelist', 'file']
scan_progress = {}              # serie -> [faits, total]
_scan_level = {}                # serie -> niveau


# Seuls ces problemes rendent un fichier « defectueux » (donc retirable par « Supprimer les defectueux ») :
# 'scan' (fichier illisible ou abime) et 'encode' (echec definitif). Un 'skip' (deja compact) est un fichier sain.
BAD_SOURCES = ('scan', 'encode')


def is_bad(issues):
    """Le fichier est-il defectueux d'apres sa liste de problemes ? Regle unique pour toutes les ecritures de bad."""
    return any(i.get('src') in BAD_SOURCES for i in issues)


def repair_skip_flags():
    """Reparation (hub 1.14.5) : avant, un scan marquait comme defectueux un fichier « deja compact » (probleme
    'skip'), que « Supprimer les defectueux » pouvait ensuite retirer. Retourne le nombre de fichiers corriges."""
    fixed = 0
    for r in db.q("SELECT path,issues FROM episodes WHERE bad=1 AND issues LIKE ?", ('%"skip"%',)):
        if not is_bad(json.loads(r['issues'])):
            db.run('UPDATE episodes SET bad=0 WHERE path=?', (r['path'],))
            fixed += 1
    return fixed


def is_movie(key):
    """Cle de groupe ou chemin relatif d'un film (prefixe config.MOVIE_PREFIX) ?"""
    return str(key).startswith(config.MOVIE_PREFIX)


def movie_key(name):
    return config.MOVIE_PREFIX + name


def display(key):
    """Nom affiche d'une serie ou d'un film (sans le prefixe interne des films)."""
    return key[len(config.MOVIE_PREFIX):] if is_movie(key) else key


def root_of(rel):
    return config.MOVIES_DIR if is_movie(rel) else config.SERIES_DIR


def abs_path(rel):
    root = os.path.normpath(root_of(rel))
    if is_movie(rel):
        rel = rel[len(config.MOVIE_PREFIX):]
    p = os.path.normpath(os.path.join(root, rel))
    if not (p == root or p.startswith(root + os.sep)):
        raise ValueError('chemin hors bibliotheque')
    return p


def rel_of(path, movie):
    """Inverse d'abs_path : chemin absolu -> chemin relatif stocke en base."""
    rel = os.path.relpath(path, config.MOVIES_DIR if movie else config.SERIES_DIR).replace(os.sep, '/')
    return config.MOVIE_PREFIX + rel if movie else rel


def group_of(rel):
    """Serie ou film auquel appartient un fichier. Un film pose directement a la racine forme son propre groupe."""
    if not is_movie(rel):
        return rel.split('/')[0]
    rest = rel[len(config.MOVIE_PREFIX):]
    return config.MOVIE_PREFIX + (rest.split('/')[0] if '/' in rest else os.path.splitext(rest)[0])


def quarantine_dest(rel, sub):
    """Emplacement en quarantaine (dossier cache a la racine de la bibliotheque concernee)."""
    plain = rel[len(config.MOVIE_PREFIX):] if is_movie(rel) else rel
    return os.path.join(root_of(rel), config.QUARANTINE, sub, plain)


def quarantine_roots():
    roots = [os.path.join(config.SERIES_DIR, config.QUARANTINE)]
    if os.path.normpath(config.MOVIES_DIR) != os.path.normpath(config.SERIES_DIR):
        roots.append(os.path.join(config.MOVIES_DIR, config.QUARANTINE))
    return roots


def _video(name):
    return not name.startswith('.') and os.path.splitext(name)[1].lower() in config.VIDEO_EXT


def _walk(top, root):
    for base, dirs, files in os.walk(top):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for f in files:
            if not _video(f):
                continue
            full = os.path.join(base, f)
            try:
                st = os.stat(full)
            except OSError:
                continue
            yield os.path.relpath(full, root).replace(os.sep, '/'), st.st_size, int(st.st_mtime)


def iter_files():
    """(groupe, chemin relatif, taille, mtime) pour chaque video des series puis des films."""
    root = config.SERIES_DIR
    if os.path.isdir(root):
        for s in sorted(os.scandir(root), key=lambda e: e.name.lower()):
            if s.is_dir() and not s.name.startswith('.'):
                for rel, size, mtime in _walk(s.path, root):
                    yield s.name, rel, size, mtime
    root = config.MOVIES_DIR
    if os.path.isdir(root) and os.path.normpath(root) != os.path.normpath(config.SERIES_DIR):
        for m in sorted(os.scandir(root), key=lambda e: e.name.lower()):
            if m.name.startswith('.'):
                continue
            if m.is_dir():
                for rel, size, mtime in _walk(m.path, root):
                    yield movie_key(m.name), config.MOVIE_PREFIX + rel, size, mtime
            elif m.is_file() and _video(m.name):
                st = m.stat()
                yield movie_key(os.path.splitext(m.name)[0]), config.MOVIE_PREFIX + m.name, st.st_size, int(st.st_mtime)


def refresh():
    """Synchronise la table episodes avec le disque (stat uniquement ; le sondage vient apres)."""
    seen = set()
    known = {r['path']: (r['size'], r['mtime']) for r in db.q('SELECT path,size,mtime FROM episodes')}
    new, changed = [], []
    for series, rel, size, mtime in iter_files():
        seen.add(rel)
        if rel not in known:
            new.append((rel, series, size, mtime))
        elif known[rel] != (size, mtime):
            changed.append((size, mtime, rel))
    gone = [(rel,) for rel in set(known) - seen]
    if not (new or changed or gone):
        return
    # une seule transaction : le premier inventaire d'une grosse bibliotheque n'ecrit plus sur le disque a chaque
    # fichier. OR IGNORE : un encodage termine pendant le parcours a pu enregistrer le meme fichier entre-temps.
    with db.tx() as c:
        c.executemany('INSERT OR IGNORE INTO episodes(path,series,size,mtime) VALUES(?,?,?,?)', new)
        c.executemany("UPDATE episodes SET size=?,mtime=?,probe=NULL,codec=NULL,bad=0,issues='[]',holes=NULL WHERE path=?", changed)
        c.executemany('DELETE FROM episodes WHERE path=?', gone)


def ffprobe(path):
    p = subprocess.run([config.FFPROBE, '-v', 'quiet'] + LOCAL_ONLY + ['-print_format', 'json', '-show_streams',
                        '-show_format', path], capture_output=True, text=True, timeout=300)
    return json.loads(p.stdout) if p.stdout.strip() else None


NON_MKV_SUBS = ('dvb_teletext', 'eia_608', 'scte_35')     # = agent/agent.py


def summarize(d):
    """Resume d'un ffprobe : codec video principal (hors jaquette), pistes, langues, duree."""
    st = d['streams']
    video = [s for s in st if s['codec_type'] == 'video' and not s.get('disposition', {}).get('attached_pic')]
    audio = [s for s in st if s['codec_type'] == 'audio']
    # un sous-titre au codec inconnu ne peut pas etre ecrit par ffmpeg : l'agent l'ignore, il ne compte donc pas
    # ni un sous-titre que ffmpeg ne sait pas ecrire dans un MKV (teletexte DVB) : meme regle que l'agent
    subs = [s for s in st if s['codec_type'] == 'subtitle'
            and s.get('codec_name') not in ('unknown', 'none', '', None) + NON_MKV_SUBS]
    dur = float(d.get('format', {}).get('duration') or 0)
    v = video[0] if video else {}
    m = re.search(r'p(\d+)', str(v.get('pix_fmt') or ''))
    return {'codec': video[0]['codec_name'] if video else '',
            # profondeur et HDR : le controle du resultat verifie qu'ils survivent a l'encodage
            'bits': int(m.group(1)) if m and int(m.group(1)) > 8 else 8,
            'hdr': {'smpte2084': 'HDR10', 'arib-std-b67': 'HLG'}.get(v.get('color_transfer'), ''),
            'width': video[0].get('width') if video else None,
            'height': video[0].get('height') if video else None,
            'duration': dur, 'video': len(video), 'audio': len(audio), 'subs': len(subs),
            # le ffprobe du hub (5.1) nomme les sous-titres ARIB dans un .ts, mais les dit « unknown » dans un MKV
            'arib': len([s for s in subs if s.get('codec_name') == 'arib_caption']),
            'unnamed_subs': len([s for s in st if s['codec_type'] == 'subtitle'
                                 and s.get('codec_name') in ('unknown', 'none', '', None)]),
            'alangs': [stream_lang(s) for s in audio], 'slangs': [stream_lang(s) for s in subs],
            'acodecs': [s.get('codec_name') for s in audio], 'compat': compat_plan(audio)}


# piste audio compatible (hub 1.34.0, agent 1.16.0) : meme regle que agent/agent.py compat_plan. Pour chaque langue
# qui n'a que des pistes DTS / TrueHD, l'agent ajoute une piste E-AC3 tiree de la premiere ; rien n'est retire.
HEAVY_AUDIO = ('dts', 'truehd', 'mlp')
LIGHT_AUDIO = ('aac', 'ac3', 'eac3', 'mp3', 'mp2', 'opus', 'vorbis')


def stream_lang(s):
    """Langue d'une piste ffprobe. La balise peut s'appeler « LANGUAGE » en majuscules (certains MKV) : on la lit
    sans tenir compte de la casse, et une langue reelle passe avant « und »."""
    found = None
    for k, v in sorted((s.get('tags') or {}).items(), key=lambda kv: kv[0] != 'language'):
        if str(k).lower() == 'language' and v:
            if str(v).strip().lower() not in ('und', ''):
                return v
            found = found or v
    return found


# codes d'une meme langue (ISO 639-1 et 639-2 T) ramenes au code a trois lettres de Matroska (639-2 B)
_LANG_B = {'fra': 'fre', 'deu': 'ger', 'nld': 'dut', 'zho': 'chi', 'ces': 'cze', 'ell': 'gre', 'fas': 'per',
           'ron': 'rum', 'slk': 'slo', 'sqi': 'alb', 'hye': 'arm', 'eus': 'baq', 'mya': 'bur', 'kat': 'geo',
           'isl': 'ice', 'mkd': 'mac', 'mri': 'mao', 'msa': 'may', 'bod': 'tib', 'cym': 'wel',
           'fr': 'fre', 'en': 'eng', 'de': 'ger', 'es': 'spa', 'it': 'ita', 'ja': 'jpn', 'pt': 'por', 'nl': 'dut',
           'zh': 'chi', 'ko': 'kor', 'ru': 'rus', 'ar': 'ara', 'pl': 'pol', 'tr': 'tur', 'sv': 'swe', 'da': 'dan',
           'no': 'nor', 'fi': 'fin', 'cs': 'cze', 'el': 'gre', 'he': 'heb', 'hi': 'hin', 'hu': 'hun', 'ro': 'rum',
           'th': 'tha', 'vi': 'vie', 'uk': 'ukr', 'id': 'ind', 'bg': 'bul', 'hr': 'hrv', 'sk': 'slo', 'sl': 'slv',
           'sr': 'srp', 'ca': 'cat', 'fa': 'per', 'is': 'ice', 'ms': 'may', 'et': 'est', 'lv': 'lav', 'lt': 'lit'}


def lang(code):
    """Langue d'une piste sous une forme unique ; 'und' si elle n'est pas indiquee."""
    c = str(code or '').strip().lower().split('-')[0]
    return 'und' if c in ('', 'und', 'zxx', 'mis') else _LANG_B.get(c, c)


def langs(codes):
    """Ensemble des langues indiquees."""
    return {lang(x) for x in codes or []} - {'und'}


def tracks(d):
    """Pistes d'un ffprobe, telles que dans le fichier (les sous-titres que le MKV ne sait pas contenir compris)."""
    out = []
    for s in d['streams']:
        kind, disp, tags = s.get('codec_type'), s.get('disposition') or {}, s.get('tags') or {}
        if kind not in ('video', 'audio', 'subtitle') or disp.get('attached_pic'):
            continue
        t = {'type': kind, 'codec': s.get('codec_name'), 'language': lang(stream_lang(s)),
             'title': str(tags.get('title') or '')[:200] or None,
             'default': bool(disp.get('default')), 'forced': bool(disp.get('forced'))}
        if kind == 'audio':
            t['channels'] = s.get('channels')
        out.append(t)
    return out


def compat_plan(audio):
    langs, plan = {}, []
    for i, s in enumerate(audio):
        lang = str(stream_lang(s) or 'und').lower()
        langs.setdefault(lang, []).append((i, s.get('codec_name')))
    for lang, tracks in langs.items():
        heavy = [i for i, c in tracks if c in HEAVY_AUDIO]
        if heavy and not any(c in LIGHT_AUDIO for _, c in tracks):
            plan.append(heavy[0])
    return sorted(plan)


def probe_pending(limit=40):
    rows = db.q('SELECT path,size,mtime FROM episodes WHERE probe IS NULL LIMIT ?', (limit,))

    def probe(r):
        try:
            d = ffprobe(abs_path(r['path']))
            return summarize(d) if d else None
        except Exception:
            return None
    # ffprobe attend surtout le disque : plusieurs fichiers a la fois, puis les ecritures dans l'ordre
    for r, s in zip(rows, _probe_pool.map(probe, rows)):
        if s is None:
            s = {'codec': '', 'duration': 0, 'video': 0, 'audio': 0, 'subs': 0, 'alangs': []}
            issues = [{'src': 'scan', 'msg': 'fichier illisible par ffprobe'}]
            db.run('UPDATE episodes SET probe=?,codec=?,bad=1,issues=? WHERE path=? AND size=?',
                   (json.dumps(s), '', json.dumps(issues), r['path'], r['size']))
        else:
            db.run('UPDATE episodes SET probe=?,codec=? WHERE path=? AND size=?',
                   (json.dumps(s), s['codec'], r['path'], r['size']))
    return len(rows)


# ------------------------------------------------------------------ scan d'integrite
HARMLESS = re.compile(r'non monotonically|Timestamps are unset|Past duration|deprecated', re.I)


def scan_episode(rel, level):
    """Retourne la liste des problemes detectes (vide = sain).

    quick : relecture complete du conteneur sans decoder (zones a zero, EBML casse, contenu manquant).
    full  : decode aussi la video (lent, CPU).
    """
    path = abs_path(rel)
    issues = []
    d = ffprobe(path)
    if not d:
        return ['fichier illisible par ffprobe']
    s = summarize(d)
    if not s['codec']:
        issues.append('aucune piste video')
    cmd = [config.FFMPEG, '-v', 'error', '-nostdin', '-progress', 'pipe:1', '-nostats'] + LOCAL_ONLY + ['-i', path]
    cmd += ['-map', '0:v:0', '-f', 'null', '-'] if level == 'full' else ['-map', '0', '-c', 'copy', '-f', 'null', '-']
    p = subprocess.run(cmd, capture_output=True, text=True, timeout=7200)
    errs = [ln for ln in p.stderr.splitlines() if ln.strip() and not HARMLESS.search(ln)]
    if errs:
        kinds = []
        for ln in errs:
            k = re.sub(r'\[[^\]]*\]\s*', '', ln)[:90]
            k = re.sub(r'0x[0-9a-f]+|pos \d+|\d+', '#', k)
            if k not in kinds:
                kinds.append(k)
        issues.append('%d erreur(s) de lecture : %s' % (len(errs), ' ; '.join(kinds[:2])))
    last = 0.0
    for ln in p.stdout.splitlines():
        if ln.startswith('out_time_us='):
            try:
                last = int(ln.split('=')[1]) / 1e6
            except ValueError:
                pass
    tol = db.get_settings()['tolerance_s']
    if s['duration'] and last and s['duration'] - last > max(tol, 1.0) and s['codec']:
        issues.append('contenu manquant (%.0f s sur %.0f s lisibles)' % (s['duration'] - last, s['duration']))
    if p.returncode != 0 and not issues:
        issues.append('lecture interrompue (code %d)' % p.returncode)
    return issues


def enqueue_scan(series_names, level):
    n = 0
    with _scan_lock:
        queued = set(scan_queue)        # liste parcourue une fois : rester rapide sur une grosse bibliotheque
        for name in series_names:
            added = 0
            for r in db.q('SELECT path FROM episodes WHERE series=?', (name,)):
                if r['path'] not in queued:
                    scan_queue.append(r['path'])
                    queued.add(r['path'])
                    added += 1
            if added:
                prev = scan_progress.get(name) or [0, 0]
                scan_progress[name] = [prev[0], prev[1] + added]
                _scan_level[name] = level
                n += added
    return n


def _scan_worker():
    while True:
        rel = None
        with _scan_lock:
            # pool en reconstruction, ou autre lecture en cours sur des disques fragiles : le scan patiente
            if scan_queue and not disks.scan_wait():
                rel = scan_queue.popleft()
                disks.SCANS['n'] += 1
        if rel is None:
            time.sleep(2)
            continue
        row = db.one('SELECT series FROM episodes WHERE path=?', (rel,))
        series = row['series'] if row else group_of(rel)
        try:
            issues = scan_episode(rel, _scan_level.get(series, 'quick'))
        except Exception as e:
            issues = ['scan impossible : %s' % e]
        finally:
            disks.SCANS['n'] -= 1
        row = db.one('SELECT issues FROM episodes WHERE path=?', (rel,))
        if row:
            keep = [i for i in json.loads(row['issues']) if i.get('src') != 'scan']
            new = keep + [{'src': 'scan', 'msg': m} for m in issues]
            db.run('UPDATE episodes SET issues=?,bad=?,scanned_at=? WHERE path=?',
                   (json.dumps(new), 1 if is_bad(new) else 0, time.time(), rel))
            if issues:
                journal.warn('scan', '%s : %s' % (rel, ' | '.join(issues)))
        with _scan_lock:
            pr = scan_progress.get(series)
            if pr:
                pr[0] += 1
                if pr[0] >= pr[1]:
                    scan_progress.pop(series, None)


def start_background():
    n = max(1, int(db.get_settings()['scan']['concurrency']))
    for i in range(n):
        threading.Thread(target=_scan_worker, daemon=True, name='scan-%d' % i).start()

    def loop():
        while True:
            try:
                refresh()
                while probe_pending():
                    pass
            except Exception as e:
                journal.error('system', 'erreur de rafraichissement de la bibliotheque : %s' % e)
            time.sleep(60)
    threading.Thread(target=loop, daemon=True, name='library').start()


def group_complete(key):
    """Serie ou film entierement traite : rien n'est en file, tous les fichiers sont analyses et sains, et chacun
    est soit dans un codec moderne (HEVC/AV1/VP9), soit un original que l'encodage a juge deja compact."""
    eps = db.q('SELECT path, codec, probe, bad FROM episodes WHERE series=?', (key,))
    if not eps:
        return False, 'aucun fichier connu'
    active = '(' + ','.join("'%s'" % a for a in config.ACTIVE) + ')'
    if db.one('SELECT 1 FROM jobs WHERE series=? AND status IN %s' % active, (key,)):
        return False, 'des encodages sont encore en file'
    left = 0
    kept = config.kept_codecs(db.get_settings())
    last = None         # dernier etat de job par fichier, lu en une seule requete et seulement s'il sert
    for e in eps:
        if e['probe'] is None:
            return False, 'des fichiers ne sont pas encore analyses'
        if e['bad']:
            return False, 'des fichiers defectueux restent'
        if (e['codec'] or '') in kept:
            continue
        if last is None:
            last = {r['path']: r['status'] for r in db.q(
                'SELECT j.path, j.status FROM jobs j JOIN (SELECT MAX(id) m FROM jobs WHERE path IN '
                '(SELECT path FROM episodes WHERE series=?) GROUP BY path) x ON x.m=j.id', (key,))}
        if last.get(e['path']) != 'skipped':
            left += 1
    if left:
        return False, '%d fichier(s) pas encore en HEVC' % left
    return True, ''


# ------------------------------------------------------------------ doublons (hub 1.36.0)
# Rapport seulement : rien n'est jamais supprime ni deplace. On prefere signaler un faux doublon qu'en manquer un vrai :
# chaque groupe dit pourquoi il est la, et c'est l'utilisateur qui decide.
_EP = re.compile(r'(?i)(?<![a-z0-9])s(\d{1,3})[ ._-]*(e\d{1,4}(?:[ ._]*-?[ ._]*e\d{1,4}|-\d{1,4}(?![0-9p]))*)')
_EP_X = re.compile(r'(?i)(?<![0-9])(\d{1,2})x(\d{2,3})(?![0-9])')
_YEAR = re.compile(r'[\(\[ ._-]((?:19|20)\d{2})[\)\] ._-]?')


def _norm_title(name):
    name = re.sub(r'[\(\[]\s*(?:19|20)\d{2}\s*[\)\]]', ' ', str(name))
    name = re.sub(r'(?i)\b(the|le|la|les)\b', ' ', name)
    return re.sub(r'[^a-z0-9]+', ' ', name.lower()).strip()


def episode_numbers(filename):
    """{(saison, episode), ...} lus dans un nom de fichier : S01E02, S01E02E03, S01E02-E03, s1e2, 1x02."""
    out = set()
    m = _EP.search(filename)
    if m:
        s = int(m.group(1))
        nums = [int(n) for n in re.findall(r'\d+', m.group(2))]
        if len(nums) == 2 and '-' in m.group(2) and nums[1] > nums[0] and nums[1] - nums[0] < 10:
            nums = list(range(nums[0], nums[1] + 1))       # S01E02-E04 : 2, 3 et 4
        out.update((s, e) for e in nums)
    else:
        m = _EP_X.search(filename)
        if m:
            out.add((int(m.group(1)), int(m.group(2))))
    return out


def duplicates():
    """Groupes de fichiers en double probable, du plus de place perdue au moins."""
    rows = db.q('SELECT path, series, size, codec, probe FROM episodes')
    info = {}
    for r in rows:
        p = json.loads(r['probe']) if r['probe'] else {}
        info[r['path']] = {'path': r['path'], 'name': display(r['path']), 'group': display(r['series']),
                           'movie': is_movie(r['path']), 'size': r['size'] or 0, 'codec': r['codec'] or '',
                           'height': p.get('height'), 'duration': p.get('duration') or 0}
    groups, films = {}, {}

    def add(key, reason, path):
        g = groups.setdefault(key, {'reason': reason, 'paths': set()})
        g['paths'].add(path)

    for f in info.values():
        base = os.path.basename(f['path'])
        if not f['movie']:
            title = _norm_title(f['group'])
            for s, e in episode_numbers(base):
                # meme titre de serie (annee et ponctuation ignorees) : couvre aussi deux dossiers pour une serie
                add(('ep', title, s, e), 'S%02dE%02d present plusieurs fois' % (s, e), f['path'])
        else:
            # le film lui-meme, pas ses bonus : 40 min au moins (ou duree inconnue d'un gros fichier)
            if f['duration'] >= 2400 or (not f['duration'] and f['size'] > 2 * 10 ** 9):
                y = _YEAR.search(f['group'] + ' ')
                films.setdefault(_norm_title(f['group']), []).append((y.group(1) if y else '', f['path']))
        if f['size'] and f['duration']:
            add(('same', f['size'], round(f['duration'])), 'fichiers identiques (meme taille et meme duree)',
                f['path'])
    for title, lst in films.items():
        years = {y for y, _ in lst if y} or {''}
        for y in years:     # meme titre et meme annee ; un dossier sans annee va avec chacune (pas de doublon manque)
            for yy, p in lst:
                if yy in (y, ''):
                    add(('movie', title, y), 'meme film en plusieurs fichiers ou dossiers', p)
    out, seen = [], set()
    for key, g in groups.items():
        paths = sorted(g['paths'])
        if len(paths) < 2:
            continue
        sig = tuple(paths)
        if sig in seen:
            continue
        seen.add(sig)
        files = sorted((info[p] for p in paths), key=lambda x: -x['size'])
        out.append({'reason': g['reason'], 'group': files[0]['group'], 'files': files,
                    'wasted': sum(x['size'] for x in files[1:])})
    out.sort(key=lambda g: (-g['wasted'], g['group'].lower()))
    return out
