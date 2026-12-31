"""Hub 1.51.0 / agent 1.20.0 : note VMAF mesuree par le PC qui encode.
  - memes extraits et meme calage que le hub ; comparaison par une seule entree, sans rien laisser derriere ;
  - la note arrive au hub et suffit, sauf note basse et un fichier sur 20 ; sans elle, le hub mesure comme avant ;
  - jeu, annulation, temps depasse : le PC s'arrete tout de suite et laisse la mesure au hub.

La vraie note (libvmaf) est verifiee par tests/vmaf_reel.py. Lancer : python tests/test_controle_pc.py
"""
import inspect
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-pc-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 's'), MOVIES_DIR=os.path.join(TMP, 'm'))
for d in ('data', 's', 'm'):
    os.makedirs(os.path.join(TMP, d))
sys.path[:0] = [ROOT, os.path.join(ROOT, 'agent')]
from fastapi.testclient import TestClient  # noqa: E402

import agent  # noqa: E402
from app import agents, db, jobs, main, security, vmaf  # noqa: E402

FF = shutil.which('ffmpeg')
agent.CFG.update(dir=TMP, hub='http://hub', token='t', ffmpeg=FF or 'ffmpeg')
agent.log = lambda m: LOG.append(m)
LOG = []


def ok(msg):
    print('  ok  :', msg)


for name in ('excerpt', '_diff', '_window', 'align'):
    assert inspect.getsource(getattr(vmaf, name)) == inspect.getsource(getattr(agent, name)), name
for name in ('THUMB_W', 'THUMB_H', 'ALIGN_WIN', 'POSITIONS'):
    assert getattr(vmaf, name) == getattr(agent, name), name
ok('extrait et calage identiques des deux cotes')

# ------------------------------------------------------------------ comparaison sur le PC
if FF and shutil.which('ffprobe'):
    A, B = os.path.join(TMP, 'a.mp4'), os.path.join(TMP, 'b.mkv')
    subprocess.run([FF, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=322x182:r=24000/1001:d=26,rotate=0.3*sin(t):c=gray',
                    '-c:v', 'libx264', '-preset', 'ultrafast', '-crf', '12', '-pix_fmt', 'yuv420p', A], check=True)
    subprocess.run([FF, '-v', 'error', '-y', '-i', A, '-c:v', 'libx265', '-preset', 'ultrafast', '-crf', '16', '-x265-params',
                    'log-level=error', B], check=True)

    def go(shift, frames, stop=lambda: '', end=None, enc=B):
        stats = os.path.join(TMP, 'ssim.log')
        if os.path.exists(stats):
            os.remove(stats)
        good = agent.vmaf_compare(enc, A, 8.0, 12, 'ssim=stats_file=ssim.log', shift, frames, (322, 182), stop,
                                  end or time.time() + 60, cwd=TMP)
        lines = open(stats).read().splitlines() if os.path.exists(stats) else []
        return good, [float(x.split('All:')[1].split()[0]) for x in lines]

    far = time.time() + 60
    a, b = agent._thumbs(B, 8.0, 12, lambda: '', far), agent._thumbs(A, 8.0, 12, lambda: '', far)
    assert len(a) > 250 and len(b) > 250
    sh = agent.align(a, b)
    n = min(len(a) - max(0, -sh), len(b) - max(0, sh))
    for _ in range(4):
        good, vals = go(sh, n)
        assert good and len(vals) == n and min(vals) > 0.9, (good, len(vals), n, min(vals or [0]))
    good, vals = go(sh + 1, n - 1)
    assert good and sum(vals) / len(vals) < 0.95, 'une image de decalage doit se voir'
    assert go(sh, n + 50)[0] is False, 'images manquantes : pas de note'
    assert go(sh, n, enc=os.path.join(TMP, 'absent.mkv'))[0] is False
    ok('comparaison : %d images sur %d a chaque fois, encode et original dans le bon ordre, echec net sinon' % (n, n))

    started, popen = [], agent._vmaf_popen
    agent._vmaf_popen = lambda *a, **k: started.append(popen(*a, **k)) or started[-1]
    agent.vmaf_ready = lambda: True
    real_compare = agent.vmaf_compare
    metric = []

    def compare(enc, orig, start, length, m, *a, **k):
        metric.append(m)
        json.dump({'pooled_metrics': {'vmaf': {'mean': 94.321}}}, open(os.path.join(k['cwd'], 'vmaf.json'), 'w'))
        return real_compare(enc, orig, start, length, 'ssim', *a, **k)
    agent.vmaf_compare = compare
    assert agent.measure_vmaf(B, A, 26, 12, lambda: '', TMP) == 94.32
    assert 'libvmaf=n_subsample=2' in metric[0] and ':log_path=vmaf.json' in metric[0]
    assert len(started) == 5 and all(p.returncode == 0 for p in started)
    started.clear()
    t0 = time.time()
    assert agent.measure_vmaf(B, A, 26, 12, lambda: 'jeu en cours', TMP) is None
    assert time.time() - t0 < 10 and all(p.poll() is not None for p in started)
    assert any('laissee au hub : jeu en cours' in x for x in LOG) or all(p.returncode == 0 for p in started), LOG

    # une mesure figee ne doit pas retenir l'agent
    try:
        with agent.VmafWatch([popen([sys.executable, '-c', 'import time; time.sleep(60)'], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.PIPE)], lambda: '', time.time() + 0.5):
            time.sleep(1.5)
        raise AssertionError('arret attendu')
    except agent.VmafStop as e:
        assert 'trop longue' in str(e)
    assert agent.measure_vmaf(B, os.path.join(TMP, 'absent.mkv'), 26, 12, lambda: '', TMP) is None
    ok('note lue, tous les ffmpeg termines ; jeu, mesure figee ou fichier illisible : le hub s en charge')

# ------------------------------------------------------------------ Task : quand mesurer
calls = []
agent.call = lambda method, path, body=None, timeout=30, job=None: calls.append((path.rsplit('/', 1)[-1], body)) or {}
agent.check_decode = lambda out, gpu, shared=False: None
agent.measure_vmaf = lambda *a: 95.5


def verify(job, downloaded=True, shared=True):
    calls.clear()
    t = agent.Task(dict({'id': 5, 'token': 'x', 'path': 'S/e.mkv', 'size': 1, 'duration': 10}, **job), '0', '0')
    t.downloaded = downloaded
    assert t.verify(shared=shared)
    return [b for n, b in calls if n == 'quality']


assert verify({'vmaf': {'seconds': 20}}) == [{'vmaf': 95.5}]
assert verify({}) == [] and verify({'vmaf': {'seconds': 20}}, downloaded=False) == []
assert verify({'vmaf': {'seconds': 20}}, shared=False) == [], 'la carte attendrait'
agent.check_decode = lambda out, gpu, shared=False: 'image abimee'
t = agent.Task({'id': 5, 'token': 'x', 'path': 'S/e.mkv', 'size': 1, 'duration': 10, 'vmaf': {'seconds': 20}}, '0', '0')
t.downloaded = True
calls.clear()
assert not t.verify(shared=True) and 'quality' not in [c[0] for c in calls]
ok('mesure en arriere-plan seulement, si le hub la demande et si le fichier est bon')

# ------------------------------------------------------------------ hub
client = TestClient(main.app)
db.init(os.path.join(TMP, 'data', 'hub.db')) if db._conn is None else None
tok = security.new_host_token()
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created,policy) VALUES('pc',?,1,'[\"0\"]','{}',?,?,'{}')",
             (security.sha(tok), time.time(), time.time()))
db.run("INSERT INTO jobs(id,path,series,batch,status,created,host_id,claim_token,src_size) "
       "VALUES(7,'S/e.mkv','S',1,'encoding',?,?,'abc',10)", (time.time(), hid))
H = {'Authorization': 'Bearer ' + tok, 'X-Job-Token': 'abc'}


def post(v, h=H, jid=7):
    return client.post('/api/agent/jobs/%d/quality' % jid, content=v if isinstance(v, str) else json.dumps({'vmaf': v}), headers=h).status_code


assert post(95.5) == 200 and db.one('SELECT vmaf_pc FROM jobs WHERE id=7')['vmaf_pc'] == 95.5
assert [post(x) for x in (-1, 101, True, '{"vmaf": "95"}', '{"vmaf": NaN}', '{}')] == [400] * 6
assert post(20, dict(H, **{'X-Job-Token': 'autre'})) == 409 and post(20, {}) == 401 and post(20, jid=8) == 409
db.run("UPDATE jobs SET status='verifying' WHERE id=7")
assert post(20) == 409 and db.one('SELECT vmaf_pc FROM jobs WHERE id=7')['vmaf_pc'] == 95.5
ok('note acceptee du seul PC qui a le fichier, avant la fin de l envoi, entre 0 et 100')

host, job = db.one('SELECT * FROM hosts WHERE id=?', (hid,)), db.one('SELECT * FROM jobs WHERE id=7')
assert vmaf.ask_pc(job, host)
off = dict(host, policy=json.dumps({'vmaf_here': False}))
assert not vmaf.ask_pc(job, off) and agents.check_policy({'vmaf_here': False})['vmaf_here'] is False
assert agents.check_policy({})['vmaf_here'] is True
db.set_settings({'vmaf': {'every': 0}})
assert not vmaf.ask_pc(job, host) and vmaf.ask_pc(dict(job, better=1), host)
db.set_settings({'vmaf': {'every': 1, 'min_score': 87}})

done, warns, val = [], [], [96.0]
vmaf.available = lambda: True
vmaf.score = lambda *a: done.append(1) or val[0]
vmaf.journal.warn = lambda src, m: warns.append(m)
assert vmaf.check(7, 'o', 'e', 100, pc=95.5) == (95.5, None) and not done, 'la note du PC suffit'
assert vmaf.check(7, 'o', 'e', 100) == (96.0, None) and len(done) == 1, 'pas de note : le hub mesure'
assert vmaf.check(7, 'o', 'e', 100, pc=60.0) == (96.0, None) and len(done) == 2 and 'note du PC 60.0' in warns[-1]
warns.clear()
assert vmaf.check(40, 'o', 'e', 100, pc=95.5) == (96.0, None) and len(done) == 3 and not warns, 'un sur 20 refait'
val[0] = 70.0
s, keep = vmaf.check(7, 'o', 'e', 100, pc=71.0)
assert s == 70.0 and 'qualite insuffisante' in keep, 'note basse confirmee par le hub'
val[0] = None
assert vmaf.check(40, 'o', 'e', 100, pc=95.5) == (95.5, None), 'hub incapable de mesurer : note du PC'
vmaf.available = lambda: False
assert vmaf.check(40, 'o', 'e', 100, pc=95.5) == (95.5, None) and vmaf.check(7, 'o', 'e', 100) == (None, None)
ok('note du PC suffisante, sauf note basse et un fichier sur 20 ; ancien agent : le hub mesure')

# une nouvelle reservation oublie la note de l'essai precedent
src = open(os.path.join(ROOT, 'app', 'jobs.py'), encoding='utf-8').read()
assert "vmaf_pc=NULL,claim_token=?" in src and hasattr(jobs, 'set_quality')
print('TOUT EST BON')
shutil.rmtree(TMP, ignore_errors=True)
