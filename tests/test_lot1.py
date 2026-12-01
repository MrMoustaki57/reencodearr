"""Correctifs hub 1.14.5 / agent 1.5.4 :
  - un fichier « deja compact » (probleme 'skip') n'est plus marque defectueux par un scan, donc n'est plus retire
    par « Supprimer les defectueux » ; les bases deja touchees sont reparees au demarrage ;
  - les sous-titres mov_text des MP4 sont convertis en SRT (le MKV ne les accepte pas : l'encodage echouait) ;
  - la fin du suivi Sonarr est desactivee par defaut et ne touche jamais une serie encore diffusee.

La partie ffmpeg est sautee si ffmpeg/ffprobe ne sont pas installes.
Lancer depuis le dossier du projet : python tests/test_lot1.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-lot1-')
LIB = os.path.join(TMP, 'series')
os.makedirs(os.path.join(LIB, 'S'))
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=LIB, MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import db, jobs, library, sonarr  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))


def ok(msg):
    print('  ok  :', msg)


def episode(name, issues=(), bad=0):
    open(os.path.join(LIB, 'S', name), 'wb').write(b'x')
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec,bad,issues) VALUES(?,?,1,1,'{}','h264',?,?)",
           ('S/' + name, 'S', bad, json.dumps(list(issues))))


def row(name):
    return db.one('SELECT bad,issues FROM episodes WHERE path=?', ('S/' + name,))


# ------------------------------------------------------------------ « deja compact » puis scan
jobs._series_hook = lambda s: None
episode('compact.mkv')
jid = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) "
             "VALUES('S/compact.mkv','S',1,'verifying',?,1,1)", (time.time(),))
jobs._skip(jid, db.one('SELECT * FROM jobs WHERE id=?', (jid,)), 'deja compact')
episode('abime.mkv')

results = {'S/compact.mkv': [], 'S/abime.mkv': ['contenu manquant']}
library.scan_episode = lambda rel, level: results[rel]
library.enqueue_scan(['S'], 'quick')
threading.Thread(target=library._scan_worker, daemon=True).start()
for _ in range(50):
    if not library.scan_queue and not library.scan_progress:
        break
    time.sleep(0.1)
time.sleep(0.2)
assert row('compact.mkv')['bad'] == 0, dict(row('compact.mkv'))
assert row('abime.mkv')['bad'] == 1, dict(row('abime.mkv'))
ok('un scan sain ne rend pas defectueux un fichier deja compact ; un vrai defaut est toujours detecte')

removed = jobs.remove_bad(['S'], 'quarantine')
assert removed == ['S/abime.mkv'] and os.path.exists(os.path.join(LIB, 'S', 'compact.mkv')), removed
ok('« Supprimer les defectueux » ne retire que le fichier abime')

# base deja touchee par l'ancien bug : reparee au demarrage, sans toucher aux vrais defauts
episode('ancien.mkv', [{'src': 'skip', 'msg': 'deja compact'}], bad=1)
episode('ancien-abime.mkv', [{'src': 'skip', 'msg': 'deja compact'}, {'src': 'scan', 'msg': 'illisible'}], bad=1)
assert library.repair_skip_flags() == 1
assert row('ancien.mkv')['bad'] == 0 and row('ancien-abime.mkv')['bad'] == 1
ok('reparation au demarrage des fichiers marques a tort')

# relancer un job echoue garde le statut defectueux d'un fichier abime au scan
episode('relance.mkv', [{'src': 'scan', 'msg': 'illisible'}, {'src': 'encode', 'msg': 'echec'}], bad=1)
jf = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,finished) "
            "VALUES('S/relance.mkv','S',1,'failed',?,1,1,?)", (time.time(), time.time()))
assert jobs.retry_job(jf) and row('relance.mkv')['bad'] == 1
ok('relancer un job ne blanchit pas un fichier abime')

# ------------------------------------------------------------------ fin du suivi Sonarr
assert db.get_settings()['sonarr']['unmonitor_done'] is False and db.get_settings()['radarr']['unmonitor_done'] is False
calls = []
sonarr.configured = lambda: True
sonarr.series_complete = lambda folder: (True, '')
sonarr.unmonitor_series = lambda folder: calls.append(folder) or ('fait', '')
sonarr.on_series_progress('S')
assert not calls
db.set_settings({'sonarr': {'unmonitor_done': True}})
sonarr.find_series = lambda folder: {'id': 1, 'status': 'continuing'}
sonarr.on_series_progress('S')
assert not calls
sonarr.find_series = lambda folder: {'id': 1, 'status': 'ended'}
sonarr.on_series_progress('S')
assert calls == ['S']
ok('fin du suivi : desactivee par defaut, jamais pour une serie encore diffusee')

# ------------------------------------------------------------------ MP4 avec sous-titres mov_text
ff = shutil.which('ffmpeg')
if not ff or not shutil.which('ffprobe'):
    print('  --  : ffmpeg absent, test mov_text saute')
else:
    agent.CFG.update(dir=TMP, hub='http://hub', token='t', ffmpeg=ff)
    agent.log = lambda msg: None
    with open(os.path.join(TMP, 's.srt'), 'w') as f:
        f.write('1\n00:00:00,000 --> 00:00:01,000\nbonjour\n')
    src, out = os.path.join(TMP, 'src.mp4'), os.path.join(TMP, 'out.mkv')
    subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=d=1:s=160x120', '-f', 'lavfi', '-i',
                    'sine=d=1', '-i', os.path.join(TMP, 's.srt'), '-map', '0', '-map', '1', '-map', '2',
                    '-c:v', 'mpeg4', '-c:a', 'aac', '-c:s', 'mov_text', src], check=True)
    job = {'quality': {'cpu_preset': 'ultrafast', 'cpu_crf': 30}}
    cmd = agent.build_cmd(job, 'cpu', src, out, False)
    assert '-c:s:0' in cmd and cmd[cmd.index('-c:s:0') + 1] == 'srt', cmd
    p = subprocess.run(cmd, capture_output=True, text=True)
    assert p.returncode == 0, p.stderr[-300:]
    a, b = library.summarize(library.ffprobe(src)), library.summarize(library.ffprobe(out))
    assert (a['video'], a['audio'], a['subs']) == (b['video'], b['audio'], b['subs']) == (1, 1, 1), (a, b)
    ok('MP4 avec sous-titres mov_text : encode en MKV, sous-titre conserve en SRT')

shutil.rmtree(TMP, ignore_errors=True)
print('TOUT EST OK')
