"""Hub 1.42.0 / agent 1.17.0 :
  - pause pendant les jeux : jeu detecte (liste du host, plein ecran signale par l'icone), aucun nouveau fichier,
    encodage en cours gele sur place (pas rendu) puis repris ; rendu au hub si le jeu dure trop ; reglage par host ;
  - bouton « Retelecharger » : source abimee en quarantaine, echec ecarte, refus pour un fichier partage (torrent) ;
  - annonces Jellyfin groupees par serie (une seule annonce une fois la serie calme), ou une par fichier ;
  - statistiques par PC et par carte : gain moyen, temps par fichier, taux d'echec ;
  - option « les plus gros fichiers d'abord ».

Lancer depuis le dossier du projet : python tests/test_ameliorations_142.py
"""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

TMP = tempfile.mkdtemp(prefix='rh-142-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
for d in ('data', 'series', 'films'):
    os.makedirs(os.path.join(TMP, d), exist_ok=True)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402
from app import agents, bandwidth, db, jobs, journal  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))
journal.info = journal.warn = journal.error = lambda *a, **k: None
agent.log = lambda *a: None
now = time.time()


def ok(msg):
    print('  ok  :', msg)


# ------------------------------------------------------------------ detection des jeux
agent.CFG['dir'] = os.path.join(TMP, 'agent')
os.makedirs(os.path.join(TMP, 'agent', 'control'))
agent.process_names = lambda: {'explorer', 'eldenring', 'steam'}
assert agent.detect_game({'games': 'cs2.exe'}) == ''
assert agent.detect_game({'games': 'cs2.exe, EldenRing.exe'}) == 'eldenring'
fs = os.path.join(TMP, 'agent', 'control', agent.FULLSCREEN_FILE)
open(fs, 'w').write('witcher3')
assert agent.detect_game({}) == 'witcher3'
for tool in ('snippingtool', 'SnippingTool.exe', 'screenclippinghost'):       # capture d'ecran : pas un jeu (agent 1.18.2)
    open(fs, 'w').write(tool)
    assert agent.detect_game({}) == '', tool
open(fs, 'w').write('witcher3')
os.utime(fs, (now - 60, now - 60))
assert agent.detect_game({}) == '', 'fichier de l icone trop vieux : plus de jeu'
agent.STATE['policy'] = {'games': 'eldenring.exe'}
agent.update_game(now)
assert agent.STATE['game'] == 'eldenring'
agent.process_names = lambda: set()
agent.update_game(now + 30)
assert agent.STATE['game'] == 'eldenring', 'reprise seulement apres GAME_LINGER_S'
agent.update_game(now + agent.GAME_LINGER_S + 1)
assert agent.STATE['game'] == ''
agent.STATE['policy'] = {'games': 'eldenring.exe', 'game_pause': False}
agent.process_names = lambda: {'eldenring'}
agent.update_game(now)
assert agent.STATE['game'] == '', 'reglage coupe : pas de pause'
ok('jeu detecte (liste du host, plein ecran signale par l icone) ; reprise 90 s apres ; reglage respecte')

agent.STATE.update(game='eldenring', hot=False)
why, state, soft = agent.check_conditions({'interrupt': True})
assert why == 'jeu en cours (eldenring)' and state == {'game': 'eldenring'} and soft
agent.STATE.update(waiting=why, only_hot=soft, policy={'interrupt': True}, local_pause=False)
assert agent.waiting_reason() == why and not agent.must_yield(), 'jeu : le fichier en cours n est pas rendu'
agent.STATE.update(game='')
assert agent.check_conditions({})[0] == ''
ok('jeu : plus de nouveau fichier, mais l encodage en cours n est pas rendu au hub')

if os.name != 'nt':
    def stat_state(pid):
        return open('/proc/%d/stat' % pid).read().rsplit(')', 1)[1].split()[0]

    p = subprocess.Popen([sys.executable, '-c', 'import time\nwhile True: time.sleep(0.05)'])
    agent.GameGuard.every = 0.1
    with agent.GameGuard(p):
        agent.STATE['game'] = 'eldenring'
        time.sleep(0.5)
        assert stat_state(p.pid) == 'T', 'ffmpeg gele pendant le jeu'
        agent.STATE['game'] = ''
        time.sleep(0.5)
        assert stat_state(p.pid) in ('S', 'R'), 'repris apres le jeu'
    p.kill()
    p.wait()
    given = []
    p = subprocess.Popen([sys.executable, '-c', 'import time\nwhile True: time.sleep(0.05)'])
    old = agent.GAME_GIVE_UP_S
    agent.GAME_GIVE_UP_S = 0.3
    with agent.GameGuard(p, given.append):
        agent.STATE['game'] = 'eldenring'
        p.wait(5)
    agent.GAME_GIVE_UP_S = old
    agent.STATE['game'] = ''
    assert given and 'jeu en cours' in given[0] and p.returncode is not None
    ok('encodage gele sur place pendant le jeu puis repris ; jeu trop long : fichier rendu au hub')

p = agents.check_policy({'game_pause': False, 'games': 'eldenring.exe,  cs2.exe'})
assert p['game_pause'] is False and p['games'] == 'eldenring.exe, cs2.exe'
assert agents.POLICY_DEFAULT['game_pause'] is True
for bad in ('rm -rf /;', 'a' * 70, ','.join('g%d' % i for i in range(41))):
    try:
        agents.check_policy({'games': bad})
        raise SystemExit('liste de jeux invalide acceptee : %s' % bad[:20])
    except ValueError:
        pass
ok('hub : reglage « pause pendant les jeux » (actif par defaut) et liste de programmes validee')

# ------------------------------------------------------------------ retelecharger
os.makedirs(os.path.join(TMP, 'series', 'Old'))
for n in ('a', 'b', 'c'):
    rel = 'Old/S04E1%s.avi' % n
    open(os.path.join(TMP, 'series', rel), 'wb').write(b'x')
    db.run("INSERT INTO episodes(path,series,size,mtime) VALUES(?,'Old',1,1)", (rel,))
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,finished,error) VALUES(?,'Old',1,"
           "'failed',?,1,1,?,'source abimee : le son s arrete a 25 min sur 42')", (rel, now, now))
os.link(os.path.join(TMP, 'series', 'Old/S04E1c.avi'), os.path.join(TMP, 'torrent.avi'))
ids = [r['id'] for r in db.q("SELECT id FROM jobs WHERE series='Old' ORDER BY path")]
removed, refused = jobs.redownload(ids, 'quarantine')
assert removed == {'Old': ['S04E1a.avi', 'S04E1b.avi']}, removed
assert 'torrent' in refused['Old/S04E1c.avi'], refused
assert not os.path.exists(os.path.join(TMP, 'series', 'Old/S04E1a.avi'))
assert os.path.exists(os.path.join(TMP, 'series', '.quarantine', 'mauvais', 'Old/S04E1a.avi')) or \
    any('S04E1a.avi' in f for _, _, fs_ in os.walk(os.path.join(TMP, 'series')) for f in fs_)
assert [r['path'] for r in jobs.open_failures()] == ['Old/S04E1c.avi']
ok('retelecharger : source abimee en quarantaine, echec ecarte ; fichier partage par un torrent jamais retire')

# ------------------------------------------------------------------ annonces Jellyfin groupees
sent = []
bandwidth.media_updated = lambda url, key, ups: sent.append(ups)
db.set_settings({'transfer': {'jellyfin_url': 'http://jf', 'jellyfin_refresh_key': 'k',
                              'jellyfin_paths': '%s=/tvshows' % os.path.join(TMP, 'series')}})
S = os.path.join(TMP, 'series')
bandwidth.refresh(S + '/Lost/S01E01.avi', S + '/Lost/S01E01.mkv')
bandwidth.refresh(S + '/Lost/S01E02.mkv', S + '/Lost/S01E02.mkv')
bandwidth.refresh(S + '/Monk/S01E01.mkv', S + '/Monk/S01E01.mkv')
assert bandwidth.pending_refresh() == 3 and bandwidth.flush_refresh(time.time() + 10) == 0, 'pas avant 2 min de calme'
assert bandwidth.flush_refresh(time.time() + bandwidth.GROUP_QUIET_S + 1) == 2 and len(sent) == 2
lost = next(u for u in sent if len(u) == 3)
assert [u['UpdateType'] for u in lost] == ['Deleted', 'Created', 'Modified'] and lost[0]['Path'] == '/tvshows/Lost/S01E01.avi'
sent.clear()
db.set_settings({'transfer': {'jellyfin_group': False}})
bandwidth.refresh(S + '/Lost/S01E03.mkv', S + '/Lost/S01E03.mkv')
for _ in range(50):
    if sent:
        break
    time.sleep(0.05)
assert len(sent) == 1 and bandwidth.pending_refresh() == 0, 'reglage coupe : une annonce par fichier, tout de suite'
ok('annonces Jellyfin groupees par serie (apres 2 min de calme), ou une par fichier si le reglage est coupe')

# ------------------------------------------------------------------ statistiques par PC et par carte
h1 = db.run("INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created) VALUES('pc','t',1,'[\"0\"]',?,?,?)",
            (json.dumps({'gpus': [{'id': '0', 'name': 'RTX 3070'}]}), now, now))
for i, (gpu, st, src, out) in enumerate((('0', 'done', 1000, 400), ('0', 'done', 1000, 600), ('qsv', 'done', 500, 250),
                                         ('0', 'failed', 1000, 0))):
    db.run("INSERT INTO jobs(path,series,batch,status,created,started,finished,src_size,out_size,host_id,gpu) "
           "VALUES(?,'St',1,?,?,?,?,?,?,?,?)", ('St/%d.mkv' % i, st, now, now - 600, now, src, out, h1, gpu))
from fastapi.testclient import TestClient  # noqa: E402
from app import main  # noqa: E402
main.app.dependency_overrides[main.ui] = lambda: 'admin'
c = TestClient(main.app)
hs = c.get('/api/stats').json()['hosts']
pc = next(h for h in hs if h['name'] == 'pc')
assert pc['n'] == 3 and pc['saved'] == 1250 and pc['failed'] == 1 and pc['fail_pct'] == 25.0, pc
assert pc['gain_pct'] == 50.0 and pc['min_per_file'] == 10.0, pc
assert [(g['name'], g['n'], g['failed']) for g in pc['gpus']] == [('RTX 3070', 2, 1), ('Intel Quick Sync', 1, 0)], pc['gpus']
ok('statistiques par PC et par carte : fichiers, gain moyen, minutes par fichier, taux d echec')

# ------------------------------------------------------------------ plus gros fichiers d'abord
assert jobs.order_sql() == 'urgent DESC, batch, id'
H = {'X-Requested-With': 'reencode'}
assert c.put('/api/settings', json={'queue_order': 'biggest'}, headers=H).status_code == 200
assert jobs.order_sql() == 'urgent DESC, src_size DESC, id'
assert c.put('/api/settings', json={'queue_order': 'n importe'}, headers=H).status_code == 400
ok('option « les plus gros fichiers d abord » (un fichier passe en tete reste prioritaire)')

r = c.post('/api/failures/redownload', json={'ids': [ids[2]]}, headers=H)
assert r.status_code == 400, 'confirmation requise'
r = c.post('/api/failures/redownload', json={'ids': [ids[2]], 'confirm': True}, headers=H).json()
assert r['removed'] == 0 and r['refused'], r
ok('API : retelecharger demande une confirmation')

shutil.rmtree(TMP, ignore_errors=True)
print('tests hub 1.42.0 : OK')
