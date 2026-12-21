"""Pilote NVIDIA plante qui bloque nvidia-smi (agent 1.17.3) :
  - le heartbeat n'attend plus la detection du materiel plus de PROBE_WAIT s : le PC reste en ligne dans le hub,
    avec la version de l'agent (mise a jour possible) et « GPU en panne » (nvenc False + raison) ;
  - une seule detection a la fois : pas de nvidia-smi empiles tant que le premier est bloque ;
  - sous Windows, apres PROBE_RESCUE s, le diagnostic du Gestionnaire de peripheriques (relance du pilote) est lance ;
  - quand nvidia-smi repond de nouveau, la detection normale reprend toute seule.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_gpu_bloque.py
"""
import os
import sys
import threading
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

logs = []
agent.log = logs.append
agent.CFG['ffmpeg'] = 'ffmpeg'
agent.qsv_status = agent.amf_status = agent.vaapi_status = lambda: (False, '')

release = threading.Event()
release.set()
smi_calls = []
rescues = []


def fake_run(cmd, **kw):
    if cmd[0] == 'nvidia-smi':
        smi_calls.append(cmd)
        release.wait()          # pilote plante : nvidia-smi ne rend jamais la main
        return types.SimpleNamespace(stdout='0, NVIDIA GeForce RTX 5070, 12227, 500\n', stderr='', returncode=0)
    if '-encoders' in cmd:
        return types.SimpleNamespace(stdout='hevc_nvenc', stderr='', returncode=0)
    return types.SimpleNamespace(stdout='', stderr='', returncode=0)


agent.subprocess = types.SimpleNamespace(run=fake_run)
agent.nvidia_lost = lambda: rescues.append(1) or ''

# ------------------------------------------------------------------ tout va bien
info = agent.current_info(wait=5)
assert info['nvenc'] is True and info['version'] == agent.VERSION, info
assert [g['id'] for g in info['gpus']] == ['0', 'cpu']
print('  ok  : detection normale, NVENC oui')

# ------------------------------------------------------------------ nvidia-smi bloque
release.clear()
n = len(smi_calls)
t0 = time.time()
info = agent.current_info(wait=0.5)
assert time.time() - t0 < 3, 'le heartbeat ne doit pas rester bloque'
assert info['nvenc'] is False and 'detection du GPU bloquee' in info['nvenc_error'], info
assert info['version'] == agent.VERSION and info['self_update'] is True
assert [g['id'] for g in info['gpus']] == ['0', 'cpu'], 'la derniere detection connue est gardee'
print('  ok  : nvidia-smi bloque -> heartbeat en moins de 3 s, « GPU en panne », version toujours envoyee')

for _ in range(3):
    agent.current_info(wait=0.2)
assert len(smi_calls) == n + 1, 'une seule detection a la fois (%d appels)' % (len(smi_calls) - n)
print('  ok  : un seul nvidia-smi bloque, pas d empilement')

# ------------------------------------------------------------------ secours Windows apres PROBE_RESCUE
real_name = agent.os.name
agent.os = types.SimpleNamespace(**{k: getattr(os, k) for k in dir(os) if not k.startswith('__')})
agent.os.name = 'nt'
agent._PROBE['since'] -= agent.PROBE_RESCUE + 1
agent.current_info(wait=0.2)
time.sleep(0.2)
assert rescues, 'le diagnostic / relance du pilote doit etre lance'
agent.os = os
print('  ok  : Windows, bloque depuis plus de %d s -> diagnostic et relance du pilote' % agent.PROBE_RESCUE)

# ------------------------------------------------------------------ le pilote revient
release.set()
agent._PROBE['thread'].join(5)
info = agent.current_info(wait=5)
assert info['nvenc'] is True and not info.get('nvenc_error'), info
assert any('de nouveau normale' in m for m in logs), logs
print('  ok  : pilote revenu -> detection normale, reprise automatique')
print('OK')
