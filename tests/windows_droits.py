"""Windows seulement, en administrateur (CI) : droits du dossier de l'agent. Un utilisateur ordinaire ne peut ni y
ajouter ni y modifier de fichier, ni lire config.json et boot.ps1 ; il lit status.json et ecrit dans control\\.

  python tests/windows_droits.py
"""
import os
import secrets
import shutil
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

D = os.path.join(os.environ['ProgramData'], 'Reencodearr-agent')
USER, PW = 'rh-test', 'Aa1!' + secrets.token_hex(4)     # 14 caracteres au plus : au-dela, « net user » demande confirmation


def as_user(code):
    """Lance du PowerShell sous le compte ordinaire ; renvoie sa sortie."""
    out = os.path.join(os.environ['PUBLIC'], 'rh-out.txt')
    if os.path.exists(out):
        os.remove(out)
    script = os.path.join(os.environ['PUBLIC'], 'rh-test.ps1')
    with open(script, 'w') as f:
        f.write("$r = try { %s; 'OUI' } catch { 'NON' }; Set-Content -Path '%s' -Value $r[-1].ToString()\n" % (code, out))
    ps = ("$c = New-Object PSCredential('%s', (ConvertTo-SecureString '%s' -AsPlainText -Force)); "
          "Start-Process powershell.exe -Credential $c -WorkingDirectory C:\\ -Wait -ArgumentList "
          "'-NoProfile -ExecutionPolicy Bypass -File %s'" % (USER, PW, script))
    p = subprocess.run(['powershell.exe', '-NoProfile', '-Command', ps], capture_output=True, text=True, timeout=120)
    assert os.path.exists(out), 'compte ordinaire non lance : ' + p.stdout + p.stderr
    with open(out) as f:
        v = f.read().strip()
    return 'OUI' if v.endswith('I') else 'NON'


def write(name):
    return as_user("[IO.File]::WriteAllText('%s', 'x')" % os.path.join(D, name))


def read(name):
    return as_user("[void][IO.File]::ReadAllText('%s')" % os.path.join(D, name))


assert not os.path.exists(D), 'un agent est deja installe ici'
subprocess.run(['net', 'user', USER, PW, '/add'], check=True, capture_output=True)
try:
    os.makedirs(os.path.join(D, 'python'))
    for n in ('config.json', 'boot.ps1', 'run.ps1', 'agent.py', 'status.json'):
        with open(os.path.join(D, n), 'w') as f:
            f.write('{}')
    before = {n: write(n) for n in ('agent.py.new', 'python\\x.dll')}
    print('avant : ecriture', before, 'lecture config.json', read('config.json'))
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
    print(subprocess.run([agent.icacls_path(), D], capture_output=True, text=True).stdout)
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
    print('OK')
finally:
    subprocess.run(['net', 'user', USER, '/delete'], capture_output=True)
    shutil.rmtree(D, ignore_errors=True)
