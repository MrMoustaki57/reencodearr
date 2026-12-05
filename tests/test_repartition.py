"""Repartition (hub 1.29.0) :
  - un host rapide prend le plus gros des 20 premiers fichiers, un host lent (vieux GPU ou reseau lent) le plus petit ;
  - un fichier passe en tete (priorite, relance « en tete ») part toujours en premier ;
  - une erreur de machine (pilote, reseau) renvoie le fichier sur une autre machine sans compter de tentative,
    et ce host l'evite une heure ; seul en ligne, il peut le reprendre ; 3 reprises gratuites au plus.

Lancer depuis le dossier du projet : python tests/test_repartition.py
"""
import os
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix='rh-repart-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import db, jobs  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
now = time.time()


def host(name):
    hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES(?,?,1,"
                 "'[\"0\"]','{}',?,?)", (name, name, now, now))
    return hid


fast, mid, slow = host('pc-3070'), host('laptop'), host('pc-jordan')
H = {h: db.one('SELECT * FROM hosts WHERE id=?', (h,)) for h in (fast, mid, slow)}
# historique : 3070 a 30 Go/h, laptop 10 Go/h, jordan 3 Go/h (reseau)
for hid, gb_h in ((fast, 30), (mid, 10), (slow, 3)):
    for i in range(6):
        db.run("INSERT INTO jobs(path,series,batch,status,host_id,src_size,src_mtime,started,finished,created) "
               "VALUES(?,'old',0,'done',?,?,1,?,?,?)", ('old/%d-%d' % (hid, i), hid, int(1e9), now - 3600,
                                                        now - 3600 + 1e9 / (gb_h * 1e9) * 3600, now))
sizes = [500, 3000, 200, 1500, 800]
for i, sz in enumerate(sizes):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'S',?,1,'{\"duration\":10}','h264')",
           ('S/%d.mkv' % i, sz * 10 ** 6))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,'S',1,'queued',?,?,1)",
           ('S/%d.mkv' % i, now, sz * 10 ** 6))
assert jobs.host_speed_class(fast) == 'fast' and jobs.host_speed_class(slow) == 'slow' and jobs.host_speed_class(mid) == ''
a = jobs.claim(H[fast], '0')
b = jobs.claim(H[slow], '0')
c = jobs.claim(H[mid], '0')
assert (a['size'], b['size'], c['size']) == (3000 * 10 ** 6, 200 * 10 ** 6, 500 * 10 ** 6), (a['size'], b['size'], c['size'])
print('  ok  : gros fichier au GPU rapide, petit au host lent, ordre de la file pour les autres')

# fichier passe en tete : pour tout le monde
db.run("UPDATE jobs SET status='done' WHERE path LIKE 'S/%'")
for i, sz in enumerate((100, 4000)):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'T',?,1,'{}','h264')", ('T/%d' % i, sz))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,'T',5,'queued',?,?,1)",
           ('T/%d' % i, now, sz))
urgent = db.one("SELECT id FROM jobs WHERE path='T/0'")['id']
jobs.prioritize_job(urgent)
db.run("UPDATE jobs SET status='done' WHERE host_id=? AND status='claimed'", (fast,))
assert jobs.claim(H[fast], '0')['id'] == urgent, 'urgent avant le plus gros'
print('  ok  : fichier passe en tete : pris en premier meme par le GPU rapide')

# erreur de machine : repart ailleurs, sans penalite
j = db.one("SELECT * FROM jobs WHERE path='T/1'")
db.run("UPDATE jobs SET status='done' WHERE host_id=? AND status='claimed'", (slow,))
got = jobs.claim(H[slow], '0')
assert got['id'] == j['id']
jobs.fail(j['id'], slow, 'ffmpeg a echoue : [hevc_nvenc] OpenEncodeSession failed: no capable devices found',
          token=got['token'])
r = db.one('SELECT * FROM jobs WHERE id=?', (j['id'],))
assert r['status'] == 'queued' and r['attempts'] == 0 and r['free_retries'] == 1 and r['avoid_host'] == slow, dict(r)
assert jobs.claim(H[slow], '0') is None, 'le host en panne l evite'
db.run("UPDATE jobs SET status='done' WHERE host_id=? AND status='claimed'", (mid,))
assert jobs.claim(H[mid], '0')['id'] == j['id'], 'un autre host le prend'
print('  ok  : erreur de pilote : le fichier repart sur une autre machine sans compter de tentative')

# seul en ligne : il peut le reprendre
got = db.one('SELECT claim_token FROM jobs WHERE id=?', (j['id'],))['claim_token']
jobs.fail(j['id'], mid, 'agent injoignable (bail expire)', token=got)
db.run('UPDATE hosts SET last_seen=0 WHERE id!=?', (mid,))
assert jobs.claim(H[mid], '0')['id'] == j['id'], 'seul host en ligne : il le reprend'
print('  ok  : seul host en ligne : il reprend le fichier')

# 3 reprises gratuites puis tentatives normales
for k in range(1):
    t = db.one('SELECT claim_token FROM jobs WHERE id=?', (j['id'],))['claim_token']
    jobs.fail(j['id'], mid, 'agent injoignable (bail expire)', token=t)
    jobs.claim(H[mid], '0')
r = db.one('SELECT * FROM jobs WHERE id=?', (j['id'],))
assert r['free_retries'] == 3, dict(r)
t = r['claim_token']
jobs.fail(j['id'], mid, 'agent injoignable (bail expire)', token=t)
r = db.one('SELECT * FROM jobs WHERE id=?', (j['id'],))
assert r['free_retries'] == 3 and r['error'].startswith('tentative'), dict(r)
print('  ok  : au plus 3 reprises sans penalite, puis tentatives normales')
print('tests repartition : OK')
