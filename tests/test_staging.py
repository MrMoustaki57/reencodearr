"""Hub 1.15.1 :
  - STAGING_DIR reglable ; sur le meme systeme de fichiers que la bibliotheque, le resultat est renomme a sa place
    au lieu d'etre recopie (une seule ecriture par encodage) ; sinon, copie comme avant ;
  - une modification des reglages faite hors du hub (pause ecrite dans hub.db par un script) est vue a chaud.

Lancer depuis le dossier du projet : python tests/test_staging.py
"""
import json
import os
import shutil
import sqlite3
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-staging-')
LIB = os.path.join(TMP, 'series')
os.makedirs(os.path.join(LIB, 'S'))
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=LIB, MOVIES_DIR=os.path.join(TMP, 'films'),
                  STAGING_DIR=os.path.join(LIB, '.reencodearr-staging'))
sys.path.insert(0, ROOT)
from app import config, db, jobs  # noqa: E402

assert config.STAGING_DIR == os.path.join(LIB, '.reencodearr-staging')
os.makedirs(config.STAGING_DIR)
print('  ok  : STAGING_DIR reglable')


def case(name):
    src, staged = os.path.join(LIB, 'S', name + '.mp4'), os.path.join(config.STAGING_DIR, name + '.mkv')
    open(src, 'wb').write(b'original')
    open(staged, 'wb').write(b'resultat encode')
    return src, staged, os.path.join(LIB, 'S', name + '.mkv')


db.init(os.path.join(TMP, 'data', 'hub.db'))
src, staged, target = case('a')
ino = os.stat(staged).st_ino
jobs.replace_file(src, staged, target, 'replace', None)
assert open(target, 'rb').read() == b'resultat encode' and not os.path.exists(src) and not os.path.exists(staged)
assert os.stat(target).st_ino == ino            # meme fichier : renomme, pas recopie
print('  ok  : meme systeme de fichiers : renommage, sans copie')

src, staged, target = case('b')
real_replace = os.replace
calls = []


def exdev_once(a, b):
    calls.append(a)
    if len(calls) == 1:
        raise OSError(18, 'Invalid cross-device link')
    return real_replace(a, b)


jobs.os.replace = exdev_once
jobs.replace_file(src, staged, target, 'replace', None)
jobs.os.replace = real_replace
assert open(target, 'rb').read() == b'resultat encode' and not os.path.exists(src)
print('  ok  : autre systeme de fichiers : copie comme avant')

db.init(os.path.join(TMP, 'data', 'hub.db'))
assert db.get_settings()['paused'] is False
ext = sqlite3.connect(os.path.join(TMP, 'data', 'hub.db'))
ext.execute("INSERT INTO settings(key,value) VALUES('paused',?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (json.dumps(True),))
ext.commit()
assert db.get_settings()['paused'] is True
db.set_settings({'paused': False})
assert db.get_settings()['paused'] is False
print('  ok  : pause ecrite dans hub.db par un autre processus : prise en compte a chaud')

shutil.rmtree(TMP, ignore_errors=True)
print('TOUT EST OK')
