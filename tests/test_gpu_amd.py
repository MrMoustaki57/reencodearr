"""GPU AMD et VAAPI (hub 1.19.0 / agent 1.9.0) :
  - Linux : slot 'vaapi' (AMD, ou Intel quand Quick Sync manque), Quick Sync reste prioritaire sur un GPU Intel ;
  - Windows : slot 'amf' (hevc_amf) ;
  - commandes ffmpeg (decodage materiel ou logiciel, QP constant), controle du decodage ;
  - le hub garde l'etat VAAPI/AMF declare par l'agent et borne le reglage amd_qp.

Aucun GPU AMD n'est necessaire. Lancer depuis le dossier du projet : python tests/test_gpu_amd.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-amd-')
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
real_run, real_os = subprocess.run, agent.os
works, seen = {}, []


def fake_status(enc, pre=(), vf=()):
    seen.append((enc, list(pre), list(vf)))
    return works.get(enc, False), '' if works.get(enc) else 'echec'


agent.encoder_status = fake_status
agent.subprocess.run = lambda *a, **k: types.SimpleNamespace(stdout='', returncode=1)      # pas de nvidia-smi
render = os.path.join(TMP, 'renderD128')
open(render, 'w').close()
agent.RENDER = render

works.update(hevc_vaapi=True)
ids = [g['id'] for g in agent.gpu_info()]
assert ids == ['vaapi', 'cpu'], ids
enc, pre, vf = [s for s in seen if s[0] == 'hevc_vaapi'][-1]
assert pre == ['-vaapi_device', render] and vf == ['-vf', 'format=nv12,hwupload'], (pre, vf)
info = agent.host_info()
assert info['vaapi'] is True and info['amf'] is False and 'nvenc' not in info, info
assert agent.slot_ok('vaapi')
ok('Linux, GPU AMD : slot vaapi (test sur le vrai peripherique), aucune alerte NVENC')

works.update(hevc_qsv=True)
assert [g['id'] for g in agent.gpu_info()] == ['qsv', 'cpu'], 'GPU Intel : Quick Sync plutot que VAAPI'
works.update(hevc_qsv=False)
os.remove(render)
assert [g['id'] for g in agent.gpu_info()] == ['cpu'] and not agent.slot_ok('vaapi')
assert agent.vaapi_status() == (False, '%s absent' % render)
ok('Quick Sync prioritaire sur un GPU Intel ; sans /dev/dri, pas de slot vaapi')

# Windows : AMF (os.name simule)
agent.os = types.SimpleNamespace(name='nt', path=os.path, environ=os.environ)
works.update(hevc_amf=True)
ids = [g['id'] for g in agent.gpu_info()]
assert ids == ['amf', 'cpu'], ids
assert agent.slot_ok('amf') and agent.vaapi_status()[0] is False
agent.os = real_os
assert agent.amf_status() == (False, 'AMF : Windows seulement')
ok('Windows, GPU AMD : slot amf ; VAAPI jamais tente sous Windows ni AMF sous Linux')
agent.subprocess.run = real_run

# ------------------------------------------------------------------ commandes
q = dict(db.DEFAULTS['quality'])
assert q['amd_qp'] == 24
agent.stream_maps = lambda src, info=None: ['-map', '0:0']
c = agent.build_cmd({'quality': q, 'video_kbps': 5000}, 'vaapi', 'in.mkv', 'out.mkv', True)
assert c[c.index('-hwaccel') + 1] == 'vaapi' and c[c.index('-hwaccel_device') + 1] == render, c
assert c[c.index('-hwaccel_output_format') + 1] == 'vaapi' and c[c.index('-c:v:0') + 1] == 'hevc_vaapi', c
assert c[c.index('-rc_mode') + 1] == 'CQP' and c[c.index('-qp') + 1] == '24' and '-maxrate' not in c, c
sw = agent.build_cmd({'quality': dict(q, amd_qp=20)}, 'vaapi', 'in.mkv', 'out.mkv', False)
assert '-hwaccel' not in sw and sw[sw.index('-vaapi_device') + 1] == render, sw
assert sw[sw.index('-filter:v:0') + 1] == 'format=nv12|vaapi,hwupload' and '-vf' not in sw, \
    'filtre sur la seule video encodee (les autres videos sont copiees)'
assert sw[sw.index('-qp') + 1] == '20'
a = agent.build_cmd({'quality': q}, 'amf', 'in.mkv', 'out.mkv', True)
assert a[a.index('-hwaccel') + 1] == 'd3d11va' and a[a.index('-c:v:0') + 1] == 'hevc_amf', a
assert a[a.index('-rc') + 1] == 'cqp' and a[a.index('-qp_i') + 1] == '24' and a[a.index('-qp_p') + 1] == '24', a
assert '-hwaccel' not in agent.build_cmd({'quality': q}, 'amf', 'in.mkv', 'out.mkv', False)
ok('commandes hevc_vaapi (materiel / logiciel) et hevc_amf, QP constant')

cmds = []
agent.subprocess.run = lambda cmd, **k: cmds.append(cmd) or types.SimpleNamespace(returncode=0, stderr='')
agent.check_decode('out.mkv', 'vaapi')
agent.check_decode('out.mkv', 'amf')
assert cmds[0][cmds[0].index('-hwaccel') + 1] == 'vaapi' and render in cmds[0], cmds[0]
assert cmds[1][cmds[1].index('-hwaccel') + 1] == 'd3d11va', cmds[1]
agent.subprocess.run = real_run
ok('controle du decodage en VAAPI et D3D11')

ff = shutil.which('ffmpeg')
if ff and 'hevc_vaapi' in real_run([ff, '-hide_banner', '-encoders'], capture_output=True, text=True).stdout:
    h = real_run([ff, '-hide_banner', '-h', 'encoder=hevc_vaapi'], capture_output=True, text=True).stdout
    assert '-rc_mode' in h and '-qp ' in h and 'CQP' in h, h
    ok('options -rc_mode CQP et -qp connues de hevc_vaapi (GPU absent ici : seule leur existence est verifiee)')
else:
    print('  --  : ffmpeg sans hevc_vaapi, verification des options sautee')

# ------------------------------------------------------------------ hub
ci = main._clean_info({'vaapi': True, 'amf': False, 'gpus': [{'id': 'vaapi', 'name': 'AMD (VAAPI)'}]})
assert ci['vaapi'] is True and ci['amf'] is False
assert 'amf' not in main._clean_info({'amf': 'oui'})
assert main._clean_settings({'quality': {'amd_qp': 99}})['quality']['amd_qp'] == 51
assert main._clean_settings({'quality': {'amd_qp': 0}})['quality']['amd_qp'] == 1
ok('hub : etat VAAPI/AMF de l agent et reglage amd_qp borne')

shutil.rmtree(TMP, ignore_errors=True)
print('TOUT EST OK')
