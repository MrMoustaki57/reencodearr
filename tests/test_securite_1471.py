"""Hub 1.47.1 / agent 1.18.4 : corps bornes sans connexion, nombres demesures, jetons apres reinstallation, resultat qui
n'est pas un MKV, droits de la base et de ses copies, cles masquees dans le journal des acces.

Lancer depuis le dossier du projet : python tests/test_securite_1471.py
"""
import logging
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-secu3-')
os.makedirs(os.path.join(TMP, 'series', 'S'))
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'), ADMIN_PASSWORD='testpass-123')
sys.path.insert(0, ROOT)
from fastapi.testclient import TestClient  # noqa: E402

from app import db, jobs, main  # noqa: E402

H = {'X-Requested-With': 'reencode'}


def ok(msg):
    print('  ok  :', msg)


def run(c):
    # 1. aucun corps lu sans borne
    big = b' ' * (main.MAX_JSON + 10)
    src = open(os.path.join(ROOT, 'app', 'main.py'), encoding='utf-8').read()
    assert not re.search(r'def \w+\([^)]*body: ', src), 'un corps declare en parametre est lu en entier avant la session'
    r = c.put('/api/groups/mode', content=big, headers=H)
    assert r.status_code == 401, r.status_code
    c.post('/api/login', json={'username': 'admin', 'password': 'testpass-123'}, headers=H)
    r = c.put('/api/groups/mode', content=big, headers=H)
    assert r.status_code == 413, r.status_code
    ok('corps borne sur toutes les routes')

    # 2. nombres demesures : 400, jamais 500
    n = '9' * 25
    for m, p in (('GET', '/api/logs?before=' + n), ('GET', '/api/v1/items/sonarr/' + n), ('POST', '/api/jobs/%s/cancel' % n)):
        assert c.request(m, p, headers=H).status_code == 400, p
    r = c.put('/api/settings', content=b'{"lease_s": Infinity}', headers=H)
    assert r.status_code == 400, r.status_code
    ok('nombres demesures refuses proprement')

    # 3. commande reutilisable : la reinstallation annule aussi le jeton en attente et l'ancien
    code = re.search(r'/enroll/([^\s\'"]+)', c.post('/api/hosts/enroll', json={'reusable': True}, headers=H).json()['command']).group(1)
    reg = lambda: c.post('/api/agent/register', json={'code': code, 'name': 'vm'}).json()  # noqa: E731
    beat = lambda t: c.post('/api/agent/heartbeat', json={'info': {}}, headers={'Authorization': 'Bearer ' + t})  # noqa: E731
    a = reg()
    c.post('/api/hosts/%d/rotate-token' % a['host_id'], headers=H)
    waiting = beat(a['token']).json()['new_token']
    b = reg()
    assert b['host_id'] == a['host_id']
    assert beat(a['token']).status_code == 401 and beat(waiting).status_code == 401
    assert beat(b['token']).status_code == 200
    ok('un seul jeton valable apres une reinstallation')

    # 4. resultat qui n'est pas un MKV : refuse avant ffprobe, original intact
    src = os.path.join(TMP, 'series', 'S', 'a.mkv')
    with open(src, 'wb') as f:
        f.write(b'x' * 1000)
    st = os.stat(src)
    jid = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES('S/a.mkv','S',1,'verifying',1,?,?)",
                 (st.st_size, int(st.st_mtime)))
    with open(jobs.staging_path(jid), 'w') as f:
        f.write("ffconcat version 1.0\nfile 'b.mkv'\n")
    called = []
    real, jobs.library.ffprobe = jobs.library.ffprobe, lambda p: called.append(p)
    jobs.finalize(jid)
    jobs.library.ffprobe = real
    j = db.one('SELECT * FROM jobs WHERE id=?', (jid,))
    assert j['status'] == 'failed' and 'Matroska' in j['error'] and not called, dict(j)
    assert os.path.getsize(src) == 1000
    ok('resultat qui n est pas un MKV refuse, original garde')

    # 5. droits
    if os.name != 'nt':
        dest = jobs.backup_db() or os.path.join(TMP, 'data', 'backups', jobs._backups(os.path.join(TMP, 'data', 'backups'))[-1])
        for p in (os.path.join(TMP, 'data', 'hub.db'), dest):
            assert stat.S_IMODE(os.stat(p).st_mode) == 0o600, p
        d = os.path.join(TMP, 'agent')
        subprocess.run([sys.executable, '-c', "import sys; sys.path.insert(0,'agent'); import agent; import os; os.makedirs(%r);"
                        "agent.write_private(os.path.join(%r,'config.json'),'{}')" % (d, d)], cwd=ROOT, check=True)
        assert stat.S_IMODE(os.stat(os.path.join(d, 'config.json')).st_mode) == 0o600
        ok('base, sauvegarde et configuration de l agent lisibles par leur seul compte')

    # 6. journal des acces
    rec = logging.LogRecord('uvicorn.access', 20, '', 0, '%s - "%s %s HTTP/%s" %d',
                            ('1.2.3.4', 'GET', '/api/v1/status?apikey=abcdef&x=1', '1.1', 200), None)
    assert main._HideCodes().filter(rec) and rec.getMessage() == '1.2.3.4 - "GET /api/v1/status?apikey=***&x=1 HTTP/1.1" 200'
    rec.args = ('1.2.3.4', 'GET', '/enroll/secret/windows', '1.1', 200)
    main._HideCodes().filter(rec)
    assert '/enroll/***/windows' in rec.getMessage(), rec.getMessage()
    ok('cles et codes masques dans le journal des acces')


try:
    with TestClient(main.app) as client:
        run(client)
    print('OK')
finally:
    shutil.rmtree(TMP, ignore_errors=True)
