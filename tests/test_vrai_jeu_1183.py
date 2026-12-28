"""Agent 1.18.3 : une application en plein ecran n'est un jeu que si elle fait travailler le moteur 3D de la carte.
Les fonctions de l'icone (tray.ps1) sont executees si PowerShell est installe (variable PWSH ou commande pwsh, present
sur la machine de build) ; sinon, seul leur branchement est verifie.

Lancer depuis le dossier du projet : python tests/test_vrai_jeu_1183.py
"""
import os
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

script = agent.TRAY_PS1
assert '(Test-Game ([Reencodearr.Game]::Pid) (Get-Date)) -and $g' in script, 'le plein ecran seul ne suffit pas'
start, end = script.index('$script:game = @{'), script.index('function Report-Game {')
functions = script[start:end]
print('  ok  : l icone mesure le moteur 3D avant de parler de jeu')

pwsh = os.environ.get('PWSH') or shutil.which('pwsh')
if not pwsh:
    print('  --  : PowerShell absent, scenarios sautes')
    print('tests agent 1.18.3 : OK')
    sys.exit(0)

TMP = tempfile.mkdtemp(prefix='rh-1183-')
path = os.path.join(TMP, 'tray.ps1')
with open(path, 'w', encoding='utf-8-sig') as f:
    f.write(script)
with open(os.path.join(TMP, 't.ps1'), 'w', encoding='utf-8-sig') as f:
    f.write(r'''
$errs = $null
[void][System.Management.Automation.Language.Parser]::ParseFile("%s", [ref]$null, [ref]$errs)
"parse=$($errs.Count)"
%s
$script:rows = @()
function Get-CimInstance { param($ClassName, $Filter, $Property, $ErrorAction) if ($script:rows -eq 'x') { throw 'absent' }; $script:calls++; $script:rows }
function Row($n, $v) { [pscustomobject]@{ Name = $n; UtilizationPercentage = [uint64]$v } }
$t = Get-Date
function Run($id, $from, $to) { $o = ''; for ($s = $from; $s -le $to; $s += 1.5) { $o += [int](Test-Game $id $t.AddSeconds($s)) }; $o }
$script:rows = @((Row 'pid_12_luid_0x0_0x1_phys_0_eng_0_engtype_3D' 1), (Row 'pid_123_luid_0x0_0x1_phys_0_eng_0_engtype_3D' 90),
                 (Row 'pid_12_luid_0x0_0x1_phys_0_eng_5_engtype_VideoDecode' 80))
"exact=$(Get-Gpu3D 12)"
"photo=$(Run 12 0 30)"
"aucune=$(Run 0 31 40)"
$script:calls = 0
"jeu=$(Run 123 50 62)"
$script:rows = @(); "menu=$(Run 123 63 70)"
"appels=$($script:calls)"
$script:rows = @((Row 'pid_12_x_engtype_3D' 40)); $a = [int](Test-Game 12 $t.AddSeconds(100))
$script:rows = @((Row 'pid_12_x_engtype_3D' 0)); $b = [int](Test-Game 12 $t.AddSeconds(106))
$c = [int](Test-Game 12 $t.AddSeconds(112))
"pic=$a$b$c"
$script:rows = @((Row 'pid_12_x_engtype_3D' 94)); $a = [int](Test-Game 12 $t.AddSeconds(118))
$script:rows = @((Row 'pid_12_x_engtype_3D' 7)); $b = [int](Test-Game 12 $t.AddSeconds(124))
$script:rows = @((Row 'pid_12_x_engtype_3D' 60)); $c = [int](Test-Game 12 $t.AddSeconds(130))
"varie=$a$b$c"
$script:rows = 'x'; "absent=$(Get-Gpu3D 7)$(Run 7 200 220)"
''' % (path, functions))
p = subprocess.run([pwsh, '-NoProfile', '-File', os.path.join(TMP, 't.ps1')], capture_output=True, text=True, timeout=120)
shutil.rmtree(TMP, ignore_errors=True)
got = dict(line.split('=', 1) for line in p.stdout.split() if '=' in line)
assert not p.stderr.strip(), p.stderr[-800:]
assert got['parse'] == '0', got
assert got['exact'] == '1', 'ni le pid 123 ni le decodage video ne comptent pour le pid 12'
assert set(got['photo']) == {'0'} and set(got['aucune']) == {'0'}, 'photo en plein ecran : jamais un jeu'
assert re.fullmatch(r'0{4}1+', got['jeu']), 'jeu : reconnu a la 2e mesure, 6 s apres'
assert set(got['menu']) == {'1'}, 'reconnu, le jeu le reste (menu, chargement)'
assert got['pic'] == '000', 'un pic isole ne suffit pas'
assert got['varie'] == '001', 'mesures qui varient beaucoup : 2 sur 3 suffisent'
assert got['absent'].startswith('-1') and set(got['absent'][2:]) == {'0'}, 'pas de mesure : pas de pause'
print('  ok  : photo, capture, pic isole : pas un jeu ; usage 3D soutenu : jeu')
print('tests agent 1.18.3 : OK')
