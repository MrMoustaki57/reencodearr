"""Hub 1.48.0 : fichiers abimes confies a Leanarr.
  - controle des trous de toute la bibliotheque (HEVC compris), une fois par fichier puis a chaque changement ;
  - liste /api/v1/damaged, alimentee aussi par les echecs « source abimee » et le bouton « Confier a Leanarr » ;
  - « je m'en occupe » bloque le reencodage 48 h ; « c'est remplace » lance le controle du nouveau fichier ;
  - le hub ne retire rien et ne demande plus de recherche a Sonarr / Radarr.

Lancer depuis le dossier du projet : python tests/test_leanarr_1480.py
"""
import json
import os
import shutil
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix='rh-1480-')
LIB, FILMS = os.path.join(TMP, 'series'), os.path.join(TMP, 'films')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=LIB, MOVIES_DIR=FILMS)
for d in ('data', 'series', 'films'):
    os.makedirs(os.path.join(TMP, d))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi.testclient import TestClient  # noqa: E402

from app import config, damaged, db, disks, jobs, journal, library, main, publicapi, radarr, security, sonarr  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
journal.info = journal.warn = journal.error = lambda *a, **k: None
publicapi.ensure_key()
M, BLOCK = config.MOVIE_PREFIX, 4096
R, W = {'X-Api-Key': publicapi.read_key()}, {'X-Api-Key': publicapi.write_key()}
c = TestClient(main.app)
PROBES = {}         # nom de fichier -> (duree, langues, codec)
library.ffprobe = lambda p: {'streams': [{'codec_type': 'video', 'codec_name': PROBES.get(os.path.basename(p), (1500, ['fre'], 'h264'))[2]}] + [
    {'codec_type': 'audio', 'codec_name': 'aac', 'tags': {'language': x}} for x in PROBES.get(os.path.basename(p), (1500, ['fre'], 'h264'))[1]],
    'format': {'duration': PROBES.get(os.path.basename(p), (1500, ['fre'], 'h264'))[0]}}


def ok(msg):
    print('  ok  :', msg)


def make(rel, hole=0.0, blocks=1000):
    path = library.abs_path(rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        for i in range(blocks):
            f.seek(BLOCK, 1) if i % 100 < hole * 100 else f.write(os.urandom(BLOCK))
        f.truncate(blocks * BLOCK)
    return path


def sync():
    library.refresh()
    while library.probe_pending():
        pass


def live():
    return {x['path'].rsplit('/', 1)[-1]: x for x in damaged.listing()}


def job(i):
    return db.one('SELECT * FROM jobs WHERE id=?', (i,))


# ------------------------------------------------------------------ toute la bibliotheque
OLD, HEVC, FILM = 'S/Season 1/S.S01E01.troue.mkv', 'S/Season 1/S.S01E02.HEVC.mkv', M + 'Film (2020)/Film.mkv'
PROBES['S.S01E02.HEVC.mkv'] = (1500, ['fre'], 'hevc')
PROBES['S.S01E01.troue.mkv'] = (1500, ['fra', 'eng'], 'h264')
make(OLD, 0.3), make(HEVC, 0.2), make(FILM, 0.1), make('S/Season 1/S.S01E03.mkv')
sync()
assert damaged.library_once() == (0, 0), 'fichiers tout juste ecrits : peut-etre en cours de copie'
damaged.SETTLE_S = 0
disks.POOL['busy'] = 'RESILVER'
assert damaged.library_once() == (0, 0), 'pool en reconstruction : aucune lecture'
disks.POOL['busy'] = None
db.set_settings({'fragile': {'enabled': True}})
hours, disks.in_hours = disks.in_hours, lambda h, now=None: False
assert damaged.library_once() == (0, 0), 'disques fragiles : pas hors des horaires'
disks.in_hours = hours
db.set_settings({'fragile': {'enabled': False}})
assert damaged.library_once() == (4, 3)
assert damaged.library_once() == (0, 0) and damaged.library_progress() == {'total': 4, 'checked': 4}
assert set(live()) == {'S.S01E01.troue.mkv', 'S.S01E02.HEVC.mkv', 'Film.mkv'}
ok('bibliotheque : fichiers troues trouves hors de la file, HEVC et films compris, chacun regarde une seule fois')

# ------------------------------------------------------------------ API
assert c.get('/api/v1/damaged').status_code == 401
items = c.get('/api/v1/damaged', headers=R).json()
x = next(i for i in items if 'E01' in i['path'])
D = x['id']
assert (x['source'], x['type'], x['title'], x['defect'], x['status']) == ('sonarr', 'episode', 'S', 'holes', 'open'), x
assert 25 <= x['missingPercent'] <= 35 and x['badFiles'][0]['name'] == 'S.S01E01.troue.mkv' and x['lastCheck'] is None
assert next(i for i in items if i['type'] == 'movie')['source'] == 'radarr'
assert c.get('/api/v1/damaged?status=nimporte', headers=R).status_code == 400
assert c.get('/api/v1/damaged/999', headers=R).status_code == 404
for path in ('replacing', 'replaced'):
    assert c.post('/api/v1/damaged/%d/%s' % (D, path), headers=R).status_code == 403, 'cle lecture'
    assert c.post('/api/v1/damaged/%d/%s' % (D, path)).status_code == 401
    assert c.post('/api/v1/damaged/999/%s' % path, headers=W).status_code == 404
for body in ({'arrId': 'x'}, {'arrId': True}, {'arrId': -1}, {'arrId': 2 ** 70}, {'fileName': 3}):
    assert c.post('/api/v1/damaged/%d/replaced' % D, headers=W, json=body).status_code == 400, body
ok('API : liste avec la cle lecture, annonces avec la cle ecriture seulement, valeurs invalides refusees')

sonarr.configured = radarr.configured = lambda: True
sonarr.find_series = lambda f: {'id': 7}
sonarr._req = lambda p, *a, **k: [{'id': 501, 'relativePath': OLD.split('/', 1)[1], 'path': '/tv/' + OLD}]
radarr.find_movie = lambda n: {'id': 31, 'movieFile': {'relativePath': 'Film.mkv', 'path': '/movies/Film.mkv'}}
damaged.link_once()
assert live()['S.S01E01.troue.mkv']['arrId'] == 501 and live()['Film.mkv']['arrId'] == 31
sonarr.configured = radarr.configured = lambda: False
ok('identifiants Sonarr et Radarr joints aux fichiers abimes')

# ------------------------------------------------------------------ blocage
r = jobs.enqueue(['S'])
assert (r['held'], r['enqueued']) == (1, 1), r
assert jobs.enqueue_file(OLD) == (None, damaged.HOLD_MSG)
E3 = 'S/Season 1/S.S01E03.mkv'
j3 = db.one('SELECT id FROM jobs WHERE path=?', (E3,))['id']
damaged.hand_over(E3, 'son abime')
d3 = live()['S.S01E03.mkv']['id']
assert live()['S.S01E03.mkv']['defect'] == 'damaged'
db.run("UPDATE jobs SET status='encoding' WHERE id=?", (j3,))
assert c.post('/api/v1/damaged/%d/replacing' % d3, headers=W).status_code == 409, 'encodage en cours'
db.run("UPDATE jobs SET status='queued' WHERE id=?", (j3,))
v = c.post('/api/v1/damaged/%d/replacing' % d3, headers=W)
assert v.status_code == 200 and v.json()['status'] == 'replacing' and v.json()['holdUntil']
assert job(j3)['status'] == 'canceled' and not jobs.retry_job(j3) and jobs.enqueue(['S'], True)['held'] == 2
make('S/Season 1/S.S01E03.nouveau.mkv')
sync()
assert jobs.enqueue_file('S/Season 1/S.S01E03.nouveau.mkv')[1] == damaged.HOLD_MSG, 'nouveau nom, meme episode'
hold = db.one('SELECT hold_until h FROM damaged WHERE id=?', (d3,))['h']
assert abs(hold - time.time() - 48 * 3600) < 60
damaged.tidy(hold - 1)
assert live()['S.S01E03.mkv']['status'] == 'replacing'
damaged.tidy(hold + 1)
assert live()['S.S01E03.mkv']['status'] == 'open' and jobs.retry_job(j3), 'sans nouvelles pendant 48 h : blocage leve'
ok('« je m en occupe » : retire de la file, bloque 48 h meme sous un autre nom, refuse pendant un encodage')

# ------------------------------------------------------------------ remplacement et controle
c.post('/api/v1/damaged/%d/replacing' % D, headers=W)
assert c.post('/api/v1/damaged/%d/replaced' % D, headers=W).status_code == 202
assert damaged.check_once() == 1
x = damaged.view(D)
assert x['status'] == 'replacing' and x['lastCheck']['result'] == 'missing', x
assert os.path.exists(library.abs_path(OLD)), 'le hub ne retire rien'

NEW1, NEW2 = 'S/Season 1/S.S01E01.v2.mkv', 'S/Season 1/S.S01E01.v3.mkv'
os.remove(library.abs_path(OLD))
make(NEW1, 0.4)
damaged.replaced(D)
damaged.check_once()
x = damaged.view(D)
assert (x['status'], x['lastCheck']['result']) == ('open', 'damaged') and x['path'].endswith('v2.mkv'), x
assert [b['name'] for b in x['badFiles']] == ['S.S01E01.troue.mkv', 'S.S01E01.v2.mkv'], 'versions a ne pas remettre'

os.remove(library.abs_path(NEW1))
make(NEW2)
PROBES['S.S01E01.v3.mkv'] = (600, ['fre', 'eng'], 'hevc')
damaged.replaced(D)
damaged.check_once()
assert damaged.view(D)['status'] == 'open' and 'trop court' in damaged.view(D)['detail'], damaged.view(D)

make(NEW2, blocks=1100)
PROBES['S.S01E01.v3.mkv'] = (1480, ['fr'], 'hevc')
damaged.replaced(D)
damaged.check_once()
x = damaged.view(D)
assert x['status'] == 'healthy' and x['lastCheck']['warnings'] == ['langue(s) absente(s) du nouveau fichier : eng'], x
assert c.post('/api/v1/damaged/%d/replacing' % D, headers=W).status_code == 409
assert 'S.S01E01.v3.mkv' not in live()
ok('« c est remplace » : introuvable, encore troue, trop court, puis sain ; langue perdue signalee')

# plusieurs fichiers possibles : le nom ou l'identifiant tranche
make('S/Season 1/S.S01E03.autre.mkv')
damaged.replaced(d3)
damaged.check_once()
assert 'plusieurs' in damaged.view(d3)['lastCheck']['detail']
damaged.replaced(d3, name='S.S01E03.autre.mkv')
damaged.check_once()
assert damaged.view(d3)['status'] == 'healthy' and damaged.view(d3)['lastCheck']['path'].endswith('autre.mkv')
FD = live()['Film.mkv']['id']
make(FILM, blocks=1200)
publicapi.resolve = lambda source, i: FILM if (source, i) == ('radarr', 31) else None
assert c.post('/api/v1/damaged/%d/replaced' % FD, headers=W, json={'arrId': 31}).status_code == 202
damaged.check_once()
assert damaged.view(FD)['status'] == 'healthy', damaged.view(FD)
ok('nouveau fichier designe par son nom ou son identifiant, meme nom que l ancien accepte')

# ------------------------------------------------------------------ interface : echecs, defectueux, retrait
security.session_user = lambda t: 'admin'
H = {'x-requested-with': 'reencode'}
E4, E5 = 'S/Season 1/S.S01E04.mkv', 'S/Season 1/S.S01E05.mkv'
make(E4), make(E5)
sync()
f4 = db.run("INSERT INTO jobs(path,series,batch,status,created,finished,error) VALUES(?,'S',1,'failed',1,1,"
            "'source abimee : le son s arrete a 25 min sur 42')", (E4,))
gpu = db.run("INSERT INTO jobs(path,series,batch,status,created,finished,error) VALUES(?,'S',1,'failed',1,1,'nvenc')", (E5,))
assert damaged.sync_failures() == 1 and 'S.S01E04.mkv' in live() and 'S.S01E05.mkv' not in live()
assert damaged.sync_failures() == 0
r = c.post('/api/failures/hand_over', json={'ids': [f4]}, headers=H)
assert r.status_code == 200 and r.json() == {'reported': 1}, r.text
assert job(f4)['dismissed'] == 1 and job(gpu)['dismissed'] == 0 and os.path.exists(library.abs_path(E4))
d4 = live()['S.S01E04.mkv']['id']
assert c.post('/api/damaged/%d/ignore' % d4, headers=H).json()['status'] == 'ignored'
db.run('UPDATE jobs SET dismissed=0 WHERE id=?', (f4,))
assert damaged.sync_failures() == 0, 'ecarte a la main : plus signale'
db.run("UPDATE episodes SET bad=1,issues=? WHERE path=?", (json.dumps([{'src': 'scan', 'msg': 'EBML casse'}]), E5))
r = c.post('/api/actions', json={'action': 'hand_over', 'series': ['S']}, headers=H)
assert r.json() == {'reported': 1} and live()['S.S01E05.mkv']['detail'] == 'EBML casse', r.text
assert c.post('/api/failures/redownload', json={'ids': [f4], 'confirm': True}, headers=H).status_code in (404, 405)
assert c.post('/api/actions', json={'action': 'delete_bad', 'series': ['S'], 'confirm': True}, headers=H).status_code == 400
g = c.get('/api/damaged').json()
assert g['library']['total'] == len(db.q('SELECT 1 FROM episodes')) and any(i['path'].endswith('E05.mkv') for i in g['items'])
os.remove(library.abs_path(E5))
sync()
damaged.tidy()
assert 'S.S01E05.mkv' not in live(), 'retire sans annonce : ligne fermee'
ok('interface : echecs et defectueux confies a Leanarr sans rien retirer, fausse alerte ecartee')

shutil.rmtree(TMP, ignore_errors=True)
print('tests hub 1.48.0 : OK')
