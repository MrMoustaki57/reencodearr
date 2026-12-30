"""Transferts en parallele de l'encodage (agent 1.15.0 / hub 1.26.0, host a distance : agent 1.15.1) :
  - hub : avec « ahead », jusqu'a 3 jobs par GPU (encodage, fichier suivant, envoi du precedent) ; sans, un seul ;
  - agent : quand la source a mis du temps a arriver (host a distance), le fichier suivant se telecharge pendant
    l'encodage et le resultat part en arriere-plan ; le GPU enchaine sans attendre le reseau ;
  - source lue rapidement (reseau local) : rien ne change, un job a la fois ;
  - pause : le fichier telecharge d'avance est rendu au hub.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_transferts_paralleles.py
"""
import os
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-pipe-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

from app import config, db, jobs  # noqa: E402


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ hub : nombre de jobs par GPU
db.init(os.path.join(TMP, 'data', 'hub.db'))
os.makedirs(config.STAGING_DIR, exist_ok=True)
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('pc','x',1,"
             "'[\"0\"]','{}',?,?)", (time.time(), time.time()))
host = db.one('SELECT * FROM hosts WHERE id=?', (hid,))
for i in range(5):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'S',100,1,'{\"duration\":10}','h264')",
           ('S/%d.mkv' % i,))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,'S',1,'queued',?,100,1)",
           ('S/%d.mkv' % i, time.time()))
assert jobs.claim(host, '0')
assert jobs.claim(host, '0') is None, 'sans ahead : un seul job par GPU'
assert jobs.claim(host, '0', ahead=True) and jobs.claim(host, '0', ahead=True)
assert jobs.claim(host, '0', ahead=True) is None, 'ahead : 3 jobs par GPU au plus'
ok('hub : un job par GPU, trois avec « ahead »')

# ------------------------------------------------------------------ agent : enchainement
agent.log = lambda m: None
AG = os.path.join(TMP, 'agent')
os.makedirs(AG)
agent.CFG.update(dir=AG, hub='http://hub', token='t', ffmpeg='ffmpeg')
agent.slot_ok = lambda g: True
agent.STATE.update(enabled=True, paused=False, updating=False, gpus=['0'], waiting=None, local_pause=False,
                   policy={}, only_hot=False)
agent.direct_source = lambda job: None
agent.check_decode = lambda out, gpu, shared=False: None
agent.build_cmd = lambda *a: []
agent.PIPELINE_MIN_S = 0.05
agent.KeepAlive.every = 0.05

events, lock = [], threading.Lock()
queue = [{'id': i, 'path': 'S/%d.mkv' % i, 'series': 'S', 'size': 10, 'token': 't%d' % i} for i in range(1, 5)]
held = set()
claims = []


def ev(*e):
    with lock:
        events.append((time.time(),) + e)


def fake_call(method, path, body=None, timeout=30, job=None):
    if path == '/api/agent/claim':
        with lock:
            claims.append(bool(body.get('ahead')))
            if len(held) >= (3 if body.get('ahead') else 1) or not queue:
                return {'job': None}
            j = queue.pop(0)
            held.add(j['id'])
            return {'job': j}
    if path.endswith('/fail'):
        ev('fail', int(path.split('/')[4]), body)
        with lock:
            held.discard(int(path.split('/')[4]))
        return {}
    return {}


def fake_download(job, dest, report, hurry=None):
    ev('dl+', job['id'])
    report(0, 'download', '')
    time.sleep(0.3)
    open(dest, 'wb').write(b'x' * 10)
    ev('dl-', job['id'])


def fake_ffmpeg(job, cmd, report):
    ev('enc+', job['id'])
    time.sleep(0.3)
    open(os.path.join(os.path.dirname(cmd_dest[job['id']]), 'out.mkv'), 'wb').write(b'y' * 5)
    ev('enc-', job['id'])
    return 0, '', False


cmd_dest = {}
_orig_task_init = agent.Task.__init__


def task_init(self, job, gpu, key):
    _orig_task_init(self, job, gpu, key)
    cmd_dest[job['id']] = self.src


def fake_upload(job, path, report):
    ev('up+', job['id'])
    time.sleep(0.3)
    ev('up-', job['id'])
    with lock:
        held.discard(job['id'])


agent.Task.__init__ = task_init
real_download = agent.download
agent.call = fake_call
agent.download = fake_download
agent.run_ffmpeg = fake_ffmpeg
agent.upload = fake_upload

th = threading.Thread(target=agent.worker_loop, args=('0',), daemon=True)
th.start()
deadline = time.time() + 15
while time.time() < deadline and len([e for e in events if e[1] == 'up-']) < 4:
    time.sleep(0.05)
agent.STOP.set()
th.join(5)
done = [e[2] for e in events if e[1] == 'up-']
assert sorted(done) == [1, 2, 3, 4], events
t = {(e[1], e[2]): e[0] for e in events}
assert t[('dl+', 2)] < t[('enc-', 1)], 'le fichier 2 se telecharge pendant l encodage du 1'
assert t[('enc+', 2)] < t[('up-', 1)], 'le 2 s encode pendant l envoi du 1'
assert not [e for e in events if e[1] == 'fail'], events
# « up- » est note a la fin de l'envoi, juste avant que le thread d'envoi ne range le job : on lui laisse le temps
deadline = time.time() + 3
while time.time() < deadline and (agent.TRANSFERS or agent.LOCAL['jobs']):
    time.sleep(0.02)
assert not agent.TRANSFERS and not agent.LOCAL['jobs'], (agent.TRANSFERS, agent.LOCAL['jobs'])
hist = agent.read_history()
assert [h['result'] for h in hist[:4]] == ['envoye'] * 4 and all(h['gpu'] == '0' for h in hist[:4]), hist[:4]
ok('host lent : telechargement du suivant et envoi du precedent pendant l encodage, 4 fichiers envoyes')

# ------------------------------------------------------------------ pause : le fichier telecharge d'avance est rendu
agent.STOP.clear()
events.clear()
held.clear()
queue[:] = [{'id': i, 'path': 'S/%d.mkv' % i, 'series': 'S', 'size': 10, 'token': 't%d' % i} for i in (5, 6)]


def slow_ffmpeg(job, cmd, report):
    r = fake_ffmpeg(job, cmd, report)
    if job['id'] == 5:
        time.sleep(0.4)                 # le 6 a fini de se telecharger
        agent.STATE['enabled'] = False  # host desactive dans le hub
    return r


agent.run_ffmpeg = slow_ffmpeg
th = threading.Thread(target=agent.worker_loop, args=('0',), daemon=True)
th.start()
deadline = time.time() + 10
while time.time() < deadline and not [e for e in events if e[1] == 'fail']:
    time.sleep(0.05)
time.sleep(0.5)
agent.STOP.set()
th.join(5)
fails = [e for e in events if e[1] == 'fail']
assert [f[2] for f in fails] == [6] and fails[0][3]['requeue'] is True, events
assert ('enc+', 6) not in t or not [e for e in events if e[1] == 'enc+' and e[2] == 6]
ok('host desactive : le fichier telecharge d avance est rendu au hub sans compter comme un echec')

# ------------------------------------------------------------------ source rapide : en parallele aussi (1.19.0)
agent.STOP.clear()
agent.STATE['enabled'] = True
agent.PIPELINE_MIN_S = 60
agent.run_ffmpeg = fake_ffmpeg
events.clear()
held.clear()
claims.clear()
queue[:] = [{'id': i, 'path': 'S/%d.mkv' % i, 'series': 'S', 'size': 10, 'token': 't%d' % i} for i in (7, 8)]
th = threading.Thread(target=agent.worker_loop, args=('0',), daemon=True)
th.start()
deadline = time.time() + 10
while time.time() < deadline and len([e for e in events if e[1] == 'up-']) < 2:
    time.sleep(0.05)
agent.STOP.set()
th.join(5)
t = {(e[1], e[2]): e[0] for e in events}
assert t[('dl+', 8)] < t[('up-', 7)] and any(claims), (events, claims)
ok('source rapide (reseau local) : en parallele aussi (agent 1.19.0)')

# ------------------------------------------------------------------ host a distance : toujours en parallele (1.15.1)
agent.STOP.clear()
agent.STATE['policy'] = {'remote': True}
agent.SPEED['slow'] = False
events.clear()
held.clear()
claims.clear()
queue[:] = [{'id': i, 'path': 'S/%d.mkv' % i, 'series': 'S', 'size': 10, 'token': 't%d' % i} for i in (9, 10)]
th = threading.Thread(target=agent.worker_loop, args=('0',), daemon=True)
th.start()
deadline = time.time() + 10
while time.time() < deadline and len([e for e in events if e[1] == 'up-']) < 2:
    time.sleep(0.05)
agent.STOP.set()
th.join(5)
t = {(e[1], e[2]): e[0] for e in events}
assert t[('dl+', 10)] < t[('up-', 9)] and any(claims), (events, claims)
agent.STATE['policy'] = {}
ok('host a distance : le fichier suivant arrive pendant l encodage meme si le telechargement est rapide')

# ------------------------------------------------------------------ controle du resultat en arriere-plan (1.15.2)
def slow_check(out, gpu, shared=False):
    jid = [j for j, src in cmd_dest.items() if os.path.dirname(src) == os.path.dirname(out)][-1]
    ev('chk+', jid)
    time.sleep(0.3)
    ev('chk-', jid)
    return None


agent.STOP.clear()
agent.STATE['policy'] = {'remote': True}
agent.check_decode = slow_check
events.clear()
held.clear()
claims.clear()
queue[:] = [{'id': i, 'path': 'S/%d.mkv' % i, 'series': 'S', 'size': 10, 'token': 't%d' % i} for i in (11, 12)]
th = threading.Thread(target=agent.worker_loop, args=('0',), daemon=True)
th.start()
deadline = time.time() + 10
while time.time() < deadline and len([e for e in events if e[1] == 'up-']) < 2:
    time.sleep(0.05)
agent.STOP.set()
th.join(5)
t = {(e[1], e[2]): e[0] for e in events}
assert t[('enc+', 12)] < t[('chk-', 11)], 'le 12 s encode pendant le controle du 11'
assert t[('chk-', 11)] <= t[('up+', 11)] and t[('chk-', 12)] <= t[('up+', 12)], 'controle avant envoi'
assert sorted(e[2] for e in events if e[1] == 'up-') == [11, 12], events
agent.STATE['policy'] = {}
agent.check_decode = lambda out, gpu, shared=False: None
ok('host a distance : le controle du resultat se fait avec l envoi, le GPU enchaine sur le suivant')

# ------------------------------------------------------------------ 1.19.3 : attente de l'envoi precedent signalee au hub
beats = []


def slow_upload(job, path, report):
    ev('up+', job['id'])
    time.sleep(1.5 if job['id'] == 15 else 0.05)
    ev('up-', job['id'])
    with lock:
        held.discard(job['id'])


def beat_call(method, path, body=None, timeout=30, job=None):
    if path.endswith('/progress'):
        beats.append((time.time(), int(path.split('/')[4])))
    return fake_call(method, path, body, timeout, job)


agent.STOP.clear()
agent.check_decode = lambda out, gpu, shared=False: None
agent.upload, agent.call = slow_upload, beat_call
events.clear()
held.clear()
queue[:] = [{'id': i, 'path': 'S/%d.mkv' % i, 'series': 'S', 'size': 10, 'token': 't%d' % i} for i in (15, 16)]
th = threading.Thread(target=agent.worker_loop, args=('0',), daemon=True)
th.start()
deadline = time.time() + 10
while time.time() < deadline and len([e for e in events if e[1] == 'up-']) < 2:
    time.sleep(0.05)
agent.STOP.set()
th.join(5)
t = {(e[1], e[2]): e[0] for e in events}
a, b = t[('enc-', 16)], t[('up-', 15)]
assert b - a > 0.6, 'le 16 doit attendre l envoi du 15, sinon ce test ne prouve rien'
gaps = [a] + sorted(x for x, j in beats if j == 16 and a <= x <= b) + [b]
assert max(y - x for x, y in zip(gaps, gaps[1:])) < 0.4, ('signes de vie manquants', gaps)
agent.upload, agent.call = fake_upload, fake_call
ok('encodage fini qui attend l envoi precedent : signes de vie au hub')

# ------------------------------------------------------------------ 1.19.2 : disque menage
SIZE = 3 << 20


class Src:
    status = 200

    def __init__(self):
        self.left = SIZE

    def read(self, n):
        n = min(n, self.left)
        self.left -= n
        return b'z' * n

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


agent.STOP.clear()
agent.download = real_download
agent.urllib.request.urlopen, real_open = (lambda *a, **k: Src()), agent.urllib.request.urlopen
agent.GENTLE_RATE = 5e6
dest, took = os.path.join(TMP, 'src.mkv'), []
for hurry in (threading.Event(), None, threading.Event()):
    if took and hurry:
        threading.Timer(0.1, hurry.set).start()
    t0 = time.time()
    agent.download({'id': 99, 'size': SIZE, 'token': 't'}, dest, lambda *a: False, hurry=hurry)
    took.append(time.time() - t0)
    assert os.path.getsize(dest) == SIZE
agent.urllib.request.urlopen = real_open
assert took[0] > 0.5 and took[1] < 0.3 and took[2] < took[0] - 0.2, took
ok('telechargement d avance limite, plein debit si la carte attend')

now, most, beats = [0], [0], []


def one_check(out, gpu, shared=False):
    now[0] += 1
    most[0] = max(most)
    most.append(now[0])
    time.sleep(0.4)
    now[0] -= 1
    return None


agent.check_decode = one_check
ts = [agent.Task({'id': 90 + i, 'path': 'x.mkv', 'size': 1, 'token': 't'}, str(i), str(i)) for i in range(2)]
for x in ts:
    x.report = lambda pct, phase, speed='', me=x: beats.append((time.time(), me.job['id'])) and False
res = []
ws = [threading.Thread(target=lambda x=x: res.append(x.verify(shared=True))) for x in ts]
t0 = time.time()
for w in ws:
    w.start()
for w in ws:
    w.join()
assert res == [True, True] and max(most) == 1, (res, most)
for i in (90, 91):
    assert len([1 for b, j in beats if j == i]) >= 4, 'signes de vie pendant l attente du controle'
for x in ts:
    x.close()
ok('deux GPU : un controle a la fois, bail garde pendant l attente')

print('tests transferts en parallele : OK')
