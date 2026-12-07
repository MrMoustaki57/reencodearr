"""Hub 1.41.0 / agent 1.16.2 (depannage des echecs du 07/12) :
  - controle du resultat par l'agent : « non monotonically increasing dts » (vieux MP4 WEBRip) et les messages des
    decodeurs audio (« [mp3float] Header missing » d'un son MP3 copie tel quel) ne font plus refuser un fichier sain ;
    une vraie erreur video, si ;
  - source tronquee (en-tete 23 min, contenu 18 min 49) : « source abimee » au lieu de « duree differente » ;
  - echecs « source abimee » : categorie a part (a retelecharger), pas d'alerte WhatsApp de pic d'echecs ;
  - echec d'un fichier remplace depuis par Sonarr / Radarr (meme episode, autre version) : n'est plus affiche.

Lancer depuis le dossier du projet : python tests/test_depannage_141.py
"""
import os
import shutil
import subprocess
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix='rh-141-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
for d in ('data', 'series', 'films'):
    os.makedirs(os.path.join(TMP, d), exist_ok=True)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import db, jobs, journal, notify, pretest  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
journal.info = journal.warn = journal.error = lambda *a, **k: None
FF = shutil.which('ffmpeg')
now = time.time()


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ controle de l'agent
benign = ('[null @ 0x55d] Application provided invalid, non monotonically increasing dts to muxer in stream 0: 2 >= 2\n'
          '[mp3float @ 0x5572e3570180] Header missing\n'
          '    Last message repeated 10 times\n'
          '[aac @ 0x1] channel element 1.0 is not allocated\n'
          '[aist#0:1/mp3 @ 0x2] Error submitting packet to decoder: Invalid data found when processing input\n')
assert agent.decode_errors(benign) == [], agent.decode_errors(benign)
real = '[hevc @ 0x3] Could not find ref with POC 12\n'
assert agent.decode_errors(benign + real) == [real.strip()]
if FF:
    agent.CFG['ffmpeg'] = FF
    out = os.path.join(TMP, 'r.mkv')
    subprocess.run([FF, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=d=3:s=160x120', '-f', 'lavfi', '-i',
                    'sine=d=3', '-c:v', 'libx264', '-c:a', 'libmp3lame', out], check=True)
    assert agent.check_decode(out, 'cpu') is None
    data = bytearray(open(out, 'rb').read())
    for i in range(len(data) // 3, len(data) * 2 // 3, 97):
        data[i] ^= 0xFF
    open(out, 'wb').write(bytes(data))
    assert agent.check_decode(out, 'cpu'), 'video abimee : refusee'
ok('controle agent : dts non monotones et messages audio ignores, vraie erreur video refusee')

# ------------------------------------------------------------------ source tronquee
if FF:
    f = os.path.join(TMP, 'd.mkv')
    subprocess.run([FF, '-v', 'error', '-y', '-f', 'lavfi', '-i', 'testsrc=d=4:s=160x120', '-c:v', 'libx264', f],
                   check=True)
    assert abs(pretest.real_end(f) - 4) < 0.5, pretest.real_end(f)
pretest.real_end = lambda p: 1129.2
why = pretest.truncated('x', 1380.0, 1129.3, 5)
assert why and why.startswith('source abimee') and '18 min 49 sur 23 min' in why, why
pretest.real_end = lambda p: 1380.0
assert pretest.truncated('x', 1380.0, 1129.3, 5) is None, 'source complete : vraie difference de duree'
pretest.real_end = lambda p: None
assert pretest.truncated('x', 1380.0, 1129.3, 5) is None
assert jobs.cause_of(why) == 'damaged' and jobs.cause_of('source abimee : le son s arrete a 25 min sur 42') == 'damaged'
assert jobs.cause_of('duree differente (1.0 s -> 2.0 s)') == 'check'
ok('source qui s arrete avant sa duree annoncee : « source abimee », categorie a retelecharger')

# ------------------------------------------------------------------ echecs obsoletes
for p in ('S/S01E21 WEBDL.mkv', 'S/S01E22 WEBDL.mkv', 'S/S01E23 WEBDL.mkv', '.films/Ran (1985)/Ran DVD.mkv'):
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,finished,error) "
           "VALUES(?,?,1,'failed',?,1,1,?,'langues audio differentes')", (p, p.rsplit('/', 1)[0], now, now))
for p in ('S/S01E21 WEBDL.mkv', 'S/S01E22 Bluray.mkv', '.films/Ran (1985)/Ran Bluray.mkv'):
    db.run("INSERT INTO episodes(path,series,size,mtime) VALUES(?,?,1,1)", (p, p.rsplit('/', 1)[0]))
assert sorted(r['path'] for r in jobs.open_failures()) == ['S/S01E21 WEBDL.mkv', 'S/S01E23 WEBDL.mkv']
assert jobs.failures_count() == 2
ok('echec d un fichier remplace par Sonarr / Radarr (meme episode, autre version) : plus affiche ; disparu : garde')

# ------------------------------------------------------------------ pas d'alerte pour les sources abimees
db.run('DELETE FROM jobs')
for i in range(12):
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,finished,error) "
           "VALUES(?,'O',1,'failed',?,1,1,?,'source abimee : le son s arrete a 25 min sur 42')", ('O/%d.avi' % i, now,
                                                                                                time.time()))
sent = []
notify.configured = lambda: True
notify.send = lambda key, msg: sent.append(key) or True
notify.check()
assert not [k for k in sent if k.startswith('fail-')], sent
for i in range(10):
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,finished,error) "
           "VALUES(?,'P',1,'failed',?,1,1,?,'ffmpeg a echoue')", ('P/%d.mkv' % i, now, time.time()))
notify.check()
assert [k for k in sent if k.startswith('fail-')], sent
ok('pic d echecs : les sources abimees ne declenchent pas d alerte WhatsApp, les vrais echecs si')

# ------------------------------------------------------------------ Jellyfin lent par moments
from app import bandwidth  # noqa: E402
warns = []
bandwidth.journal.warn = lambda cat, msg, *a, **k: warns.append(msg)
bandwidth.servers = lambda c=None: [('http://jf', 'k')]
answers = iter([TimeoutError('timed out'), [], TimeoutError('timed out'), TimeoutError('timed out'),
                TimeoutError('timed out')])


def fake_sessions(url, key):
    a = next(answers)
    if isinstance(a, Exception):
        raise a
    return a


bandwidth.sessions = fake_sessions
for _ in range(4):
    bandwidth.check()
assert not warns and not bandwidth.STATE['error'], 'une ou deux reponses lentes : rien'
bandwidth.check()
assert len(warns) == 1 and 'injoignable' in warns[0], warns
assert bandwidth.SESSIONS_TIMEOUT_S >= 20
ok('Jellyfin lent par moments : « injoignable » seulement apres 3 echecs d affilee, delai de 20 s')

shutil.rmtree(TMP, ignore_errors=True)
print('tests hub 1.41.0 : OK')
