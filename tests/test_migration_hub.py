"""Changement d'adresse du hub (hub 1.16.0 / agent 1.7.0) :
  - le hub renvoie son adresse publique dans la reponse au heartbeat ;
  - l'agent bascule sur cette adresse seulement si elle repond et reconnait son jeton, et met a jour config.json
    ainsi que run.ps1 / boot.ps1 (agents Windows) ;
  - adresse injoignable, jeton refuse ou adresse suspecte : l'agent garde l'ancienne (nouvel essai 10 min plus tard) ;
  - commande de secours agent.py set-hub.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_migration_hub.py
"""
import http.server
import json
import os
import subprocess
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-migr-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import db, main, security  # noqa: E402

LOGS = []
agent.log = LOGS.append
agent.host_info = lambda: {'version': agent.VERSION, 'gpus': []}


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ 1. le hub annonce son adresse publique
from fastapi.testclient import TestClient  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('pc',?,1,'[]','{}',?,?)",
       (security.sha('jeton'), time.time(), time.time()))
client = TestClient(main.app)
hb = lambda: client.post('/api/agent/heartbeat', json={'info': {'version': '1.7.0', 'gpus': []}},  # noqa: E731
                         headers={'Authorization': 'Bearer jeton', 'Content-Type': 'application/json'})
r = hb()
assert r.status_code == 200, r.text
assert r.json()['hub_url'] == main.config.PUBLIC_URL.rstrip('/'), r.json()
db.set_settings({'public_url': 'http://192.168.1.78:8095'})
assert hb().json()['hub_url'] == 'http://192.168.1.78:8095', hb().json()
ok('heartbeat : le hub renvoie son adresse publique')


# ------------------------------------------------------------------ 2. faux nouveau hub
class Hub(http.server.BaseHTTPRequestHandler):
    token = 'jeton'

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length') or 0))
        if self.path != '/api/agent/heartbeat':
            self.send_response(404); self.end_headers(); return
        if self.headers.get('Authorization') != 'Bearer ' + Hub.token:
            self.send_response(401); self.end_headers(); return
        body = json.dumps({'enabled': True, 'gpus_enabled': [], 'paused': False}).encode()
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Hub)
threading.Thread(target=srv.serve_forever, daemon=True).start()
NEW = 'http://127.0.0.1:%d' % srv.server_address[1]
OLD = 'http://10.0.0.5:8095'
D = os.path.join(TMP, 'agent')
os.makedirs(D)


def install():
    """Agent Windows installe avec l'ancienne adresse (memes lignes que les scripts du hub)."""
    with open(os.path.join(D, 'config.json'), 'w') as f:
        json.dump({'hub': OLD, 'token': 'jeton', 'name': 'pc', 'ffmpeg': 'ffmpeg'}, f)
    with open(os.path.join(D, 'run.ps1'), 'w') as f:
        f.write("$Hub = '%s'\n$Dir = 'C:\\ProgramData\\Reencodearr-agent'\n" % OLD)
    with open(os.path.join(D, 'boot.ps1'), 'w') as f:
        f.write("Invoke-RestMethod -UseBasicParsing -Uri '%s/enroll/abc/windows'\n" % OLD)
    agent.CFG.clear()
    agent.CFG.update(json.load(open(os.path.join(D, 'config.json'))), dir=D)
    agent._MIGRATE['t'] = 0.0


def files():
    return (json.load(open(os.path.join(D, 'config.json'))), open(os.path.join(D, 'run.ps1')).read(),
            open(os.path.join(D, 'boot.ps1')).read())


# ------------------------------------------------------------------ 3. bascule automatique
install()
assert agent.maybe_migrate(NEW + '/') is True
conf, run, boot = files()
assert conf['hub'] == NEW and conf['token'] == 'jeton' and agent.CFG['hub'] == NEW, conf
assert "$Hub = '%s'" % NEW in run and OLD not in run, run
assert "'%s/enroll/abc/windows'" % NEW in boot and OLD not in boot, boot
assert any(OLD in m and NEW in m for m in LOGS), LOGS
assert agent.maybe_migrate(NEW) is False, 'meme adresse : rien a faire'
ok('adresse annoncee qui repond : config.json, run.ps1 et boot.ps1 mis a jour')

install()
Hub.token = 'autre'
assert agent.maybe_migrate(NEW) is False
assert files()[0]['hub'] == OLD and agent.CFG['hub'] == OLD
assert any('jeton refuse' in m for m in LOGS), LOGS
Hub.token = 'jeton'
assert agent.maybe_migrate(NEW) is False, 'nouvel essai seulement 10 minutes plus tard'
agent._MIGRATE['t'] -= 601
assert agent.maybe_migrate(NEW) is True and files()[0]['hub'] == NEW
ok('jeton refuse (base non reprise) : ancienne adresse gardee, nouvel essai 10 minutes plus tard')

install()
assert agent.maybe_migrate('http://127.0.0.1:1') is False and files()[0]['hub'] == OLD
ok('adresse annoncee injoignable : ancienne adresse gardee')

for bad in ('', None, 'ftp://x', "http://x'; Remove-Item C:\\", 'http://a b', 'http://x/$(calc)'):
    install()
    assert agent.maybe_migrate(bad) is False and files()[0]['hub'] == OLD, bad
ok('adresse vide, suspecte ou non http : ignoree')

# ------------------------------------------------------------------ 4. heartbeat_loop : bascule puis appels suivants
install()
seen = []
agent.call = lambda method, path, body=None: (seen.append(agent.CFG['hub']), agent.STOP.set(),
                                              {'enabled': True, 'hub_url': NEW})[2]
agent.heartbeat_loop()
agent.STOP.clear()
assert seen == [OLD] and agent.CFG['hub'] == NEW, (seen, agent.CFG['hub'])
ok('boucle heartbeat : les appels suivants partent vers la nouvelle adresse')

# ------------------------------------------------------------------ 5. commande de secours set-hub
cli = [sys.executable, '-I', os.path.join(ROOT, 'agent', 'agent.py'), 'set-hub', '--dir', D]
install()
p = subprocess.run(cli + ['--hub', NEW], capture_output=True, text=True)
assert p.returncode == 0 and files()[0]['hub'] == NEW, p.stdout + p.stderr
install()
p = subprocess.run(cli + ['--hub', 'http://127.0.0.1:1'], capture_output=True, text=True)
assert p.returncode != 0 and '--no-check' in p.stderr and files()[0]['hub'] == OLD, p.stdout + p.stderr
p = subprocess.run(cli + ['--hub', 'http://127.0.0.1:1', '--no-check'], capture_output=True, text=True)
assert p.returncode == 0 and files()[0]['hub'] == 'http://127.0.0.1:1', p.stdout + p.stderr
p = subprocess.run(cli + ['--hub', 'http://x;calc', '--no-check'], capture_output=True, text=True)
assert p.returncode != 0 and 'invalide' in p.stderr, p.stdout + p.stderr
ok('agent.py set-hub : verifie l adresse, --no-check pour forcer, refuse une adresse suspecte')

srv.shutdown()
print('test_migration_hub : tout est ok')
