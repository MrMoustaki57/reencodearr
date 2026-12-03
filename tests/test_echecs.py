"""Onglet Echecs (hub 1.17.0) :
  - seuls les echecs definitifs encore a traiter sont listes (pas ceux relances, reussis depuis ou ecartes) ;
  - regroupement par cause d'apres le message d'erreur ;
  - relance groupee (fichier disparu ou deja en file : ignore), mise a l'ecart, compteur de l'en-tete.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_echecs.py
"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-echecs-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
from fastapi.testclient import TestClient  # noqa: E402

from app import db, jobs, main  # noqa: E402


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ causes
for err, cause in [
        ('ffmpeg a echoue : [hevc_nvenc] OpenEncodeSessionEx failed: unsupported device (2)', 'gpu'),
        ('ffmpeg a echoue : Cannot load libcuda.so.1', 'gpu'),
        ('espace disque insuffisant sur /opt/reencodearr-agent', 'disk'),
        ('original modifie pendant l encodage', 'source'),
        ('duree differente (1320.0 s -> 1290.5 s)', 'check'),
        ('erreur au decodage du resultat : Invalid NAL unit size', 'check'),
        ('un fichier du meme nom existe deja : a.mkv', 'name'),
        ('agent injoignable (bail expire)', 'network'),
        ('<urlopen error [Errno 111] Connection refused>', 'network'),
        ('fichier encode perdu (redemarrage du serveur)', 'hub'),
        ('ffmpeg a echoue : Invalid data found when processing input', 'ffmpeg'),
        ('quelque chose d inattendu', 'other'), ('', 'other'), (None, 'other')]:
    assert jobs.cause_of(err) == cause, (err, jobs.cause_of(err), cause)
assert set(jobs.CAUSE_INFO) == {k for k, *_ in jobs.CAUSES}
ok('cause deduite du message d erreur')

# ------------------------------------------------------------------ donnees
db.init(os.path.join(TMP, 'data', 'hub.db'))
now = time.time()
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('pc-bureau','x',1,"
             "'[\"0\"]','{}',?,?)", (now, now))


def episode(path, bad=1):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec,bad,issues) VALUES(?,?,100,1,'{\"duration\":10}',"
           "'h264',?,?)", (path, path.split('/')[0], bad,
                           json.dumps([{'src': 'encode', 'msg': 'echec'}] if bad else [])))


def job(path, status, error='', finished=None):
    return db.run("INSERT INTO jobs(path,series,batch,status,host_id,gpu,attempts,error,created,finished,src_size,src_mtime) "
                  "VALUES(?,?,1,?,?,'0',3,?,?,?,100,1)", (path, path.split('/')[0], status, hid, error, now,
                                                          finished or now))


nv = 'ffmpeg a echoue : [hevc_nvenc] OpenEncodeSessionEx failed: out of memory (10)'
for p in ('S/a.mkv', 'S/b.mkv', 'S/c.mkv', 'S/d.mkv', 'S/e.mkv'):
    episode(p)
a = job('S/a.mkv', 'failed', nv)
b = job('S/b.mkv', 'failed', nv, now - 60)
c = job('S/c.mkv', 'failed', 'duree differente (10.0 s -> 8.0 s)')
job('S/d.mkv', 'failed', nv)                       # echoue puis reussi : plus a traiter
job('S/d.mkv', 'done')
job('S/e.mkv', 'failed', nv)                       # echoue puis relance (en file) : plus a traiter
job('S/e.mkv', 'queued')
gone = job('S/disparu.mkv', 'failed', 'original introuvable')     # fichier sorti de la bibliotheque
job('S/f.mkv', 'canceled', 'annule')
job('S/g.mkv', 'skipped', 'deja compact')

main.app.dependency_overrides[main.ui] = lambda: 'admin'
client = TestClient(main.app)


def get():
    r = client.get('/api/failures')
    assert r.status_code == 200, r.text
    return r.json()


d = get()
assert d['total'] == 4, d
assert [g['cause'] for g in d['groups']] == ['gpu', 'source', 'check'], [g['cause'] for g in d['groups']]
g = d['groups'][0]
assert [j['id'] for j in g['jobs']] == [a, b], 'le plus recent en premier'
assert g['label'] == 'GPU ou pilote' and 'Hosts' in g['hint']
j = g['jobs'][0]
assert j['host'] == 'pc-bureau' and j['gpu'] == '0' and j['attempts'] == 3 and j['exists'] and j['file'] == 'a.mkv', j
assert d['groups'][1]['jobs'][0]['exists'] is False
assert client.get('/api/status').json()['failures'] == 4
ok('liste : echecs a traiter seulement, groupes par cause (le plus gros groupe d abord), compteur')

# ------------------------------------------------------------------ relance
r = client.post('/api/failures/retry', json={'ids': [a, b, gone]})
assert r.status_code == 200 and r.json()['retried'] == 2, r.text
assert db.one("SELECT COUNT(*) AS n FROM jobs WHERE status='queued' AND path IN ('S/a.mkv','S/b.mkv')")['n'] == 2
assert db.one("SELECT bad FROM episodes WHERE path='S/a.mkv'")['bad'] == 0, 'le marquage defectueux de l echec est retire'
d = get()
assert d['total'] == 2 and [g['cause'] for g in d['groups']] == ['source', 'check'], d
r = client.post('/api/failures/retry', json={'ids': [a]})
assert r.json()['retried'] == 0, 'deja en file : pas de doublon'
assert db.one("SELECT COUNT(*) AS n FROM jobs WHERE path='S/a.mkv' AND status='queued'")['n'] == 1
ok('relance groupee : remis en file, fichier disparu ou deja en file ignore')

# un job relance qui echoue de nouveau revient dans l onglet
qa = db.one("SELECT id FROM jobs WHERE path='S/a.mkv' AND status='queued'")['id']
db.run("UPDATE jobs SET status='failed',error=?,finished=? WHERE id=?", (nv, time.time(), qa))
assert get()['total'] == 3
ok('nouvel echec apres relance : de retour dans l onglet')

# ------------------------------------------------------------------ mise a l ecart
r = client.post('/api/failures/dismiss', json={'ids': [c, gone, qa]})
assert r.status_code == 200 and r.json()['dismissed'] == 3, r.text
assert get()['total'] == 0 and client.get('/api/status').json()['failures'] == 0
assert db.one("SELECT bad FROM episodes WHERE path='S/c.mkv'")['bad'] == 1, 'reste marque defectueux'
assert client.post('/api/failures/dismiss', json={'ids': [c]}).json()['dismissed'] == 0
ok('mise a l ecart : retire de l onglet, fichier toujours marque defectueux')

# ------------------------------------------------------------------ requetes invalides
for body in ({}, {'ids': []}, {'ids': 'tout'}, {'ids': ['1']}, {'ids': list(range(5001))}):
    assert client.post('/api/failures/retry', json=body).status_code == 400, body
    assert client.post('/api/failures/dismiss', json=body).status_code == 400, body
main.app.dependency_overrides.clear()
assert client.get('/api/failures').status_code == 401
assert client.post('/api/failures/retry', json={'ids': [a]}).status_code in (401, 403)
ok('requetes invalides refusees, connexion requise')

print('TOUT EST OK')
