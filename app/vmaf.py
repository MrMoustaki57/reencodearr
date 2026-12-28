"""Controle de qualite VMAF sur un echantillon (hub 1.33.0).

Un fichier sur vmaf.every (par defaut 1 sur 20) est compare a son original avant le remplacement, sur un extrait de
vmaf.seconds secondes pris aux deux cinquiemes du fichier. Le score (0 a 100, 93 et plus = differences invisibles
en pratique) est garde dans jobs.vmaf, note au Journal et resume dans le bilan de la semaine. Sous vmaf.min_score,
l'original est conserve si vmaf.keep_below est actif ; sinon on remplace quand meme et on previent.

Le ffmpeg de Debian n'a pas libvmaf : l'image du hub embarque un ffmpeg statique a part (FFMPEG_VMAF). Sans lui, le
controle est simplement saute ; une erreur de mesure ne bloque jamais un remplacement.
"""
import json
import os
import shutil
import subprocess
import tempfile
import time

from . import config, db, journal, library

FFMPEG = os.environ.get('FFMPEG_VMAF', '/usr/local/bin/ffmpeg-vmaf')
TIMEOUT_S = 900
_AVAILABLE = {}


def conf():
    return db.get_settings().get('vmaf') or {}


def available():
    """libvmaf present dans le ffmpeg dedie ? (resultat garde en memoire)"""
    if FFMPEG not in _AVAILABLE:
        try:
            out = subprocess.run([FFMPEG, '-hide_banner', '-filters'], capture_output=True, text=True, timeout=30)
            _AVAILABLE[FFMPEG] = ' libvmaf ' in out.stdout
        except (OSError, subprocess.SubprocessError):
            _AVAILABLE[FFMPEG] = False
    return _AVAILABLE[FFMPEG]


def wanted(job_id, c=None):
    c = c or conf()
    try:
        every = int(c.get('every') or 0)
    except (TypeError, ValueError):
        return False
    return every > 0 and job_id % every == 0


def excerpt(duration, seconds):
    """(debut, longueur) de l'extrait : aux deux cinquiemes, ou tout le fichier s'il est court."""
    seconds = max(5.0, float(seconds or 20))
    duration = float(duration or 0)
    if duration <= seconds + 10:
        return 0.0, duration or seconds
    return round(min(duration * 0.4, duration - seconds - 5), 1), seconds


def score(original, encoded, duration, c=None):
    """Score VMAF moyen de l'extrait (float), ou None si la mesure est impossible."""
    c = c or conf()
    start, length = excerpt(duration, c.get('seconds'))
    fd, log = tempfile.mkstemp(prefix='vmaf-', suffix='.json')
    os.close(fd)
    try:
        # [0] = encode (distordu), [1] = original (reference) ; meme taille et meme format de pixels pour libvmaf
        graph = ('[0:v:0]setpts=PTS-STARTPTS,format=yuv420p10le[d];[1:v:0]setpts=PTS-STARTPTS,format=yuv420p10le[r];'
                 '[d][r]scale2ref=flags=bicubic[d2][r2];'
                 '[d2][r2]libvmaf=n_subsample=2:n_threads=%d:log_fmt=json:log_path=%s' % (
                     max(1, min(8, (os.cpu_count() or 2) // 2)), log.replace(':', r'\:')))
        cmd = [FFMPEG, '-hide_banner', '-nostdin', '-loglevel', 'error',
               '-ss', str(start), '-t', str(length)] + library.LOCAL_ONLY + ['-i', encoded,
               '-ss', str(start), '-t', str(length)] + library.LOCAL_ONLY + ['-i', original,
               '-lavfi', graph, '-f', 'null', '-']
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=TIMEOUT_S)
        if r.returncode != 0:
            journal.warn('vmaf', 'mesure impossible sur %s : %s' % (os.path.basename(encoded),
                                                                    (r.stderr or '').strip()[-200:]))
            return None
        with open(log) as f:
            data = json.load(f)
        return round(float(data['pooled_metrics']['vmaf']['mean']), 2)
    except Exception as e:      # jamais d'echec du remplacement a cause de la mesure
        journal.warn('vmaf', 'mesure impossible sur %s : %s' % (os.path.basename(encoded), str(e)[:200]))
        return None
    finally:
        try:
            os.remove(log)
        except OSError:
            pass


def check(job_id, original, encoded, duration):
    """Pour finalize : (score ou None, raison de garder l'original ou None)."""
    c = conf()
    if not wanted(job_id, c) or not available():
        return None, None
    s = score(original, encoded, duration, c)
    if s is None:
        return None, None
    try:
        low = float(c.get('min_score') or 0)
    except (TypeError, ValueError):
        low = 0
    name = os.path.basename(original)
    if low and s < low:
        if c.get('keep_below', True):
            return s, 'qualite insuffisante (VMAF %.1f, minimum %.0f), l original est conserve' % (s, low)
        journal.warn('vmaf', '%s : VMAF %.1f sous le minimum %.0f (remplace quand meme)' % (name, s, low))
    else:
        journal.info('vmaf', '%s : VMAF %.1f' % (name, s))
    return s, None


# ------------------------------------------------------------------ captures avant / apres (hub 1.40.0)
CAPTURE_DIR = os.path.join(config.DATA_DIR, 'captures')
CAPTURE_POS = (0.2, 0.5, 0.8)
CAPTURE_KEEP_S = 30 * 86400


def captures(job_id, original, encoded, duration):
    """3 images de l'original et du resultat, aux memes instants, pour les fichiers mesures par VMAF. Prises juste
    apres la mesure (l'original disparait au remplacement) ; quelques secondes, jamais bloquant. Renvoie le nombre
    d'images ecrites."""
    d = os.path.join(CAPTURE_DIR, str(int(job_id)))
    os.makedirs(d, exist_ok=True)
    n = 0
    for i, pos in enumerate(CAPTURE_POS, 1):
        t = round(float(duration or 0) * pos, 1)
        for tag, src in (('o', original), ('e', encoded)):
            out = os.path.join(d, '%s%d.jpg' % (tag, i))
            try:
                r = subprocess.run([config.FFMPEG, '-hide_banner', '-nostdin', '-v', 'error', '-y', '-ss', str(t)]
                                   + library.LOCAL_ONLY + ['-i', src, '-frames:v', '1', '-vf', 'scale=640:-2', '-q:v', '4', out],
                                   capture_output=True, timeout=120)
                n += r.returncode == 0 and os.path.exists(out)
            except (OSError, subprocess.SubprocessError):
                pass
    if not n:
        shutil.rmtree(d, ignore_errors=True)
    purge_captures()
    return n


def capture_list(job_id):
    d = os.path.join(CAPTURE_DIR, str(int(job_id)))
    try:
        return sorted(f for f in os.listdir(d) if f.endswith('.jpg'))
    except OSError:
        return []


def purge_captures(now=None):
    """Efface les captures de plus de 30 jours."""
    now = now or time.time()
    try:
        names = os.listdir(CAPTURE_DIR)
    except OSError:
        return 0
    n = 0
    for name in names:
        p = os.path.join(CAPTURE_DIR, name)
        try:
            if now - os.path.getmtime(p) > CAPTURE_KEEP_S:
                shutil.rmtree(p, ignore_errors=True)
                n += 1
        except OSError:
            pass
    return n


def summary(since):
    """{'n', 'avg', 'min', 'low'} des mesures depuis since (pour le bilan et l'interface)."""
    c = conf()
    try:
        low = float(c.get('min_score') or 0)
    except (TypeError, ValueError):
        low = 0
    r = db.one('SELECT COUNT(*) n, AVG(vmaf) avg, MIN(vmaf) mn, SUM(CASE WHEN vmaf<? THEN 1 ELSE 0 END) low '
               'FROM jobs WHERE vmaf IS NOT NULL AND finished>?', (low, since))
    return {'n': r['n'] or 0, 'avg': round(r['avg'], 1) if r['avg'] is not None else None,
            'min': round(r['mn'], 1) if r['mn'] is not None else None, 'low': r['low'] or 0}
