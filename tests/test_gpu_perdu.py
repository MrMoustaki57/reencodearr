"""Carte NVIDIA qui disparait (pilote plante, agent 1.14.5) :
  - un test NVENC rate est refait chaque minute (10 min s'il reussit) ;
  - quand nvidia-smi revoit la carte, le test est refait tout de suite ;
  - sous Windows, la raison est donnee dans l'onglet Hosts et un pilote plante (code 43) est relance,
    au plus une fois par heure et jamais pendant un encodage NVIDIA.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_gpu_perdu.py
"""
import os
import subprocess
import sys
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

logs = []
agent.log = logs.append
agent.CFG['ffmpeg'] = 'ffmpeg'


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ cache du test NVENC
runs = []
smi = {'out': ''}
ffmpeg_rc = {'v': 1}
pnp = {'out': ''}
restarts = []


def fake_run(cmd, **kw):
    if cmd[0] == 'nvidia-smi':
        return types.SimpleNamespace(stdout=smi['out'], stderr='', returncode=0)
    if cmd[0] == 'powershell.exe':
        return types.SimpleNamespace(stdout=pnp['out'], stderr='', returncode=0)
    if cmd[0] == 'pnputil':
        restarts.append(cmd)
        return types.SimpleNamespace(stdout='Peripherique redemarre.', stderr='', returncode=0)
    if '-encoders' in cmd:
        return types.SimpleNamespace(stdout='hevc_nvenc', stderr='', returncode=0)
    runs.append(cmd)
    return types.SimpleNamespace(stdout='', stderr='' if ffmpeg_rc['v'] == 0 else 'Nothing was written', returncode=ffmpeg_rc['v'])


agent.subprocess = types.SimpleNamespace(run=fake_run)
agent.qsv_status = agent.amf_status = agent.vaapi_status = lambda: (False, '')
clock = {'t': 1000000.0}
agent.time = types.SimpleNamespace(time=lambda: clock['t'], strftime=time.strftime, localtime=time.localtime)

smi['out'] = '0, NVIDIA GeForce RTX 5070, 12227, 500\n'
ffmpeg_rc['v'] = 0
assert [g['id'] for g in agent.gpu_info()] == ['0', 'cpu']
assert agent.nvenc_status() == (True, '') and len(runs) == 1
clock['t'] += 300
agent.nvenc_status()
assert len(runs) == 1, 'un test reussi vaut 10 minutes'

# le pilote plante : nvidia-smi ne renvoie plus rien
smi['out'] = ''
ffmpeg_rc['v'] = 1
assert [g['id'] for g in agent.gpu_info()] == ['cpu']
assert any('plus visible' in m for m in logs)
clock['t'] += 400
assert agent.nvenc_status()[0] is False and len(runs) == 2
clock['t'] += 30
agent.nvenc_status()
assert len(runs) == 2
clock['t'] += 31
agent.nvenc_status()
assert len(runs) == 3, 'un echec est refait au bout d une minute'
assert 'plus visible' in agent.nvenc_status()[1], 'hors Windows : la carte vue auparavant est signalee'
ok('test NVENC : 10 min apres un succes, 1 min apres un echec ; carte disparue signalee')

# la carte revient : test refait tout de suite
smi['out'] = '0, NVIDIA GeForce RTX 5070, 12227, 500\n'
ffmpeg_rc['v'] = 0
agent.gpu_info()
assert agent.nvenc_status() == (True, '') and len(runs) == 4
assert any('de nouveau visible' in m for m in logs)
ok('carte revenue : NVENC reteste aussitot')

# ------------------------------------------------------------------ Windows : pilote plante, relance
agent.os = types.SimpleNamespace(name='nt', path=os.path)
smi['out'] = ''
ffmpeg_rc['v'] = 1
agent.gpu_info()
pnp['out'] = 'PCI\\VEN_10DE&DEV_2F04\\4&1|NVIDIA GeForce RTX 5070|Error|43\n'
agent.BUSY.add('0')      # un encodage NVIDIA en cours : pas de relance
clock['t'] += 3600
err = agent.nvenc_status()[1]
assert 'code 43' in err and 'redemarrer le PC' in err and restarts == [], err
agent.BUSY.clear()
clock['t'] += 121
err = agent.nvenc_status()[1]
assert len(restarts) == 1 and restarts[0] == ['pnputil', '/restart-device', 'PCI\\VEN_10DE&DEV_2F04\\4&1'], restarts
assert 'relance du pilote faite' in err, err
clock['t'] += 121
err = agent.nvenc_status()[1]
assert len(restarts) == 1 and 'nouvel essai de relance' in err, 'au plus une relance par heure'
clock['t'] += 3600
agent.nvenc_status()
assert len(restarts) == 2
ok('Windows : pilote plante (code 43) relance, une fois par heure au plus, jamais pendant un encodage NVIDIA')

pnp['out'] = 'PCI\\VEN_10DE&DEV_2F04\\4&1|NVIDIA GeForce RTX 5070|OK|0\n'
clock['t'] += 121
err = agent.nvenc_status()[1]
assert 'presente mais nvidia-smi ne repond pas' in err and len(restarts) == 2, err
pnp['out'] = ''
clock['t'] += 121
assert 'plus visible' in agent.nvenc_status()[1]
ok('Windows : carte presente sans nvidia-smi, ou disparue : raison claire')

print('tests carte NVIDIA perdue : OK')
