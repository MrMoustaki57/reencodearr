"""Controle de qualite VMAF sur un echantillon (hub 1.33.0) :
  - un fichier sur N, extrait au milieu du fichier, score garde dans jobs.vmaf ;
  - sous le minimum : original conserve (ou remplace quand meme si on le choisit) ; mesure impossible : on remplace ;
  - sans ffmpeg avec libvmaf : controle saute ; resume dans le bilan de la semaine ; reglages bornes.
Un faux ffmpeg (script Python) remplace le ffmpeg statique de l'image : le test ne depend pas de libvmaf.

Lancer depuis le dossier du projet : python tests/test_vmaf.py
"""
import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-vmaf-')
FAKE = os.path.join(TMP, 'ffmpeg-vmaf')
with open(FAKE, 'w') as f:
    f.write('''#!%s
import json, os, re, sys
args = sys.argv[1:]
if '-filters' in args:
    print(' ... libvmaf          VV->V      Calculate the VMAF between two video streams.')
    sys.exit(0)
with open(os.environ['FAKE_VMAF_ARGS'], 'w') as f:
    json.dump(args, f)
score = os.environ.get('FAKE_VMAF', 'fail')
if score == 'fail':
    sys.stderr.write('boom')
    sys.exit(1)
graph = args[args.index('-lavfi') + 1]
log = re.search(r'log_path=(.*)$', graph).group(1).replace('\\\\:', ':')
with open(log, 'w') as f:
    json.dump({'pooled_metrics': {'vmaf': {'mean': float(score)}}}, f)
''' % sys.executable)
os.chmod(FAKE, os.stat(FAKE).st_mode | stat.S_IEXEC)
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'), FFMPEG_VMAF=FAKE,
                  FAKE_VMAF_ARGS=os.path.join(TMP, 'args.json'))
sys.path.insert(0, ROOT)
from app import config, db, jobs, notify, vmaf  # noqa: E402


def ok(msg):
    print('  ok  :', msg)


db.init(os.path.join(TMP, 'data', 'hub.db'))
os.makedirs(config.STAGING_DIR, exist_ok=True)

# ------------------------------------------------------------------ choix et extrait
assert vmaf.wanted(40, {'every': 20}) and not vmaf.wanted(41, {'every': 20}) and not vmaf.wanted(40, {'every': 0})
assert vmaf.excerpt(1500, 20) == (600.0, 20.0)
assert vmaf.excerpt(25, 20) == (0.0, 25.0), 'fichier court : en entier'
assert vmaf.excerpt(40, 20) == (15.0, 20.0), 'ne deborde pas de la fin'
assert vmaf.available()
ok('un fichier sur N, extrait aux deux cinquiemes sans deborder, ffmpeg avec libvmaf detecte')

os.environ['FAKE_VMAF'] = '94.567'
assert vmaf.score('/o.mkv', '/e.mkv', 1500, {'seconds': 20}) == 94.57
args = json.load(open(os.environ['FAKE_VMAF_ARGS']))
assert args[args.index('-i') + 1] == '/e.mkv' and args[args.index('-i', args.index('-i') + 1) + 1] == '/o.mkv'
assert args.count('600.0') == 2 and 'setpts=PTS-STARTPTS' in args[args.index('-lavfi') + 1] and 'libvmaf' in args[args.index('-lavfi') + 1]
os.environ['FAKE_VMAF'] = 'fail'
assert vmaf.score('/o.mkv', '/e.mkv', 1500) is None
ok('mesure : encode compare a l original sur le meme extrait ; echec de mesure = None')

# ------------------------------------------------------------------ dans finalize
ff = shutil.which('ffmpeg')
if not ff or not shutil.which('ffprobe'):
    print('  --  : ffmpeg absent, test du remplacement saute')
else:
    os.makedirs(os.path.join(TMP, 'series', 'S', 'Season 01'), exist_ok=True)

    def make(i):
        rel = 'S/Season 01/S - S01E%02d - x264.mkv' % i
        src = os.path.join(TMP, 'series', rel)
        subprocess.run([ff, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=24:d=3', '-f', 'lavfi',
                        '-i', 'sine=d=3', '-c:v', 'libx264', '-b:v', '3M', '-c:a', 'aac', src], check=True)
        st = os.stat(src)
        db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'S',?,?,'{}','h264')",
               (rel, st.st_size, int(st.st_mtime)))
        jid = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) "
                     "VALUES(?,'S',1,'verifying',?,?,?)", (rel, time.time(), st.st_size, int(st.st_mtime)))
        subprocess.run([ff, '-v', 'error', '-y', '-i', src, '-c:v', 'libx265', '-x265-params', 'log-level=error',
                        '-crf', '35', '-c:a', 'copy', '-f', 'matroska', jobs.staging_path(jid)], check=True)
        return jid, src

    db.set_settings({'vmaf': {'every': 1, 'min_score': 87, 'keep_below': True}})
    os.environ['FAKE_VMAF'] = '80'
    jid, src = make(1)
    jobs.finalize(jid)
    r = db.one('SELECT status,error,vmaf FROM jobs WHERE id=?', (jid,))
    assert r['status'] == 'queued' and 'meilleure qualite' in r['error'] and r['vmaf'] is None, dict(r)
    j = db.one('SELECT better, attempts FROM jobs WHERE id=?', (jid,))
    q0, q1 = (jobs.quality_for('S', db.get_settings(), x) for x in (0, j['better']))
    assert j['better'] == 1 and j['attempts'] == 0 and q1['cq'] == q0['cq'] - 4 and q1['qsv_quality'] == q0['qsv_quality'] - 4
    db.run("UPDATE jobs SET status='verifying' WHERE id=?", (jid,))        # second resultat, toujours mauvais
    jobs.finalize(jid)
    r = db.one('SELECT status,error,vmaf FROM jobs WHERE id=?', (jid,))
    assert r['status'] == 'skipped' and 'VMAF 80.0' in r['error'] and r['vmaf'] == 80.0, dict(r)
    assert os.path.exists(src), 'original conserve'

    os.environ['FAKE_VMAF'] = '95.2'
    jid, src = make(2)
    jobs.finalize(jid)
    r = db.one('SELECT status,vmaf FROM jobs WHERE id=?', (jid,))
    assert r['status'] == 'done' and r['vmaf'] == 95.2, dict(r)

    db.set_settings({'vmaf': {'keep_below': False}})
    os.environ['FAKE_VMAF'] = '70'
    jid, _ = make(3)
    jobs.finalize(jid)
    r = db.one('SELECT status,vmaf FROM jobs WHERE id=?', (jid,))
    assert r['status'] == 'done' and r['vmaf'] == 70.0, 'sous le minimum mais remplacement voulu'

    os.environ['FAKE_VMAF'] = 'fail'
    jid, _ = make(4)
    jobs.finalize(jid)
    r = db.one('SELECT status,vmaf FROM jobs WHERE id=?', (jid,))
    assert r['status'] == 'done' and r['vmaf'] is None, 'mesure impossible : on remplace quand meme'

    vmaf._AVAILABLE[vmaf.FFMPEG] = False
    os.environ['FAKE_VMAF'] = '10'
    jid, _ = make(5)
    jobs.finalize(jid)
    assert db.one('SELECT status FROM jobs WHERE id=?', (jid,))['status'] == 'done', 'sans libvmaf : saute'
    vmaf._AVAILABLE[vmaf.FFMPEG] = True
    ok('remplacement : original garde sous le minimum, score enregistre, mesure ratee ou absente ne bloque rien')

    s = vmaf.summary(0)
    assert s == {'n': 3, 'avg': 81.7, 'min': 70.0, 'low': 2}, s
    db.set_settings({'notify': {'url': ''}})
    txt = notify.weekly_text()
    assert 'VMAF, 3 échantillon(s)) : moyenne 81.7, minimum 70.0, 2 sous le seuil' in txt, txt
    ok('bilan de la semaine : nombre de mesures, moyenne, minimum, fichiers sous le seuil')

# ------------------------------------------------------------------ reglages
from fastapi.testclient import TestClient  # noqa: E402
from app import main  # noqa: E402
client = TestClient(main.app)
main.app.dependency_overrides[main.ui] = lambda: 'admin'
r = client.put('/api/settings', json={'vmaf': {'every': -3, 'seconds': 999, 'min_score': 150, 'keep_below': 0}},
               headers={'X-Requested-With': 'reencode'})
assert r.status_code == 200, r.text
assert db.get_settings()['vmaf'] == {'every': 0, 'seconds': 120, 'min_score': 100, 'keep_below': False}
ok('reglages bornes')

shutil.rmtree(TMP, ignore_errors=True)
print('tests vmaf : OK')
