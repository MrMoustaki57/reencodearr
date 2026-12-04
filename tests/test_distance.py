"""Hosts a distance et fichiers 4K HDR (hub 1.23.0 / agent 1.12.0) :
  - adresse du hub pour les hosts a distance : commande d'installation, script, host marque « a distance », et
    adresse annoncee au heartbeat (un host du reseau local ne bascule jamais sur le relais, et inversement) ;
  - limites par host : taille maximale de la source et definition maximale (pas de 4K) ;
  - envoi du resultat en morceaux avec reprise, et telechargement de la source repris par requete Range ;
  - HDR : 10 bits, colorimetrie et metadonnees HDR10 gardees, controle du hub, Dolby Vision sans repli ignore.

ffmpeg avec libx265 sert au test HDR (saute sinon). Lancer : python tests/test_distance.py
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-distance-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import agents, config, db, jobs, library, main, security  # noqa: E402

agent.log = lambda msg: None
agent.STOP.wait = lambda t=None: None       # pas d'attente entre deux essais
agent.CFG.update(dir=TMP, hub='http://hub', token='t', ffmpeg=shutil.which('ffmpeg') or 'ffmpeg')


def ok(msg):
    print('  ok  :', msg)


db.init(os.path.join(TMP, 'data', 'hub.db'))
os.makedirs(config.STAGING_DIR, exist_ok=True)
client = TestClient(main.app)
main.app.dependency_overrides[main.ui] = lambda: 'admin'
XH = {'X-Requested-With': 'reencode'}

# ------------------------------------------------------------------ adresse des hosts a distance
r = client.post('/api/hosts/enroll', json={'os': 'linux', 'remote': True}, headers=XH)
assert r.status_code == 400 and 'distance' in r.json()['detail'], r.text
for bad in ('ftp://x', 'https://x;rm -rf /'):
    assert client.put('/api/settings', json={'remote_url': bad}, headers=XH).status_code == 400, bad
assert client.put('/api/settings', json={'public_url': 'http://192.168.1.78:8095',
                                         'remote_url': 'https://reencodearr.example.org/'}, headers=XH).status_code == 200
assert db.get_settings()['remote_url'] == 'https://reencodearr.example.org'
r = client.post('/api/hosts/enroll', json={'os': 'windows', 'remote': True}, headers=XH).json()
assert r['remote'] and r['url'] == 'https://reencodearr.example.org', r
assert "https://reencodearr.example.org/enroll/" in r['command'], r['command']
code = r['command'].split('/enroll/')[1].split('/')[0]
script = client.get('/enroll/%s/windows' % code).text
assert "'https://reencodearr.example.org'" in script and '192.168.1.78' not in script
local = client.post('/api/hosts/enroll', json={'os': 'linux'}, headers=XH).json()
assert not local['remote'] and 'http://192.168.1.78:8095/enroll/' in local['command'], local
lcode = local['command'].split('/enroll/')[1].split()[0].strip("'")
assert 'http://192.168.1.78:8095' in client.get('/enroll/' + lcode).text
far = client.post('/api/agent/register', json={'code': code, 'name': 'ami', 'info': {}}).json()
near = client.post('/api/agent/register', json={'code': lcode, 'name': 'tour', 'info': {}}).json()
assert agents.policy(db.one('SELECT * FROM hosts WHERE id=?', (far['host_id'],)))['remote']
assert not agents.policy(db.one('SELECT * FROM hosts WHERE id=?', (near['host_id'],)))['remote']


def beat(token):
    return client.post('/api/agent/heartbeat', json={'info': {'version': '1.12.0', 'gpus': []}},
                       headers={'Authorization': 'Bearer ' + token}).json()


assert beat(far['token'])['hub_url'] == 'https://reencodearr.example.org'
assert beat(near['token'])['hub_url'] == 'http://192.168.1.78:8095'
# machine non persistante inscrite avec une cle LOCALE, puis passee « Host a distance » : le script relu a chaque
# demarrage doit donner l'adresse du relais (PC-JORDAN relisait en boucle un script vers l'adresse locale)
np = client.post('/api/hosts/enroll', json={'os': 'windows', 'reusable': True}, headers=XH).json()
npcode = np['command'].split('/enroll/')[1].split('/')[0]
assert "'http://192.168.1.78:8095'" in client.get('/enroll/%s/windows' % npcode).text
nph = client.post('/api/agent/register', json={'code': npcode, 'name': 'cousin', 'info': {}}).json()
assert "'http://192.168.1.78:8095'" in client.get('/enroll/%s/windows' % npcode).text, 'pas encore a distance'
r = client.patch('/api/hosts/%d' % nph['host_id'], json={'policy': {'remote': True}}, headers=XH)
assert r.status_code == 200, r.text
s2 = client.get('/enroll/%s/windows' % npcode).text
assert "'https://reencodearr.example.org'" in s2 and '192.168.1.78' not in s2, 'host passe a distance : script du relais'
assert beat(client.post('/api/agent/register', json={'code': npcode, 'name': 'cousin', 'info': {}}).json()['token'])[
    'hub_url'] == 'https://reencodearr.example.org'
assert client.put('/api/settings', json={'remote_url': ''}, headers=XH).status_code == 200
assert beat(far['token'])['hub_url'] == '', 'sans adresse a distance : le host a distance ne bascule pas'
ok('host a distance : commande, script et adresse annoncee au heartbeat ; le local garde l adresse locale ; '
   'cle reutilisable d un host passe a distance : script du relais')

# ------------------------------------------------------------------ limites par host
p = agents.check_policy({'max_source_gb': 8, 'max_height': 1080, 'remote': True})
assert (p['max_source_gb'], p['max_height'], p['remote']) == (8, 1080, True), p
assert agents.check_policy({'max_source_gb': 2.5})['max_source_gb'] == 2.5
for bad in ({'max_source_gb': -1}, {'max_source_gb': 'x'}, {'max_source_gb': True}, {'max_height': 1000}):
    try:
        agents.check_policy(bad)
        raise AssertionError(bad)
    except ValueError:
        pass
now = time.time()
files = [('Big/a.mkv', 20e9, 1080, 1920), ('UHD/b.mkv', 5e9, 2160, 3840), ('Scope/c.mkv', 5e9, 1600, 3840),
         ('Ok/d.mkv', 3e9, 1080, 1920)]
for i, (path, size, h, w) in enumerate(files):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,?,?,1,?,'h264')",
           (path, path.split('/')[0], int(size), json.dumps({'duration': 10, 'height': h, 'width': w})))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,?,?,'queued',?,?,1)",
           (path, path.split('/')[0], i + 1, now, int(size)))
hids = []
for name, pol in (('distant', {'max_source_gb': 8, 'max_height': 1080}), ('local', {})):
    hids.append(db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created,policy) "
                       "VALUES(?,?,1,'[\"0\",\"1\"]','{}',?,?,?)", (name, name, now, now, json.dumps(pol))))
h_far, h_loc = (db.one('SELECT * FROM hosts WHERE id=?', (i,)) for i in hids)
j = jobs.claim(h_far, '0')
assert j['path'] == 'Ok/d.mkv', j
assert jobs.claim(h_far, '1') is None, 'plus rien de petit ni de 1080p pour le host limite'
assert jobs.claim(h_loc, '0')['path'] == 'Big/a.mkv' and jobs.claim(h_loc, '1')['path'] == 'UHD/b.mkv'
ok('limites : le host a distance ne prend ni les gros fichiers ni la 4K (Scope compris), les autres si')

# ------------------------------------------------------------------ envoi en morceaux (hub)
db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES('Up/e.mkv','Up',1000,1,'{}','h264')")
jid = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,host_id,gpu,claim_token,"
             "lease_until) VALUES('Up/e.mkv','Up',9,'uploading',?,1000,1,?,'0','tok',?)", (now, hids[1], now + 600))
data = bytes(range(256)) * 4    # 1024 octets
H = {'Authorization': 'Bearer local', 'X-Job-Token': 'tok'}
security_sha = security.sha
db.run('UPDATE hosts SET token_hash=? WHERE id=?', (security_sha('local'), hids[1]))


def put(offset, body, total=len(data)):
    return client.put('/api/agent/jobs/%d/result' % jid, content=body,
                      headers=dict(H, **{'X-Upload-Offset': str(offset), 'X-Upload-Total': str(total)}))


assert client.get('/api/agent/jobs/%d/result' % jid, headers=H).json()['received'] == 0
assert put(0, data[:300]).json() == {'received': 300}
r = put(500, data[500:600])
assert r.status_code == 416 and r.json()['received'] == 300, r.text
assert put(200, data[200:700]).json() == {'received': 700}, 'un morceau renvoye en partie ecrase la fin'
assert client.get('/api/agent/jobs/%d/result' % jid, headers=H).json()['received'] == 700
assert put(700, data[700:], total=10 ** 12).status_code == 413
assert client.get('/api/agent/jobs/%d/result' % jid, headers=dict(H, **{'X-Job-Token': 'autre'})).status_code == 409
jobs._verify_q.put = lambda x: None
r = put(700, data[700:]).json()
assert r['status'] == 'verifying', r
with open(jobs.staging_path(jid), 'rb') as f:
    assert f.read() == data
assert not os.path.exists(jobs.chunk_part(jid, 'tok'))
open(jobs.chunk_part(jid, 'tok'), 'wb').close()
open(jobs.chunk_part(4242, 'x'), 'wb').close()
jobs.clean_chunks()
assert not any(f.endswith('.chunks') for f in os.listdir(config.STAGING_DIR)), os.listdir(config.STAGING_DIR)
os.makedirs(os.path.join(TMP, 'series', 'Src'))
with open(os.path.join(TMP, 'series', 'Src', 'g.mkv'), 'wb') as f:
    f.write(data)
jsrc = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,host_id,gpu,claim_token,lease_until)"
              " VALUES('Src/g.mkv','Src',9,'encoding',?,1024,1,?,'1','t3',?)", (now, hids[1], now + 600))
r = client.get('/api/agent/jobs/%d/source' % jsrc, headers=dict(H, **{'X-Job-Token': 't3', 'Range': 'bytes=1000-'}))
assert r.status_code == 206 and r.content == data[1000:], (r.status_code, len(r.content))
ok('hub : resultat recu par morceaux, reprise a la bonne position, fichiers abandonnes effaces ; source servie par plages')


# ------------------------------------------------------------------ envoi et telechargement (agent)
class Resp(io.BytesIO):
    def __init__(self, body, status=200):
        super().__init__(body)
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


class FakeHub:
    """Hub simule pour urllib : coupe certaines requetes en route."""

    def __init__(self, source=b''):
        self.got, self.source, self.cuts, self.log = bytearray(), source, [], []

    def urlopen(self, req, timeout=None):
        url, method = req.full_url, req.get_method()
        self.log.append((method, url.rsplit('/', 1)[-1], dict(req.header_items())))
        cut = self.cuts.pop(0) if self.cuts else None
        if url.endswith('/source'):
            start = int((req.get_header('Range') or 'bytes=0-')[6:-1])
            body = self.source[start:]
            if cut is not None:
                body = body[:cut]       # connexion coupee apres cut octets
                return CutResp(body, 206 if start else 200)
            return Resp(body, 206 if start else 200)
        if method == 'GET':
            return Resp(json.dumps({'received': len(self.got)}).encode())
        off = int(req.get_header('X-upload-offset'))
        total = int(req.get_header('X-upload-total'))
        if off > len(self.got):
            raise urllib.error.HTTPError(url, 416, 'reprendre', {}, None)
        del self.got[off:]
        body = b''.join(iter(lambda: req.data.read(), b''))
        if cut is not None:
            self.got += body[:cut]
            raise urllib.error.URLError('connexion coupee')
        self.got += body
        if len(self.got) == total:
            return Resp(json.dumps({'status': 'verifying'}).encode())
        return Resp(json.dumps({'received': len(self.got)}).encode())


class CutResp(Resp):
    def read(self, n=-1):
        chunk = super().read(n)
        if not chunk:
            raise ConnectionResetError('connexion coupee')
        return chunk


REAL_URLOPEN = agent.urllib.request.urlopen
agent.UPLOAD_CHUNK = 1000
payload = os.urandom(3500)
out = os.path.join(TMP, 'out.mkv')
with open(out, 'wb') as f:
    f.write(payload)
hub = FakeHub()
hub.cuts = [None, None, 400]        # GET, 1er morceau, 2e morceau coupe apres 400 octets
agent.urllib.request.urlopen = hub.urlopen
job = {'id': 5, 'token': 'tok', 'size': 3500}
agent.upload(job, out, lambda *a: False)
assert bytes(hub.got) == payload, (len(hub.got), len(payload))
offsets = [h.get('X-upload-offset') for m, _, h in hub.log if m == 'PUT']
assert offsets == ['0', '1000', '1400', '2400', '3400'], offsets
ok('agent : resultat envoye par morceaux, repris apres une coupure la ou le hub s etait arrete')

src = os.urandom(5000)
hub = FakeHub(src)
hub.cuts = [1200, 2000]
agent.urllib.request.urlopen = hub.urlopen
dest = os.path.join(TMP, 'source.mkv')
agent.download({'id': 6, 'token': 'tok', 'size': 5000}, dest, lambda *a: False)
with open(dest, 'rb') as f:
    assert f.read() == src
ranges = [h.get('Range') for _, _, h in hub.log]
assert ranges == [None, 'bytes=1200-', 'bytes=3200-'], ranges
ok('agent : source reprise par requete Range apres deux coupures')


class OldHub(FakeHub):
    def urlopen(self, req, timeout=None):
        if req.get_method() == 'GET':
            raise urllib.error.HTTPError(req.full_url, 405, 'Method Not Allowed', {}, None)
        self.got += b''.join(iter(lambda: req.data.read(), b''))
        self.log.append(dict(req.header_items()))
        return Resp(b'{"status": "verifying"}')


hub = OldHub()
agent.urllib.request.urlopen = hub.urlopen
agent.upload(job, out, lambda *a: False)
assert bytes(hub.got) == payload and 'X-upload-offset' not in hub.log[0]
agent.urllib.request.urlopen = REAL_URLOPEN
ok('agent : ancien hub (sans envoi en morceaux) : le fichier part en une seule fois')

# ------------------------------------------------------------------ HDR : commandes
q = {'cpu_preset': 'ultrafast', 'cpu_crf': 28, 'preset': 'p5', 'tune': 'hq', 'cq': 26, 'lookahead': 20, 'bframes': 3,
     'maxrate_pct': 0, 'qsv_preset': 'slow', 'qsv_quality': 25, 'amd_qp': 24}
hdr_stream = {'index': 0, 'codec_type': 'video', 'codec_name': 'av1', 'pix_fmt': 'yuv420p10le',
              'color_primaries': 'bt2020', 'color_transfer': 'smpte2084', 'color_space': 'bt2020nc',
              'color_range': 'tv', 'avg_frame_rate': '24/1'}


def fake_maps(stream):
    def maps(src, info=None):
        if info is not None:
            info.update(fps=24, video=stream)
        return ['-map', '0:0']
    return maps


real_maps = agent.stream_maps
agent.stream_maps = fake_maps(hdr_stream)
agent.mastering_params = lambda src: 'master-display=G(1,2)B(3,4)R(5,6)WP(7,8)L(9,10):max-cll=1000,400'
agent.nvenc_caps = lambda gpu: {'temporal_aq': True, 'bframes': True}
for gpu, hw, want in (('0', False, ['-pix_fmt:v:0', 'p010le']), ('0', True, []), (agent.QSV, False, ['p010le']),
                      (agent.VAAPI, False, ['format=p010|vaapi,hwupload']), (agent.AMF, True, ['p010le']),
                      ('cpu', False, ['yuv420p10le'])):
    cmd = agent.build_cmd({'id': 1, 'quality': q, 'video_kbps': 0}, gpu, 'in.mkv', 'out.mkv', hw)
    line = ' '.join(cmd)
    assert '-profile:v:0 main10' in line, (gpu, line)
    assert '-color_trc:v:0 smpte2084' in line and '-color_primaries:v:0 bt2020' in line, line
    for w in want:
        assert w in line, (gpu, hw, w, line)
    if gpu == '0' and hw:
        assert 'p010le' not in line, 'images CUDA : pas de conversion logicielle'
    if gpu == 'cpu':
        assert 'hdr10=1' in line and 'master-display=G(1,2)' in line, line
sdr = dict(hdr_stream, pix_fmt='yuv420p', color_transfer='bt709', color_primaries='bt709', color_space='bt709')
agent.stream_maps = fake_maps(sdr)
line = ' '.join(agent.build_cmd({'id': 1, 'quality': q, 'video_kbps': 0}, agent.VAAPI, 'in', 'out', False))
assert 'main10' not in line and 'format=nv12|vaapi' in line and 'hdr10' not in line, line
dv = dict(hdr_stream, side_data_list=[{'side_data_type': 'DOVI configuration record', 'dv_profile': 5,
                                       'dv_bl_signal_compatibility_id': 0}])
agent.stream_maps = fake_maps(dv)
try:
    agent.build_cmd({'id': 1, 'quality': q, 'video_kbps': 0}, '0', 'in', 'out', True)
    raise AssertionError('Dolby Vision profil 5 accepte')
except agent.Unsupported as e:
    assert 'Dolby Vision profil 5' in str(e)
agent.stream_maps = fake_maps(dict(dv, side_data_list=[{'side_data_type': 'DOVI configuration record',
                                                        'dv_profile': 8, 'dv_bl_signal_compatibility_id': 1}]))
agent.build_cmd({'id': 1, 'quality': q, 'video_kbps': 0}, '0', 'in', 'out', True)
agent.stream_maps = real_maps
ok('commandes : Main 10 et colorimetrie gardees sur tous les encodeurs, Dolby Vision sans repli refuse')

# ------------------------------------------------------------------ HDR : controle du hub et fichier ignore
s_hdr = library.summarize({'streams': [dict(hdr_stream)], 'format': {'duration': '10'}})
assert (s_hdr['bits'], s_hdr['hdr']) == (10, 'HDR10'), s_hdr
s_8 = library.summarize({'streams': [dict(hdr_stream, codec_name='hevc', pix_fmt='yuv420p')], 'format': {'duration': '10'}})
assert s_8['bits'] == 8
db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec,issues) VALUES('Dv/f.mkv','Dv',100,1,'{}','av1','[]')")
jdv = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,host_id,gpu,claim_token,lease_until)"
             " VALUES('Dv/f.mkv','Dv',9,'encoding',?,100,1,?,'0','t2',?)", (now, hids[1], now + 600))
assert client.post('/api/agent/jobs/%d/fail' % jdv, json={'reason': 'Dolby Vision profil 5', 'skip': True},
                   headers={'Authorization': 'Bearer local', 'X-Job-Token': 't2'}).status_code == 200
row = db.one('SELECT status FROM jobs WHERE id=?', (jdv,))
ep = db.one("SELECT bad,issues FROM episodes WHERE path='Dv/f.mkv'")
assert row['status'] == 'skipped' and not ep['bad'] and json.loads(ep['issues'])[0]['src'] == 'skip', (dict(row), dict(ep))
ok('hub : HDR et profondeur lus par le controle ; fichier refuse par l agent ignore sans etre marque defectueux')

# ------------------------------------------------------------------ HDR : vrai encodage (CPU)
ff = shutil.which('ffmpeg')
encs = subprocess.run([ff, '-hide_banner', '-encoders'], capture_output=True, text=True).stdout if ff else ''
if 'libx265' in encs:
    import importlib
    importlib.reload(agent)     # vraies fonctions (stream_maps, mastering_params) apres les simulations
    agent.log = lambda msg: None
    agent.CFG.update(dir=TMP, hub='http://hub', token='t', ffmpeg=ff)
    src = os.path.join(TMP, 'hdr.mkv')
    # source HEVC HDR10 : x265 ecrit toujours la colorimetrie (VUI) et les metadonnees HDR10 dans le flux
    subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=24:d=1', '-pix_fmt', 'yuv420p10le',
                    '-c:v', 'libx265', '-x265-params',
                    'log-level=error:colorprim=bt2020:transfer=smpte2084:colormatrix=bt2020nc:hdr10=1:'
                    'master-display=G(8500,39850)B(6550,2300)R(35400,14600)WP(15635,16450)L(10000000,1):max-cll=1000,400',
                    '-color_primaries', 'bt2020', '-color_trc', 'smpte2084', '-colorspace', 'bt2020nc', src],
                   check=True, capture_output=True)
    assert library.summarize(library.ffprobe(src))['hdr'] == 'HDR10', library.ffprobe(src)['streams'][0]
    out = os.path.join(TMP, 'hdr-out.mkv')
    cmd = agent.build_cmd({'id': 1, 'quality': q, 'video_kbps': 0}, 'cpu', src, out, False)
    assert subprocess.run(cmd, capture_output=True).returncode == 0
    sa, sb = library.summarize(library.ffprobe(src)), library.summarize(library.ffprobe(out))
    assert (sb['codec'], sb['bits'], sb['hdr']) == ('hevc', 10, 'HDR10'), sb
    assert agent.mastering_params(out).startswith('master-display=G(8500,39850)'), agent.mastering_params(out)
    assert 'max-cll=1000,400' in agent.mastering_params(out)
    ok('vrai encodage HDR10 (CPU) : 10 bits, PQ/BT.2020 et metadonnees HDR10 gardes')
else:
    print('  saute : ffmpeg sans libx265')

shutil.rmtree(TMP, ignore_errors=True)
print('tests hosts a distance et HDR : OK')
