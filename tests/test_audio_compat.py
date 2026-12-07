"""Piste audio compatible (hub 1.34.0 / agent 1.16.0) :
  - une langue qui n'a que du DTS ou du TrueHD recoit une piste E-AC3 en plus ; une langue qui a deja une piste
    lisible (AAC, AC3, E-AC3...) n'en recoit pas ; les pistes d'origine sont toutes gardees, dans le meme ordre ;
  - meme regle cote agent et cote hub ; le hub accepte le resultat d'un ancien agent (sans piste ajoutee) et refuse
    une piste en trop, une langue fausse ou un mauvais format ;
  - encodage reel avec ffmpeg (si present) : 7.1 ramene en 5.1, piste non par defaut, langue et titre.

Lancer depuis le dossier du projet : python tests/test_audio_compat.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-audio-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import db, jobs, library  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))


def ok(msg):
    print('  ok  :', msg)


def a(codec, lang=None, ch=6):
    return {'codec_type': 'audio', 'codec_name': codec, 'channels': ch, 'tags': {'language': lang} if lang else {}}


CASES = [
    ([a('dts', 'eng'), a('truehd', 'fre')], [0, 1]),
    ([a('truehd', 'eng'), a('ac3', 'eng'), a('dts', 'fre')], [2]),          # anglais deja lisible
    ([a('aac', 'eng'), a('eac3', 'fre')], []),
    ([a('dts', 'eng'), a('dts', 'eng', 2)], [0]),                             # une seule par langue
    ([a('dts'), a('flac', 'jpn')], [0]),                                      # sans langue : « und »
    ([], []),
]
for audio, want in CASES:
    assert agent.compat_plan(audio) == library.compat_plan(audio) == want, (audio, want)
ok('regle identique agent / hub : une piste par langue qui n a que du DTS ou du TrueHD')

args = agent.compat_args([a('dts', 'eng', 8), a('aac', 'fre', 2), a('truehd', 'ger', 2)], [0, 2], {'bitrate_kbps': 640})
s = ' '.join(args)
assert '-c:a:3 eac3 -b:a:3 640k' in s and '-ac:a:3 6' in s and 'language=eng' in s and '-disposition:a:3 0' in s
assert '-c:a:4 eac3 -b:a:4 256k' in s and '-ac:a:4' not in s and 'language=ger' in s, s
ok('options : numerotees apres les pistes d origine, 7.1 ramene en 5.1, stereo a 256k, jamais par defaut')


def summ(codecs_langs, compat=None):
    au = [a(c, l) for c, l in codecs_langs]
    return {'audio': len(au), 'alangs': [l for _, l in codecs_langs], 'acodecs': [c for c, _ in codecs_langs],
            'compat': library.compat_plan(au) if compat is None else compat}


src = summ([('dts', 'eng'), ('aac', 'fre'), ('truehd', 'ger')])
assert jobs._audio_check(src, summ([('dts', 'eng'), ('aac', 'fre'), ('truehd', 'ger')])) is None, 'ancien agent'
assert jobs._audio_check(src, summ([('dts', 'eng'), ('aac', 'fre'), ('truehd', 'ger'), ('eac3', 'eng'),
                                    ('eac3', 'ger')])) is None
assert 'nombre' in jobs._audio_check(src, summ([('dts', 'eng'), ('aac', 'fre'), ('truehd', 'ger'), ('eac3', 'eng')]))
assert 'langues' in jobs._audio_check(src, summ([('dts', 'eng'), ('aac', 'fre'), ('truehd', 'ger'), ('eac3', 'ger'),
                                                 ('eac3', 'eng')]))
assert 'format' in jobs._audio_check(src, summ([('dts', 'eng'), ('aac', 'fre'), ('truehd', 'ger'), ('aac', 'eng'),
                                                ('aac', 'ger')]))
assert 'langues' in jobs._audio_check(src, summ([('aac', 'fre'), ('dts', 'eng'), ('truehd', 'ger')])), 'ordre'
plain = summ([('aac', 'eng')])
assert 'nombre' in jobs._audio_check(plain, summ([('aac', 'eng'), ('eac3', 'eng')])), 'rien de prevu'
assert jobs._audio_check(summ([('aac', 'fre')]), summ([('aac', 'fra')])) is None, 'fre = fra'
assert jobs._audio_check({'audio': 1, 'alangs': ['eng']}, {'audio': 1, 'alangs': ['eng']}) is None, 'ancien sondage'
ok('controle du hub : resultat d un ancien agent accepte ; piste en trop, langue, ordre ou format faux refuses')

# balise « LANGUAGE » en majuscules (The Blacklist S01, hub 1.37.1) : la langue est lue, sans tenir compte de la casse
up = [dict(a('dts'), tags={'title': 'Surround', 'LANGUAGE': 'fre'}), dict(a('dts'), tags={'LANGUAGE': 'eng'})]
assert agent.compat_plan(up) == library.compat_plan(up) == [0, 1]
assert agent.stream_lang(up[0]) == library.stream_lang(up[0]) == 'fre'
assert library.stream_lang({'tags': {'language': 'und', 'LANGUAGE': 'eng'}}) == 'eng'
assert library.stream_lang({'tags': {'language': 'fre', 'LANGUAGE': 'eng'}}) == 'fre'
assert library.stream_lang({}) is None
sa = library.summarize({'streams': [{'codec_type': 'video', 'codec_name': 'h264'}] + up, 'format': {}})
assert sa['alangs'] == ['fre', 'eng'] and sa['compat'] == [0, 1], sa
sb = summ([('dts', 'fre'), ('dts', 'eng'), ('eac3', 'fre'), ('eac3', 'eng')])
assert jobs._audio_check(sa, sb) is None
assert jobs._audio_check(sa, summ([('dts', 'fre'), ('dts', 'eng'), ('eac3', 'und')], compat=[0])) is not None
args = ' '.join(agent.compat_args(up, [0, 1], {}))
assert 'language=fre' in args and 'language=eng' in args, args
ok('balise LANGUAGE en majuscules lue cote hub et agent')

ff = shutil.which('ffmpeg')
if not ff or not shutil.which('ffprobe'):
    print('  --  : ffmpeg absent, encodage reel saute')
else:
    agent.CFG.update(dir=TMP, hub='http://hub', token='t', ffmpeg=ff)
    agent.log = lambda msg: None
    src_f, out = os.path.join(TMP, 'src.mkv'), os.path.join(TMP, 'out.mkv')
    subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=d=2:s=160x120',
                    '-f', 'lavfi', '-i', 'sine=d=2:sample_rate=48000', '-f', 'lavfi', '-i', 'sine=d=2:f=880',
                    '-filter_complex', '[1:a]pan=5.1|c0=c0|c1=c0|c2=c0|c3=c0|c4=c0|c5=c0[a71]',
                    '-map', '0:v', '-map', '[a71]', '-map', '2:a', '-c:v', 'libx264',
                    '-c:a:0', 'truehd', '-c:a:1', 'aac', '-strict', '-2',
                    '-metadata:s:a:0', 'language=eng', '-metadata:s:a:1', 'language=fre',
                    '-disposition:a:0', 'default', src_f], check=True)
    for compat, want_audio in (({'enabled': True, 'bitrate_kbps': 640}, 3), ({'enabled': False}, 2), ({}, 2)):
        job = {'quality': {'cpu_preset': 'ultrafast', 'cpu_crf': 30}, 'audio_compat': compat}
        cmd = agent.build_cmd(job, 'cpu', src_f, out, False)
        p = subprocess.run(cmd, capture_output=True, text=True)
        assert p.returncode == 0, p.stderr[-400:]
        sa, sb = library.summarize(library.ffprobe(src_f)), library.summarize(library.ffprobe(out))
        assert sb['audio'] == want_audio, (compat, sb)
        assert jobs._audio_check(sa, sb) is None, (sa, sb)
    st = [s for s in json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', out],
                                               capture_output=True, text=True).stdout)['streams']]
    au = [s for s in st if s['codec_type'] == 'audio']
    # sortie du dernier passage (sans piste ajoutee) : on refait le passage avec la piste pour l'inspecter
    job = {'quality': {'cpu_preset': 'ultrafast', 'cpu_crf': 30}, 'audio_compat': {'enabled': True}}
    subprocess.run(agent.build_cmd(job, 'cpu', src_f, out, False), check=True, capture_output=True)
    au = [s for s in json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-of', 'json', out],
                                               capture_output=True, text=True).stdout)['streams']
          if s['codec_type'] == 'audio']
    assert [s['codec_name'] for s in au] == ['truehd', 'aac', 'eac3'], [s['codec_name'] for s in au]
    x = au[2]
    assert x['channels'] == 6 and x['tags'].get('language') == 'eng' and 'compatible' in x['tags'].get('title', '')
    assert x['disposition']['default'] == 0 and au[0]['disposition']['default'] == 1
    ok('encodage reel : TrueHD 5.1 garde, E-AC3 5.1 ajoute en anglais, non par defaut ; desactive = rien d ajoute')

shutil.rmtree(TMP, ignore_errors=True)
print('tests piste audio compatible : OK')
