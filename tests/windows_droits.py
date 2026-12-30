"""Windows seulement, en administrateur (CI) : droits du dossier de l'agent. Un utilisateur ordinaire ne peut ni y
ajouter ni y modifier de fichier, ni lire config.json et boot.ps1 ; il lit status.json et ecrit dans control\\.

  python tests/windows_droits.py
"""
import ctypes
import os
import secrets
import shutil
import struct
import subprocess
import sys
from ctypes import wintypes

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

D = os.path.join(os.environ['ProgramData'], 'Reencodearr-agent')
USER, PW = 'rh-test', 'Aa1!' + secrets.token_hex(4)     # 14 caracteres au plus : au-dela, « net user » demande confirmation


def as_user(name, mode):
    """Ouvre le fichier sous l'identite du compte ordinaire (jeton d'ouverture de session) : OUI ou NON."""
    adv = ctypes.WinDLL('advapi32', use_last_error=True)
    tok = wintypes.HANDLE()
    # 2 = session interactive, comme une personne assise devant le PC
    if not adv.LogonUserW(USER, '.', PW, 2, 0, ctypes.byref(tok)) or not adv.ImpersonateLoggedOnUser(tok):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        with open(os.path.join(D, name), mode) as f:
            f.write('x') if mode == 'w' else f.read()
        return 'OUI'
    except PermissionError:
        return 'NON'
    finally:
        if not adv.RevertToSelf():
            os._exit(3)
        ctypes.windll.kernel32.CloseHandle(tok)


def user_link(name, target):
    """Le compte ordinaire essaie de transformer un dossier en jonction, sur place. Vrai s'il y arrive."""
    adv, k32 = ctypes.WinDLL('advapi32', use_last_error=True), ctypes.WinDLL('kernel32', use_last_error=True)
    k32.CreateFileW.restype = wintypes.HANDLE
    tok = wintypes.HANDLE()
    if not adv.LogonUserW(USER, '.', PW, 2, 0, ctypes.byref(tok)) or not adv.ImpersonateLoggedOnUser(tok):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        # FILE_WRITE_DATA puis FILE_WRITE_ATTRIBUTES ; OPEN_EXISTING, BACKUP_SEMANTICS | OPEN_REPARSE_POINT
        for access in (0x2, 0x100):
            h = k32.CreateFileW(os.path.join(D, name), access, 7, None, 3, 0x02200000, None)
            if h in (None, wintypes.HANDLE(-1).value):
                continue
            sub, shown = ('\\??\\' + target).encode('utf-16-le'), target.encode('utf-16-le')
            body = struct.pack('<HHHH', 0, len(sub), len(sub) + 2, len(shown)) + sub + b'\0\0' + shown + b'\0\0'
            buf, n = struct.pack('<IHH', 0xA0000003, len(body), 0) + body, wintypes.DWORD()
            ok = k32.DeviceIoControl(wintypes.HANDLE(h), 0x900A4, buf, len(buf), None, 0, ctypes.byref(n), None)
            k32.CloseHandle(wintypes.HANDLE(h))
            if ok:
                return True
        return False
    finally:
        if not adv.RevertToSelf():
            os._exit(3)
        k32.CloseHandle(tok)


def user_do(fn, *a):
    adv = ctypes.WinDLL('advapi32', use_last_error=True)
    tok = wintypes.HANDLE()
    if not adv.LogonUserW(USER, '.', PW, 2, 0, ctypes.byref(tok)) or not adv.ImpersonateLoggedOnUser(tok):
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        fn(*a)
        return 'OUI'
    except OSError:
        return 'NON'
    finally:
        if not adv.RevertToSelf():
            os._exit(3)
        ctypes.windll.kernel32.CloseHandle(tok)


def users_rights(path):
    out = subprocess.run([agent.icacls_path(), path], capture_output=True, text=True).stdout
    return sorted(ln.split('Users:', 1)[1].strip() for ln in out.splitlines() if 'Users:' in ln)


def check_control(setup):
    """L'agent efface ce qu'il lit dans control : ce dossier ne doit jamais mener ailleurs."""
    ctl, other = os.path.join(D, 'control'), os.path.join(os.environ['SystemDrive'] + os.sep, 'rh-vise')
    os.makedirs(other)
    victim = os.path.join(other, 'precieux.json')
    with open(victim, 'w') as f:
        f.write('{}')
    # droits d'avant la 1.18.6
    shutil.rmtree(ctl)
    os.makedirs(ctl)
    subprocess.run([agent.icacls_path(), ctl, '/grant', '*S-1-5-32-545:(OI)(CI)M'], check=True, capture_output=True)
    print(setup, ': control avant :', user_link('control', other), os.path.isjunction(ctl))
    if not os.path.isjunction(ctl):
        os.rmdir(ctl)
        subprocess.run(['cmd', '/c', 'mklink', '/J', ctl, other], check=True, capture_output=True)
    agent.read_requests()
    assert os.path.exists(victim), 'fichier efface a travers le lien'
    agent.ensure_tray()
    assert not agent.is_link(ctl) and os.path.exists(victim), 'lien non remplace'
    # installation d'avant la 1.18.6, ou passee par la 1.18.6 : anciens droits encore poses sur le dossier
    want = ['(OI)(IO)(M)', '(RX,WD)']
    for keep in (True, False):
        if not keep:
            shutil.rmtree(ctl)
            os.makedirs(ctl)
        subprocess.run([agent.icacls_path(), ctl, '/grant', '*S-1-5-32-545:(OI)(CI)M'], check=True, capture_output=True)
        assert '(OI)(CI)(M)' in users_rights(ctl), users_rights(ctl)
        if keep:
            assert not user_link('control', other), 'dossier non vide transformable en lien'
        agent.ensure_tray()
        assert users_rights(ctl) == want, users_rights(ctl)
    assert not user_link('control', other) and not agent.is_link(ctl), 'control transformable en lien'
    note = os.path.join(ctl, agent.CONTROL_NOTE)
    assert user_do(os.remove, note) == 'NON' and write('control\\' + agent.CONTROL_NOTE) == 'NON', 'fichier de garde modifiable'
    assert user_do(os.rename, ctl, ctl + '2') == 'NON' and user_do(os.mkdir, os.path.join(ctl, 'd')) == 'NON'
    # l'icone : creer, reecrire, effacer
    p = os.path.join(ctl, agent.FULLSCREEN_FILE)
    assert write('control\\' + agent.FULLSCREEN_FILE) == 'OUI' and write('control\\' + agent.FULLSCREEN_FILE) == 'OUI'
    assert agent.fullscreen_app() == 'x' and user_do(os.remove, p) == 'OUI' and not os.path.exists(p)
    assert write('control\\1.json') == 'OUI'
    agent.read_requests()
    assert os.listdir(ctl) == [agent.CONTROL_NOTE], os.listdir(ctl)
    agent.ensure_tray()         # redemarrage de l'agent
    assert write('control\\2.json') == 'OUI' and not agent.is_link(ctl)
    print(subprocess.run([agent.icacls_path(), ctl], capture_output=True, text=True).stdout)
    shutil.rmtree(other)
    print(setup, ': control OK')


def write(name):
    return as_user(name, 'w')


def read(name):
    return as_user(name, 'r')


def check(setup):
    os.makedirs(os.path.join(D, 'python'))
    for n in ('config.json', 'boot.ps1', 'run.ps1', 'agent.py', 'status.json'):
        with open(os.path.join(D, n), 'w') as f:
            f.write('{}')
    before = {n: write(n) for n in ('agent.py.new', 'python\\x.dll')}
    print(setup, ': avant : ecriture', before, 'lecture config.json', read('config.json'))
    agent.CFG.update(dir=D, hub='http://hub', token='t', ffmpeg='ffmpeg')
    assert agent.protect_dir(D) and agent.protect_dir(D), 'droits non appliques'
    agent.save_config(token='u' * 30)
    agent._write_json('status.json', {'state': 'libre'})
    agent.TRAY_LAUNCHER, agent.TRAY_PS1 = '', ''
    agent.ensure_tray()
    for n in ('agent.py.new', 'neuf.txt', 'python\\x.dll', 'python\\neuf.dll', 'agent.py', 'run.ps1', 'config.json'):
        assert write(n) == 'NON', 'ecriture possible : ' + n
    for n in ('config.json', 'boot.ps1'):
        assert read(n) == 'NON', 'lecture possible : ' + n
    assert read('status.json') == 'OUI' and read('tray.ps1') == 'OUI', 'l icone ne lit plus son etat'
    assert write('control\\a.json') == 'OUI', 'l icone ne peut plus deposer de demande'
    os.remove(os.path.join(D, 'control', 'a.json'))
    print(subprocess.run([agent.icacls_path(), os.path.realpath(D)], capture_output=True, text=True).stdout)
    # l'agent tourne en compte SYSTEM : il garde tous ses acces
    sysout = os.path.join(D, 'systeme.txt')
    code = "import json; p=r'%s'; c=json.load(open(p+r'\\config.json')); open(p+r'\\systeme.txt','w').write(c['token'])" % D
    with open(os.path.join(D, 't.py'), 'w') as f:
        f.write(code)
    ps = ("$a = New-ScheduledTaskAction -Execute '%s' -Argument '\"%s\"'; Register-ScheduledTask -TaskName rh-sys -Action $a "
          "-User SYSTEM -Force | Out-Null; Start-ScheduledTask rh-sys; Start-Sleep 8; "
          "Unregister-ScheduledTask rh-sys -Confirm:$false" % (sys.executable, os.path.join(D, 't.py')))
    subprocess.run(['powershell.exe', '-NoProfile', '-Command', ps], check=True, timeout=120)
    assert open(sysout).read() == 'u' * 30, 'SYSTEM ne lit plus config.json'
    check_control(setup)
    print(setup, ': OK')


def junction(target):
    os.makedirs(target)
    subprocess.run(['cmd', '/c', 'mklink', '/J', D, target], check=True, capture_output=True)


assert not os.path.exists(D), 'un agent est deja installe ici'
OTHER = os.path.join(os.environ['SystemDrive'] + os.sep, 'rh-disque')       # droits d'une racine de disque
subprocess.run(['net', 'user', USER, PW, '/add'], check=True, capture_output=True)
try:
    check('dossier')
    shutil.rmtree(D)
    # dossier deplace sur un autre disque : c'est le vrai dossier qui doit etre protege
    junction(os.path.join(OTHER, 'Reencodearr-agent'))
    check('jonction')
    # un agent 1.18.4 est deja passe : lien protege, vrai dossier encore ouvert
    real = os.path.realpath(D)
    subprocess.run([agent.icacls_path(), real, '/reset'], check=True, capture_output=True)
    assert write('neuf.txt') == 'OUI' and agent.protect_dir(D) and write('neuf.txt') == 'NON', 'reprise apres la 1.18.4'
    # lien vers un dossier qui n'est pas celui de l'agent : rien n'y est change
    os.rmdir(D)
    junction(os.path.join(OTHER, 'autre'))
    acl = subprocess.run([agent.icacls_path(), os.path.join(OTHER, 'autre')], capture_output=True, text=True).stdout
    assert not agent.protect_dir(D), 'lien etranger suivi'
    assert acl == subprocess.run([agent.icacls_path(), os.path.join(OTHER, 'autre')], capture_output=True,
                                 text=True).stdout, 'droits d un dossier etranger changes'
    print('OK')
finally:
    subprocess.run(['net', 'user', USER, '/delete'], capture_output=True)
    if os.path.isjunction(D):
        os.rmdir(D)
    shutil.rmtree(D, ignore_errors=True)
    shutil.rmtree(OTHER, ignore_errors=True)
