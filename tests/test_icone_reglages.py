"""Pause et reglages depuis l'icone (hub 1.25.0 / agent 1.14.0) :
  - l'icone depose une demande JSON dans control\\ ; l'agent la lit (BOM accepte), l'efface et l'applique ;
  - pause locale : enregistree dans config.json, le fichier en cours est rendu, aucun nouveau fichier pris ;
  - reglages (inactivite, priorite basse) envoyes au hub par POST /api/agent/policy, valides et fusionnes ;
  - status.json porte la pause locale, les reglages et le dernier message pour la fenetre.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_icone_reglages.py
"""
import io
import json
import os
import sys
import tempfile
import time
import urllib.error

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-reglages-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, main, security  # noqa: E402

agent.log = lambda msg: None
AG = os.path.join(TMP, 'agent')
os.makedirs(os.path.join(AG, 'control'))
agent.CFG.update(dir=AG, hub='http://hub:8095', token='t')
with open(os.path.join(AG, 'config.json'), 'w') as f:
    json.dump({'hub': 'http://hub:8095', 'token': 't'}, f)


def ok(msg):
    print('  ok  :', msg)


def drop(name, data, bom=True):
    with open(os.path.join(AG, 'control', name), 'w', encoding='utf-8-sig' if bom else 'utf-8') as f:
        f.write(data if isinstance(data, str) else json.dumps(data))


def status():
    agent.write_status()
    with open(os.path.join(AG, 'status.json'), encoding='utf-8') as f:
        return json.load(f)


# ------------------------------------------------------------------ agent : pause locale
agent.STATE.update(enabled=True, paused=False, updating=False, waiting=None, only_hot=False,
                   policy={'idle_only': False, 'interrupt': False})
assert not agent.must_yield() and agent.waiting_reason() is None
drop('1.json', {'pause': True})
agent.read_requests()
assert agent.STATE['local_pause'] and os.listdir(os.path.join(AG, 'control')) == []
with open(os.path.join(AG, 'config.json')) as f:
    assert json.load(f)['local_pause'] is True
assert agent.must_yield(), 'pause locale : le fichier en cours est rendu, meme si les conditions ne le demandent pas'
assert agent.waiting_reason() == agent.LOCAL_PAUSE
s = status()
assert (s['state'], s['why'], s['local_pause']) == ('pause', agent.LOCAL_PAUSE, True), s
assert 'pause' in s['notice'].lower(), s['notice']
agent.STATE['enabled'] = False
assert status()['state'] == 'pause', 'la pause locale prime sur les autres etats'
agent.STATE['enabled'] = True
drop('2.json', {'pause': False}, bom=False)
agent.read_requests()
assert not agent.STATE['local_pause'] and status()['state'] == 'libre'
with open(os.path.join(AG, 'config.json')) as f:
    assert json.load(f)['local_pause'] is False
ok('pause et reprise depuis l icone : enregistrees, fichier rendu, etat et message dans status.json')

# demandes abimees, trop grosses ou d'un autre type : effacees sans effet
drop('3.json', '{abime')
drop('4.json', json.dumps({'pause': True, 'x': 'y' * 5000}))
drop('5.json', {'pause': 'oui'})
drop('6.json', '[1, 2]')
drop('note.txt', 'pas une demande')
agent.read_requests()
assert not agent.STATE['local_pause'] and os.listdir(os.path.join(AG, 'control')) == ['note.txt']
agent.read_requests()   # dossier absent ou vide : rien
ok('demandes abimees, trop grosses ou mal typees : effacees, sans effet')

# ------------------------------------------------------------------ agent : reglages envoyes au hub
calls = []


def fake_call(method, path, body=None, timeout=30, job=None):
    calls.append((method, path, body))
    return {'policy': dict(agent.STATE['policy'], **body)}


agent.call = fake_call
agent.check_conditions = lambda pol: (None, {}, False)
drop('7.json', {'policy': {'idle_only': True, 'idle_minutes': 25, 'low_priority': True, 'hours': '00:00-01:00'}})
agent.read_requests()
assert calls == [('POST', '/api/agent/policy', {'idle_only': True, 'idle_minutes': 25, 'low_priority': True})], calls
s = status()
assert s['policy'] == {'idle_only': True, 'idle_minutes': 25, 'low_priority': True, 'game_pause': True}, s['policy']
assert s['notice'] == 'Réglages enregistrés sur le hub.', s['notice']


def refused(method, path, body=None, timeout=30, job=None):
    raise urllib.error.HTTPError('http://hub/x', 400, 'Bad Request', {},
                                 io.BytesIO(json.dumps({'detail': 'inactivite : 1 a 240 minutes'}).encode()))


agent.call = refused
agent.apply_request({'policy': {'idle_minutes': 999}})
assert 'refusés' in status()['notice'] and '240' in status()['notice'], status()['notice']
agent.call = lambda *a, **k: (_ for _ in ()).throw(OSError('timed out'))
agent.apply_request({'policy': {'idle_minutes': 5}})
assert 'injoignable' in status()['notice'] and agent.STATE['policy']['idle_minutes'] == 25
ok('reglages : seuls inactivite et priorite partent au hub ; refus et hub injoignable affiches dans la fenetre')

# ------------------------------------------------------------------ hub : POST /api/agent/policy
db.init(os.path.join(TMP, 'data', 'hub.db'))
now = time.time()
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created,policy) "
             "VALUES('portable',?,1,'[\"qsv\"]',?,?,?,?)",
             (security.sha('jeton'), json.dumps({'version': '1.14.0'}), now, now,
              json.dumps({'ac_only': True, 'hours': '18:00-08:00'})))
client = TestClient(main.app)
H = {'Authorization': 'Bearer jeton'}
r = client.post('/api/agent/policy', json={'idle_only': True, 'idle_minutes': 20, 'low_priority': True,
                                           'ac_only': False}, headers=H)
assert r.status_code == 200, r.text
p = r.json()['policy']
assert p['idle_only'] and p['idle_minutes'] == 20 and p['low_priority'], p
assert p['ac_only'] and p['hours'] == '18:00-08:00', 'les autres conditions, reglees dans le hub, ne bougent pas'
assert json.loads(db.one('SELECT policy FROM hosts WHERE id=?', (hid,))['policy']) == p
for bad in ({'idle_minutes': 0}, {'idle_minutes': 1000}, {'hours': '00:00-01:00'}, {}):
    r = client.post('/api/agent/policy', json=bad, headers=H)
    assert r.status_code == 400, (bad, r.status_code, r.text)
assert client.post('/api/agent/policy', json={'idle_minutes': 5}).status_code in (401, 403)
assert client.post('/api/agent/policy', json={'idle_minutes': 5},
                   headers={'Authorization': 'Bearer autre'}).status_code in (401, 403)
assert json.loads(db.one('SELECT policy FROM hosts WHERE id=?', (hid,))['policy']) == p
ok('hub : reglages du PC fusionnes et valides, refus sans jeton ou hors limites, conditions du hub conservees')

print('tests pause et reglages depuis l icone : OK')
