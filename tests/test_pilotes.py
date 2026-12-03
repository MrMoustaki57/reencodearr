"""Pilote NVIDIA trop ancien pour le ffmpeg de l'agent (agent 1.6.1) : le message de l'onglet Hosts dit quoi faire
(ffmpeg 8.x de BtbN : pilote 570 ou plus ; sinon jellyfin-ffmpeg 7).

Lancer depuis le dossier du projet : python tests/test_pilotes.py
"""
import os
import sys
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

agent.CFG.update(ffmpeg='ffmpeg')
stderr = ('[hevc_nvenc @ 0x1] Driver does not support the required nvenc API version. Required: 13.0 Found: 12.2\n'
          '[hevc_nvenc @ 0x1] The minimum required Nvidia driver for nvenc is 570.0 or newer\n'
          'Error while opening encoder\n')


def fake_run(cmd, **k):
    if cmd[0] == 'nvidia-smi':
        return types.SimpleNamespace(stdout='550.163.01\n', returncode=0, stderr='')
    if '-encoders' in cmd:
        return types.SimpleNamespace(stdout=' V....D hevc_nvenc  NVIDIA NVENC hevc encoder\n', returncode=0, stderr='')
    return types.SimpleNamespace(stdout='', returncode=1, stderr=stderr)


agent.subprocess.run = fake_run
ok, err = agent.nvenc_status()
assert not ok and err.startswith('pilote NVIDIA 550.163.01 trop ancien') and '570.0' in err and len(err) <= 200, err
print('  ok  : pilote trop ancien : message clair avec la version installee et la version requise')

assert agent.driver_hint('No capable devices found') == 'No capable devices found'
print('  ok  : autres erreurs NVENC inchangees')
print('TOUT EST OK')
