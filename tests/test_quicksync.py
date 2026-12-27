"""GPU Intel Quick Sync (hub 1.15.0 / agent 1.6.0) :
  - l'agent propose un slot 'qsv' quand hevc_qsv encode vraiment une image, et ne signale pas NVENC en panne sur une
    machine sans NVIDIA ;
  - commande ffmpeg : decodage qsv, hevc_qsv en qualite constante (ICQ), controle du decodage en qsv ;
  - le hub garde l'etat Quick Sync declare par l'agent et borne les nouveaux reglages.

La partie ffmpeg (options acceptees par hevc_qsv) est sautee si ffmpeg n'a pas cet encodeur. Aucun GPU Intel n'est
necessaire : les options sont verifiees avant l'ouverture du GPU.
Lancer depuis le dossier du projet : python tests/test_quicksync.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-qsv-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import db, main  # noqa: E402

agent.CFG.update(dir=TMP, hub='http://hub', token='t', ffmpeg=shutil.which('ffmpeg') or 'ffmpeg')
agent.log = lambda msg: None


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ detection
real_run, real_status = subprocess.run, agent.encoder_status
works = {}
agent.encoder_status = lambda enc, **k: (works.get(enc, False), '' if works.get(enc) else 'echec')
agent.subprocess.run = lambda *a, **k: types.SimpleNamespace(stdout='', returncode=1)      # pas de nvidia-smi

works.update(hevc_qsv=True)
ids = [g['id'] for g in agent.gpu_info()]
assert ids == ['qsv', 'cpu'], ids
info = agent.host_info()
assert info['qsv'] is True and 'nvenc' not in info, info
ok('portable Intel sans NVIDIA : slot qsv, aucune alerte NVENC')

works.update(hevc_qsv=False)
assert [g['id'] for g in agent.gpu_info()] == ['cpu']
info = agent.host_info()
assert info['qsv'] is False and info['nvenc'] is False, info
ok('ni NVIDIA ni Intel : CPU seul, NVENC signale en panne comme avant')

agent.subprocess.run = lambda *a, **k: types.SimpleNamespace(stdout='0, RTX 3060, 12288, 100\n', returncode=0)
works.update(hevc_qsv=True, hevc_nvenc=True)
assert [g['id'] for g in agent.gpu_info()] == ['0', 'qsv', 'cpu']
assert agent.host_info()['nvenc'] is True
assert agent.slot_ok('qsv') and agent.slot_ok('0') and agent.slot_ok('cpu')
works.update(hevc_nvenc=False)
assert agent.slot_ok('qsv') and not agent.slot_ok('0')
ok('NVIDIA + Intel : les deux slots, chacun selon son propre encodeur')
agent.subprocess.run = real_run

# ------------------------------------------------------------------ commande ffmpeg
q = dict(db.DEFAULTS['quality'])
agent.stream_maps = lambda src, info=None: ['-map', '0:0']
cmd = agent.build_cmd({'quality': q, 'video_kbps': 5000}, 'qsv', 'in.mkv', 'out.mkv', True)
assert cmd[cmd.index('-hwaccel') + 1] == 'qsv' and cmd[cmd.index('-c:v:0') + 1] == 'hevc_qsv', cmd
assert cmd[cmd.index('-global_quality') + 1] == '25' and cmd[cmd.index('-preset') + 1] == 'slow', cmd
assert '-maxrate' not in cmd and 'cuda' not in cmd and '-gpu' not in cmd, cmd
sw = agent.build_cmd({'quality': q}, 'qsv', 'in.mkv', 'out.mkv', False)
assert '-hwaccel' not in sw and 'hevc_qsv' in sw
# NVENC : options testees sur la carte (Pascal : ni B-frames ni AQ temporelle en HEVC)
pascal = {(): True, ('-bf', '3', '-b_ref_mode', 'middle'): False, ('-temporal-aq', '1'): False}
agent._nvenc_try = lambda gpu, extra: pascal[tuple(extra)]
old = agent.build_cmd({'quality': q}, '7', 'in.mkv', 'out.mkv', True)
assert old[old.index('-bf') + 1] == '0' and '-temporal-aq' not in old and '-b_ref_mode' not in old, old
pascal[()] = False                                  # NVENC indisponible : aucune conclusion, rien n'est garde
assert agent.nvenc_caps('8') == {'bframes': True, 'temporal_aq': True} and '8' not in agent._NVENC_CAPS
agent._nvenc_try = lambda gpu, extra: True
nv = agent.build_cmd({'quality': q}, '0', 'in.mkv', 'out.mkv', True)
assert nv[nv.index('-bf') + 1] == '3' and '-temporal-aq' in nv, nv
assert 'hevc_nvenc' in nv and nv[nv.index('-hwaccel') + 1] == 'cuda'
ok('commande Quick Sync (decodage materiel ou logiciel) ; NVENC sans B-frames ni AQ temporelle sur Pascal')

seen = []
real_guarded = agent.run_guarded
agent.run_guarded = lambda cmd, gpu='': seen.append(cmd) or types.SimpleNamespace(returncode=0, stderr='')
assert agent.check_decode('out.mkv', 'qsv') is None
assert seen[0][seen[0].index('-hwaccel') + 1] == 'qsv' and '-hwaccel_device' not in seen[0], seen
agent.run_guarded = real_guarded
ok('controle du decodage en Quick Sync')

ff = shutil.which('ffmpeg')
if ff and 'hevc_qsv' in real_run([ff, '-hide_banner', '-encoders'], capture_output=True, text=True).stdout:
    agent.CFG['ffmpeg'] = ff
    for preset in ('veryfast', 'slow', 'veryslow'):
        q2 = dict(q, qsv_preset=preset)
        c = agent.build_cmd({'quality': q2}, 'qsv', 'in.mkv', '-', False)
        i = c.index('-c:v:0')
        p = real_run([ff, '-v', 'error', '-nostdin', '-f', 'lavfi', '-i', 'color=c=black:s=256x256', '-frames:v', '1']
                     + c[i:c.index('-max_muxing_queue_size')] + ['-f', 'null', '-'], capture_output=True, text=True)
        assert 'Error setting option' not in p.stderr and 'Unrecognized option' not in p.stderr, p.stderr
    ok('options hevc_qsv acceptees par ffmpeg (GPU absent ici : seule leur syntaxe est verifiee)')
else:
    print('  --  : ffmpeg sans hevc_qsv, verification des options sautee')

# ------------------------------------------------------------------ hub
assert main._clean_info({'qsv': True, 'gpus': [{'id': 'qsv', 'name': 'Intel Quick Sync'}]})['qsv'] is True
assert 'qsv' not in main._clean_info({'qsv': 'oui'})
b = main._clean_settings({'quality': {'qsv_quality': 99, 'qsv_preset': 'turbo'}})
assert b['quality'] == {'qsv_quality': 51, 'qsv_preset': 'slow'}, b
assert main._clean_settings({'quality': {'qsv_quality': 0}})['quality']['qsv_quality'] == 1
ok('hub : etat Quick Sync de l agent et reglages bornes')

shutil.rmtree(TMP, ignore_errors=True)
print('TOUT EST OK')
