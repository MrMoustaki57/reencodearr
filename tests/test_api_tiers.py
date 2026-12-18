"""Hub 1.44.0 : API en lecture pour les outils tiers (Leanarr, Homepage...).
  - cle d'API lecture creee au premier demarrage, regenerable, acceptee en en-tete X-Api-Key ou ?apikey= ;
  - la cle n'ouvre que les GET /api/v1/* : ni les actions, ni les reglages, ni les autres routes ;
  - /api/v1/status, /items (type, since), /items/{source}/{arrId} (404 si pas reencode), /stats, /queue ;
  - liaison des fichiers reencodes a Sonarr (episodeFileId) et Radarr (movieId), fichiers d'avant 1.44.0 retrouves.

Lancer depuis le dossier du projet : python tests/test_api_tiers.py
"""
import json
import os
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix='rh-api-')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
for d in ('data', 'series', 'films'):
    os.makedirs(os.path.join(TMP, d), exist_ok=True)
sys.path.insert(0, ROOT)
from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, journal, main, publicapi, radarr, security, sonarr  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
journal.info = journal.warn = journal.error = lambda *a, **k: None
now = time.time()
M = config.MOVIE_PREFIX


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ cle d'API
assert publicapi.read_key() == ''
assert publicapi.ensure_key() is True
KEY = publicapi.read_key()
assert len(KEY) == 32 and publicapi.ensure_key() is False and publicapi.read_key() == KEY
assert 'api_read_key' not in db.get_settings(), 'hors des reglages exportes'
ok('cle creee au premier demarrage, gardee aux suivants, absente des reglages exportes')


# ------------------------------------------------------------------ donnees
def probe(codec, w, h, langs):
    return json.dumps({'codec': codec, 'width': w, 'height': h, 'duration': 2600, 'alangs': langs})


def episode(path, size, codec, w=1920, h=1080, langs=('fre', 'eng')):
    db.run('INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,?,?,?,?,?)',
           (path, path.split('/')[0] if not path.startswith(M) else M + path[len(M):].split('/')[0],
            size, 0, probe(codec, w, h, list(langs)), codec))


def job(path, status, src, out=None, out_path=None, src_codec=None, vmaf=None, finished=None, series=None, host=None):
    return db.run('INSERT INTO jobs(path,series,batch,status,src_size,out_size,out_path,src_codec,vmaf,created,'
                  'started,finished,host_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                  (path, series or path.split('/')[0], 1, status, src, out, out_path, src_codec, vmaf, now - 9000,
                   now - 8000, finished, host))


# episode reencode en 1.44.0 (renomme), episode d'avant 1.44.0 (nom retrouve), film, bonus de film,
# episode remplace depuis par Sonarr (autre taille), episode en file
episode('Lost/Season 01/Lost - S01E01 - HEVC.mkv', 600, 'hevc')
j1 = job('Lost/Season 01/Lost - S01E01 - x264-GRP.mkv', 'done', 2000, 600, 'Lost/Season 01/Lost - S01E01 - HEVC.mkv',
         'h264', 95.123, now - 7200)
episode('Lost/Season 01/Lost - S01E02 - HEVC.mkv', 700, 'hevc', langs=('eng', None))
j2 = job('Lost/Season 01/Lost - S01E02 - x264-GRP.mkv', 'done', 2100, 700, finished=now - 6000)
episode(M + 'Alien (1979)/Alien (1979) HEVC.mkv', 5000, 'hevc', 1920, 800, ('eng', 'fre'))
j3 = job(M + 'Alien (1979)/Alien (1979) x264.mkv', 'done', 15000, 5000, M + 'Alien (1979)/Alien (1979) HEVC.mkv',
         'h264', None, now - 3600, series=M + 'Alien (1979)')
episode(M + 'Alien (1979)/Featurette HEVC.mkv', 100, 'hevc', 1280, 720, ('eng',))
job(M + 'Alien (1979)/Featurette.mkv', 'done', 300, 100, M + 'Alien (1979)/Featurette HEVC.mkv', 'mpeg2video',
    None, now - 3500, series=M + 'Alien (1979)')
episode('Lost/Season 01/Lost - S01E03 - HEVC.mkv', 9999, 'h264')
job('Lost/Season 01/Lost - S01E03 - x264.mkv', 'done', 2000, 650, 'Lost/Season 01/Lost - S01E03 - HEVC.mkv',
    'h264', None, now - 5000)
episode('Lost/Season 01/Lost - S01E04 - x264.mkv', 2200, 'h264')
db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES(?,?,?,?,?,?,?)",
       ('PC-BUREAU', 'x', 1, '["0"]', json.dumps({'version': '1.17.1', 'gpus': [{'id': 0}]}), now, now))
db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES(?,?,?,?,?,?,?)",
       ('PORTABLE', 'y', 1, '["0"]', json.dumps({'version': '1.17.0'}), now - 3600, now))
hid = db.one("SELECT id FROM hosts WHERE name='PC-BUREAU'")['id']
j4 = job('Lost/Season 01/Lost - S01E04 - x264.mkv', 'encoding', 2200, host=hid)
db.run("UPDATE jobs SET progress=42.5 WHERE id=?", (j4,))
job('Lost/Season 01/Lost - S01E05 - x264.mkv', 'queued', 2300)

assert publicapi.backfill() == 1
assert db.one('SELECT out_path FROM jobs WHERE id=?', (j2,))['out_path'] == 'Lost/Season 01/Lost - S01E02 - HEVC.mkv'
ok("fichier reencode avant 1.44.0 retrouve (nom de remplacement, taille du resultat)")

# ------------------------------------------------------------------ liaison Sonarr / Radarr
sonarr.configured = radarr.configured = lambda: True
sonarr.series_list = lambda max_age=600: [{'id': 7, 'title': 'Lost', 'path': '/tv/Lost'}]
radarr.movie_list = lambda max_age=600: [{'id': 31, 'title': 'Alien', 'year': 1979, 'path': '/movies/Alien (1979)',
                                          'movieFile': {'relativePath': 'Alien (1979) HEVC.mkv',
                                                        'path': '/movies/Alien (1979)/Alien (1979) HEVC.mkv'}}]
calls = []


def fake_sonarr(path, *a, **k):
    calls.append(path)
    assert path == '/api/v3/episodefile?seriesId=7'
    return [{'id': 1001, 'relativePath': 'Season 01/Lost - S01E01 - HEVC.mkv', 'path': '/tv/Lost/Season 01/Lost - S01E01 - HEVC.mkv'},
            {'id': 1002, 'relativePath': 'Season 1/Lost - S01E02 - HEVC.mkv', 'path': '/tv/Lost/Season 1/Lost - S01E02 - HEVC.mkv'}]


sonarr._req = fake_sonarr
assert publicapi.link_pass(now) == (3, 0)
links = {r['path']: (r['source'], r['arr_id']) for r in db.q('SELECT * FROM arr_links')}
assert links['Lost/Season 01/Lost - S01E01 - HEVC.mkv'] == ('sonarr', 1001)
assert links['Lost/Season 01/Lost - S01E02 - HEVC.mkv'] == ('sonarr', 1002), 'trouve par le nom du fichier'
assert links[M + 'Alien (1979)/Alien (1979) HEVC.mkv'] == ('radarr', 31)
assert links[M + 'Alien (1979)/Featurette HEVC.mkv'] == ('radarr', None), 'bonus : pas le fichier du film'
assert len(calls) == 1
calls.clear()
assert publicapi.link_pass(now + 60) == (0, 0) and not calls, 'deja lies : pas de nouvel appel'
publicapi.link_pass(now + publicapi.MISS_S + 10)
assert not calls, 'seul le bonus est revu au bout d 1 h (Radarr, pas Sonarr)'
publicapi.link_pass(now + publicapi.RECHECK_S + 10)
assert len(calls) == 1, 'liens revus toutes les 6 h'
ok('liaison : episodeFileId Sonarr (chemin puis nom), movieId Radarr (fichier du film seulement), revue 1 h / 6 h')

# job termine il y a moins de 5 min : pas encore lie (Sonarr ne l'a pas relu)
episode('Lost/Season 01/Lost - S01E06 - HEVC.mkv', 500, 'hevc')
job('Lost/Season 01/Lost - S01E06 - x264.mkv', 'done', 2000, 500, 'Lost/Season 01/Lost - S01E06 - HEVC.mkv', 'h264',
    None, now - 30)
assert 'Lost/Season 01/Lost - S01E06 - HEVC.mkv' not in publicapi._due(now).get('Lost', [])
assert 'Lost/Season 01/Lost - S01E06 - HEVC.mkv' in publicapi._due(now + 400).get('Lost', [])
ok('fichier remplace il y a moins de 5 min : lie a la passe suivante')

# ------------------------------------------------------------------ acces
client = TestClient(main.app)
H = {'X-Api-Key': KEY}
assert client.get('/api/v1/status').status_code == 401
assert client.get('/api/v1/status', headers={'X-Api-Key': 'mauvaise'}).status_code == 401
assert client.get('/api/v1/status', headers=H).status_code == 200
assert client.get('/api/v1/status?apikey=' + KEY).status_code == 200
for path in ('/api/status', '/api/settings', '/api/queue', '/api/stats', '/api/hosts', '/api/apikey', '/api/logs'):
    assert client.get(path, headers=H).status_code == 401, path
    assert client.get(path + '?apikey=' + KEY).status_code == 401, path
for path in ('/api/actions', '/api/apikey/regenerate', '/api/failures/retry'):
    assert client.post(path, headers=dict(H, **{'X-Requested-With': 'reencode'}), json={}).status_code in (401, 403), path
assert client.put('/api/settings', headers=dict(H, **{'X-Requested-With': 'reencode'}), json={'paused': True}).status_code == 401
assert db.get_settings()['paused'] is False
for path in ('/api/v1/status', '/api/v1/items', '/api/v1/queue'):
    assert client.post(path, headers=H).status_code == 405, path
ok("cle : en-tete ou ?apikey= ; refusee partout ailleurs (reglages, actions, routes de l'interface)")

# session de l'interface : acces aux routes v1, affichage et regeneration de la cle
main.app.dependency_overrides[main.ui] = lambda: 'admin'
assert client.get('/api/apikey').json()['key'] == KEY
new = client.post('/api/apikey/regenerate').json()['key']
assert new != KEY and publicapi.read_key() == new
assert client.get('/api/v1/status', headers=H).status_code == 401, 'ancienne cle refusee tout de suite'
H = {'X-Api-Key': new}
main.app.dependency_overrides.clear()
ok('reglages : cle affichee, « Regenerer » refuse l ancienne aussitot')

# ------------------------------------------------------------------ contenu
st = client.get('/api/v1/status', headers=H).json()
assert st['appName'] == 'Reencodearr' and st['version'] == config.VERSION and st['queued'] == 1
ag = {a['name']: a for a in st['agents']}
assert ag['PC-BUREAU']['state'] == 'working' and ag['PC-BUREAU']['running'] == 1 and ag['PC-BUREAU']['version'] == '1.17.1'
assert ag['PORTABLE']['state'] == 'offline' and not ag['PORTABLE']['online']
ok('status : nom, version, etat des agents')

items = client.get('/api/v1/items', headers=H).json()
paths = [os.path.basename(i['path']) for i in items]
assert 'Lost - S01E03 - HEVC.mkv' not in paths, 'remplace depuis par Sonarr : plus reencode'
assert len(items) == 5, paths
e1 = next(i for i in items if i['arrId'] == 1001)
assert e1 == {'source': 'sonarr', 'arrId': 1001, 'type': 'episode', 'title': 'Lost',
              'path': os.path.join(TMP, 'series', 'Lost/Season 01/Lost - S01E01 - HEVC.mkv'),
              'arrPath': '/tv/Lost/Season 01/Lost - S01E01 - HEVC.mkv',
              'originalPath': os.path.join(TMP, 'series', 'Lost/Season 01/Lost - S01E01 - x264-GRP.mkv'),
              'sizeBefore': 2000, 'sizeAfter': 600, 'savedPercent': 70.0, 'codecBefore': 'h264', 'codecAfter': 'hevc',
              'resolution': '1080p', 'width': 1920, 'height': 1080, 'audioLanguages': ['fre', 'eng'], 'vmaf': 95.12,
              'finishedAt': e1['finishedAt']}, e1
assert e1['finishedAt'].endswith('Z')
e2 = next(i for i in items if i['arrId'] == 1002)
assert e2['codecBefore'] is None and e2['audioLanguages'] == ['eng'] and e2['vmaf'] is None
mv = client.get('/api/v1/items?type=movie', headers=H).json()
assert {(i['source'], i['arrId']) for i in mv} == {('radarr', 31), ('radarr', None)}
alien = next(i for i in mv if i['arrId'] == 31)
assert alien['resolution'] == '1080p' and alien['title'] == 'Alien (1979)', 'cinemascope 1920x800 : 1080p'
assert all(i['type'] == 'episode' for i in client.get('/api/v1/items?type=episode', headers=H).json())
since = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now - 4000))
recent = client.get('/api/v1/items', params={'since': since}, headers=H).json()
assert {i['arrId'] for i in recent} == {31, None}, recent
assert len(client.get('/api/v1/items?since=%d' % (now - 4000), headers=H).json()) == len(recent)
assert client.get('/api/v1/items?type=serie', headers=H).status_code == 400
assert client.get('/api/v1/items?since=hier', headers=H).status_code == 400
ok('items : fiches completes, filtre type et since (ISO 8601 ou Unix), fichier remplace depuis exclu')

assert client.get('/api/v1/items/sonarr/1001', headers=H).json()['path'] == e1['path']
assert client.get('/api/v1/items/radarr/31', headers=H).json()['sizeAfter'] == 5000
assert client.get('/api/v1/items/radarr/32', headers=H).status_code == 404
assert client.get('/api/v1/items/sonarr/31', headers=H).status_code == 404
assert client.get('/api/v1/items/lidarr/1', headers=H).status_code == 400
ok('items/{source}/{arrId} : la fiche, ou 404 si pas reencode')

s = client.get('/api/v1/stats', headers=H).json()
assert s['items'] == 6 and s['movies'] == 2 and s['episodes'] == 4, s
assert s['sizeBefore'] == 2000 + 2100 + 15000 + 300 + 2000 + 2000 and s['saved'] == s['sizeBefore'] - s['sizeAfter']
assert s['vmafAverage'] == 95.12 and s['vmafMeasured'] == 1
ok('stats : place gagnee, nombre de titres, VMAF moyen')

qd = client.get('/api/v1/queue', headers=H).json()
assert qd['queued'] == 1 and qd['running'] == 1 and len(qd['items']) == 2
enc = next(i for i in qd['items'] if i['status'] == 'encoding')
assert enc['host'] == 'PC-BUREAU' and enc['progress'] == 42.5 and enc['codecBefore'] == 'h264' and enc['startedAt']
assert next(i for i in qd['items'] if i['status'] == 'queued')['startedAt'] is None
assert len(client.get('/api/v1/queue?limit=1', headers=H).json()['items']) == 1
ok('queue : en cours et en attente')

# session de l'interface (cookie) : les routes v1 restent lisibles sans cle
security.ensure_admin('admin', 'motdepasse-long')
r = client.post('/api/login', json={'username': 'admin', 'password': 'motdepasse-long'},
                headers={'X-Requested-With': 'reencode'})
assert r.status_code == 200, r.text
assert client.get('/api/v1/stats').status_code == 200
ok('session web : routes v1 lisibles aussi')

# ------------------------------------------------------------------ demandes de reencodage (cle ecriture)
main.app.dependency_overrides.clear()
client = TestClient(main.app)          # sans cookie de session
WKEY = publicapi.write_key()
assert len(WKEY) == 32 and WKEY not in (KEY, new)
W = {'X-Api-Key': WKEY}
episode('Lost/Season 02/Lost - S02E01 - x264.mkv', 2400, 'h264')
episode(M + 'Brazil (1985)/Brazil (1985) x264.mkv', 9000, 'h264')


def fake_sonarr2(path, *a, **k):
    if path == '/api/v3/episodefile/2001':
        return {'id': 2001, 'seriesId': 7, 'relativePath': 'Season 02/Lost - S02E01 - x264.mkv'}
    if path == '/api/v3/episodefile/2002':       # dossier de saison nomme autrement chez Sonarr : trouve par le nom
        return {'id': 2002, 'seriesId': 7, 'relativePath': 'Saison 1/Lost - S01E01 - HEVC.mkv'}
    if path == '/api/v3/series/7':
        return {'id': 7, 'path': '/tv/Lost'}
    raise sonarr.SonarrError('404')


def fake_radarr(path, *a, **k):
    if path == '/api/v3/movie/40':
        return {'id': 40, 'path': '/movies/Brazil (1985)', 'movieFile': {'relativePath': 'Brazil (1985) x264.mkv'}}
    if path == '/api/v3/movie/41':
        return {'id': 41, 'path': '/movies/Sans fichier'}
    raise radarr.RadarrError('404')


sonarr._req, radarr._req = fake_sonarr2, fake_radarr
body = {'source': 'sonarr', 'arrId': 2001}
assert client.post('/api/v1/requests', json=body).status_code == 401
assert client.post('/api/v1/requests', json=body, headers=H).status_code == 403, 'cle lecture : refusee'
assert client.post('/api/v1/requests?apikey=' + new, json=body).status_code == 403
login = client.post('/api/login', json={'username': 'admin', 'password': 'motdepasse-long'},
                    headers={'X-Requested-With': 'reencode'})
assert client.post('/api/v1/requests', json=body).status_code == 401, 'session web seule : refusee (pas de CSRF)'
client.cookies.clear()
before_jobs = db.one('SELECT COUNT(*) c FROM jobs')['c']
r = client.post('/api/v1/requests', json=body, headers=W)
assert r.status_code == 202, r.text
req = r.json()
assert req['status'] == 'pending' and req['arrId'] == 2001 and req['title'] == 'Lost' and req['job'] is None
assert req['path'].endswith('Lost/Season 02/Lost - S02E01 - x264.mkv')
assert db.one('SELECT COUNT(*) c FROM jobs')['c'] == before_jobs, 'rien n est mis en file sans validation'
r2 = client.post('/api/v1/requests', json=body, headers=W)
assert r2.status_code == 200 and r2.json()['id'] == req['id'], 'deja demandee : meme demande'
assert client.post('/api/v1/requests', json={'source': 'sonarr', 'arrId': 2002}, headers=W).status_code == 409, \
    'deja en HEVC (trouve par le nom du fichier)'
assert client.post('/api/v1/requests', json={'source': 'sonarr', 'arrId': 9}, headers=W).status_code == 404
assert client.post('/api/v1/requests', json={'source': 'radarr', 'arrId': 41}, headers=W).status_code == 404
assert client.post('/api/v1/requests', json={'source': 'lidarr', 'arrId': 1}, headers=W).status_code == 400
assert client.post('/api/v1/requests', json={'source': 'radarr', 'arrId': 'x'}, headers=W).status_code == 400
assert client.post('/api/v1/requests', json={'source': 'sonarr', 'arrId': 4}, headers=W).status_code in (404, 409)
rm = client.post('/api/v1/requests', json={'source': 'radarr', 'arrId': 40}, headers=W)
assert rm.status_code == 202 and rm.json()['title'] == 'Brazil (1985)'
assert client.get('/api/v1/requests?status=pending', headers=H).json()[0]['id'] == rm.json()['id']
assert len(client.get('/api/v1/requests', headers=W).json()) == 2, 'la cle ecriture permet aussi de lire'
assert client.get('/api/v1/requests/%d' % req['id'], headers=H).json()['status'] == 'pending'
assert client.get('/api/v1/requests/999', headers=H).status_code == 404
for path in ('/api/settings', '/api/requests', '/api/apikey'):
    assert client.get(path, headers=W).status_code == 401, path
assert client.post('/api/requests/%d/accept' % req['id'], headers=dict(W, **{'X-Requested-With': 'reencode'})).status_code == 401
ok('demande : cle ecriture seulement (ni lecture, ni session web), en attente, rien en file, 404 / 409 / doublon')

main.app.dependency_overrides[main.ui] = lambda: 'admin'
st = client.get('/api/status').json()
assert any('2 demande(s)' in a for a in st['alerts']), st['alerts']
assert client.get('/api/requests').json()['pending'] == 2
acc = client.post('/api/requests/%d/accept' % req['id']).json()
assert acc['status'] == 'accepted' and acc['job']['status'] == 'queued'
j = db.one('SELECT * FROM jobs WHERE id=?', (acc['job']['id'],))
assert j['path'] == 'Lost/Season 02/Lost - S02E01 - x264.mkv' and j['status'] == 'queued' and j['src_size'] == 2400
assert client.post('/api/requests/%d/accept' % req['id']).status_code == 409, 'deja traitee'
rej = client.post('/api/requests/%d/reject' % rm.json()['id']).json()
assert rej['status'] == 'rejected' and 'refusee' in rej['note']
assert db.one("SELECT COUNT(*) c FROM jobs WHERE path LIKE ?", (M + 'Brazil%',))['c'] == 0
assert client.get('/api/v1/requests/%d' % req['id'], headers=H).json()['job']['status'] == 'queued'
assert not any('demande(s)' in a for a in client.get('/api/status').json()['alerts'])
ok('validation : « Accepter » met le fichier en file, « Refuser » rien ; statut lisible par l outil')

keys = client.get('/api/apikey').json()
assert keys['key'] == new and keys['write_key'] == WKEY
nw = client.post('/api/apikey/regenerate', json={'kind': 'write'}).json()['key']
assert publicapi.write_key() == nw and publicapi.read_key() == new
main.app.dependency_overrides.clear()
assert client.post('/api/v1/requests', json=body, headers=W).status_code == 401, 'ancienne cle ecriture refusee'
ok('cle ecriture regenerable a part, sans toucher a la cle lecture')
print('tests API tiers : OK')
