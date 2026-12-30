"""Hub 1.50.0 / agent 1.19.0 :
  - VMAF : calage image par image (MP4, TS, horodatages arrondis), extrait suivant si des images manquent ;
  - originaux gardes quelques jours : effacement seulement si le remplacant est en place, place insuffisante, remise ;
  - agent : transferts et controle pendant l'encodage sur le reseau local aussi, controle sur le processeur si le
    decodeur de la carte est plein ; temps de travail compte une seule fois.

Lancer depuis le dossier du projet : python tests/test_version_150.py
"""
import os
import random
import re
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-150-')
FF = shutil.which('ffmpeg') or 'ffmpeg'
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'), FFMPEG_VMAF=FF)
sys.path.insert(0, ROOT)
sys.path.insert(0, os.path.join(ROOT, 'agent'))
from app import config, db, jobs, library, originals, vmaf  # noqa: E402
import agent  # noqa: E402


def ok(msg):
    print('  ok  :', msg)


db.init(os.path.join(TMP, 'data', 'hub.db'))
os.makedirs(config.STAGING_DIR, exist_ok=True)

# ------------------------------------------------------------------ calage : images synthetiques
W = vmaf.THUMB_W * vmaf.THUMB_H


def frame(i):
    return random.Random(i).randbytes(W)


film = [frame(i) for i in range(240)]
assert vmaf.align(film, film) == 0
assert vmaf.align(film[3:], film) == 3 and vmaf.align(film, film[2:]) == -2
assert vmaf.align(film[:200], film[58:]) == -58, 'grand decalage (TS)'
assert vmaf.align(film[:120], [frame(i) for i in range(1000, 1120)]) is None, 'images sans rapport'
fixe = [bytes([40]) * W] * 200
assert vmaf.align(fixe, fixe) == 0, 'plan fixe : aucun decalage invente'
assert vmaf.align(film[:100] + film[106:], film) is None, 'images perdues au milieu : pas comparable'
assert vmaf.align(film[:9], film[:9]) == 0
ok('calage : decalage trouve dans les deux sens, plan fixe, images manquantes reperees')

if shutil.which('ffmpeg') and shutil.which('ffprobe'):
    def ff(*a):
        subprocess.run([FF, '-v', 'error', '-y'] + list(a), check=True)

    def ssim(enc, orig, start, fixed):
        shift = frames = None
        if fixed:
            a, b = vmaf._thumbs(enc, start, 12), vmaf._thumbs(orig, start, 12)
            shift = vmaf.align(a, b)
            assert shift is not None
            frames = min(len(a) - max(0, -shift), len(b) - max(0, shift))
        good, err = vmaf.compare(enc, orig, start, 12, 'ssim', shift, frames)
        assert good, err
        return float(re.search(r'All:([\d.]+)', err).group(1))

    old_bad = 0
    ff('-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=24000/1001:d=26,rotate=0.3*sin(t):c=gray', '-c:v', 'libx264',
       '-preset', 'ultrafast', '-crf', '12', '-pix_fmt', 'yuv420p', os.path.join(TMP, 'a.mp4'))
    for ext in ('mkv', 'mp4', 'ts'):
        src, enc = os.path.join(TMP, 's.' + ext), os.path.join(TMP, 'e-%s.mkv' % ext)
        ff('-i', os.path.join(TMP, 'a.mp4'), '-c', 'copy', src)
        ff('-i', src, '-c:v', 'libx265', '-preset', 'ultrafast', '-crf', '14', '-x265-params', 'log-level=error', enc)
        for start in (8.0, 9.6):
            old_bad += ssim(enc, src, start, False) < 0.95
            assert ssim(enc, src, start, True) > 0.97, (ext, start)
    assert old_bad >= 2, 'le defaut d avant doit se voir sans le calage, sinon ce test ne prouve rien'
    ok('MKV, MP4 et TS : la note reste haute apres calage (%d mesures sur 6 fausses sans lui)' % old_bad)

    # 1.50.2 : toutes les images de la partie commune sont comparees, et rien ne reste ouvert derriere
    a, b = vmaf._thumbs(enc, 8.0, 12), vmaf._thumbs(src, 8.0, 12)
    sh = vmaf.align(a, b)
    n = min(len(a) - max(0, -sh), len(b) - max(0, sh))
    stats = os.path.join(TMP, 'ssim.log')
    for _ in range(8):
        assert vmaf.compare(enc, src, 8.0, 12, 'ssim=stats_file=' + stats, sh, n)[0]
        assert len(open(stats).read().splitlines()) == n
    assert not vmaf.compare(os.path.join(TMP, 'absent.mkv'), src, 8.0, 12, 'ssim', sh, n)[0]
    ok('comparaison en trois processus : %d images sur %d a chaque fois, fichier illisible = echec net' % (n, n))

    # -------------------------------------------------------------- originaux gardes
    os.makedirs(os.path.join(TMP, 'series', 'S', 'Season 01'))
    db.set_settings({'vmaf': {'every': 0}, 'replace_mode': 'quarantine', 'keep_original': {'days': 2, 'min_free_gb': 0},
                     'pretest': False})

    def make(i):
        rel = 'S/Season 01/S - S01E%02d - x264.mkv' % i
        src = library.abs_path(rel)
        ff('-f', 'lavfi', '-i', 'testsrc2=s=320x180:r=24:d=3', '-f', 'lavfi', '-i', 'sine=d=3', '-c:v', 'libx264',
           '-b:v', '3M', '-c:a', 'aac', src)
        st = os.stat(src)
        db.run("INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,'S',?,?,'{}','h264')",
               (rel, st.st_size, int(st.st_mtime)))
        jid = db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,'S',1,'verifying',?,?,?)",
                     (rel, time.time(), st.st_size, int(st.st_mtime)))
        ff('-i', src, '-c:v', 'libx265', '-x265-params', 'log-level=error', '-crf', '35', '-c:a', 'copy', '-f', 'matroska',
           jobs.staging_path(jid))
        jobs.finalize(jid)
        j = db.one('SELECT * FROM jobs WHERE id=?', (jid,))
        assert j['status'] == 'done', dict(j)
        return j, db.one('SELECT * FROM originals WHERE job_id=?', (jid,))

    j1, o1 = make(1)
    assert os.path.getsize(o1['dest']) == j1['src_size'] and not os.path.exists(library.abs_path(j1['path']))
    assert originals.purge() == (0, 0) and os.path.exists(o1['dest']), 'trop recent'
    # fichier mis de cote a la main, non note : jamais efface
    other = os.path.join(library.quarantine_roots()[0], 'originaux', 'a-la-main.mkv')
    open(other, 'wb').write(b'x')
    later = time.time() + 2 * 86400 + 60
    new1 = library.abs_path(j1['out_path'])
    os.rename(new1, new1 + '.absent')
    assert originals.purge(now=later) == (0, 0) and os.path.exists(o1['dest']), 'remplacant disparu : original garde'
    assert originals.listing()['stuck'] == 1
    os.rename(new1 + '.absent', new1)
    assert originals.purge(now=later) == (1, j1['src_size'])
    assert not os.path.exists(o1['dest']) and os.path.exists(new1) and os.path.exists(other)
    ok('efface apres 2 jours, seulement si le remplacant est en place ; le reste de la quarantaine n est pas touche')

    j2, o2 = make(2)
    originals.restore(o2['id'])
    assert os.path.getsize(library.abs_path(j2['path'])) == j2['src_size']
    assert not os.path.exists(library.abs_path(j2['out_path'])) and not os.path.exists(o2['dest'])
    assert db.one('SELECT status FROM jobs WHERE id=?', (j2['id'],))['status'] == 'skipped'
    assert db.one('SELECT codec FROM episodes WHERE path=?', (j2['path'],))['codec'] == 'h264'
    j3, o3 = make(3)
    open(library.abs_path(j3['out_path']), 'ab').write(b'autre version')
    try:
        originals.restore(o3['id'])
        raise AssertionError('refus attendu')
    except ValueError as e:
        assert 'remplace depuis' in str(e)
    assert os.path.exists(o3['dest'])
    ok('original remis en place a la demande ; refus si le fichier a change depuis')

    # place insuffisante : les plus anciens partent (apres 6 h), puis on ne garde plus rien
    db.set_settings({'keep_original': {'min_free_gb': 10}})
    libre = [5e9]
    originals.free_bytes = lambda p: libre[0]
    s = db.get_settings()
    assert originals.mode(s, new1) == 'replace' and os.path.exists(o3['dest']), 'moins de 6 h : garde quand meme'
    db.run('UPDATE originals SET moved=moved-7*3600')
    assert originals.mode(s, new1) == 'replace' and not os.path.exists(o3['dest'])
    libre[0] = 50e9
    assert originals.mode(s, new1) == 'quarantine'
    assert originals.dest_for('S/x.mkv') == library.quarantine_dest('S/x.mkv', 'originaux')
    ok('place insuffisante : anciens originaux effaces en avance, puis remplacement direct')

# ------------------------------------------------------------------ temps de travail
assert jobs.busy_seconds([(0, 5)]) == 0 and jobs.busy_seconds([(10, 20), (15, 30), (40, 50), (41, 42)]) == 30
ok('fichiers qui se chevauchent : le temps n est compte qu une fois')

# ------------------------------------------------------------------ 1.50.1 : mesure figee
assert vmaf.limit(20) == 180 and vmaf.limit(120) == 1080
real, calls = (vmaf.subprocess.run, vmaf._AVAILABLE.copy()), []


def slow(cmd, **k):
    calls.append(k['timeout'])
    raise subprocess.TimeoutExpired(cmd, k['timeout'])


vmaf.subprocess.run = slow
try:
    vmaf._AVAILABLE[vmaf.FFMPEG] = True
    n0 = db.one("SELECT COALESCE(MAX(id),0) n FROM logs")['n']
    assert vmaf.check(1, '/x/orig.mkv', '/x/enc.mkv', 1500, force=True) == (None, None)
finally:
    vmaf.subprocess.run = real[0]
    vmaf._AVAILABLE.clear()
    vmaf._AVAILABLE.update(real[1])
assert calls == [180, 180], calls
msgs = [x['message'] for x in db.q('SELECT message FROM logs WHERE id>? ORDER BY id', (n0,))]
assert len(msgs) == 3 and 'nouvel essai' in msgs[0] and 'orig.mkv : remplace SANS note' in msgs[2], msgs
ok('mesure figee : arretee a 3 min, refaite une fois, fichier sans note signale')

# ------------------------------------------------------------------ forcer un fichier : les fichiers pris d'avance aussi
db.run('DELETE FROM jobs')
now = time.time()
h = db.run("INSERT INTO hosts(name,enabled,gpus_enabled,info,last_seen) VALUES('pc',1,'[\"0\"]','{}',?)", (now,))
ids = [db.run("INSERT INTO jobs(path,series,batch,status,phase,progress,host_id,gpu,started,attempts) VALUES(?,'S',?,?,?,?,?,?,?,1)",
              ('S/%d.mkv' % i, i + 10, st, ph, pr, h if st != 'queued' else None, '0' if st != 'queued' else None, now + i))
       for i, (st, ph, pr) in enumerate((('encoding', 'check', 99), ('encoding', 'encode', 40), ('encoding', 'ready', 0),
                                         ('queued', '', 0)))]
r = jobs.prioritize_job(ids[3], force=True)
assert r == {'ok': True, 'preempted': ids[1]}, r
assert [db.one('SELECT cancel FROM jobs WHERE id=?', (i,))['cancel'] for i in ids] == [0, 2, 2, 0], 'le controle va au bout'
for i in ids[1:3]:
    jobs.fail(i, h, 'annule')
assert [x['id'] for x in db.q("SELECT id FROM jobs WHERE status='queued' ORDER BY " + jobs.order_sql())] == [ids[3], ids[1], ids[2]]
assert all(x['attempts'] == 0 for x in db.q('SELECT attempts FROM jobs WHERE id IN (?,?)', ids[1:3]))
ok('forcer : l encodage et le fichier pris d avance reviennent en file derriere le fichier force, sans tentative perdue')

# ------------------------------------------------------------------ agent
agent.CFG.update(ffmpeg=FF, dir=TMP)
agent.STATE['policy'] = {}
agent.direct_source = lambda job: None
agent.download = lambda job, dest, report: open(dest, 'wb').write(b'x')
agent.call = lambda *a, **k: {}
t = agent.Task({'id': 1, 'path': 'a.mkv', 'size': 1, 'token': 't'}, '0', '0')
assert t.prepare() and t.pipeline, 'reseau local rapide : transferts pendant l encodage aussi'
t.close()

sent = []
agent.call = lambda m, p, b=None, **k: sent.append((p, b)) or {}
t = agent.Task({'id': 2, 'path': 'a.mkv', 'size': 1, 'token': 't'}, '0', '0')
assert not t.prepare(reserve=1 << 60)
assert [b for p, b in sent if p.endswith('/fail')][0]['requeue'], 'pas de place d avance : rendu sans tentative perdue'
t.close()

cmds = []
agent.run_guarded = lambda cmd, gpu='', low=False: cmds.append((cmd, gpu, low)) or subprocess.CompletedProcess(cmd, 0, '', '')
agent.card_taken = lambda gpu: ''
for full, shared, want in ((True, True, 'cpu'), (False, True, '0'), (True, False, '0')):
    agent.decoder_busy = lambda gpu: full
    assert agent.check_decode('o.mkv', '0', shared) is None
    cmd, gpu, low = cmds[-1]
    assert gpu == want and low == (want == 'cpu') and ('cuda' in cmd) == (want != 'cpu') and ('-threads' in cmd) == low
    assert cmd[cmd.index('-i') + 1] == 'o.mkv' and '-t' not in cmd, 'toujours le fichier entier'
ok('agent : pipeline sur le reseau local, controle complet sur le processeur si le decodeur est plein')

# 1.19.1 : portable = controle dans la foulee de l'encodage, jamais pendant le suivant
pw = agent.POWER_DIR = os.path.join(TMP, 'power')
assert not agent.has_battery() and agent.check_apart()
for name, kind, scope in (('AC', 'Mains', ''), ('souris', 'Battery', 'Device')):
    os.makedirs(os.path.join(pw, name))
    open(os.path.join(pw, name, 'type'), 'w').write(kind)
    open(os.path.join(pw, name, 'scope'), 'w').write(scope)
if os.name != 'nt':
    assert not agent.has_battery(), 'la batterie d une souris ne fait pas un portable'
    os.makedirs(os.path.join(pw, 'BAT0'))
    open(os.path.join(pw, 'BAT0', 'type'), 'w').write('Battery')
    assert agent.has_battery() and not agent.check_apart()
agent.STATE['policy'] = {'remote': True}
assert agent.check_apart(), 'a distance : toujours en parallele'
agent.STATE['policy'] = {}
ok('portable : controle avant l encodage suivant ; PC fixe ou a distance : en parallele')

shutil.rmtree(TMP, ignore_errors=True)
print('tests version 1.50.0 : OK')
