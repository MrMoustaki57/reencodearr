"""Debit des hosts a distance (hub 1.31.0) :
  - plafond global des envois de sources vers les hosts a distance, avec requetes Range ; reseau local non limite ;
  - debit reduit pendant une lecture Jellyfin depuis l'exterieur (adresse publique, Tailscale ou relais), pas pour
    la maison ni une lecture en pause ; deux serveurs Jellyfin ; reglages et cle masquee ;
  - un host a distance recoit les fichiers qui font gagner le plus de place par Mo transfere.

Lancer depuis le dossier du projet : python tests/test_debit_distant.py
"""
import http.server
import json
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-debit-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
from fastapi.testclient import TestClient  # noqa: E402

from app import bandwidth, config, db, jobs, main  # noqa: E402


def ok(msg):
    print('  ok  :', msg)


db.init(os.path.join(TMP, 'data', 'hub.db'))
os.makedirs(config.STAGING_DIR, exist_ok=True)
client = TestClient(main.app)
main.app.dependency_overrides[main.ui] = lambda: 'admin'
XH = {'X-Requested-With': 'reencode'}

# ------------------------------------------------------------------ fonctions de base
assert bandwidth.parse_range(None, 100) is None
assert bandwidth.parse_range('bytes=10-', 100) == (10, 99)
assert bandwidth.parse_range('bytes=10-19', 100) == (10, 19)
assert bandwidth.parse_range('bytes=-5', 100) == (95, 99)
assert bandwidth.parse_range('bytes=90-500', 100) == (90, 99)
for bad in ('bytes=100-', 'bytes=5-2', 'items=1-2', 'bytes=0-1,4-5'):
    try:
        bandwidth.parse_range(bad, 100)
        raise AssertionError(bad)
    except ValueError:
        pass
playing = {'NowPlayingItem': {'Name': 'x'}, 'PlayState': {'IsPaused': False}}
S = [dict(playing, RemoteEndPoint='81.2.69.142'),                     # exterieur
     dict(playing, RemoteEndPoint='192.168.1.52'),                    # maison
     dict(playing, RemoteEndPoint='100.101.2.3'),                     # Tailscale : ami, exterieur
     dict(playing, RemoteEndPoint='::ffff:90.12.34.56'),             # exterieur en IPv6
     {'NowPlayingItem': {}, 'PlayState': {'IsPaused': True}, 'RemoteEndPoint': '81.2.69.143'},   # en pause
     {'RemoteEndPoint': '81.2.69.144'},                               # connecte, rien en lecture
     dict(playing, RemoteEndPoint='10.66.0.1')]                       # relais (adresse privee)
assert bandwidth.count_watching(S) == 3
assert bandwidth.count_watching(S, {'10.66.0.1'}) == 4
ok('lectures exterieures : adresse publique, Tailscale ou relais ; maison, pause et inactifs ignores')

bandwidth.STATE['watching'] = 0
assert bandwidth.rate({'remote_max_mbs': 25, 'jellyfin_pct': 40}) == 25_000_000
bandwidth.STATE['watching'] = 1
assert bandwidth.rate({'remote_max_mbs': 25, 'jellyfin_pct': 40}) == 10_000_000
assert bandwidth.rate({'remote_max_mbs': 0, 'jellyfin_pct': 40}) == 0
bandwidth.STATE['watching'] = 0
b = bandwidth.Bucket()
waits = [b.delay(1_000_000, 10_000_000) for _ in range(20)]
assert waits[-1] > 1.4, waits      # 20 Mo a 10 Mo/s : ~2 s moins l'a-coup tolere
ok('debit permis : plafond, reduit pendant une lecture Jellyfin exterieure ; seau a jetons partage')

# ------------------------------------------------------------------ reglages
r = client.put('/api/settings', json={'transfer': {'remote_max_mbs': 8, 'jellyfin_url': 'http://192.168.1.121:15096/',
                                                    'jellyfin_key': 'ab12-CD34 ', 'jellyfin_pct': 1,
                                                    'relay_ips': '10.66.0.1; 172.16.5.1, nope!'}}, headers=XH)
assert r.status_code == 200, r.text
t = db.get_settings()['transfer']
assert t == dict(t, remote_max_mbs=8.0, jellyfin_url='http://192.168.1.121:15096', jellyfin_key='ab12CD34',
                 jellyfin_pct=5, relay_ips='10.66.0.1,172.16.5.1'), t
shown = client.get('/api/settings').json()['settings']['transfer']
assert shown['jellyfin_key'] == '********' and shown['jellyfin2_key'] == ''
assert client.put('/api/settings', json={'transfer': {'jellyfin_key': '********'}}, headers=XH).status_code == 200
assert db.get_settings()['transfer']['jellyfin_key'] == 'ab12CD34', 'cle masquee renvoyee : gardee'
assert client.put('/api/settings', json={'transfer': {'jellyfin_url': 'http://x;rm'}}, headers=XH).status_code == 400
assert 'transfer' in client.get('/api/status').json()
ok('reglages : valeurs bornees, cle masquee et conservee, adresse verifiee, etat dans /api/status')

# ------------------------------------------------------------------ deux serveurs Jellyfin factices
SESS = {'a': [], 'b': []}


class FakeJellyfin(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        name = self.server.name
        if 'Token="good"' not in (self.headers.get('Authorization') or ''):
            self.send_response(401)
            self.end_headers()
            return
        body = json.dumps(SESS[name]).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


urls = {}
for name in ('a', 'b'):
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), FakeJellyfin)
    srv.name = name
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    urls[name] = 'http://127.0.0.1:%d' % srv.server_address[1]
client.put('/api/settings', json={'transfer': {'jellyfin_url': urls['a'], 'jellyfin_key': 'good',
                                               'jellyfin2_url': urls['b'], 'jellyfin2_key': 'good',
                                               'relay_ips': '', 'jellyfin_pct': 40, 'remote_max_mbs': 25,
                                               'night_mbs': 0}}, headers=XH)   # heures creuses coupees : test valable a toute heure
bandwidth.check()
assert bandwidth.STATE['watching'] == 0 and not bandwidth.STATE['error']
SESS['b'] = [dict(playing, RemoteEndPoint='81.2.69.142')]
bandwidth.check()
assert bandwidth.STATE['watching'] == 1 and bandwidth.rate() == 10_000_000
SESS['b'] = []
bandwidth.check()
assert bandwidth.STATE['watching'] == 0 and bandwidth.rate() == 25_000_000
r = client.post('/api/settings/jellyfin-test', json={'slot': 2, 'url': urls['b'], 'key': '********'}, headers=XH)
assert r.status_code == 200 and r.json() == {'sessions': 0, 'watching': 0}, r.text
r = client.post('/api/settings/jellyfin-test', json={'url': urls['a'], 'key': 'wrong'}, headers=XH)
assert r.status_code == 502, r.text
ok('Jellyfin : deux serveurs surveilles, lecture exterieure sur le second = debit reduit, bouton de test')

# ------------------------------------------------------------------ envoi de la source limite au host a distance
os.makedirs(os.path.join(TMP, 'series', 'S'), exist_ok=True)
SRC = os.path.join(TMP, 'series', 'S', 'e1.mkv')
data = os.urandom(3_000_000)
open(SRC, 'wb').write(data)
now = time.time()


def mk_host(name, remote):
    tok = 'tok-' + name
    hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created,policy) "
                 "VALUES(?,?,1,'[\"0\"]','{}',?,?,?)", (name, __import__('hashlib').sha256(tok.encode()).hexdigest(),
                                                        now, now, json.dumps({'remote': remote})))
    return hid, tok


far, far_tok = mk_host('ami', True)
near, near_tok = mk_host('tour', False)
st = os.stat(SRC)
db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES('S/e1.mkv','S',?,?,'{}','h264')",
       (st.st_size, int(st.st_mtime)))


def job_for(hid):
    jid = db.run("INSERT INTO jobs(path,series,batch,status,host_id,gpu,created,src_size,src_mtime,claim_token,"
                 "lease_until) VALUES('S/e1.mkv','S',1,'encoding',?,'0',?,?,?,'jt',?)",
                 (hid, now, st.st_size, int(st.st_mtime), now + 600))
    return jid


def get(jid, tok, rng=None):
    h = {'Authorization': 'Bearer ' + tok, 'X-Job-Token': 'jt'}
    if rng:
        h['Range'] = rng
    t0 = time.time()
    r = client.get('/api/agent/jobs/%d/source' % jid, headers=h)
    return r, time.time() - t0


client.put('/api/settings', json={'transfer': {'remote_max_mbs': 2}}, headers=XH)      # 2 Mo/s
jid = job_for(far)
r, dt = get(jid, far_tok)
assert r.status_code == 200 and r.content == data, (r.status_code, len(r.content))
assert dt > 0.9, 'limite a 2 Mo/s : 3 Mo en plus d une seconde (%.2f s)' % dt
r, dt = get(jid, far_tok, 'bytes=1000000-1999999')
assert r.status_code == 206 and r.content == data[1000000:2000000], r.status_code
assert r.headers['content-range'] == 'bytes 1000000-1999999/%d' % len(data)
r, _ = get(jid, far_tok, 'bytes=9999999-')
assert r.status_code == 416
db.run("UPDATE jobs SET status='done' WHERE id=?", (jid,))
jid = job_for(near)
r, dt = get(jid, near_tok)
assert r.status_code == 200 and r.content == data and dt < 0.8, dt
db.run("UPDATE jobs SET status='done' WHERE id=?", (jid,))
ok('source vers un host a distance : debit plafonne, morceaux (Range) exacts ; reseau local sans limite')

# ------------------------------------------------------------------ choix des fichiers pour un host a distance
db.run("UPDATE jobs SET status='done' WHERE status!='done'")
# (taille Mo, duree s, hauteur, codec) : un 1080p H.264 a 20 Mbit/s rapporte beaucoup plus par Mo qu'un 1080p a 3 Mbit/s
files = [(300, 800, 1080, 'h264'), (2000, 800, 1080, 'h264'), (900, 800, 1080, 'hevc'), (250, 1500, 480, 'h264')]
for i, (mb, dur, h, codec) in enumerate(files):
    p = 'R/%d.mkv' % i
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'R',?,1,?,?)",
           (p, mb * 10 ** 6, json.dumps({'duration': dur, 'height': h}), codec))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,'R',2,'queued',?,?,1)",
           (p, now, mb * 10 ** 6))
H = {h: db.one('SELECT * FROM hosts WHERE id=?', (h,)) for h in (far, near)}
got = jobs.claim(H[far], '0')
assert got['path'] == 'R/1.mkv', got['path']
got2 = jobs.claim(H[near], '0')
assert got2['path'] == 'R/0.mkv', 'host local : ordre de la file'
ok('host a distance : le fichier au plus fort gain par Mo transfere ; host local : ordre de la file')

print('tests debit distant : OK')
