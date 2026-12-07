"""Hub 1.40.0 :
  - serie / film « jamais reencoder » (rien en file, fichiers en file retires, relance refusee) ou « qualite haute »
    (reglages de qualite abaisses) ;
  - test d'avance des sources a risque : son qui s'arrete avant la fin = echec « source abimee », sans GPU ;
  - disque des medias : occupation, place gagnee, place a gagner, alerte au-dela du seuil ;
  - metriques Prometheus sur /metrics ;
  - captures avant / apres pour les fichiers mesures par VMAF, liste et images servies, purge apres 30 jours.

Lancer depuis le dossier du projet : python tests/test_ameliorations_140.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix='rh-140-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
for d in ('data', 'series', 'films'):
    os.makedirs(os.path.join(TMP, d), exist_ok=True)
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import db, jobs, journal, pretest, space, vmaf  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
journal.info = journal.warn = lambda *a, **k: None
now = time.time()
FF = shutil.which('ffmpeg')


def ok(msg):
    print('  ok  :', msg)


def ep(path, series, codec='h264', size=10 ** 9, probe='{"duration": 600}'):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,?,?,1,?,?)",
           (path, series, size, probe, codec))


# ------------------------------------------------------------------ jamais / qualite haute
for i in range(3):
    ep('Lost/%d.mkv' % i, 'Lost')
    ep('Suits/%d.mkv' % i, 'Suits')
assert jobs.enqueue(['Lost'])['enqueued'] == 3
assert jobs.set_group_mode('Lost', 'never') == 3, 'fichiers en file retires'
assert db.one("SELECT COUNT(*) n FROM jobs WHERE series='Lost' AND status='queued'")['n'] == 0
r = jobs.enqueue(['Lost', 'Suits'])
assert r['enqueued'] == 3 and r['never'] == 1, r
jid = db.one("SELECT id FROM jobs WHERE series='Lost' LIMIT 1")['id']
assert jobs.retry_job(jid) is False, 'relance refusee pour une serie « jamais »'
s = db.get_settings()
jobs.set_group_mode('Suits', 'high')
q = jobs.quality_for('Suits', s)
assert q['cq'] == s['quality']['cq'] - 4 and q['cpu_crf'] == s['quality']['cpu_crf'] - 4 and q['maxrate_pct'] == 85
assert jobs.quality_for('Autre', s) == s['quality']
assert jobs.group_modes() == {'Lost': 'never', 'Suits': 'high'}
jobs.set_group_mode('Suits', '')
assert jobs.group_mode('Suits') == ''
try:
    jobs.set_group_mode('Suits', 'nimporte')
    raise SystemExit('mode inconnu accepte')
except ValueError:
    pass
ok('« jamais » : file videe, mise en file et relance refusees ; « qualite haute » : CQ / CRF abaisses de 4')

# ------------------------------------------------------------------ test des sources
assert pretest.risky('S/a.avi', {}) and pretest.risky('S/a.mkv', {'codec': 'mpeg4'})
assert pretest.risky('S/a.mkv', {'codec': 'h264', 'acodecs': ['aac', 'mp3']})
assert not pretest.risky('S/a.mkv', {'codec': 'h264', 'acodecs': ['aac']})
if FF:
    os.makedirs(os.path.join(TMP, 'series', 'Old'))
    good, bad = os.path.join(TMP, 'series', 'Old', 'good.avi'), os.path.join(TMP, 'series', 'Old', 'bad.avi')
    for out, adur in ((good, 10), (bad, 3)):
        subprocess.run([FF, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=d=10:s=160x120', '-f', 'lavfi', '-i',
                        'sine=d=%d' % adur, '-c:v', 'mpeg4', '-c:a', 'libmp3lame', out], check=True)
    assert pretest.decode_check(good, 10) is None
    why = pretest.decode_check(bad, 10)
    assert why and 'son s arrete' in why, why
    assert 'illisible' in pretest.decode_check(os.path.join(TMP, 'absent.avi'), 10)
    for name in ('good', 'bad'):
        ep('Old/%s.avi' % name, 'Old', 'mpeg4', probe='{"duration": 10, "codec": "mpeg4"}')
    ep('Old/new.mkv', 'Old', 'h264', probe='{"duration": 10, "codec": "h264", "acodecs": ["aac"]}')
    jobs.enqueue(['Old'])
    assert pretest.run_once() == 1
    st = {r['path']: (r['status'], r['pretest'], r['error']) for r in db.q("SELECT * FROM jobs WHERE series='Old'")}
    assert st['Old/bad.avi'][0] == 'failed' and 'abimee' in st['Old/bad.avi'][2], st
    assert st['Old/good.avi'][:2] == ('queued', 1) and st['Old/new.mkv'][:2] == ('queued', 1), st
    badid = db.one("SELECT id FROM jobs WHERE path='Old/bad.avi'")['id']
    assert jobs.retry_job(badid)
    assert db.one("SELECT pretest FROM jobs WHERE path='Old/bad.avi' AND status='queued'")['pretest'] == 2
    assert pretest.run_once() == 0, 'relance : pas de nouveau test'
    ok('test des sources : son tronque refuse sans GPU, source saine et fichier moderne laisses, relance sans test')
else:
    print('  --  : ffmpeg absent, test du decodage saute')

# ------------------------------------------------------------------ disque des medias
db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,out_size) VALUES('x/1','x',1,'done',?,?,?)",
       (now, 3 * 10 ** 9, 10 ** 9))
v = space.info(force=True)
assert v['saved'] == 2 * 10 ** 9 and v['disks'] and v['disks'][0]['label'] == 'DATA2', v
assert v['todo'] >= 3 * 10 ** 9 and v['left'] >= 0
db.set_settings({'space': {'alert_pct': 1}})
space._CACHE['t'] = 0
assert space.alert() and 'DATA2 plein' in space.alert()
db.set_settings({'space': {'alert_pct': 0}})
space._CACHE['t'] = 0
assert space.alert() is None
from unittest import mock  # noqa: E402


class V:
    def __init__(self, blocks, avail):
        self.f_blocks, self.f_bavail, self.f_frsize = blocks, avail, 4096


fake = {space.config.SERIES_DIR: V(10 ** 10, 10 ** 9), space.config.MOVIES_DIR: V(5 * 10 ** 9, 10 ** 9)}
with mock.patch('os.statvfs', lambda p: fake[p]):
    u = space.usage()
assert len(u) == 1 and u[0][1] == 4096 * 10 ** 10, 'meme pool vu par deux montages : compte une fois'
fake[space.config.MOVIES_DIR] = V(5 * 10 ** 9, 3 * 10 ** 9)
with mock.patch('os.statvfs', lambda p: fake[p]):
    assert len(space.usage()) == 2, 'deux disques distincts'
ok('disque des medias : place gagnee, place a encoder, alerte au-dela du seuil (0 = jamais)')

# ------------------------------------------------------------------ captures
if FF:
    o, e = os.path.join(TMP, 'o.mkv'), os.path.join(TMP, 'e.mkv')
    for out in (o, e):
        subprocess.run([FF, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=d=6:s=320x180', '-c:v', 'libx264',
                        out], check=True)
    assert vmaf.captures(77, o, e, 6) == 6
    assert vmaf.capture_list(77) == ['e1.jpg', 'e2.jpg', 'e3.jpg', 'o1.jpg', 'o2.jpg', 'o3.jpg']
    db.run("INSERT INTO jobs(id,path,series,batch,status,created,src_size,out_size,vmaf,finished) "
           "VALUES(77,'Q/1.mkv','Q',1,'done',?,10,5,91.2,?)", (now, now))
    old = os.path.join(vmaf.CAPTURE_DIR, '5')
    os.makedirs(old)
    os.utime(old, (now - 31 * 86400, now - 31 * 86400))
    assert vmaf.purge_captures() == 1 and not os.path.exists(old) and vmaf.capture_list(77)
    ok('captures avant / apres : 3 instants, original et reencode, purge apres 30 jours')

# ------------------------------------------------------------------ API : metriques, qualite, mode
from fastapi.testclient import TestClient  # noqa: E402
from app import main  # noqa: E402
c = TestClient(main.app)
r = c.get('/metrics')
assert r.status_code == 200 and 'reencodearr_jobs{status="done"}' in r.text and 'reencodearr_saved_bytes 2000000000' in r.text
assert 'reencodearr_disk_free_bytes{disk="DATA2"}' in r.text and '# TYPE reencodearr_host_done counter' in r.text
db.set_settings({'metrics': {'enabled': False}})
assert c.get('/metrics').status_code == 404
assert c.get('/api/quality').status_code in (401, 403), 'interface : connexion requise'
main.app.dependency_overrides[main.ui] = lambda: 'admin'
H = {'X-Requested-With': 'reencode'}
d = c.get('/api/quality').json()
if FF:
    assert d['jobs'][0]['id'] == 77 and len(d['jobs'][0]['captures']) == 6
    assert c.get('/api/quality/77/o2.jpg').headers['content-type'] == 'image/jpeg'
assert c.get('/api/quality/77/..%2Fhub.db').status_code == 404
assert c.put('/api/groups/mode', json={'name': 'Suits', 'mode': 'high'}, headers=H).json()['ok']
assert c.put('/api/groups/mode', json={'name': 'Inconnue', 'mode': 'high'}, headers=H).status_code == 404
assert c.put('/api/groups/mode', json={'name': 'Suits', 'mode': 'x'}, headers=H).status_code == 400
assert [x['mode'] for x in c.get('/api/series').json()['series'] if x['name'] == 'Suits'] == ['high']
assert c.get('/api/space').json()['saved'] == 2 * 10 ** 9
ok('API : /metrics (desactivable), liste qualite et images, mode par serie, place disque')

shutil.rmtree(TMP, ignore_errors=True)
print('tests hub 1.40.0 : OK')
