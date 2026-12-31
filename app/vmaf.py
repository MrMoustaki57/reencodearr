"""Controle de qualite VMAF sur un echantillon (hub 1.33.0).

Un fichier sur vmaf.every (tous par defaut depuis le hub 1.50.0) est compare a son original avant le remplacement, sur un extrait de
vmaf.seconds secondes pris aux deux cinquiemes du fichier. Le score (0 a 100, 93 et plus = differences invisibles
en pratique) est garde dans jobs.vmaf, note au Journal et resume dans le bilan de la semaine. Sous vmaf.min_score,
le fichier est reencode une fois en meilleure qualite (jobs.retry_better), puis l'original est conserve si vmaf.keep_below est actif ; sinon on remplace quand meme et on previent.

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
TIMEOUT_S = 180         # par commande, pour un extrait de 20 s (30 s environ en temps normal)
_AVAILABLE = {}


def conf():
    return db.get_settings().get('vmaf') or {}


def limit(length):
    """Temps maximal d'une commande : les verifications passent une par une, une mesure figee retient toute la file."""
    return max(TIMEOUT_S, 9 * float(length or 0))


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


THUMB_W, THUMB_H = 48, 27       # vignettes grises du calage : assez pour reconnaitre une image, rapides a comparer
ALIGN_WIN = 48                  # fenetre comparee (une image sur trois)
POSITIONS = (0.4, 0.6, 0.2)     # extrait suivant si le precedent n'est pas comparable (images perdues au milieu)


def _thumbs(path, start, length):
    """Toutes les images de l'extrait, en vignettes grises (liste de bytes) ; [] si l'extraction echoue.
    TimeoutExpired remonte : une lecture trop lente ne doit pas faire comparer des images mal calees."""
    cmd = [FFMPEG, '-hide_banner', '-nostdin', '-loglevel', 'error', '-ss', str(start), '-t', str(length)] \
        + library.LOCAL_ONLY + ['-i', path, '-map', '0:v:0', '-fps_mode', 'passthrough',
                                '-vf', 'scale=%d:%d:flags=area,format=gray' % (THUMB_W, THUMB_H), '-f', 'rawvideo', '-']
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=limit(length))
    except OSError:
        return []
    n = THUMB_W * THUMB_H
    return [r.stdout[i:i + n] for i in range(0, len(r.stdout) - n + 1, n)] if r.returncode == 0 else []


def _diff(a, b):
    return sum(abs(x - y) for x, y in zip(a, b)) / len(a)


def _window(frames, lo, hi, w):
    """Debut de la fenetre de w images la plus mouvementee entre lo et hi : un plan fixe ne permet pas de caler."""
    move = [_diff(frames[i], frames[i + 1]) for i in range(lo, hi - 1)]
    best = max(range(0, max(1, len(move) - w + 1), max(1, w // 4)), key=lambda i: sum(move[i:i + w]))
    return lo + best


def align(enc, orig):
    """Decalage s tel que l'image i du fichier encode correspond a l'image i + s de l'original, ou None si les deux
    extraits ne se suivent pas image par image. Le meme instant demande aux deux fichiers ne donne pas toujours la
    meme image (MP4 et TS dont la video demarre apres le son, horodatages arrondis du MKV) : un decalage d'une seule
    image faisait tomber la note d'un fichier sain de 95 a 60."""
    n = min(len(enc), len(orig))
    w = min(ALIGN_WIN, n // 3)
    if w < 8:
        return 0
    picks = range(0, w, 3)

    def cost(i0, k):
        return sum(_diff(enc[i0 + i], orig[k + i]) for i in picks) / len(picks)

    # une fenetre du milieu de l'encode, cherchee dans tout l'extrait de l'original : un TS peut se positionner a plus
    # de 2 s de l'instant demande
    i0 = min(_window(enc, n // 3, max(n // 3 + w, 2 * n // 3), w), len(enc) - w)
    c = {k - i0: cost(i0, k) for k in range(len(orig) - w + 1)}
    low = min(c.values())
    if low > max(3.0, sorted(c.values())[len(c) // 2] / 2):
        return None         # rien ne ressemble nettement a cette fenetre
    s = min((x for x in c if c[x] <= low * 1.05 + 0.02), key=abs)
    # le debut et la fin de la partie commune doivent donner le meme decalage : sinon des images manquent dans l'un
    # des deux fichiers et la suite serait comparee a cote
    first, last = max(0, -s), min(len(enc), len(orig) - s) - w
    if last - first < w:
        return None
    for i in (first, last):
        near = [cost(i, i + x) for x in range(s - 6, s + 7) if 0 <= i + x <= len(orig) - w]
        if cost(i, i + s) > min(near) * 1.3 + 0.3:
            return None
    return s


def graph(metric, by_number):
    """Filtre de comparaison : [0] = encode (distordu), [1] = original (reference), meme taille et meme format de
    pixels. by_number : images appariees par leur numero (extraits deja cales), et non par leur horodatage."""
    if by_number:           # deja a la meme taille ; sans scale2ref, qui perd les dernieres images (ffmpeg 7.1)
        return '[0:v:0]settb=1/25,setpts=N[d];[1:v:0]settb=1/25,setpts=N[r];[d][r]' + metric
    pre = 'setpts=PTS-STARTPTS'
    return ('[0:v:0]%s,format=yuv420p10le[d];[1:v:0]%s,format=yuv420p10le[r];'
            '[d][r]scale2ref=flags=bicubic[d2][r2];[d2][r2]%s' % (pre, pre, metric))


def compare(encoded, original, start, length, metric, shift=None, frames=0):
    """Lance la comparaison ; renvoie (reussie, stderr). TimeoutExpired si elle depasse limit(length).

    Extraits cales : chaque fichier est decode par son propre ffmpeg, qui ecrit exactement frames images dans un tube ;
    un troisieme lit les deux tubes. Un seul ffmpeg avec les deux fichiers et trim se figeait environ une fois sur 17
    (ffmpeg 7.1 : un decodeur attend pour toujours un filtre deja termine) et perdait les dernieres images."""
    base = [FFMPEG, '-hide_banner', '-nostdin', '-loglevel', 'error']
    lim = limit(length)
    if shift is None:
        cut = ['-ss', str(start), '-t', str(length)] + library.LOCAL_ONLY
        r = subprocess.run(base[:3] + ['-loglevel', 'info' if metric == 'ssim' else 'error'] + cut + ['-i', encoded]
                           + cut + ['-i', original, '-lavfi', graph(metric, False), '-f', 'null', '-'],
                           capture_output=True, text=True, timeout=lim)
        return r.returncode == 0, r.stderr or ''
    v = next((x for x in (library.ffprobe(original) or {}).get('streams') or [] if x.get('codec_type') == 'video'), {})
    if not v.get('width') or not v.get('height'):
        return False, 'taille de l original illisible'
    size = 'scale=%d:%d:flags=bicubic,' % (v['width'], v['height'])     # sans effet si la taille est deja la bonne
    procs, pipes = [], []
    try:
        for path, first in ((encoded, max(0, -shift)), (original, max(0, shift))):
            p = subprocess.Popen(base + ['-ss', str(start), '-t', str(length)] + library.LOCAL_ONLY + [
                '-i', path, '-map', '0:v:0', '-fps_mode', 'passthrough', '-vf',
                'trim=start_frame=%d,settb=1/25,setpts=N,%sformat=yuv420p10le,setsar=1' % (first, size), '-frames:v', str(frames),
                '-strict', '-1', '-f', 'yuv4mpegpipe', '-'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL)
            procs.append(p)
            pipes.append(p.stdout)
        cmd = base[:3] + ['-loglevel', 'info' if metric == 'ssim' else 'error']
        for f in pipes:
            cmd += ['-protocol_whitelist', 'pipe', '-f', 'yuv4mpegpipe', '-i', 'pipe:%d' % f.fileno()]
        m = subprocess.Popen(cmd + ['-lavfi', graph(metric, True), '-f', 'null', '-'], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
                             pass_fds=[f.fileno() for f in pipes])
        procs.append(m)
        for f in pipes:
            f.close()               # seul le troisieme lit : s'il s'arrete, les deux autres s'arretent aussi
        _, err = m.communicate(timeout=lim)
        ok = m.returncode == 0
        for p in procs[:2]:
            ok = p.wait(timeout=30) == 0 and ok
        return ok, err or ''
    finally:
        for p in procs:
            if p.poll() is None:
                p.kill()
                p.wait()


def _extract_at(duration, seconds, pos):
    start, length = excerpt(duration, seconds)
    if start:
        start = round(max(0.0, min(float(duration) * pos, float(duration) - length - 5)), 1)
    return start, length


def score(original, encoded, duration, c=None):
    """Score VMAF moyen de l'extrait (float), ou None si la mesure est impossible. Une mesure trop longue (disques
    ralentis) est refaite une fois."""
    c = c or conf()
    for again in (True, False):
        try:
            return _score(original, encoded, duration, c)
        except subprocess.TimeoutExpired as e:
            journal.warn('vmaf', 'mesure trop longue sur %s (plus de %.0f s)%s' % (
                os.path.basename(encoded), e.timeout, ' : nouvel essai' if again else ''))
    return None


def _score(original, encoded, duration, c):
    name = os.path.basename(encoded)
    shift, frames, seen = None, 0, []
    for pos in POSITIONS:
        start, length = _extract_at(duration, c.get('seconds'), pos)
        if start in seen:
            continue
        seen.append(start)
        enc, orig = _thumbs(encoded, start, length), _thumbs(original, start, length)
        if min(len(enc), len(orig)) < 10:       # vignettes impossibles : comparaison par horodatage, comme avant
            shift = None
            break
        shift = align(enc, orig)
        if shift is not None:
            frames = min(len(enc) - max(0, -shift), len(orig) - max(0, shift))
            break
    else:
        journal.warn('vmaf', 'mesure impossible sur %s : images de l original et du resultat impossibles a caler' % name)
        return None
    fd, log = tempfile.mkstemp(prefix='vmaf-', suffix='.json')
    os.close(fd)
    try:
        metric = 'libvmaf=n_subsample=2:n_threads=%d:log_fmt=json:log_path=%s' % (
            max(1, min(8, (os.cpu_count() or 2) // 2)), log.replace(':', r'\:'))
        ok, err = compare(encoded, original, start, length, metric, shift, frames)
        if not ok:
            journal.warn('vmaf', 'mesure impossible sur %s : %s' % (name, err.strip()[-200:]))
            return None
        with open(log) as f:
            data = json.load(f)
        return round(float(data['pooled_metrics']['vmaf']['mean']), 2)
    except subprocess.TimeoutExpired:
        raise
    except Exception as e:      # jamais d'echec du remplacement a cause de la mesure
        journal.warn('vmaf', 'mesure impossible sur %s : %s' % (name, str(e)[:200]))
        return None
    finally:
        try:
            os.remove(log)
        except OSError:
            pass


def wants_captures(job_id, value, c=None):
    """Captures avant / apres : pour chaque fichier mesure tant que c'est un echantillon ; quand tous les fichiers sont
    mesures, seulement 1 sur 20 et ceux qui sont sous le minimum."""
    c = c or conf()
    try:
        return int(c.get('every') or 0) != 1 or job_id % 20 == 0 or value < float(c.get('min_score') or 0)
    except (TypeError, ValueError):
        return True


RECHECK = 20            # le hub refait lui-meme une note de PC sur 20, pour verifier que les deux mesures se valent
RECHECK_GAP = 2.0


def ask_pc(j, host):
    """Demander la note au PC qui encode ? Case « Controler la qualite sur ce PC » du host, cochee par defaut."""
    from . import agents
    return bool((j['better'] or wanted(j['id'])) and agents.policy(host)['vmaf_here'])


def _trusted(job_id, pc, low):
    """La note du PC suffit, sauf note basse (elle fait reencoder ou refuser le fichier) et un fichier sur RECHECK."""
    return pc is not None and pc >= low and job_id % RECHECK != 0


def check(job_id, original, encoded, duration, force=False, pc=None):
    """Pour finalize : (score ou None, raison de garder l'original ou None). force : second essai d'un fichier mal
    note, toujours mesure. pc : note deja mesuree par le PC qui a encode."""
    c = conf()
    if not (force or wanted(job_id, c)):
        return None, None
    try:
        low = float(c.get('min_score') or 0)
    except (TypeError, ValueError):
        low = 0
    by = ''
    if _trusted(job_id, pc, low):
        s, by = pc, ' (mesure sur le PC)'
    elif not available():
        s = pc
    else:
        s = score(original, encoded, duration, c)
        if s is None:
            s = pc
        elif pc is not None and abs(s - pc) > RECHECK_GAP:
            journal.warn('vmaf', '%s : note du PC %.1f, note du hub %.1f ; celle du hub est gardee' % (
                os.path.basename(original), pc, s))
    if s is None and not available():
        return None, None
    if s is None:
        journal.warn('vmaf', '%s : remplace SANS note de qualite, a verifier a l oeil%s' % (
            os.path.basename(original), ' (original garde en quarantaine)'
            if db.get_settings()['replace_mode'] == 'quarantine' else ''))
        return None, None
    name = os.path.basename(original)
    if low and s < low:
        if c.get('keep_below', True):
            return s, 'qualite insuffisante (VMAF %.1f, minimum %.0f), l original est conserve' % (s, low)
        journal.warn('vmaf', '%s : VMAF %.1f sous le minimum %.0f (remplace quand meme)' % (name, s, low))
    else:
        journal.info('vmaf', '%s : VMAF %.1f%s' % (name, s, by))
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
