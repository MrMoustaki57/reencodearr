#!/usr/bin/env python3
"""Agent Reencodearr : tourne sur une machine Linux ou Windows avec GPU NVIDIA (NVENC) ou Intel (Quick Sync).

Aucune dependance hors bibliotheque standard. L'agent se connecte au hub (il n'ouvre aucun port) :
  - il envoie regulierement l'etat de ses GPU ;
  - un worker par GPU coche dans le hub demande un episode ; le hub en attribue un seul a un seul agent ;
  - il telecharge la source, encode en HEVC (NVENC, Quick Sync ou CPU), controle le resultat, le renvoie au hub.

Identifiants des GPU (slots) : l'index nvidia-smi ('0', '1'...) pour NVIDIA, 'qsv' pour le GPU Intel integre ou
Arc (Quick Sync), 'cpu' pour l'encodage logiciel.

Usage :
  agent.py register --hub URL --code CODE --name NOM --ffmpeg CHEMIN --dir DOSSIER
  agent.py run --dir DOSSIER

Changement d'adresse du hub : le hub donne son adresse publique a chaque heartbeat. Si elle differe de celle que
l'agent utilise, l'agent verifie que la nouvelle adresse repond et reconnait son jeton, puis l'enregistre dans
config.json (et dans run.ps1 / boot.ps1 sous Windows). En secours, sur la machine :
  agent.py set-hub --hub NOUVELLE_URL --dir DOSSIER

Mise a jour (bouton de l'onglet Hosts) : le hub repond {'update': true} au heartbeat ; l'agent ne prend plus de
job, attend la fin de ceux en cours (le hub interrompt les encodages, qui repartent en file), telecharge
agent.py depuis le hub, remplace son propre fichier et redemarre. Sous Windows, il s'arrete et la boucle run.ps1
installee par le script du hub le relance.
"""
import argparse
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

VERSION = '1.7.1'
CFG = {}
STOP = threading.Event()
# ffmpeg ne lit que des fichiers locaux : une source piegee (liste de lecture deguisee en video) ne peut pas lui
# faire ouvrir une adresse reseau depuis cette machine
LOCAL_ONLY = ['-protocol_whitelist', 'file']


def log(msg):
    print(time.strftime('%d/%m %H:%M:%S'), msg, flush=True)


# ------------------------------------------------------------------ dialogue avec le hub
def headers(job=None, **extra):
    h = {'Authorization': 'Bearer ' + CFG.get('token', '')}
    if job and job.get('token'):
        h['X-Job-Token'] = job['token']     # distingue cette reservation d'une reprise du meme job par un autre GPU
    h.update(extra)
    return h


def call(method, path, body=None, timeout=30, job=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(CFG['hub'] + path, data=data, method=method,
                                 headers=headers(job, **{'Content-Type': 'application/json'}))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw) if raw else {}


QSV = 'qsv'          # identifiant du slot Intel Quick Sync
_HAS_NVIDIA = {'v': None}


def gpu_info():
    gpus = []
    try:
        out = subprocess.run(['nvidia-smi', '--query-gpu=index,name,memory.total,memory.used',
                              '--format=csv,noheader,nounits'], capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=15).stdout
        for line in out.strip().splitlines():
            i, name, tot, used = [x.strip() for x in line.split(',')]
            gpus.append({'id': i, 'name': name, 'mem_total': int(tot), 'mem_used': int(used)})
    except Exception:
        pass
    _HAS_NVIDIA['v'] = bool(gpus)
    if qsv_status()[0]:
        gpus.append({'id': QSV, 'name': 'Intel Quick Sync', 'mem_total': 0, 'mem_used': 0})
    gpus.append({'id': 'cpu', 'name': 'Processeur (libx265, lent)', 'mem_total': 0, 'mem_used': 0})
    return gpus


def ffmpeg_has(encoder):
    try:
        out = subprocess.run([CFG['ffmpeg'], '-hide_banner', '-encoders'], capture_output=True, text=True, encoding='utf-8', errors='replace',
                             timeout=15).stdout
        return encoder in out
    except Exception:
        return False


_TESTS = {}             # encodeur -> {'t', 'ok', 'err'}


def encoder_status(encoder):
    """(ok, message) : encode vraiment une image avec cet encodeur materiel. Resultat garde 10 minutes."""
    st = _TESTS.get(encoder)
    if st and time.time() - st['t'] < 600:
        return st['ok'], st['err']
    ok, err = False, ''
    if ffmpeg_has(encoder):
        try:
            p = subprocess.run([CFG['ffmpeg'], '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=c=black:s=256x256',
                                '-frames:v', '1', '-c:v', encoder, '-f', 'null', '-'],
                               capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
            ok = p.returncode == 0
            err = '' if ok else (p.stderr.strip().splitlines() or ['echec'])[-1:][0][:200]
            for line in p.stderr.splitlines():
                if 'minimum required' in line or 'does not support' in line:
                    err = line.split('] ', 1)[-1][:200]
        except Exception as e:
            err = str(e)[:200]
    else:
        err = 'ffmpeg sans encodeur %s' % encoder
    if not ok and encoder == 'hevc_nvenc':
        err = driver_hint(err)
    _TESTS[encoder] = {'t': time.time(), 'ok': ok, 'err': err}
    return ok, err


def nvidia_driver():
    """Version du pilote NVIDIA (« 550.163.01 »), '' si inconnue."""
    try:
        out = subprocess.run(['nvidia-smi', '--query-gpu=driver_version', '--format=csv,noheader'], capture_output=True,
                             text=True, encoding='utf-8', errors='replace', timeout=15).stdout
        return (out.strip().splitlines() or [''])[0].strip()
    except Exception:
        return ''


def driver_hint(err):
    """ffmpeg compile pour un pilote plus recent que celui de la machine (ffmpeg 8.x de BtbN : pilote 570 ou plus) :
    message clair au lieu de « No capable devices found » ou d'une version d'API."""
    m = re.search(r'minimum required Nvidia driver for nvenc is ([0-9.]+)', err)
    if not m:
        return err
    have = nvidia_driver()
    return ('pilote NVIDIA %s trop ancien pour ce ffmpeg (%s ou plus requis) : mettez le pilote a jour ou utilisez '
            'jellyfin-ffmpeg 7 (image agent -ffmpeg7, voir le guide)' % (have or 'installe', m.group(1)))[:200]


def nvenc_status():
    return encoder_status('hevc_nvenc')


_NVENC_CAPS = {}


def _nvenc_try(gpu, extra):
    try:
        p = subprocess.run([CFG['ffmpeg'], '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=c=black:s=256x256',
                            '-frames:v', '1', '-c:v', 'hevc_nvenc', '-gpu', str(gpu)] + extra + ['-f', 'null', '-'],
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=60)
        return p.returncode == 0
    except Exception:
        return True   # dans le doute, on garde le comportement habituel


def nvenc_caps(gpu):
    """Les GPU NVIDIA Pascal (GTX 10xx) et plus anciens n'ont en HEVC ni B-frames ni AQ temporelle : NVENC refuse
    alors tout l'encodage (« No capable devices found »). On teste une image une fois par GPU et on s'en passe."""
    if gpu not in _NVENC_CAPS:
        if not _nvenc_try(gpu, []):
            # NVENC ne marche pas du tout en ce moment (pilote, sessions occupees...) : on ne peut rien conclure sur
            # les options, rien n'est garde et le prochain encodage refera le test
            return {'bframes': True, 'temporal_aq': True}
        caps = {'bframes': _nvenc_try(gpu, ['-bf', '3', '-b_ref_mode', 'middle']),
                'temporal_aq': _nvenc_try(gpu, ['-temporal-aq', '1'])}
        _NVENC_CAPS[gpu] = caps
        missing = [k for k, v in caps.items() if not v]
        if missing:
            log('GPU %s : NVENC HEVC sans %s (NVIDIA Pascal ou plus ancien), encodage sans ces options'
                % (gpu, ', '.join(missing)))
    return _NVENC_CAPS[gpu]


def qsv_status():
    """GPU Intel (Quick Sync) : pilote Intel sous Windows ; sous Linux, /dev/dri et les paquets
    intel-media-va-driver et libmfx-gen1.2 (ou libvpl2)."""
    return encoder_status('hevc_qsv')


def slot_ok(gpu):
    """Le slot peut-il encoder en ce moment ?"""
    if gpu == 'cpu':
        return True
    if gpu == QSV:
        return qsv_status()[0]
    return nvenc_status()[0]


def host_info():
    gpus = gpu_info()
    info = {'gpus': gpus, 'platform': '%s %s' % (platform.system(), platform.release()),
            'version': VERSION, 'ffmpeg': CFG['ffmpeg'], 'self_update': True, 'qsv': qsv_status()[0]}
    if _HAS_NVIDIA['v'] or not info['qsv']:
        # pas de NVIDIA mais Quick Sync qui marche : rien a signaler cote NVENC
        ok, err = nvenc_status()
        info.update(nvenc=ok, nvenc_error=err)
    return info


# ------------------------------------------------------------------ encodage d'un episode
UNKNOWN_CODECS = ('unknown', 'none', '', None)
# sous-titres que le format MKV ne sait pas contenir tels quels : convertis vers un format equivalent
# (le mov_text des MP4 fait sinon echouer tout l'encodage : « Subtitle codec 94213 is not supported »)
MKV_SUB_CONVERT = {'mov_text': 'srt'}
DEFAULT_MAPS = ['-map', '0:v', '-map', '0:a', '-map', '0:s?', '-map', '0:t?']


def ffprobe_path():
    """ffprobe livre avec ffmpeg (meme dossier, Linux comme Windows), sinon celui du PATH."""
    name = 'ffprobe.exe' if os.name == 'nt' else 'ffprobe'
    path = os.path.join(os.path.dirname(CFG['ffmpeg']), name)
    return path if os.path.isfile(path) else name


def stream_maps(src, info=None):
    """Pistes a garder, choisies d'apres ffprobe :
      - les videos du film, sans les jaquettes (attached_pic) : une fois remuxees, celles-ci deviennent des pistes
        video ordinaires et le controle du hub refusait le resultat (« pistes video different (1 -> 5) ») ;
        la 1re video du film passe en tete pour etre la piste encodee (-c:v:0) ;
      - tous les audios ;
      - les sous-titres dont ffmpeg connait le codec : un sous-titre « none » fait echouer tout l'encodage
        (« Subtitle codec none (0) is not supported ») ;
      - les pieces jointes (polices des sous-titres ASS...) qui ont un codec ou un type MIME pour les ecrire.
    Si ffprobe est indisponible, on garde l'ancien choix (tout copier).
    info (dict) recoit 'fps', la cadence de la video encodee, qui sert a la progression (voir run_ffmpeg), et
    'codecs', les options de conversion des sous-titres que le MKV n'accepte pas tels quels (MKV_SUB_CONVERT)."""
    try:
        p = subprocess.run([ffprobe_path(), '-v', 'error'] + LOCAL_ONLY + [
                           '-show_entries', 'stream=index,codec_type,codec_name,avg_frame_rate,r_frame_rate:stream_disposition=attached_pic'
                           ':stream_tags=mimetype', '-of', 'json', src],
                           capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=120)
        streams = json.loads(p.stdout)['streams'] if p.returncode == 0 else None
    except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
        log('ffprobe impossible (%s) : toutes les pistes sont copiees' % e)
        return DEFAULT_MAPS
    if not streams:
        log('ffprobe en echec (%s) : toutes les pistes sont copiees' % (p.stderr.strip()[-150:] or p.returncode))
        return DEFAULT_MAPS
    video, other, skipped = [], [], []
    for s in streams:
        kind, codec = s.get('codec_type'), s.get('codec_name')
        mime = (s.get('tags') or {}).get('mimetype')
        if kind == 'video':
            (skipped if (s.get('disposition') or {}).get('attached_pic') else video).append(s)
        elif kind == 'audio':
            other.append(s)
        elif kind == 'subtitle':
            (skipped if codec in UNKNOWN_CODECS else other).append(s)
        elif kind == 'attachment':
            (skipped if codec in UNKNOWN_CODECS and not mime else other).append(s)
        # pistes de donnees (timecode...) : deja ignorees par l'ancien choix
    if not video:
        return DEFAULT_MAPS
    if info is not None:
        info['fps'] = frame_rate(video[0])
    if skipped:
        log('pistes ignorees : %s' % ', '.join('%s %s (%s)' % (s['index'], s.get('codec_type'), 'jaquette'
            if s.get('codec_type') == 'video' else s.get('codec_name') or 'codec inconnu') for s in skipped))
    # ordre : videos, puis audios / sous-titres / pieces jointes dans l'ordre de la source
    order = {'audio': 0, 'subtitle': 1, 'attachment': 2}
    other.sort(key=lambda s: (order[s['codec_type']], s['index']))
    maps, codecs, nsub = [], [], 0
    for s in video + other:
        maps += ['-map', '0:%d' % s['index']]
        if s['codec_type'] == 'subtitle':
            conv = MKV_SUB_CONVERT.get(s.get('codec_name'))
            if conv:
                codecs += ['-c:s:%d' % nsub, conv]
            nsub += 1
    if info is not None and codecs:
        info['codecs'] = codecs
        log('sous-titres convertis pour le MKV : %s' % ' '.join(codecs))
    return maps


def frame_rate(stream):
    """Images par seconde d'une piste ffprobe (« 24000/1001 »), 0 si inconnue."""
    for key in ('avg_frame_rate', 'r_frame_rate'):
        num, _, den = str(stream.get(key) or '').partition('/')
        try:
            fps = float(num) / float(den or 1)
        except (ValueError, ZeroDivisionError):
            continue
        if 0 < fps < 1000:
            return fps
    return 0


def build_cmd(job, gpu, src, out, hwdecode):
    q = job['quality']
    cmd = [CFG['ffmpeg'], '-y', '-hide_banner', '-loglevel', 'error', '-nostdin', '-progress', 'pipe:1', '-nostats']
    if gpu == 'cpu':
        enc = ['-c:v:0', 'libx265', '-preset', q['cpu_preset'], '-crf', str(q['cpu_crf']), '-x265-params', 'log-level=error']
    elif gpu == QSV:
        if hwdecode:
            cmd += ['-hwaccel', 'qsv', '-hwaccel_output_format', 'qsv']
        # qualite constante (ICQ) : -global_quality joue le role du CQ de NVENC. Pas de plafond de debit : le controle
        # du hub ignore deja un resultat qui ne fait pas gagner assez de place.
        enc = ['-c:v:0', 'hevc_qsv', '-preset', str(q.get('qsv_preset') or 'slow'),
               '-global_quality', str(q.get('qsv_quality') or 25)]
    else:
        if hwdecode:
            cmd += ['-hwaccel', 'cuda', '-hwaccel_device', gpu, '-hwaccel_output_format', 'cuda']
        enc = ['-c:v:0', 'hevc_nvenc', '-gpu', gpu, '-preset', q['preset'], '-tune', q['tune'], '-rc', 'vbr',
               '-cq', str(q['cq']), '-b:v', '0', '-rc-lookahead', str(q['lookahead']), '-spatial-aq', '1']
        caps = nvenc_caps(gpu)
        if caps['temporal_aq']:
            enc += ['-temporal-aq', '1']
        if q['bframes'] and caps['bframes']:
            enc += ['-bf', str(q['bframes']), '-b_ref_mode', 'middle']
        else:
            enc += ['-bf', '0']
        # plafond de debit : evite qu'une source deja compacte soit reencodee en un fichier plus gros
        cap = int((job.get('video_kbps') or 0) * (q.get('maxrate_pct') or 0) / 100)
        if cap > 300:
            enc += ['-maxrate', '%dk' % cap, '-bufsize', '%dk' % (cap * 2)]
    # tout est copie (audio, sous-titres, pieces jointes, chapitres) sauf la 1re video ; voir stream_maps
    info = {}
    maps = stream_maps(src, info)
    job['fps'] = info.get('fps') or 0
    cmd += LOCAL_ONLY + ['-i', src] + maps + ['-map_chapters', '0',
            '-map_metadata', '0', '-c', 'copy'] + info.get('codecs', []) + enc + [
            '-max_muxing_queue_size', '2048', '-f', 'matroska', out]
    return cmd


def run_ffmpeg(job, cmd, report):
    """Lance ffmpeg, remonte la progression au hub, s'arrete si le hub demande l'annulation."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                         errors='replace')
    err = []
    threading.Thread(target=lambda: err.extend(p.stderr.readlines()), daemon=True).start()
    dur = float(job.get('duration') or 0)
    last = 0
    speed = ''
    cur = {'pct': 0.0}
    fps = float(job.get('fps') or 0)
    frame = 0
    out_s = None
    start = time.time()
    cancel = False
    # ffmpeg peut rester longtemps sans out_time_us exploitable (N/A, sortie mise en tampon) : sans signe de vie
    # independant, le hub declarait l'agent mort et remettait en file un job toujours en cours d'encodage
    with KeepAlive(report, 'encode', lambda: cur['pct'], on_cancel=p.kill) as ka:
        for line in p.stdout:
            k, _, v = line.strip().partition('=')
            if k == 'speed':
                speed = v
            elif k == 'frame' and v.isdigit():
                frame = int(v)
            elif k == 'out_time_us':
                out_s = int(v) / 1e6 if v.isdigit() else None
            elif k == 'progress' and dur:
                # une piece jointe dans la sortie (sans horodatage) fait passer out_time_us et speed a N/A avec
                # ffmpeg 8.1 : la position se deduit alors du nombre d'images encodees (job 3131, bloque a 0 %)
                pos = out_s if out_s is not None else (frame / fps if fps else None)
                if pos is not None:
                    cur['pct'] = min(99.0, pos / dur * 100)
                    if not speed.rstrip('x').replace('.', '', 1).isdigit() and time.time() > start:
                        speed = '%.2fx' % (pos / (time.time() - start))
                if pos is not None and time.time() - last > 5:
                    last = time.time()
                    if report(cur['pct'], 'encode', speed):
                        cancel = True
                        p.kill()
                        break
            if STOP.is_set() or ka.cancel.is_set():
                p.kill()
                break
    p.wait()
    return p.returncode, short_error(''.join(err)), cancel or ka.cancel.is_set()


def short_error(text, keep=260):
    """Debut et fin du message de ffmpeg : la cause (« Subtitle codec none... ») est souvent sur les premieres
    lignes, et les dernieres (« Function not implemented ») ne disent pas pourquoi. Le hub garde 300 caracteres."""
    text = text.strip()
    if len(text) <= keep:
        return text
    half = (keep - 7) // 2
    return text[:half].rstrip() + ' [...] ' + text[-half:].lstrip()


def check_decode(out, gpu):
    """Decodage video complet du resultat. L'audio est copie tel quel : on ne le decode pas."""
    cmd = [CFG['ffmpeg'], '-v', 'error', '-nostdin']
    if gpu == QSV:
        cmd += ['-hwaccel', 'qsv']
    elif gpu != 'cpu':
        cmd += ['-hwaccel', 'cuda', '-hwaccel_device', gpu]
    cmd += LOCAL_ONLY + ['-i', out, '-map', '0:v:0', '-f', 'null', '-']
    p = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace')
    if (p.returncode != 0 or p.stderr.strip()) and gpu != 'cpu':   # on retente sans acceleration
        p = subprocess.run([CFG['ffmpeg'], '-v', 'error', '-nostdin'] + LOCAL_ONLY + ['-i', out, '-map', '0:v:0', '-f', 'null', '-'],
                           capture_output=True, text=True, encoding='utf-8', errors='replace')
    return None if p.returncode == 0 and not p.stderr.strip() else (p.stderr.strip()[:200] or 'erreur de decodage')


class KeepAlive:
    """Garde le bail du job pendant un transfert, meme si le debit s'effondre : le hub ne doit pas croire
    l'agent mort et redonner le job a un autre worker pendant que celui-ci ecrit encore."""
    every = 15          # secondes entre deux signes de vie (bail du hub : 300 s par defaut)

    def __init__(self, report, phase, pct, on_cancel=None):
        self.report, self.phase, self.pct, self.on_cancel = report, phase, pct, on_cancel
        self.cancel = threading.Event()
        self.stop = threading.Event()

    def __enter__(self):
        def beat():
            while not self.stop.wait(self.every):
                if self.report(self.pct(), self.phase, ''):
                    self.cancel.set()
                    if self.on_cancel:
                        self.on_cancel()
        threading.Thread(target=beat, daemon=True).start()
        return self

    def __exit__(self, *exc):
        self.stop.set()


def download(job, dest, report):
    req = urllib.request.Request('%s/api/agent/jobs/%d/source' % (CFG['hub'], job['id']), headers=headers(job))
    total = job.get('size') or 0
    done = 0
    with KeepAlive(report, 'download', lambda: done / total * 100 if total else 0) as ka, \
            urllib.request.urlopen(req, timeout=60) as r, open(dest, 'wb') as f:
        report(0, 'download', '')
        while True:
            if ka.cancel.is_set():
                raise RuntimeError('annule')
            chunk = r.read(1 << 20)
            if not chunk:
                break
            f.write(chunk)
            done += len(chunk)
    if ka.cancel.is_set():
        raise RuntimeError('annule')
    if total and done != total:
        raise RuntimeError('telechargement incomplet (%d/%d)' % (done, total))


class BigBlocks:
    """Lecture par blocs de 1 Mo : http.client envoie sinon un fichier par blocs de 8 Ko (beaucoup d'appels
    systeme pour plusieurs Go)."""

    def __init__(self, f):
        self.f = f

    def read(self, n=-1):
        return self.f.read(1 << 20)


def upload(job, path, report):
    size = os.path.getsize(path)
    with KeepAlive(report, 'upload', lambda: 100), open(path, 'rb') as f:   # garde le bail pendant l'envoi
        req = urllib.request.Request('%s/api/agent/jobs/%d/result' % (CFG['hub'], job['id']), data=BigBlocks(f), method='PUT',
                                     headers=headers(job, **{'Content-Type': 'application/octet-stream',
                                                             'Content-Length': str(size)}))
        with urllib.request.urlopen(req, timeout=3600) as r:
            r.read()


def process(job, gpu):
    # un dossier par reservation : si le hub redonne le job a un autre GPU de la machine, les deux workers
    # ne partagent jamais le meme fichier source
    work = os.path.join(CFG['dir'], 'work', '%d-%s' % (job['id'], job.get('token') or 'gpu' + str(gpu)))
    os.makedirs(work, exist_ok=True)
    src = os.path.join(work, 'source' + os.path.splitext(job['path'])[1])
    out = os.path.join(work, 'out.mkv')

    def report(pct, phase, speed):
        try:
            return bool(call('POST', '/api/agent/jobs/%d/progress' % job['id'],
                             {'progress': round(pct, 1), 'phase': phase, 'speed': speed}, timeout=15,
                             job=job).get('cancel'))
        except Exception:
            return False

    def fail(reason, final=False):
        log('job %d : echec : %s' % (job['id'], reason))
        try:
            call('POST', '/api/agent/jobs/%d/fail' % job['id'], {'reason': reason, 'final': final}, job=job)
        except Exception as e:
            log('impossible de prevenir le hub : %s' % e)

    try:
        free = shutil.disk_usage(work).free
        if free < (job.get('size') or 0) * 2 + (2 << 30):
            return fail('espace disque insuffisant sur %s' % CFG['dir'])
        log('job %d : %s (GPU %s)' % (job['id'], job['path'], gpu))
        download(job, src, report)
        rc, err, cancel = run_ffmpeg(job, build_cmd(job, gpu, src, out, True), report)
        if rc != 0 and not cancel and gpu != 'cpu':
            log('job %d : decodage GPU en echec (%s), nouvel essai en decodage logiciel' % (job['id'], err[:120]))
            report(0, 'encode', '')
            rc, err, cancel = run_ffmpeg(job, build_cmd(job, gpu, src, out, False), report)
        if cancel:
            return fail('annule')
        if rc != 0 or not os.path.exists(out):
            return fail('ffmpeg a echoue : %s' % (err or 'code %d' % rc))
        report(99, 'check', '')
        # le controle decode tout le film (plus de 10 min pour un 4K) : sans signe de vie, le bail expire et
        # le hub refuse ensuite l'envoi du resultat (job Resident Evil, 3125 a 3129)
        with KeepAlive(report, 'check', lambda: 99) as ka:
            bad = check_decode(out, gpu)
        if ka.cancel.is_set():
            return fail('annule')
        if bad:
            return fail('erreur au decodage du resultat : %s' % bad, final=True)
        upload(job, out, report)
        log('job %d : envoye (%.2f -> %.2f Go)' % (job['id'], os.path.getsize(src) / 1e9, os.path.getsize(out) / 1e9))
    except Exception as e:
        fail(str(e)[:250])
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ------------------------------------------------------------------ mise a jour
BUSY = set()            # GPU qui traitent un job
BUSY_LOCK = threading.Lock()


def self_update():
    """Attend la fin des jobs en cours, remplace ce fichier par l'agent.py du hub, puis redemarre."""
    try:
        while BUSY:
            STOP.wait(2)
        with urllib.request.urlopen(CFG['hub'] + '/agent/agent.py', timeout=60) as r:
            code = r.read()
        compile(code, 'agent.py', 'exec')           # refuse un fichier tronque ou invalide
        new = re.search(rb"^VERSION = '([^']+)'", code, re.M)
        if not new:
            raise RuntimeError('fichier recu sans numero de version')
        path = os.path.abspath(__file__)
        tmp = path + '.new'
        with open(tmp, 'wb') as f:
            f.write(code)
        os.chmod(tmp, os.stat(path).st_mode & 0o777)
        os.replace(tmp, path)
        log('mise a jour %s -> %s : redemarrage' % (VERSION, new.group(1).decode()))
        sys.stdout.flush()
        if os.name == 'nt':     # pas de vrai exec sous Windows : run.ps1 relance l'agent
            os._exit(0)
        os.execv(sys.executable, [sys.executable, '-u', path, 'run', '--dir', CFG['dir']])
    except Exception as e:
        log('mise a jour impossible : %s' % e)
        STATE['updating'] = False       # reprend le travail ; le hub redemandera tant que la demande tient


# ------------------------------------------------------------------ boucles
STATE = {'enabled': False, 'gpus': [], 'paused': False, 'updating': False}


HUB_URL = re.compile(r'''https?://[^/\s'"`$<>\\|;&(){}]+(/[^\s'"`$<>\\|;&(){}]*)?''')
_MIGRATE = {'t': 0.0}


def check_hub(url):
    """None si le hub a cette adresse repond et reconnait le jeton de l'agent, sinon la raison."""
    req = urllib.request.Request(url + '/api/agent/heartbeat', data=json.dumps({'info': host_info()}).encode(),
                                 method='POST', headers=headers(**{'Content-Type': 'application/json'}))
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            if 'enabled' not in json.loads(r.read() or b'{}'):
                return 'reponse inattendue'
    except urllib.error.HTTPError as e:
        return 'jeton refuse (base du hub non reprise ?)' if e.code == 401 else 'HTTP %d' % e.code
    except Exception as e:
        return str(e)[:150]
    return None


def set_hub(new):
    """Enregistre la nouvelle adresse du hub : config.json, et sous Windows run.ps1 / boot.ps1 (qui la contiennent)."""
    old = CFG['hub']
    path = os.path.join(CFG['dir'], 'config.json')
    with open(path) as f:
        conf = json.load(f)
    conf['hub'] = new
    tmp = path + '.new'
    with open(tmp, 'w') as f:
        json.dump(conf, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    for name in ('run.ps1', 'boot.ps1'):
        p = os.path.join(CFG['dir'], name)
        if os.path.isfile(p):
            with open(p, encoding='ascii', errors='replace') as f:
                text = f.read()
            if "'" + old in text:
                with open(p, 'w', encoding='ascii', errors='replace') as f:
                    f.write(text.replace("'" + old, "'" + new))
    CFG['hub'] = new


def maybe_migrate(url):
    """Le hub annonce une autre adresse publique : on bascule si elle repond (essai toutes les 10 minutes au plus)."""
    url = str(url or '').rstrip('/')
    if not url or url == CFG['hub'] or not HUB_URL.fullmatch(url) or time.time() - _MIGRATE['t'] < 600:
        return False
    _MIGRATE['t'] = time.time()
    why = check_hub(url)
    if why:
        log('le hub annonce l adresse %s, injoignable depuis cette machine (%s) : on garde %s' % (url, why, CFG['hub']))
        return False
    old = CFG['hub']
    set_hub(url)
    log('adresse du hub changee : %s -> %s' % (old, url))
    return True


def heartbeat_loop():
    while not STOP.is_set():
        try:
            r = call('POST', '/api/agent/heartbeat', {'info': host_info()})
            STATE.update(enabled=r.get('enabled', False), gpus=r.get('gpus_enabled', []), paused=r.get('paused', False))
            maybe_migrate(r.get('hub_url'))
            if r.get('update') and not STATE['updating']:
                STATE['updating'] = True
                log('mise a jour demandee par le hub')
                threading.Thread(target=self_update, daemon=True).start()
        except urllib.error.HTTPError as e:
            if e.code == 401:
                log('jeton refuse par le hub (hote supprime ?) : arret.')
                STOP.set()
        except Exception as e:
            log('hub injoignable : %s' % e)
        STOP.wait(15)


def worker_loop(gpu):
    while not STOP.is_set():
        if STATE['enabled'] and not STATE['paused'] and not STATE['updating'] and gpu in STATE['gpus'] \
                and slot_ok(gpu):
            with BUSY_LOCK:
                BUSY.add(gpu)
            try:
                try:
                    job = call('POST', '/api/agent/claim', {'gpu': gpu}).get('job')
                except Exception:
                    job = None
                if job:
                    process(job, gpu)
            finally:
                with BUSY_LOCK:
                    BUSY.discard(gpu)
            if job:
                continue
        STOP.wait(10)


def cmd_run(a):
    CFG.update(json.load(open(os.path.join(a.dir, 'config.json'))))
    CFG['dir'] = a.dir
    log('agent %s demarre (hub %s)' % (VERSION, CFG['hub']))
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    started = set()
    while not STOP.is_set():
        for g in gpu_info():
            if g['id'] not in started:
                started.add(g['id'])
                threading.Thread(target=worker_loop, args=(g['id'],), daemon=True).start()
        STOP.wait(30)


def cmd_register(a):
    CFG.update(hub=a.hub.rstrip('/'), ffmpeg=a.ffmpeg, dir=a.dir, token='')
    body = {'code': a.code, 'name': a.name, 'info': host_info()}
    req = urllib.request.Request(CFG['hub'] + '/api/agent/register', data=json.dumps(body).encode(), method='POST',
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            res = json.loads(r.read())
    except urllib.error.HTTPError as e:
        sys.exit('Enregistrement refuse : %s' % e.read().decode()[:200])
    os.makedirs(a.dir, exist_ok=True)
    path = os.path.join(a.dir, 'config.json')
    with open(path, 'w') as f:
        json.dump({'hub': CFG['hub'], 'token': res['token'], 'name': res['name'], 'ffmpeg': a.ffmpeg}, f)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass
    print('Enregistre sous le nom %s' % res['name'])


def cmd_set_hub(a):
    """Secours : change l'adresse du hub sur la machine (droits administrateur), sans reinstaller."""
    CFG.update(json.load(open(os.path.join(a.dir, 'config.json'))))
    CFG['dir'] = a.dir
    url = a.hub.rstrip('/')
    if not HUB_URL.fullmatch(url):
        sys.exit('adresse invalide : %s' % url)
    why = None if a.no_check else check_hub(url)
    if why:
        sys.exit('%s ne repond pas comme le hub de cet agent : %s (--no-check pour forcer)' % (url, why))
    old = CFG['hub']
    set_hub(url)
    print('Adresse du hub : %s -> %s. Redemarrez l agent pour l appliquer.' % (old, url))


def main():
    for stream in (sys.stdout, sys.stderr):     # un nom de fichier accentue ne doit jamais faire echouer un log
        try:
            stream.reconfigure(errors='replace')
        except Exception:
            pass
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest='cmd', required=True)
    r = sub.add_parser('register')
    r.add_argument('--hub', required=True)
    r.add_argument('--code', required=True)
    r.add_argument('--name', required=True)
    r.add_argument('--ffmpeg', default='ffmpeg')
    r.add_argument('--dir', default='/opt/reencodearr-agent')
    u = sub.add_parser('run')
    u.add_argument('--dir', default='/opt/reencodearr-agent')
    h = sub.add_parser('set-hub')
    h.add_argument('--hub', required=True)
    h.add_argument('--dir', default='/opt/reencodearr-agent')
    h.add_argument('--no-check', action='store_true')
    a = ap.parse_args()
    try:
        {'register': cmd_register, 'run': cmd_run, 'set-hub': cmd_set_hub}[a.cmd](a)
    except KeyboardInterrupt:
        STOP.set()


if __name__ == '__main__':
    main()
