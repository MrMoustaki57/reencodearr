"""PC reveille a la demande (hub 1.43.0) : le hub declare son besoin au service de reveil partage (POST /besoin,
renouvele toutes les 5 min, tenu pendant les envois), dit qu'il a fini (POST /fini, une fois), lit l'etat du PC
(GET /api/status) ; un PC en veille n'est pas « hors ligne », un PC qui ne se reveille pas est signale.

Lancer depuis le dossier du projet : python tests/test_reveil.py
"""
import http.server
import json
import os
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix='rh-reveil-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import agents, db, jobs, notify, wake  # noqa: E402

calls = []
SVC = {'etat': 'veille', 'down': False}
alerts = []


class Reveil(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, obj):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if SVC['down']:
            return self._send(500, {})
        self._send(200, {'pc': {'nom': 'gpu-veille', 'etat': SVC['etat']}, 'besoins': []})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if self.path == '/events':
            alerts.append(body)
            return self._send(200, {'accepted': True})
        if self.headers.get('Content-Type') != 'application/json':
            return self._send(415, {})
        calls.append((self.path, body))
        self._send(200, {'ok': True})


srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), Reveil)
threading.Thread(target=srv.serve_forever, daemon=True).start()
URL = 'http://127.0.0.1:%d' % srv.server_port
db.init(os.path.join(TMP, 'data', 'hub.db'))
now = time.time()
pol = dict(agents.POLICY_DEFAULT, wake=True)
gpu = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created,policy) "
             "VALUES('gpu-veille','a',1,'[\"0\"]',?,?,?,?)",
             (json.dumps({'gpus': [{'id': '0'}], 'nvenc': True}), now, now, json.dumps(pol)))
other = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) "
               "VALUES('PC-BUREAU','b',1,'[\"0\"]','{}',?,?)", (now, now))

assert agents.check_policy({'wake': 1})['wake'] is True and agents.check_policy({})['wake'] is False
assert wake.tick(now) is None and not calls, 'sans adresse : aucun appel'
db.set_settings({'wake': {'url': URL}})

# demarrage du hub, rien a faire : un /fini efface un besoin laisse par le hub precedent, puis plus rien
assert wake.tick(now) == 'fini' and calls == [('/fini', {'client': 'reencodearr'})], calls
assert wake.tick(now + 30) is None and len(calls) == 1
assert wake._STATE['etat'] == 'veille'
print('  ok  : demarrage sans travail : un seul /fini, client reencodearr, etat du PC lu')


def job(path, status='queued', host=None, size=1000):
    return db.run("INSERT INTO jobs(path,series,batch,status,host_id,created,src_size,src_mtime) "
                  "VALUES(?,'S',1,?,?,?,?,1)", (path, status, host, now, size))


j1 = job('S/1.mkv')
job('S/2.mkv')
assert wake.tick(now + 60) == 'besoin'
path, body = calls[-1]
assert path == '/besoin' and body['client'] == 'reencodearr' and body['duree'] == 900 and '2 vidéo' in body['raison'], body
assert wake.tick(now + 120) is None, 'pas de nouvel appel avant 5 min'
assert wake.tick(now + 60 + 301) == 'besoin', 'besoin renouvele toutes les 5 min'
print('  ok  : travail en file : /besoin tout de suite (duree 900 s), renouvele toutes les 5 min')

# PC en veille : pas d'alerte « hors ligne » ; PC allume mais muet depuis 30 min : alerte
db.set_settings({'notify': {'url': URL}})
notify._STATE['weekly'] = time.strftime('%G-%V')
db.run('UPDATE hosts SET last_seen=? WHERE id IN (?,?)', (time.time() - 3600, gpu, other))
sent = notify.check()
assert ('off-%d' % gpu) not in ' '.join(sent) and any(k.startswith('off-%d-' % other) for k in sent), sent
SVC['etat'] = 'allume'
wake.tick()
wake._STATE['woke'] = time.time() - wake.GRACE_S - 1      # allume depuis plus de 10 min
assert any(k.startswith('off-%d-' % gpu) for k in notify.check())
print('  ok  : PC en veille : pas d alerte hors ligne ; PC allume depuis 10 min et muet : alerte')

# reveil de verification (toutes les 2 h) : PC allume, agent pas encore revenu ; pas d'alerte pendant 10 min
# (cas reel du 10/12 23:49 : « hors ligne » puis « de nouveau en ligne » une minute plus tard)
notify._STATE['offline'].clear()
SVC['etat'] = 'veille'
wake.tick()
assert not [k for k in notify.check() if k.startswith('off-%d-' % gpu)]
SVC['etat'] = 'allume'
t0 = time.time()
wake.tick(t0)
assert wake.waking(t0) and wake.asleep(db.one('SELECT * FROM hosts WHERE id=?', (gpu,)), t0)
sent = notify.check()
assert not [k for k in sent if k.startswith(('off-%d-' % gpu, 'on-%d-' % gpu))], sent
db.run('UPDATE hosts SET last_seen=? WHERE id=?', (time.time(), gpu))
assert not [k for k in notify.check() if k.startswith('on-%d-' % gpu)], 'pas de « de nouveau en ligne » apres un reveil normal'
hv = wake.view(db.one('SELECT * FROM hosts WHERE id=?', (gpu,)))
assert hv['waking'] is True
# agent toujours muet 10 min apres le reveil : vraie panne
db.run('UPDATE hosts SET last_seen=? WHERE id=?', (time.time() - 3600, gpu))
wake._STATE['woke'] = time.time() - wake.GRACE_S - 1
assert any(k.startswith('off-%d-' % gpu) for k in notify.check())
saved = dict(wake._STATE)
wake.reset()
assert wake.asleep(db.one('SELECT * FROM hosts WHERE id=?', (gpu,))), 'hub redemarre, etat pas encore lu : on attend'
wake._STATE.update(saved)
print('  ok  : reveil de verification : pas d alerte pendant 10 min, ni « de nouveau en ligne » ; agent muet ensuite : alerte')

SVC['etat'] = 'echec'
wake.tick()
assert 'wake-%s' % time.strftime('%Y%m%d') in notify.check()
# meme cle toute la journee : le notifier deduplique, un seul message par jour
assert [k for k in notify.check() if k.startswith('wake-')] == ['wake-%s' % time.strftime('%Y%m%d')]
print('  ok  : PC qui ne se reveille pas : alerte, une fois par jour')

# file en pause, mais un envoi en cours sur le PC : le besoin reste (les transferts seuls n'empechent pas la veille)
db.set_settings({'paused': True})
db.run("UPDATE jobs SET status='uploading', host_id=? WHERE id=?", (gpu, j1))
n = len(calls)
t = time.time()
wake._STATE['sent'] = t - 400
assert wake.tick(t) == 'besoin' and '1 fichier(s) en cours' in calls[-1][1]['raison'] and len(calls) == n + 1
db.run("UPDATE jobs SET status='verifying' WHERE id=?", (j1,))
assert wake.tick(t + 1) == 'fini' and calls[-1] == ('/fini', {'client': 'reencodearr'})
assert wake.tick(t + 2) is None, '/fini une seule fois'
print('  ok  : envoi en cours garde le besoin meme file en pause ; fin de l envoi : /fini une fois')

# host decoche, plage horaire, taille maximale
db.set_settings({'paused': False})
assert wake.host_need(db.one('SELECT * FROM hosts WHERE id=?', (gpu,)))[0]
db.run('UPDATE hosts SET policy=? WHERE id=?', (json.dumps(dict(pol, max_source_gb=0.0000001)), gpu))
assert not wake.host_need(db.one('SELECT * FROM hosts WHERE id=?', (gpu,)))[0], 'fichiers trop gros pour lui'
lt = time.localtime()
if lt.tm_wday < 5:
    h0 = (lt.tm_hour + 2) % 24
    db.run('UPDATE hosts SET policy=? WHERE id=?', (json.dumps(dict(pol, hours='%02d:00-%02d:30' % (h0, h0))), gpu))
    assert not wake.host_need(db.one('SELECT * FROM hosts WHERE id=?', (gpu,)))[0], 'hors de sa plage horaire'
db.run('UPDATE hosts SET policy=?, enabled=0 WHERE id=?', (json.dumps(pol), gpu))
assert not wake.host_need(db.one('SELECT * FROM hosts WHERE id=?', (gpu,)))[0], 'host decoche'
db.run('UPDATE hosts SET enabled=1 WHERE id=?', (gpu,))
print('  ok  : pas de reveil pour un host decoche, hors plage horaire ou pour des fichiers trop gros')

# case « Reveiller ce PC quand il y a du travail » decochee : la file ne l'allume plus, un fichier en cours le garde allume
host = lambda: db.one('SELECT * FROM hosts WHERE id=?', (gpu,))  # noqa: E731
db.run('UPDATE hosts SET policy=? WHERE id=?', (json.dumps(dict(pol, wake_auto=False)), gpu))
assert not wake.host_need(host())[0] and wake.view(host())['auto'] is False and wake.is_wake_host(host())
j3 = job('S/3.mkv', 'encoding', gpu)
assert wake.host_need(host())[0], 'fichier en cours : le PC ne doit pas s endormir'
db.run('DELETE FROM jobs WHERE id=?', (j3,))
db.run('UPDATE hosts SET policy=? WHERE id=?', (json.dumps(pol), gpu))
assert wake.host_need(host())[0] and wake.view(host())['auto'] is True
print('  ok  : case de reveil decochee : pas de reveil pour la file, besoin tenu pour un fichier en cours')

# raison de l'attente ; mode « disques fragiles » hors horaires (cas du 29/12) puis dans les horaires
lt = time.localtime()
off = '%02d:00-%02d:00' % ((lt.tm_hour + 2) % 24, (lt.tm_hour + 4) % 24)
on = '%02d:00-%02d:00' % (lt.tm_hour, (lt.tm_hour + 2) % 24)
assert wake.idle_why(host()) == ''
db.set_settings({'fragile': {'enabled': True, 'max_mbs': 30, 'hours': off}})
assert not wake.host_need(host())[0] and 'disques fragiles' in wake.idle_why(host()), wake.idle_why(host())
db.set_settings({'fragile': {'enabled': True, 'max_mbs': 30, 'hours': on}})
assert wake.host_need(host())[0] and wake.idle_why(host()) == ''
db.set_settings({'fragile': {'enabled': False, 'max_mbs': 30, 'hours': off}, 'paused': True})
assert wake.idle_why(host()) == 'la file est en pause'
db.set_settings({'paused': False})
print('  ok  : raison de l attente : horaires des disques fragiles, pause ; reveil des l ouverture de la plage')

# service injoignable : rien ne casse, l'appel est refait au tour suivant
SVC.update(down=True, etat='veille')
db.set_settings({'wake': {'url': 'http://127.0.0.1:9'}})
wake.reset()
assert wake.tick() is None and 'injoignable' in wake._STATE['error'] and wake._STATE['need'] is None
db.set_settings({'wake': {'url': URL}})
SVC['down'] = False
assert wake.tick() == 'besoin' and wake._STATE['error'] == ''
print('  ok  : service injoignable : journal, nouvel essai au tour suivant')

from fastapi.testclient import TestClient  # noqa: E402
from app import main, security  # noqa: E402
c = TestClient(main.app)
security.ensure_admin('admin', 'motdepasse1')
H2 = {'x-requested-with': 'reencode'}
assert c.post('/api/login', json={'username': 'admin', 'password': 'motdepasse1'}, headers=H2).status_code == 200
assert c.put('/api/settings', json={'wake': {'url': 'pas une adresse'}}, headers=H2).status_code == 400
assert c.put('/api/settings', json={'wake': {'client': 'Mon Hub!'}}, headers=H2).status_code == 400
assert c.put('/api/settings', json={'wake': {'url': URL + '/', 'client': 'reencodearr'}}, headers=H2).status_code == 200
assert db.get_settings()['wake'] == {'url': URL, 'client': 'reencodearr'}
r = c.patch('/api/hosts/%d' % other, json={'policy': {'wake': True}}, headers=H2)
assert r.status_code == 200 and agents.policy(db.one('SELECT * FROM hosts WHERE id=?', (other,)))['wake'] is True
r = c.patch('/api/hosts/%d' % gpu, json={'wake_auto': False}, headers=H2)
p2 = agents.policy(db.one('SELECT * FROM hosts WHERE id=?', (gpu,)))
assert r.status_code == 200 and p2 == dict(pol, wake_auto=False), p2
assert c.patch('/api/hosts/%d' % gpu, json={'wake_auto': 'non'}, headers=H2).status_code == 400
assert c.patch('/api/hosts/%d' % gpu, json={'wake_auto': True}, headers=H2).status_code == 200
hv = {h['name']: h for h in c.get('/api/hosts', headers=H2).json()['hosts']}
assert hv['gpu-veille']['wake']['configured'] and hv['gpu-veille']['wake']['etat'] == 'veille'
assert 'wake' in json.dumps(c.get('/api/settings/export?sections=network', headers=H2).json())
print('  ok  : reglages (adresse, nom) valides, case du host, etat dans l onglet Hosts, export')
srv.shutdown()
print('tests reveil : OK')
