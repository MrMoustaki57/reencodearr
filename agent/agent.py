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
import base64
import http.client
import json
import os
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

VERSION = '1.20.0'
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
# Appels au pilote NVIDIA (nvidia-smi, pnputil, Gestionnaire de peripheriques) : quand le pilote plante, ces
# programmes peuvent rester bloques dans le noyau, et subprocess.run attend alors sans fin malgre son timeout (le
# processus ne meurt pas). Avant 1.17.3, tout l'agent se figeait ainsi : plus de battement de coeur, hote « hors
# ligne », icone « Agent arrete ». run_bounded rend la main a l'appelant quoi qu'il arrive ; un appel encore bloque
# n'est pas relance par-dessus (pas d'empilement), et l'agent reprend tout seul quand le pilote revient.
_STUCK = {}                         # cle -> (thread encore bloque, depuis quand)
_STUCK_LOCK = threading.Lock()
RUN_GRACE = 10                      # secondes laissees en plus du timeout avant de declarer l'appel bloque


class StuckError(TimeoutError):
    pass


def run_bounded(cmd, timeout, key=None, **kw):
    key = key or os.path.basename(str(cmd[0])).lower()
    with _STUCK_LOCK:
        th, since = _STUCK.get(key, (None, 0))
        if th is not None:
            if th.is_alive():
                raise StuckError('%s bloque depuis %d min' % (key, (time.time() - since) // 60))
            del _STUCK[key]
            log('%s ne bloque plus' % key)
    box = {}

    def go():
        try:
            box['p'] = subprocess.run(cmd, timeout=timeout, **kw)
        except BaseException as e:      # noqa: B902 (rendu a l'appelant tel quel)
            box['e'] = e
    th = threading.Thread(target=go, daemon=True, name='run-' + key)
    th.start()
    th.join(timeout + RUN_GRACE)
    if th.is_alive():
        with _STUCK_LOCK:
            _STUCK[key] = (th, time.time())
        log('%s ne repond plus depuis %d s (pilote plante ?) : l agent continue sans' % (key, timeout + RUN_GRACE))
        raise StuckError('%s bloque' % key)
    if 'e' in box:
        raise box['e']
    return box['p']


def stuck(key):
    with _STUCK_LOCK:
        th = _STUCK.get(key, (None, 0))[0]
    return bool(th and th.is_alive())


_HAS_NVIDIA = {'v': None}
_NV_SEEN = {'v': False}            # une carte NVIDIA a deja ete vue depuis le demarrage de l'agent
_NV_LOST = {'t': 0, 'msg': '', 'restart': 0}   # diagnostic de la carte disparue (garde 2 min), derniere relance
NV_RESTART_EVERY = 3600            # au plus une relance du pilote par heure


def gpu_info():
    gpus = []
    try:
        out = run_bounded(['nvidia-smi', '--query-gpu=index,name,memory.total,memory.used',
                           '--format=csv,noheader,nounits'], 15, capture_output=True, text=True, encoding='utf-8',
                          errors='replace').stdout
        for line in out.strip().splitlines():
            i, name, tot, used = [x.strip() for x in line.split(',')]
            gpus.append({'id': i, 'name': name, 'mem_total': int(tot), 'mem_used': int(used)})
    except Exception:
        pass
    if gpus and _HAS_NVIDIA['v'] is False:
        # la carte revient (pilote relance, PC redemarre...) : on refait tout de suite le test NVENC
        _TESTS.pop('hevc_nvenc', None)
        _NV_LOST.update(msg='', t=0)
        log('carte NVIDIA de nouveau visible : %s' % ', '.join(g['name'] for g in gpus))
    elif not gpus and _HAS_NVIDIA['v']:
        log('carte NVIDIA plus visible (nvidia-smi ne renvoie plus rien)')
    if gpus:
        _NV_SEEN['v'] = True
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
    # un test reussi vaut 10 minutes ; un echec est refait chaque minute, pour reprendre vite quand ca remarche
    if st and time.time() - st['t'] < (600 if st['ok'] else 60):
        return st['ok'], st['err']
    ok, err = False, ''
    if ffmpeg_has(encoder):
        try:
            p = run_bounded([CFG['ffmpeg'], '-v', 'error', '-nostdin'] + list(pre) + [
                             '-f', 'lavfi', '-i', 'color=c=black:s=256x256'] + list(vf) + [
                             '-frames:v', '1', '-c:v', encoder, '-f', 'null', '-'], 60, key='test-' + encoder,
                            capture_output=True, text=True, encoding='utf-8', errors='replace')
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
        out = run_bounded(['nvidia-smi', '--query-gpu=driver_version', '--format=csv,noheader'], 15, capture_output=True,
                          text=True, encoding='utf-8', errors='replace').stdout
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
    ok, err = encoder_status('hevc_nvenc')
    if not ok and not _HAS_NVIDIA['v']:
        err = nvidia_lost() or err
    return ok, err


def nvidia_pnp():
    """Windows : cartes NVIDIA du Gestionnaire de peripheriques, [{'id', 'name', 'status', 'code'}].
    code : code d'erreur du peripherique (43 : Windows a arrete le peripherique, pilote plante), 0 si tout va bien."""
    if os.name != 'nt':
        return []
    try:
        out = run_bounded(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command',
                              "Get-CimInstance Win32_PnPEntity -Filter \"PNPClass='Display'\" | "
                              "Where-Object { $_.Name -like '*NVIDIA*' } | ForEach-Object { "
                              "$_.PNPDeviceID + '|' + $_.Name + '|' + $_.Status + '|' + $_.ConfigManagerErrorCode }"],
                          60, key='pnp', capture_output=True, text=True, encoding='utf-8', errors='replace').stdout
    except Exception:
        return []
    cards = []
    for line in out.strip().splitlines():
        parts = line.strip().split('|')
        if len(parts) == 4 and parts[0]:
            try:
                code = int(parts[3] or 0)
            except ValueError:
                code = 0
            cards.append({'id': parts[0], 'name': parts[1], 'status': parts[2], 'code': code})
    return cards


def nvidia_restart(card):
    """Relance la carte NVIDIA plantee (comme Windows apres un blocage du pilote). L'agent tourne en SYSTEM."""
    _NV_LOST['restart'] = time.time()
    log('carte NVIDIA %s en erreur (code %s) : relance du pilote' % (card['name'], card['code']))
    try:
        p = run_bounded(['pnputil', '/restart-device', card['id']], 120, capture_output=True, text=True,
                        encoding='utf-8', errors='replace')
        log('relance du pilote NVIDIA : %s' % ((p.stdout + p.stderr).strip().splitlines() or ['terminee'])[-1][:200])
        return p.returncode == 0
    except Exception as e:
        log('relance du pilote NVIDIA impossible : %s' % e)
        return False


def nvidia_lost():
    """nvidia-smi ne voit plus de carte : explication pour l'onglet Hosts, et sous Windows relance d'un pilote plante
    (au plus une fois par heure, jamais pendant un encodage NVIDIA). '' si aucune carte NVIDIA n'est attendue."""
    now = time.time()
    if _NV_LOST['t'] and now - _NV_LOST['t'] < 120:
        return _NV_LOST['msg']
    if stuck('nvidia-smi'):
        msg = ('pilote NVIDIA bloque (nvidia-smi ne repond plus) : l agent reprend seul quand il revient, '
               'sinon redemarrer le PC')
        _NV_LOST.update(t=now, msg=msg[:200])
        return _NV_LOST['msg']
    cards = nvidia_pnp()
    msg = ''
    broken = [c for c in cards if c['code'] or c['status'].lower() not in ('ok', '')]
    if broken:
        c = broken[0]
        msg = ('carte %s en erreur dans le Gestionnaire de peripheriques (code %s) : pilote NVIDIA plante'
               % (c['name'], c['code']))
        with BUSY_LOCK:
            nvidia_busy = any(g not in ('cpu', QSV, VAAPI, AMF) for g in BUSY)
        if not nvidia_busy and now - _NV_LOST['restart'] >= NV_RESTART_EVERY:
            msg += ', relance du pilote %s' % ('faite' if nvidia_restart(c) else 'echouee')
        else:
            msg += ', nouvel essai de relance a %s' % time.strftime('%H:%M', time.localtime(_NV_LOST['restart'] + NV_RESTART_EVERY))
        msg += ' ; si ca persiste, redemarrer le PC'
    elif cards:
        msg = 'carte %s presente mais nvidia-smi ne repond pas : redemarrer le PC' % cards[0]['name']
    elif _NV_SEEN['v']:
        msg = 'carte NVIDIA plus visible (pilote desinstalle ou carte deconnectee) : redemarrer le PC'
    _NV_LOST.update(t=now, msg=msg[:200])
    return _NV_LOST['msg']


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
            'waiting': waiting_reason() or next(filter(None, map(card_taken, list(CARDS))), ''), 'conditions': STATE.get('conditions') or {}, 'direct': DIRECT}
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


IDLE_MAX_AGE_S = 30


def tray_idle(session):
    """Minutes sans clavier ni souris dans cette session, ecrites par l'icone dans control\\idle-<session>.state.
    None si l'icone ne tourne pas (fichier absent ou vieux) : inactivite inconnue."""
    path = os.path.join(CFG.get('dir') or '.', 'control', 'idle-%d.state' % session)
    try:
        age = time.time() - os.path.getmtime(path)
        if not -5 <= age <= IDLE_MAX_AGE_S or os.path.getsize(path) > 32:
            return None
        with open(path, encoding='utf-8-sig') as f:
            return (int(f.read().strip()) + max(0, age)) / 60
    except (OSError, ValueError):
        return None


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
            # Windows donne 0 pour la session de l'ecran (mesure sur deux PC) : l'icone, elle, voit le clavier
            idle = (now - last) / 6e8 if last and now >= last else tray_idle(si.SessionId)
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
    # session ouverte dont l'inactivite est inconnue : on la suppose utilisee, et on dit pourquoi
    STATE['idle_unknown'] = any(not locked and idle is None for locked, idle in sessions)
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
        p = run_bounded(['nvidia-smi', '--query-gpu=temperature.gpu', '--format=csv,noheader,nounits'], 15,
                        capture_output=True, text=True)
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
            reasons.append('PC utilise' + (' (inactivite inconnue : icone Reencodearr fermee)'
                                           if os.name == 'nt' and STATE.get('idle_unknown') else ''))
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
    soft = int(hot)                     # raisons qui n'interrompent pas l'encodage en cours
    if pol.get('game_pause', True):
        g = STATE.get('game') or ''
        if g:
            state['game'] = g
            reasons.append('jeu en cours (%s)' % g)
            soft += 1                   # l'encodage est suspendu sur place, pas rendu (voir GameGuard)
    return ', '.join(reasons), state, bool(soft) and soft == len(reasons)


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


# ------------------------------------------------------------------ pause pendant les jeux (agent 1.17.0)
# Un jeu lance sur le PC : l'agent ne prend plus de fichier et l'encodage en cours est suspendu sur place (ffmpeg gele,
# la carte est liberee pour le jeu, rien n'est perdu) ; il reprend GAME_LINGER_S apres la fin du jeu. Si le jeu dure
# plus de GAME_GIVE_UP_S, le fichier est rendu au hub (sans tentative perdue) pour qu'un autre PC le fasse et que la
# memoire de la carte soit rendue au jeu. Trois signaux, chacun ignore la ou il n'existe pas :
#   - Steam : HKEY_USERS\<utilisateur>\Software\Valve\Steam\RunningAppID (lisible par le compte SYSTEM de l'agent) ;
#   - plein ecran : l'icone (session de l'utilisateur) ecrit control\fullscreen.state tant qu'une application est en
#     plein ecran (hors navigateurs et lecteurs video) ET fait vraiment travailler le moteur 3D de la carte ;
#   - liste de programmes du host (reglage « games », par exemple eldenring.exe, cs2.exe).
GAME_EVERY_S = 5
GAME_LINGER_S = 90
GAME_GIVE_UP_S = 30 * 60
FULLSCREEN_FILE = 'fullscreen.state'
FULLSCREEN_MAX_AGE_S = 15
# programmes qui couvrent tout l'ecran sans etre des jeux (en plus de la liste NotGames de l'icone) : outils de capture
# d'ecran, elements de Windows, bureau a distance. L'Outil Capture d'ecran etait pris pour un jeu (agent 1.18.1)
FULLSCREEN_NOT_GAMES = {
    'snippingtool', 'screenclippinghost', 'screensketch', 'sharex', 'greenshot', 'lightshot', 'flameshot', 'picpick',
    'snagit32', 'snagitcapture', 'snagiteditor',
    'shellexperiencehost', 'shellhost', 'startmenuexperiencehost', 'searchhost', 'searchapp', 'textinputhost',
    'lockapp', 'logonui', 'consent', 'photos', 'microsoft.photos',
    'mstsc', 'msrdc', 'anydesk', 'teamviewer', 'rustdesk'}
# applications Steam qui tournent en permanence sans etre des jeux
STEAM_NOT_GAMES = {'431960', '993090', '250820', '228980'}     # Wallpaper Engine, Lossless Scaling, SteamVR, redist.


def steam_game():
    """Nom (ou AppID) du jeu Steam en cours sous Windows, sinon None."""
    if os.name != 'nt':
        return None
    import winreg
    i = 0
    while True:
        try:
            sid = winreg.EnumKey(winreg.HKEY_USERS, i)
        except OSError:
            return None
        i += 1
        if sid.endswith('_Classes'):
            continue
        try:
            with winreg.OpenKey(winreg.HKEY_USERS, sid + r'\Software\Valve\Steam') as k:
                app = str(int(winreg.QueryValueEx(k, 'RunningAppID')[0] or 0))
        except (OSError, ValueError, TypeError):
            continue
        if app == '0' or app in STEAM_NOT_GAMES:
            continue
        try:
            with winreg.OpenKey(winreg.HKEY_USERS, sid + r'\Software\Valve\Steam\Apps\%s' % app) as k:
                name = winreg.QueryValueEx(k, 'Name')[0]
        except OSError:
            name = ''
        return name or 'Steam %s' % app


def fullscreen_app():
    """Application en plein ecran signalee par l'icone il y a moins de FULLSCREEN_MAX_AGE_S, sinon None."""
    path = os.path.join(CFG.get('dir') or '.', 'control', FULLSCREEN_FILE)
    try:
        if time.time() - os.path.getmtime(path) > FULLSCREEN_MAX_AGE_S:
            return None
        with open(path, encoding='utf-8-sig') as f:
            name = f.read().strip()[:60] or 'plein ecran'
        return None if name.lower().removesuffix('.exe') in FULLSCREEN_NOT_GAMES else name
    except OSError:
        return None


def process_names():
    """Noms des programmes en cours (minuscules, sans .exe)."""
    if os.name == 'nt':
        p = subprocess.run(['tasklist', '/fo', 'csv', '/nh'], capture_output=True, text=True, encoding='utf-8',
                           errors='replace', timeout=20, creationflags=0x08000000)
        return {ln.split('","')[0].strip('"').lower().removesuffix('.exe') for ln in p.stdout.splitlines() if ln}
    out = set()
    for pid in os.listdir('/proc'):
        if pid.isdigit():
            try:
                with open('/proc/%s/comm' % pid) as f:
                    out.add(f.read().strip().lower())
            except OSError:
                pass
    return out


def game_list(pol):
    return [g.strip().lower().removesuffix('.exe') for g in str(pol.get('games') or '').split(',') if g.strip()]


def detect_game(pol):
    """Jeu en cours (texte court pour l'interface), ou '' s'il n'y en a pas."""
    g = steam_game() or fullscreen_app()
    if g:
        return g
    wanted = game_list(pol)
    if wanted:
        running = process_names()
        # /proc/<pid>/comm est tronque a 15 caracteres sous Linux
        hit = next((w for w in wanted if w in running or w[:15] in running), None)
        if hit:
            return hit
    return ''


def update_game(now=None):
    pol = STATE.get('policy') or {}
    now = now or time.time()
    if not pol.get('game_pause', True):
        STATE.update(game='', game_seen=0)
        return
    try:
        g = detect_game(pol)
    except Exception as e:
        log('detection des jeux : %s' % e)
        return
    if g:
        if not STATE.get('game'):
            log('jeu detecte (%s) : pause' % g)
        STATE.update(game=g, game_seen=now)
    elif STATE.get('game') and now - (STATE.get('game_seen') or 0) >= GAME_LINGER_S:
        log('plus de jeu depuis %d s : reprise' % GAME_LINGER_S)
        STATE['game'] = ''


def game_loop():
    while not STOP.is_set():
        update_game()
        STOP.wait(GAME_EVERY_S)


def suspend_process(p, on):
    """Gele (on=True) ou reprend un processus. True si c'est fait."""
    try:
        if os.name == 'nt':
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x0800, False, p.pid)        # PROCESS_SUSPEND_RESUME
            if not h:
                return False
            try:
                fn = ctypes.windll.ntdll.NtSuspendProcess if on else ctypes.windll.ntdll.NtResumeProcess
                return fn(h) == 0
            finally:
                ctypes.windll.kernel32.CloseHandle(h)
        os.kill(p.pid, signal.SIGSTOP if on else signal.SIGCONT)
        return True
    except (OSError, AttributeError):
        return False


class GameGuard:
    """Pendant un jeu, gele le ffmpeg en cours puis le reprend. give_up(raison) est appele (et ffmpeg arrete)
    si le jeu dure plus de GAME_GIVE_UP_S."""
    every = 2

    def __init__(self, p, give_up=None):
        self.p, self.give_up = p, give_up
        self.stop = threading.Event()
        self.since = None
        self.frozen_s = 0.0

    def __enter__(self):
        self.t = threading.Thread(target=self.run, daemon=True, name='game-guard')
        self.t.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.t.join(5)
        if self.since is not None and self.p.poll() is None:
            suspend_process(self.p, False)

    def run(self):
        while not self.stop.wait(self.every):
            if self.p.poll() is not None:
                return
            game = STATE.get('game')
            if game and self.since is None:
                if suspend_process(self.p, True):
                    self.since = time.time()
                    STATE['frozen'] = game
                    log('jeu en cours (%s) : encodage suspendu' % game)
            elif not game and self.since is not None:
                suspend_process(self.p, False)
                self.frozen_s += time.time() - self.since
                log('encodage repris apres %d min de pause' % ((time.time() - self.since) // 60))
                self.since = None
                STATE['frozen'] = ''
            elif self.since is not None and self.give_up and time.time() - self.since > GAME_GIVE_UP_S:
                self.give_up('jeu en cours depuis plus de %d min' % (GAME_GIVE_UP_S // 60))
                suspend_process(self.p, False)
                self.p.kill()
                STATE['frozen'] = ''
                return


# ------------------------------------------------------------------ carte partagee avec un autre programme (agent 1.18.0)
# Un autre programme (Freyja, un modele Ollama...) a besoin de la carte NVIDIA : l'agent la lui laisse. Signal : la
# memoire de la carte occupee par les autres, au-dela du reglage « gpu_share_mb » du host (0 = pas de surveillance).
# La memoire totale suffit et se lit aussi depuis un conteneur, qui ne voit pas les processus des autres.
# Contrairement a un jeu, ffmpeg est arrete et non gele : gele, il garderait sa memoire, et il en faut a l'autre
# programme. La source reste sur place : l'encodage repart du debut, sans nouveau telechargement, quand la carte est
# libre. Au-dela de GAME_GIVE_UP_S, le fichier est rendu au hub sans tentative perdue.
CARD_EVERY_S = 5
CARD_LINGER_S = 180             # Freyja enchaine des retouches courtes : reprendre entre deux ferait tout recommencer
CARD_SETTLE_S = 30              # ffmpeg reserve sa memoire dans ses premieres secondes
CARD_OWN_MAX_MB = 2500          # un encodage 4K reste en dessous : le surplus est a un autre programme
CARDS = {}                      # GPU pris -> {'mb', 'seen'}
_OWN = {}                       # GPU -> encodage en cours : {'t', 'base', 'mb'}
_CARD_USED = {}                 # GPU -> derniere memoire lue
_CARD_LOCK = threading.Lock()


def card_memory():
    """{index: Mo utilises} des cartes NVIDIA ; {} si nvidia-smi ne repond pas."""
    try:
        out = run_bounded(['nvidia-smi', '--query-gpu=index,memory.used', '--format=csv,noheader,nounits'], 15,
                          capture_output=True, text=True, encoding='utf-8', errors='replace').stdout
        return {i.strip(): int(used) for i, used in (ln.split(',') for ln in out.strip().splitlines())}
    except Exception:
        return {}


def card_taken(gpu):
    """Texte court si un autre programme occupe cette carte, sinon ''."""
    c = CARDS.get(str(gpu))
    return 'carte utilisee par un autre programme (%d Mo)' % c['mb'] if c else ''


def update_cards(now=None):
    limit = int((STATE.get('policy') or {}).get('gpu_share_mb') or 0)
    if not limit:
        CARDS.clear()
        return
    before = dict(_OWN)
    used = card_memory()
    now = now or time.time()
    with _CARD_LOCK:
        for gpu, mb in used.items():
            own = _OWN.get(gpu)
            if own is not before.get(gpu):
                continue            # encodage lance ou fini pendant la mesure : elle ne veut rien dire
            _CARD_USED[gpu] = mb
            if own and now - own['t'] <= CARD_SETTLE_S:
                own['mb'] = min(CARD_OWN_MAX_MB, max(own['mb'], mb - own['base']))
            others = mb - (own['mb'] if own else 0)
            c = CARDS.get(gpu)
            if others >= limit:
                if not c:
                    log('carte %s utilisee par un autre programme (%d Mo) : on la lui laisse' % (gpu, others))
                CARDS[gpu] = {'mb': others, 'seen': now}
            elif c and now - c['seen'] >= CARD_LINGER_S:
                log('carte %s de nouveau libre : reprise' % gpu)
                CARDS.pop(gpu, None)


def card_loop():
    while not STOP.is_set():
        try:
            update_cards()
        except Exception as e:
            log('surveillance de la carte : %s' % e)
        STOP.wait(CARD_EVERY_S)


class CardWatch:
    """Arrete ffmpeg si un autre programme prend la carte ; taken passe alors a True."""
    every = 1

    def __init__(self, p, gpu):
        self.p, self.gpu = p, str(gpu)
        self.taken = False
        self.stop = threading.Event()

    def __enter__(self):
        self.t = threading.Thread(target=self.run, daemon=True, name='card-guard')
        self.t.start()
        return self

    def __exit__(self, *exc):
        self.stop.set()
        self.t.join(5)

    def run(self):
        while not self.stop.wait(self.every):
            if self.p.poll() is not None:
                return
            why = card_taken(self.gpu)
            if why:
                self.taken = True
                log('%s : ffmpeg arrete' % why)
                self.p.kill()
                return


class CardGuard(CardWatch):
    """Pour un encodage : note en plus la memoire prise par ffmpeg, a ne pas compter comme celle des autres."""

    def __enter__(self):
        with _CARD_LOCK:
            _OWN[self.gpu] = {'t': time.time(), 'base': _CARD_USED.get(self.gpu, 0), 'mb': 0}
        return super().__enter__()

    def __exit__(self, *exc):
        super().__exit__(*exc)
        with _CARD_LOCK:
            _OWN.pop(self.gpu, None)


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


def popen_priority(force=False):
    """Options de subprocess pour faire tourner ffmpeg en priorite basse (le PC reste fluide pour l'utilisateur)."""
    if not force and not (STATE.get('policy') or {}).get('low_priority'):
        return {}
    if os.name == 'nt':
        return {'creationflags': 0x00004000}        # BELOW_NORMAL_PRIORITY_CLASS
    return {'preexec_fn': lambda: os.nice(10)}


# ------------------------------------------------------------------ encodage d'un episode
UNKNOWN_CODECS = ('unknown', 'none', '', None)
# sous-titres que ffmpeg ne sait pas ecrire dans un MKV et qu'aucune conversion ne rattrape (teletexte DVB...).
# Ignores, comme cote hub (app/library.py NON_MKV_SUBS). Les sous-titres ARIB de la TV japonaise (ffmpeg 6.1 ou plus)
# et DVB n'en font pas partie : ils sont copies tels quels (agent 1.18.1).
NON_MKV_SUBS = ('dvb_teletext', 'eia_608', 'scte_35')
# sous-titres que le format MKV ne sait pas contenir tels quels : convertis vers un format equivalent
# (le mov_text des MP4 fait sinon echouer tout l'encodage : « Subtitle codec 94213 is not supported »)
MKV_SUB_CONVERT = {'mov_text': 'srt'}
# « V » majuscule : les videos sans les jaquettes (cover.png...), sinon la jaquette devient une 2e piste video
# encodee et le hub refuse le resultat (« pistes video 1 -> 2 », Inspecteur Barnaby, agent 1.17.1)
DEFAULT_MAPS = ['-map', '0:V', '-map', '0:a', '-map', '0:s?', '-map', '0:t?']


def ffprobe_path():
    """ffprobe livre avec ffmpeg (meme dossier, Linux comme Windows), sinon celui du PATH."""
    name = 'ffprobe.exe' if os.name == 'nt' else 'ffprobe'
    path = os.path.join(os.path.dirname(CFG['ffmpeg']), name)
    return path if os.path.isfile(path) else name


# piste audio compatible (agent 1.16.0) : DTS et TrueHD ne sont pas lus par beaucoup de TV et de clients Jellyfin,
# qui transcodent alors tout le fichier. Pour chaque langue qui n'a QUE des pistes de ce type, on AJOUTE une piste
# E-AC3 (5.1 au plus) tiree de la premiere ; les pistes d'origine sont toutes gardees. Meme regle cote hub
# (app/library.py compat_plan), qui verifie le resultat.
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


def compat_plan(audio):
    """audio : pistes audio ffprobe dans l'ordre. Renvoie les positions (dans cette liste) des pistes a doubler."""
    langs, plan = {}, []
    for i, s in enumerate(audio):
        lang = str(stream_lang(s) or 'und').lower()
        langs.setdefault(lang, []).append((i, s.get('codec_name')))
    for lang, tracks in langs.items():
        heavy = [i for i, c in tracks if c in HEAVY_AUDIO]
        if heavy and not any(c in LIGHT_AUDIO for _, c in tracks):
            plan.append(heavy[0])
    return sorted(plan)


def compat_args(audio, plan, conf):
    """Options ffmpeg des pistes ajoutees, numerotees apres les pistes audio d'origine."""
    kbps = int(conf.get('bitrate_kbps') or 384)
    args, n = [], len(audio)
    for k, i in enumerate(plan):
        s, o = audio[i], n + k
        ch = int(s.get('channels') or 6)
        lang = stream_lang(s)
        args += ['-c:a:%d' % o, 'eac3', '-b:a:%d' % o, '%dk' % (kbps if ch > 2 else min(kbps, 256)),
                 '-ar:a:%d' % o, '48000', '-disposition:a:%d' % o, '0',
                 '-metadata:s:a:%d' % o, 'title=%s (compatible)' % ('E-AC3 5.1' if ch > 2 else 'E-AC3 stereo')]
        if ch > 6:
            args += ['-ac:a:%d' % o, '6']
        if lang:
            args += ['-metadata:s:a:%d' % o, 'language=%s' % lang]
    return args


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
    streams = None
    for attempt in (1, 2):      # un PC charge (portable) peut depasser le delai : un second essai, plus long
        try:
            p = subprocess.run([ffprobe_path(), '-v', 'error'] + LOCAL_ONLY + [
                               '-show_streams', '-of', 'json', src],
                               capture_output=True, text=True, encoding='utf-8', errors='replace',
                               timeout=120 * attempt)
            streams = json.loads(p.stdout)['streams'] if p.returncode == 0 else None
            break
        except subprocess.TimeoutExpired as e:
            if attempt == 2:
                log('ffprobe impossible (%s) : toutes les pistes sont copiees (sans les jaquettes)' % e)
                return DEFAULT_MAPS
        except (OSError, ValueError, KeyError, subprocess.SubprocessError) as e:
            log('ffprobe impossible (%s) : toutes les pistes sont copiees (sans les jaquettes)' % e)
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
            (skipped if codec in UNKNOWN_CODECS or codec in NON_MKV_SUBS else other).append(s)
        elif kind == 'attachment':
            (skipped if codec in UNKNOWN_CODECS and not mime else other).append(s)
        # pistes de donnees (timecode...) : deja ignorees par l'ancien choix
    if not video:
        return DEFAULT_MAPS
    if info is not None:
        info['fps'] = frame_rate(video[0])
        info['video'] = video[0]
        info['audio'] = [x for x in other if x['codec_type'] == 'audio']
    if skipped:
        log('pistes ignorees : %s' % ', '.join('%s %s (%s)' % (s['index'], s.get('codec_type'), 'jaquette'
            if s.get('codec_type') == 'video' else s.get('codec_name') or 'codec inconnu') for s in skipped))
    # ordre : videos, puis audios / sous-titres / pieces jointes dans l'ordre de la source
    order = {'audio': 0, 'subtitle': 1, 'attachment': 2}
    other.sort(key=lambda s: (order[s['codec_type']], s['index']))
    maps, codecs, nsub = [], [], 0
    audio = [x for x in other if x['codec_type'] == 'audio']
    plan = compat_plan(audio) if info is not None and info.get('compat') else []
    if plan:
        info['compat_plan'] = plan
    extra = [audio[i] for i in plan]
    for s in video + other:
        maps += ['-map', '0:%d' % s['index']]
        if audio and s is audio[-1]:        # pistes compatibles : juste apres les pistes audio d'origine
            for x in extra:
                maps += ['-map', '0:%d' % x['index']]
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
    compat = job.get('audio_compat') or {}
    info = {'compat': bool(compat.get('enabled'))}
    maps = stream_maps(src, info)
    plan = info.get('compat_plan') or []
    if plan:
        info['codecs'] = info.get('codecs', []) + compat_args(info['audio'], plan, compat)
        log('piste audio compatible ajoutee pour : %s' % ', '.join(
            '%s (%s)' % (stream_lang(info['audio'][i]) or 'und', info['audio'][i].get('codec_name'))
            for i in plan))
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
    """Lance ffmpeg, remonte la progression au hub, s'arrete si le hub demande l'annulation. Suspendu sur place
    pendant un jeu (GameGuard) ; un jeu trop long rend le fichier au hub (Job.give_up)."""
    give_up = getattr(getattr(report, '__self__', None), 'give_up', None)
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                         errors='replace', **popen_priority())
    task = getattr(report, '__self__', None)
    with GameGuard(p, give_up), CardGuard(p, getattr(task, 'gpu', '')) as card:
        res = _follow_ffmpeg(job, p, report)
    if task is not None:
        task.card_lost = card.taken
    return res


def _follow_ffmpeg(job, p, report):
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
                by_frame = frame / fps if fps else None
                # out_time_us peut aussi rester fige sur une piste (sous-titres) alors que la video avance (1.19.2)
                stuck = out_s is None or (by_frame is not None and by_frame > out_s * 1.5 + 10)
                pos = by_frame if stuck else out_s
                if pos is not None:
                    cur['pct'] = min(99.0, pos / dur * 100)
                    if (stuck or not speed.rstrip('x').replace('.', '', 1).isdigit()) and time.time() > start:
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


# Messages sans gravite (le hub les ignore deja au scan) : « non monotonically increasing dts » du muxer null sur un
# vieux MP4 WEBRip, horodatages absents... Et les messages des decodeurs audio : on ne controle que la video, mais
# ffmpeg lit quelques paquets de chaque piste a l'ouverture, et un son MP3 d'origine abime (« Header missing »),
# copie tel quel, faisait refuser un resultat sain (hub 1.41.0 / agent 1.16.2 : 14 + 16 echecs a tort).
HARMLESS = re.compile(r'non monotonically|Timestamps are unset|Past duration|deprecated|Last message repeated|'
                      r'^\[(mp3\w*|mp2\w*|mp1\w*|aac\w*|ac3\w*|eac3\w*|dca|dts\w*|truehd|mlp|opus|vorbis|flac|'
                      r'pcm_\w+|wmav\d|wmapro|alac|cook|amrnb|amrwb|subrip|ass|ssa|dvdsub|dvd_subtitle|pgssub|'
                      r'hdmv_pgs_subtitle|mov_text|webvtt) @|^\[(aist|adec|sist|sdec)#', re.I)


def decode_errors(stderr):
    """Lignes d'erreur de ffmpeg qui comptent pour le controle video."""
    return [ln for ln in (stderr or '').splitlines() if ln.strip() and not HARMLESS.search(ln.strip())]


def run_guarded(cmd, gpu='', low=False):
    """subprocess.run, mais suspendu pendant un jeu (le controle decode sur la carte graphique) et arrete si un
    autre programme prend la carte gpu (le controle est alors refait sur le processeur)."""
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding='utf-8',
                         errors='replace', **(popen_priority(True) if low else {}))
    with GameGuard(p), CardWatch(p, gpu):
        out, err = p.communicate()
    return subprocess.CompletedProcess(cmd, p.returncode, out, err)


DECODER_FULL = 85        # % d'occupation du decodeur a partir duquel le controle passe sur le processeur


def decoder_busy(gpu, tries=3):
    """Decodeur video de cette carte NVIDIA deja plein (encodage du fichier suivant) ? False si on ne sait pas."""
    seen = []
    for i in range(tries):
        if i and STOP.wait(1):
            return False
        try:
            out = run_bounded(['nvidia-smi', '-i', str(gpu), '--query-gpu=utilization.decoder',
                               '--format=csv,noheader,nounits'], 15, capture_output=True, text=True, encoding='utf-8',
                              errors='replace').stdout
            seen.append(int(out.strip()))
        except Exception:
            return False
    return sum(seen) / len(seen) >= DECODER_FULL


def check_decode(out, gpu, shared=False):
    """Decodage video complet du resultat. L'audio est copie tel quel : on ne le decode pas. shared : la carte encode
    deja le fichier suivant ; si son decodeur est plein, le controle se fait sur le processeur, en priorite basse et
    sur la moitie des coeurs, pour ne pas ralentir l'encodage."""
    if card_taken(gpu):
        gpu = 'cpu'
    elif shared and str(gpu).isdigit() and decoder_busy(gpu):
        gpu = 'cpu'
    soft = {'low': True} if shared else {}
    threads = ['-threads', str(max(1, (os.cpu_count() or 2) // 2))] if shared else []
    cmd = [CFG['ffmpeg'], '-v', 'error', '-nostdin'] + (threads if gpu == 'cpu' else [])
    if gpu == QSV:
        cmd += ['-hwaccel', 'qsv']
    elif gpu == VAAPI:
        cmd += ['-hwaccel', 'vaapi', '-hwaccel_device', RENDER]
    elif gpu == AMF:
        cmd += ['-hwaccel', 'd3d11va']
    elif gpu != 'cpu':
        cmd += ['-hwaccel', 'cuda', '-hwaccel_device', gpu]
    cmd += LOCAL_ONLY + ['-i', out, '-map', '0:v:0', '-f', 'null', '-']
    p = run_guarded(cmd, gpu, **(soft if gpu == 'cpu' else {}))
    if (p.returncode != 0 or decode_errors(p.stderr)) and gpu != 'cpu':   # on retente sans acceleration
        p = run_guarded([CFG['ffmpeg'], '-v', 'error', '-nostdin'] + threads + LOCAL_ONLY
                        + ['-i', out, '-map', '0:v:0', '-f', 'null', '-'], **soft)
    errs = decode_errors(p.stderr)
    if p.returncode == 0 and not errs:
        return None
    return '\n'.join(errs)[:200] or p.stderr.strip()[:200] or 'erreur de decodage'



# ------------------------------------------------------------------ note de qualite sur le PC (agent 1.20.0)
# Le PC a deja l'original et le resultat : il mesure lui-meme le VMAF, sur le processeur, en priorite basse et sur la
# moitie des coeurs. Le hub ne le demande que si le host l'accepte (reglage vmaf_here) ; sans note envoyee (ffmpeg sans
# libvmaf, jeu en cours, mesure trop longue), il la fait comme avant. Memes extraits et meme calage que app/vmaf.py :
# les fonctions excerpt, _diff, _window et align y sont identiques (verifie par tests/test_controle_pc.py).
THUMB_W, THUMB_H = 48, 27
ALIGN_WIN = 48
POSITIONS = (0.4, 0.6, 0.2)
VMAF_LIMIT_S = 240
_VMAF_OK = {}


def vmaf_ready():
    """libvmaf present dans le ffmpeg de l'agent ? (la variante jellyfin-ffmpeg ne l'a pas forcement)"""
    ff = CFG['ffmpeg']
    if ff not in _VMAF_OK:
        try:
            out = subprocess.run([ff, '-hide_banner', '-filters'], capture_output=True, text=True, encoding='utf-8',
                                 errors='replace', timeout=60)
            _VMAF_OK[ff] = ' libvmaf ' in out.stdout
        except (OSError, subprocess.SubprocessError):
            return False
    return _VMAF_OK[ff]


def excerpt(duration, seconds):
    """(debut, longueur) de l'extrait : aux deux cinquiemes, ou tout le fichier s'il est court."""
    seconds = max(5.0, float(seconds or 20))
    duration = float(duration or 0)
    if duration <= seconds + 10:
        return 0.0, duration or seconds
    return round(min(duration * 0.4, duration - seconds - 5), 1), seconds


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


class VmafStop(Exception):
    """Mesure abandonnee : jeu, fichier annule, arret de l'agent ou temps depasse. Le hub s'en charge."""


def _vmaf_popen(cmd, **kw):
    return subprocess.Popen(cmd, **dict(popen_priority(True), stderr=subprocess.DEVNULL, **kw))


class VmafWatch:
    """Arrete les ffmpeg de la mesure des que stop() est vrai ou que le temps est depasse."""

    def __init__(self, procs, stop, end):
        self.procs, self.stop, self.end = procs, stop, end
        self.done, self.why = threading.Event(), ''

    def __enter__(self):
        self.t = threading.Thread(target=self.run, daemon=True, name='vmaf-guard')
        self.t.start()
        return self

    def run(self):
        while True:             # un premier controle tout de suite : une etape peut durer moins d'une demi-seconde
            why = self.stop() or ('mesure trop longue' if time.time() > self.end else '')
            if why:
                self.why = why
                self.kill()
                return
            if self.done.wait(0.5):
                return

    def kill(self):
        for p in self.procs:
            if p.poll() is None:
                try:
                    p.kill()
                except OSError:
                    pass

    def __exit__(self, kind, exc, tb):
        self.done.set()
        self.t.join(5)
        self.kill()
        for p in self.procs:
            for f in (p.stdin, p.stdout):
                try:
                    if f:
                        f.close()
                except OSError:
                    pass
            p.wait()
        if self.why:
            raise VmafStop(self.why) from None


def _read_exact(f, n):
    """n octets d'un tube, ou None s'il s'arrete avant."""
    data = f.read(n)
    return data if data is not None and len(data) == n else None


def _vmaf_threads():
    return max(1, (os.cpu_count() or 2) // 2)


def _vmaf_decoder(path, start, length, vf, extra):
    return _vmaf_popen([CFG['ffmpeg'], '-hide_banner', '-nostdin', '-loglevel', 'error', '-threads', str(_vmaf_threads()),
                        '-ss', str(start), '-t', str(length)] + LOCAL_ONLY
                       + ['-i', path, '-map', '0:v:0', '-fps_mode', 'passthrough', '-vf', vf] + extra
                       + ['-f', 'rawvideo', '-'], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE)


def _thumbs(path, start, length, stop, end):
    p = _vmaf_decoder(path, start, length, 'scale=%d:%d:flags=area,format=gray' % (THUMB_W, THUMB_H), [])
    out, n = [], THUMB_W * THUMB_H
    with VmafWatch([p], stop, end):
        while True:
            t = _read_exact(p.stdout, n)
            if t is None:
                break
            out.append(t)
        if p.wait() != 0:
            return []
    return out


def vmaf_compare(encoded, original, start, length, metric, shift, frames, size, stop, end, cwd=None):
    """Compare frames images des deux extraits cales. Deux ffmpeg decodent, l'agent alterne leurs images (encode,
    original, encode...) dans l'entree unique d'un troisieme, qui les separe par leur numero : marche aussi sous
    Windows, ou un programme ne recoit pas de tube en plus de son entree."""
    w, h = size
    n = (w * h + 2 * ((w + 1) // 2) * ((h + 1) // 2)) * 2         # yuv420p10le
    procs = []
    try:
        for path, first in ((encoded, max(0, -shift)), (original, max(0, shift))):
            procs.append(_vmaf_decoder(path, start, length, 'trim=start_frame=%d,settb=1/25,setpts=N,scale=%d:%d:'
                                       'flags=bicubic,format=yuv420p10le' % (first, w, h), ['-frames:v', str(frames)]))
        graph = ("[0:v]split[a][b];[a]select='not(mod(n,2))',settb=1/25,setpts=N[d];"
                 "[b]select='mod(n,2)',settb=1/25,setpts=N[r];[d][r]" + metric)
        m = _vmaf_popen([CFG['ffmpeg'], '-hide_banner', '-loglevel', 'error', '-protocol_whitelist', 'pipe',
                         '-f', 'rawvideo', '-pix_fmt', 'yuv420p10le', '-s', '%dx%d' % (w, h), '-r', '25', '-i', 'pipe:0',
                         '-lavfi', graph, '-f', 'null', '-'], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, cwd=cwd)
        procs.append(m)
    except BaseException:
        for p in procs:
            p.kill()
            p.wait()
        raise
    with VmafWatch(procs, stop, end):
        sent = 0
        try:
            for _ in range(frames):
                pair = [_read_exact(p.stdout, n) for p in procs[:2]]
                if None in pair:
                    break
                for x in pair:
                    m.stdin.write(x)
                sent += 1
            m.stdin.close()
        except (OSError, ValueError):
            return False
        return sent == frames and m.wait() == 0


def measure_vmaf(encoded, original, duration, seconds, stop, work):
    """Note VMAF de l'extrait, ou None si elle est impossible ici : le hub la fera."""
    if not vmaf_ready():
        return None
    end = time.time() + max(VMAF_LIMIT_S, 9 * float(seconds or 0))
    log_name = 'vmaf.json'
    try:
        p = run_bounded([ffprobe_path(), '-v', 'error'] + LOCAL_ONLY + ['-select_streams', 'v:0', '-show_entries',
                        'stream=width,height', '-of', 'json', original], 60, capture_output=True, text=True,
                        encoding='utf-8', errors='replace')
        v = (json.loads(p.stdout or '{}').get('streams') or [{}])[0]
        if not v.get('width') or not v.get('height'):
            return None
        shift, seen = None, []
        for pos in POSITIONS:
            start, length = excerpt(duration, seconds)
            if start:
                start = round(max(0.0, min(float(duration) * pos, float(duration) - length - 5)), 1)
            if start in seen:
                continue
            seen.append(start)
            enc, orig = _thumbs(encoded, start, length, stop, end), _thumbs(original, start, length, stop, end)
            if min(len(enc), len(orig)) < 10:
                return None
            shift = align(enc, orig)
            if shift is not None:
                break
        if shift is None:
            return None
        frames = min(len(enc) - max(0, -shift), len(orig) - max(0, shift))
        metric = 'libvmaf=n_subsample=2:n_threads=%d:log_fmt=json:log_path=%s' % (_vmaf_threads(), log_name)
        if not vmaf_compare(encoded, original, start, length, metric, shift, frames, (v['width'], v['height']), stop, end,
                            cwd=work):
            return None
        with open(os.path.join(work, log_name), encoding='utf-8') as f:
            return round(float(json.load(f)['pooled_metrics']['vmaf']['mean']), 2)
    except VmafStop as e:
        log('note de qualite laissee au hub : %s' % e)
    except Exception as e:      # jamais d'echec d'un encodage a cause de la mesure
        log('note de qualite impossible ici, laissee au hub : %s' % str(e)[:200])
    return None


CHECK_LOCK = threading.Lock()       # un seul controle en arriere-plan a la fois : deux GPU, un seul disque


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


GENTLE_RATE = 20e6       # octets/s d'un telechargement d'avance : un disque dur deja lu par un encodage et un controle s'effondre


def download(job, dest, report, hurry=None):
    """Telecharge la source ; apres une coupure, reprend ou il en etait (requete Range) au lieu de tout refaire.
    hurry : telechargement d'avance, limite a GENTLE_RATE tant que cet evenement n'est pas leve (la carte attend)."""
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
                        t1 = time.time()
                        f.write(chunk)
                        st['done'] += len(chunk)
                        if hurry is not None and not hurry.is_set():
                            hurry.wait(max(0.0, len(chunk) / GENTLE_RATE - (time.time() - t1)))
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


PARALLEL_PARTS = 4             # connexions simultanees pour une grosse source (long trajet : relais, autre pays)
PARALLEL_MIN = 256 << 20       # en dessous, une seule connexion suffit


class NoRange(Exception):
    """Le serveur ignore les requetes Range : telechargement classique."""


def download_parallel(job, dest, report, parts=PARALLEL_PARTS):
    """Telecharge la source en plusieurs morceaux a la fois (requetes Range). Sur un long trajet, chaque connexion
    plafonne (latence) : 4 connexions vont jusqu'a 2 fois plus vite. Chaque morceau reprend ou il en etait apres une
    coupure. Repli sur download() si le hub ne sait pas servir de morceaux."""
    total = job.get('size') or 0
    if parts < 2 or total < PARALLEL_MIN:
        return download(job, dest, report)
    step = -(-total // parts)
    ranges = [(i * step, min(total, (i + 1) * step) - 1) for i in range(parts)]
    done = [0] * parts
    errors = []
    with open(dest, 'wb') as f:
        f.truncate(total)
    with KeepAlive(report, 'download', lambda: sum(done) / total * 100) as ka:
        report(0, 'download', '')

        def worker(i):
            a, b = ranges[i]
            tries = 0
            while a + done[i] <= b and not errors and not ka.cancel.is_set():
                h = headers(job)
                h['Range'] = 'bytes=%d-%d' % (a + done[i], b)
                req = urllib.request.Request('%s/api/agent/jobs/%d/source' % (CFG['hub'], job['id']), headers=h)
                try:
                    with urllib.request.urlopen(req, timeout=60) as r, open(dest, 'r+b') as f:
                        if r.status != 206:
                            raise NoRange()
                        f.seek(a + done[i])
                        while a + done[i] <= b:
                            if ka.cancel.is_set() or errors:
                                return
                            chunk = r.read(min(1 << 20, b + 1 - a - done[i]))
                            if not chunk:
                                break
                            f.write(chunk)
                            done[i] += len(chunk)
                    tries = 0
                except NoRange as e:
                    errors.append(e)
                    return
                except Exception as e:
                    tries += 1
                    if ka.cancel.is_set():
                        return
                    if not _transient(e) or tries > TRANSFER_TRIES:
                        errors.append(e)
                        return
                    _retry_wait(tries, 'telechargement du job %d (morceau %d)' % (job['id'], i + 1), e)

        threads = [threading.Thread(target=worker, args=(i,), daemon=True) for i in range(parts)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
    if ka.cancel.is_set():
        raise RuntimeError('annule')
    if errors and isinstance(errors[0], NoRange):
        log('job %d : le hub ne sert pas de morceaux, telechargement en une connexion' % job['id'])
        return download(job, dest, report)
    if errors:
        raise errors[0]
    if sum(done) != total:
        raise RuntimeError('telechargement incomplet (%d/%d)' % (sum(done), total))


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


def status_job(key, new=None, gpu=None, **changes):
    """key : place du job dans la fenetre de l'icone (le GPU, ou « 0 suivant » / « 0 envoi » quand l'agent
    telecharge le fichier suivant et envoie le precedent pendant l'encodage)."""
    with LOCAL['lock']:
        if new is not None:
            LOCAL['jobs'][str(key)] = {'file': os.path.basename(new.get('path') or ''), 'series': new.get('series', ''),
                                       'size': new.get('size') or 0, 'phase': 'download', 'pct': 0, 'speed': '',
                                       'started': time.time(), 'gpu': str(key if gpu is None else gpu)}
        elif str(key) in LOCAL['jobs']:
            LOCAL['jobs'][str(key)].update(changes)


def status_move(old, new):
    with LOCAL['lock']:
        cur = LOCAL['jobs'].pop(str(old), None)
        if cur is not None:
            LOCAL['jobs'][str(new)] = cur


def read_history():
    try:
        with open(os.path.join(CFG.get('dir') or '.', 'history.json'), encoding='utf-8') as f:
            h = json.load(f)
        return h if isinstance(h, list) else []
    except (OSError, ValueError):
        return []


def status_done(key, job, outcome):
    with LOCAL['lock']:
        cur = LOCAL['jobs'].pop(str(key), None) or {}
        h = read_history()
        h.insert(0, {'file': os.path.basename(job.get('path') or ''), 'gpu': cur.get('gpu') or str(key), 'start': cur.get('started'),
                     'end': time.time(), 'src_size': job.get('size') or 0, 'out_size': outcome.get('out_size') or 0,
                     'result': outcome.get('result'), 'reason': str(outcome.get('reason') or '')[:200]})
        _write_json('history.json', h[:HISTORY_MAX])
    write_status()


def local_state():
    if STATE.get('updating'):
        return 'mise a jour', "mise à jour de l'agent"
    held = next(filter(None, map(card_taken, list(CARDS))), '')
    if LOCAL['jobs']:
        if held:
            return 'pause', held
        if STATE.get('frozen'):
            return 'pause', 'jeu en cours (%s) : encodage suspendu' % STATE['frozen']
        return 'travail', ''
    if STATE.get('local_pause'):
        return 'pause', LOCAL_PAUSE
    if STATE.get('hub_error'):
        return 'attente', 'hub injoignable (%s) : nouvel essai toutes les 15 s' % STATE['hub_error']
    if not STATE.get('enabled'):
        return 'arret', 'host désactivé dans le hub'
    if STATE.get('paused'):
        return 'pause', 'file en pause sur le hub'
    if STATE.get('waiting'):
        return 'attente', STATE['waiting']
    if held:
        return 'attente', held
    return 'libre', 'rien à encoder pour le moment'


def write_status():
    state, why = local_state()
    with LOCAL['lock']:
        jobs = [dict(v, gpu=v.get('gpu') or k) for k, v in sorted(LOCAL['jobs'].items())]
    pol = STATE.get('policy') or {}
    _write_json('status.json', {'version': VERSION, 'hub': CFG.get('hub', ''), 'state': state, 'why': why,
                                'jobs': jobs, 'updated': time.time(), 'local_pause': bool(STATE.get('local_pause')),
                                'policy': {'idle_only': bool(pol.get('idle_only')),
                                           'idle_minutes': pol.get('idle_minutes') or 10,
                                           'low_priority': bool(pol.get('low_priority')),
                                           'game_pause': pol.get('game_pause', True) is not False},
                                'notice': LOCAL.get('notice', '')})


# Demandes de l'icone : la personne assise devant le PC peut mettre en pause ou changer ses conditions de travail.
# L'icone tourne avec les droits de l'utilisateur : elle depose un petit fichier JSON dans control\ (seul dossier
# ou les utilisateurs du PC peuvent ecrire), l'agent le lit puis l'efface.
POLICY_FROM_PC = ('idle_only', 'idle_minutes', 'low_priority', 'game_pause')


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


def is_link(path):
    return os.path.islink(path) or getattr(os.path, 'isjunction', lambda p: False)(path)


def read_requests():
    folder = os.path.join(CFG.get('dir') or '.', 'control')
    if is_link(folder):         # l'agent efface ce qu'il lit : seulement dans son propre dossier
        return
    try:
        names = sorted(n for n in os.listdir(folder) if n.endswith('.json'))
    except OSError:
        return
    for n in names[:20]:
        path = os.path.join(folder, n)
        try:
            if not is_link(path) and os.path.getsize(path) <= 4096:
                with open(path, encoding='utf-8-sig') as f:
                    req = json.load(f)
            else:
                req = None
        except (OSError, ValueError, RecursionError):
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


# logo Reencodearr (fichier .ico 16, 32, 48 et 256 px) : raccourci du menu Demarrer, fenetre et barre des taches
LOGO_ICO = base64.b64decode('''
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
''')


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
    # lanceur sans fenetre (agent 1.17.2) : « powershell -WindowStyle Hidden » ouvre quand meme une fenetre noire,
    # breve sous Windows 10, permanente sous Windows 11 quand le Terminal est la console par defaut (et la fermer
    # tuait l'icone, rouverte au demarrage suivant de l'agent). pythonw.exe n'a pas de console et lance PowerShell
    # avec CREATE_NO_WINDOW : aucune fenetre, ni Terminal. Sans pythonw.exe (installation inattendue) : l'ancien lanceur.
    launcher = os.path.join(CFG['dir'], 'icone.pyw')
    pyw = next((c for c in (os.path.join(CFG['dir'], 'python', 'pythonw.exe'),
                            os.path.join(os.path.dirname(sys.executable or ''), 'pythonw.exe')) if os.path.isfile(c)), None)
    same_launcher = True
    if pyw:
        try:
            with open(launcher, encoding='utf-8') as f:
                same_launcher = f.read() == TRAY_LAUNCHER
        except OSError:
            same_launcher = False
        if not same_launcher:
            with open(launcher, 'w', encoding='utf-8') as f:
                f.write(TRAY_LAUNCHER)
        exe, args = pyw, '"%s"' % launcher
    else:
        exe = os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'WindowsPowerShell', 'v1.0',
                           'powershell.exe')
        args = '-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File "%s"' % path
    # icone deja ouverte avec l'ancien script ou l'ancien lanceur (elle garde le verrou et la nouvelle s'effacerait ;
    # l'ancien lanceur laissait sa fenetre noire) : on l'arrete, la tache relancee juste apres ouvre la nouvelle
    # version dans chaque session
    stop_old = ("Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
                # sans exclure $PID, ce PowerShell (dont la ligne de commande contient aussi « tray.ps1 ») se tuait
                # lui-meme ici, en silence (code 0) : ni raccourci, ni tache, ni icone relancee (agent 1.14.1 a 1.14.3)
                "Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -like '*\\tray.ps1*' } | "
                "ForEach-Object { Invoke-CimMethod -InputObject $_ -MethodName Terminate | Out-Null }; ") \
        if not (same and same_launcher) else ''
    ico = os.path.join(CFG['dir'], 'reencodearr.ico')
    try:
        with open(ico, 'rb') as f:
            same_ico = f.read() == LOGO_ICO
    except OSError:
        same_ico = False
    if not same_ico:
        with open(ico, 'wb') as f:
            f.write(LOGO_ICO)
    try:    # les utilisateurs du PC peuvent y deposer leurs demandes, et seulement la
        protect_control(CFG['dir'])
    except (OSError, subprocess.SubprocessError) as e:
        log('icone : droits du dossier control : %s' % e)
    ps = stop_old + ("$a = New-ScheduledTaskAction -Execute '%s' -Argument '%s'; "
          "$t = New-ScheduledTaskTrigger -AtLogOn; "
          "$p = New-ScheduledTaskPrincipal -GroupId 'S-1-5-32-545' -RunLevel Limited; "
          "$s = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -AllowStartIfOnBatteries "
          "-DontStopIfGoingOnBatteries -MultipleInstances Parallel; "
          "Register-ScheduledTask -TaskName '%s' -Action $a -Trigger $t -Principal $p -Settings $s -Force | Out-Null; "
          # la tache de groupe ne demarre qu'a l'ouverture de session (Start-ScheduledTask depuis SYSTEM ne l'ouvre
          # dans aucune session) : pour chaque session deja ouverte (proprietaire d'explorer.exe), une tache sans
          # declencheur au nom de l'utilisateur, lancee tout de suite, ouvre l'icone sans attendre la reconnexion
          "$us = @(Get-CimInstance Win32_Process -Filter \"Name='explorer.exe'\" | ForEach-Object { "
          "$o = Invoke-CimMethod -InputObject $_ -MethodName GetOwner; if ($o.User) { $o.Domain + '\\' + $o.User } } "
          "| Sort-Object -Unique); "
          # ... sauf la ou l'icone tourne deja (sinon chaque redemarrage de l'agent ouvrirait sa fenetre)
          "$tr = @(Get-CimInstance Win32_Process -Filter \"Name='powershell.exe'\" | "
          "Where-Object { $_.ProcessId -ne $PID -and $_.CommandLine -like '*\\tray.ps1*' } | ForEach-Object { "
          "$o = Invoke-CimMethod -InputObject $_ -MethodName GetOwner; $o.Domain + '\\' + $o.User }); "
          "foreach ($u in $us) { if ($tr -contains $u) { continue }; $n = '%s - ' + $u.Replace('\\', '_'); "
          "Register-ScheduledTask -TaskName $n -Action $a -Settings $s -Force "
          "-Principal (New-ScheduledTaskPrincipal -UserId $u -LogonType Interactive -RunLevel Limited) | Out-Null; "
          "Start-ScheduledTask -TaskName $n }; "
          # raccourci « Reencodearr » dans le menu Demarrer (tous les utilisateurs) : ouvre la fenetre de l'icone
          "$l = (New-Object -ComObject WScript.Shell).CreateShortcut("
          "(Join-Path $env:ProgramData 'Microsoft\\Windows\\Start Menu\\Programs\\Reencodearr.lnk')); "
          "$l.TargetPath = '%s'; $l.Arguments = '%s -Afficher'; "
          "$l.Description = 'Etat et historique de l agent Reencodearr'; $l.IconLocation = '%s,0'; $l.Save()"
          ) % (exe.replace("'", "''"), args.replace("'", "''"), TRAY_TASK, TRAY_TASK,
               exe.replace("'", "''"), args.replace("'", "''"), ico.replace("'", "''"))
    try:
        p = subprocess.run(['powershell.exe', '-NoProfile', '-NonInteractive', '-Command', ps], capture_output=True,
                           text=True, encoding='utf-8', errors='replace', timeout=120)
        if p.returncode != 0:
            log('icone : tache planifiee non creee : %s' % (p.stderr.strip()[-200:] or p.returncode))
    except (OSError, subprocess.SubprocessError) as e:
        log('icone : %s' % e)


TRAY_LAUNCHER = r'''# Lance l'icone Reencodearr (tray.ps1) sans fenetre noire : pythonw.exe n'a pas de console, et PowerShell
# demarre avec CREATE_NO_WINDOW (ni console, ni Windows Terminal). Ecrit par l'agent ; ne pas modifier.
import os, subprocess, sys
d = os.path.dirname(os.path.abspath(__file__))
subprocess.Popen(['powershell.exe', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-WindowStyle', 'Hidden',
                  '-File', os.path.join(d, 'tray.ps1')] + sys.argv[1:], cwd=d, creationflags=0x08000000, close_fds=True)
'''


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

  public static class Shell {
    // identite propre dans la barre des taches : sinon Windows range la fenetre avec PowerShell et montre son icone
    [DllImport("shell32.dll")] public static extern int SetCurrentProcessExplicitAppUserModelID([MarshalAs(UnmanagedType.LPWStr)] string id);
  }

  // agent 1.19.5 : secondes sans clavier ni souris dans cette session ; l'agent (compte SYSTEM) ne peut pas le voir
  public static class Idle {
    [StructLayout(LayoutKind.Sequential)] struct Info { public uint Size; public uint Time; }
    [DllImport("user32.dll")] static extern bool GetLastInputInfo(ref Info i);
    public static long Seconds() {
      Info i = new Info(); i.Size = (uint)Marshal.SizeOf(typeof(Info));
      if (!GetLastInputInfo(ref i)) return -1;
      return unchecked((uint)Environment.TickCount - i.Time) / 1000;
    }
  }

  // agent 1.17.0 : application en plein ecran (jeu) dans cette session ; l'agent (compte SYSTEM) ne peut pas le voir
  public static class Game {
    [DllImport("shell32.dll")] static extern int SHQueryUserNotificationState(out int state);
    [DllImport("user32.dll")] static extern IntPtr GetForegroundWindow();
    [DllImport("user32.dll")] static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
    // plein ecran « fenetre » (QUNS_BUSY) aussi pour une video ou une presentation : pas une raison de s'arreter
    static readonly string[] NotGames = { "chrome", "msedge", "firefox", "opera", "brave", "vivaldi", "vlc", "mpc-hc",
      "mpc-hc64", "mpc-be64", "mpv", "potplayer", "potplayermini64", "jellyfin", "jellyfinmediaplayer", "kodi", "plex",
      "netflix", "powerpnt", "explorer", "applicationframehost", "teams", "ms-teams", "zoom", "obs64", "wmplayer",
      "video.ui", "microsoft.media.player", "dwm" };
    public static int Pid;        // processus de la derniere application vue en plein ecran
    public static string FullScreen() {
      Pid = 0;
      int st;
      if (SHQueryUserNotificationState(out st) != 0) return "";
      if (st != 3 && st != 2) return "";            // 3 = Direct3D plein ecran, 2 = plein ecran (occupe)
      uint pid; GetWindowThreadProcessId(GetForegroundWindow(), out pid);
      string name = "";
      try { name = System.Diagnostics.Process.GetProcessById((int)pid).ProcessName.ToLower(); } catch { }
      if (st == 2 && (name == "" || Array.IndexOf(NotGames, name) >= 0)) return "";
      Pid = (int)pid;
      return name == "" ? "plein ecran" : name;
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
[void][Reencodearr.Shell]::SetCurrentProcessExplicitAppUserModelID('Reencodearr.Agent')
[System.Windows.Forms.Application]::EnableVisualStyles()

$Labels = @{ travail = 'Au travail'; attente = 'En attente'; pause = 'En pause'; libre = 'Disponible';
             arret = 'Désactivé'; 'mise a jour' = 'Mise à jour'; absent = 'Agent arrêté' }
$Results = @{ envoye = 'Encodé'; echec = 'Échec'; rendu = 'Rendu'; ignore = 'Ignoré'; annule = 'Annulé' }
$ResultColors = @{ envoye = $T::Green; echec = $T::Red2; rendu = $T::Amber; ignore = $T::Muted; annule = $T::Muted }
$Phases = @{ download = 'Téléchargement'; ready = 'Prêt, attend le GPU'; encode = 'Encodage'; check = 'Contrôle'; upload = 'Envoi au hub' }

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
# $box : x, y, largeur, hauteur. Appel : New-Label 'texte' 22, 132, 556, 20 $couleur 9 $false (les quatre nombres
# separes par des virgules forment UN argument ; avec quatre parametres separes, tout etait decale et le texte invisible)
function New-Label($text, $box, $color, $size, $bold) {
  $l = New-Object System.Windows.Forms.Label
  $l.Text = $text
  $l.Location = New-Object System.Drawing.Point ([int]$box[0]), ([int]$box[1])
  $l.Size = New-Object System.Drawing.Size ([int]$box[2]), ([int]$box[3])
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
$LogoFile = Join-Path $Dir 'reencodearr.ico'      # depose par l'agent ; toutes les tailles, net partout
if (Test-Path $LogoFile) { $form.Icon = New-Object System.Drawing.Icon $LogoFile } else { $form.Icon = [Reencodearr.Icons]::App() }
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
  $pol = if ($st -and $st.policy) { $st.policy } else { [pscustomobject]@{ idle_only = $false; idle_minutes = 10; low_priority = $false; game_pause = $true } }
  $d = New-Object System.Windows.Forms.Form
  $d.Text = 'Reencodearr : réglages'; $d.ClientSize = New-Object System.Drawing.Size 520, 362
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
  $game = New-Object System.Windows.Forms.CheckBox
  $game.Text = "Pause pendant les jeux (l'encodage en cours est suspendu, puis reprend)"
  $game.Location = New-Object System.Drawing.Point 24, 220; $game.Size = New-Object System.Drawing.Size 470, 24
  $game.ForeColor = $T::Txt; $game.Checked = ($pol.game_pause -ne $false)
  $note = New-Label "Ces réglages sont enregistrés sur le hub (onglet Hosts, Réglages du host)." 24, 260, 470, 20 $T::Muted 8.5 $false
  $ok = New-Button 'Enregistrer' $true; $ok.Location = New-Object System.Drawing.Point 352, 302
  $cancel = New-Button 'Annuler' $false; $cancel.Location = New-Object System.Drawing.Point 192, 302
  $ok.DialogResult = 'OK'; $cancel.DialogResult = 'Cancel'; $d.AcceptButton = $ok; $d.CancelButton = $cancel
  $d.Controls.AddRange(@($idle, $num, $min, $hint, $low, $game, $note, $ok, $cancel))
  if ($d.ShowDialog() -eq 'OK') {
    if (Send-Request @{ policy = @{ idle_only = $idle.Checked; idle_minutes = [int]$num.Value; low_priority = $low.Checked; game_pause = $game.Checked } }) {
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

$script:game = @{ pid = 0; last = @(); on = $false; next = [datetime]::MinValue }

function Get-Gpu3D([int]$id) {
  # part (en %) du moteur 3D de la carte utilisee par ce processus ; -1 si Windows ne donne pas la mesure
  try {
    $rows = @(Get-CimInstance Win32_PerfFormattedData_GPUPerformanceCounters_GPUEngine `
              -Filter "Name LIKE 'pid_${id}_%'" -Property Name, UtilizationPercentage -ErrorAction Stop)
  } catch { return -1 }
  if (-not $rows.Count) { return -1 }
  $sum = 0
  foreach ($r in $rows) {        # « _ » vaut n'importe quel caractere dans le filtre : pid exact verifie ici
    if ($r.Name.StartsWith("pid_${id}_") -and $r.Name.EndsWith('engtype_3D')) { $sum += [int]$r.UtilizationPercentage }
  }
  return $sum
}

function Test-Game([int]$id, [datetime]$now) {
  # etre en plein ecran ne suffit pas (capture d'ecran, visionneuse de photos) : un jeu fait calculer la carte sans
  # arret. Il faut 25 % ou plus dans 2 des 3 dernieres mesures (une toutes les 5 s, elles varient beaucoup) ; reconnu,
  # il le reste tant qu'il est en plein ecran
  $g = $script:game
  if ($g.pid -ne $id) { $g.pid = $id; $g.last = @(); $g.on = $false; $g.next = $now }
  if (-not $g.on -and $id -and $now -ge $g.next) {
    $g.next = $now.AddSeconds(5)
    $g.last = @(@($g.last) + (Get-Gpu3D $id) | Select-Object -Last 3)
    $g.on = @($g.last | Where-Object { $_ -ge 25 }).Count -ge 2
  }
  return $g.on
}

function Report-Game {
  # jeu en plein ecran : l'agent le lit dans control\fullscreen.state (fichier a jour = jeu en cours)
  $p = Join-Path $Dir 'control\fullscreen.state'
  try {
    $g = [Reencodearr.Game]::FullScreen()
    if ((Test-Game ([Reencodearr.Game]::Pid) (Get-Date)) -and $g) { [System.IO.File]::WriteAllText($p, $g) } elseif (Test-Path $p) { Remove-Item $p -Force }
  } catch { }
}

$script:idleNext = [datetime]::MinValue
function Report-Idle {
  # inactivite de cette session : l'agent la lit dans control\idle-<session>.state (condition « PC inutilise »)
  if ((Get-Date) -lt $script:idleNext) { return }
  $script:idleNext = (Get-Date).AddSeconds(5)
  try {
    $n = [Reencodearr.Idle]::Seconds()
    if ($n -ge 0) { [System.IO.File]::WriteAllText((Join-Path $Dir "control\idle-$([System.Diagnostics.Process]::GetCurrentProcess().SessionId).state"), "$n") }
  } catch { }
}

function Refresh {
  Report-Game
  Report-Idle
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


class Task:
    """Un job reserve par ce worker : dossier de travail, compte rendu au hub, issue pour l'historique."""

    def __init__(self, job, gpu, key):
        self.job, self.gpu, self.key = job, gpu, str(key)
        # un dossier par reservation : si le hub redonne le job a un autre GPU de la machine, les deux workers
        # ne partagent jamais le meme fichier source
        self.work = os.path.join(CFG['dir'], 'work', '%d-%s' % (job['id'], job.get('token') or 'gpu' + str(gpu)))
        self.src = os.path.join(self.work, 'source' + os.path.splitext(job['path'])[1])
        self.out = os.path.join(self.work, 'out.mkv')
        self.yielded = {}
        self.outcome = {'result': 'echec', 'reason': 'arret de l agent'}
        self.downloaded = False     # source telechargee depuis le hub (et non lue sur le partage)
        self.dl_seconds = 0.0
        self.pipeline = False       # transferts en parallele de l'encodage (voir PIPELINE_MIN_S)
        self.hold = None            # KeepAlive pendant que la source attend le GPU
        self.closed = False
        self.card_lost = False      # dernier ffmpeg arrete parce qu'un autre programme a pris la carte

    def report(self, pct, phase, speed):
        status_job(self.key, phase=phase, pct=round(pct, 1), speed=speed)
        if phase != 'upload' and must_yield():
            self.yielded['why'] = waiting_reason()
            return True         # arrete ffmpeg (ou le telechargement) : le fichier est rendu au hub
        try:
            return bool(call('POST', '/api/agent/jobs/%d/progress' % self.job['id'],
                             {'progress': round(pct, 1), 'phase': phase, 'speed': speed}, timeout=15,
                             job=self.job).get('cancel'))
        except Exception:
            return False

    def give_up(self, why):
        """Jeu trop long : le fichier est rendu au hub sans tentative perdue."""
        self.yielded['why'] = why
        log('job %d : %s, fichier rendu au hub' % (self.job['id'], why))

    def fail(self, reason, final=False, skip=False):
        job = self.job
        requeue = bool(self.yielded)
        if requeue:
            reason = self.yielded['why']
        # « annule » : le hub a repris le fichier (annulation, redemarrage du hub) ; ce n'est pas un echec du PC
        result = 'rendu' if requeue else 'ignore' if skip else 'annule' if reason == 'annule' else 'echec'
        self.outcome.update(result=result, reason=reason)
        log('job %d : %s : %s' % (job['id'], 'rendu au hub' if requeue else 'ignore' if skip else 'echec', reason))
        try:
            body = {'reason': reason, 'final': final and not requeue, 'requeue': requeue}
            if skip and not requeue:
                body['skip'] = True
            call('POST', '/api/agent/jobs/%d/fail' % job['id'], body, job=job)
        except Exception as e:
            log('impossible de prevenir le hub : %s' % e)
        return False

    def release(self, why):
        """Rend au hub un job telecharge d'avance qu'on n'encodera pas (pause, conditions, mise a jour, arret)."""
        self.stop_hold()
        self.yielded.setdefault('why', why)
        self.fail(why)
        self.close()

    def stop_hold(self):
        if self.hold:
            self.hold.__exit__()
            self.hold = None

    def close(self):
        if not self.closed:
            self.closed = True
            self.stop_hold()
            shutil.rmtree(self.work, ignore_errors=True)
            status_done(self.key, self.job, self.outcome)

    # -- etapes
    def prepare(self, reserve=0, hurry=None):
        """Source prete (lue sur le partage ou telechargee). False si le job est abandonne (deja signale au hub)."""
        job = self.job
        os.makedirs(self.work, exist_ok=True)
        status_job(self.key, new=job, gpu=self.gpu)
        try:
            direct = direct_source(job)
            free = shutil.disk_usage(self.work).free
            if free < (job.get('size') or 0) * (1 if direct else 2) + reserve + (2 << 30):
                why = 'espace disque insuffisant sur %s' % CFG['dir']
                if reserve:         # fichier pris d'avance : la place reviendra apres l'encodage en cours, rien a compter
                    self.yielded['why'] = why
                return self.fail(why)
            log('job %d : %s (GPU %s)' % (job['id'], job['path'], self.gpu))
            if direct:
                self.src = direct        # lu sur le partage des medias : pas de telechargement depuis le hub
                self.report(0, 'encode', '')
            else:
                t0 = time.time()
                # host a distance (ou deja lent) : plusieurs connexions a la fois
                remote = bool((STATE.get('policy') or {}).get('remote'))
                slow = remote or SPEED['slow']
                if hurry is not None and not remote:        # d'avance, reseau local : sans se presser
                    slow = False
                    download(job, self.src, self.report, hurry=hurry)
                else:
                    (download_parallel if slow else download)(job, self.src, self.report)
                self.downloaded, self.dl_seconds = True, time.time() - t0
                # en plusieurs connexions, un lien lent peut passer sous le seuil : on ne repasse en une seule
                # connexion que si le telechargement a ete franchement rapide
                if hurry is None or remote:
                    SPEED['slow'] = self.dl_seconds >= (PIPELINE_MIN_S / 3 if slow else PIPELINE_MIN_S)
                # le fichier suivant arrive et le precedent repart pendant l'encodage
                # (et, depuis 1.19.0, sur le reseau local aussi : la carte n'attend plus les transferts ni le controle)
                self.pipeline = True
            return True
        except Exception as e:
            return self.fail(str(e)[:250])

    def wait_gpu(self):
        """Source telechargee d'avance : garde le bail en attendant que le GPU se libere."""
        self.report(100, 'ready', '')
        self.hold = KeepAlive(self.report, 'ready', lambda: 100).__enter__()

    def wait_card(self):
        """Attend que l'autre programme rende la carte, source gardee sur place. False si le fichier est abandonne."""
        update_cards()
        if not card_taken(self.gpu):
            return True
        start = time.time()
        self.report(0, 'ready', '')
        with KeepAlive(self.report, 'ready', lambda: 0) as ka:
            while card_taken(self.gpu):
                if time.time() - start > GAME_GIVE_UP_S:
                    self.give_up('carte utilisee par un autre programme depuis plus de %d min' % (GAME_GIVE_UP_S // 60))
                    return False
                if ka.cancel.is_set() or STOP.wait(1):
                    return False
        return True

    def run(self, hwdecode):
        """ffmpeg, relance du debut tant qu'un autre programme lui prend la carte."""
        while True:
            if not self.wait_card():
                return 1, 'annule', True
            res = run_ffmpeg(self.job, build_cmd(self.job, self.gpu, self.src, self.out, hwdecode), self.report)
            if not self.card_lost or self.yielded or res[2] or STOP.is_set():
                return res

    def encode(self, check=True):
        """Encode puis controle le resultat (check=False : controle laisse a verify(), en arriere-plan). True si
        le fichier est pret a partir."""
        job, gpu, src, out = self.job, self.gpu, self.src, self.out
        try:
            if self.hold:
                cancelled = self.hold.cancel.is_set()
                self.stop_hold()
                if cancelled:
                    return self.fail('annule')
            rc, err, cancel = self.run(True)
            if self.yielded:
                return self.fail('annule')
            if rc != 0 and not cancel and gpu != 'cpu':
                log('job %d : decodage GPU en echec (%s), nouvel essai en decodage logiciel' % (job['id'], err[:120]))
                self.report(0, 'encode', '')
                rc, err, cancel = self.run(False)
            if cancel:
                return self.fail('annule')
            if rc != 0 or not os.path.exists(out):
                return self.fail('ffmpeg a echoue : %s' % (err or 'code %d' % rc))
            return self.verify() if check else True
        except Unsupported as e:
            return self.fail(str(e), skip=True)
        except Exception as e:
            return self.fail(str(e)[:250])

    def verify(self, shared=False):
        """Decode tout le resultat avant l'envoi. True si le fichier est bon."""
        job, gpu, out = self.job, self.gpu, self.out
        try:
            self.report(99, 'check', '')
            # le controle decode tout le film (plus de 10 min pour un 4K) : sans signe de vie, le bail expire et
            # le hub refuse ensuite l'envoi du resultat (job Resident Evil, 3125 a 3129)
            with KeepAlive(self.report, 'check', lambda: 99) as ka:
                if shared:              # attente sous KeepAlive : le bail du fichier ne doit pas expirer
                    while not CHECK_LOCK.acquire(timeout=1):
                        if ka.cancel.is_set() or STOP.is_set():
                            return self.fail('annule')
                    try:
                        bad = check_decode(out, gpu, shared)
                        if not bad and not ka.cancel.is_set():
                            self.rate(ka)
                    finally:
                        CHECK_LOCK.release()
                else:
                    bad = check_decode(out, gpu)
            if ka.cancel.is_set():
                return self.fail('annule')
            if bad:
                return self.fail('erreur au decodage du resultat : %s' % bad, final=True)
            return True
        except Exception as e:
            return self.fail(str(e)[:250])

    def rate(self, ka):
        """Note de qualite mesuree ici si le hub la demande (agent 1.20.0). Seulement en arriere-plan : la carte
        encode deja le fichier suivant et n'attend pas cette mesure."""
        want = self.job.get('vmaf')
        if not isinstance(want, dict) or not self.downloaded:
            return

        def stop():
            if ka.cancel.is_set() or STOP.is_set():
                return 'fichier annule'
            return 'jeu en cours' if STATE.get('game') else ''
        t0 = time.time()
        s = measure_vmaf(self.out, self.src, self.job.get('duration') or 0, want.get('seconds'), stop, self.work)
        if s is None:
            return
        log('job %d : VMAF %.1f (%d s)' % (self.job['id'], s, time.time() - t0))
        try:
            call('POST', '/api/agent/jobs/%d/quality' % self.job['id'], {'vmaf': s}, timeout=15, job=self.job)
        except Exception as e:
            log('note de qualite non transmise, laissee au hub : %s' % e)

    def send(self):
        job = self.job
        try:
            upload(job, self.out, self.report)
            self.outcome.update(result='envoye', reason='', out_size=os.path.getsize(self.out))
            log('job %d : envoye (%.2f -> %.2f Go)' % (job['id'], os.path.getsize(self.src) / 1e9,
                                                        os.path.getsize(self.out) / 1e9))
        except Exception as e:
            self.fail(str(e)[:250])


def process(job, gpu):
    """Un job de bout en bout : source, encodage, controle, envoi."""
    t = Task(job, gpu, gpu)
    try:
        if t.prepare() and t.encode():
            t.send()
    finally:
        t.close()


# ------------------------------------------------------------------ mise a jour
BUSY = set()            # GPU qui traitent un job
BUSY_LOCK = threading.Lock()
TRANSFERS = set()       # jobs telecharges d'avance ou en cours d'envoi en arriere-plan
# Transferts en parallele de l'encodage (agent 1.15.0) : quand la source vient du hub et que son telechargement a pris
# plus de PIPELINE_MIN_S secondes (host a distance), l'agent telecharge le fichier suivant et envoie le precedent
# pendant qu'il encode. Le GPU n'attend plus le reseau. Depuis 1.15.1 : toujours pour un host a distance (le
# telechargement en 4 connexions passait sous le seuil et le pipeline ne se declenchait plus). Depuis 1.15.2 : le
# controle du resultat (decodage complet) se fait aussi en arriere-plan, avant l'envoi. Depuis 1.19.0 : pour toutes les
# sources telechargees ; PIPELINE_MIN_S ne sert plus qu'a choisir le telechargement en plusieurs connexions.
PIPELINE_MIN_S = 60
SPEED = {'slow': False}     # dernier telechargement lent : le suivant se fait en plusieurs connexions


def self_update():
    """Attend la fin des jobs en cours, remplace ce fichier par l'agent.py du hub, puis redemarre."""
    try:
        while BUSY or TRANSFERS:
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


# ------------------------------------------------------------------ droits du dossier de l'agent (Windows)
SYSTEM_SID, ADMINS_SID, USERS_SID = '*S-1-5-18', '*S-1-5-32-544', '*S-1-5-32-545'
PRIVATE_FILES = ('config.json', 'boot.ps1')     # jeton de l'agent, commande reutilisable


def icacls_path():
    return os.path.join(os.environ.get('SystemRoot', r'C:\Windows'), 'System32', 'icacls.exe')


def _icacls(path, *args):
    p = subprocess.run([icacls_path(), path] + list(args), capture_output=True, text=True, encoding='utf-8',
                       errors='replace', timeout=60)
    if p.returncode != 0:
        raise OSError('icacls %s : code %d' % (os.path.basename(path), p.returncode))
    return p.stdout


def managed_dir(d):
    """Dossier cree par la commande d'installation Windows, agent lance avec des droits d'administrateur."""
    if os.name != 'nt':
        return False
    want = os.path.join(os.environ.get('ProgramData', r'C:\ProgramData'), 'Reencodearr-agent')
    if os.path.normcase(os.path.abspath(d)) != os.path.normcase(want):
        return False
    import ctypes
    return bool(ctypes.windll.shell32.IsUserAnAdmin())


def _tree(d):
    """Fichiers et dossiers sous d, sans jamais suivre un lien (ses droits ne sont pas les notres)."""
    for e in os.scandir(d):
        if e.is_symlink() or e.is_junction():
            log('droits : lien ignore : %s' % e.path)
            continue
        yield e.path
        if e.is_dir(follow_symlinks=False):
            yield from _tree(e.path)


def protect_private(path):
    _icacls(path, '/inheritance:r', '/grant:r', SYSTEM_SID + ':F', ADMINS_SID + ':F')


def _restrict(d):
    _icacls(d, '/setowner', ADMINS_SID)
    _icacls(d, '/inheritance:r', '/grant:r', SYSTEM_SID + ':(OI)(CI)F', ADMINS_SID + ':(OI)(CI)F',
            USERS_SID + ':(OI)(CI)RX')


def protect_dir(d):
    """Seuls SYSTEM et les administrateurs ecrivent dans le dossier de l'agent, qui tourne en compte SYSTEM. Les
    utilisateurs lisent l'etat affiche par l'icone et deposent leurs demandes dans control\\ (voir ensure_tray)."""
    try:
        if not managed_dir(d):
            return False
        # dossier deplace sur un autre disque par une jonction : icacls ne change que le lien, le vrai dossier garde
        # les droits de son disque. Un lien vers un dossier d'un autre nom n'est pas le notre : on n'y touche pas.
        real = os.path.realpath(d)
        if os.path.normcase(os.path.basename(real)) != os.path.normcase(os.path.basename(os.path.abspath(d))):
            log('droits : le dossier de l agent est un lien vers %s, laisse tel quel' % real)
            return False
        linked = os.path.normcase(real) != os.path.normcase(os.path.abspath(d))
        if linked and '(I)' in _icacls(d):
            _restrict(d)
        d = real
        if '(I)' in _icacls(d):         # droits herites de ProgramData ou du disque : a remplacer, une seule fois
            _restrict(d)
            for p in _tree(d):
                try:
                    _icacls(p, '/setowner', ADMINS_SID)
                    _icacls(p, '/reset')
                except (OSError, subprocess.SubprocessError) as e:
                    log('droits : %s' % e)
            log('droits du dossier de l agent mis a jour')
        for n in PRIVATE_FILES:
            if os.path.isfile(os.path.join(d, n)):
                protect_private(os.path.join(d, n))
        return True
    except Exception as e:      # jamais d'agent arrete pour une question de droits
        log('droits du dossier de l agent : %s' % e)
        return False


CONTROL_NOTE = 'LISEZMOI.txt'


def protect_control(d):
    """control\\ : les utilisateurs du PC y creent, modifient et effacent leurs fichiers, sans aucun droit sur le
    dossier lui-meme. Le fichier CONTROL_NOTE, qu'ils ne peuvent pas effacer, le garde non vide : Windows refuse de
    transformer un dossier non vide en lien."""
    control = os.path.join(d, 'control')
    if is_link(control):
        log('droits : le dossier control etait un lien, remplace')
        os.rmdir(control)       # retire le lien, pas le dossier vise
    os.makedirs(control, exist_ok=True)
    _icacls(control, '/setowner', ADMINS_SID)
    _icacls(control, '/inheritance:r', '/grant:r', SYSTEM_SID + ':(OI)(CI)F', ADMINS_SID + ':(OI)(CI)F')
    # /grant:r garde une ancienne ligne dont l'heritage est different : on retire d'abord tout ce qu'ont les utilisateurs
    _icacls(control, '/remove:g', USERS_SID)
    note = os.path.join(control, CONTROL_NOTE)
    if not is_link(control):
        with open(note, 'w', encoding='utf-8') as f:
            f.write("Demandes de l'icone Reencodearr, lues puis effacees par l'agent. Ne pas supprimer ce fichier.\n")
        _icacls(note, '/setowner', ADMINS_SID)
        _icacls(note, '/inheritance:r', '/grant:r', SYSTEM_SID + ':F', ADMINS_SID + ':F', USERS_SID + ':R')
    if is_link(control):
        raise OSError('control est un lien')
    _icacls(control, '/grant', USERS_SID + ':(RX,WD)')
    _icacls(control, '/grant', USERS_SID + ':(OI)(IO)M')


def write_private(path, text):
    """Fichier lisible par le seul compte de l'agent, des sa creation."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, 'w') as f:
        try:
            os.chmod(path, 0o600)
            if managed_dir(os.path.dirname(path)):
                protect_private(path)
        except (OSError, subprocess.SubprocessError) as e:
            log('droits de %s : %s' % (os.path.basename(path), e))
        f.write(text)


def save_config(**changes):
    """Ecrit config.json d'un coup (fichier temporaire puis renommage) : jamais de configuration a moitie ecrite."""
    path = os.path.join(CFG['dir'], 'config.json')
    with open(path) as f:
        conf = json.load(f)
    conf.update(changes)
    tmp = path + '.new'
    write_private(tmp, json.dumps(conf))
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


BOOT_PS1 = r"""$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
$ReencodearrBoot = $true
# hub injoignable (relais coupe, hub arrete...) : apres 3 essais, l'agent deja inscrit demarre quand meme ; il
# rejoint le hub tout seul des qu'il revient. Sans config.json il n'est pas inscrit et ne peut rien faire : on
# retente l'inscription sans fin. Chaque erreur est notee dans boot.log.
$fails = 0
$log = Join-Path $PSScriptRoot 'boot.log'
while ($true) {
  try { Invoke-Expression (Invoke-RestMethod -UseBasicParsing -Uri '__URL__') }
  catch {
    $err = "$(Get-Date -Format 'dd/MM HH:mm:ss') $_" -replace '/enroll/[^/\s]+', '/enroll/***'
    Write-Host $err
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 200KB) { Remove-Item $log -Force -ErrorAction SilentlyContinue }
    Add-Content -Path $log -Value $err -Encoding UTF8 -ErrorAction SilentlyContinue
    $fails++
    if ($fails -ge 3 -and (Test-Path (Join-Path $PSScriptRoot 'config.json')) -and
        (Test-Path (Join-Path $PSScriptRoot 'run.ps1'))) { & (Join-Path $PSScriptRoot 'run.ps1') }
    Start-Sleep -Seconds 30
  }
}
"""


def ensure_boot_fallback():
    """Windows, cle reutilisable : boot.ps1 (ecrit a l'installation, jamais remplace ensuite) redemandait le script
    au hub sans fin avant de lancer l'agent. Les anciennes versions sont reecrites pour demarrer l'agent installe
    quand le hub ne repond pas (1.17.3), retenter une inscription ratee et noter les erreurs (1.19.4), meme adresse."""
    p = os.path.join(CFG.get('dir') or '.', 'boot.ps1')
    try:
        with open(p, encoding='ascii', errors='replace') as f:
            text = f.read()
    except OSError:
        return False
    m = re.search(r"-Uri '([^']+/enroll/[^'/]+/windows)'", text)
    if not m or 'boot.log' in text:
        return False
    try:
        with open(p, 'w', encoding='ascii', errors='replace') as f:
            f.write(BOOT_PS1.replace('__URL__', m.group(1)))
    except OSError as e:
        log('boot.ps1 non mis a jour : %s' % e)
        return False
    log('boot.ps1 mis a jour : l agent demarre meme si le hub est injoignable')
    return True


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
            if STATE.get('hub_error'):
                log('hub de nouveau joignable')
            STATE['hub_error'] = ''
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
            err = str(e)[:120]
            if err != STATE.get('hub_error'):       # une ligne par panne, pas une toutes les 15 s
                log('hub injoignable : %s' % err)
            STATE['hub_error'] = err
        STOP.wait(15)


def can_work(gpu):
    return STATE['enabled'] and not STATE['paused'] and not STATE['updating'] and gpu in STATE['gpus'] \
        and not waiting_reason() and not card_taken(gpu) and slot_ok(gpu)


def claim_job(gpu, ahead=False):
    try:
        return call('POST', '/api/agent/claim', dict({'gpu': gpu}, **({'ahead': True} if ahead else {}))).get('job')
    except Exception:
        return None


def _track(task, on):
    with BUSY_LOCK:
        (TRANSFERS.add if on else TRANSFERS.discard)(task.job['id'])


def prefetch(gpu, reserve, box):
    """Thread : reserve le fichier suivant et le telecharge pendant que le GPU encode le precedent."""
    job = claim_job(gpu, ahead=True)        # hub < 1.26.0 : un seul job par GPU, rien ici
    if not job:
        return
    t = Task(job, gpu, '%s suivant' % gpu)
    _track(t, True)
    try:
        if t.prepare(reserve=reserve, hurry=box.setdefault('hurry', threading.Event())):
            t.wait_gpu()
            box['task'] = t
            return
        t.close()
    except Exception as e:
        t.fail(str(e)[:250])
        t.close()
    _track(t, False)


def send_bg(task):
    """Thread : controle puis envoie le resultat pendant que le GPU encode deja le fichier suivant."""
    try:
        if task.verify(shared=True):
            task.send()
    finally:
        task.close()
        _track(task, False)


def drop_prefetch(pre):
    """Pause, conditions, mise a jour : le fichier telecharge d'avance retourne au hub."""
    th, box = pre
    box['hurry'].set()
    th.join()
    t = box.get('task')
    if t:
        t.release(waiting_reason() or 'agent en pause')
        _track(t, False)


def worker_loop(gpu):
    pre = None          # (thread, box) : fichier suivant telecharge d'avance, box['task'] une fois pret
    sending = None      # thread d'envoi du fichier precedent
    while not STOP.is_set():
        if not can_work(gpu):
            if pre:
                drop_prefetch(pre)
                pre = None
            STOP.wait(10)
            continue
        with BUSY_LOCK:
            BUSY.add(gpu)
        task, worked = None, False
        try:
            if pre:
                pre[1]['hurry'].set()       # la carte attend : plein debit
                pre[0].join()
                task = pre[1].get('task')
                pre = None
                if task:
                    _track(task, False)
                    status_move(task.key, gpu)
                    task.key = str(gpu)
            if task is None:
                # un envoi en arriere-plan occupe deja une place de ce GPU sur le hub
                job = claim_job(gpu, ahead=bool(sending and sending.is_alive()))
                if job:
                    worked = True
                    task = Task(job, gpu, gpu)
                    if not task.prepare():
                        task.close()
                        task = None
            if task:
                worked = True
                overlap = task.downloaded and task.pipeline
                if overlap:
                    box = {'hurry': threading.Event()}
                    th = threading.Thread(target=prefetch, args=(gpu, (task.job.get('size') or 0) * 2, box),
                                          daemon=True)
                    th.start()
                    pre = (th, box)
                # en parallele, le controle se fait avec l'envoi : le GPU passe tout de suite au fichier suivant
                if not task.encode(check=not overlap):
                    task.close()
                elif overlap:
                    if sending and sending.is_alive():      # au plus un envoi en arriere-plan par GPU
                        # attente signalee au hub (1.19.3) : elle peut depasser le bail et l'encodage etait perdu
                        with KeepAlive(task.report, 'check', lambda: 99):
                            sending.join()
                    status_move(gpu, '%s envoi' % gpu)
                    task.key = '%s envoi' % gpu
                    _track(task, True)
                    sending = threading.Thread(target=send_bg, args=(task,), daemon=True)
                    sending.start()
                else:
                    task.send()
                    task.close()
                task = None
        finally:
            if task is not None:
                task.close()
            with BUSY_LOCK:
                BUSY.discard(gpu)
        if not worked:
            STOP.wait(10)


def cmd_run(a):
    CFG.update(json.load(open(os.path.join(a.dir, 'config.json'))))
    CFG['dir'] = a.dir
    STATE['local_pause'] = bool(CFG.get('local_pause'))
    protect_dir(a.dir)
    log('agent %s demarre (hub %s)%s' % (VERSION, CFG['hub'], ', en pause sur ce PC' if STATE['local_pause'] else ''))
    threading.Thread(target=heartbeat_loop, daemon=True).start()
    threading.Thread(target=game_loop, daemon=True, name='games').start()
    threading.Thread(target=conditions_loop, daemon=True).start()
    threading.Thread(target=card_loop, daemon=True, name='card').start()
    threading.Thread(target=status_loop, daemon=True).start()
    threading.Thread(target=ensure_tray, daemon=True).start()
    if os.name == 'nt':
        ensure_boot_fallback()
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
    write_private(path, json.dumps({'hub': CFG['hub'], 'token': res['token'], 'name': res['name'], 'ffmpeg': a.ffmpeg}))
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
