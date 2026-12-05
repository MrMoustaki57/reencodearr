"""Fiabilite et confort (hub 1.27.0) :
  - dossier de transit absent ou fige : plus aucun fichier distribue, alerte dans l'en-tete, reprise seule ;
  - sauvegarde quotidienne de hub.db, 7 jours gardes ;
  - echec relance « en tete de file » (y compris un fichier deja en file).

Lancer depuis le dossier du projet : python tests/test_fiabilite.py
"""
import os
import shutil
import sqlite3
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix='rh-fiab-')
LIB = os.path.join(TMP, 'series')
os.makedirs(os.path.join(LIB, 'S'))
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=LIB, MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import config, db, jobs  # noqa: E402


def ok(m):
    print('  ok  :', m)


db.init(os.path.join(TMP, 'data', 'hub.db'))
os.makedirs(config.STAGING_DIR, exist_ok=True)
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('pc','x',1,"
             "'[\"0\"]','{}',?,?)", (time.time(), time.time()))
host = db.one('SELECT * FROM hosts WHERE id=?', (hid,))
for i in range(4):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'S',100,1,'{\"duration\":10}','h264')",
           ('S/%d.mkv' % i,))
for i in range(3):
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,'S',?,'queued',?,100,1)",
           ('S/%d.mkv' % i, 1000 + i, time.time()))

# ------------------------------------------------------------------ dossier de transit
assert jobs.check_staging() and jobs.staging_alert() is None
shutil.rmtree(config.STAGING_DIR)
assert not jobs.check_staging() and 'absent' in jobs.STAGING['why']
assert jobs.claim(host, '0') is None, 'transit absent : rien n est distribue'
assert 'indisponible' in jobs.staging_alert()
os.makedirs(config.STAGING_DIR)
assert jobs.check_staging() and jobs.claim(host, '0')
logs = [r['message'] for r in db.q("SELECT message FROM logs WHERE source='system' ORDER BY id")]
assert any('plus aucun fichier' in m for m in logs) and any('de nouveau disponible' in m for m in logs), logs
ok('transit absent : distribution arretee, alerte, journal ; reprise seule au retour')

release = threading.Event()
real = jobs._staging_probe
starts = []


def hung(box):
    starts.append(1)
    release.wait()
    real(box)


jobs._staging_probe = hung
jobs.STAGING_TIMEOUT = 0.3
t0 = time.time()
assert not jobs.check_staging() and 'ne repond plus' in jobs.STAGING['why'] and time.time() - t0 < 2
r2 = jobs.check_staging(); assert not r2 and len(starts) == 1, ('un seul test en attente sur un partage fige', r2, starts)
release.set()
time.sleep(0.2)
jobs._staging_probe = real
assert jobs.check_staging()
ok('partage fige : le test ne bloque pas le hub et ne s empile pas')

# ------------------------------------------------------------------ sauvegarde
dest = jobs.backup_db()
assert dest and os.path.exists(dest)
c = sqlite3.connect(dest)
assert c.execute('SELECT COUNT(*) FROM jobs').fetchone()[0] == 3
c.close()
assert jobs.backup_db() is None, 'une par jour'
bdir = os.path.dirname(dest)
for d in range(1, 10):
    open(os.path.join(bdir, 'hub-2026010%d.db' % d if d < 10 else 'x'), 'w').close()
os.remove(dest)
jobs.backup_db()
assert len([f for f in os.listdir(bdir) if f.endswith('.db')]) == 7
ok('sauvegarde quotidienne de hub.db, 7 gardees')

# ------------------------------------------------------------------ relance en tete de file
db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,error) "
       "VALUES('S/3.mkv','S',5,'failed',?,100,1,'langues audio differentes')", (time.time(),))
fid = db.one("SELECT id FROM jobs WHERE status='failed'")['id']
assert jobs.retry_failures([fid], front=True) == 1
first = db.one("SELECT path FROM jobs WHERE status='queued' ORDER BY batch,id LIMIT 1")
assert first['path'] == 'S/3.mkv', first
db.run("UPDATE jobs SET status='failed' WHERE path='S/2.mkv'")
f2 = db.one("SELECT id FROM jobs WHERE path='S/2.mkv'")['id']
db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES('S/2.mkv','S',99999,'queued',?,100,1)",
       (time.time(),))
assert jobs.retry_failures([f2]) == 0, 'deja en file, sans tete de file : rien'
assert jobs.retry_failures([f2], front=True) == 1, 'deja en file : avance en tete'
first = db.one("SELECT path FROM jobs WHERE status='queued' ORDER BY batch,id LIMIT 1")
assert first['path'] == 'S/2.mkv', first
ok('echec relance en tete de file, meme deja en file')

print('tests fiabilite : OK')
