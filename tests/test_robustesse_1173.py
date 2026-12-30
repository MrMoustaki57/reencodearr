"""Agent 1.17.3 / hub 1.44.2 : l'agent ne reste plus « arrete » sans raison.
  - un pilote NVIDIA plante qui bloque nvidia-smi ne fige plus l'agent (run_bounded) ; il reprend quand le pilote
    revient, sans redemarrage ;
  - hub injoignable : l'icone le dit au lieu de « host desactive », une ligne de journal par panne ;
  - cle reutilisable : boot.ps1 demarre l'agent installe quand le hub ne repond pas (et l'agent reecrit les anciens).

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_robustesse_1173.py
"""
import os
import re
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

logs = []
agent.log = logs.append
agent.CFG['ffmpeg'] = 'ffmpeg'
agent.RUN_GRACE = 0.3


def ok(msg):
    print('  ok  :', msg)


class P:
    def __init__(self, out=''):
        self.stdout, self.stderr, self.returncode = out, '', 0


# ------------------------------------------------------------------ appel bloque dans le pilote
release = threading.Event()
calls = []
smi = {'block': True}


def fake_run(cmd, **k):
    calls.append(cmd[0])
    if cmd[0] == 'nvidia-smi' and smi['block']:
        release.wait(30)                    # comme un nvidia-smi coince dans le noyau : le timeout n'y fait rien
    if cmd[0] == 'nvidia-smi' and '--query-gpu=index,name,memory.total,memory.used' in cmd:
        return P('0, NVIDIA GeForce RTX 5070, 12227, 500\n')
    return P('')


real_run = agent.subprocess.run
agent.subprocess.run = fake_run
agent._HAS_NVIDIA['v'] = True
agent._NV_SEEN['v'] = True
for f in ('qsv_status', 'vaapi_status', 'amf_status'):
    setattr(agent, f, lambda: (False, ''))
try:
    t0 = time.time()
    gpus = agent.gpu_info()
    assert time.time() - t0 < 17, 'gpu_info rend la main (timeout 15 s + marge)'
    assert [g['id'] for g in gpus] == ['cpu'], gpus
    assert agent.stuck('nvidia-smi') and any('ne repond plus' in m for m in logs), logs
    ok('nvidia-smi bloque : gpu_info rend la main (CPU seul) au lieu de figer l agent')

    n = calls.count('nvidia-smi')
    t0 = time.time()
    agent.gpu_info()
    assert calls.count('nvidia-smi') == n and time.time() - t0 < 1, 'pas de nouvel appel empile'
    assert 'pilote NVIDIA bloque' in agent.nvidia_lost(), agent.nvidia_lost()
    assert 'pnp' not in str(calls), 'pas de requete au Gestionnaire de peripheriques pendant le blocage'
    ok('tant qu il reste bloque : aucun appel empile, raison claire pour l onglet Hosts')

    smi['block'] = False
    release.set()
    for _ in range(50):
        if not agent.stuck('nvidia-smi'):
            break
        time.sleep(0.05)
    agent._NV_LOST.update(t=0, msg='')
    gpus = agent.gpu_info()
    assert [g['id'] for g in gpus] == ['0', 'cpu'], gpus
    assert any('ne bloque plus' in m for m in logs) and any('de nouveau visible' in m for m in logs), logs
    ok('pilote revenu : la carte est revue et l agent reprend, sans redemarrage')
finally:
    agent.subprocess.run = real_run
    release.set()

# appel normal : resultat et exceptions rendus tels quels
assert agent.run_bounded([sys.executable, '-c', 'print(42)'], 20, capture_output=True, text=True).stdout.strip() == '42'
try:
    agent.run_bounded(['programme-introuvable-xyz'], 5)
    raise AssertionError('FileNotFoundError attendu')
except FileNotFoundError:
    pass
ok('appel normal : resultat et erreurs inchanges')

# ------------------------------------------------------------------ hub injoignable
agent.STATE.update(enabled=False, paused=False, updating=False, waiting=None, local_pause=False, hub_error='')
assert agent.local_state()[0] == 'arret'
agent.STATE['hub_error'] = 'HTTP Error 502: Bad Gateway'
st, why = agent.local_state()
assert st == 'attente' and 'hub injoignable' in why and '502' in why, (st, why)
agent.STATE['hub_error'] = ''
ok('hub injoignable : l icone le dit au lieu de « host desactive »')

# ------------------------------------------------------------------ boot.ps1 (cle reutilisable)
D = tempfile.mkdtemp(prefix='rh-boot-')
agent.CFG['dir'] = D
url = 'https://reencodearr.example.org/enroll/AbC_12-x/windows'
old = ("$ProgressPreference = 'SilentlyContinue'\n$ReencodearrBoot = $true\nwhile ($true) {\n"
       "  try { Invoke-Expression (Invoke-RestMethod -UseBasicParsing -Uri '%s') }\n"
       "  catch { Write-Host $_; Start-Sleep -Seconds 30 }\n}\n" % url)
assert agent.ensure_boot_fallback() is False, 'pas de boot.ps1 : rien'
with open(os.path.join(D, 'boot.ps1'), 'w') as f:
    f.write(old)
assert agent.ensure_boot_fallback() is True
new = open(os.path.join(D, 'boot.ps1')).read()
assert "-Uri '%s'" % url in new and 'PSScriptRoot' in new and "'run.ps1'" in new and '$fails -ge 3' in new and "'config.json'" in new and 'boot.log' in new, new
assert new.isascii()
assert agent.ensure_boot_fallback() is False and open(os.path.join(D, 'boot.ps1')).read() == new, 'une seule fois'
# la migration d'adresse (set_hub) remplace toujours l'adresse dans le nouveau boot.ps1
agent.CFG['hub'] = 'https://reencodearr.example.org'
agent.save_config = lambda **k: None
agent.set_hub('https://autre.example.org')
assert "'https://autre.example.org/enroll/AbC_12-x/windows'" in open(os.path.join(D, 'boot.ps1')).read()
ok('ancien boot.ps1 reecrit une fois (meme adresse) : l agent demarre meme hub injoignable')

# le script servi par le hub a le meme boot.ps1
src = open(os.path.join(ROOT, 'app', 'main.py'), encoding='utf-8').read()
m = re.search(r"\$boot = @'\n(.*?)\n'@", src, re.S)
assert m and m.group(1).replace("__HUB__/enroll/__CODE__/windows", '__URL__') + '\n' == agent.BOOT_PS1, 'meme script'
ok('le hub installe le meme boot.ps1 que celui reecrit par l agent')
print('tests robustesse 1.17.3 : OK')
