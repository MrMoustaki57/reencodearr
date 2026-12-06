"""Doublons (hub 1.36.0) : rapport seulement. Meme episode deux fois (y compris episode double, autre dossier de la
meme serie, format 1x02), meme film en deux fichiers ou deux dossiers (annee absente comprise, pas les bonus ni
deux films d'annees differentes), fichiers identiques ; rien n'est supprime.

Lancer depuis le dossier du projet : python tests/test_doublons.py
"""
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-dup-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, library, main  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))


def ok(msg):
    print('  ok  :', msg)


en = library.episode_numbers
assert en('Show - S01E02 - Titre 1080p.mkv') == {(1, 2)} and en('Show.S01E02.1080p.x264.mkv') == {(1, 2)}
assert en('Show S01E02E03.mkv') == {(1, 2), (1, 3)} and en('Show S01E02-E04.mkv') == {(1, 2), (1, 3), (1, 4)}
assert en('show.s1e5.mkv') == {(1, 5)} and en('Show 1x02.mkv') == {(1, 2)} and en('Film 1920x1080.mkv') == set()
ok('numeros d episode : SxxEyy, episodes doubles et plages, 1x02 ; pas de faux numero dans 1080p ou 1920x1080')

M = config.MOVIE_PREFIX
FILES = [
    ('Lost', 'Lost/Season 01/Lost - S01E01 - Pilot.mkv', 2000, 2600),
    ('Lost', 'Lost/Season 01/Lost.S01E01.720p.mkv', 900, 2600),
    ('Lost', 'Lost/Season 01/Lost - S01E02.mkv', 2000, 2600),
    ('Lost (2004)', 'Lost (2004)/Season 1/Lost 1x03.mkv', 1500, 2600),
    ('Lost', 'Lost/Season 01/Lost - S01E03E04.mkv', 3000, 5200),
    ('Fringe', 'Fringe/S01/Fringe - S01E01.mkv', 1234, 3000),
    ('Fringe', 'Fringe/S01/Fringe - S01E02.mkv', 1234, 3000),        # meme taille et duree qu'E01 : signale
    (M + 'Alien (1979)', M + 'Alien (1979)/Alien (1979).mkv', 8000, 7000),
    (M + 'Alien (1979)', M + 'Alien (1979)/Alien (1979) 2160p.mkv', 20000, 7000),
    (M + 'Alien (1979)', M + 'Alien (1979)/Making of.mkv', 500, 1200),
    (M + 'Alien', M + 'Alien/Alien.mkv', 7000, 7000),
    (M + 'Dune (1984)', M + 'Dune (1984)/Dune.mkv', 9000, 8000),
    (M + 'Dune (2021)', M + 'Dune (2021)/Dune.mkv', 9500, 9000),
]
for group, path, size, dur in FILES:
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,?,?,1,?,'h264')",
           (path, group, size, json.dumps({'duration': dur, 'height': 1080})))
before = db.one('SELECT COUNT(*) n FROM episodes')['n']
groups = library.duplicates()
sets = [sorted(os.path.basename(f['path']) for f in g['files']) for g in groups]
assert ['Lost - S01E01 - Pilot.mkv', 'Lost.S01E01.720p.mkv'] in sets
assert ['Lost - S01E03E04.mkv', 'Lost 1x03.mkv'] in sets, 'autre dossier de la meme serie et episode double'
assert ['Fringe - S01E01.mkv', 'Fringe - S01E02.mkv'] in sets
alien = [s for s in sets if 'Alien.mkv' in s]
assert alien == [['Alien (1979) 2160p.mkv', 'Alien (1979).mkv', 'Alien.mkv']], alien
assert not any('Making of.mkv' in s for s in sets), 'bonus ignores'
assert not any(s == ['Dune.mkv', 'Dune.mkv'] for s in sets), 'deux films d annees differentes'
assert groups[0]['wasted'] == 15000 and groups == sorted(groups, key=lambda g: -g['wasted'])
ok('doublons : episode (dossiers, episode double), film (annee absente comprise), identiques ; bonus et remakes non')

client = TestClient(main.app)
main.app.dependency_overrides[main.ui] = lambda: 'admin'
r = client.get('/api/duplicates').json()
assert len(r['groups']) == len(groups) and r['wasted'] == sum(g['wasted'] for g in groups)
assert db.one('SELECT COUNT(*) n FROM episodes')['n'] == before, 'rien de supprime'
ok('API /api/duplicates : rapport seulement, rien n est supprime')
print('tests doublons : OK')
