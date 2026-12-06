"""Alertes WhatsApp via le notifier de Niaflyx (hub 1.28.0) : host hors ligne puis revenu, GPU NVIDIA en panne
(pas pour un PC sans carte NVIDIA), pic d'echecs, dossier de transit, cle de deduplication par evenement, rien sans
adresse reglee, message de test depuis les Parametres.

Lancer depuis le dossier du projet : python tests/test_alertes.py
"""
import http.server
import json
import os
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix='rh-alertes-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import db, jobs, notify  # noqa: E402

got = []


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_POST(self):
        got.append((self.path, json.loads(self.rfile.read(int(self.headers['Content-Length'])))))
        body = b'{"accepted": true}'
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)


srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
db.init(os.path.join(TMP, 'data', 'hub.db'))
notify._STATE['weekly'] = time.strftime('%G-%V')   # le bilan du dimanche soir ne doit pas se meler au test
now = time.time()
jordan = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('PC-JORDAN','a',1,"
                "'[\"0\"]',?,?,?)", (json.dumps({'gpus': [{'id': 'cpu'}], 'nvenc': False,
                                                  'nvenc_error': 'carte NVIDIA GeForce RTX 5070 presente mais nvidia-smi ne repond pas'}),
                                      now, now))
cpu = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('vieux-pc','b',1,"
             "'[]',?,?,?)", (json.dumps({'gpus': [{'id': 'cpu'}], 'nvenc': False, 'nvenc_error': 'ffmpeg sans encodeur hevc_nvenc'}),
                             now, now))


def wait(n):
    deadline = time.time() + 5
    while len(got) < n and time.time() < deadline:
        time.sleep(0.05)
    time.sleep(0.1)


assert notify.check() == [], 'sans adresse : aucune alerte'
db.set_settings({'notify': {'url': 'http://127.0.0.1:%d' % srv.server_port, 'recipient': 'admin'}})
sent = notify.check()
assert sent == ['gpu-%d-%s' % (jordan, time.strftime('%Y%m%d'))], sent
wait(1)
path, body = got[0]
assert path == '/events' and body['category'] == 'reencodearr' and body['recipient'] == 'admin'
assert body['key'].startswith('reencodearr-gpu-') and 'PC-JORDAN' in body['message'] and '*REENCODEARR · GPU*' in body['message']
print('  ok  : GPU NVIDIA en panne signale (pas le PC sans carte NVIDIA), style maison, cle datee')

got.clear()
db.run('UPDATE hosts SET last_seen=?, info=? WHERE id=?', (now - 3600, json.dumps({'gpus': []}), jordan))
sent = notify.check()
assert sent == ['off-%d-%d' % (jordan, now - 3600)], sent
assert notify.check() == [], 'une seule alerte par absence'
db.run('UPDATE hosts SET last_seen=? WHERE id=?', (time.time(), jordan))
assert notify.check() == ['on-%d-%d' % (jordan, now - 3600)]
wait(2)
assert 'hors ligne' in got[0][1]['message'] and 'de nouveau en ligne' in got[1][1]['message']
print('  ok  : host hors ligne depuis 30 min puis revenu : une alerte chacun')

got.clear()
for i in range(10):
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,finished,error) "
           "VALUES(?,'S',1,'failed',?,1,1,?,'langues audio differentes')", ('S/%d.mkv' % i, now, time.time()))
sent = notify.check()
assert sent == ['fail-%d' % (time.time() // 3600)] and notify.check() == sent, sent
wait(1)
assert '10 échecs' in got[0][1]['message'] and 'langues audio' in got[0][1]['message']
print('  ok  : pic d echecs (10 dans l heure) avec la cause principale')
db.run("DELETE FROM jobs")

got.clear()
jobs.STAGING.update(ok=False, why='dossier absent')
s1 = notify.check()
jobs.STAGING.update(ok=True, why='')
s2 = notify.check()
assert len(s1) == 1 and s1[0].startswith('staging-') and len(s2) == 1 and s2[0].startswith('staging-ok-'), (s1, s2)
print('  ok  : dossier de transit indisponible puis revenu')

from fastapi.testclient import TestClient  # noqa: E402
from app import main, security  # noqa: E402
c = TestClient(main.app)
security.ensure_admin('admin', 'motdepasse1')
r = c.post('/api/login', json={'username': 'admin', 'password': 'motdepasse1'}, headers={'x-requested-with': 'reencode'})
assert r.status_code == 200, r.text
H2 = {'x-requested-with': 'reencode'}
got.clear()
r = c.post('/api/settings/notify-test', headers=H2)
assert r.status_code == 200, r.text
assert got and 'Alertes Reencodearr actives' in got[0][1]['message']
r = c.put('/api/settings', json={'notify': {'url': 'pas une adresse'}}, headers=H2)
assert r.status_code == 400
print('  ok  : message de test depuis les Parametres, adresse invalide refusee')
srv.shutdown()
print('tests alertes : OK')
