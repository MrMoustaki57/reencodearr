"""Hub 1.42.1 / agent 1.17.1 (echecs du 08/12) :
  - sous-titres qu'un MKV ne peut pas contenir (teletexte) : ignores par l'agent ET par le controle du hub
    (les ARIB des .ts japonais sont gardes depuis 1.45.1, voir test_soustitres_1451.py) ;
  - jaquette (cover.png) jamais encodee comme 2e piste video, meme quand ffprobe echoue sur l'agent (Barnaby) ;
  - image d'origine illisible (« Invalid NAL unit », « broken header ») : categorie « source abimee ».

Lancer depuis le dossier du projet : python tests/test_correctifs_1421.py
"""
import json
import os
import subprocess
import sys
import tempfile
import types

TMP = tempfile.mkdtemp(prefix='rh-1421-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import jobs, library  # noqa: E402

agent.log = lambda *a: None
agent.CFG['ffmpeg'] = 'ffmpeg'

# enregistrement TV .ts : epg, mpeg2video, aac, teletexte
TS = [{'index': 0, 'codec_type': 'data', 'codec_name': 'epg'},
      {'index': 1, 'codec_type': 'video', 'codec_name': 'mpeg2video', 'avg_frame_rate': '30000/1001'},
      {'index': 2, 'codec_type': 'audio', 'codec_name': 'aac'},
      {'index': 3, 'codec_type': 'subtitle', 'codec_name': 'dvb_teletext'}]
src = library.summarize({'streams': TS, 'format': {'duration': '1400'}})
out = library.summarize({'streams': TS[1:3], 'format': {'duration': '1400'}})
assert src['subs'] == 0 == out['subs'], 'teletexte non compte par le hub'
agent.subprocess.run = lambda cmd, **k: types.SimpleNamespace(returncode=0, stdout=json.dumps({'streams': TS}),
                                                              stderr='')
maps = agent.stream_maps('x.ts', {})
assert maps == ['-map', '0:1', '-map', '0:2'], maps
srt = dict(TS[3], codec_name='subrip')
agent.subprocess.run = lambda cmd, **k: types.SimpleNamespace(returncode=0, stdout=json.dumps({'streams': TS[:3] + [srt]}),
                                                              stderr='')
assert agent.stream_maps('x.ts', {}) == ['-map', '0:1', '-map', '0:2', '-map', '0:3'], 'un vrai sous-titre reste'
print('  ok  : teletexte ignore par l agent et par le controle du hub, les autres gardes')


def boom(cmd, **k):
    raise subprocess.TimeoutExpired(cmd, k.get('timeout'))


calls = []
agent.subprocess.run = lambda cmd, **k: calls.append(k['timeout']) or boom(cmd, **k)
maps = agent.stream_maps('barnaby.mkv', {})
assert calls == [120, 240], 'second essai plus long'
assert maps[:2] == ['-map', '0:V'], 'sans ffprobe : videos sans les jaquettes'
print('  ok  : ffprobe trop lent : second essai, puis repli qui ne copie jamais la jaquette (0:V)')

for e in ('ffmpeg a echoue : [h264 @ 0x1] Invalid NAL unit size (1234 > 99)', '[in#0] stream 1, missing mandatory atoms, broken header',
          'ffmpeg a echoue : [mpeg2video @ 0x2] Invalid frame dimensions 0x0'):
    assert jobs.cause_of(e) == 'damaged', e
assert jobs.cause_of('erreur au decodage du resultat : Invalid NAL unit size') == 'check', 'le resultat, pas la source'
assert jobs.cause_of('ffmpeg a echoue : [hevc_nvenc] OpenEncodeSessionEx failed: out of memory') == 'gpu'
print('  ok  : image d origine illisible : categorie « source abimee » (bouton Retelecharger)')
print('tests hub 1.42.1 : OK')
