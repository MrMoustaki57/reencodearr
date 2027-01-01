"""Hub 1.52.0 : titres signales en reparation (blocage, langues exigees, fiche d'un fichier) et pistes de l'original.

Lancer depuis le dossier du projet : python tests/test_signalements_1520.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix='rh-1520-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'), MOVIES_DIR=os.path.join(TMP, 'films'))
for d in ('data', 'series', 'films'):
    os.makedirs(os.path.join(TMP, d))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from fastapi.testclient import TestClient  # noqa: E402

from app import damaged, db, disks, holds, jobs, journal, library, main, publicapi, security  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
journal.info = journal.warn = journal.error = lambda *a, **k: None
publicapi.ensure_key()
R, W = {'X-Api-Key': publicapi.read_key()}, {'X-Api-Key': publicapi.write_key()}
c = TestClient(main.app)
REAL_PROBE = library.ffprobe
PROBES, IDS = {}, {}        # nom -> (codec, audio, sous-titres) ; (source, id) -> chemin


def fake_probe(p):
    codec, audio, subs = PROBES.get(os.path.basename(p), ('h264', ['fre'], []))
    tag = lambda x: {'tags': {'language': x}} if x else {}
    return {'streams': [{'codec_type': 'video', 'codec_name': codec}] + [dict(codec_type='audio', codec_name='aac', **tag(x)) for x in audio]
            + [dict(codec_type='subtitle', codec_name='subrip', **tag(x)) for x in subs], 'format': {'duration': 1500}}


def resolve(source, i):
    if (source, i) not in IDS:
        raise publicapi.RequestError(404, 'inconnu')
    return IDS[source, i]


library.ffprobe, publicapi.resolve = fake_probe, resolve


def ok(msg):
    print('  ok  :', msg)


def make(rel, n=100):
    path = library.abs_path(rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, 'wb') as f:
        f.write(os.urandom(4096 * n))


def sync():
    library.refresh()
    while library.probe_pending():
        pass


def post(path, body=None, key=W):
    return c.post('/api/v1/holds' + path, headers=key, json=body or {})


def queued(path):
    return db.one("SELECT id FROM jobs WHERE path=? AND status='queued'", (path,))


E1, E2 = 'Anime/Season 1/Anime.S01E01.mkv', 'Anime/Season 1/Anime.S01E02.mkv'
PROBES['Anime.S01E01.mkv'] = ('h264', ['jpn', None], ['eng'])
make(E1), make(E2)
sync()
IDS.update({('sonarr', 501): E1, ('sonarr', 502): E2})
WANT = [{'audio': ['ja', 'fra']}, {'audio': ['jpn'], 'subtitles': ['fr']}]

# ------------------------------------------------------------------ fiche
assert c.get('/api/v1/files/sonarr/501').status_code == 401
assert c.get('/api/v1/files/plex/501', headers=R).status_code == 400
assert c.get('/api/v1/files/sonarr/9', headers=R).status_code == 404
f = c.get('/api/v1/files/sonarr/501', headers=R).json()
assert (f['codec'], f['audioLanguages'], f['subtitleLanguages'], f['unlabelledAudio']) == ('h264', ['jpn'], ['eng'], 1), f
assert f['reencoded'] is f['hold'] is f['damaged'] is f['job'] is None and not f['seeding'] and not f['holesChecked']
assert [t['type'] for t in f['tracks']] == ['video', 'audio', 'audio', 'subtitle'] and f['tracks'][2]['language'] == 'und'
os.link(library.abs_path(E1), os.path.join(TMP, 'torrent.mkv'))
assert c.get('/api/v1/files/sonarr/501', headers=R).json()['seeding']
os.remove(os.path.join(TMP, 'torrent.mkv'))
disks.POOL['busy'] = 'RESILVER'
f = c.get('/api/v1/files/sonarr/501', headers=R).json()
assert f['tracks'] is None and f['audioLanguages'] == ['jpn'], 'disque occupe : derniere analyse'
disks.POOL['busy'] = None
ok('fiche : fichier jamais reencode, pistes sans etiquette, partage en cours, disque occupe')

# ------------------------------------------------------------------ blocage
assert jobs.enqueue(['Anime'])['enqueued'] == 2
assert post('', {'source': 'sonarr', 'arrId': 501}, R).status_code == 403
for bad in ({'source': 'x', 'arrId': 501}, {'source': 'sonarr', 'arrId': True}, {'source': 'sonarr', 'arrId': '501'},
            *({'source': 'sonarr', 'arrId': 501, **x} for x in (
                {'accept': 'fre'}, {'accept': [{}]}, {'accept': ['fre']}, {'accept': [{'audio': ['francais']}]}, {'accept': [{'audio': ['und']}]},
                {'accept': [{'audio': [1]}]}, {'accept': WANT, 'requiredAudio': ['fre']}, {'requiredAudio': 'fre'}, {'reason': 'x' * 400}))):
    assert post('', bad).status_code == 400, bad
assert post('', {'source': 'sonarr', 'arrId': 9}).status_code == 404
assert queued(E1), 'demande refusee : la file ne change pas'
db.run("UPDATE jobs SET status='encoding' WHERE path=?", (E1,))
assert post('', {'source': 'sonarr', 'arrId': 501}).status_code == 409 and not holds.listing('all')
db.run("UPDATE jobs SET status='queued' WHERE path=?", (E1,))
r = post('', {'source': 'sonarr', 'arrId': 501, 'reason': 'francais absent', 'reportId': 42, 'accept': WANT})
H = r.json()['id']
assert r.status_code == 201 and r.json()['accept'] == [{'audio': ['jpn', 'fre'], 'subtitles': []}, {'audio': ['jpn'], 'subtitles': ['fre']}]
assert r.json()['reportId'] == '42' and r.json()['audioLanguagesBefore'] == ['jpn'] and r.json()['maxUntil'] > r.json()['holdUntil']
assert post('', {'source': 'sonarr', 'arrId': 501}).status_code == 200 and len(holds.listing()) == 1, 'un seul blocage par fichier'
assert not queued(E1) and queued(E2) and jobs.enqueue(['Anime'])['held'] == 1
assert jobs.enqueue_file(E1) == (None, holds.MSG)
assert c.get('/api/v1/files/sonarr/501', headers=R).json()['hold']['id'] == H
ok('blocage : fichier sain retire de la file, doublon et valeurs invalides refuses, rien pendant un encodage')

# ------------------------------------------------------------------ remplacant
N1, N2 = 'Anime/Season 1/Anime.S01E01.v2.mkv', 'Anime/Season 1/Anime.S01E01.v3.mkv'
assert post('/%d/replaced' % H).status_code == 202 and holds.check_once() == 1
assert holds.view(H)['lastCheck']['result'] == 'missing' and holds.view(H)['status'] == 'active'
PROBES['Anime.S01E01.v2.mkv'] = ('hevc', ['fre', None], ['fre'])
make(N1)
IDS['sonarr', 601] = N1
assert post('/%d/replaced' % H, {'arrId': 601}).status_code == 202
assert jobs.enqueue_file(E1)[1] == holds.MSG, 'toujours bloque pendant le controle'
holds.check_once()
v = holds.view(H)
assert (v['status'], v['lastCheck']['result'], v['refusals']) == ('active', 'missing_language', 1), v
assert 'audio jpn' in v['lastCheck']['detail'] and 'sans langue indiquee' in v['lastCheck']['detail']
assert v['lastCheck']['path'].endswith('v2.mkv') and os.path.exists(library.abs_path(N1)), 'le hub ne retire rien'
make(N1, 3)
with open(library.abs_path(N1), 'wb') as fh:
    fh.truncate(4096 * 1000)
post('/%d/replaced' % H, {'arrId': 601})
holds.check_once()
assert holds.view(H)['lastCheck']['result'] == 'damaged' and holds.view(H)['refusals'] == 2, holds.view(H)
os.remove(library.abs_path(N1)), os.remove(library.abs_path(E1))
PROBES['Anime.S01E01.v3.mkv'] = ('h264', ['jpn'], ['fra'])
make(N2)
library.refresh()
assert jobs.enqueue_file(N2)[0] is None
post('/%d/replaced' % H)
holds.check_once()
v = holds.view(H)
assert (v['status'], v['lastCheck']['result'], v['holdUntil']) == ('healthy', 'healthy', None), v
assert queued(N2), 'il etait en file avant la reparation : le remplacant y retourne'
for p in ('replaced', 'renew', 'release'):
    assert post('/%d/%s' % (H, p)).status_code == 409
    assert post('/999/' + p).status_code == 404
ok('remplacant : introuvable, langue absente, troue, puis accepte par la seconde combinaison')

# ------------------------------------------------------------------ duree, liberation
h2 = post('', {'source': 'sonarr', 'arrId': 502, 'requiredAudio': ['fre'], 'requiredSubtitles': ['fre']}).json()['id']
assert holds.view(h2)['accept'] == [{'audio': ['fre'], 'subtitles': ['fre']}]
assert post('/%d/renew' % h2, {'requiredAudio': ['eng']}).json()['accept'] == [{'audio': ['eng'], 'subtitles': []}]
assert post('/%d/renew' % h2).json()['accept'] == [{'audio': ['eng'], 'subtitles': []}]
t0 = time.time() - holds.MAX_S + 3600
db.run('UPDATE holds SET created=? WHERE id=?', (t0, h2))
post('/%d/renew' % h2)
until = db.one('SELECT hold_until h FROM holds WHERE id=?', (h2,))['h']
assert abs(until - t0 - holds.MAX_S) < 1, '14 jours au plus'
holds.tidy(until - 1)
assert holds.view(h2)['status'] == 'active' and not queued(E2)
db.run('UPDATE holds SET hold_until=? WHERE id=?', (time.time() - 1, h2))
holds.tidy()
assert holds.view(h2)['status'] == 'expired' and queued(E2), 'jamais libere : leve tout seul, retour en file'
h3 = post('', {'source': 'sonarr', 'arrId': 502}).json()['id']
assert post('/%d/release' % h3, {'outcome': 'x'}).status_code == 400
assert post('/%d/release' % h3, {'outcome': 'abandoned'}).json()['outcome'] == 'abandoned' and queued(E2)
h4 = post('', {'source': 'sonarr', 'arrId': 502}).json()['id']
security.session_user = lambda t: 'admin'
assert [x['id'] for x in c.get('/api/damaged').json()['holds']] == [h4]
assert c.post('/api/holds/%d/release' % h4, headers={'x-requested-with': 'reencode'}).json()['status'] == 'released'
assert [x['id'] for x in c.get('/api/v1/holds?status=all', headers=R).json()] == [H, h2, h3, h4]
assert c.get('/api/v1/holds?status=x', headers=R).status_code == 400 and c.get('/api/v1/holds', headers=R).json() == []
ok('fin du blocage : 48 h, 14 jours au plus, liberation par l outil ou dans l interface, retour en file')

# ------------------------------------------------------------------ pistes de l'original, vrais fichiers
S = lambda a: {'slangs': a, 'subs': len(a)}
assert jobs._subs_check(S(['fra', None, 'ja']), S(['fre', 'und', 'jpn'])) is None
assert jobs._subs_check(S(['fre', 'eng']), S(['eng', 'eng'])) == 'langues des sous-titres differentes'
assert jobs.cause_of('langues des sous-titres differentes') == 'check'
assert jobs._subs_check(dict(S(['jpn', 'fre']), arib=1), dict(S(['fre']), unnamed_subs=1)) is None, 'ARIB sans nom dans le MKV'
library.ffprobe = REAL_PROBE
src, out, srt = (os.path.join(TMP, 'films', 'Film', 'Film.H264.mkv'), None, os.path.join(TMP, 'a.srt'))
os.makedirs(os.path.dirname(src))
open(srt, 'w').write('1\n00:00:00,000 --> 00:00:02,000\nBonjour\n')
ff = ['ffmpeg', '-y', '-v', 'error']
subprocess.run(ff + ['-f', 'lavfi', '-i', 'testsrc2=s=640x360:d=4', '-f', 'lavfi', '-i', 'sine=d=4', '-i', srt, '-map', '0', '-map', '1', '-map', '1',
               '-map', '2', '-map', '2', '-c:v', 'libx264', '-b:v', '6M', '-c:a', 'aac', '-c:s', 'srt', '-metadata:s:a:0', 'language=jpn', '-metadata:s:a:1', 'language=fra',
               '-metadata:s:s:0', 'language=fra', '-metadata:s:s:0', 'title=Forcés', '-metadata:s:s:1', 'language=eng', src], check=True)
sync()
REL = db.one("SELECT path FROM episodes WHERE path LIKE '%Film.H264.mkv'")['path']
IDS['radarr', 31] = REL
db.set_settings({'vmaf': {'every': 0}, 'replace_mode': 'replace'})


def encode(*extra):
    jid = jobs.enqueue_file(REL)[0]
    subprocess.run(ff + ['-i', src, '-map', '0', '-c', 'copy', '-c:v', 'libx265', '-x265-params', 'log-level=error', '-crf', '40', *extra, '-f', 'matroska',
                         jobs.staging_path(jid)], check=True)
    db.run("UPDATE jobs SET status='verifying',attempts=9 WHERE id=?", (jid,))
    jobs.finalize(jid)
    return db.one('SELECT * FROM jobs WHERE id=?', (jid,))


os.makedirs(os.path.dirname(jobs.staging_path(1)), exist_ok=True)
j = encode('-metadata:s:s:0', 'language=ger')
assert j['status'] != 'done' and 'langues des sous-titres' in j['error'] and os.path.exists(src), dict(j)
db.run("UPDATE jobs SET status='canceled' WHERE id=?", (j['id'],))
db.run("UPDATE episodes SET bad=0,issues='[]' WHERE path=?", (REL,))
j = encode()
assert j['status'] == 'done', dict(j)
IDS['radarr', 31] = j['out_path']
f = c.get('/api/v1/files/radarr/31', headers=R).json()
t = f['reencoded']['tracksBefore']
assert [(x['type'], x['language']) for x in t] == [('video', 'und'), ('audio', 'jpn'), ('audio', 'fre'), ('subtitle', 'fre'), ('subtitle', 'eng')], t
assert t[3]['title'] == 'Forcés' and t[0]['codec'] == 'h264' and f['codec'] == 'hevc' and f['subtitleLanguages'] == ['eng', 'fre']
ok('reencodage : pistes de l original gardees, sous-titres dans une autre langue refuses')

shutil.rmtree(TMP, ignore_errors=True)
print('tests hub 1.52.0 : OK')
