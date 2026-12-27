"""Hub 1.45.0 / agent 1.18.0 :
  - carte partagee : l'encodage s'arrete quand un autre programme prend la carte, puis repart sans retelecharger ;
    la memoire prise par ffmpeg lui-meme n'est jamais comptee comme celle d'un autre ;
  - pool en reconstruction ou en controle : plus aucun fichier distribue, message, reprise au retour a la normale,
    pause de l'utilisateur jamais modifiee ; lecture par l'API JSON-RPC du TrueNAS (faux serveur wss) ;
  - mode « disques fragiles » : une lecture a la fois, horaires, debit plafonne, pas de lecture directe ;
  - essai d'un fichier pendant que la file reste en pause ; bouton « Nouveaux disques installes ».

Lancer depuis le dossier du projet : python tests/test_disques_145.py
"""
import asyncio
import base64
import hashlib
import json
import os
import shutil
import socket
import ssl
import struct
import subprocess
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix='rh-145-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
for d in ('data', 'series', 'films'):
    os.makedirs(os.path.join(TMP, d), exist_ok=True)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import agents, backup, bandwidth, db, disks, jobs, journal, library, main, notify, pretest, truenas, wake  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
journal.info = journal.warn = journal.error = lambda *a, **k: None
agent.log = lambda *a: None
now = time.time()


def ok(msg):
    print('  ok  :', msg)


def wait_for(cond, s=10):
    end = time.time() + s
    while not cond():
        assert time.time() < end, 'trop long'
        time.sleep(0.02)


# ------------------------------------------------------------------ carte partagee (agent)
MEM = {'0': 2}
agent.card_memory = lambda: dict(MEM)
agent.STATE['policy'] = {}
MEM['0'] = 5000
agent.update_cards(now)
assert not agent.card_taken('0'), 'reglage a 0 : pas de surveillance'
agent.STATE['policy'] = {'gpu_share_mb': 1000}
agent.update_cards(now)
assert '5000 Mo' in agent.card_taken('0')
agent.STATE.update(enabled=True, paused=False, updating=False, gpus=['0'], waiting='', local_pause=False)
agent.slot_ok = lambda g: True
assert not agent.can_work('0'), 'carte prise : aucun nouveau fichier'
MEM['0'] = 2
agent.update_cards(now + 5)
assert agent.card_taken('0'), 'reprise seulement apres CARD_LINGER_S'
agent.update_cards(now + agent.CARD_LINGER_S)
assert not agent.card_taken('0') and agent.can_work('0')
ok('carte prise au-dela du seuil, rendue 15 s apres ; rien sans reglage')

# un encodage 4K gourmand n'est pas pris pour un autre programme ; Freyja par-dessus, si
agent._OWN['0'] = {'t': now, 'base': 2, 'mb': 0}
MEM['0'] = 1802
agent.update_cards(now + 5)
agent.update_cards(now + 300)
assert agent._OWN['0']['mb'] == 1800 and not agent.card_taken('0')
MEM['0'] = 5900
agent.update_cards(now + 305)
assert agent.card_taken('0')
agent.CARDS.clear()
# Freyja arrive pendant les premieres secondes de l'encodage : vue quand meme (part de ffmpeg plafonnee)
agent._OWN['0'] = {'t': now, 'base': 2, 'mb': 0}
agent.update_cards(now + 5)
assert agent.card_taken('0')
agent.CARDS.clear()
agent._OWN.clear()
# encodage lance pendant la mesure : la mesure est ignoree
MEM['0'] = 1500


def late_memory():
    agent._OWN['0'] = {'t': now, 'base': 2, 'mb': 0}
    return dict(MEM)


agent.card_memory = late_memory
agent.update_cards(now)
assert not agent.card_taken('0')
agent._OWN.clear()
agent.card_memory = lambda: dict(MEM)
ok('memoire de ffmpeg reconnue comme la sienne, meme en 4K ; autre programme vu pendant le demarrage')

# de bout en bout : ffmpeg (ici sleep) arrete, source gardee, encodage refait quand la carte revient
MEM['0'] = 2
agent.CARD_LINGER_S = 0
agent.CardWatch.every = 0.05
agent.KeepAlive.every = 0.1
agent.CFG.update(dir=os.path.join(TMP, 'agent'), hub='http://127.0.0.1:1', token='x', ffmpeg='ffmpeg')
phases, runs = [], []


def fake_call(method, path, body=None, **k):
    phases.append((path.rsplit('/', 1)[-1], (body or {}).get('phase'), (body or {}).get('requeue')))
    return {'cancel': False}


agent.call = fake_call


def fake_cmd(job, gpu, src, out, hw):
    runs.append(hw)
    if len(runs) == 1:
        return [sys.executable, '-c', 'import time; time.sleep(60)']
    return [sys.executable, '-c', 'open(%r, "w").write("ok")' % out]


agent.build_cmd = fake_cmd
t = agent.Task({'id': 1, 'path': 'S/a.mkv', 'size': 3, 'duration': 10, 'token': 't'}, '0', '0')
os.makedirs(t.work)
open(t.src, 'w').write('src')
res = []
th = threading.Thread(target=lambda: res.append(t.encode(check=False)))
th.start()
wait_for(lambda: runs)
time.sleep(0.3)
MEM['0'] = 5900
agent.update_cards()
wait_for(lambda: ('progress', 'ready', None) in phases)
assert len(runs) == 1 and not res and os.path.exists(t.src), 'arrete, source gardee, en attente de la carte'
MEM['0'] = 2
agent.update_cards()
th.join(10)
assert res == [True] and runs == [True, True], (res, runs)
assert not any(p[0] == 'fail' for p in phases), 'aucun echec signale au hub'
ok('encodage arrete, source gardee sur place, refait du debut quand la carte est libre')

# occupation trop longue : rendu au hub sans tentative perdue
MEM['0'] = 5900
agent.update_cards()
agent.GAME_GIVE_UP_S = 0
runs[:] = [True]
assert t.encode(check=False) is False and runs == [True]
assert ('fail', None, True) in phases, phases[-3:]
t.close()
ok('carte prise trop longtemps : fichier rendu au hub sans tentative perdue')

# controle du resultat : fini sur le processeur
calls = []
agent.run_guarded = lambda cmd, gpu='': calls.append(cmd) or subprocess.CompletedProcess(cmd, 0, '', '')
assert agent.check_decode('out.mkv', '0') is None and '-hwaccel' not in calls[0]
ok('controle du resultat fait sur le processeur quand la carte est prise')

assert agents.check_policy({'gpu_share_mb': 1000})['gpu_share_mb'] == 1000 and agents.check_policy({})['gpu_share_mb'] == 0
for bad in (50, True, 'x', -5):
    try:
        agents.check_policy({'gpu_share_mb': bad})
        assert False, bad
    except ValueError:
        pass
ok('reglage par host valide')

# ------------------------------------------------------------------ hub : donnees
for i in range(1, 5):
    p = 'S/S01E0%d.mkv' % i
    os.makedirs(os.path.join(TMP, 'series', 'S'), exist_ok=True)
    f = os.path.join(TMP, 'series', p)
    open(f, 'wb').write(b'x' * 1000)
    st = os.stat(f)
    db.run('INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,?,?,?,?,?)',
           (p, 'S', st.st_size, int(st.st_mtime), json.dumps({'codec': 'h264', 'duration': 10}), 'h264'))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,?,1,'queued',?,?,?)",
           (p, 'S', now, st.st_size, int(st.st_mtime)))
for n in ('A', 'B'):
    db.run('INSERT INTO hosts(name,enabled,gpus_enabled,info,last_seen,policy) VALUES(?,1,?,?,?,?)',
           (n, '["0"]', '{}', now, '{"wake": true}'))
A, B = db.q('SELECT * FROM hosts ORDER BY id')


def free(j, status='queued'):
    db.run("UPDATE jobs SET status=?,phase='',trial=0,urgent=0,host_id=NULL WHERE id=?", (status, j['id']))


# ------------------------------------------------------------------ pool
sent = []
notify.send = lambda key, msg, wait=False: sent.append((key, msg)) or True
ONLINE = {'status': 'ONLINE', 'scan': {'function': 'SCRUB', 'state': 'FINISHED', 'percentage': 100.0}}
RESIL = {'status': 'DEGRADED', 'scan': {'function': 'RESILVER', 'state': 'SCANNING', 'percentage': 41.7}}
disks.apply(ONLINE, now)
assert not sent and disks.hold() == ''
disks.apply(RESIL, now)
assert jobs.claim(A, '0') is None and 'reconstruction en cours (42 %)' in disks.hold()
assert len(sent) == 1 and 's\'arrête seule' in sent[0][1] and db.get_settings()['paused'] is False
assert wake.host_need(A) == (False, ''), 'pas de reveil du PC pour rien'
assert disks.scan_wait() and pretest.run_once() == 0
disks.apply(RESIL, now + 300)
assert len(sent) == 1, 'un seul message par operation'
# redemarrage du hub pendant l'operation : toujours retenu, pas de second message
disks.POOL.update(busy=None, since=0)
disks.load()
assert disks.POOL['busy'] == 'RESILVER'
disks.apply(RESIL, now + 600)
assert len(sent) == 1
disks.apply({'status': 'DEGRADED', 'scan': {'function': 'RESILVER', 'state': 'FINISHED'}}, now + 900)
assert jobs.claim(A, '0') is None and 'DEGRADED' in disks.hold(), 'fini mais pas normal : on attend'
disks.apply(ONLINE, now + 1200)
assert len(sent) == 2 and 'La file reprend' in sent[1][1]
j = jobs.claim(A, '0')
assert j and j['rel']
free(j)
ok('reconstruction : file retenue, un message au debut et un a la fin, reprise au retour a la normale')

db.set_settings({'paused': True})
disks.apply({'status': 'ONLINE', 'scan': {'function': 'SCRUB', 'state': 'SCANNING', 'percentage': 3}}, now)
disks.apply(ONLINE, now + 60)
assert 'elle y reste' in sent[2][1] and 'reste en pause' in sent[3][1]
assert db.get_settings()['paused'] is True and jobs.claim(A, '0') is None
ok('file deja en pause : elle le reste apres le controle du pool')

# ------------------------------------------------------------------ essai, file en pause
ids = [r['id'] for r in db.q('SELECT id FROM jobs ORDER BY id')]
assert jobs.try_job(ids[2]) and wake.host_need(A)[0]
j = jobs.claim(A, '0')
assert j['id'] == ids[2] and jobs.claim(B, '0') is None and jobs.trials() == 0
assert db.get_settings()['paused'] is True
free(j, 'done')
jobs.try_job(ids[1])
disks.POOL['busy'] = 'SCRUB'
assert jobs.claim(A, '0') is None, 'jamais d essai pendant une operation du pool'
disks.POOL['busy'] = None
db.run('UPDATE jobs SET trial=0,urgent=0')
db.set_settings({'paused': False})
ok('essai : ce seul fichier part, la file reste en pause')

# ------------------------------------------------------------------ disques fragiles
assert disks.in_hours('01:00-09:00', time.mktime((2026, 12, 28, 3, 0, 0, 0, 0, -1)))
assert not disks.in_hours('01:00-09:00', time.mktime((2026, 12, 28, 21, 0, 0, 0, 0, -1)))
assert disks.in_hours('22:00-06:00', time.mktime((2026, 12, 28, 23, 0, 0, 0, 0, -1))) and disks.in_hours('')
db.set_settings({'fragile': {'enabled': True, 'hours': '', 'max_mbs': 30}})
j = jobs.claim(A, '0')
assert j and j['rel'] == '', 'pas de lecture directe du partage'
assert jobs.claim(B, '0') is None, 'une source est deja en cours de lecture'
jobs.progress(j['id'], A['id'], 50, 'download', '')
assert jobs.claim(B, '0') is None
jobs.progress(j['id'], A['id'], 1, 'encode', '')
k = jobs.claim(B, '0')
assert k, 'source lue en entier : au suivant'
free(j)
free(k)
db.run("UPDATE jobs SET status='verifying',phase='verification' WHERE id=?", (ids[0],))
assert jobs.claim(A, '0') is None
db.run("UPDATE jobs SET phase='en lecture' WHERE id=?", (ids[0],))
j = jobs.claim(A, '0')
assert j, 'un remplacement qui attend la fin d une lecture Jellyfin ne bloque pas la file'
assert disks.scan_wait()
free(j)
free({'id': ids[0]})
disks.SCANS['n'] = 1
assert jobs.claim(A, '0') is None and disks.scan_wait()
disks.SCANS['n'] = 0
ok('disques fragiles : un seul fichier lu a la fois (source, verification, scan)')

m = time.localtime(now + 3600)
off = '%02d:%02d-%02d:%02d' % (m.tm_hour, m.tm_min, (m.tm_hour + 1) % 24, m.tm_min)
db.set_settings({'fragile': {'hours': off}})
assert jobs.claim(A, '0') is None and off[:5] in disks.hold() and wake.host_need(A) == (False, '')
jobs.try_job(ids[3])
j = jobs.claim(A, '0')
assert j['id'] == ids[3], 'un essai demande a la main passe hors des horaires'
free(j)
db.set_settings({'fragile': {'hours': ''}})
ok('hors des horaires : rien ne part, sauf un essai')

src, dst = os.path.join(TMP, 'gros'), os.path.join(TMP, 'copie')
open(src, 'wb').write(os.urandom(12 << 20))
db.set_settings({'fragile': {'max_mbs': 10}})
disks._CONF['t'] = 0


async def lire():
    return [len(c) async for c in bandwidth.stream_file(src, 0, (12 << 20) - 1, limits=(disks.throttle,))]
t0 = time.time()
assert sum(asyncio.run(lire())) == 12 << 20
d1 = time.time() - t0
t0 = time.time()
disks.copy(src, dst)
d2 = time.time() - t0
assert 0.6 < d1 < 4 and 0.9 < d2 < 4, (d1, d2)
assert open(src, 'rb').read() == open(dst, 'rb').read()
ok('debit plafonne en lecture (%.1f s) et en copie (%.1f s) pour 12 Mo a 10 Mo/s' % (d1, d2))

# ------------------------------------------------------------------ interface
from fastapi.testclient import TestClient  # noqa: E402
c = TestClient(main.app)
main.app.dependency_overrides[main.ui] = lambda: 'admin'
main.app.dependency_overrides[main.agent] = lambda: db.one('SELECT * FROM hosts WHERE id=?', (A['id'],))
H = {'X-Requested-With': 'reencode'}
db.set_settings({'transfer': {'jellyfin_group': True}, 'paused': True})
j = jobs.try_job(ids[0])
assert c.post('/api/agent/heartbeat', json={'info': {}}, headers=H).json()['paused'] is False
j = jobs.claim(A, '0')
r = c.get('/api/agent/jobs/%d/source' % j['id'], headers=dict(H, Range='bytes=10-19'))
assert r.status_code == 206 and r.headers['content-range'] == 'bytes 10-19/1000' and len(r.content) == 10
free(j)
assert c.post('/api/agent/heartbeat', json={'info': {}}, headers=H).json()['paused'] is True
r = c.post('/api/disks/renewed', headers=H)
s = db.get_settings()
assert r.json() == {'ok': True, 'paused': True} and s['paused'] is True
assert s['fragile']['enabled'] is False and s['transfer']['jellyfin_group'] is False and s['fragile']['renewed']
ok('« Nouveaux disques installes » : mode fragile coupe, annonces par episode, file toujours en pause')

for body, code in (({'fragile': {'hours': '25:00-09:00'}}, 400), ({'fragile': {'hours': '01:00-09:00', 'max_mbs': 2}}, 200),
                   ({'pool': {'url': 'http://1.2.3.4'}}, 400),
                   ({'pool': {'url': 'https://1.2.3.4', 'user': 'u', 'api_key': '1-abcDEF'}}, 200)):
    assert c.put('/api/settings', json=body, headers=H).status_code == code, body
assert db.get_settings()['fragile']['max_mbs'] == 5
assert c.get('/api/settings').json()['settings']['pool']['api_key'] == '********'
c.put('/api/settings', json={'pool': {'api_key': '********'}}, headers=H)
assert db.get_settings()['pool']['api_key'] == '1-abcDEF'
assert 'api_key' not in backup.export(['advanced'])['sections']['advanced']['pool']
assert c.get('/api/queue').json()['disks']['pool']['configured'] and c.get('/api/status').status_code == 200
ok('reglages valides, cle masquee et absente de l export')


# ------------------------------------------------------------------ TrueNAS (faux serveur wss)
def cert(name):
    k, p = os.path.join(TMP, name + '.key'), os.path.join(TMP, name + '.pem')
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-keyout', k, '-out', p, '-days', '2',
                    '-subj', '/CN=' + name], check=True, capture_output=True)
    return p, k


SEEN = []


def serve(pem, key, answer):
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(pem, key)
    srv = socket.create_server(('127.0.0.1', 0))

    def send(s, d):
        d = json.dumps(d).encode()
        s.sendall(b'\x89\x02hi')                            # un ping avant chaque reponse
        half = len(d) // 2                                  # reponse en deux morceaux
        for op, part in ((0x01, d[:half]), (0x80, d[half:])):
            s.sendall(bytes([op, 126]) + struct.pack('>H', len(part)) + part)

    def one(raw):
        try:
            s = ctx.wrap_socket(raw, server_side=True)
            f = s.makefile('rb')
            k = ''
            while (ln := f.readline().strip()):
                if ln.lower().startswith(b'sec-websocket-key:'):
                    k = ln.split(b':')[1].strip().decode()
            acc = base64.b64encode(hashlib.sha1((k + truenas._GUID).encode()).digest()).decode()
            s.sendall(('HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: %s\r\n\r\n' % acc).encode())
            while True:
                a, b = f.read(2)
                n = b & 127
                n = struct.unpack('>H', f.read(2))[0] if n == 126 else n
                mask = f.read(4)
                d = bytes(x ^ mask[i % 4] for i, x in enumerate(f.read(n)))
                if a & 15 == 8:
                    return
                if a & 15 == 1:
                    r = json.loads(d)
                    SEEN.append(r)
                    send(s, {'jsonrpc': '2.0', 'method': 'collection_update', 'params': {}})
                    send(s, dict({'jsonrpc': '2.0', 'id': r['id']}, **answer(r)))
        except (OSError, ValueError):
            pass

    def accept():
        while True:
            threading.Thread(target=one, args=(srv.accept()[0],), daemon=True).start()
    threading.Thread(target=accept, daemon=True).start()
    return srv.getsockname()[1]


def answer(r):
    if r['method'] == 'auth.login_ex':
        good = r['params'][0] == {'mechanism': 'API_KEY_PLAIN', 'username': 'u', 'api_key': 'K'}
        return {'result': {'response_type': 'SUCCESS' if good else 'AUTH_ERR'}}
    return {'result': [dict(RESIL, name='DATA2')] if r['params'][0][0][2] == 'DATA2' else []}


pem, key = cert('un')
port = serve(pem, key, answer)
P = {'url': 'https://127.0.0.1:%d' % port, 'user': 'u', 'api_key': 'K'}
assert disks.operation(truenas.pool(P, 'DATA2')) == ('RESILVER', 41.7)
assert [r['method'] for r in SEEN] == ['auth.login_ex', 'pool.query'], 'lecture seule'
for p, name, want in ((dict(P, api_key='faux'), 'DATA2', 'refusee'), (P, 'AUTRE', 'introuvable')):
    try:
        truenas.pool(p, name)
        assert False
    except RuntimeError as e:
        assert want in str(e), e
# certificat remplace : la cle n'est pas envoyee
json.dump({'127.0.0.1:%d' % port: '00' * 32}, open(truenas.PIN_FILE, 'w'))
n = len(SEEN)
try:
    truenas.pool(P, 'DATA2')
    assert False
except RuntimeError as e:
    assert 'certificat' in str(e)
assert len(SEEN) == n, 'cle non envoyee'
ok('TrueNAS : lecture par wss, cle refusee, pool absent, certificat change')

db.set_settings({'pool': P, 'paused': False})
r = c.post('/api/settings/pool-test', headers=H)
assert r.json() == {'name': 'DATA2', 'status': 'DEGRADED', 'operation': 'reconstruction', 'pct': 41.7}, r.text
disks.tick(now)
assert disks.POOL['busy'] == 'RESILVER' and jobs.claim(A, '0') is None
# TrueNAS muet : dernier etat garde, alerte apres 30 min
db.set_settings({'pool': {'url': 'https://127.0.0.1:1'}})
disks.tick(now + 300)
assert disks.POOL['busy'] == 'RESILVER' and disks.POOL['error']
assert not any('illisible' in a for a in disks.alerts(now + 600))
assert any('illisible' in a for a in disks.alerts(now + 300 + disks.STALE_S + 1))
db.set_settings({'pool': {'url': ''}})
disks.tick(now + 900)
assert disks.hold() == '' and not disks.POOL['error'], 'surveillance retiree : rien ne reste bloque'
ok('etat lu puis applique ; TrueNAS muet : dernier etat garde et signale')

shutil.rmtree(TMP, ignore_errors=True)
print('tests disques 1.45.0 : OK')
