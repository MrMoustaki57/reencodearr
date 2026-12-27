"""Hub 1.45.1 / agent 1.18.1 : les sous-titres ARIB (TV japonaise) et DVB des .ts sont gardes dans le MKV.
Seul ce que ffmpeg ne sait pas ecrire (teletexte) reste ignore, et une piste vraiment perdue est toujours refusee.

Lancer depuis le dossier du projet : python tests/test_soustitres_1451.py
"""
import json
import os
import shutil
import struct
import subprocess
import sys
import tempfile
import types

TMP = tempfile.mkdtemp(prefix='rh-1451-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import jobs, library  # noqa: E402

agent.log = lambda *a: None
agent.CFG['ffmpeg'] = shutil.which('ffmpeg') or 'ffmpeg'
real_run = subprocess.run

assert agent.NON_MKV_SUBS == library.NON_MKV_SUBS, 'meme regle cote agent et cote hub'

TS = [{'index': 0, 'codec_type': 'data', 'codec_name': 'epg'},
      {'index': 1, 'codec_type': 'video', 'codec_name': 'mpeg2video', 'avg_frame_rate': '30000/1001'},
      {'index': 2, 'codec_type': 'audio', 'codec_name': 'aac'}]


def sub(name, i=3):
    return {'index': i, 'codec_type': 'subtitle', 'codec_name': name}


def summ(*subs):
    return library.summarize({'streams': TS + list(subs), 'format': {'duration': '1400'}})


def ok(a, b):
    return a['subs'] == jobs._subs_out(a, b)


for name in ('arib_caption', 'dvb_subtitle'):
    agent.subprocess.run = lambda cmd, **k: types.SimpleNamespace(
        returncode=0, stdout=json.dumps({'streams': TS + [sub(name)]}), stderr='')
    assert agent.stream_maps('x.ts', {}) == ['-map', '0:1', '-map', '0:2', '-map', '0:3'], name
    assert summ(sub(name))['subs'] == 1, name
agent.subprocess.run = real_run
print('  ok  : sous-titres ARIB et DVB copies par l agent et comptes par le hub')

# le ffprobe du hub dit « unknown » pour l'ARIB d'un MKV
arib = summ(sub('arib_caption'))
assert ok(arib, summ(sub('unknown'))) and ok(arib, summ(sub(None))) and ok(arib, summ(sub('arib_caption')))
assert not ok(arib, summ()), 'agent plus ancien qui retire la piste : refuse, l original est garde'
two = summ(sub('arib_caption'), sub('subrip', 4))
assert ok(two, summ(sub('unknown'), sub('subrip', 4)))
assert not ok(two, summ(sub('unknown'))), 'le vrai sous-titre a disparu'
assert not ok(two, summ(sub('unknown'), sub('unknown', 4))), 'une piste sans nom ne remplace pas un srt'
assert not ok(summ(sub('subrip')), summ(sub('unknown')))
assert ok(summ(sub('unknown')), summ()), 'codec inconnu a la source : ignore, comme avant'
print('  ok  : controle du hub : ARIB sans nom accepte, piste perdue refusee')


# vrai fichier : sous-titre DVB dans un .ts (image PGS convertie), copie en MKV avec les pistes choisies par l'agent
def seg(t, kind, d):
    return b'PG' + struct.pack('>IIBH', int(t * 90000), 0, kind, len(d)) + d


def picture(t, n):
    win = bytes([1, 0]) + struct.pack('>HHHH', 100, 500, 60, 20)
    rle = (bytes([0, 0x80 | 60, 1]) + b'\0\0') * 20
    obj = struct.pack('>HH', 60, 20) + rle
    return (seg(t, 0x16, struct.pack('>HHBHBBBBHBBHH', 720, 576, 0x10, n, 0x80, 0, 0, 1, 0, 0, 0, 100, 500))
            + seg(t, 0x17, win) + seg(t, 0x14, bytes([0, 0, 1, 235, 128, 128, 255]))
            + seg(t, 0x15, struct.pack('>HBB', 0, 0, 0xC0) + struct.pack('>I', len(obj))[1:] + obj) + seg(t, 0x80, b'')
            + seg(t + 1, 0x16, struct.pack('>HHBHBBBB', 720, 576, 0x10, n + 1, 0, 0, 0, 0)) + seg(t + 1, 0x17, win)
            + seg(t + 1, 0x80, b''))


sup, ts, mkv = (os.path.join(TMP, x) for x in ('a.sup', 'a.ts', 'a.mkv'))
with open(sup, 'wb') as f:
    f.write(b''.join(picture(1 + 2 * i, 2 * i) for i in range(3)))
ff = [agent.CFG['ffmpeg'], '-v', 'error', '-y']
subprocess.run(ff + ['-f', 'lavfi', '-i', 'testsrc=s=720x576:r=25:d=8', '-f', 'lavfi', '-i', 'sine=d=8', '-i', sup,
                     '-map', '0', '-map', '1', '-map', '2', '-c:v', 'mpeg2video', '-c:a', 'mp2', '-c:s', 'dvbsub', ts],
               check=True, stderr=subprocess.DEVNULL)
maps = agent.stream_maps(ts, {})
subprocess.run(ff + ['-i', ts] + maps + ['-c', 'copy', mkv], check=True, stderr=subprocess.DEVNULL)


def packets(path):
    out = subprocess.run([agent.ffprobe_path(), '-v', 'error', '-select_streams', 's', '-show_entries',
                          'packet=data_hash', '-show_data_hash', 'md5', '-of', 'json', path],
                         check=True, capture_output=True, text=True).stdout
    return [p['data_hash'] for p in json.loads(out)['packets']]


a, b = library.summarize(library.ffprobe(ts)), library.summarize(library.ffprobe(mkv))
assert a['subs'] == b['subs'] == 1 and ok(a, b), (a, b)
assert packets(ts) and packets(ts) == packets(mkv), 'sous-titres identiques'
shutil.rmtree(TMP, ignore_errors=True)
print('  ok  : vrai .ts avec sous-titre DVB : piste copiee a l identique dans le MKV')
print('tests hub 1.45.1 : OK')
