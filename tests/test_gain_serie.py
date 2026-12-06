"""Place a gagner par serie et par film (hub 1.35.0) : estimation par fichier (part mesuree, reduite pour une source
deja peu gourmande ; 0 pour le HEVC et les codecs gardes), somme par serie dans /api/series et /api/movies, par
fichier dans le detail. Simple indication : rien n'est mis en file.

Lancer depuis le dossier du projet : python tests/test_gain_serie.py
"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-gain-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, jobs, main  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
client = TestClient(main.app)
main.app.dependency_overrides[main.ui] = lambda: 'admin'


def ok(msg):
    print('  ok  :', msg)


G = 10 ** 9
p1080 = {'duration': 2400, 'height': 1080}
# 1080p de 2,4 Go sur 40 min = 8 Mbit/s, au-dessus de la reference (4,5) : toute la part mesuree
assert jobs.file_gain(2.4 * G, 'h264', p1080, 0.4) == int(2.4 * G * 0.6)
# 1080p de 0,6 Go sur 40 min = 2 Mbit/s : reduit en proportion (2 / 4,5)
assert abs(jobs.file_gain(0.6 * G, 'h264', p1080, 0.4) - 0.6 * G * 0.6 * 2 / 4.5) < 1e6
assert jobs.file_gain(2 * G, 'hevc', p1080, 0.4) == 0 and jobs.file_gain(2 * G, 'av1', p1080, 0.4, ('av1',)) == 0
assert jobs.file_gain(2 * G, 'h264', {}, 0.4) == 0, 'pas encore analyse'
ok('estimation par fichier : part mesuree, reduite pour une source deja legere, 0 pour HEVC / codec garde')

now = time.time()
db.run("INSERT INTO jobs(path,series,batch,status,src_size,out_size,created) VALUES('X/1','X',1,'done',1000,300,?)",
       (now,))
for path, series, size, codec in (('A/1.mkv', 'A', 2.4 * G, 'h264'), ('A/2.mkv', 'A', 2.4 * G, 'hevc'),
                                  ('B/1.mkv', 'B', 4.8 * G, 'mpeg4'),
                                  (config.MOVIE_PREFIX + 'Film (2000)/f.mkv', config.MOVIE_PREFIX + 'Film (2000)',
                                   9.6 * G, 'h264')):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,?,?,1,?,?)",
           (path, series, int(size), json.dumps(p1080 if 'Film' not in path else {'duration': 4800, 'height': 1080}),
            codec))
g = jobs.gain_estimates(force=True)
assert abs(g['ratio'] - 0.3) < 1e-9
assert g['by']['A'] == int(2.4 * G * 0.7) and g['by']['B'] == int(4.8 * G * 0.7) and 'X' not in g['by'], g['by']
ser = {s['name']: s for s in client.get('/api/series').json()['series']}
assert ser['A']['gain_est'] == int(2.4 * G * 0.7) and ser['B']['gain_est'] > ser['A']['gain_est']
mov = client.get('/api/movies').json()['movies']
assert mov[0]['gain_est'] == int(9.6 * G * 0.7), mov
eps = {e['file']: e['gain_est'] for e in client.get('/api/series/A/episodes').json()['episodes']}
assert eps == {'1.mkv': int(2.4 * G * 0.7), '2.mkv': 0}, eps
assert db.one("SELECT COUNT(*) n FROM jobs WHERE status='queued'")['n'] == 0, 'rien de mis en file'
ok('somme par serie et par film, detail par fichier, ratio mesure ; aucune mise en file')
print('tests gain par serie : OK')
