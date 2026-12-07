"""Hub 1.39.0 :
  - fichier a lien physique (torrent encore partage) : mis en attente, pas distribue, repris plus tard ;
  - nouvelles tentatives espacees (1 min, 5 min...) puis abandon ;
  - relecture Sonarr / Radarr apres un remplacement, regroupee par serie, nouvel essai si Sonarr ne repond pas ;
  - WhatsApp de fin de serie / film : groupe sur un quart d'heure, une seule fois par lot ;
  - agent en ligne reste en retard plus de 2 h : signale.

Lancer depuis le dossier du projet : python tests/test_ameliorations_139.py
"""
import http.server
import json
import os
import shutil
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix='rh-139-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import agents, arrguard, db, jobs, journal, notify, retry  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
os.makedirs(os.path.join(TMP, 'data'), exist_ok=True)
LOG = []
journal.info = journal.warn = lambda cat, msg, *a, **k: LOG.append(msg)
now = time.time()


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ liens physiques
os.makedirs(os.path.join(TMP, 'series', 'S'), exist_ok=True)
for i in range(2):
    p = os.path.join(TMP, 'series', 'S', '%d.mkv' % i)
    open(p, 'wb').write(b'x' * 100)
    st = os.stat(p)
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'S',?,?,'{\"duration\":10}','h264')",
           ('S/%d.mkv' % i, st.st_size, int(st.st_mtime)))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,'S',1,'queued',?,?,?)",
           ('S/%d.mkv' % i, now + i, st.st_size, int(st.st_mtime)))
os.makedirs(os.path.join(TMP, 'torrents'))
os.link(os.path.join(TMP, 'series', 'S', '0.mkv'), os.path.join(TMP, 'torrents', '0.mkv'))
assert jobs.hardlinked('S/0.mkv') and not jobs.hardlinked('S/1.mkv') and not jobs.hardlinked('S/absent.mkv')
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('pc','t',1,"
             "'[\"0\"]','{}',?,?)", (now, now))
H = db.one('SELECT * FROM hosts WHERE id=?', (hid,))
got = jobs.claim(H, '0')
assert got and got['path'] == 'S/1.mkv', got
r = db.one("SELECT status,hold_until,error FROM jobs WHERE path='S/0.mkv'")
assert r['status'] == 'queued' and r['hold_until'] > now + 3600 and 'torrent' in r['error'], dict(r)
assert jobs.held() == 1
db.run("UPDATE jobs SET status='done' WHERE path='S/1.mkv'")
assert jobs.claim(H, '0') is None, 'en attente : pas redistribue avant l echeance'
os.remove(os.path.join(TMP, 'torrents', '0.mkv'))          # torrent retire
db.run("UPDATE jobs SET hold_until=? WHERE path='S/0.mkv'", (now - 1,))
got = jobs.claim(H, '0')
assert got and got['path'] == 'S/0.mkv' and db.one("SELECT error FROM jobs WHERE path='S/0.mkv'")['error'] == ''
db.set_settings({'hardlink_wait': False})
ok('fichier a lien physique mis en attente du torrent, repris une fois le torrent retire')

# ------------------------------------------------------------------ nouvelles tentatives
calls = []


def flaky(x):
    calls.append(x)
    if len(calls) < 2:
        raise TimeoutError('timed out')


retry.later('test', 'appel', flaky, 'a', base=now)
assert retry.pending() == 1 and retry.run_due(now) == 0, 'pas avant 1 min'
assert retry.run_due(now + 61) == 0 and calls == ['a'] and retry.pending() == 1
assert retry.run_due(now + 61 + 299) == 0, 'deuxieme delai : 5 min'
assert retry.run_due(now + 61 + 301) == 1 and calls == ['a', 'a'] and retry.pending() == 0
assert not retry.later('test', 'appel', flaky, 'b', attempt=len(retry.DELAYS))
assert any('abandon' in m for m in LOG)
ok('nouvelles tentatives : 1 min puis 5 min..., reussite journalisee, abandon apres la derniere')

# ------------------------------------------------------------------ relecture Sonarr / Radarr
CMDS, FAIL = [], {'n': 1}


class H2(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def reply(self, obj):
        b = json.dumps(obj).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.path.startswith('/api/v3/series'):
            return self.reply([{'id': 7, 'title': 'Lost', 'path': '/tv/Lost'}])
        self.reply([{'id': 9, 'title': 'Heat', 'year': 1995, 'path': '/films/Heat (1995)'}])

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        if FAIL['n']:
            FAIL['n'] -= 1
            self.send_response(503)
            self.end_headers()
            return
        CMDS.append(body)
        self.reply({'id': 1})


srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H2)
threading.Thread(target=srv.serve_forever, daemon=True).start()
url = 'http://127.0.0.1:%d' % srv.server_port
db.set_settings({'sonarr': {'url': url, 'api_key': 'k'}, 'radarr': {'url': url, 'api_key': 'k'}})
arrguard.rescan('Lost')
arrguard.rescan('Lost')
arrguard.rescan('.films/Heat (1995)')
assert arrguard.flush_rescans() == 0, 'regroupe : attend RESCAN_DELAY_S'
t0 = time.time()
assert arrguard.flush_rescans(t0 + 61) == 1, 'Sonarr en panne pour la premiere'
assert CMDS in ([{'name': 'RescanMovie', 'movieId': 9}], [{'name': 'RescanSeries', 'seriesId': 7}]), CMDS
assert retry.pending() == 1
retry.run_due(time.time() + 61)
assert sorted(c['name'] for c in CMDS) == ['RescanMovie', 'RescanSeries'], CMDS
db.set_settings({'sonarr': {'rescan': False}})
arrguard.rescan('Lost')
assert arrguard.flush_rescans(time.time() + 61) == 0, 'reglage coupe'
ok('relecture Sonarr / Radarr regroupee par serie, nouvel essai si Sonarr ne repond pas, reglage respecte')

# ------------------------------------------------------------------ fin de serie
sent = []
db.set_settings({'notify': {'url': 'http://127.0.0.1:1'}})
db.run("INSERT INTO series_state(series,batch) VALUES('Lost',5)")
for i, (sz, out, v) in enumerate(((4e9, 1e9, 95.0), (4e9, 2e9, None))):
    db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'Lost',1,1,'{}','hevc')",
           ('Lost/%d.mkv' % i,))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,out_size,vmaf,finished) "
           "VALUES(?,'Lost',5,'done',?,?,?,?,?)", ('Lost/%d.mkv' % i, now, sz, out, v, now))
db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES('Lost/9.mkv','Lost',1,1,'{}','h264')")
db.run("INSERT INTO jobs(path,series,batch,status,created) VALUES('Lost/9.mkv','Lost',5,'queued',?)", (now,))
notify.finished_candidate('Lost')
assert notify.check_finished(time.time() + 60, lambda k, m: sent.append(m)) is None, 'groupe sur un quart d heure'
assert notify.check_finished(time.time() + 16 * 60, lambda k, m: sent.append(m)) is None and not sent, 'pas fini'
db.run("UPDATE jobs SET status='skipped' WHERE path='Lost/9.mkv'")
notify.finished_candidate('Lost')
notify.finished_candidate('Autre')
assert notify.check_finished(time.time() + 16 * 60, lambda k, m: sent.append(m))
assert len(sent) == 1 and 'Lost terminé : 5.0 Go gagnés' in sent[0] and 'VMAF moyen 95' in sent[0], sent
assert '2 fichier(s)' in sent[0] and '1 déjà compact' in sent[0], sent[0]
notify.finished_candidate('Lost')
assert notify.check_finished(time.time() + 16 * 60, lambda k, m: sent.append(m)) is None and len(sent) == 1, \
    'une seule fois par lot'
ok('fin de serie : message groupe, place gagnee et VMAF moyen, une seule fois par lot')

# ------------------------------------------------------------------ agent en retard
latest = agents.latest()
hid2 = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('jordan','u',1,"
              "'[]',?,?,?)", (json.dumps({'version': '1.0.0'}), time.time(), now))
db.run("UPDATE hosts SET info=? WHERE id=?", (json.dumps({'version': latest}), hid))
t = time.time()
assert agents.late_hosts(t) == [], 'vu en retard a l instant : pas encore'
assert agents.late_hosts(t + 3 * 3600) == [], 'hors ligne depuis : plus signale (et oublie)'
assert agents.late_hosts(t) == []
db.run('UPDATE hosts SET last_seen=?', (t + 7300,))
assert agents.late_hosts(t + 7300) == [('jordan', '1.0.0', latest)], agents.late_hosts(t + 7300)
ok('agent en ligne reste sur une ancienne version plus de 2 h : signale, pas un agent a jour')

shutil.rmtree(TMP, ignore_errors=True)
print('tests hub 1.39.0 : OK')
