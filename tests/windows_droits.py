"""Windows seulement, en administrateur (CI) : droits du dossier de l'agent. Un utilisateur ordinaire ne peut ni y
ajouter ni y modifier de fichier, ni lire config.json et boot.ps1 ; il lit status.json et ecrit dans control\\.

  python tests/windows_droits.py
"""
import ctypes
import os
import secrets
import shutil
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
