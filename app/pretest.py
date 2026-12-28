"""Test de la source avant l'encodage (hub 1.40.0).

Les vieux fichiers (DVD .avi, MPEG-2, WMV, son MP3/MP2...) sont parfois abimes : son MP3 « Header missing », piste
audio tronquee. L'agent les encodait plusieurs minutes pour un refus a la verification (duree differente...). Le hub
decode d'avance, en arriere-plan, l'audio des prochains fichiers « a risque » de la file (lecture seule, un fichier a
la fois, priorite basse : le pool DATA2 n'a plus de redondance, on ne relit pas tout). Un fichier illisible, dont
l'audio s'arrete bien avant la fin ou qui accumule les erreurs de decodage passe en echec « source abimee » sans
occuper de GPU. « Relancer » depuis l'onglet Echecs l'encode quand meme (pas de nouveau test).

Fichiers troues (hub 1.47.0) : importes avant la fin du telechargement, ils ont la bonne taille et souvent la bonne
duree, mais des morceaux entiers ne sont que des zeros. Le resultat passerait les controles et l'original serait efface.
Ce test-la vaut pour tous les fichiers, meme relances, et est refait juste avant de remplacer l'original.
"""
import json
import os
import re
import subprocess
import threading
import time

from . import config, db, disks, journal, library

LOOKAHEAD = 30          # prochains fichiers de la file examines
MAX_ERRORS = 50         # lignes d'erreur de decodage tolerees
MIN_RATIO = 0.9         # l'audio doit couvrir au moins 90 % de la duree annoncee
TIMEOUT_S = 600
RISKY_EXT = ('.avi', '.mpg', '.mpeg', '.vob', '.ts', '.m2ts', '.wmv', '.asf', '.flv', '.divx', '.xvid', '.rm',
             '.rmvb', '.3gp')
RISKY_VIDEO = ('mpeg4', 'msmpeg4v1', 'msmpeg4v2', 'msmpeg4v3', 'mpeg2video', 'mpeg1video', 'wmv1', 'wmv2', 'wmv3',
               'vc1', 'flv1', 'rv30', 'rv40', 'h263')
RISKY_AUDIO = ('mp3', 'mp2', 'wmav1', 'wmav2', 'wmapro', 'cook', 'pcm_u8')
HOLE_BLOCK = 4096
HOLE_SAMPLES = 300
HOLE_SPACE = 0.97       # espace occupe / taille : au-dessus, aucun trou possible au-dela de 3 %
HOLE_MIN = 0.02         # part de blocs vides a partir de laquelle la source est refusee
HOLE_READS = 10         # fichiers suspects lus par passage
STATS = {'tested': 0, 'bad': 0, 'last': ''}


def suspect(st):
    """Le fichier occupe-t-il moins de place que sa taille ? Sinon, aucun trou : inutile de le lire."""
    blocks = getattr(st, 'st_blocks', None)
    return bool(st.st_size) and (blocks is None or blocks * 512 < st.st_size * HOLE_SPACE)


def may_read():
    """Lectures supplementaires permises : pas de reconstruction du pool, et dans les horaires des disques fragiles."""
    s = db.get_settings()
    f = disks.fragile(s)
    return not disks.pool_hold(s) and not (f and not disks.in_hours(f.get('hours')))


def holes(path, st=None):
    """Part (0 a 1) du fichier faite de blocs entierement vides. L'espace occupe sur le disque suffit a ecarter presque
    tous les fichiers sans rien lire ; il ne condamne pas a lui seul, car le NAS compresse : des blocs repartis dans
    tout le fichier sont alors lus."""
    st = st or os.stat(path)
    if not suspect(st):
        return 0.0
    size = st.st_size
    total = max(1, size // HOLE_BLOCK)
    n = min(HOLE_SAMPLES, total)
    empty, zero = 0, bytes(HOLE_BLOCK)
    with open(path, 'rb', buffering=0) as f:
        for i in range(n):
            f.seek(total * i // n * HOLE_BLOCK)
            data = f.read(HOLE_BLOCK)
            empty += data == zero[:len(data)]
    share = empty / n
    return share if share >= HOLE_MIN else 0.0


def holes_text(share):
    return 'environ %d %% du contenu manque (morceaux vides dans le fichier)' % round(100 * share)


def holes_reason(path, st=None):
    """Raison « source abimee » si le fichier est troue, sinon None."""
    share = holes(path, st)
    return 'source abimee : ' + holes_text(share) if share else None


def _refuse(job_id, path, why):
    db.run("UPDATE jobs SET status='failed',error=?,finished=?,pretest=0 WHERE id=? AND status='queued'",
           (why, time.time(), job_id))
    if db.one('SELECT status FROM jobs WHERE id=?', (job_id,))['status'] != 'failed':
        return 0
    STATS['bad'] += 1
    STATS['last'] = path
    journal.warn('queue', 'job %d (%s) : %s, non distribue' % (job_id, os.path.basename(path), why))
    return 1


def holes_once():
    """Cherche les fichiers troues dans toute la file : un stat par fichier, et quelques blocs lus pour les suspects.
    Renvoie le nombre de sources refusees."""
    if not may_read():
        return 0
    clean, bad, reads = [], 0, 0
    for r in db.q("SELECT id, path FROM jobs WHERE status='queued' AND holes IS NULL ORDER BY urgent DESC, batch, id"):
        p = library.abs_path(r['path'])
        try:
            st = os.stat(p)
            if suspect(st):
                if reads >= HOLE_READS:
                    continue            # au prochain passage
                reads += 1
            why = holes_reason(p, st)
        except OSError:
            continue                    # absent ou illisible : dit au moment de l'encodage
        if why:
            bad += _refuse(r['id'], r['path'], why)
        else:
            clean.append((r['id'],))
    if clean:
        with db.tx() as c:
            c.executemany('UPDATE jobs SET holes=0 WHERE id=?', clean)
    return bad


def risky(path, probe):
    """Fichier a tester : vieux conteneur, ou vieux codec video / audio."""
    if os.path.splitext(path)[1].lower() in RISKY_EXT:
        return True
    p = probe or {}
    if (p.get('codec') or '') in RISKY_VIDEO:
        return True
    return any(c in RISKY_AUDIO for c in (p.get('acodecs') or []))


def decode_check(path, duration):
    """None si l'audio se decode jusqu'au bout, sinon la raison."""
    cmd = [config.FFMPEG, '-hide_banner', '-nostdin', '-v', 'error'] + library.LOCAL_ONLY + ['-i', path, '-map', '0:a?', '-vn', '-sn',
           '-f', 'null', '-progress', 'pipe:1', '-']
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S,
                           preexec_fn=(lambda: os.nice(10)) if hasattr(os, 'nice') else None)
    except subprocess.TimeoutExpired:
        return None                     # trop long : on laisse l'agent essayer
    except OSError:
        return None
    errors = [ln for ln in (r.stderr or '').splitlines() if ln.strip()]
    if r.returncode != 0:
        return 'source abimee : illisible (%s)' % (errors[-1][:120] if errors else 'code %d' % r.returncode)
    t = [int(x) for x in re.findall(r'out_time_us=(\d+)', r.stdout or '')]
    reached = (t[-1] / 1e6) if t else 0
    if duration and reached and reached < duration * MIN_RATIO:
        return 'source abimee : le son s arrete a %d min sur %d (%d erreur(s) de decodage)' % (
            reached // 60, duration // 60, len(errors))
    if len(errors) > MAX_ERRORS:
        first = re.sub(r'^\[[^\]]+\]\s*', '', errors[0])[:80]
        return 'source abimee : %d erreurs de decodage audio (%s)' % (len(errors), first)
    return None


def real_end(path):
    """Instant (s) ou s'arrete reellement le contenu du fichier, lu sans decoder (copie vers null). Certaines sources
    annoncent 23 min dans leur en-tete mais s'arretent a 18 min 49 : le resultat, fidele, parait alors trop court.
    None si la lecture echoue ou prend trop de temps."""
    cmd = [config.FFMPEG, '-hide_banner', '-nostdin', '-v', 'error'] + library.LOCAL_ONLY + ['-i', path, '-map', '0:v?', '-map', '0:a?',
           '-c', 'copy', '-f', 'null', '-progress', 'pipe:1', '-']
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S,
                           preexec_fn=(lambda: os.nice(10)) if hasattr(os, 'nice') else None)
    except (subprocess.TimeoutExpired, OSError):
        return None
    t = [int(x) for x in re.findall(r'out_time_us=(\d+)', r.stdout or '')]
    return (t[-1] / 1e6) if t else None


def truncated(path, announced, got, tolerance):
    """Raison « source abimee » si la source s'arrete en fait la ou s'arrete le resultat, sinon None."""
    end = real_end(path)
    if end and announced - end > tolerance and abs(end - got) <= max(tolerance, 2):
        return 'source abimee : le fichier s arrete a %d min %02d sur %d min annoncees (le resultat est fidele)' % (
            end // 60, end % 60, announced // 60)
    return None


def run_once():
    """Teste les prochains fichiers a risque de la file. Renvoie le nombre de sources abimees trouvees."""
    s = db.get_settings()
    # disques fragiles ou pool en reconstruction : pas de lecture supplementaire des sources
    if not s.get('pretest', True) or disks.fragile(s) or disks.pool_hold(s):
        return 0
    rows = db.q("SELECT j.id, j.path, e.probe FROM jobs j JOIN episodes e ON e.path=j.path "
                "WHERE j.status='queued' AND j.pretest IS NULL ORDER BY j.urgent DESC, j.batch, j.id LIMIT ?",
                (LOOKAHEAD,))
    bad = 0
    for r in rows:
        probe = json.loads(r['probe'] or '{}')
        if not risky(r['path'], probe):
            db.run('UPDATE jobs SET pretest=1 WHERE id=?', (r['id'],))
            continue
        why = decode_check(library.abs_path(r['path']), probe.get('duration') or 0)
        STATS['tested'] += 1
        if why is None:
            db.run('UPDATE jobs SET pretest=1 WHERE id=?', (r['id'],))
            continue
        bad += _refuse(r['id'], r['path'], why)
    return bad


def loop():
    time.sleep(60)
    while True:
        try:
            holes_once()
            run_once()
        except Exception as e:
            journal.error('system', 'test des sources : %s' % e)
        time.sleep(120)


def start_background():
    threading.Thread(target=loop, daemon=True, name='pretest').start()
