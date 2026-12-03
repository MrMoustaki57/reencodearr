"""Lecture directe des sources sur le partage des medias (hub 1.20.0 / agent 1.10.0) :
  - le hub donne a l'agent le chemin relatif et le type (serie / film) du fichier reserve ;
  - l'agent lit la source sur le partage quand il la voit avec la bonne taille, sinon il la telecharge ;
  - chemins suspects refuses, reglages valides et compteurs remontes au hub.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_lecture_directe.py
"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-direct-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import agents, config, db, jobs, main  # noqa: E402

agent.log = lambda msg: None


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ hub : reservation
db.init(os.path.join(TMP, 'data', 'hub.db'))
now = time.time()
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('pc','x',1,'[\"0\",\"1\"]',"
             "'{}',?,?)", (now, now))
film = config.MOVIE_PREFIX + 'Dune (2021)/Dune.2021.mkv'
for p in ('Show/Season 1/Show.S01E01.mkv', film):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,?,1000,1,'{\"duration\":10}','h264')",
           (p, p.split('/')[0]))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,?,1,'queued',?,1000,1)",
           (p, p.split('/')[0], now))
host = db.one('SELECT * FROM hosts WHERE id=?', (hid,))
got = {j['kind']: j for j in (jobs.claim(host, '0'), jobs.claim(host, '1'))}
assert got['series']['rel'] == 'Show/Season 1/Show.S01E01.mkv', got
assert got['movie']['rel'] == 'Dune (2021)/Dune.2021.mkv', got
ok('reservation : chemin relatif et type (serie / film) donnes a l agent')

# ------------------------------------------------------------------ hub : reglages et etat remonte
p = agents.check_policy({'series_root': ' \\\\nas\\series ', 'movies_root': '/mnt/films'})
assert p['series_root'] == '\\\\nas\\series' and p['movies_root'] == '/mnt/films', p
for bad in ({'series_root': 'a\nb'}, {'movies_root': 'x' * 301}):
    try:
        agents.check_policy(bad)
        raise AssertionError(bad)
    except ValueError:
        pass
ci = main._clean_info({'direct': {'used': 3, 'fallback': -2, 'why': 'x' * 500}})
assert ci['direct'] == {'used': 3, 'fallback': 0, 'why': 'x' * 200}, ci
ok('reglages des racines valides, compteurs de l agent nettoyes')

# ------------------------------------------------------------------ agent
share = os.path.join(TMP, 'partage')
os.makedirs(os.path.join(share, 'series', 'Show', 'Season 1'))
os.makedirs(os.path.join(share, 'films', 'Dune (2021)'))
with open(os.path.join(share, 'series', 'Show', 'Season 1', 'Show.S01E01.mkv'), 'wb') as f:
    f.write(b'x' * 1000)
with open(os.path.join(share, 'films', 'Dune (2021)', 'Dune.2021.mkv'), 'wb') as f:
    f.write(b'x' * 999)          # pas encore la meme version que celle du hub
agent.STATE['policy'] = {'series_root': os.path.join(share, 'series'), 'movies_root': os.path.join(share, 'films')}
s = agent.direct_source(dict(got['series']))
assert s == os.path.join(share, 'series', 'Show', 'Season 1', 'Show.S01E01.mkv'), s
assert agent.direct_source(dict(got['movie'])) is None and 'taille differente' in agent.DIRECT['why']
assert agent.direct_source({'id': 1, 'kind': 'series', 'rel': 'Absent/x.mkv', 'size': 1}) is None
assert 'introuvable' in agent.DIRECT['why']
for rel in ('../secret.mkv', 'Show/../../x', './x'):
    assert agent.direct_source({'id': 1, 'kind': 'series', 'rel': rel, 'size': 1000}) is None, rel
    assert 'refuse' in agent.DIRECT['why']
agent.STATE['policy'] = {}
assert agent.direct_source(dict(got['series'])) is None, 'sans reglage : telechargement'
assert agent.DIRECT['used'] == 1 and agent.DIRECT['fallback'] == 5, agent.DIRECT
ok('agent : lit la source sur le partage si elle y est avec la bonne taille, sinon telecharge')

# process : pas de telechargement en lecture directe, commande ffmpeg sur le fichier du partage
agent.CFG.update(dir=os.path.join(TMP, 'agent'), hub='http://hub', token='t', ffmpeg='ffmpeg')
agent.STATE['policy'] = {'series_root': os.path.join(share, 'series')}
seen = {}
agent.download = lambda *a: seen.setdefault('download', True)
agent.build_cmd = lambda job, gpu, src, out, hw: seen.setdefault('src', src) and ['ffmpeg']
agent.run_ffmpeg = lambda job, cmd, report: (1, 'arret du test', False)
agent.call = lambda *a, **k: {}
agent.process(dict(got['series'], token='t'), '0')
assert 'download' not in seen and seen['src'] == s, seen
assert os.path.isfile(s), 'le fichier du partage n est jamais supprime'

ok('encodage : aucun telechargement, ffmpeg lit le fichier du partage, qui reste en place')

print('TOUT EST OK')
