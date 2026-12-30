"""Conditions de travail d'un host (hub 1.18.0 / agent 1.8.0), pour les portables et PC de bureau :
  - hub : validation, enregistrement, envoi a l'agent dans la reponse au heartbeat, fichier rendu sans penalite ;
  - agent : plages horaires, secteur, PC utilise (loginctl), temperature avec hysteresis ;
  - un encodage en cours est rendu au hub quand une condition tombe (pas pour la temperature) ;
  - lecture de la structure Windows WTSINFOEXW aux bons decalages.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_conditions.py
"""
import ctypes
import json
import os
import sys
import tempfile
import time
import types

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-cond-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import agents, db, jobs, main, security  # noqa: E402

LOGS = []
agent.log = LOGS.append


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ hub : validation
P = agents.check_policy
assert P({}) == agents.POLICY_DEFAULT
assert P({'ac_only': 1, 'hours': ' 18:00 - 08:00 ', 'max_temp': 85, 'idle_minutes': 5})['hours'] == '18:00-08:00'
for bad in ({'hours': '25:00-08:00'}, {'hours': '18h-8h'}, {'hours': '08:00-08:00'}, {'max_temp': 30},
            {'max_temp': 'chaud'}, {'idle_minutes': 0}, {'idle_minutes': 1000}, {'idle_minutes': '5'}, 'texte'):
    try:
        P(bad)
        raise AssertionError('accepte : %r' % (bad,))
    except ValueError:
        pass
assert P({'max_temp': 0, 'hours': ''})['max_temp'] == 0
assert P({'inconnu': 1}) == agents.POLICY_DEFAULT
ok('validation des conditions (plages, temperature, inactivite)')

# ------------------------------------------------------------------ hub : API
db.init(os.path.join(TMP, 'data', 'hub.db'))
now = time.time()
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('portable',?,1,"
             "'[\"qsv\"]',?,?,?)", (security.sha('jeton'), json.dumps({'version': '1.8.0', 'waiting': 'sur batterie',
                                                                       'conditions': {'ac': False}}), now, now))
main.app.dependency_overrides[main.ui] = lambda: 'admin'
client = TestClient(main.app)
h = [x for x in client.get('/api/hosts').json()['hosts'] if x['id'] == hid][0]
assert h['policy'] == agents.POLICY_DEFAULT and h['waiting'] == 'sur batterie' and h['policy_supported'], h
r = client.patch('/api/hosts/%d' % hid, json={'policy': {'ac_only': True, 'hours': '18:00-08:00', 'low_priority': True}})
assert r.status_code == 200, r.text
assert client.patch('/api/hosts/%d' % hid, json={'policy': {'hours': 'nuit'}}).status_code == 400
h = [x for x in client.get('/api/hosts').json()['hosts'] if x['id'] == hid][0]
assert h['policy']['ac_only'] and h['policy']['hours'] == '18:00-08:00' and h['policy']['low_priority'], h['policy']


def beat(**info):
    return client.post('/api/agent/heartbeat', json={'info': dict({'version': '1.8.0', 'gpus': [{'id': 'qsv', 'name': 'Intel'}]},
                                                                  **info)},
                       headers={'Authorization': 'Bearer jeton'}).json()


hb = beat(waiting='hors des plages horaires (18:00-08:00)', conditions={'ac': True, 'user': None, 'temp': 61.6})
assert hb['policy']['ac_only'] and hb['policy']['hours'] == '18:00-08:00', hb
h = [x for x in client.get('/api/hosts').json()['hosts'] if x['id'] == hid][0]
assert h['waiting'] == 'hors des plages horaires (18:00-08:00)', h['waiting']
assert h['conditions'] == {'ac': True, 'user': None, 'temp': 62}, h['conditions']
beat(waiting='', conditions={'ac': 'oui', 'temp': 'chaud', 'autre': 1})
h = [x for x in client.get('/api/hosts').json()['hosts'] if x['id'] == hid][0]
assert h['waiting'] == '' and h['conditions'] == {}, ('etat de l agent mis a jour, valeurs invalides ecartees', h)
db.run("UPDATE hosts SET info=? WHERE id=?", (json.dumps({'version': '1.7.1'}), hid))
assert not [x for x in client.get('/api/hosts').json()['hosts'] if x['id'] == hid][0]['policy_supported']
ok('API : enregistrement, envoi a l agent, etat d attente remonte, agent trop ancien signale')

# fichier rendu par l'agent : remis en file sans tentative perdue
db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES('S/a.mkv','S',100,1,'{\"duration\":10}','h264')")
jid = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES('S/a.mkv','S',1,'queued',?,100,1)",
             (now,))
host = db.one('SELECT * FROM hosts WHERE id=?', (hid,))
for _ in range(5):          # plus de rendus que de tentatives autorisees : jamais d'echec definitif
    job = jobs.claim(host, 'qsv')
    assert job and job['id'] == jid, job
    r = client.post('/api/agent/jobs/%d/fail' % jid, json={'reason': 'sur batterie', 'requeue': True},
                    headers={'Authorization': 'Bearer jeton', 'X-Job-Token': job['token']})
    assert r.status_code == 200
    j = db.one('SELECT * FROM jobs WHERE id=?', (jid,))
    assert j['status'] == 'queued' and j['attempts'] == 0 and j['error'] == 'rendu : sur batterie', dict(j)
job = jobs.claim(host, 'qsv')
client.post('/api/agent/jobs/%d/fail' % jid, json={'reason': 'ffmpeg a echoue'},
            headers={'Authorization': 'Bearer jeton', 'X-Job-Token': job['token']})
assert db.one('SELECT attempts FROM jobs WHERE id=?', (jid,))['attempts'] == 1, 'un vrai echec compte toujours'
main.app.dependency_overrides.clear()
ok('fichier rendu (requeue) : remis en file sans tentative perdue, meme plusieurs fois')

# ------------------------------------------------------------------ agent : plages horaires
def at(wday, hh, mm):
    """Horodatage local d'un jour de la semaine (0 = lundi) a hh:mm."""
    base = time.mktime((2026, 11, 30, hh, mm, 0, 0, 0, -1))      # lundi 30 novembre 2026
    return base + wday * 86400


night = {'hours': '18:00-08:00', 'weekend_all_day': True}
assert agent.in_hours(night, at(0, 19, 0)) and agent.in_hours(night, at(1, 7, 59))
assert not agent.in_hours(night, at(1, 8, 0)) and not agent.in_hours(night, at(2, 12, 0))
assert agent.in_hours(night, at(5, 12, 0)) and agent.in_hours(night, at(6, 15, 0)), 'week-end'
assert not agent.in_hours(dict(night, weekend_all_day=False), at(5, 12, 0))
day = {'hours': '09:30-17:00'}
assert agent.in_hours(day, at(2, 9, 30)) and not agent.in_hours(day, at(2, 17, 0)) and not agent.in_hours(day, at(2, 9, 0))
assert agent.in_hours({}, at(2, 3, 0))
ok('plages horaires (y compris passage de minuit et week-end)')

# ------------------------------------------------------------------ agent : secteur (sysfs)
ps = os.path.join(TMP, 'power')


def supply(name, **files):
    os.makedirs(os.path.join(ps, name), exist_ok=True)
    for k, v in files.items():
        with open(os.path.join(ps, name, k), 'w') as f:
            f.write(v + '\n')


agent.POWER_DIR = ps
os.makedirs(ps)
assert agent.on_ac() is True, 'aucune alimentation declaree : PC fixe'
supply('BAT0', type='Battery', status='Discharging')
assert agent.on_ac() is False
supply('BAT0', type='Battery', status='Charging')
assert agent.on_ac() is True
supply('AC', type='Mains', online='0')
supply('BAT0', type='Battery', status='Discharging')
assert agent.on_ac() is False
supply('AC', type='Mains', online='1')
assert agent.on_ac() is True
agent.POWER_DIR = os.path.join(TMP, 'absent')
assert agent.on_ac() is None
ok('secteur ou batterie lu dans /sys/class/power_supply, inconnu si absent')

# ------------------------------------------------------------------ agent : PC utilise (loginctl)
real_run = agent.subprocess.run
SESS = {}


def fake_run(cmd, **k):
    if cmd[:2] == ['loginctl', 'list-sessions']:
        return types.SimpleNamespace(returncode=0, stdout=''.join('%s 1000 user seat0 tty2\n' % s for s in SESS), stderr='')
    if cmd[:2] == ['loginctl', 'show-session']:
        return types.SimpleNamespace(returncode=0, stdout='\n'.join('%s=%s' % kv for kv in SESS[cmd[2]].items()), stderr='')
    raise FileNotFoundError(cmd[0])


agent.subprocess.run = fake_run
base = {'Class': 'user', 'Active': 'yes', 'Remote': 'no', 'LockedHint': 'no', 'IdleHint': 'no', 'IdleSinceHint': '0'}
assert agent.user_active(10) is False, 'personne de connecte'
SESS['2'] = dict(base)
assert agent.user_active(10) is True
SESS['2'] = dict(base, LockedHint='yes')
assert agent.user_active(10) is False, 'session verrouillee'
SESS['2'] = dict(base, IdleHint='yes', IdleSinceHint=str(int((time.time() - 1200) * 1e6)))
assert agent.user_active(10) is False and agent.user_active(30) is True, 'inactif depuis 20 min'
SESS['2'] = dict(base, Remote='yes')
SESS['3'] = dict(base, Class='greeter')
assert agent.user_active(10) is False, 'session distante (ssh) et ecran de connexion ignores'
agent.subprocess.run = lambda *a, **k: (_ for _ in ()).throw(FileNotFoundError('loginctl'))
assert agent.user_active(10) is None, 'conteneur sans loginctl : inconnu'
ok('PC utilise : session locale active, deverrouillee, activite recente (loginctl)')

# ------------------------------------------------------------------ agent : WTSINFOEXW (Windows)
W = ctypes.c_uint16


class Level1(ctypes.Structure):
    _fields_ = [('SessionId', ctypes.c_uint32), ('SessionState', ctypes.c_int32), ('SessionFlags', ctypes.c_int32),
                ('WinStationName', W * 33), ('UserName', W * 21), ('DomainName', W * 18),
                ('LogonTime', ctypes.c_int64), ('ConnectTime', ctypes.c_int64), ('DisconnectTime', ctypes.c_int64),
                ('LastInputTime', ctypes.c_int64), ('CurrentTime', ctypes.c_int64),
                ('IncomingBytes', ctypes.c_uint32), ('OutgoingBytes', ctypes.c_uint32),
                ('IncomingFrames', ctypes.c_uint32), ('OutgoingFrames', ctypes.c_uint32),
                ('IncomingCompressedBytes', ctypes.c_uint32), ('OutgoingCompressedBytes', ctypes.c_uint32)]


class InfoEx(ctypes.Structure):
    _fields_ = [('Level', ctypes.c_uint32), ('Data', Level1)]


off = lambda f: InfoEx.Data.offset + getattr(Level1, f).offset  # noqa: E731
assert (off('SessionFlags'), off('UserName'), off('DomainName'), off('LastInputTime'), off('CurrentTime')) == \
    (16, 86, 128, 192, 200), (off('SessionFlags'), off('UserName'), off('LastInputTime'), off('CurrentTime'))
assert ctypes.sizeof(InfoEx) >= 208
ok('WTSINFOEXW : decalages lus par l agent conformes a la structure Windows')

# ------------------------------------------------------------------ agent : inactivite transmise par l'icone (1.19.5)
D195 = tempfile.mkdtemp(prefix='rh-idle-')
os.makedirs(os.path.join(D195, 'control'))
old_dir, agent.CFG['dir'] = agent.CFG.get('dir'), D195
F195 = os.path.join(D195, 'control', 'idle-1.state')
assert agent.tray_idle(1) is None, 'icone jamais lancee'
for text, want in (('600', 10), ('\ufeff90', 1.5), ('abc', None), ('', None), ('1' * 40, None)):
    with open(F195, 'w', encoding='utf-8') as f:
        f.write(text)
    got = agent.tray_idle(1)
    assert got is None if want is None else abs(got - want) < 0.1, (text, got)
with open(F195, 'w') as f:
    f.write('600')
assert agent.tray_idle(2) is None, 'autre session'
os.utime(F195, (time.time() - 60, time.time() - 60))
assert agent.tray_idle(1) is None, 'icone fermee : fichier perime'
agent.CFG['dir'] = old_dir
ok('inactivite ecrite par l icone : lue si recente, inconnue sinon')

# ------------------------------------------------------------------ agent : evaluation et rendu
agent.on_ac = lambda: False
agent.user_active = lambda m: False
temp = {'v': 70}
agent.temperature = lambda: temp['v']
agent.STATE.update(policy={'ac_only': True}, hot=False)
why, state, only_hot = agent.check_conditions({'ac_only': True})
assert why == 'sur batterie' and state == {'ac': False} and not only_hot
why, _, only_hot = agent.check_conditions({'max_temp': 80})
assert why == '' and not only_hot
temp['v'] = 82
why, _, only_hot = agent.check_conditions({'max_temp': 80})
assert why.startswith('trop chaud') and only_hot
temp['v'] = 77
assert agent.check_conditions({'max_temp': 80})[0], 'hysteresis : reste bloque tant qu on n est pas 5 degres sous la limite'
temp['v'] = 74
assert agent.check_conditions({'max_temp': 80})[0] == ''
ok('evaluation : batterie, temperature avec hysteresis de 5 degres')

agent.STATE.update(waiting='sur batterie', only_hot=False, policy={'ac_only': True, 'interrupt': True})
assert agent.must_yield()
agent.STATE.update(policy={'ac_only': True, 'interrupt': False})
assert not agent.must_yield(), 'interruption desactivee : l encodage va a son terme'
agent.STATE.update(waiting='trop chaud (85 degres)', only_hot=True, policy={'max_temp': 80})
assert not agent.must_yield(), 'la temperature n interrompt pas'

# encodage rendu au hub pendant le telechargement
agent.CFG.update(dir=TMP, hub='http://hub', token='t', ffmpeg='ffmpeg')
calls = []
agent.call = lambda method, path, body=None, **k: calls.append((path, body)) or {}
agent.STATE.update(waiting='', only_hot=False, policy={'ac_only': True, 'interrupt': True})


def fake_download(job, dest, report):
    agent.STATE['waiting'] = 'sur batterie'          # le portable est debranche pendant le transfert
    if report(10, 'download', ''):
        raise RuntimeError('annule')


agent.download = fake_download
agent.process({'id': 7, 'path': 'S/a.mkv', 'size': 1, 'token': 'x'}, 'qsv')
fails = [b for p, b in calls if p.endswith('/fail')]
assert fails == [{'reason': 'sur batterie', 'final': False, 'requeue': True}], calls
ok('condition tombee en cours de route : fichier rendu au hub (requeue), sans tentative perdue')

# priorite basse
agent.STATE['policy'] = {'low_priority': True}
assert 'preexec_fn' in agent.popen_priority() or 'creationflags' in agent.popen_priority()
agent.STATE['policy'] = {}
assert agent.popen_priority() == {}
ok('ffmpeg en priorite basse sur demande')

agent.subprocess.run = real_run
print('TOUT EST OK')
