"""Hub 1.49.1 : demandes mal formees refusees proprement, un seul envoi de resultat a la fois par job ; agent 1.18.6 :
le dossier control n'est lu que s'il est bien dans le dossier de l'agent.

Lancer depuis le dossier du projet : python tests/test_durcissement_1491.py
"""
import asyncio
import json
import os
import shutil
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-1491-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 's'), MOVIES_DIR=os.path.join(TMP, 'm'))
for d in ('data', 's', 'm'):
    os.makedirs(os.path.join(TMP, d))
sys.path[:0] = [ROOT, os.path.join(ROOT, 'agent')]
from fastapi import HTTPException  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import agent as ag  # noqa: E402
from app import damaged, jobs, main, publicapi  # noqa: E402


def ok(msg):
    print('  ok  :', msg)


class Req:
    """Requete dont le corps arrive au rythme voulu par le test."""

    def __init__(self, headers, chunks):
        self.headers, self.chunks = headers, chunks

    async def stream(self):
        for c in self.chunks:
            if isinstance(c, asyncio.Event):
                await c.wait()
            else:
                yield c


async def uploads(chunked):
    """Un ancien envoi reste ouvert ; un nouveau le remplace et aboutit."""
    accepted, gate = [], asyncio.Event()

    def accept(job_id, host_id, token, part):
        with open(part, 'rb') as f:
            accepted.append(f.read())
        os.replace(part, jobs.staging_path(job_id))
        return True
    main._own_job = lambda job_id, host, request: {'id': job_id, 'src_size': 100}
    main.jobs.accept_upload = accept
    h = {'x-upload-offset': '0', 'x-upload-total': '6', 'x-job-token': 't'} if chunked else {}
    old = asyncio.create_task(main.agent_result(7, Req(h, [b'old', gate, b'OLD']), {'id': 1, 'name': 'h'}))
    await asyncio.sleep(0.05)
    res = await main.agent_result(7, Req(h, [b'new', b'NEW']), {'id': 1, 'name': 'h'})
    assert res['status'] == 'verifying' and accepted == [b'newNEW'], (res, accepted)
    gate.set()
    try:
        await old
        raise AssertionError('ancien envoi accepte')
    except HTTPException as e:
        assert e.status_code == 400
    with open(jobs.staging_path(7), 'rb') as f:
        assert f.read() == b'newNEW', 'fichier recu modifie apres coup'
    assert len(accepted) == 1 and not main._UPLOADS
    assert [n for n in os.listdir(main.config.STAGING_DIR) if n.startswith('7.') and n != '7.mkv'] == []


def run(c):
    ui = {'X-Requested-With': 'reencode'}
    for path in ('/api/login', '/api/setup/admin', '/api/agent/register'):
        for body in (b'[' * 900000, b'{"a":' * 90000, b'{"username":"\\ud800","password":"\\udfffaaaaaaaa","code":"\\ud800"}'):
            r = c.post(path, content=body, headers=ui)
            assert r.status_code == 400, (path, body[:20], r.status_code)
    # un vrai caractere ecrit en deux moities reste accepte
    r = c.post('/api/agent/register', content=json.dumps({'code': '\U0001f600'}), headers=ui)
    assert r.status_code == 403, r.status_code
    ok('corps mal formes : 400')
    publicapi.ensure_key()
    key = {'X-Api-Key': publicapi.read_key()}
    for v in ('0001-01-01', '9999-12-31T23:59:59-23:00', 'x'):
        assert c.get('/api/v1/items', params={'since': v}, headers=key).status_code in (200, 400), v
    ok('dates hors calendrier : jamais d erreur 500')
    assert damaged._defect('environ 12 % du contenu manque')[2] == 0.12
    assert damaged._defect('environ ' + '9' * 280 + ' % du contenu manque')[0] == 'damaged'

    os.makedirs(main.config.STAGING_DIR, exist_ok=True)
    for chunked in (False, True):
        asyncio.run(uploads(chunked))
        os.remove(jobs.staging_path(7))
    ok('deux envois du meme job : seul le plus recent compte')

    d, other = os.path.join(TMP, 'agent'), os.path.join(TMP, 'ailleurs')
    os.makedirs(d)
    os.makedirs(other)
    ag.CFG['dir'] = d
    ag.apply_request = SEEN.append
    victim = os.path.join(other, 'precieux.json')
    with open(victim, 'w') as f:
        f.write('{"pause": true}')
    if os.name != 'nt':
        os.symlink(other, os.path.join(d, 'control'))
        ag.read_requests()
        assert os.path.exists(victim) and not SEEN
        os.remove(os.path.join(d, 'control'))
        os.makedirs(os.path.join(d, 'control'))
        os.symlink(victim, os.path.join(d, 'control', 'a.json'))
        ag.read_requests()
        assert os.path.exists(victim) and SEEN == [None] and not os.listdir(os.path.join(d, 'control'))
        SEEN.clear()
    os.makedirs(os.path.join(d, 'control'), exist_ok=True)
    for n, t in (('b.json', '{"pause": false}'), ('c.json', '[' * 4000)):
        with open(os.path.join(d, 'control', n), 'w') as f:
            f.write(t)
    ag.read_requests()
    assert SEEN == [{'pause': False}, None] and not os.listdir(os.path.join(d, 'control')), SEEN
    ok('demandes de l icone : liens ignores')


SEEN = []




try:
    with TestClient(main.app) as client:
        run(client)
    print('OK')
finally:
    shutil.rmtree(TMP, ignore_errors=True)
