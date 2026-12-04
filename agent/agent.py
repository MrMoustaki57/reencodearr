#!/usr/bin/env python3
"""Agent Reencodearr : tourne sur une machine Linux ou Windows avec GPU NVIDIA (NVENC) ou Intel (Quick Sync).

Aucune dependance hors bibliotheque standard. L'agent se connecte au hub (il n'ouvre aucun port) :
  - il envoie regulierement l'etat de ses GPU ;
  - un worker par GPU coche dans le hub demande un episode ; le hub en attribue un seul a un seul agent ;
  - il telecharge la source, encode en HEVC (NVENC, Quick Sync ou CPU), controle le resultat, le renvoie au hub.

Identifiants des GPU (slots) : l'index nvidia-smi ('0', '1'...) pour NVIDIA, 'qsv' pour le GPU Intel integre ou
Arc (Quick Sync), 'vaapi' pour un GPU AMD (ou Intel sans Quick Sync) sous Linux, 'amf' pour un GPU AMD sous
Windows, 'cpu' pour l'encodage logiciel.

Usage :
  agent.py register --hub URL --code CODE --name NOM --ffmpeg CHEMIN --dir DOSSIER
  agent.py run --dir DOSSIER

Changement d'adresse du hub : le hub donne son adresse publique a chaque heartbeat. Si elle differe de celle que
l'agent utilise, l'agent verifie que la nouvelle adresse repond et reconnait son jeton, puis l'enregistre dans
config.json (et dans run.ps1 / boot.ps1 sous Windows). En secours, sur la machine :
  agent.py set-hub --hub NOUVELLE_URL --dir DOSSIER

Conditions de travail (onglet Hosts, agent >= 1.8.0) : sur secteur seulement, PC verrouille ou inutilise,
plages horaires, temperature maximale, priorite basse. L'agent les verifie avant de prendre un fichier ; si une
condition n'est plus remplie pendant un encodage, il rend le fichier au hub (remis en file sans tentative perdue).

Lecture directe (onglet Hosts, agent >= 1.10.0) : si le host voit le partage des medias (\\\\nas\\series,
/mnt/series...), la source est lue directement sur le partage au lieu d'etre telechargee depuis le hub. Le resultat
est toujours envoye au hub, qui le verifie et remplace l'original.

Mise a jour (bouton de l'onglet Hosts) : le hub repond {'update': true} au heartbeat ; l'agent ne prend plus de
job, attend la fin de ceux en cours (le hub interrompt les encodages, qui repartent en file), telecharge
agent.py depuis le hub, remplace son propre fichier et redemarre. Sous Windows, il s'arrete et la boucle run.ps1
installee par le script du hub le relance.
"""
import argparse
import http.client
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

VERSION = '1.14.1'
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
VAAPI = 'vaapi'      # GPU AMD ou Intel sous Linux (VAAPI), quand Quick Sync n'est pas disponible
AMF = 'amf'          # GPU AMD sous Windows (AMF)
RENDER = os.environ.get('VAAPI_DEVICE') or '/dev/dri/renderD128'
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
    elif vaapi_status()[0]:         # un GPU Intel passe par Quick Sync quand il le peut (meilleure qualite)
        gpus.append({'id': VAAPI, 'name': render_name(), 'mem_total': 0, 'mem_used': 0})
    if amf_status()[0]:
        gpus.append({'id': AMF, 'name': 'AMD (AMF)', 'mem_total': 0, 'mem_used': 0})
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


def encoder_status(encoder, pre=(), vf=()):
    """(ok, message) : encode vraiment une image avec cet encodeur materiel. Resultat garde 10 minutes.
    pre : options avant l'entree (peripherique VAAPI) ; vf : filtre (envoi de l'image vers le GPU)."""
    st = _TESTS.get(encoder)
    if st and time.time() - st['t'] < 600:
        return st['ok'], st['err']
    ok, err = False, ''
    if ffmpeg_has(encoder):
        try:
            p = subprocess.run([CFG['ffmpeg'], '-v', 'error', '-nostdin'] + list(pre) + [
                                '-f', 'lavfi', '-i', 'color=c=black:s=256x256'] + list(vf) + [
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


def vaapi_status():
    """GPU AMD (ou Intel sans Quick Sync) sous Linux : /dev/dri/renderD128 et le pilote VAAPI (mesa-va-drivers pour
    AMD). Autre carte : variable d'environnement VAAPI_DEVICE."""
    if os.name == 'nt':
        return False, 'VAAPI : Linux seulement'
    if not os.path.exists(RENDER):
        return False, '%s absent' % RENDER
    return encoder_status('hevc_vaapi', pre=['-vaapi_device', RENDER], vf=['-vf', 'format=nv12,hwupload'])


def amf_status():
    """GPU AMD sous Windows (pilote AMD Adrenalin ou Pro)."""
    if os.name != 'nt':
        return False, 'AMF : Windows seulement'
    return encoder_status('hevc_amf')


def render_name():
    vendor = _read('/sys/class/drm/%s/device/vendor' % os.path.basename(RENDER)).lower()
    return {'0x1002': 'AMD (VAAPI)', '0x8086': 'Intel (VAAPI)'}.get(vendor, 'GPU VAAPI')


def slot_ok(gpu):
    """Le slot peut-il encoder en ce moment ?"""
    if gpu == 'cpu':
        return True
    if gpu == QSV:
        return qsv_status()[0]
    if gpu == VAAPI:
        return vaapi_status()[0]
    if gpu == AMF:
        return amf_status()[0]
    return nvenc_status()[0]


def host_info():
    gpus = gpu_info()
    info = {'gpus': gpus, 'platform': '%s %s' % (platform.system(), platform.release()),
            'version': VERSION, 'ffmpeg': CFG['ffmpeg'], 'self_update': True, 'qsv': qsv_status()[0],
            'vaapi': any(g['id'] == VAAPI for g in gpus), 'amf': amf_status()[0],
            'waiting': waiting_reason() or '', 'conditions': STATE.get('conditions') or {}, 'direct': DIRECT}
    if _HAS_NVIDIA['v'] or not (info['qsv'] or info['vaapi'] or info['amf']):
        # pas de NVIDIA mais Quick Sync qui marche : rien a signaler cote NVENC
        ok, err = nvenc_status()
        info.update(nvenc=ok, nvenc_error=err)
    return info


# ------------------------------------------------------------------ conditions de travail (portables de bureau)
# Chaque detection renvoie None quand elle est impossible sur cette machine : la condition est alors ignoree
# (l'agent travaille) et l'onglet Hosts l'indique.
POWER_DIR = '/sys/class/power_supply'
THERMAL_DIR = '/sys/class/thermal'


def on_ac():
    """True sur secteur (ou machine sans batterie), False sur batterie, None si inconnu."""
    try:
        if os.name == 'nt':
            import ctypes

            class SPS(ctypes.Structure):
                _fields_ = [('ACLineStatus', ctypes.c_ubyte), ('BatteryFlag', ctypes.c_ubyte),
                            ('BatteryLifePercent', ctypes.c_ubyte), ('SystemStatusFlag', ctypes.c_ubyte),
                            ('BatteryLifeTime', ctypes.c_ulong), ('BatteryFullLifeTime', ctypes.c_ulong)]
            st = SPS()
            if not ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(st)):
                return None
            if st.BatteryFlag == 128:           # pas de batterie : PC fixe
                return True
            return {0: False, 1: True}.get(st.ACLineStatus)
        base = POWER_DIR
        if not os.path.isdir(base):
            return None
        mains, battery = [], []
        for name in os.listdir(base):
            d = os.path.join(base, name)
            kind = _read(os.path.join(d, 'type'))
            if kind == 'Mains':
                mains.append(_read(os.path.join(d, 'online')) == '1')
            elif kind == 'Battery':
                battery.append(_read(os.path.join(d, 'status')))
        if mains:
            return any(mains)
        if not battery:
            return True
        return 'Discharging' not in battery
    except Exception:
        return None


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ''


def _windows_sessions():
    """Sessions Windows ouvertes : liste de (verrouillee, minutes d'inactivite ou None). Lu depuis le compte SYSTEM
    (WTSSessionInfoEx), qui ne voit pas directement le clavier de l'utilisateur."""
    import ctypes
    from ctypes import wintypes
    wts = ctypes.windll.wtsapi32

    class SessionInfo(ctypes.Structure):
        _fields_ = [('SessionId', wintypes.DWORD), ('pWinStationName', wintypes.LPWSTR), ('State', ctypes.c_int)]
    ptr, count = ctypes.POINTER(SessionInfo)(), wintypes.DWORD()
    if not wts.WTSEnumerateSessionsW(None, 0, 1, ctypes.byref(ptr), ctypes.byref(count)):
        raise OSError('WTSEnumerateSessions')
    out = []
    try:
        for i in range(count.value):
            si = ptr[i]
            if si.SessionId == 0 or si.State != 0:      # session 0 (services) ou session deconnectee
                continue
            buf, size = ctypes.c_void_p(), wintypes.DWORD()
            if not wts.WTSQuerySessionInformationW(None, si.SessionId, 25, ctypes.byref(buf), ctypes.byref(size)):
                continue
            try:
                raw = ctypes.string_at(buf, size.value)
            finally:
                wts.WTSFreeMemory(buf)
            if len(raw) < 208:
                continue
            # WTSINFOEXW : Level, puis (alignement 8) SessionId, SessionState, SessionFlags, WinStationName[33],
            # UserName[21], DomainName[18], puis LogonTime, ConnectTime, DisconnectTime, LastInputTime, CurrentTime
            flags = int.from_bytes(raw[16:20], 'little', signed=True)
            user = raw[86:128].decode('utf-16-le', 'ignore').split('\x00')[0]
            if not user:
                continue
            last, now = int.from_bytes(raw[192:200], 'little'), int.from_bytes(raw[200:208], 'little')
            idle = (now - last) / 6e8 if last and now >= last else None
            out.append((flags == 0, idle))      # WTS_SESSIONSTATE_LOCK = 0, UNLOCK = 1
    finally:
        wts.WTSFreeMemory(ptr)
    return out


def _linux_sessions():
    p = subprocess.run(['loginctl', 'list-sessions', '--no-legend'], capture_output=True, text=True, timeout=10)
    if p.returncode != 0:
        raise OSError(p.stderr.strip() or 'loginctl')
    out = []
    for line in p.stdout.splitlines():
        sid = line.split()[0] if line.split() else ''
        if not sid:
            continue
        q = subprocess.run(['loginctl', 'show-session', sid, '-p', 'Class', '-p', 'Active', '-p', 'Remote',
                            '-p', 'LockedHint', '-p', 'IdleHint', '-p', 'IdleSinceHint'],
                           capture_output=True, text=True, timeout=10)
        v = dict(x.split('=', 1) for x in q.stdout.splitlines() if '=' in x)
        if v.get('Class') != 'user' or v.get('Active') != 'yes' or v.get('Remote') == 'yes':
            continue
        since = int(v.get('IdleSinceHint') or 0)
        idle = (time.time() - since / 1e6) / 60 if v.get('IdleHint') == 'yes' and since else 0.0
        out.append((v.get('LockedHint') == 'yes', idle))
    return out


def user_active(idle_minutes):
    """True si quelqu'un utilise la machine (session ouverte, deverrouillee, activite recente), False sinon,
    None si on ne peut pas le savoir."""
    try:
        sessions = _windows_sessions() if os.name == 'nt' else _linux_sessions()
    except Exception:
        return None
    for locked, idle in sessions:
        if not locked and (idle is None or idle < idle_minutes):
            return True
    return False


_TEMP = {'t': 0.0, 'v': None}


def temperature():
    """Temperature la plus haute (degres) parmi les GPU NVIDIA et les sondes du processeur, None si inconnue.
    Mesuree au plus une fois par minute (la lecture WMI sous Windows prend une seconde)."""
    if time.time() - _TEMP['t'] < 60:
        return _TEMP['v']
    temps = []
    try:
        p = subprocess.run(['nvidia-smi', '--query-gpu=temperature.gpu', '--format=csv,noheader,nounits'],
                           capture_output=True, text=True, timeout=15)
        temps += [float(x) for x in p.stdout.split() if x.replace('.', '', 1).isdigit()]
    except Exception:
        pass
    try:
        if os.name == 'nt':
            p = subprocess.run(['powershell', '-NoProfile', '-Command',
                                '(Get-CimInstance -Namespace root/wmi -ClassName MSAcpi_ThermalZoneTemperature).'
                                'CurrentTemperature'], capture_output=True, text=True, timeout=20)
            temps += [int(x) / 10 - 273.15 for x in p.stdout.split() if x.isdigit() and int(x) > 2732]
        else:
            base = THERMAL_DIR
            for z in os.listdir(base) if os.path.isdir(base) else []:
                v = _read(os.path.join(base, z, 'temp'))
                if v.lstrip('-').isdigit() and 0 < int(v) < 150000:
                    temps.append(int(v) / 1000)
    except Exception:
        pass
    _TEMP.update(t=time.time(), v=round(max(temps)) if temps else None)
    return _TEMP['v']


def in_hours(pol, now=None):
    t = time.localtime(now)
    if pol.get('weekend_all_day') and t.tm_wday >= 5:
        return True
    h = pol.get('hours') or ''
    if not h:
        return True
    a, b = [int(x[:2]) * 60 + int(x[3:]) for x in h.split('-')]
    m = t.tm_hour * 60 + t.tm_min
    return a <= m < b if a < b else (m >= a or m < b)      # plage qui passe minuit (18:00-08:00)


def check_conditions(pol):
    """Raison pour laquelle l'agent ne doit pas travailler maintenant ('' si rien ne l'en empeche),
    plus l'etat de chaque condition pour l'onglet Hosts. hot : seule la temperature bloque."""
    state = {}
    reasons = []
    if not in_hours(pol):
        reasons.append('hors des plages horaires (%s)' % pol['hours'])
    if pol.get('ac_only'):
        ac = on_ac()
        state['ac'] = ac
        if ac is False:
            reasons.append('sur batterie')
    if pol.get('idle_only'):
        busy = user_active(pol.get('idle_minutes') or 10)
        state['user'] = busy
        if busy:
            reasons.append('PC utilise')
    hot = False
    if pol.get('max_temp'):
        t = temperature()
        state['temp'] = t
        # hysteresis de 5 degres : on reprend quand la machine a refroidi
        limit = pol['max_temp'] - 5 if STATE.get('hot') else pol['max_temp']
        hot = t is not None and t >= limit
        if hot:
            reasons.append('trop chaud (%d degres)' % t)
    STATE['hot'] = hot
    return ', '.join(reasons), state, hot and len(reasons) == 1


def update_conditions():
    try:
        why, state, only_hot = check_conditions(STATE.get('policy') or {})
    except Exception as e:
        log('conditions : %s' % e)
        return
    if why != STATE.get('waiting'):
        log('conditions : %s' % (why or 'remplies, reprise du travail'))
    STATE.update(waiting=why, conditions=state, only_hot=only_hot)


def conditions_loop():
    """Evalue les conditions toutes les 15 s (le heartbeat les remonte au hub)."""
    while not STOP.is_set():
        update_conditions()
        STOP.wait(15)


LOCAL_PAUSE = 'en pause sur ce PC'


def waiting_reason():
    """Pourquoi ce PC ne prend pas de fichier : pause demandee depuis l'icone, ou condition de travail."""
    return LOCAL_PAUSE if STATE.get('local_pause') else STATE.get('waiting')


def must_yield():
    """Un encodage en cours doit-il etre rendu au hub ? (pas pour la temperature : l'encodage chauffe forcement)
    Une pause demandee sur le PC rend toujours le fichier : la personne veut sa machine tout de suite."""
    if STATE.get('local_pause'):
        return True
    return bool(STATE.get('waiting')) and not STATE.get('only_hot') and (STATE.get('policy') or {}).get('interrupt', True)


def popen_priority():
    """Options de subprocess pour faire tourner ffmpeg en priorite basse (le PC reste fluide pour l'utilisateur)."""
    if not (STATE.get('policy') or {}).get('low_priority'):
        return {}
    if os.name == 'nt':
        return {'creationflags': 0x00004000}        # BELOW_NORMAL_PRIORITY_CLASS
    return {'preexec_fn': lambda: os.nice(10)}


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
                           '-show_streams', '-of', 'json', src],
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
        info['video'] = video[0]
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


HDR_TRC = {'smpte2084': 'HDR10', 'arib-std-b67': 'HLG'}


class Unsupported(Exception):
    """Fichier qu'on ne peut pas reencoder sans le degrader : le hub garde l'original et ne le propose plus."""


def video_format(v):
    """(bits, hdr, dovi) d'une piste video ffprobe : 8 ou 10 bits et plus, 'HDR10' / 'HLG' / '', et le profil
    Dolby Vision (dict) ou None."""
    m = re.search(r'p(\d+)', str(v.get('pix_fmt') or ''))
    bits = int(m.group(1)) if m and int(m.group(1)) > 8 else (int(v.get('bits_per_raw_sample') or 8) if
                                                               str(v.get('bits_per_raw_sample') or '').isdigit() else 8)
    dovi = next((d for d in v.get('side_data_list') or [] if 'DOVI' in str(d.get('side_data_type', ''))), None)
    return bits, HDR_TRC.get(v.get('color_transfer'), ''), dovi


def mastering_params(src):
    """Metadonnees HDR10 statiques de la 1re image (master-display et max-cll au format x265), '' si absentes."""
    try:
        p = subprocess.run([ffprobe_path(), '-v', 'error'] + LOCAL_ONLY + [
            '-select_streams', 'v:0', '-read_intervals', '%+#1', '-show_frames', '-show_entries',
            'frame=side_data_list', '-of', 'json', src], capture_output=True, text=True, encoding='utf-8',
            errors='replace', timeout=120)
        frames = json.loads(p.stdout or '{}').get('frames') or []
    except (OSError, ValueError, subprocess.SubprocessError):
        return ''
    out = []

    def num(v, scale):
        a, _, b = str(v).partition('/')
        return int(round(float(a) / float(b or 1) * scale))
    for d in (frames[0].get('side_data_list') or []) if frames else []:
        t = d.get('side_data_type', '')
        try:
            if t == 'Mastering display metadata':
                out.append('master-display=G(%d,%d)B(%d,%d)R(%d,%d)WP(%d,%d)L(%d,%d)' % (
                    num(d['green_x'], 50000), num(d['green_y'], 50000), num(d['blue_x'], 50000),
                    num(d['blue_y'], 50000), num(d['red_x'], 50000), num(d['red_y'], 50000),
                    num(d['white_point_x'], 50000), num(d['white_point_y'], 50000),
                    num(d['max_luminance'], 10000), num(d['min_luminance'], 10000)))
            elif t == 'Content light level metadata':
                out.append('max-cll=%d,%d' % (int(d['max_content']), int(d['max_average'])))
        except (KeyError, ValueError, ZeroDivisionError):
            continue
    return ':'.join(out)


def color_args(v):
    """Recopie la colorimetrie de la source (primaires, transfert PQ/HLG, matrice, plage) dans la video encodee :
    sans elle, un film HDR serait lu comme du SDR (couleurs delavees)."""
    out = []
    for key, opt in (('color_primaries', '-color_primaries:v:0'), ('color_transfer', '-color_trc:v:0'),
                     ('color_space', '-colorspace:v:0'), ('color_range', '-color_range:v:0')):
        val = v.get(key)
        if val and val not in ('unknown', 'reserved', 'unspecified') and re.fullmatch(r'[a-z0-9\-]+', val):
            out += [opt, val]
    return out


def build_cmd(job, gpu, src, out, hwdecode):
    q = job['quality']
    cmd = [CFG['ffmpeg'], '-y', '-hide_banner', '-loglevel', 'error', '-nostdin', '-progress', 'pipe:1', '-nostats']
    # tout est copie (audio, sous-titres, pieces jointes, chapitres) sauf la 1re video ; voir stream_maps
    info = {}
    maps = stream_maps(src, info)
    job['fps'] = info.get('fps') or 0
    v = info.get('video') or {}
    bits, hdr, dovi = video_format(v)
    if dovi and str(dovi.get('dv_bl_signal_compatibility_id', '')) == '0':
        # Dolby Vision sans image de repli (profil 5...) : l'encodeur ne garde pas la couche Dolby Vision, le
        # resultat aurait des couleurs fausses (vert/violet) sur tous les lecteurs
        raise Unsupported('Dolby Vision profil %s sans repli HDR10 : impossible a reencoder sans fausser les couleurs, '
                          'original conserve' % dovi.get('dv_profile', '?'))
    deep = bits > 8         # source 10 bits (HDR, anime 10 bits...) : le resultat reste en 10 bits (Main 10)
    if gpu == 'cpu':
        params = 'log-level=error'
        if hdr == 'HDR10':
            mp = mastering_params(src)
            params += ':hdr10=1:hdr10-opt=1' + (':' + mp if mp else '')
        enc = ['-c:v:0', 'libx265', '-preset', q['cpu_preset'], '-crf', str(q['cpu_crf']), '-x265-params', params]
        if deep:
            enc += ['-pix_fmt:v:0', 'yuv420p10le', '-profile:v:0', 'main10']
    elif gpu == QSV:
        if hwdecode:
            cmd += ['-hwaccel', 'qsv', '-hwaccel_output_format', 'qsv']
        # qualite constante (ICQ) : -global_quality joue le role du CQ de NVENC. Pas de plafond de debit : le controle
        # du hub ignore deja un resultat qui ne fait pas gagner assez de place.
        enc = ['-c:v:0', 'hevc_qsv', '-preset', str(q.get('qsv_preset') or 'slow'),
               '-global_quality', str(q.get('qsv_quality') or 25)]
        if deep:
            enc += ['-profile:v:0', 'main10'] + ([] if hwdecode else ['-pix_fmt:v:0', 'p010le'])
    elif gpu == VAAPI:
        qp = str(q.get('amd_qp') or 24)
        if hwdecode:
            cmd += ['-hwaccel', 'vaapi', '-hwaccel_device', RENDER, '-hwaccel_output_format', 'vaapi']
            enc = ['-c:v:0', 'hevc_vaapi', '-rc_mode', 'CQP', '-qp', qp]
        else:       # decodage logiciel : l'image est envoyee au GPU (filtre sur la seule video encodee)
            cmd += ['-vaapi_device', RENDER]
            enc = ['-filter:v:0', 'format=%s|vaapi,hwupload' % ('p010' if deep else 'nv12'), '-c:v:0', 'hevc_vaapi',
                   '-rc_mode', 'CQP', '-qp', qp]
        if deep:
            enc += ['-profile:v:0', 'main10']
    elif gpu == AMF:
        qp = str(q.get('amd_qp') or 24)
        if hwdecode:
            cmd += ['-hwaccel', 'd3d11va']
        enc = ['-c:v:0', 'hevc_amf', '-usage', 'transcoding', '-quality', 'quality', '-rc', 'cqp',
               '-qp_i', qp, '-qp_p', qp]
        if deep:
            enc += ['-profile:v:0', 'main10', '-pix_fmt:v:0', 'p010le']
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
        if deep:    # images decodees par le GPU : deja en P010 ; decodage logiciel : conversion en P010
            enc += ['-profile:v:0', 'main10'] + ([] if hwdecode else ['-pix_fmt:v:0', 'p010le'])
    enc += color_args(v)
    cmd += LOCAL_ONLY + ['-i', src] + maps + ['-map_chapters', '0',
            '-map_metadata', '0', '-c', 'copy'] + info.get('codecs', []) + enc + [
            '-max_muxing_queue_size', '2048', '-f', 'matroska', out]
    return cmd


def run_ffmpeg(job, cmd, report):
    """Lance ffmpeg, remonte la progression au hub, s'arrete si le hub demande l'annulation."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                         errors='replace', **popen_priority())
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
    elif gpu == VAAPI:
        cmd += ['-hwaccel', 'vaapi', '-hwaccel_device', RENDER]
    elif gpu == AMF:
        cmd += ['-hwaccel', 'd3d11va']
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


DIRECT = {'used': 0, 'fallback': 0, 'why': ''}


def direct_source(job):
    """Chemin de la source sur le partage des medias (reglage « Acces direct aux medias » du host), si l'agent le
    voit et que le fichier a la taille attendue ; sinon None et la source est telechargee depuis le hub.
    Sous Windows, l'agent tourne en compte SYSTEM : le partage doit accepter le compte de la machine (ou l'invite)."""
    pol = STATE.get('policy') or {}
    root = pol.get('movies_root' if job.get('kind') == 'movie' else 'series_root') or ''
    rel = job.get('rel') or ''
    if not root or not rel:
        return None
    parts = [x for x in rel.split('/') if x]
    why = ''
    if not parts or any(x in ('.', '..') or (os.name == 'nt' and (':' in x or '\\' in x)) for x in parts):
        why = 'chemin refuse : %s' % rel
    else:
        path = os.path.join(root, *parts)
        try:
            size = os.path.getsize(path)
            if size == job.get('size'):
                DIRECT['used'] += 1
                log('job %d : lecture directe de %s' % (job['id'], path))
                return path
            why = 'taille differente sur le partage (%d au lieu de %s octets)' % (size, job.get('size'))
        except OSError as e:
            why = 'introuvable sur le partage : %s' % (e.strerror or e)
    DIRECT['fallback'] += 1
    DIRECT['why'] = why[:200]
    log('job %d : %s, telechargement depuis le hub' % (job['id'], why))
    return None


TRANSFER_TRIES = 8         # coupures reseau tolerees d'affilee pendant un transfert (agent a distance)
UPLOAD_CHUNK = 64 << 20     # envoi du resultat par morceaux de 64 Mo (relais limites a 100 Mo par requete)


def _retry_wait(tries, what, err):
    wait = min(60, 5 * 2 ** (tries - 1))
    log('%s interrompu (%s), nouvel essai dans %d s (%d/%d)' % (what, err, wait, tries, TRANSFER_TRIES))
    STOP.wait(wait)


def _transient(e):
    """Erreur reseau passagere (coupure, relais en defaut) qui merite un nouvel essai ?"""
    if isinstance(e, urllib.error.HTTPError):
        return e.code in (408, 429, 500, 502, 503, 504)
    return isinstance(e, (urllib.error.URLError, OSError, http.client.HTTPException, TimeoutError))


def download(job, dest, report):
    """Telecharge la source ; apres une coupure, reprend ou il en etait (requete Range) au lieu de tout refaire."""
    total = job.get('size') or 0
    st = {'done': 0}
    tries = 0
    with KeepAlive(report, 'download', lambda: st['done'] / total * 100 if total else 0) as ka:
        report(0, 'download', '')
        open(dest, 'wb').close()
        while True:
            h = headers(job)
            if st['done']:
                h['Range'] = 'bytes=%d-' % st['done']
            req = urllib.request.Request('%s/api/agent/jobs/%d/source' % (CFG['hub'], job['id']), headers=h)
            try:
                with urllib.request.urlopen(req, timeout=60) as r, open(dest, 'r+b') as f:
                    if st['done'] and r.status != 206:      # le serveur ignore la plage : on repart de zero
                        st['done'] = 0
                    f.seek(st['done'])
                    f.truncate()
                    while True:
                        if ka.cancel.is_set():
                            raise RuntimeError('annule')
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        st['done'] += len(chunk)
                if not total or st['done'] >= total:
                    break
                raise http.client.IncompleteRead(b'', total - st['done'])
            except RuntimeError:
                raise
            except Exception as e:
                if ka.cancel.is_set():
                    raise RuntimeError('annule')
                if isinstance(e, urllib.error.HTTPError) and e.code == 416 and total and st['done'] >= total:
                    break
                tries += 1
                if not _transient(e) or tries > TRANSFER_TRIES:
                    raise
                _retry_wait(tries, 'telechargement du job %d a %d %%' % (
                    job['id'], st['done'] * 100 // total if total else 0), e)
                continue
            tries = 0
    if ka.cancel.is_set():
        raise RuntimeError('annule')
    if total and st['done'] != total:
        raise RuntimeError('telechargement incomplet (%d/%d)' % (st['done'], total))


class BigBlocks:
    """Lecture par blocs de 1 Mo : http.client envoie sinon un fichier par blocs de 8 Ko (beaucoup d'appels
    systeme pour plusieurs Go). limit : nombre d'octets a lire au plus (un morceau de l'envoi)."""

    def __init__(self, f, limit=None, sent=None):
        self.f, self.left, self.sent = f, limit, sent

    def read(self, n=-1):
        size = 1 << 20 if self.left is None else min(1 << 20, self.left)
        if size <= 0:
            return b''
        data = self.f.read(size)
        if self.left is not None:
            self.left -= len(data)
        if self.sent is not None:
            self.sent['n'] += len(data)
        return data


def _upload_whole(job, path, size):
    """Ancien hub (< 1.23.0) : le fichier part en une seule requete."""
    with open(path, 'rb') as f:
        req = urllib.request.Request('%s/api/agent/jobs/%d/result' % (CFG['hub'], job['id']), data=BigBlocks(f), method='PUT',
                                     headers=headers(job, **{'Content-Type': 'application/octet-stream',
                                                             'Content-Length': str(size)}))
        with urllib.request.urlopen(req, timeout=3600) as r:
            r.read()


def upload(job, path, report):
    """Envoie le resultat par morceaux ; apres une coupure, le hub dit ce qu'il a deja recu et l'envoi reprend la."""
    size = os.path.getsize(path)
    st = {'n': 0}
    with KeepAlive(report, 'upload', lambda: st['n'] * 100 / size if size else 100):    # garde le bail
        try:
            st['n'] = call('GET', '/api/agent/jobs/%d/result' % job['id'], job=job)['received']
        except urllib.error.HTTPError as e:
            if e.code in (404, 405):
                return _upload_whole(job, path, size)
            raise
        tries = 0
        while True:
            offset = st['n']
            n = min(UPLOAD_CHUNK, size - offset)
            try:
                with open(path, 'rb') as f:
                    f.seek(offset)
                    req = urllib.request.Request(
                        '%s/api/agent/jobs/%d/result' % (CFG['hub'], job['id']), data=BigBlocks(f, n, st), method='PUT',
                        headers=headers(job, **{'Content-Type': 'application/octet-stream', 'Content-Length': str(n),
                                                'X-Upload-Offset': str(offset), 'X-Upload-Total': str(size)}))
                    with urllib.request.urlopen(req, timeout=600) as r:
                        res = json.loads(r.read() or b'{}')
                if res.get('status') == 'verifying':
                    return
                st['n'] = int(res.get('received', offset + n))
                tries = 0
                continue
            except Exception as e:
                if isinstance(e, urllib.error.HTTPError) and e.code == 416:
                    pass        # le hub n'a pas tout : on reprend a sa position
                else:
                    tries += 1
                    if not _transient(e) or tries > TRANSFER_TRIES:
                        raise
                    _retry_wait(tries, 'envoi du job %d a %d %%' % (job['id'], offset * 100 // size if size else 0), e)
            while True:     # position reelle cote hub (un morceau coupe en route a pu arriver en partie)
                try:
                    st['n'] = call('GET', '/api/agent/jobs/%d/result' % job['id'], job=job)['received']
                    break
                except Exception as e:
                    tries += 1
                    if not _transient(e) or tries > TRANSFER_TRIES:
                        raise
                    _retry_wait(tries, 'reprise de l envoi du job %d' % job['id'], e)


# ------------------------------------------------------------------ etat local (icone de la barre des taches)
# L'agent ecrit dans son dossier status.json (ce qu'il fait maintenant) et history.json (ses derniers fichiers) ;
# l'icone (tray.ps1, lancee dans la session de l'utilisateur) les lit. Rien n'est envoye nulle part.
LOCAL = {'jobs': {}, 'lock': threading.Lock()}
HISTORY_MAX = 200


def _write_json(name, data):
    path = os.path.join(CFG.get('dir') or '.', name)
    tmp = path + '.tmp'
    try:
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(data, f, ensure_ascii=False)
        os.replace(tmp, path)
    except OSError:
        pass


def status_job(gpu, new=None, **changes):
    with LOCAL['lock']:
        if new is not None:
            LOCAL['jobs'][str(gpu)] = {'file': os.path.basename(new.get('path') or ''), 'series': new.get('series', ''),
                                       'size': new.get('size') or 0, 'phase': 'download', 'pct': 0, 'speed': '',
                                       'started': time.time()}
        elif str(gpu) in LOCAL['jobs']:
            LOCAL['jobs'][str(gpu)].update(changes)


def read_history():
    try:
        with open(os.path.join(CFG.get('dir') or '.', 'history.json'), encoding='utf-8') as f:
            h = json.load(f)
        return h if isinstance(h, list) else []
    except (OSError, ValueError):
        return []


def status_done(gpu, job, outcome):
    with LOCAL['lock']:
        cur = LOCAL['jobs'].pop(str(gpu), None) or {}
        h = read_history()
        h.insert(0, {'file': os.path.basename(job.get('path') or ''), 'gpu': str(gpu), 'start': cur.get('started'),
                     'end': time.time(), 'src_size': job.get('size') or 0, 'out_size': outcome.get('out_size') or 0,
                     'result': outcome.get('result'), 'reason': str(outcome.get('reason') or '')[:200]})
        _write_json('history.json', h[:HISTORY_MAX])
    write_status()


def local_state():
    if STATE.get('updating'):
        return 'mise a jour', "mise à jour de l'agent"
    if LOCAL['jobs']:
        return 'travail', ''
    if STATE.get('local_pause'):
        return 'pause', LOCAL_PAUSE
    if not STATE.get('enabled'):
        return 'arret', 'host désactivé dans le hub'
    if STATE.get('paused'):
        return 'pause', 'file en pause sur le hub'
    if STATE.get('waiting'):
        return 'attente', STATE['waiting']
    return 'libre', 'rien à encoder pour le moment'


def write_status():
    state, why = local_state()
    with LOCAL['lock']:
        jobs = [dict(v, gpu=k) for k, v in sorted(LOCAL['jobs'].items())]
    pol = STATE.get('policy') or {}
    _write_json('status.json', {'version': VERSION, 'hub': CFG.get('hub', ''), 'state': state, 'why': why,
                                'jobs': jobs, 'updated': time.time(), 'local_pause': bool(STATE.get('local_pause')),
                                'policy': {'idle_only': bool(pol.get('idle_only')),
                                           'idle_minutes': pol.get('idle_minutes') or 10,
                                           'low_priority': bool(pol.get('low_priority'))},
                                'notice': LOCAL.get('notice', '')})


# Demandes de l'icone : la personne assise devant le PC peut mettre en pause ou changer ses conditions de travail.
# L'icone tourne avec les droits de l'utilisateur : elle depose un petit fichier JSON dans control\ (seul dossier
# ou les utilisateurs du PC peuvent ecrire), l'agent le lit puis l'efface.
POLICY_FROM_PC = ('idle_only', 'idle_minutes', 'low_priority')


def apply_request(req):
    if not isinstance(req, dict):
        return
    if isinstance(req.get('pause'), bool):
        STATE['local_pause'] = req['pause']
        try:
            save_config(local_pause=req['pause'])
        except (OSError, ValueError):
            pass
        LOCAL['notice'] = 'En pause : le fichier en cours est rendu au hub.' if req['pause'] else 'Reprise du travail.'
        log('pause demandee sur ce PC' if req['pause'] else 'reprise demandee sur ce PC')
    pol = req.get('policy')
    if isinstance(pol, dict):
        changes = {k: pol[k] for k in POLICY_FROM_PC if k in pol}
        try:
            r = call('POST', '/api/agent/policy', changes)
            STATE['policy'] = r.get('policy') or STATE.get('policy')
            update_conditions()
            LOCAL['notice'] = 'Réglages enregistrés sur le hub.'
            log('conditions changees depuis ce PC : %s' % json.dumps(changes))
        except urllib.error.HTTPError as e:
            try:
                why = json.loads(e.read() or b'{}').get('detail') or e.reason
            except ValueError:
                why = e.reason
            LOCAL['notice'] = 'Réglages refusés par le hub : %s' % why
        except Exception as e:
            LOCAL['notice'] = 'Hub injoignable, réglages non enregistrés : %s' % str(e)[:120]


def read_requests():
    folder = os.path.join(CFG.get('dir') or '.', 'control')
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith('.json'))
    except OSError:
        return
    for n in names[:20]:
        path = os.path.join(folder, n)
        try:
            if os.path.getsize(path) <= 4096:
                with open(path, encoding='utf-8-sig') as f:
                    req = json.load(f)
            else:
                req = None
        except (OSError, ValueError):
            req = None
        try:
            os.remove(path)
        except OSError:
            pass
        apply_request(req)


def status_loop():
    while not STOP.is_set():
        read_requests()
        write_status()
        STOP.wait(2)


TRAY_TASK = 'Reencodearr icone'


def ensure_tray():
    """Windows : installe l'icone (tray.ps1) et une tache planifiee qui la lance a l'ouverture de chaque session.
    L'agent tourne en compte SYSTEM, sans bureau : l'icone vit dans la session de l'utilisateur et lit status.json."""
    if os.name != 'nt' or CFG.get('tray') is False:
        return
    path = os.path.join(CFG['dir'], 'tray.ps1')
    try:
        with open(path, encoding='utf-8-sig') as f:
            same = f.read() == TRAY_PS1
    except OSError:
        same = False
    if not same:
        with open(path, 'w', encoding='utf-8-sig') as f:      # BOM : PowerShell 5.1 lit alors les accents
            f.write(TRAY_PS1)
    # icone deja ouverte avec l'ancien script (elle garde le verrou et la nouvelle s'effacerait) : on l'arrete,
    # la tache relancee juste apres ouvre la nouvelle version dans chaque session
    stop_old = ("Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
                "Where-Object { $_.CommandLine -like '*\\tray.ps1*' } | "
                "ForEach-Object { Invoke-CimMethod -InputObject $_ -MethodName Terminate | Out-Null }; ") if not same else ''
    control = os.path.join(CFG['dir'], 'control')
    os.makedirs(control, exist_ok=True)
    try:    # les utilisateurs du PC (S-1-5-32-545) peuvent y deposer leurs demandes, et seulement la
        subprocess.run(['icacls', control, '/grant', '*S-1-5-32-545:(OI)(CI)M'], capture_output=True, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        log('icone : droits du dossier control : %s' % e)
    ps = stop_old + ("$a = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -ExecutionPolicy Bypass "
          "-WindowStyle Hidden -File \"%s\"'; "
          "$t = New-ScheduledTaskTrigger -AtLogOn; "
          "$p = New-ScheduledTaskPrincipal -GroupId 'S-1-5-32-545' -RunLevel Limited; "
          "$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries "
          "-DontStopIfGoingOnBatteries -MultipleInstances Parallel; "
          "Register-ScheduledTask -TaskName '%s' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null; "
          "Start-ScheduledTask -TaskName '%s'; "
          # raccourci « Reencodearr » dans le menu Demarrer (tous les utilisateurs) : ouvre la fenetre de l'icone
          "$l = (New-Object -ComObject WScript.Shell).CreateShortcut("
          "(Join-Path $env:ProgramData 'Microsoft\\Windows\\Start Menu\\Programs\\Reencodearr.lnk')); "
          "$l.TargetPath = (Join-Path $env:SystemRoot 'System32\\WindowsPowerShell\\v1.0\\powershell.exe'); "
          "$l.Arguments = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File \"%s\" -Afficher'; "
          "$l.Description = 'Etat et historique de l agent Reencodearr'; $l.Save()"
          ) % (path.replace("'", "''"), TRAY_TASK, TRAY_TASK, path.replace("'", "''"))
    try:
        p = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps], capture_output=True,
                           text=True, encoding='utf-8', errors='replace', timeout=120)
        if p.returncode != 0:
            log('icone : tache planifiee non creee : %s' % (p.stderr.strip()[-200:] or p.returncode))
    except (OSError, subprocess.SubprocessError) as e:
        log('icone : %s' % e)


TRAY_PS1 = r'''# Icone Reencodearr (zone de notification). Lit status.json et history.json ecrits par l'agent ; les demandes
# (pause, reglages) sont deposees dans control\ et l'agent les applique. Lancee a l'ouverture de session par la
# tache planifiee « Reencodearr icone » ; elle-meme n'envoie rien sur le reseau. Quand ce script change (mise a
# jour de l'agent), l'agent arrete l'icone deja ouverte puis relance la tache : la nouvelle version s'affiche aussitot.
$ErrorActionPreference = 'SilentlyContinue'
Add-Type -AssemblyName System.Windows.Forms, System.Drawing
$Dir = Split-Path -Parent $MyInvocation.MyCommand.Path
$created = $false
$mutex = New-Object System.Threading.Mutex($true, 'Local\ReencodearrIcone', [ref]$created)
$show = New-Object System.Threading.EventWaitHandle($false, 'AutoReset', 'Local\ReencodearrIconeAfficher')
if (-not $created) { [void]$show.Set(); exit }      # deja lancee (raccourci du menu Demarrer) : on affiche sa fenetre
$ShowAtStart = $args -contains '-Afficher'

$cs = @'
using System;
using System.Drawing;
using System.Drawing.Drawing2D;
using System.Drawing.Text;
using System.Runtime.InteropServices;
using System.Windows.Forms;

namespace Reencodearr {
  public static class Theme {
    public static Color Bg = Color.FromArgb(15, 17, 21);
    public static Color Panel = Color.FromArgb(24, 27, 34);
    public static Color Panel2 = Color.FromArgb(32, 36, 45);
    public static Color Line = Color.FromArgb(43, 48, 59);
    public static Color Txt = Color.FromArgb(232, 234, 238);
    public static Color Muted = Color.FromArgb(140, 147, 161);
    public static Color Red = Color.FromArgb(229, 9, 20);
    public static Color Red2 = Color.FromArgb(255, 84, 96);
    public static Color Green = Color.FromArgb(47, 191, 113);
    public static Color Amber = Color.FromArgb(240, 166, 58);
    public static Color Blue = Color.FromArgb(76, 141, 255);

    public static Color ForState(string s) {
      switch (s) {
        case "travail": return Green;
        case "attente": case "pause": return Amber;
        case "mise a jour": return Blue;
        case "libre": return Muted;
        default: return Red;
      }
    }
    public static GraphicsPath Round(RectangleF r, float rad) {
      GraphicsPath p = new GraphicsPath();
      float d = Math.Min(rad * 2, Math.Min(r.Width, r.Height));
      if (d < 1) { p.AddRectangle(r); return p; }
      p.AddArc(r.X, r.Y, d, d, 180, 90);
      p.AddArc(r.Right - d, r.Y, d, d, 270, 90);
      p.AddArc(r.Right - d, r.Bottom - d, d, d, 0, 90);
      p.AddArc(r.X, r.Bottom - d, d, d, 90, 90);
      p.CloseFigure();
      return p;
    }
    public static void Logo(Graphics g, RectangleF r, float letter) {
      g.SmoothingMode = SmoothingMode.AntiAlias;
      g.TextRenderingHint = TextRenderingHint.AntiAliasGridFit;
      using (LinearGradientBrush b = new LinearGradientBrush(r, Red2, Color.FromArgb(140, 0, 12), 45f)) g.FillEllipse(b, r);
      using (Font f = new Font("Segoe UI", Math.Max(5f, r.Height * letter), FontStyle.Bold, GraphicsUnit.Pixel))
      using (StringFormat sf = new StringFormat()) {
        sf.Alignment = StringAlignment.Center; sf.LineAlignment = StringAlignment.Center;
        g.DrawString("R", f, Brushes.White, new RectangleF(r.X, r.Y + r.Height * 0.03f, r.Width, r.Height), sf);
      }
    }
  }

  public class Header : Control {
    public string Sub = "";
    public Header() { DoubleBuffered = true; Height = 84; Dock = DockStyle.Top; }
    protected override void OnPaint(PaintEventArgs e) {
      Graphics g = e.Graphics;
      using (LinearGradientBrush b = new LinearGradientBrush(ClientRectangle, Color.FromArgb(74, 10, 20), Theme.Bg, 0f))
        g.FillRectangle(b, ClientRectangle);
      Theme.Logo(g, new RectangleF(22, 18, 48, 48), 0.55f);
      g.TextRenderingHint = TextRenderingHint.ClearTypeGridFit;
      using (Font t = new Font("Segoe UI", 15f, FontStyle.Bold)) using (Brush w = new SolidBrush(Theme.Txt))
        g.DrawString("Reencodearr", t, w, 84, 17);
      using (Font s = new Font("Segoe UI", 9f)) using (Brush m = new SolidBrush(Theme.Muted))
        g.DrawString(Sub, s, m, 86, 47);
    }
  }

  public class Bar : Control {
    double v;
    public Color Fill = Theme.Red;
    public Bar() { DoubleBuffered = true; Height = 8; BackColor = Theme.Bg; }
    public double Value { get { return v; } set { v = Math.Max(0, Math.Min(100, value)); Invalidate(); } }
    protected override void OnPaint(PaintEventArgs e) {
      Graphics g = e.Graphics;
      g.SmoothingMode = SmoothingMode.AntiAlias;
      g.Clear(BackColor);
      RectangleF r = new RectangleF(0, 0, Width - 1, Height - 1);
      using (GraphicsPath p = Theme.Round(r, r.Height / 2)) using (Brush b = new SolidBrush(Theme.Panel2)) g.FillPath(b, p);
      float w = (float)((Width - 1) * v / 100.0);
      if (w < Height) { if (v <= 0) return; w = Height; }
      RectangleF f = new RectangleF(0, 0, w, Height - 1);
      using (GraphicsPath p = Theme.Round(f, f.Height / 2))
      using (LinearGradientBrush b = new LinearGradientBrush(new RectangleF(0, 0, Math.Max(2, w), Height), Fill, ControlPaint.Light(Fill, 0.5f), 0f))
        g.FillPath(b, p);
    }
  }

  public class Pill : Control {
    public Color Dot = Theme.Muted;
    public Pill() { DoubleBuffered = true; Height = 28; BackColor = Theme.Bg; Font = new Font("Segoe UI", 9.5f, FontStyle.Bold); }
    public void Set(string text, Color dot) {
      Text = text; Dot = dot;
      Width = TextRenderingWidth(text) + 40;
      Invalidate();
    }
    int TextRenderingWidth(string t) { return TextRenderer.MeasureText(t, Font).Width; }
    protected override void OnPaint(PaintEventArgs e) {
      Graphics g = e.Graphics;
      g.SmoothingMode = SmoothingMode.AntiAlias;
      g.Clear(BackColor);
      using (GraphicsPath p = Theme.Round(new RectangleF(0, 0, Width - 1, Height - 1), (Height - 1) / 2f))
      using (Brush b = new SolidBrush(Theme.Panel2)) g.FillPath(b, p);
      using (Brush d = new SolidBrush(Dot)) g.FillEllipse(d, 12, Height / 2 - 5, 10, 10);
      TextRenderer.DrawText(g, Text, Font, new Point(28, (Height - Font.Height) / 2), Theme.Txt);
    }
  }

  public class DarkColors : ProfessionalColorTable {
    public override Color ToolStripDropDownBackground { get { return Theme.Panel; } }
    public override Color ImageMarginGradientBegin { get { return Theme.Panel; } }
    public override Color ImageMarginGradientMiddle { get { return Theme.Panel; } }
    public override Color ImageMarginGradientEnd { get { return Theme.Panel; } }
    public override Color MenuBorder { get { return Theme.Line; } }
    public override Color MenuItemBorder { get { return Theme.Panel2; } }
    public override Color MenuItemSelected { get { return Theme.Panel2; } }
    public override Color MenuItemSelectedGradientBegin { get { return Theme.Panel2; } }
    public override Color MenuItemSelectedGradientEnd { get { return Theme.Panel2; } }
    public override Color MenuItemPressedGradientBegin { get { return Theme.Panel2; } }
    public override Color MenuItemPressedGradientEnd { get { return Theme.Panel2; } }
    public override Color SeparatorDark { get { return Theme.Line; } }
    public override Color SeparatorLight { get { return Theme.Line; } }
  }

  public class DarkRenderer : ToolStripProfessionalRenderer {
    public DarkRenderer() : base(new DarkColors()) { RoundedEdges = false; }
    protected override void OnRenderItemText(ToolStripItemTextRenderEventArgs e) {
      e.TextColor = e.Item.Enabled ? Theme.Txt : Theme.Muted;
      base.OnRenderItemText(e);
    }
  }

  public static class Icons {
    [DllImport("user32.dll")] static extern bool DestroyIcon(IntPtr handle);
    static IntPtr current = IntPtr.Zero, previous = IntPtr.Zero;

    // icone de la zone de notification : logo dans un anneau a la couleur de l'etat, rempli selon la progression
    public static Icon Tray(string state, double pct) {
      int s = Math.Max(16, SystemInformation.SmallIconSize.Width);
      using (Bitmap bmp = new Bitmap(s, s)) {
        using (Graphics g = Graphics.FromImage(bmp)) {
          g.SmoothingMode = SmoothingMode.AntiAlias;
          g.Clear(Color.Transparent);
          float w = Math.Max(2f, s / 7f);
          RectangleF r = new RectangleF(w / 2, w / 2, s - w - 0.5f, s - w - 0.5f);
          Color c = Theme.ForState(state);
          using (Pen back = new Pen(Color.FromArgb(80, c), w)) g.DrawEllipse(back, r);
          float sweep = state == "travail" ? (float)(3.6 * Math.Max(4, pct)) : 360f;
          using (Pen front = new Pen(c, w)) {
            if (sweep >= 359.5f) g.DrawEllipse(front, r); else g.DrawArc(front, r, -90, sweep);
          }
          RectangleF inner = RectangleF.Inflate(r, -w * 0.85f, -w * 0.85f);
          Theme.Logo(g, inner, 0.78f);
        }
        previous = current;
        current = bmp.GetHicon();
        return Icon.FromHandle(current);
      }
    }
    // l'icone precedente n'est plus affichee : on libere son handle systeme
    public static void Release() {
      if (previous != IntPtr.Zero) { DestroyIcon(previous); previous = IntPtr.Zero; }
    }
    public static Icon App() {
      using (Bitmap bmp = new Bitmap(32, 32)) {
        using (Graphics g = Graphics.FromImage(bmp)) { g.Clear(Color.Transparent); Theme.Logo(g, new RectangleF(1, 1, 30, 30), 0.62f); }
        return Icon.FromHandle(bmp.GetHicon());
      }
    }
  }
}
'@
Add-Type -TypeDefinition $cs -ReferencedAssemblies System.Windows.Forms, System.Drawing -ErrorAction Stop
$T = [Reencodearr.Theme]
[System.Windows.Forms.Application]::EnableVisualStyles()

$Labels = @{ travail = 'Au travail'; attente = 'En attente'; pause = 'En pause'; libre = 'Disponible';
             arret = 'Désactivé'; 'mise a jour' = 'Mise à jour'; absent = 'Agent arrêté' }
$Results = @{ envoye = 'Encodé'; echec = 'Échec'; rendu = 'Rendu'; ignore = 'Ignoré'; annule = 'Annulé' }
$ResultColors = @{ envoye = $T::Green; echec = $T::Red2; rendu = $T::Amber; ignore = $T::Muted; annule = $T::Muted }
$Phases = @{ download = 'Téléchargement'; encode = 'Encodage'; check = 'Contrôle'; upload = 'Envoi au hub' }

function Read-Json($name) {
  $p = Join-Path $Dir $name
  if (-not (Test-Path $p)) { return $null }
  try { return (Get-Content -Raw -Encoding UTF8 $p | ConvertFrom-Json) } catch { return $null }
}
function Size($b) { if ($b -ge 1e9) { '{0:N1} Go' -f ($b / 1e9) } else { '{0:N0} Mo' -f ($b / 1e6) } }
function Send-Request($obj) {
  # demande deposee dans control\ : l'agent (compte SYSTEM) la lit dans les 2 secondes, puis l'efface
  try {
    $p = Join-Path $Dir ('control\' + [DateTime]::UtcNow.Ticks + '.json')
    [System.IO.File]::WriteAllText($p, ($obj | ConvertTo-Json -Compress -Depth 4))
    return $true
  } catch {
    [void][System.Windows.Forms.MessageBox]::Show("Impossible de transmettre la demande à l'agent.`n$($_.Exception.Message)", 'Reencodearr')
    return $false
  }
}
function New-Button($text, $primary) {
  $b = New-Object System.Windows.Forms.Button
  $b.Text = $text; $b.FlatStyle = 'Flat'; $b.FlatAppearance.BorderSize = $(if ($primary) { 0 } else { 1 })
  $b.FlatAppearance.BorderColor = $T::Line
  $b.BackColor = $(if ($primary) { $T::Red } else { $T::Panel2 }); $b.ForeColor = [System.Drawing.Color]::White
  $b.FlatAppearance.MouseOverBackColor = $(if ($primary) { $T::Red2 } else { $T::Line })
  $b.Font = New-Object System.Drawing.Font 'Segoe UI', 9.5; $b.Size = New-Object System.Drawing.Size 150, 36
  $b.Cursor = [System.Windows.Forms.Cursors]::Hand
  return $b
}
function New-Label($text, $x, $y, $w, $h, $color, $size, $bold) {
  $l = New-Object System.Windows.Forms.Label
  $l.Text = $text; $l.Location = New-Object System.Drawing.Point $x, $y; $l.Size = New-Object System.Drawing.Size $w, $h
  $l.ForeColor = $color; $l.BackColor = $T::Bg; $l.AutoEllipsis = $true
  $l.Font = New-Object System.Drawing.Font 'Segoe UI', $size, $(if ($bold) { [System.Drawing.FontStyle]::Bold } else { [System.Drawing.FontStyle]::Regular })
  return $l
}

# ------------------------------------------------------------------ fenetre principale
$form = New-Object System.Windows.Forms.Form
$form.Text = 'Reencodearr'
$form.ClientSize = New-Object System.Drawing.Size 600, 610
$form.FormBorderStyle = 'FixedSingle'; $form.MaximizeBox = $false
$form.StartPosition = 'CenterScreen'; $form.BackColor = $T::Bg; $form.ForeColor = $T::Txt
$form.Font = New-Object System.Drawing.Font 'Segoe UI', 9
$form.Icon = [Reencodearr.Icons]::App()
$head = New-Object Reencodearr.Header
$head.Sub = "Ce PC encode la bibliothèque quand tu ne t'en sers pas"
$form.Controls.Add($head)
$pill = New-Object Reencodearr.Pill
$pill.Location = New-Object System.Drawing.Point 22, 100
$form.Controls.Add($pill)
$why = New-Label '' 22, 132, 556, 20 $T::Muted 9 $false
$form.Controls.Add($why)
$empty = New-Label 'Aucun fichier en cours.' 22, 168, 556, 20 $T::Muted 9.5 $false
$form.Controls.Add($empty)
$slots = @()
for ($i = 0; $i -lt 3; $i++) {
  $y = 162 + $i * 62
  $n = New-Label '' 22, $y, 556, 20 $T::Txt 10 $true
  $d = New-Label '' 22, ($y + 21), 556, 18 $T::Muted 9 $false
  $b = New-Object Reencodearr.Bar
  $b.Location = New-Object System.Drawing.Point 22, ($y + 42); $b.Size = New-Object System.Drawing.Size 556, 8
  $form.Controls.AddRange(@($n, $d, $b)); $slots += ,@($n, $d, $b)
}
$histTitle = New-Label 'Ce que ce PC a fait' 22, 354, 556, 22 $T::Txt 10.5 $true
$histSum = New-Label '' 22, 376, 556, 18 $T::Muted 9 $false
$form.Controls.AddRange(@($histTitle, $histSum))

$grid = New-Object System.Windows.Forms.DataGridView
$grid.Location = New-Object System.Drawing.Point 22, 400; $grid.Size = New-Object System.Drawing.Size 556, 150
$grid.BackgroundColor = $T::Bg; $grid.BorderStyle = 'None'; $grid.GridColor = $T::Line
$grid.RowHeadersVisible = $false; $grid.AllowUserToAddRows = $false; $grid.AllowUserToResizeRows = $false
$grid.AllowUserToResizeColumns = $false; $grid.ReadOnly = $true; $grid.SelectionMode = 'FullRowSelect'
$grid.MultiSelect = $false; $grid.EnableHeadersVisualStyles = $false; $grid.ColumnHeadersBorderStyle = 'None'
$grid.CellBorderStyle = 'SingleHorizontal'; $grid.ColumnHeadersHeightSizeMode = 'DisableResizing'
$grid.ColumnHeadersHeight = 28; $grid.RowTemplate.Height = 26; $grid.ShowCellToolTips = $true
$grid.ColumnHeadersDefaultCellStyle.BackColor = $T::Panel; $grid.ColumnHeadersDefaultCellStyle.ForeColor = $T::Muted
$grid.ColumnHeadersDefaultCellStyle.SelectionBackColor = $T::Panel
$grid.DefaultCellStyle.BackColor = $T::Bg; $grid.DefaultCellStyle.ForeColor = $T::Txt
$grid.DefaultCellStyle.SelectionBackColor = $T::Panel2; $grid.DefaultCellStyle.SelectionForeColor = $T::Txt
foreach ($c in @(@('fin', 'Fin', 92), @('file', 'Fichier', 0), @('res', 'Résultat', 90), @('gain', 'Gain', 60))) {
  $i = $grid.Columns.Add($c[0], $c[1])
  if ($c[2]) { $grid.Columns[$i].Width = $c[2] } else { $grid.Columns[$i].AutoSizeMode = 'Fill' }
  $grid.Columns[$i].SortMode = 'NotSortable'
}
$form.Controls.Add($grid)

$btnPause = New-Button 'Mettre en pause' $true
$btnPause.Location = New-Object System.Drawing.Point 22, 560
$btnSet = New-Button 'Réglages…' $false
$btnSet.Location = New-Object System.Drawing.Point 182, 560
$btnHub = New-Button 'Ouvrir le hub' $false
$btnHub.Location = New-Object System.Drawing.Point 342, 560; $btnHub.Width = 120
$notice = New-Label '' 472, 560, 110, 36 $T::Muted 8 $false
$form.Controls.AddRange(@($btnPause, $btnSet, $btnHub, $notice))
$form.Add_FormClosing({ if ($_.CloseReason -eq 'UserClosing') { $_.Cancel = $true; $form.Hide() } })

# ------------------------------------------------------------------ reglages
function Show-Settings {
  $st = Read-Json 'status.json'
  $pol = if ($st -and $st.policy) { $st.policy } else { [pscustomobject]@{ idle_only = $false; idle_minutes = 10; low_priority = $false } }
  $d = New-Object System.Windows.Forms.Form
  $d.Text = 'Reencodearr : réglages'; $d.ClientSize = New-Object System.Drawing.Size 520, 330
  $d.FormBorderStyle = 'FixedDialog'; $d.MaximizeBox = $false; $d.MinimizeBox = $false
  $d.StartPosition = 'CenterScreen'; $d.BackColor = $T::Bg; $d.ForeColor = $T::Txt; $d.Icon = $form.Icon
  $d.Font = New-Object System.Drawing.Font 'Segoe UI', 9.5
  $h = New-Object Reencodearr.Header; $h.Sub = 'Réglages de ce PC'; $d.Controls.Add($h)
  $idle = New-Object System.Windows.Forms.CheckBox
  $idle.Text = "Travailler seulement quand personne n'a touché le PC depuis"
  $idle.Location = New-Object System.Drawing.Point 24, 104; $idle.Size = New-Object System.Drawing.Size 380, 24
  $idle.ForeColor = $T::Txt; $idle.Checked = [bool]$pol.idle_only
  $num = New-Object System.Windows.Forms.NumericUpDown
  $num.Minimum = 1; $num.Maximum = 240; $num.Value = [Math]::Max(1, [Math]::Min(240, [int]$pol.idle_minutes))
  $num.Location = New-Object System.Drawing.Point 408, 104; $num.Width = 56
  $num.BackColor = $T::Panel2; $num.ForeColor = $T::Txt; $num.BorderStyle = 'FixedSingle'
  $min = New-Label 'min' 468, 107, 40, 20 $T::Muted 9.5 $false
  $hint = New-Label "Le PC compte comme utilisé si une session est ouverte, déverrouillée, et que le clavier ou la souris ont servi pendant ce délai. Dès que tu reviens, le fichier en cours est rendu au hub." 44, 132, 450, 52 $T::Muted 8.5 $false
  $low = New-Object System.Windows.Forms.CheckBox
  $low.Text = "Priorité basse : le PC reste fluide pendant l'encodage"
  $low.Location = New-Object System.Drawing.Point 24, 192; $low.Size = New-Object System.Drawing.Size 470, 24
  $low.ForeColor = $T::Txt; $low.Checked = [bool]$pol.low_priority
  $note = New-Label "Ces réglages sont enregistrés sur le hub (onglet Hosts, Réglages du host)." 24, 228, 470, 20 $T::Muted 8.5 $false
  $ok = New-Button 'Enregistrer' $true; $ok.Location = New-Object System.Drawing.Point 352, 270
  $cancel = New-Button 'Annuler' $false; $cancel.Location = New-Object System.Drawing.Point 192, 270
  $ok.DialogResult = 'OK'; $cancel.DialogResult = 'Cancel'; $d.AcceptButton = $ok; $d.CancelButton = $cancel
  $d.Controls.AddRange(@($idle, $num, $min, $hint, $low, $note, $ok, $cancel))
  if ($d.ShowDialog() -eq 'OK') {
    if (Send-Request @{ policy = @{ idle_only = $idle.Checked; idle_minutes = [int]$num.Value; low_priority = $low.Checked } }) {
      $notice.Text = 'Réglages envoyés…'
    }
  }
  $d.Dispose()
}
function Toggle-Pause {
  $st = Read-Json 'status.json'
  $paused = $st -and $st.local_pause
  if (Send-Request @{ pause = (-not $paused) }) { $notice.Text = $(if ($paused) { 'Reprise demandée…' } else { 'Pause demandée…' }) }
}

# ------------------------------------------------------------------ icone et menu
$tray = New-Object System.Windows.Forms.NotifyIcon
$menu = New-Object System.Windows.Forms.ContextMenuStrip
$menu.Renderer = New-Object Reencodearr.DarkRenderer
$menu.BackColor = $T::Panel; $menu.ForeColor = $T::Txt; $menu.ShowImageMargin = $false
$menu.Font = New-Object System.Drawing.Font 'Segoe UI', 9.5
$mState = $menu.Items.Add('Reencodearr'); $mState.Enabled = $false
[void]$menu.Items.Add('-')
$mPause = $menu.Items.Add('Mettre en pause'); $mPause.Add_Click({ Toggle-Pause })
$mShow = $menu.Items.Add('Afficher'); $mShow.Add_Click({ $form.Show(); $form.Activate() })
$mSet = $menu.Items.Add('Réglages…'); $mSet.Add_Click({ Show-Settings })
$mHub = $menu.Items.Add('Ouvrir le hub'); $mHub.Add_Click({ if ($script:hub) { Start-Process $script:hub } })
$mLog = $menu.Items.Add('Ouvrir le journal'); $mLog.Add_Click({ Start-Process notepad.exe (Join-Path $Dir 'agent.log') })
[void]$menu.Items.Add('-')
$mHide = $menu.Items.Add("Masquer l'icône"); $mHide.Add_Click({ $tray.Visible = $false; [System.Windows.Forms.Application]::Exit() })
$tray.ContextMenuStrip = $menu
$tray.Add_MouseClick({ if ($_.Button -eq 'Left') { $form.Show(); $form.Activate() } })
$btnPause.Add_Click({ Toggle-Pause })
$btnSet.Add_Click({ Show-Settings })
$btnHub.Add_Click({ if ($script:hub) { Start-Process $script:hub } })
$script:hub = ''
$script:histStamp = ''
$script:iconKey = ''

function Refresh {
  $st = Read-Json 'status.json'
  $s = 'absent'; $w = "l'agent ne donne plus de nouvelles"; $jobs = @(); $paused = $false
  $now = ((Get-Date).ToUniversalTime() - [DateTime]'1970-01-01').TotalSeconds
  if ($st -and $now - $st.updated -lt 60) {
    $s = $st.state; $w = $st.why; $jobs = @($st.jobs | Where-Object { $_ }); $script:hub = $st.hub; $paused = [bool]$st.local_pause
    if ($st.notice) { $notice.Text = $st.notice }
  }
  $pct = 0
  if ($jobs.Count) { $pct = ($jobs | Measure-Object -Property pct -Average).Average }
  $key = '{0}-{1}' -f $s, [int]($pct / 2)
  if ($key -ne $script:iconKey) {
    $script:iconKey = $key
    $tray.Icon = [Reencodearr.Icons]::Tray($s, $pct)
    [Reencodearr.Icons]::Release()
  }
  $tip = 'Reencodearr : ' + $Labels[$s]
  if ($jobs.Count) { $tip += (' {0:N0} %' -f $pct) + ' - ' + $jobs[0].file } elseif ($w) { $tip += ' - ' + $w }
  $tray.Text = $tip.Substring(0, [Math]::Min(63, $tip.Length))
  $mState.Text = $Labels[$s] + $(if ($w -and -not $jobs.Count) { ' : ' + $w } else { '' })
  $mPause.Text = $(if ($paused) { 'Reprendre' } else { 'Mettre en pause' })
  $btnPause.Text = $mPause.Text
  $mPause.Enabled = $s -ne 'absent'; $btnPause.Enabled = $mPause.Enabled; $mSet.Enabled = $mPause.Enabled; $btnSet.Enabled = $mPause.Enabled
  $pill.Set($Labels[$s], [Reencodearr.Theme]::ForState($s))
  $why.Text = $(if ($w -and -not $jobs.Count) { $w.Substring(0, 1).ToUpper() + $w.Substring(1) } else { '' })
  $empty.Visible = -not $jobs.Count
  for ($i = 0; $i -lt 3; $i++) {
    $n, $d, $b = $slots[$i]
    if ($i -lt $jobs.Count) {
      $j = $jobs[$i]
      $n.Text = $j.file
      $parts = @($Phases[$j.phase], ('{0:N1} %' -f $j.pct))
      if ($j.speed) { $parts += $j.speed }
      if ($j.size) { $parts += (Size $j.size) }
      $parts += $(if ($j.gpu -eq 'cpu') { 'processeur' } elseif ($j.gpu -match '^\d+$') { 'GPU ' + $j.gpu } else { 'GPU ' + $j.gpu.ToUpper() })
      $d.Text = $parts -join '  ·  '
      $b.Fill = $(if ($j.phase -eq 'encode') { $T::Red } else { $T::Blue })
      $b.Value = [double]$j.pct
      $n.Visible = $true; $d.Visible = $true; $b.Visible = $true
    } else { $n.Visible = $false; $d.Visible = $false; $b.Visible = $false }
  }
  $hp = Join-Path $Dir 'history.json'
  $stamp = if (Test-Path $hp) { (Get-Item $hp).LastWriteTimeUtc.Ticks } else { '' }
  if ($stamp -ne $script:histStamp) {
    $script:histStamp = $stamp
    $h = Read-Json 'history.json'
    $grid.Rows.Clear()
    $done = 0; $saved = 0; $since = $null
    foreach ($e in @($h)) {
      if (-not $e) { continue }
      $end = ([DateTime]'1970-01-01').AddSeconds($e.end).ToLocalTime()
      $since = $end
      $gain = ''
      if ($e.result -eq 'envoye' -and $e.src_size) {
        $gain = '{0:N0} %' -f (100 * (1 - $e.out_size / $e.src_size)); $done++; $saved += $e.src_size - $e.out_size
      }
      $r = $grid.Rows.Add($end.ToString('dd/MM HH:mm'), $e.file, $Results[$e.result], $gain)
      $grid.Rows[$r].Cells[2].Style.ForeColor = $ResultColors[$e.result]
      if ($e.reason) { $grid.Rows[$r].Cells[2].ToolTipText = $e.reason; $grid.Rows[$r].Cells[1].ToolTipText = $e.reason }
    }
    $grid.ClearSelection()
    if ($done) {
      $histSum.Text = '{0} fichier(s) encodé(s), {1} gagnés depuis le {2} (le hub vérifie chaque fichier avant de remplacer l''original)' -f $done, (Size $saved), $since.ToString('dd/MM')
    } else { $histSum.Text = "Rien de terminé pour l'instant. Chaque fichier encodé par ce PC apparaîtra ici." }
  }
}

$timer = New-Object System.Windows.Forms.Timer
$timer.Interval = 1500
$timer.Add_Tick({ if ($show.WaitOne(0)) { $form.Show(); $form.Activate() }; Refresh })
$tray.Visible = $true
Refresh
$timer.Start()
if ($ShowAtStart) { $form.Show() }
[System.Windows.Forms.Application]::Run()
$tray.Visible = $false
'''


def process(job, gpu):
    # un dossier par reservation : si le hub redonne le job a un autre GPU de la machine, les deux workers
    # ne partagent jamais le meme fichier source
    work = os.path.join(CFG['dir'], 'work', '%d-%s' % (job['id'], job.get('token') or 'gpu' + str(gpu)))
    os.makedirs(work, exist_ok=True)
    src = os.path.join(work, 'source' + os.path.splitext(job['path'])[1])
    out = os.path.join(work, 'out.mkv')

    def report(pct, phase, speed):
        status_job(gpu, phase=phase, pct=round(pct, 1), speed=speed)
        if phase != 'upload' and must_yield():
            yielded['why'] = waiting_reason()
            return True         # arrete ffmpeg (ou le telechargement) : le fichier est rendu au hub
        try:
            return bool(call('POST', '/api/agent/jobs/%d/progress' % job['id'],
                             {'progress': round(pct, 1), 'phase': phase, 'speed': speed}, timeout=15,
                             job=job).get('cancel'))
        except Exception:
            return False

    yielded = {}
    outcome = {'result': 'echec', 'reason': 'arret de l agent'}
    status_job(gpu, new=job)

    def fail(reason, final=False, skip=False):
        requeue = bool(yielded)
        if requeue:
            reason = yielded['why']
        # « annule » : le hub a repris le fichier (annulation, redemarrage du hub) ; ce n'est pas un echec du PC
        result = 'rendu' if requeue else 'ignore' if skip else 'annule' if reason == 'annule' else 'echec'
        outcome.update(result=result, reason=reason)
        log('job %d : %s : %s' % (job['id'], 'rendu au hub' if requeue else 'ignore' if skip else 'echec', reason))
        try:
            body = {'reason': reason, 'final': final and not requeue, 'requeue': requeue}
            if skip and not requeue:
                body['skip'] = True
            call('POST', '/api/agent/jobs/%d/fail' % job['id'], body, job=job)
        except Exception as e:
            log('impossible de prevenir le hub : %s' % e)

    try:
        direct = direct_source(job)
        free = shutil.disk_usage(work).free
        if free < (job.get('size') or 0) * (1 if direct else 2) + (2 << 30):
            return fail('espace disque insuffisant sur %s' % CFG['dir'])
        log('job %d : %s (GPU %s)' % (job['id'], job['path'], gpu))
        if direct:
            src = direct        # lu sur le partage des medias : pas de telechargement depuis le hub
            report(0, 'encode', '')
        else:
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
        outcome.update(result='envoye', reason='', out_size=os.path.getsize(out))
        log('job %d : envoye (%.2f -> %.2f Go)' % (job['id'], os.path.getsize(src) / 1e9, os.path.getsize(out) / 1e9))
    except Unsupported as e:
        fail(str(e), skip=True)
    except Exception as e:
        fail(str(e)[:250])
    finally:
        shutil.rmtree(work, ignore_errors=True)
        status_done(gpu, job, outcome)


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


def save_config(**changes):
    """Ecrit config.json d'un coup (fichier temporaire puis renommage) : jamais de configuration a moitie ecrite."""
    path = os.path.join(CFG['dir'], 'config.json')
    with open(path) as f:
        conf = json.load(f)
    conf.update(changes)
    tmp = path + '.new'
    with open(tmp, 'w') as f:
        json.dump(conf, f)
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)


def take_new_token(token):
    """Jeton renouvele par le hub : enregistre d'abord (un redemarrage ne doit pas repartir avec l'ancien, refuse
    10 min apres la bascule), puis utilise pour les appels suivants."""
    if not isinstance(token, str) or not 20 <= len(token) <= 200 or token == CFG.get('token'):
        return False
    try:
        save_config(token=token)
    except Exception as e:
        log('nouveau jeton impossible a enregistrer (%s) : on garde l actuel' % e)
        return False
    CFG['token'] = token
    log('nouveau jeton recu du hub et enregistre')
    return True


def set_hub(new):
    """Enregistre la nouvelle adresse du hub : config.json, et sous Windows run.ps1 / boot.ps1 (qui la contiennent)."""
    old = CFG['hub']
    save_config(hub=new)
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
            pol = r.get('policy') or {}
            if pol != STATE.get('policy'):     # nouvelles conditions : appliquees avant qu'un worker prenne un fichier
                STATE['policy'] = pol
                update_conditions()
            STATE.update(enabled=r.get('enabled', False), gpus=r.get('gpus_enabled', []), paused=r.get('paused', False))
            maybe_migrate(r.get('hub_url'))
            if r.get('new_token'):
                take_new_token(r['new_token'])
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
                and not waiting_reason() and slot_ok(gpu):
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
    STATE['local_pause'] = bool(CFG.get('local_pause'))
    log('agent %s demarre (hub %s)%s' % (VERSION, CFG['hub'], ', en pause sur ce PC' if STATE['local_pause'] else ''))
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=conditions_loop, daemon=True).start()
    threading.Thread(target=status_loop, daemon=True).start()
    threading.Thread(target=ensure_tray, daemon=True).start()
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
