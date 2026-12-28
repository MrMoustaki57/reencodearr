"""Hub 1.47.0 : une source trouee (morceaux vides, telechargement importe trop tot) n'est jamais encodee ni remplacee.

Lancer depuis le dossier du projet : python tests/test_sources_trouees_1470.py
"""
import os
import shutil
import sys
import tempfile
import time
import types

TMP = tempfile.mkdtemp(prefix='rh-1470-')
LIB = os.path.join(TMP, 'series')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=LIB, MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import db, disks, jobs, library, pretest  # noqa: E402

os.makedirs(os.path.join(LIB, 'S'))
os.makedirs(os.path.join(TMP, 'data'), exist_ok=True)
db.init(os.path.join(TMP, 'data', 'hub.db'))
BLOCK = 4096


def make(name, blocks=2000, hole=0.0, zeros=0):
    """Fichier de donnees quelconques ; hole : part laissee vraiment vide (creuse) ; zeros : blocs ecrits a zero."""
    path = os.path.join(LIB, 'S', name)
    with open(path, 'wb') as f:
        for i in range(blocks):
            if i % 100 < hole * 100:
                f.seek(BLOCK, 1)
            else:
                f.write(bytes(BLOCK) if i < zeros else os.urandom(BLOCK))
        f.truncate(blocks * BLOCK)
    return path


def fake(st, share):
    return types.SimpleNamespace(st_size=st.st_size, st_blocks=int(st.st_size * share / 512))


full, holed, light = make('plein.mkv'), make('troue.mkv', hole=0.36), make('leger.mkv', hole=0.06)
assert pretest.holes(full) == 0
assert abs(pretest.holes(holed) - 0.36) < 0.08, pretest.holes(holed)
assert 0.02 <= pretest.holes(light) < 0.12, pretest.holes(light)
print('  ok  : part manquante mesuree (36 % et 6 %)')

assert pretest.holes(full, fake(os.stat(full), 0.9)) == 0, 'compression du NAS : lu, aucun bloc vide'
quiet = make('vide.mkv', zeros=20)
assert pretest.holes(quiet, fake(os.stat(quiet), 0.9)) == 0, '1 % de zeros : normal dans un fichier video'
opened = []
real_open = open
pretest.open = lambda *a, **k: opened.append(a) or real_open(*a, **k)
pretest.holes(full)
assert not opened, 'fichier plein : rien n est lu'
del pretest.open
print('  ok  : fichier compresse par le NAS accepte, fichier plein ecarte sans lecture')


def queue(name, pre=None):
    st = os.stat(os.path.join(LIB, 'S', name))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,pretest) VALUES(?,'S',1,'queued',?,?,?,?)",
           ('S/' + name, time.time(), st.st_size, int(st.st_mtime), pre))
    return db.one('SELECT MAX(id) i FROM jobs')['i']


def row(i):
    return db.one('SELECT * FROM jobs WHERE id=?', (i,))


a, b, c, d = queue('plein.mkv'), queue('troue.mkv', pre=2), queue('leger.mkv'), queue('vide.mkv')
db.run("INSERT INTO jobs(path,series,batch,status,created) VALUES('S/absent.mkv','S',1,'queued',1)")
db.set_settings({'fragile': {'enabled': True, 'hours': '00:00-00:01', 'max_mbs': 30}})
real_hours = disks.in_hours
disks.in_hours = lambda h, now=None: False
assert disks.fragile()
assert pretest.holes_once() == 0 and row(b)['status'] == 'queued', 'hors des heures permises : rien'
disks.in_hours = real_hours
pretest.disks.in_hours = lambda h, now=None: True
disks.POOL['busy'] = 'RESILVER'
assert pretest.holes_once() == 0, 'pool en reconstruction : rien'
disks.POOL['busy'] = ''
assert pretest.holes_once() == 2
assert row(a)['status'] == row(d)['status'] == 'queued' and row(a)['holes'] == 0
for i in (b, c):
    assert row(i)['status'] == 'failed' and row(i)['error'].startswith('source abimee : environ'), row(i)['error']
    assert jobs.cause_of(row(i)['error']) == 'damaged', 'categorie avec le bouton Retelecharger'
assert pretest.holes_once() == 0 and db.one("SELECT status FROM jobs WHERE path='S/absent.mkv'")['status'] == 'queued'
print('  ok  : file : sources trouees refusees (meme relancees a la main, meme en mode fragile), les autres gardees')

# dernier filet : le remplacement refuse, meme si l'encodage a eu lieu
e = queue('troue.mkv')
db.run("UPDATE jobs SET status='verifying' WHERE id=?", (e,))
library.ffprobe = lambda p: (_ for _ in ()).throw(AssertionError('refuse avant toute autre verification'))
jobs.finalize(e)
assert row(e)['status'] == 'failed' and 'du contenu manque' in row(e)['error'], dict(row(e))
assert os.path.exists(holed), 'original conserve'
print('  ok  : remplacement : un original troue n est jamais efface')
shutil.rmtree(TMP, ignore_errors=True)
print('tests hub 1.47.0 : OK')
