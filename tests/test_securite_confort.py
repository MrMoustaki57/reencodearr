"""Securite et confort (hub 1.32.0) :
  - un fichier regarde dans Jellyfin n'est pas remplace pendant la lecture (reconnaissance par chemin, par serie +
    SxxEyy ou par titre de film), et le fichier verifie est garde jusqu'a la fin de la lecture ;
  - test de restauration de la sauvegarde sur une copie : bonne sauvegarde, sauvegarde abimee -> nouvelle sauvegarde ;
  - bilan hebdomadaire WhatsApp ; heures creuses des hosts a distance ; file par serie avec place a gagner.

Lancer depuis le dossier du projet : python tests/test_securite_confort.py
"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-secu-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
from app import bandwidth, config, db, jobs, notify  # noqa: E402


def ok(msg):
    print('  ok  :', msg)


db.init(os.path.join(TMP, 'data', 'hub.db'))
os.makedirs(config.STAGING_DIR, exist_ok=True)

# ------------------------------------------------------------------ lecture en cours
m = bandwidth._matches
ep = 'The Office/Season 02/The Office - S02E05 - Halloween.mkv'
assert m({'Path': '/data/tv/The Office/Season 2/The Office - S02E05 - Halloween.mkv'}, ep)
assert not m({'Path': '/data/tv/The Office/Season 2/The Office - S02E06.mkv'}, ep)
assert m({'Type': 'Episode', 'SeriesName': 'The Office', 'ParentIndexNumber': 2, 'IndexNumber': 5}, ep)
assert not m({'Type': 'Episode', 'SeriesName': 'The Office', 'ParentIndexNumber': 2, 'IndexNumber': 50}, ep)
assert not m({'Type': 'Episode', 'SeriesName': 'Lost', 'ParentIndexNumber': 2, 'IndexNumber': 5}, ep)
assert m({'Type': 'Movie', 'Name': 'Alien'}, 'films/Alien (1979)/Alien (1979).mkv')
assert not m({'Type': 'Movie', 'Name': 'Aliens'}, 'films/Alien (1979)/Alien (1979).mkv')
ok('fichier regarde reconnu par chemin, par serie + SxxEyy ou par titre ; les autres non')

calls = []
bandwidth.servers = lambda c=None: [('http://jf', 'k')]
PLAY = {'now': [{'NowPlayingItem': {'Type': 'Episode', 'SeriesName': 'The Office', 'ParentIndexNumber': 2,
                                    'IndexNumber': 5}, 'PlayState': {'IsPaused': True}}]}
bandwidth.sessions = lambda url, key: PLAY['now']
assert bandwidth.is_playing(ep) is True, 'en pause compte aussi'
j = {'path': ep}
jid = db.run("INSERT INTO jobs(path,series,batch,status,created) VALUES(?,'The Office',1,'verifying',?)", (ep, time.time()))
assert jobs._wait_playback(jid, j) is True
assert db.one('SELECT phase FROM jobs WHERE id=?', (jid,))['phase'] == 'en lecture'
PLAY['now'] = []
assert jobs._wait_playback(jid, j) is False
PLAY['now'] = None


def boom(url, key):
    raise OSError('injoignable')


bandwidth.sessions = boom
assert bandwidth.is_playing(ep) is None and jobs._wait_playback(jid, j) is False, 'Jellyfin muet : on ne bloque pas'
bandwidth.sessions = lambda url, key: [{'NowPlayingItem': {'Path': '/x/The Office - S02E05 - Halloween.mkv'}}]
jobs._PLAY_WAIT[jid] = time.time() - jobs.PLAY_MAX_WAIT_S - 1
assert jobs._wait_playback(jid, j) is False, 'session restee ouverte trop longtemps : on remplace'
ok('remplacement differe pendant la lecture (pause comprise), repris a la fin ; Jellyfin muet ne bloque rien')

# le fichier verifie est garde et le job revient dans la file de verification
staged = jobs.staging_path(jid)
open(staged, 'wb').write(b'x')
seen = []
jobs.PLAY_RETRY_S = 0.1
orig_finalize = jobs.finalize
jobs.finalize = lambda job_id: seen.append(job_id) or ('later' if len(seen) == 1 else None)
import threading  # noqa: E402
threading.Thread(target=jobs.verify_loop, daemon=True).start()
jobs._verify_q.put(jid)
deadline = time.time() + 5
while time.time() < deadline and len(seen) < 2:
    time.sleep(0.05)
time.sleep(0.2)
assert seen == [jid, jid], seen
assert not os.path.exists(staged), 'efface une fois traite'
jobs.finalize = orig_finalize
ok('fichier verifie garde pendant l attente, nouvel essai automatique, efface une fois traite')

# ------------------------------------------------------------------ test de restauration
for i in range(60):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'S',1,1,'{}','h264')", ('S/%d' % i,))
    db.run("INSERT INTO jobs(path,series,batch,status,created) VALUES(?,'S',1,'done',?)", ('S/%d' % i, time.time()))
jobs.backup_db()
okk, msg = jobs.restore_test()
assert okk and 'jobs' in msg, msg
bk = os.path.join(config.DATA_DIR, 'backups')
live_before = db.one('SELECT COUNT(*) n FROM jobs')['n']
last = jobs._backups(bk)[-1]
open(os.path.join(bk, last), 'wb').write(b'pas une base sqlite' * 100)
okk, msg = jobs.restore_test()
assert not okk and 'nouvelle sauvegarde' in msg and 'bonne' in msg, msg
assert jobs.restore_alert() and db.one('SELECT COUNT(*) n FROM jobs')['n'] == live_before
fresh = [f for f in os.listdir(bk) if f.endswith('.db') and '-' in f[4:]]
assert fresh, os.listdir(bk)
assert not [f for f in os.listdir(bk) if f.startswith('.restore-test')], os.listdir(bk)
assert os.path.exists(os.path.join(bk, last + '.bad')), 'sauvegarde abimee mise de cote'
okk, _ = jobs.restore_test()
assert okk and jobs.restore_alert() is None, 'la sauvegarde neuve est la plus recente : test bon'
ok('test de restauration sur une copie ; sauvegarde abimee : alerte et sauvegarde neuve, base en service intacte')

# ------------------------------------------------------------------ bilan hebdomadaire
now = time.time()
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('pc-jordan','x',1,"
             "'[]','{}',?,?)", (now, now))
for i in range(3):
    db.run("INSERT INTO jobs(path,series,batch,status,host_id,src_size,out_size,started,finished,created) "
           "VALUES(?,'W',1,'done',?,?,?,?,?,?)", ('W/%d' % i, hid, int(2e9), int(1e9), now - 3600, now - 60, now))
db.run("INSERT INTO jobs(path,series,batch,status,finished,created,error) VALUES('W/f','W',1,'failed',?,?,'x')", (now, now))
txt = notify.weekly_text(now)
assert '3 fichier(s) réencodé(s), 3.0 Go gagnés' in txt and 'pc-jordan' in txt and '1 échec(s)' in txt, txt
sent = []
notify.configured = lambda: True
notify.send = lambda key, msg, wait=False: sent.append(key) or True
sunday = time.mktime((2026, 12, 6, 20, 30, 0, 0, 0, -1))
real_time = notify.time.time
notify.time.time = lambda: sunday
try:
    notify.check()
    notify.check()
finally:
    notify.time.time = real_time
assert [k for k in sent if k.startswith('weekly-')] == ['weekly-2026-49'], sent
ok('bilan de la semaine : fichiers, Go gagnes, meilleure machine, echecs ; une fois le dimanche soir')

# ------------------------------------------------------------------ heures creuses
c = {'remote_max_mbs': 25, 'night_mbs': 35, 'night_from': 1, 'night_to': 7, 'jellyfin_pct': 40}
at = lambda h: time.mktime((2026, 12, 6, h, 0, 0, 0, 0, -1))  # noqa: E731
assert bandwidth.night(c, at(3)) and not bandwidth.night(c, at(7)) and not bandwidth.night(c, at(22))
c2 = dict(c, night_from=23, night_to=6)
assert bandwidth.night(c2, at(23)) and bandwidth.night(c2, at(2)) and not bandwidth.night(c2, at(12))
assert not bandwidth.night(dict(c, night_mbs=0), at(3))
real_lt = bandwidth.time.localtime
bandwidth.time.localtime = lambda t=None: real_lt(at(3))
try:
    bandwidth.STATE['watching'] = 0
    assert bandwidth.rate(c) == 35_000_000
    bandwidth.STATE['watching'] = 1
    assert bandwidth.rate(c) == 14_000_000, 'Jellyfin reduit aussi la nuit'
finally:
    bandwidth.time.localtime = real_lt
    bandwidth.STATE['watching'] = 0
ok('heures creuses : plafond de nuit (plage a cheval sur minuit comprise), priorite Jellyfin conservee')

# ------------------------------------------------------------------ file par serie
db.run("UPDATE jobs SET status='done', src_size=1000, out_size=400 WHERE status='done'")
for i, (s, size) in enumerate((('A', 100), ('A', 300), ('B', 1000))):
    db.run("INSERT INTO jobs(path,series,batch,status,src_size,created,progress) VALUES(?,?,?,'queued',?,?,0)",
           ('%s/%d' % (s, i), s, 5 + (s == 'B'), size, now))
rows, ratio = jobs.queue_by_series(rate=10.0)
assert abs(ratio - 0.4) < 1e-9
assert [(r['series'], r['n'], r['remaining'], r['gain_est'], r['eta_s']) for r in rows] == [
    ('A', 2, 400, 240, 40), ('B', 1, 1000, 600, 140)], rows
ok('file par serie : reste, place a gagner au ratio mesure, fin estimee cumulee dans l ordre de passage')

# ------------------------------------------------------------------ rafraichissement cible de Jellyfin
import http.server  # noqa: E402

pairs = bandwidth.parse_paths('/series=/tvshows; /movies=/movies, nope, /x=y')
assert pairs == [('/series', '/tvshows'), ('/movies', '/movies')], pairs
assert bandwidth.map_path('/series/The Office/a.mkv', pairs) == '/tvshows/The Office/a.mkv'
assert bandwidth.map_path('/seriesX/a.mkv', pairs) == '/seriesX/a.mkv', 'prefixe sur un dossier entier seulement'
assert bandwidth.map_path('/movies/Alien/a.mkv', bandwidth.parse_paths('/movies=/media/films')) == '/media/films/Alien/a.mkv'
GOT = []


class FakeJF(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])) or b'{}')
        ok_key = 'Token="reenc"' in (self.headers.get('Authorization') or '')
        GOT.append((self.server.name, self.path, body, ok_key))
        self.send_response(204 if ok_key else 401)
        self.end_headers()

    def log_message(self, *a):
        pass


jf = {}
for name in ('prod', 'test'):
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeJF)
    srv.name = name
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    jf[name] = 'http://127.0.0.1:%d' % srv.server_address[1]
st = db.get_settings()
st['transfer'].update(jellyfin_url=jf['prod'], jellyfin_key='lecture', jellyfin_refresh_key='reenc',
                      jellyfin_paths='/movies=/movies, /series=/tvshows', jellyfin2_url=jf['test'],
                      jellyfin2_key='lecture', jellyfin2_refresh_key='reenc',
                      jellyfin2_paths='/movies=/media/films, /series=/media/series')
db.set_settings({'transfer': st['transfer']})
assert bandwidth.refresh_now('/series/S/a.mkv', '/series/S/a.mkv') == 2
assert sorted((g[0], g[1], json.dumps(g[2])) for g in GOT) == [
    ('prod', '/Library/Media/Updated', json.dumps({'Updates': [{'Path': '/tvshows/S/a.mkv', 'UpdateType': 'Modified'}]})),
    ('test', '/Library/Media/Updated', json.dumps({'Updates': [{'Path': '/media/series/S/a.mkv', 'UpdateType': 'Modified'}]}))], GOT
GOT.clear()
assert bandwidth.refresh_now('/movies/Alien/Alien.x264.mkv', '/movies/Alien/Alien.x265.mkv') == 2
upd = {g[0]: g[2]['Updates'] for g in GOT}
assert upd['test'] == [{'Path': '/media/films/Alien/Alien.x264.mkv', 'UpdateType': 'Deleted'},
                       {'Path': '/media/films/Alien/Alien.x265.mkv', 'UpdateType': 'Created'}], upd
GOT.clear()
st['transfer']['jellyfin2_refresh_key'] = 'mauvaise'
db.set_settings({'transfer': st['transfer']})
assert bandwidth.refresh_now('/series/S/a.mkv', '/series/S/a.mkv') == 1, 'cle refusee : note au journal, rien ne casse'
st['transfer'].update(jellyfin2_refresh_key='', jellyfin_refresh_key='')
db.set_settings({'transfer': st['transfer']})
GOT.clear()
assert bandwidth.refresh_targets() == [] and bandwidth.refresh_now('/a', '/a') == 0 and not GOT, 'sans cle dediee : rien'
c3 = {'jellyfin_url': 'http://a', 'jellyfin_refresh_key': 'k', 'jellyfin_paths': '', 'jellyfin2_url': 'http://b',
      'jellyfin2_refresh_key': 'k', 'jellyfin2_paths': '/movies=/media/films'}
assert 'premier serveur' in bandwidth.paths_alert(c3) and 'second' not in bandwidth.paths_alert(c3)
assert bandwidth.paths_alert(dict(c3, jellyfin_paths='/series=/tvshows')) is None
assert bandwidth.paths_alert(dict(c3, jellyfin_refresh_key='', jellyfin_paths='')) is None
ok('Jellyfin prevenu apres remplacement : deux serveurs, dossiers traduits, Deleted + Created si renomme')

from fastapi.testclient import TestClient  # noqa: E402
from app import main  # noqa: E402
client = TestClient(main.app)
main.app.dependency_overrides[main.ui] = lambda: 'admin'
XH = {'X-Requested-With': 'reencode'}
r = client.put('/api/settings', json={'transfer': {'jellyfin_refresh_key': 'reenc', 'jellyfin2_refresh_key': 'reenc',
                                                    'jellyfin_paths': '/movies=/movies;/series=/tvshows;/x=$(rm)'}},
               headers=XH)
assert r.status_code == 200, r.text
t = db.get_settings()['transfer']
assert t['jellyfin_paths'] == '/movies=/movies, /series=/tvshows', t['jellyfin_paths']
shown = client.get('/api/settings').json()['settings']['transfer']
assert shown['jellyfin_refresh_key'] == '********'
client.put('/api/settings', json={'transfer': {'jellyfin_refresh_key': '********'}}, headers=XH)
assert db.get_settings()['transfer']['jellyfin_refresh_key'] == 'reenc', 'cle masquee renvoyee : gardee'
r = client.post('/api/settings/jellyfin-refresh-test', json={'slot': 2, 'key': '********'}, headers=XH)
assert r.status_code == 200, r.text
r = client.post('/api/settings/jellyfin-refresh-test', json={'key': 'fausse'}, headers=XH)
assert r.status_code == 502, r.text
ok('reglages : cle « Reencodearr » masquee et gardee, dossiers verifies, bouton de test')

print('tests securite et confort : OK')
