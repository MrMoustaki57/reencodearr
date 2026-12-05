"""Mise a jour automatique des agents (hub 1.30.0) : un agent en retard ne recoit plus de nouveau fichier, finit ceux
en cours, puis le hub lui demande de se mettre a jour ; reglage par host (active par defaut) ; pas de nouvelle
tentative automatique apres un echec.

Lancer depuis le dossier du projet : python tests/test_maj_auto.py
"""
import json
import os
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix='rh-majauto-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi.testclient import TestClient  # noqa: E402

from app import agents, db, main, security  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
now = time.time()
latest = agents.latest()
hid = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created,policy) "
             "VALUES('pc',?,1,'[\"0\"]','{}',?,?,'{}')", (security.sha('jeton'), now, now))
db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES('S/a.mkv','S',1,1,'{}','h264')")
jid = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,host_id,gpu) "
             "VALUES('S/a.mkv','S',1,'encoding',?,1,1,?,'0')", (now, hid))
c = TestClient(main.app)
H = {'Authorization': 'Bearer jeton'}
old = {'version': '1.0.0', 'self_update': True, 'gpus': [{'id': '0', 'name': 'x'}]}


def beat(info=old):
    r = c.post('/api/agent/heartbeat', json={'info': info}, headers=H)
    assert r.status_code == 200, r.text
    return r.json()


assert beat()['update'] is False, 'fichier en cours : pas encore'
assert c.post('/api/agent/claim', json={'gpu': '0'}, headers=H).json()['job'] is None, 'plus de nouveau fichier'
db.run("UPDATE jobs SET status='done' WHERE id=?", (jid,))
assert beat()['update'] is True, 'plus rien en cours : mise a jour'
st = json.loads(db.one('SELECT agent_update FROM hosts WHERE id=?', (hid,))['agent_update'])
assert st['to'] == latest and st['from'] == '1.0.0'
assert any('mise a jour automatique' in r['message'] for r in db.q("SELECT message FROM logs WHERE source='agent'"))
new = dict(old, version=latest)
assert beat(new)['update'] is False and db.one('SELECT agent_update FROM hosts WHERE id=?', (hid,))['agent_update'] is None
print('  ok  : agent en retard : finit ses fichiers, puis mise a jour automatique')

db.run("UPDATE hosts SET policy=? WHERE id=?", (json.dumps({'auto_update': False}), hid))
assert beat()['update'] is False and c.post('/api/agent/claim', json={'gpu': '0'}, headers=H).status_code == 200
print('  ok  : mise a jour automatique desactivee pour ce host : rien ne change')

db.run("UPDATE hosts SET policy='{}', agent_update=? WHERE id=?",
       (json.dumps({'ts': now - 9999, 'from': '1.0.0', 'to': latest, 'error': 'echec'}), hid))
assert beat()['update'] is False, 'echec : pas de nouvelle tentative automatique'
print('  ok  : apres un echec, pas de nouvelle tentative automatique')
print('tests mise a jour automatique : OK')
