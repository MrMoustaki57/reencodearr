"""Copie de la sauvegarde sur un second support (hub 1.37.0) : copie verifiee avant d'effacer la plus ancienne,
4 gardees, une fois par jour ; partage absent ou copie illisible = echec compte une fois par jour, alerte WhatsApp
et sur l'accueil apres 2 jours ; rien de regle = rien ne se passe.

Lancer depuis le dossier du projet : python tests/test_copie_sauvegarde.py
"""
import os
import shutil
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-copie-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
from app import db, jobs, notify  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
sent = []
notify.send = lambda key, msg, wait=False: sent.append(key) or True


def ok(msg):
    print('  ok  :', msg)


assert jobs.copy_backup() is None, 'rien de regle'
DEST = os.path.join(TMP, 'nas')
os.makedirs(DEST)
db.set_settings({'backup_copy': {'dir': DEST, 'keep': 4}})
jobs.backup_db()
DAY = 86400
t0 = time.mktime((2026, 12, 6, 12, 0, 0, 0, 0, -1))
for i in range(4):          # anciennes copies deja sur le NAS
    f = os.path.join(DEST, 'hub-2026110%d.db' % i)
    open(f, 'wb').write(b'x')
    os.utime(f, (t0 - (10 - i) * DAY, t0 - (10 - i) * DAY))
okk, msg = jobs.copy_backup(t0)
assert okk and 'jobs' in msg, msg
names = sorted(os.listdir(DEST))
assert len(names) == 4 and jobs._backups(os.path.join(TMP, 'data', 'backups'))[-1] in names, names
assert 'hub-20261100.db' not in names, 'la plus ancienne part, apres verification'
assert not [f for f in os.listdir(DEST) if f.endswith('.tmp') or f.startswith('.restore')], os.listdir(DEST)
assert jobs.copy_backup(t0 + 60) is None, 'une fois par jour'
ok('copie verifiee, 4 gardees, la plus ancienne effacee seulement apres ; une fois par jour')

shutil.rmtree(DEST)
okk, msg = jobs.copy_backup(t0 + DAY)
assert not okk and 'absent' in msg and jobs.COPY['fails'] == 1 and not sent and jobs.copy_alert() is None
jobs.copy_backup(t0 + DAY + 3600)
assert jobs.COPY['fails'] == 1, 'un echec compte une fois par jour'
jobs.copy_backup(t0 + 2 * DAY)
assert jobs.COPY['fails'] == 2 and sent == ['backup-copy-2026-12-08'] and 'Synology' in jobs.copy_alert()
jobs.copy_backup(t0 + 2 * DAY + 3600)
assert sent == ['backup-copy-2026-12-08'], 'une alerte par jour'
os.makedirs(DEST)
okk, _ = jobs.copy_backup(t0 + 2 * DAY + 7200)
assert okk and jobs.COPY['fails'] == 0 and jobs.copy_alert() is None
ok('partage absent : echec compte une fois par jour, alerte WhatsApp et accueil apres 2 jours ; retour a la normale')

real = jobs._check_backup
jobs._check_backup = lambda path, work=None: (False, 'base abimee')
before = sorted(os.listdir(DEST))
okk, msg = jobs.copy_backup(t0 + 3 * DAY)
jobs._check_backup = real
assert not okk and 'illisible' in msg and sorted(os.listdir(DEST)) == before, 'copie ratee : rien d efface'
ok('copie illisible : retiree, aucune ancienne copie effacee')
shutil.rmtree(TMP, ignore_errors=True)
print('tests copie de sauvegarde : OK')
