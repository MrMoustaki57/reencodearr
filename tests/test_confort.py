"""Confort (hub 1.22.0) :
  - debit recent de la ferme et temps restant (file d'attente, bibliotheque, encodage en cours) ;
  - statistiques par machine (7 derniers jours, debit en encodage) ;
  - alerte quand la quarantaine depasse un seuil (bandeau et une ligne au journal).

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_confort.py
"""
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-confort-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
os.makedirs(os.path.join(TMP, 'series'))
sys.path.insert(0, ROOT)
from fastapi.testclient import TestClient  # noqa: E402

from app import config, db, jobs, journal, main  # noqa: E402

GB = 10 ** 9


def ok(msg):
    print('  ok  :', msg)


db.init(os.path.join(TMP, 'data', 'hub.db'))
now = time.time()
gpu = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('encodage-gpu','a',1,'[]','{}',?,?)", (now, now))
pc = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('portable','b',1,'[]','{}',?,?)", (now, now))


def job(path, status, host, src, out=None, started=None, finished=None, progress=0):
    return db.run("INSERT INTO jobs(path,series,batch,status,host_id,src_size,out_size,started,finished,progress,created,src_mtime) "
                  "VALUES(?,?,1,?,?,?,?,?,?,?,?,1)", (path, path.split('/')[0], status, host, src, out, started, finished,
                                                    progress, now))


assert jobs.throughput() is None, 'pas de donnees'
# derniere heure : 4 fichiers de 3 Go termines (le premier commence il y a 1 h) -> 12 Go/h
for i in range(4):
    job('S/e%d.mkv' % i, 'done', gpu, 3 * GB, int(1.2 * GB), now - 3600 + i * 900, now - 2700 + i * 900)
job('S/old.mkv', 'done', pc, 10 * GB, 4 * GB, now - 10 * 86400, now - 10 * 86400 + 36000)   # vieux, lent
rate = jobs.throughput()
assert abs(rate * 3600 / GB - 12) < 0.2, rate * 3600 / GB
job('S/q1.mkv', 'queued', None, 6 * GB)
job('S/q2.mkv', 'encoding', gpu, 4 * GB, started=now - 600, progress=50)
assert jobs.queue_remaining() == 8 * GB
ok('debit recent (fenetre de 6 h) et volume restant dans la file')

main.app.dependency_overrides[main.ui] = lambda: 'admin'
client = TestClient(main.app)
qd = client.get('/api/queue').json()
assert abs(qd['eta_s'] - 8 * GB / rate) < 5, qd['eta_s']
assert [j for j in qd['jobs'] if j['file'] == 'q2.mkv'][0]['started'] == now - 600
db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec,bad) VALUES('T/a.mkv','T',?,1,'{}','h264',0)", (24 * GB,))
st = client.get('/api/stats').json()
assert st['rate_gb_per_hour'] == 12.0 and abs(st['todo']['eta_s'] - 24 * GB / rate) < 5, st
h = {x['name']: x for x in st['hosts']}
assert h['encodage-gpu']['week_n'] == 4 and h['encodage-gpu']['week_saved'] == 4 * int(1.8 * GB), h
assert h['encodage-gpu']['gb_per_hour'] == 12.0, h       # 3 Go en 15 min par fichier
assert h['portable']['week_n'] == 0 and h['portable']['gb_per_hour'] == 1.0, h
ok('temps restant (file et bibliotheque), stats par machine : 7 jours et debit en encodage')

# ------------------------------------------------------------------ quarantaine
assert client.get('/api/status').json()['alerts'] == []
qdir = os.path.join(config.SERIES_DIR, config.QUARANTINE, 'originaux')
os.makedirs(qdir)
with open(os.path.join(qdir, 'gros.mkv'), 'wb') as f:
    f.truncate(3 * GB)       # fichier creux : 3 Go annonces, rien d'ecrit
db.set_settings({'quarantine_alert_gb': 2})
jobs.quarantine_check()
jobs.quarantine_check()
alerts = client.get('/api/status').json()['alerts']
assert len(alerts) == 1 and '3 Go' in alerts[0] and '2 Go' in alerts[0], alerts
assert sum('quarantaine occupe' in l['message'] for l in journal.query(limit=50)) == 1, 'une seule ligne au journal'
db.set_settings({'quarantine_alert_gb': 0})
assert client.get('/api/status').json()['alerts'] == [], '0 = jamais'
db.set_settings({'quarantine_alert_gb': 2})
client.delete('/api/quarantine?confirm=yes', headers={'X-Requested-With': 'reencode'})
assert client.get('/api/status').json()['alerts'] == [], 'quarantaine videe : plus d alerte'
assert main._clean_settings({'quarantine_alert_gb': -5})['quarantine_alert_gb'] == 0
ok('alerte de quarantaine : seuil reglable, bandeau, une ligne au journal, disparait une fois videe')

main.app.dependency_overrides.clear()
print('TOUT EST OK')
