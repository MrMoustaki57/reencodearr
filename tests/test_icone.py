"""Icone de l'agent (agent 1.13.0, habillage 1.14.0) : etat local et historique lus par l'icone de la zone de notification.
  - status.json : etat (travail, attente, pause, libre, desactive), fichiers en cours avec phase et progression ;
  - history.json : derniers fichiers traites par ce PC (encode, echec, rendu, ignore), 200 au plus ;
  - Windows : tray.ps1 ecrit avec BOM et tache planifiee a l'ouverture de session ; rien sous Linux.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_icone.py
"""
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-icone-')
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

agent.log = lambda msg: None
agent.CFG.update(dir=TMP, hub='http://hub:8095', token='t', ffmpeg='ffmpeg')


def ok(msg):
    print('  ok  :', msg)


def status():
    agent.write_status()
    with open(os.path.join(TMP, 'status.json'), encoding='utf-8') as f:
        return json.load(f)


agent.STATE.update(enabled=False, paused=False, updating=False, waiting=None)
assert status()['state'] == 'arret'
agent.STATE['enabled'] = True
assert status()['state'] == 'libre'
agent.STATE['waiting'] = 'PC utilisé'
s = status()
assert (s['state'], s['why'], s['hub'], s['version']) == ('attente', 'PC utilisé', 'http://hub:8095', agent.VERSION), s
agent.STATE.update(waiting=None, paused=True)
assert status()['state'] == 'pause'
agent.STATE['paused'] = False
ok('etat local : desactive, libre, en attente (avec la raison), en pause')

job = {'id': 3, 'path': 'Friends/Season 1/Friends.S01E01.mkv', 'series': 'Friends', 'size': 4_000_000_000}
agent.status_job('0', new=job)
agent.status_job('0', phase='encode', pct=42.5, speed='3.1x')
s = status()
assert s['state'] == 'travail' and len(s['jobs']) == 1, s
j = s['jobs'][0]
assert (j['file'], j['gpu'], j['phase'], j['pct'], j['speed']) == ('Friends.S01E01.mkv', '0', 'encode', 42.5, '3.1x'), j
agent.status_done('0', job, {'result': 'envoye', 'out_size': 1_000_000_000})
assert status()['state'] == 'libre'
h = agent.read_history()
assert h[0]['file'] == 'Friends.S01E01.mkv' and h[0]['result'] == 'envoye' and h[0]['out_size'] == 1_000_000_000, h
ok('fichier en cours : phase, progression, vitesse ; une fois fini, il passe dans l historique')

for i in range(250):
    agent.status_job('qsv', new={'path': 'S/e%d.mkv' % i, 'size': 10})
    agent.status_done('qsv', {'path': 'S/e%d.mkv' % i, 'size': 10}, {'result': 'echec', 'reason': 'x' * 500})
h = agent.read_history()
assert len(h) == agent.HISTORY_MAX and h[0]['file'] == 'e249.mkv' and len(h[0]['reason']) == 200, (len(h), h[0])
with open(os.path.join(TMP, 'history.json'), 'w') as f:
    f.write('{abime')
assert agent.read_history() == []
ok('historique : le plus recent en tete, 200 entrees au plus, fichier abime ignore')

# un vrai traitement : l'issue (echec, ignore) arrive dans l'historique
calls = []
agent.call = lambda method, path, body=None, timeout=30, job=None: calls.append((path, body)) or {}
agent.direct_source = lambda job: None
agent.download = lambda job, dest, report: (_ for _ in ()).throw(RuntimeError('hub injoignable'))
agent.process({'id': 9, 'path': 'S/x.mkv', 'size': 1, 'token': 'k'}, '1')
assert agent.read_history()[0]['result'] == 'echec' and 'injoignable' in agent.read_history()[0]['reason']
assert status()['jobs'] == []
ok('traitement en echec : note dans l historique, plus rien en cours')
agent.download = lambda job, dest, report: None
agent.run_ffmpeg = lambda job, cmd, report: (255, '', True)      # le hub a annule le fichier
agent.build_cmd = lambda *a, **k: ['ffmpeg']
agent.process({'id': 10, 'path': 'S/y.mkv', 'size': 1, 'token': 'k'}, '1')
assert agent.read_history()[0]['result'] == 'annule', agent.read_history()[0]
assert "annule = 'Annulé'" in agent.TRAY_PS1
ok('fichier annule par le hub : note « Annulé » et non « Échec »')

# Windows : icone installee ; Linux : rien
runs = []
real_run, real_name = agent.subprocess.run, agent.os.name
agent.ensure_tray()
assert not os.path.exists(os.path.join(TMP, 'tray.ps1'))


class P:
    returncode, stdout, stderr = 0, '', ''


agent.subprocess.run = lambda cmd, **k: runs.append(cmd) or P()
agent.os.name = 'nt'
try:
    agent.ensure_tray()
    agent.ensure_tray()
finally:
    agent.os.name = real_name
    agent.subprocess.run = real_run
with open(os.path.join(TMP, 'tray.ps1'), 'rb') as f:
    raw = f.read()
assert raw.startswith(b'\xef\xbb\xbf') and raw[3:].decode('utf-8') == agent.TRAY_PS1, 'BOM pour PowerShell 5.1'
icacls = [r for r in runs if r[0].endswith('icacls.exe')]
control = [r[-1] for r in icacls if r[1] == os.path.join(TMP, 'control')]
assert control[-2:] == ['*S-1-5-32-545:(RX,WD)', '*S-1-5-32-545:(OI)(IO)M'], runs
assert os.path.isdir(os.path.join(TMP, 'control'))
runs = [r for r in runs if r[0] == 'powershell.exe']
ps = runs[0][-1]
assert runs[0][0] == 'powershell.exe' and "-TaskName 'Reencodearr icone'" in ps and '-AtLogOn' in ps, ps
assert "S-1-5-32-545" in ps and '-RunLevel Limited' in ps and 'tray.ps1' in ps, ps
assert len(runs) == 2, 'tache re-enregistree a chaque demarrage (Force), sans erreur'
assert 'Terminate' in runs[0][-1] and "'*\\tray.ps1*'" in runs[0][-1], 'nouveau script : l ancienne icone est arretee'
assert 'Terminate' not in runs[1][-1], 'script inchange : l icone ouverte n est pas touchee'
# le PowerShell qui fait ce menage a lui aussi « tray.ps1 » dans sa ligne de commande : il ne doit pas se tuer
assert ps.count('$_.ProcessId -ne $PID -and $_.CommandLine') == 2, ps
# l'icone s'ouvre tout de suite dans les sessions deja ouvertes (la tache de groupe n'attend que la connexion),
# sauf pour un utilisateur chez qui elle tourne deja
assert "Name='explorer.exe'" in ps and '-LogonType Interactive' in ps and "if ($tr -contains $u) { continue }" in ps, ps
assert ps.index('Terminate') < ps.index('$tr = ') < ps.index("Start-ScheduledTask -TaskName $n")
assert "Start-ScheduledTask -TaskName 'Reencodearr icone'" not in ps
assert runs[0][-1].index('Terminate') < runs[0][-1].index('Start-ScheduledTask')
assert 'Start Menu\\Programs\\Reencodearr.lnk' in ps and '-Afficher' in ps, ps
with open(os.path.join(TMP, 'reencodearr.ico'), 'rb') as f:
    assert f.read() == agent.LOGO_ICO and agent.LOGO_ICO[:4] == b'\x00\x00\x01\x00', 'logo .ico depose'
assert "IconLocation = '%s,0'" % os.path.join(TMP, 'reencodearr.ico') in ps, 'raccourci avec le logo'
script = agent.TRAY_PS1
for need in ('status.json', 'history.json', 'NotifyIcon', 'Reencodearr.Bar', 'DarkRenderer', 'Send-Request',
             'control', 'DestroyIcon', 'Mettre en pause', 'Reprendre', 'Réglages', 'idle_minutes', 'Local\\ReencodearrIcone', 'GetHicon',
             'Local\\ReencodearrIconeAfficher', "SetCurrentProcessExplicitAppUserModelID('Reencodearr.Agent')",
             'reencodearr.ico', "$args -contains '-Afficher'"):
    assert need in script, need
# PowerShell : « f 'a' 1, 2, 3, 4 $c » passe 1, 2, 3, 4 comme UN tableau ; New-Label le recoit donc en un seul
# parametre (avant 1.14.4, quatre parametres separes : tout etait decale et les textes de la fenetre invisibles)
assert 'function New-Label($text, $box, $color, $size, $bold)' in script
import re as _re
for call in _re.findall(r"= New-Label (?:'[^']*'|\"[^\"]*\") ([^\n]+)", script):
    assert _re.match(r"[\w$()+ ]+, [\w$()+ ]+, \d+, \d+ \$\w+::\w+ [\d.]+ \$(true|false)$", call.strip()), call
assert script.count('{') == script.count('}') and script.count('(') == script.count(')'), 'accolades/parentheses'
ok('Windows : tray.ps1 (avec BOM), dossier control ouvert aux utilisateurs, tache planifiee, raccourci ; Linux : rien')

# agent 1.17.2 : sans pythonw.exe, ancien lanceur PowerShell ; avec, lanceur icone.pyw sans aucune fenetre noire
# (« powershell -WindowStyle Hidden » restait affiche sous Windows 11 avec le Terminal comme console par defaut)
assert "-WindowStyle Hidden -File" in ps and not os.path.exists(os.path.join(TMP, 'icone.pyw')), 'repli sans pythonw'
os.makedirs(os.path.join(TMP, 'python'), exist_ok=True)
pyw = os.path.join(TMP, 'python', 'pythonw.exe')
open(pyw, 'wb').close()
runs = []
agent.subprocess.run = lambda cmd, **k: runs.append(cmd) or P()
agent.os.name = 'nt'
try:
    agent.ensure_tray()
    agent.ensure_tray()
finally:
    agent.os.name = real_name
    agent.subprocess.run = real_run
launcher = os.path.join(TMP, 'icone.pyw')
with open(launcher, encoding='utf-8') as f:
    assert f.read() == agent.TRAY_LAUNCHER
assert 'creationflags=0x08000000' in agent.TRAY_LAUNCHER and "'tray.ps1'" in agent.TRAY_LAUNCHER
compile(agent.TRAY_LAUNCHER, 'icone.pyw', 'exec')
runs = [r for r in runs if r[0] == 'powershell.exe']
ps = runs[0][-1]
assert "New-ScheduledTaskAction -Execute '%s' -Argument '\"%s\"'" % (pyw, launcher) in ps, ps
assert "$l.TargetPath = '%s'; $l.Arguments = '\"%s\" -Afficher'" % (pyw, launcher) in ps, 'raccourci sans fenetre'
assert 'WindowStyle' not in ps
assert 'Terminate' in runs[0][-1], 'nouveau lanceur : l icone ouverte (et sa fenetre noire) est arretee puis relancee'
assert 'Terminate' not in runs[1][-1], 'lanceur inchange : l icone ouverte n est pas touchee'
ok('Windows : icone lancee par pythonw.exe (icone.pyw), sans fenetre noire ; ancienne icone relancee une fois')

shutil.rmtree(TMP, ignore_errors=True)
print('tests icone de l agent : OK')
