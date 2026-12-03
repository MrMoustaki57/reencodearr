"""Securite (hub 1.21.0 / agent 1.11.0) :
  - renouvellement du jeton d'un agent : remis au heartbeat, enregistre par l'agent, bascule a son premier usage,
    ancien jeton accepte encore 10 minutes puis refuse ;
  - sessions ouvertes (liste, fermeture des autres) et alerte de connexion depuis une nouvelle adresse.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_jetons_sessions.py
"""
import json
import os
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-jetons-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'), ADMIN_PASSWORD='motdepasse-123')
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from app import db, journal, main, security  # noqa: E402

agent.log = lambda msg: None


def ok(msg):
    print('  ok  :', msg)


db.init(os.path.join(TMP, 'data', 'hub.db'))
security.ensure_admin('admin', 'motdepasse-123')
now = time.time()
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('pc',?,1,'[]','{}',?,?)",
             (security.sha('ancien-jeton-0123456789'), now, now))
client = TestClient(main.app)


def beat(token):
    return client.post('/api/agent/heartbeat', json={'info': {'version': '1.11.0', 'gpus': []}},
                       headers={'Authorization': 'Bearer ' + token})


# ------------------------------------------------------------------ renouvellement du jeton
main.app.dependency_overrides[main.ui] = lambda: 'admin'
assert 'new_token' not in beat('ancien-jeton-0123456789').json()
assert client.post('/api/hosts/%d/rotate-token' % hid).status_code == 200
assert client.post('/api/hosts/999/rotate-token').status_code == 404
h = [x for x in client.get('/api/hosts').json()['hosts'] if x['id'] == hid][0]
assert h['token_pending'] and not h['token_rotated'], h
r = beat('ancien-jeton-0123456789').json()
new = r.get('new_token')
assert new and len(new) >= 20 and new != 'ancien-jeton-0123456789', r
assert beat('ancien-jeton-0123456789').json().get('new_token') == new, 'redonne tant que l agent ne s en sert pas'

# l'agent l'enregistre puis s'en sert
D = os.path.join(TMP, 'agent')
os.makedirs(D)
with open(os.path.join(D, 'config.json'), 'w') as f:
    json.dump({'hub': 'http://hub', 'token': 'ancien-jeton-0123456789', 'name': 'pc', 'ffmpeg': 'ffmpeg'}, f)
agent.CFG.update(json.load(open(os.path.join(D, 'config.json'))), dir=D)
assert agent.take_new_token(new) is True
assert json.load(open(os.path.join(D, 'config.json')))['token'] == new and agent.CFG['token'] == new
assert agent.take_new_token(new) is False and agent.take_new_token('court') is False and agent.take_new_token(None) is False
os.chmod(D, 0o500)                  # config.json impossible a reecrire : l'agent garde son jeton actuel
try:
    if os.geteuid() != 0:
        assert agent.take_new_token('x' * 40) is False and agent.CFG['token'] == new
finally:
    os.chmod(D, 0o700)
ok('agent : nouveau jeton enregistre dans config.json avant d etre utilise')

r = beat(new)
assert r.status_code == 200 and 'new_token' not in r.json(), r.text
h = db.one('SELECT * FROM hosts WHERE id=?', (hid,))
assert h['token_hash'] == security.sha(new) and h['token_next'] is None and h['token_rotated'], dict(h)
assert any('nouveau jeton' in l['message'] for l in journal.query(limit=50))
assert beat('ancien-jeton-0123456789').status_code == 200, 'ancien jeton encore accepte 10 min (requetes deja parties)'
db.run('UPDATE hosts SET token_prev_until=? WHERE id=?', (time.time() - 1, hid))
assert beat('ancien-jeton-0123456789').status_code == 401, 'ancien jeton refuse apres le delai'
assert beat(new).status_code == 200 and beat('n-importe-quoi-0123456789').status_code == 401
h = [x for x in client.get('/api/hosts').json()['hosts'] if x['id'] == hid][0]
assert not h['token_pending'] and h['token_rotated']
main.app.dependency_overrides.clear()
ok('hub : bascule au premier usage du nouveau jeton, ancien refuse apres 10 minutes')

# ------------------------------------------------------------------ sessions et nouvelle adresse
H = {'X-Requested-With': 'reencode', 'User-Agent': 'Mozilla/5.0 (Windows NT 10.0) Chrome/130.0'}


def login(c, ip):
    c.headers.update(H)
    return c.post('/api/login', json={'username': 'admin', 'password': 'motdepasse-123'},
                  headers={'X-Forwarded-For': ip})


a, b = TestClient(main.app), TestClient(main.app)
assert login(a, '1.1.1.1').status_code == 200 and login(b, '1.1.1.1').status_code == 200
ss = a.get('/api/sessions').json()['sessions']
assert len(ss) == 2 and sum(x['current'] for x in ss) == 1 and 'Chrome' in ss[0]['agent'], ss
assert all('token_hash' not in x and len(x['id']) == 12 for x in ss)
r = a.post('/api/sessions/close-others').json()
assert r['closed'] == 1 and b.get('/api/me').status_code == 401 and a.get('/api/me').status_code == 200
ok('sessions ouvertes : liste (navigateur, dates), fermeture des autres')

db.set_settings({'known_ips': []})
security.new_address('10.0.0.1')
assert security.new_address('10.0.0.1') is False and security.new_address('10.0.0.2') is True
assert db.get_settings()['known_ips'] == ['10.0.0.1', '10.0.0.2']
for i in range(60):
    security.new_address('10.1.0.%d' % i)
assert len(db.get_settings()['known_ips']) == 50
main.app.dependency_overrides[main.ui] = lambda: 'admin'
client.put('/api/settings', json={'known_ips': ['6.6.6.6']}, headers={'X-Requested-With': 'reencode'})
assert '6.6.6.6' not in db.get_settings()['known_ips'], 'liste reservee au hub'
main.app.dependency_overrides.clear()
ok('adresses connues : nouvelle adresse detectee, liste bornee, non modifiable par les parametres')

print('TOUT EST OK')
