"""File d'attente d'encodage : creation, reservation atomique, verification, remplacement."""
import hashlib
import json
import re
import os
import queue
import secrets
import shutil
import sqlite3
import threading
import time
from collections import Counter

from . import bandwidth, config, damaged, db, disks, journal, library, naming, vmaf

_verify_q = queue.Queue()
ACTIVE_SQL = "('" + "','".join(config.ACTIVE) + "')"
RUNNING = ('claimed', 'encoding', 'uploading')
RUNNING_SQL = "('" + "','".join(RUNNING) + "')"


def staging_path(job_id, part=False):
    return os.path.join(config.STAGING_DIR, '%d.mkv%s' % (job_id, '.part' if part else ''))


def _rm(path):
    try:
        os.remove(path)
    except OSError:
        pass


# ------------------------------------------------------------------ traitement par serie / film (hub 1.40.0)
MODES = ('', 'high', 'never')
NEVER_MSG = 'serie ou film marque « jamais reencoder » : l original est conserve'


def group_mode(series):
    r = db.one('SELECT mode FROM group_prefs WHERE series=?', (series,))
    return r['mode'] if r else ''


def group_modes():
    return {r['series']: r['mode'] for r in db.q('SELECT series, mode FROM group_prefs')}


def set_group_mode(series, mode):
    """'' (normal), 'high' (qualite haute) ou 'never' (jamais reencoder : les fichiers en file sont retires, un
    encodage en cours finit mais l'original est garde). Renvoie le nombre de fichiers retires de la file."""
    if mode not in MODES:
        raise ValueError(mode)
    if mode:
        db.run('INSERT INTO group_prefs(series,mode) VALUES(?,?) ON CONFLICT(series) DO UPDATE SET mode=excluded.mode',
               (series, mode))
    else:
        db.run('DELETE FROM group_prefs WHERE series=?', (series,))
    n = 0
    if mode == 'never':
        n = _cancel_queued(series)
    journal.info('queue', '%s : %s%s' % (library.display(series), {'': 'traitement normal', 'high': 'qualite haute',
                 'never': 'jamais reencoder'}[mode], ' (%d fichier(s) retire(s) de la file)' % n if n else ''))
    return n


def _cancel_queued(series):
    rows = db.q("SELECT id FROM jobs WHERE series=? AND status='queued'", (series,))
    for r in rows:
        db.run("UPDATE jobs SET status='canceled',error=?,finished=? WHERE id=?", (NEVER_MSG, time.time(), r['id']))
    return len(rows)


def quality_for(series, s, better=False):
    """Reglages de qualite envoyes a l'agent : ceux des Parametres, abaisses de high_delta en « qualite haute ».
    better : second essai d'un fichier mal note, abaisses encore d'autant."""
    q = dict(s['quality'])
    for _ in range((group_mode(series) == 'high') + bool(better)):
        d = int(s.get('high_delta') or 4)
        for k in ('cq', 'cpu_crf', 'qsv_quality', 'amd_qp'):
            if isinstance(q.get(k), (int, float)):
                q[k] = max(1, q[k] - d)
        q['maxrate_pct'] = min(100, int(q.get('maxrate_pct') or 70) + 15)
    return q


# ------------------------------------------------------------------ creation
def _batch_for(series):
    active = db.one('SELECT 1 FROM jobs WHERE series=? AND status IN %s' % ACTIVE_SQL, (series,))
    st = db.one('SELECT batch FROM series_state WHERE series=?', (series,))
    if active and st:
        return st['batch']
    b = int(time.time() * 1000)
    db.run('INSERT INTO series_state(series,batch) VALUES(?,?) ON CONFLICT(series) DO UPDATE SET batch=excluded.batch',
           (series, b))
    return b


def enqueue(series_names, retry_bad=False):
    """Met en file tous les episodes non HEVC. L'index unique empeche tout doublon, meme concurrent."""
    rep = {'enqueued': 0, 'already_hevc': 0, 'already_modern': 0, 'skipped_compact': 0, 'skipped_bad': 0,
           'already_queued': 0, 'not_probed': 0, 'never': 0, 'held': 0}
    kept = config.kept_codecs(db.get_settings())
    for name in series_names:
        with db.tx():       # une transaction par serie : une ecriture sur le disque au lieu d'une par episode
            _enqueue_group(name, kept, retry_bad, rep)
    return rep


def _enqueue_group(name, kept, retry_bad, rep):
    batch = None
    if group_mode(name) == 'never':
        rep['never'] += 1
        return
    held = damaged.blocker(name)
    for e in db.q('SELECT path,size,mtime,codec,bad,probe,issues FROM episodes WHERE series=? ORDER BY path', (name,)):
        if e['probe'] is None:
            rep['not_probed'] += 1
            continue
        if e['codec'] in config.HEVC_CODECS:
            rep['already_hevc'] += 1
            continue
        if e['codec'] in kept:      # av1 (sauf option AV1 -> HEVC), vp9 : le HEVC les agrandirait
            rep['already_modern'] += 1
            continue
        if held(e['path']):
            rep['held'] += 1
            continue
        if not retry_bad and any(i.get('src') == 'skip' for i in json.loads(e['issues'] or '[]')):
            rep['skipped_compact'] += 1             # deja essaye : l'encodage ne faisait pas gagner de place
            continue
        if not e['codec'] or (e['bad'] and not retry_bad):
            rep['skipped_bad'] += 1
            continue
        if batch is None:
            batch = _batch_for(name)
        try:
            db.run('INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,?,?,?,?,?,?)',
                   (e['path'], name, batch, 'queued', time.time(), e['size'], e['mtime']))
            rep['enqueued'] += 1
        except sqlite3.IntegrityError:
            rep['already_queued'] += 1


def enqueue_file(path):
    """Met un seul fichier en file (demande d'un outil tiers acceptee, hub 1.44.0). Renvoie (id du job, '') ou
    (None, raison). Une demande validee a la main passe outre un ancien refus « deja compact »."""
    e = db.one('SELECT path,series,size,mtime,codec,bad,probe FROM episodes WHERE path=?', (path,))
    if not e:
        return None, 'fichier introuvable dans la bibliotheque'
    if group_mode(e['series']) == 'never':
        return None, 'serie / film marque « ne jamais reencoder »'
    if e['probe'] is None:
        return None, 'fichier pas encore analyse, reessayez dans quelques minutes'
    if e['codec'] in config.HEVC_CODECS:
        return None, 'deja en HEVC'
    if e['codec'] in config.kept_codecs(db.get_settings()):
        return None, 'codec deja compact (%s) : laisse tel quel' % e['codec']
    if not e['codec'] or e['bad']:
        return None, 'fichier marque defectueux'
    held = damaged.blocker(e['series'])(path)
    if held:
        return None, held
    try:
        with db.tx():
            batch = _batch_for(e['series'])
            jid = db.run('INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,?,?,?,?,?,?)',
                         (e['path'], e['series'], batch, 'queued', time.time(), e['size'], e['mtime']))
    except sqlite3.IntegrityError:
        return None, 'deja en file'
    return jid, ''


def cancel_series(series_names):
    n = 0
    for name in series_names:
        n += db.one("SELECT COUNT(*) c FROM jobs WHERE series=? AND status='queued'", (name,))['c']
        db.run("UPDATE jobs SET status='canceled',finished=? WHERE series=? AND status='queued'", (time.time(), name))
        db.run("UPDATE jobs SET cancel=1 WHERE series=? AND status IN %s" % RUNNING_SQL, (name,))
    return n


def cancel_job(job_id):
    db.run("UPDATE jobs SET status='canceled',finished=? WHERE id=? AND status='queued'", (time.time(), job_id))
    db.run("UPDATE jobs SET cancel=1 WHERE id=? AND status IN %s" % RUNNING_SQL, (job_id,))


def _head_batch(c):
    """Plus petit numero de lot en file : tout lot inferieur passe devant."""
    r = c.execute("SELECT MIN(batch) m FROM jobs WHERE status='queued'").fetchone()
    return (r['m'] if r and r['m'] is not None else int(time.time() * 1000))


def prioritize_job(job_id, force=False):
    """Passe un fichier en attente en tete de file.

    force : s'il n'y a aucun GPU libre, interrompt l'encodage en cours le moins avance ; celui-ci est
    remis en file juste derriere (sans compter de tentative) et le GPU libere prend le fichier force.
    Retourne {'ok', 'preempted'} ; preempted = id du job interrompu ou None.
    """
    with db.tx() as c:
        j = c.execute("SELECT * FROM jobs WHERE id=? AND status='queued'", (job_id,)).fetchone()
        if not j:
            return {'ok': False, 'preempted': None}
        head = _head_batch(c)
        c.execute('UPDATE jobs SET batch=?,urgent=1 WHERE id=?', (head - 2, job_id))
        if not force:
            return {'ok': True, 'preempted': None}
        now = time.time()
        slots = 0
        for h in c.execute('SELECT id,gpus_enabled,last_seen FROM hosts WHERE enabled=1').fetchall():
            if h['last_seen'] and now - h['last_seen'] < 45:
                slots += len(json.loads(h['gpus_enabled'] or '[]'))
        # GPU occupes : un GPU qui envoie le fichier precedent ou garde le suivant pret (agent >= 1.15.0) compte une fois
        running = c.execute("SELECT COUNT(DISTINCT host_id || '/' || gpu) n FROM jobs WHERE status IN %s"
                            % RUNNING_SQL).fetchone()['n']
        if slots > running:
            return {'ok': True, 'preempted': None}       # un GPU est libre : il prendra ce fichier tout de suite
        # Interrompt l'encodage le moins avance (le moins de travail perdu). L'envoi du resultat n'est pas
        # interrompu. Son lot est fixe des maintenant pour qu'il repasse juste derriere le fichier force.
        # Le controle final ('check') n'est pas interruptible : on n'y touche pas.
        by = {}
        for r in c.execute("SELECT id,host_id,gpu,phase,progress FROM jobs WHERE status IN ('claimed','encoding') "
                           "AND cancel=0 AND phase!='check' ORDER BY phase!='encode',started,id").fetchall():
            by.setdefault((r['host_id'], r['gpu']), []).append(r)
        # le premier de chaque GPU est celui qu'il traite ; les suivants sont pris d'avance (agent >= 1.15.0)
        by = {k: g for k, g in by.items() if g[0]['phase'] != 'ready'}
        if not by:
            return {'ok': True, 'preempted': None}
        group = min(by.values(), key=lambda g: (g[0]['phase'] == 'encode', g[0]['progress'] or 0, -g[0]['id']))
        v = group[0]
        c.execute('UPDATE jobs SET cancel=2,batch=?,urgent=1 WHERE id=?', (head - 1, v['id']))
        # les fichiers pris d'avance sur ce GPU retournent aussi en file, sinon ils passeraient avant le fichier force
        for r in group[1:]:
            c.execute('UPDATE jobs SET cancel=2 WHERE id=?', (r['id'],))
        return {'ok': True, 'preempted': v['id']}


def retry_job(job_id, front=False):
    """Remet le fichier en file. front : en tete de file (devant les milliers de jobs deja en attente) ; un fichier
    deja en file y est alors deplace."""
    j = db.one('SELECT * FROM jobs WHERE id=?', (job_id,))
    if not j or j['status'] not in ('failed', 'canceled', 'skipped') or group_mode(j['series']) == 'never':
        return False
    e = db.one('SELECT size,mtime FROM episodes WHERE path=?', (j['path'],))
    if not e or damaged.blocker(j['series'])(j['path']):
        return False
    keep = [i for i in json.loads(db.one('SELECT issues FROM episodes WHERE path=?', (j['path'],))['issues'])
            if i.get('src') not in ('encode', 'skip')]
    db.run("UPDATE episodes SET bad=?,issues=? WHERE path=?", (1 if library.is_bad(keep) else 0, json.dumps(keep), j['path']))
    with db.tx() as c:
        batch = _head_batch(c) - 1 if front else None
    try:
        db.run('INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime,urgent,pretest) '
               'VALUES(?,?,?,?,?,?,?,?,2)',
               (j['path'], j['series'], batch if front else _batch_for(j['series']), 'queued', time.time(),
                e['size'], e['mtime'], 1 if front else 0))
    except sqlite3.IntegrityError:
        if not front:
            return False
        # deja en file (relance precedente) : on l'avance seulement
        with db.tx() as c:
            return c.execute("UPDATE jobs SET batch=?,urgent=1 WHERE path=? AND status='queued'",
                             (batch, j['path'])).rowcount > 0
    return True


def trials():
    """Essais en attente : fichiers a encoder meme si la file est en pause (hub 1.45.0)."""
    return db.one("SELECT COUNT(*) n FROM jobs WHERE status='queued' AND trial=1")['n']


def try_job(job_id):
    """Encode ce seul fichier en attente sans relancer la file : elle reste en pause pour tous les autres."""
    with db.tx() as c:
        return c.execute("UPDATE jobs SET trial=1,urgent=1 WHERE id=? AND status='queued'", (job_id,)).rowcount > 0


# ------------------------------------------------------------------ cote agent
def _limits(host):
    """(taille maximale de la source en octets, hauteur d'image maximale) du host ; 0 = aucune limite."""
    try:
        p = json.loads(host['policy'] or '{}')
    except (ValueError, TypeError, IndexError, KeyError):
        return 0, 0
    try:
        return int(float(p.get('max_source_gb') or 0) * 1e9), int(p.get('max_height') or 0)
    except (TypeError, ValueError):
        return 0, 0


def _too_big(probe, max_h):
    """Definition au-dela de la limite du host ? Largeur aussi : un film 4K en Scope fait 3840x1600.
    Definition inconnue (pas encore analysee) : on laisse passer."""
    h, w = probe.get('height') or 0, probe.get('width') or 0
    return h > max_h + 8 or w > max_h * 16 // 9 + 16


AHEAD_MAX = 3      # par GPU : un fichier encode, le suivant telecharge d'avance, le precedent en cours d'envoi


# ------------------------------------------------------------------ surveillance du dossier de transit
# Le 04/12, le dossier de transit (partage NFS) a disparu : chaque envoi d'un agent restait bloque sur le disque et le
# hub entier s'est fige sans un message. Il est verifie chaque minute : s'il manque ou ne repond plus, plus aucun
# fichier n'est distribue et l'en-tete l'affiche ; tout reprend seul quand il revient.
STAGING = {'ok': True, 'why': '', 'probe': None}
STAGING_TIMEOUT = 15
STAGING_EVERY = 60


def _staging_probe(box):
    try:
        if not os.path.isdir(config.STAGING_DIR):
            box['err'] = 'dossier absent'
            return
        p = os.path.join(config.STAGING_DIR, '.rh-check')
        with open(p, 'w') as f:
            f.write('ok')
        os.remove(p)
    except OSError as e:
        box['err'] = e.strerror or str(e)
    finally:
        box['done'] = True


def check_staging():
    """Ecrit et efface un petit fichier dans le dossier de transit, sans jamais bloquer : un partage reseau fige
    bloquerait ce thread pour toujours, on ne relance donc pas de test tant que le precedent n'est pas revenu."""
    prev = STAGING['probe']
    if prev is not None and not prev.get('done'):
        box = prev
    else:
        box = {}
        STAGING['probe'] = box
        threading.Thread(target=_staging_probe, args=(box,), daemon=True, name='staging-check').start()
    deadline = time.time() + STAGING_TIMEOUT
    while not box.get('done') and time.time() < deadline:
        time.sleep(0.2)
    why = '' if box.get('done') and not box.get('err') else box.get('err') or 'ne repond plus (partage reseau fige ?)'
    if why and STAGING['ok']:
        journal.error('system', 'dossier de transit %s : %s ; plus aucun fichier distribue' % (config.STAGING_DIR, why))
    elif not why and not STAGING['ok']:
        journal.info('system', 'dossier de transit de nouveau disponible : la file reprend')
    STAGING.update(ok=not why, why=why)
    return STAGING['ok']


def staging_loop():
    while True:
        try:
            check_staging()
        except Exception as e:
            print('staging_loop :', e, flush=True)
        time.sleep(STAGING_EVERY)


def staging_alert():
    if STAGING['ok']:
        return None
    return ('Dossier de transit %s indisponible (%s) : aucun fichier n\'est distribué. Vérifiez le partage ; '
            'tout reprend seul quand il revient.' % (config.STAGING_DIR, STAGING['why']))


# ------------------------------------------------------------------ sauvegarde quotidienne de la base
BACKUP_KEEP = 7


def private(path):
    """La base et ses copies contiennent les cles d'API : lisibles par le seul compte du hub."""
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass            # partage reseau qui ne gere pas les droits


def backup_db():
    """Copie coherente de hub.db (API de sauvegarde de SQLite, base en service) dans DATA_DIR/backups, 7 jours."""
    d = os.path.join(config.DATA_DIR, 'backups')
    os.makedirs(d, exist_ok=True)
    dest = os.path.join(d, 'hub-%s.db' % time.strftime('%Y%m%d'))
    if os.path.exists(dest):
        return None
    tmp = dest + '.tmp'
    target = sqlite3.connect(tmp)
    try:
        private(tmp)
        db.backup_to(target)
    finally:
        target.close()
    os.replace(tmp, dest)
    for f in _backups(d)[:-BACKUP_KEEP]:
        os.remove(os.path.join(d, f))
    journal.info('system', 'sauvegarde de la base : %s' % dest)
    return dest


def _backups(d):
    """Sauvegardes de la plus ancienne a la plus recente (date du fichier : les noms hub-AAAAMMJJ et
    hub-AAAAMMJJ-HHMM ne se trient pas dans l'ordre)."""
    if not os.path.isdir(d):
        return []
    fs = [f for f in os.listdir(d) if f.startswith('hub-') and f.endswith('.db')]
    return sorted(fs, key=lambda f: (os.path.getmtime(os.path.join(d, f)), f))


RESTORE = {'ok': None, 't': 0.0, 'msg': '', 'week': None}
_TABLES = ('jobs', 'episodes', 'hosts', 'settings', 'users')


def _check_backup(path, work=None):
    """Ouvre une COPIE de la sauvegarde (jamais la base en service) et la controle : integrite SQLite, tables
    presentes, contenu coherent avec la base en service. Renvoie (True, resume) ou (False, raison)."""
    tmp = os.path.join(work or os.path.dirname(path), '.restore-test.db')
    side = (tmp, tmp + '-wal', tmp + '-shm', tmp + '-journal')
    for f in side:
        _rm(f)
    try:
        shutil.copyfile(path, tmp)
        # immutable : SQLite n'ecrit rien a cote de la copie (ni -wal ni -shm, meme pour une base en mode WAL)
        conn = sqlite3.connect('file:%s?mode=ro&immutable=1' % tmp, uri=True)
        try:
            res = conn.execute('PRAGMA integrity_check').fetchone()[0]
            if res != 'ok':
                return False, 'base abimee (%s)' % res[:120]
            names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            missing = [t for t in _TABLES if t not in names]
            if missing:
                return False, 'tables absentes : %s' % ', '.join(missing)
            counts = {t: conn.execute('SELECT COUNT(*) FROM %s' % t).fetchone()[0] for t in _TABLES}
        finally:
            conn.close()
        live = {t: db.one('SELECT COUNT(*) n FROM %s' % t)['n'] for t in ('jobs', 'episodes')}
        for t in ('jobs', 'episodes'):
            # sauvegarde d'au plus un jour : elle ne peut pas etre quasi vide si la base en service est remplie
            if live[t] >= 50 and counts[t] < live[t] * 0.5:
                return False, '%s : %d lignes dans la sauvegarde contre %d en service' % (t, counts[t], live[t])
        return True, '%d jobs, %d fichiers, %d hosts' % (counts['jobs'], counts['episodes'], counts['hosts'])
    except Exception as e:
        return False, str(e)[:200]
    finally:
        for f in side:
            _rm(f)


def restore_test():
    """Test de restauration (chaque semaine) : la derniere sauvegarde s'ouvre-t-elle et est-elle complete ? En cas
    d'echec, une sauvegarde neuve est faite tout de suite et testee a son tour. La base en service n'est jamais
    touchee."""
    d = os.path.join(config.DATA_DIR, 'backups')
    files = _backups(d)
    if not files:
        backup_db()
        files = _backups(d)
    ok, msg = _check_backup(os.path.join(d, files[-1]))
    if not ok:
        journal.error('system', 'test de restauration : %s inutilisable (%s), nouvelle sauvegarde' % (files[-1], msg))
        try:        # mise de cote : jamais reprise comme « derniere sauvegarde » ni copiee ailleurs
            os.replace(os.path.join(d, files[-1]), os.path.join(d, files[-1] + '.bad'))
        except OSError:
            pass
        fresh = os.path.join(d, 'hub-%s.db' % time.strftime('%Y%m%d-%H%M'))
        target = sqlite3.connect(fresh + '.tmp')
        try:
            private(fresh + '.tmp')
            db.backup_to(target)
        finally:
            target.close()
        os.replace(fresh + '.tmp', fresh)
        ok2, msg2 = _check_backup(fresh)
        msg = '%s ; nouvelle sauvegarde %s : %s' % (msg, os.path.basename(fresh), 'bonne (%s)' % msg2 if ok2 else msg2)
        if ok2:
            journal.warn('system', 'test de restauration : ' + msg)
    else:
        journal.info('system', 'test de restauration : %s OK (%s)' % (files[-1], msg))
    RESTORE.update(ok=ok, t=time.time(), msg=msg)
    return ok, msg


def restore_alert():
    if RESTORE['ok'] is False:
        return 'Le dernier test de restauration de la sauvegarde a échoué : %s.' % RESTORE['msg']
    return None


COPY = {'fails': 0, 'day': '', 'last_ok': 0.0, 'msg': '', 'alerted': ''}


def _copy_state(save=False):
    f = os.path.join(config.DATA_DIR, 'backup-copy.json')
    if save:
        try:
            with open(f + '.tmp', 'w') as fh:
                json.dump(COPY, fh)
            os.replace(f + '.tmp', f)
        except OSError:
            pass
    elif not COPY['day']:
        try:
            COPY.update(json.load(open(f)))
        except (OSError, ValueError):
            pass


def copy_backup(now=None):
    """Copie de la derniere sauvegarde vers un second support (backup_copy.dir : partage NFS du Synology monte dans
    le conteneur). La copie est verifiee (comme le test de restauration) avant d'effacer quoi que ce soit ; on en
    garde backup_copy.keep. Une fois par jour ; apres 2 jours d'echec, alerte WhatsApp. Renvoie (ok, message) ou None
    si rien n'est regle ou si la copie du jour est deja faite."""
    c = db.get_settings().get('backup_copy') or {}
    dest_dir = (c.get('dir') or '').strip()
    if not dest_dir:
        return None
    _copy_state()
    now = now or time.time()
    day = time.strftime('%Y-%m-%d', time.localtime(now))
    if COPY['day'] == day and COPY['msg'] == 'ok':
        return None
    keep = max(1, int(c.get('keep') or 4))
    d = os.path.join(config.DATA_DIR, 'backups')
    try:
        files = _backups(d)
        if not files:
            raise OSError('aucune sauvegarde locale')
        src = os.path.join(d, files[-1])
        if not os.path.isdir(dest_dir):
            raise OSError('dossier %s absent (partage non monte ?)' % dest_dir)
        dest = os.path.join(dest_dir, files[-1])
        shutil.copyfile(src, dest + '.tmp')
        private(dest + '.tmp')
        ok, why = _check_backup(dest + '.tmp', work=d)       # relue depuis le partage, testee en local
        if not ok:
            _rm(dest + '.tmp')
            raise OSError('copie illisible : %s' % why)
        os.replace(dest + '.tmp', dest)
        old = sorted((f for f in os.listdir(dest_dir) if f.startswith('hub-') and f.endswith('.db')),
                     key=lambda f: (os.path.getmtime(os.path.join(dest_dir, f)), f))
        for f in old[:-keep]:       # seulement maintenant que la nouvelle copie est verifiee
            _rm(os.path.join(dest_dir, f))
        COPY.update(fails=0, day=day, last_ok=now, msg='ok')
        _copy_state(save=True)
        journal.info('system', 'sauvegarde copiee vers %s (%s, %d gardees)' % (dest_dir, why, min(keep, len(old))))
        return True, why
    except Exception as e:
        msg = str(e)[:200]
        if COPY['day'] != day or COPY['msg'] == 'ok':
            COPY['fails'] += 1          # un echec compte une fois par jour
        COPY.update(day=day, msg=msg)
        if COPY['fails'] >= 2 and COPY['alerted'] != day:
            COPY['alerted'] = day
            from . import notify
            notify.send('backup-copy-%s' % day, notify.fmt('💾', 'Sauvegarde', '🔴', 'Copie vers le Synology en échec',
                        '%d jours de suite : %s' % (COPY['fails'], msg)))
        _copy_state(save=True)
        journal.error('system', 'copie de la sauvegarde impossible : %s' % msg)
        return False, msg


def copy_alert():
    c = db.get_settings().get('backup_copy') or {}
    if c.get('dir') and COPY['fails'] >= 2:
        return 'Copie de la sauvegarde vers le Synology en échec depuis %d jours : %s.' % (COPY['fails'], COPY['msg'])
    return None


def backup_loop():
    while True:
        try:
            backup_db()
        except Exception as e:
            journal.error('system', 'sauvegarde de la base impossible : %s' % e)
        try:
            copy_backup()
        except Exception as e:
            journal.error('system', 'copie de la sauvegarde impossible : %s' % e)
        try:
            lt = time.localtime()
            week = time.strftime('%G-%V', lt)
            if lt.tm_wday == 6 and lt.tm_hour >= 5 and RESTORE['week'] != week:     # dimanche matin
                RESTORE['week'] = week
                ok, msg = restore_test()
                if not ok:
                    from . import notify
                    notify.send('restore-%s' % week, notify.fmt('💾', 'Sauvegarde', '🔴',
                                'Test de restauration en échec', msg[:300]))
        except Exception as e:
            journal.error('system', 'test de restauration impossible : %s' % e)
        time.sleep(3600)


HOLD_S = 6 * 3600
HOLD_MSG = 'en attente du torrent : fichier encore partage (lien physique), la place ne serait pas liberee'


def hardlinked(rel):
    """Fichier de la bibliotheque qui a d'autres noms sur le disque (lien physique) : en general la copie d'un torrent
    encore en partage. Le remplacement ne toucherait pas cette copie (le partage continue), mais la place ne serait
    liberee qu'au retrait du torrent : on attend ce retrait."""
    try:
        return os.stat(library.abs_path(rel)).st_nlink > 1
    except OSError:
        return False


def held():
    """Fichiers en attente du retrait de leur torrent."""
    return db.one('SELECT COUNT(*) n FROM jobs WHERE status=? AND hold_until>?', ('queued', time.time()))['n']


WINDOW = 20         # repartition : choix parmi les 20 premiers fichiers de la file
_SPEED = {'t': 0, 'cls': {}}


def busy_seconds(rows):
    """Temps pendant lequel au moins un fichier etait en cours, pour des couples (debut, fin) : depuis l'agent 1.19.0,
    un PC telecharge et envoie pendant qu'il encode ; additionner les durees compterait deux fois le meme temps."""
    total, end = 0.0, 0.0
    for a, b in sorted((a, b) for a, b in rows if a and b and b > a):
        if b > end:
            total += b - max(a, end)
            end = b
    return total


def host_speed_class(host_id, c=None):
    """'fast', 'slow' ou '' : debit d'un host (Go de source traites par heure, transferts compris) compare aux
    autres, sur les 7 derniers jours. Un host a distance au reseau lent ressort lent, comme un vieux GPU."""
    now = time.time()
    if now - _SPEED['t'] > 600:
        q = (c.execute if c else lambda sql, a: db.q(sql, a))
        by = {}
        for r in q("SELECT host_id, gpu, src_size, started, finished FROM jobs WHERE status='done' "
                   "AND finished>? AND started IS NOT NULL", (now - 7 * 86400,)):
            by.setdefault(r['host_id'], {}).setdefault(r['gpu'], []).append(r)
        rates = {}
        for h, gpus in by.items():
            t = sum(busy_seconds([(r['started'], r['finished']) for r in g]) for g in gpus.values())
            if t and sum(map(len, gpus.values())) >= 5:
                rates[h] = sum(r['src_size'] or 0 for g in gpus.values() for r in g) / t
        cls = {}
        if len(rates) >= 2:
            vals = sorted(rates.values())
            med = vals[len(vals) // 2] if len(vals) % 2 else (vals[len(vals) // 2 - 1] + vals[len(vals) // 2]) / 2
            for h, r in rates.items():
                cls[h] = 'fast' if r >= med * 1.4 else 'slow' if r <= med / 1.4 else ''
        _SPEED.update(t=now, cls=cls)
    return _SPEED['cls'].get(host_id, '')


def _pick(cands, speed):
    """Fichier a donner : le premier de la file, sauf qu'un host rapide prend le plus gros et un host lent le plus
    petit des WINDOW premiers. Un fichier passe en tete (urgent) part toujours en premier."""
    if cands[0][0]['urgent'] or not speed:
        return cands[0]
    key = lambda je: je[0]['src_size'] or 0  # noqa: E731
    return max(cands, key=key) if speed == 'fast' else min(cands, key=key)


def _is_remote(host):
    try:
        return bool(json.loads(host['policy'] or '{}').get('remote'))
    except (ValueError, TypeError, IndexError, KeyError):
        return False


# debit video d'une source deja raisonnable, par hauteur d'image (kbit/s) : au-dela, le reencodage fait gagner gros
_REF_KBPS = ((576, 1500), (720, 2500), (1080, 4500), (100000, 12000))


def transfer_value(j, e):
    """Place gagnee attendue par octet transfere, en indice relatif : debit de la source rapporte a un debit
    raisonnable pour sa definition, divise par deux pour une source deja HEVC ou AV1. Sert a donner aux hosts a
    distance (chaque Mo passe par la ligne de la maison) les fichiers qui rapportent le plus."""
    p = json.loads(e['probe'] or '{}')
    dur = p.get('duration') or 0
    if not dur:
        return 1.0
    kbps = (j['src_size'] or 0) * 8 / dur / 1000
    h = p.get('height') or 1080
    ref = next(k for hh, k in _REF_KBPS if h <= hh + 8)
    v = kbps / ref
    if (e['codec'] or '') in ('hevc', 'h265') or e['codec'] in config.AV1_CODECS:
        v /= 2
    return v


QUEUE_ORDERS = ('order', 'biggest')


def order_sql(s=None):
    """Ordre de passage de la file : un fichier urgent (passe en tete) d'abord, puis l'ordre de mise en file, ou les
    plus gros fichiers d'abord (reglage queue_order)."""
    s = s or db.get_settings()
    return 'urgent DESC, src_size DESC, id' if s.get('queue_order') == 'biggest' else 'urgent DESC, batch, id'


def claim(host, gpu, ahead=False):
    """Reserve atomiquement le plus ancien episode en attente pour (hote, gpu). Un seul agent peut gagner.
    ahead (agent >= 1.15.0) : l'agent telecharge le fichier suivant et envoie le precedent pendant qu'il encode ;
    jusqu'a AHEAD_MAX jobs par GPU au lieu d'un seul."""
    s = db.get_settings()
    if not host['enabled'] or not STAGING['ok']:
        return None
    # file en pause ou hors des horaires « disques fragiles » : seuls les essais demandes a la main passent ; pool en
    # reconstruction : rien
    if disks.pool_hold(s):
        return None
    only_trial = bool(s['paused'] or disks.hold(s))
    if only_trial and not trials():
        return None
    if str(gpu) not in json.loads(host['gpus_enabled'] or '[]'):
        return None
    with db.tx() as c:
        if disks.fragile(s) and disks.reading(c):      # disques fragiles : un seul fichier lu a la fois
            return None
        busy = c.execute("SELECT COUNT(*) FROM jobs WHERE host_id=? AND gpu=? AND status IN %s" % RUNNING_SQL,
                         (host['id'], str(gpu))).fetchone()[0]
        if busy >= (AHEAD_MAX if ahead else 1):
            return None
        max_bytes, max_h = _limits(host)
        now = time.time()
        # fichier repris apres une erreur de ce host : il l'evite une heure, s'il y a une autre machine en ligne
        others = c.execute('SELECT 1 FROM hosts WHERE enabled=1 AND id!=? AND last_seen>?',
                           (host['id'], now - 45)).fetchone()
        sql = "SELECT * FROM jobs WHERE status='queued' AND NOT COALESCE(hold_until,0) > ?"
        args = [now]
        if others:
            sql += ' AND NOT (avoid_host IS ? AND avoid_until > ?)'
            args += [host['id'], now]
        if only_trial:
            sql += ' AND trial=1'
        if max_bytes:       # host limite (PC a distance...) : les fichiers trop gros restent aux autres hosts
            sql += ' AND src_size <= ?'
            args.append(max_bytes)
        # les WINDOW premiers fichiers de la file, dans l'ordre ; un fichier passe en tete (urgent) part en premier
        rows = c.execute(sql + ' ORDER BY ' + order_sql(s) + ' LIMIT ?', args + [WINDOW * 3]).fetchall()
        cands = []
        for j in rows:
            e = c.execute('SELECT size,mtime,probe,codec FROM episodes WHERE path=?', (j['path'],)).fetchone()
            if not e or (e['size'], e['mtime']) != (j['src_size'], j['src_mtime']):
                c.execute("UPDATE jobs SET status='canceled',error=?,finished=? WHERE id=?",
                          ('source modifiee ou absente, relancer', time.time(), j['id']))
                continue
            if max_h and _too_big(json.loads(e['probe'] or '{}'), max_h):
                continue
            if s.get('hardlink_wait', True) and hardlinked(j['path']):
                c.execute('UPDATE jobs SET hold_until=?,error=? WHERE id=?', (now + HOLD_S, HOLD_MSG, j['id']))
                journal.info('queue', 'job %d en attente : %s (%s)' % (j['id'], HOLD_MSG, j['path']))
                continue
            cands.append((j, e))
            if len(cands) >= WINDOW:
                break
        if not cands:
            return None
        if _is_remote(host) and not cands[0][0]['urgent']:
            # host a distance : le fichier qui rapporte le plus de place par Mo transfere parmi les WINDOW premiers
            j, e = max(cands, key=lambda je: transfer_value(*je))
        else:
            j, e = _pick(cands, host_speed_class(host['id'], c))
        token = secrets.token_hex(8)
        c.execute("UPDATE jobs SET status='claimed',host_id=?,gpu=?,started=?,lease_until=?,attempts=attempts+1,"
                  "progress=0,phase='',speed='',error='',vmaf_pc=NULL,claim_token=? WHERE id=?",
                  (host['id'], str(gpu), now, now + s['lease_s'], token, j['id']))
        probe = json.loads(e['probe'] or '{}')
        dur = probe.get('duration') or 0
        kbps = int(j['src_size'] * 8 / dur / 1000 * 0.9) if dur else 0     # debit video approximatif de la source
        if e['codec'] in config.AV1_CODECS:
            kbps = 0    # AV1 -> HEVC : pas de plafond de debit, le fichier peut grossir (limite verifiee au retour)
        journal.info('queue', 'job %d reserve par %s (GPU %s) : %s' % (j['id'], host['name'], gpu, j['path']))
        movie = library.is_movie(j['path'])
        return {'id': j['id'], 'path': j['path'], 'series': j['series'], 'size': j['src_size'],
                # chemin relatif a la racine des films ou des series : un agent qui voit le partage des medias
                # lit la source directement au lieu de la telecharger (agent >= 1.10.0)
                'kind': 'movie' if movie else 'series',
                # disques fragiles : pas de lecture directe, elle durerait tout l'encodage et echapperait au plafond
                'rel': '' if disks.fragile(s) else j['path'][len(config.MOVIE_PREFIX):] if movie else j['path'],
                'duration': probe.get('duration', 0), 'quality': quality_for(j['series'], s, j['better']), 'video_kbps': kbps, 'token': token,
                'audio_compat': s.get('audio_compat') or {},
                # note de qualite mesuree par le PC (agent >= 1.20.0) ; absente, le hub la mesure a l'arrivee
                **({'vmaf': {'seconds': vmaf.conf().get('seconds')}} if vmaf.ask_pc(j, host) else {})}


def owns(j, host_id, token):
    """Le job appartient-il encore a ce worker ? Le jeton distingue deux reservations du meme job par le meme
    hote (bail expire puis job repris par un autre GPU de la machine). Sans jeton (ancien agent) : hote seul."""
    if not j or (host_id is not None and j['host_id'] != host_id):
        return False
    return not token or not j['claim_token'] or token == j['claim_token']


def progress(job_id, host_id, pct, phase, speed, token=None):
    """Heartbeat d'un job : renouvelle le bail. Retourne True si l'annulation est demandee
    (ou si le job ne lui appartient plus : le worker doit alors s'arreter)."""
    with db.tx() as c:      # lecture et ecriture ensemble : un envoi qui se termine ne doit pas etre ecrase
        j = c.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not owns(j, host_id, token) or j['status'] not in RUNNING:
            return True
        status = 'uploading' if phase == 'upload' else 'encoding'
        labels = {'download': 'telechargement de la source', 'ready': 'source prete, en attente du GPU',
                  'encode': 'encodage en cours',
                  'check': 'controle du decodage', 'upload': 'envoi du resultat'}
        if j['phase'] != phase and phase in labels:
            journal.info('queue', 'job %d : %s (%s)' % (job_id, labels[phase], j['path'].rsplit('/', 1)[-1]))
        c.execute('UPDATE jobs SET status=?,progress=?,phase=?,speed=?,lease_until=? WHERE id=?',
                  (status, pct, phase, speed, time.time() + db.get_settings()['lease_s'], job_id))
        return bool(j['cancel'])


def set_quality(job_id, host_id, token, score):
    """Note VMAF mesuree par le PC, avant l'envoi. False si le job ne lui appartient plus."""
    with db.tx() as c:
        j = c.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not owns(j, host_id, token) or j['status'] not in RUNNING:
            return False
        c.execute('UPDATE jobs SET vmaf_pc=? WHERE id=?', (score, job_id))
        return True


def _record_permanent_failure(j, reason):
    row = db.one('SELECT issues FROM episodes WHERE path=?', (j['path'],))
    if row:
        issues = [i for i in json.loads(row['issues']) if i.get('src') != 'encode']
        issues.append({'src': 'encode', 'msg': reason})
        db.run('UPDATE episodes SET bad=1,issues=? WHERE path=?', (json.dumps(issues), j['path']))


def fail(job_id, host_id, reason, final=False, token=None, requeue=False, skip=False):
    """Echec cote agent : remise en file tant qu'il reste des tentatives, sinon echec definitif."""
    with db.tx():       # le reaper et l'agent peuvent signaler le meme job en meme temps
        _fail(job_id, host_id, reason, final, token, requeue, skip)


FREE_RETRIES = 3     # reprises sans penalite apres une erreur de machine (pilote, reseau), par fichier


def _fail(job_id, host_id, reason, final, token, requeue=False, skip=False):
    j = db.one('SELECT * FROM jobs WHERE id=?', (job_id,))
    # Un job deja recu ('verifying') appartient au hub : un echec signale par l'agent (reponse a l'envoi perdue,
    # par exemple) ne doit ni effacer le fichier en cours de verification ni remettre le job en file.
    if not owns(j, host_id, token) or j['status'] not in RUNNING:
        return
    if skip and not j['cancel']:
        # l'agent juge le fichier impossible a reencoder sans perte (Dolby Vision sans repli HDR10, agent >= 1.12.0) :
        # ni erreur ni fichier defectueux, l'original est garde et le fichier n'est plus propose
        return _skip(job_id, j, reason)
    if j['cancel'] == 2:     # interrompu pour laisser passer un fichier force : retour en tete, sans penalite
        journal.info('queue', 'job %d interrompu pour un fichier force, remis en file (%s)' % (
            job_id, j['path'].rsplit('/', 1)[-1]))
        db.run("UPDATE jobs SET status='queued',host_id=NULL,gpu=NULL,progress=0,phase='',speed='',cancel=0,"
               "attempts=MAX(attempts-1,0),error='interrompu pour un fichier force' WHERE id=?", (job_id,))
    elif j['cancel'] == 3:   # interrompu pour la mise a jour de l'agent : remis en file, sans penalite
        journal.info('queue', 'job %d interrompu pour la mise a jour de l agent, remis en file (%s)' % (
            job_id, j['path'].rsplit('/', 1)[-1]))
        db.run("UPDATE jobs SET status='queued',host_id=NULL,gpu=NULL,progress=0,phase='',speed='',cancel=0,"
               "attempts=MAX(attempts-1,0),error='interrompu pour la mise a jour de l agent' WHERE id=?", (job_id,))
    elif j['cancel'] == 4:   # la machine s'est reinstallee (VM non persistante redemarree) : sans penalite
        journal.info('queue', 'job %d repris : sa machine a redemarre, remis en file (%s)' % (
            job_id, j['path'].rsplit('/', 1)[-1]))
        db.run("UPDATE jobs SET status='queued',host_id=NULL,gpu=NULL,progress=0,phase='',speed='',cancel=0,"
               "attempts=MAX(attempts-1,0),error='machine redemarree' WHERE id=?", (job_id,))
    elif requeue and not j['cancel']:   # rendu par l'agent (conditions de travail) : sans penalite
        journal.info('queue', 'job %d rendu par son host (%s), remis en file (%s)' % (
            job_id, reason, j['path'].rsplit('/', 1)[-1]))
        db.run("UPDATE jobs SET status='queued',host_id=NULL,gpu=NULL,progress=0,phase='',speed='',cancel=0,"
               "attempts=MAX(attempts-1,0),error=? WHERE id=?", ('rendu : ' + reason, job_id))
    elif j['cancel']:
        journal.info('queue', 'job %d annule (%s)' % (job_id, j['path'].rsplit('/', 1)[-1]))
        db.run("UPDATE jobs SET status='canceled',finished=?,error='annule' WHERE id=?", (time.time(), job_id))
    elif not final and cause_of(reason) in ('gpu', 'network') and (j['free_retries'] or 0) < FREE_RETRIES:
        # erreur de la machine (pilote plante, reseau coupe, PC eteint) et non du fichier : il repart sur une autre
        # machine sans compter de tentative ; ce host l'evite pendant une heure
        journal.warn('queue', 'job %d (%s) : %s -> repart sur une autre machine (erreur passagere, sans penalite)' % (
            job_id, j['path'].rsplit('/', 1)[-1], reason))
        db.run("UPDATE jobs SET status='queued',host_id=NULL,gpu=NULL,progress=0,phase='',speed='',cancel=0,"
               "attempts=MAX(attempts-1,0),free_retries=free_retries+1,avoid_host=?,avoid_until=?,error=? WHERE id=?",
               (j['host_id'], time.time() + 3600, 'repris ailleurs : ' + reason, job_id))
    elif not final and j['attempts'] < db.get_settings()['max_attempts']:
        journal.warn('queue', 'job %d (%s) : %s -> remis en file (tentative %d/%d)' % (
            job_id, j['path'].rsplit('/', 1)[-1], reason, j['attempts'], db.get_settings()['max_attempts']))
        db.run("UPDATE jobs SET status='queued',host_id=NULL,gpu=NULL,error=?,progress=0,phase='' WHERE id=?",
               ('tentative %d : %s' % (j['attempts'], reason), job_id))
    else:
        journal.error('queue', 'job %d (%s) ECHEC DEFINITIF : %s' % (job_id, j['path'].rsplit('/', 1)[-1], reason))
        db.run("UPDATE jobs SET status='failed',error=?,finished=? WHERE id=?", (reason, time.time(), job_id))
        _record_permanent_failure(j, reason)


# ------------------------------------------------------------------ echecs (onglet Echecs)
# cause -> (libelle, conseil, motifs cherches dans le message d'erreur) ; la premiere cause qui correspond gagne
CAUSES = [
    ('damaged', 'Source abîmée : à remplacer', "Le fichier d'origine est abîmé (son qui s'arrête avant la fin, "
     "fichier plus court qu'annoncé, illisible). Relancer ne changera rien. Il est signalé à Leanarr, qui choisit une "
     "autre version et le remplace ; le hub contrôle ensuite le nouveau fichier.",
     # image d'origine illisible au decodage (ALF S02 : « Invalid NAL unit », « broken header »)
     ('source abimee', 'invalid nal unit', 'broken header', 'missing mandatory atoms', 'decode error rate',
      'invalid frame dimensions 0x0')),
    ('gpu', 'GPU ou pilote', "L'encodeur matériel a refusé de démarrer : vérifiez le pilote et l'état du GPU dans "
     "l'onglet Hosts. Relancez une fois le host réparé.",
     ('nvenc', 'cuda', 'cuinit', 'nvidia', 'qsv', 'vaapi', 'amf', 'no capable devices', 'out of memory', 'openencodesession',
      'device creation failed', 'driver')),
    ('disk', 'Espace disque', "Un agent manquait de place pour la source et le résultat. Libérez de l'espace "
     "puis relancez.", ('espace disque', 'no space left')),
    ('source', 'Source absente ou modifiée', "Le fichier a été déplacé, remplacé ou supprimé pendant l'encodage "
     "(Sonarr/Radarr, par exemple). Relancez : le hub reprendra la version actuelle.",
     ('original introuvable', 'original modifie', 'source introuvable', 'http error 404', 'http error 410')),
    ('check', 'Résultat refusé à la vérification', "Le fichier encodé ne correspondait pas à l'original (durée, "
     "pistes, langues) ou ne se décodait pas. Souvent une source abîmée : regardez le fichier avant de relancer.",
     ('duree differente', 'nombre de pistes', 'langues audio', 'langues des sous-titres', 'n est pas en hevc', 'erreur au decodage du resultat',
      'illisible par ffprobe')),
    ('name', 'Fichier déjà présent', "Un fichier du même nom existe déjà à côté de l'original. Retirez le doublon "
     "puis relancez.", ('meme nom existe deja',)),
    ('network', 'Agent ou réseau', "L'agent a disparu en cours de route (machine éteinte, veille, réseau coupé). "
     "Ces échecs se relancent en général sans souci.",
     ('injoignable', 'bail expire', 'timed out', 'timeout', 'connection', 'urlopen', 'remote end', 'reset by peer',
      'hote supprime', 'broken pipe')),
    ('hub', 'Hub', "Erreur du hub lui-même (redémarrage pendant une vérification, par exemple). Relancez.",
     ('erreur interne', 'fichier encode perdu', 'redemarrage du serveur')),
    ('ffmpeg', 'Erreur ffmpeg', "ffmpeg a échoué pour une autre raison : le message ci-dessous dit laquelle. "
     "Une source abîmée ou un format exotique en est souvent la cause.", ('ffmpeg',)),
    ('other', 'Autre', 'Voir le message de chaque fichier et le journal.', ()),
]
CAUSE_INFO = {k: (label, hint) for k, label, hint, _ in CAUSES}


def cause_of(error):
    e = (error or '').lower()
    for key, _, _, words in CAUSES:
        if key == 'damaged' and 'du resultat' in e and not e.startswith('source abimee'):
            continue                    # erreur de decodage du fichier encode, pas de l'original
        if any(w in e for w in words):
            return key
    return 'other'


_OPEN_FAILURES = ("SELECT * FROM jobs j WHERE status='failed' AND dismissed=0 "
                  "AND id=(SELECT MAX(id) FROM jobs WHERE path=j.path)")
_EP_TAG = re.compile(r'[Ss](\d{1,3})[ ._-]?[Ee](\d{1,4})')


def _ep_key(path):
    """(dossier, saison, episode) d'un fichier de serie ; (dossier du film,) pour un film ; None sinon."""
    folder = path.rsplit('/', 1)[0] if '/' in path else ''
    if library.is_movie(path):
        return (folder,)
    m = _EP_TAG.search(path.rsplit('/', 1)[-1])
    return (path.split('/', 1)[0], int(m.group(1)), int(m.group(2))) if m else None


def _replaced():
    """Cles des episodes / films presents dans la bibliotheque."""
    return {_ep_key(r['path']) for r in db.q('SELECT path FROM episodes')} - {None}


def open_failures():
    """Echecs a traiter : dernier job de chaque fichier en echec definitif, ni relance ni ecarte depuis. Un echec dont
    le fichier a disparu parce que Sonarr / Radarr l'a remplace par une autre version (meme episode, nouveau nom) ne
    se relance plus et n'est plus a traiter : le nouveau fichier a sa propre vie (hub 1.41.0 : 22 Blacklist S01
    refaits ainsi restaient en echec). Un fichier disparu sans remplacant reste affiche (« fichier disparu »)."""
    rows = db.q(_OPEN_FAILURES + ' ORDER BY finished DESC')
    known = {r['path'] for r in db.q("SELECT path FROM episodes WHERE path IN "
                                     "(SELECT path FROM jobs WHERE status='failed' AND dismissed=0)")}
    if all(r['path'] in known for r in rows):
        return rows
    present = _replaced()
    return [r for r in rows if r['path'] in known or _ep_key(r['path']) not in present]


def failures_count():
    return len(open_failures())


def retry_failures(ids, front=False):
    """Relance des echecs (ids de jobs) ; renvoie le nombre remis en file."""
    return sum(1 for i in ids if retry_job(int(i), front))


def dismiss_failures(ids):
    """Ecarte des echecs de l'onglet (le fichier reste marque defectueux dans la bibliotheque)."""
    ids = [int(i) for i in ids]
    with db.tx() as c:
        return sum(c.execute("UPDATE jobs SET dismissed=1 WHERE id=? AND status='failed' AND dismissed=0",
                             (i,)).rowcount for i in ids)


def reaper_loop():
    while True:
        try:
            for j in db.q("SELECT id,host_id FROM jobs WHERE status IN %s AND lease_until < ?" % RUNNING_SQL,
                          (time.time(),)):
                fail(j['id'], j['host_id'], 'agent injoignable (bail expire)')
            n = getattr(reaper_loop, 'n', 0) + 1
            reaper_loop.n = n
            if n % 30 == 1:     # toutes les 10 minutes
                clean_chunks()
        except Exception as e:
            print('[reaper]', e, flush=True)
        time.sleep(20)


# ------------------------------------------------------------------ verification et remplacement
def upload_part(job_id):
    """Fichier temporaire propre a un envoi : deux envois du meme job (bail expire puis job repris) n'ecrivent
    jamais dans le meme fichier."""
    return os.path.join(config.STAGING_DIR, '%d.%s.mkv.part' % (job_id, secrets.token_hex(6)))


def chunk_part(job_id, token):
    """Fichier d'un envoi en morceaux : propre a la reservation (jeton), il survit d'un morceau a l'autre et
    a un redemarrage du hub, pour que l'agent reprenne ou il en etait."""
    tag = hashlib.sha256(str(token or '').encode()).hexdigest()[:12]
    return os.path.join(config.STAGING_DIR, '%d.%s.chunks' % (job_id, tag))


def chunk_size(path):
    try:
        return os.path.getsize(path)
    except OSError:
        return 0


def clean_chunks():
    """Efface les envois en morceaux abandonnes (job fini, repris ailleurs, ou reservation remplacee)."""
    try:
        names = os.listdir(config.STAGING_DIR)
    except OSError:
        return
    for f in names:
        if not f.endswith('.chunks'):
            continue
        try:
            job_id = int(f.split('.', 1)[0])
        except ValueError:
            continue
        j = db.one('SELECT status,claim_token FROM jobs WHERE id=?', (job_id,))
        if not j or j['status'] not in RUNNING or chunk_part(job_id, j['claim_token']) != os.path.join(config.STAGING_DIR, f):
            _rm(os.path.join(config.STAGING_DIR, f))


def accept_upload(job_id, host_id, token, part):
    """Fin d'un envoi : si le job appartient toujours a cet agent, le fichier recu devient le resultat a verifier.
    Le controle et le passage en 'verifying' se font d'un bloc : pendant un long envoi, le bail a pu expirer et le
    job etre repris ailleurs. Retourne False si le resultat est refuse (le fichier recu est alors efface)."""
    with db.tx() as c:
        j = c.execute('SELECT * FROM jobs WHERE id=?', (job_id,)).fetchone()
        if not owns(j, host_id, token) or j['status'] not in RUNNING:
            _rm(part)
            return False
        os.replace(part, staging_path(job_id))
        c.execute("UPDATE jobs SET status='verifying',progress=100,phase='verification',out_size=? WHERE id=?",
                  (os.path.getsize(staging_path(job_id)), job_id))
    _verify_q.put(job_id)
    return True


PLAY_RETRY_S = 120          # fichier en cours de lecture dans Jellyfin : nouvel essai toutes les 2 min
PLAY_MAX_WAIT_S = 6 * 3600  # au-dela, la session Jellyfin est sans doute restee ouverte : on remplace
_PLAY_WAIT = {}             # job -> debut de l'attente


def verify_loop():
    while True:
        job_id = _verify_q.get()
        later = False
        try:
            disks.wait_turn()
            later = finalize(job_id) == 'later'
        except Exception as e:
            _fail_final(job_id, 'erreur interne a la verification : %s' % e)
        finally:
            if later:       # le fichier verifie attend la fin de la lecture : on le garde
                t = threading.Timer(PLAY_RETRY_S, _verify_q.put, args=(job_id,))
                t.daemon = True
                t.start()
            else:
                _PLAY_WAIT.pop(job_id, None)
                _rm(staging_path(job_id))
                _rm(staging_path(job_id, True))


def _wait_playback(job_id, j):
    """Quelqu'un regarde ce fichier dans Jellyfin : on ne le remplace pas sous ses yeux."""
    start = _PLAY_WAIT.get(job_id)
    if start and time.time() - start > PLAY_MAX_WAIT_S:
        journal.warn('replace', 'job %d : lecture Jellyfin ouverte depuis plus de %d h, remplacement quand meme' % (
            job_id, PLAY_MAX_WAIT_S // 3600))
        return False
    try:
        playing = bandwidth.is_playing(j['path'])
    except Exception:
        playing = None
    if not playing:
        return False
    if not start:
        _PLAY_WAIT[job_id] = time.time()
        journal.info('replace', 'job %d (%s) : en cours de lecture dans Jellyfin, remplacement a la fin de la '
                     'lecture' % (job_id, j['path'].rsplit('/', 1)[-1]))
        db.run("UPDATE jobs SET phase='en lecture' WHERE id=?", (job_id,))
    return True


def _fail_final(job_id, reason):
    j = db.one('SELECT * FROM jobs WHERE id=?', (job_id,))
    if j and j['status'] == 'verifying':
        journal.error('replace', 'job %d (%s) refuse a la verification : %s -> l original est conserve' % (
            job_id, j['path'].rsplit('/', 1)[-1], reason))
        db.run("UPDATE jobs SET status='failed',error=?,finished=? WHERE id=?", (reason, time.time(), job_id))
        _record_permanent_failure(j, reason)


def retry_better(job_id, j, score):
    """Note VMAF sous le minimum : le fichier repart une fois en file avec une meilleure qualite (hub 1.50.0). Le
    second resultat est toujours mesure ; s'il est encore sous le minimum, l'original est garde."""
    why = 'VMAF %.1f trop bas : nouvel essai en meilleure qualite' % score
    journal.warn('vmaf', 'job %d (%s) : %s' % (job_id, j['path'].rsplit('/', 1)[-1], why))
    db.run("UPDATE jobs SET status='queued',host_id=NULL,gpu=NULL,progress=0,phase='',speed='',cancel=0,out_size=NULL,"
           "vmaf=NULL,better=1,attempts=MAX(attempts-1,0),error=? WHERE id=? AND status='verifying'", (why, job_id))


def _skip(job_id, j, reason):
    """Resultat valide mais sans interet : ce n'est ni une erreur ni un episode defectueux."""
    journal.warn('replace', 'job %d (%s) ignore : %s' % (job_id, j['path'].rsplit('/', 1)[-1], reason))
    db.run("UPDATE jobs SET status='skipped',error=?,finished=? WHERE id=?", (reason, time.time(), job_id))
    row = db.one('SELECT issues FROM episodes WHERE path=?', (j['path'],))
    if row:
        issues = [i for i in json.loads(row['issues']) if i.get('src') != 'skip']
        issues.append({'src': 'skip', 'msg': reason})
        db.run('UPDATE episodes SET issues=? WHERE path=?', (json.dumps(issues), j['path']))
    _series_hook(j['series'])


def _series_hook(series):
    """Hors du chemin critique : l'appel a Sonarr / Radarr ne doit jamais ralentir ni faire echouer un encodage."""
    from . import notify, radarr, sonarr
    notify.finished_candidate(series)
    if library.is_movie(series):
        threading.Thread(target=radarr.on_movie_progress, args=(series,), daemon=True, name='radarr-fin').start()
    else:
        threading.Thread(target=sonarr.on_series_progress, args=(series,), daemon=True, name='sonarr-fin').start()


def requeue_pending_verifications():
    """Au demarrage : un job reste en 'verifying' si le serveur s'est arrete pendant la verification."""
    for j in db.q("SELECT id FROM jobs WHERE status='verifying'"):
        if os.path.exists(staging_path(j['id'])):
            _verify_q.put(j['id'])
        else:
            _fail_final(j['id'], 'fichier encode perdu (redemarrage du serveur)')


# Codes ISO 639-2 bibliographiques et terminologiques d'une meme langue
_LANG_B = {'fre': 'fra', 'ger': 'deu', 'dut': 'nld', 'chi': 'zho', 'cze': 'ces', 'gre': 'ell', 'per': 'fas',
           'rum': 'ron', 'slo': 'slk', 'alb': 'sqi', 'arm': 'hye', 'baq': 'eus', 'bur': 'mya', 'geo': 'kat',
           'ice': 'isl', 'mac': 'mkd', 'mao': 'mri', 'may': 'msa', 'tib': 'bod', 'wel': 'cym'}


def _audio_check(sa, sb):
    """Pistes audio du resultat : celles d'origine, dans le meme ordre et les memes langues, puis eventuellement les
    pistes compatibles prevues (agent >= 1.16.0), en E-AC3. None si c'est bon, sinon la raison."""
    n, extra = sa['audio'], sb['audio'] - sa['audio']
    plan = sa.get('compat') or []
    if extra not in (0, len(plan)) or not plan and extra:
        return 'nombre de pistes audio different (%d -> %d)' % (sa['audio'], sb['audio'])
    la, lb = [same_lang(x) for x in sa['alangs']], [same_lang(x) for x in sb['alangs']]
    if lb[:n] != la or (extra and lb[n:] != [la[i] for i in plan]):
        return 'langues audio differentes'
    if extra and any(c != 'eac3' for c in (sb.get('acodecs') or [])[n:]):
        return 'piste audio compatible au mauvais format'
    return None


def _subs_out(sa, sb):
    """Sous-titres du resultat. Une piste sans nom de codec y compte, dans la limite des sous-titres ARIB de la source
    qui manquent : le ffprobe du hub ne sait pas les nommer dans un MKV."""
    return sb['subs'] + min(sb.get('unnamed_subs') or 0, max(0, (sa.get('arib') or 0) - (sb.get('arib') or 0)))


def _subs_check(sa, sb):
    """Langues des sous-titres du resultat : les memes que dans l'original. Une piste ARIB que le ffprobe du hub ne
    sait pas nommer peut manquer a la liste (voir _subs_out). None si c'est bon, sinon la raison."""
    a, b = (Counter(library.lang(x) for x in s['slangs']) for s in (sa, sb))
    if b - a or sum((a - b).values()) > _subs_out(sa, sb) - sb['subs']:
        return 'langues des sous-titres differentes'
    return None


def same_lang(code):
    """Langue d'une piste, pour comparer la source et le resultat : sans langue, « und » (indeterminee) et « zxx »
    se valent (un MP4 dit « und », le Matroska ecrit par ffmpeg n'ecrit alors aucune langue), et « fre » vaut « fra »."""
    c = str(code or '').strip().lower()
    if c in ('', 'und', 'zxx', 'mis'):
        return 'und'
    return _LANG_B.get(c, c)


def _is_mkv(path):
    """L'agent rend toujours un MKV : tout autre contenu est refuse avant d'etre ouvert par ffprobe."""
    try:
        with open(path, 'rb') as f:
            return f.read(4) == b'\x1a\x45\xdf\xa3'
    except OSError:
        return False


def finalize(job_id):
    j = db.one('SELECT * FROM jobs WHERE id=?', (job_id,))
    s = db.get_settings()
    staged = staging_path(job_id)
    src = library.abs_path(j['path'])
    try:
        st = os.stat(src)
    except OSError:
        return _fail_final(job_id, 'original introuvable')
    if st.st_size != j['src_size'] or int(st.st_mtime) != j['src_mtime']:
        return _fail_final(job_id, 'original modifie pendant l encodage')
    # un fichier troue a souvent la bonne duree : le resultat passerait les controles et l'original serait efface
    from . import pretest
    why = pretest.holes_reason(src, st)
    if why:
        return _fail_final(job_id, why)
    if not _is_mkv(staged):
        return _fail_final(job_id, 'le resultat recu n est pas un fichier Matroska')
    a, b = library.ffprobe(src), library.ffprobe(staged)
    if not a or not b:
        return _fail_final(job_id, 'fichier illisible par ffprobe')
    sa, sb = library.summarize(a), library.summarize(b)
    if abs(sa['duration'] - sb['duration']) > s['tolerance_s']:
        why = sb['duration'] < sa['duration'] and pretest.truncated(src, sa['duration'], sb['duration'],
                                                                     s['tolerance_s'])
        return _fail_final(job_id, why or 'duree differente (%.1f s -> %.1f s)' % (sa['duration'], sb['duration']))
    for label, na, nb in (('video', sa['video'], sb['video']), ('sous-titres', sa['subs'], _subs_out(sa, sb))):
        if na != nb:
            return _fail_final(job_id, 'nombre de pistes %s different (%d -> %d)' % (label, na, nb))
    bad = _audio_check(sa, sb) or _subs_check(sa, sb)
    if bad:
        return _fail_final(job_id, bad)
    # ce que contenait l'original : rien d'autre ne le dira une fois qu'il sera efface
    db.run('UPDATE jobs SET src_tracks=? WHERE id=?', (json.dumps(library.tracks(a)), job_id))
    if sb['codec'] not in config.HEVC_CODECS:
        return _fail_final(job_id, 'la video n est pas en HEVC')
    # HDR : un resultat en 8 bits ou sans transfert PQ/HLG serait lu comme du SDR (couleurs fausses)
    if sa.get('hdr') and sb.get('hdr') != sa['hdr']:
        return _fail_final(job_id, '%s perdu a l encodage (%s), l original est conserve' % (
            sa['hdr'], sb.get('hdr') or 'SDR'))
    if (sa.get('bits') or 8) > 8 and (sb.get('bits') or 8) < 10:
        return _fail_final(job_id, 'video passee de %d a %d bits, l original est conserve' % (sa['bits'], sb['bits']))
    if group_mode(j['series']) == 'never':
        return _skip(job_id, j, NEVER_MSG)
    out_size = os.path.getsize(staged)
    gain = 100.0 * (1 - out_size / st.st_size)
    if sa['codec'] in config.AV1_CODECS:
        # AV1 -> HEVC : on change de codec pour la compatibilite, un fichier plus gros est accepte jusqu'a la limite
        growth = s['av1']['max_growth_pct']
        if -gain > growth:
            return _skip(job_id, j, 'AV1 -> HEVC : le fichier grossirait de %.0f %% (limite %d %%), l original est conserve' % (
                -gain, growth))
    elif gain < s['min_gain_pct']:
        return _skip(job_id, j, 'deja compact : l encodage %s, l original est conserve' % (
            'grossirait le fichier de %.0f %%' % -gain if gain < 0 else 'ne ferait gagner que %.0f %%' % gain))

    if j['vmaf'] is None:       # deja mesure si le remplacement a attendu la fin d'une lecture
        score, keep = vmaf.check(job_id, src, staged, sa['duration'], force=bool(j['better']), pc=j['vmaf_pc'])
        if keep and not j['better'] and not j['cancel']:
            return retry_better(job_id, j, score)
        if score is not None:
            db.run('UPDATE jobs SET vmaf=? WHERE id=?', (score, job_id))
            try:
                if vmaf.wants_captures(job_id, score):
                    vmaf.captures(job_id, src, staged, sa['duration'])
            except Exception as e:      # jamais d'echec du remplacement a cause des captures
                journal.warn('vmaf', 'captures impossibles : %s' % e)
        if keep:
            return _skip(job_id, j, keep)
    if _wait_playback(job_id, j):
        return 'later'
    target_name = naming.new_name(os.path.basename(src), s['rename'])
    target = os.path.join(os.path.dirname(src), target_name)
    if os.path.exists(target) and os.path.normpath(target) != os.path.normpath(src):
        return _fail_final(job_id, 'un fichier du meme nom existe deja : ' + target_name)
    from . import originals
    mode, dest = originals.mode(s, src), originals.dest_for(j['path'])
    if mode == 'quarantine':
        originals.note(job_id, j['path'], library.rel_of(target, library.is_movie(j['path'])), dest, st.st_size)
    replace_file(src, staged, target, mode, dest)
    bandwidth.refresh(src, target)

    new_rel = library.rel_of(target, library.is_movie(j['path']))
    group = library.group_of(new_rel)    # identique pour une serie ; suit le nouveau nom d'un film pose a la racine
    nst = os.stat(target)
    sb['codec'] = 'hevc'
    db.run('DELETE FROM episodes WHERE path IN (?,?)', (j['path'], new_rel))
    db.run('INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,?,?,?,?,?)',
           (new_rel, group, nst.st_size, int(nst.st_mtime), json.dumps(sb), 'hevc'))
    db.run("UPDATE jobs SET status='done',finished=?,error='',out_size=?,out_path=?,src_codec=? WHERE id=?",
           (time.time(), nst.st_size, new_rel, sa['codec'], job_id))
    # l'identifiant Sonarr / Radarr du fichier change avec le remplacement : il sera relu (API tiers)
    db.run('DELETE FROM arr_links WHERE path IN (?,?)', (j['path'], new_rel))
    journal.info('replace', 'job %d OK : %s -> %s (%.2f -> %.2f Go, %+.0f %%), original %s' % (
        job_id, os.path.basename(j['path']), target_name, st.st_size / 1e9, nst.st_size / 1e9, -gain,
        'conserve en quarantaine' if mode == 'quarantine' else 'supprime'))
    _series_hook(group)
    from . import arrguard
    arrguard.rescan(group)


def _place(staged, tmp):
    """Pose le fichier verifie sous son nom cache a cote de l'original. Meme systeme de fichiers (staging dans la
    bibliotheque) : simple renommage, rien n'est reecrit. Sinon (EXDEV...) : copie, puis controle de la taille."""
    try:
        os.replace(staged, tmp)
        return 'renomme'
    except OSError:
        pass
    disks.copy(staged, tmp)
    if os.path.getsize(tmp) != os.path.getsize(staged):
        raise IOError('copie incomplete')
    return 'copie'


def replace_file(src, staged, target, mode, quarantine_to):
    """Pose le resultat sous un nom cache (.part, ignore par Jellyfin), renomme atomiquement,
    et seulement apres traite l'original (suppression ou quarantaine)."""
    tmp = os.path.join(os.path.dirname(target), '.' + os.path.basename(target) + '.part')
    try:
        _place(staged, tmp)
        st = os.stat(src)
        try:
            os.chown(tmp, st.st_uid, st.st_gid)
            os.chmod(tmp, st.st_mode & 0o7777)
        except (OSError, AttributeError):
            pass
    except BaseException:
        _rm(tmp)
        raise
    same = os.path.normpath(src) == os.path.normpath(target)
    if mode == 'quarantine':
        dest = quarantine_to
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        shutil.move(src, dest)
        os.replace(tmp, target)
    elif same:
        os.replace(tmp, target)
    else:
        os.replace(tmp, target)
        os.remove(src)


def quarantine_info():
    n = size = 0
    for root in library.quarantine_roots():
        for base, _, files in os.walk(root):
            for f in files:
                n += 1
                try:
                    size += os.path.getsize(os.path.join(base, f))
                except OSError:
                    pass
    return {'files': n, 'size': size}


def purge_quarantine():
    info = quarantine_info()
    for root in library.quarantine_roots():
        shutil.rmtree(root, ignore_errors=True)
    db.run('DELETE FROM originals')
    QUARANTINE.update(files=0, size=0, t=time.time(), alerted=False)
    return info


# taille de la quarantaine, mesuree en tache de fond (parcourir les dossiers a chaque rafraichissement couterait cher)
QUARANTINE = {'files': 0, 'size': 0, 't': 0.0, 'alerted': False}


def quarantine_alert():
    """Texte d'alerte si la quarantaine depasse le seuil reglable (Go), sinon ''."""
    limit = db.get_settings()['quarantine_alert_gb']
    from . import originals
    kept = originals.kept_size() if originals.days() else 0     # effaces tout seuls : rien a vider a la main
    n = QUARANTINE['files'] - (db.one('SELECT COUNT(*) n FROM originals')['n'] if kept else 0)
    size = QUARANTINE['size'] - kept
    if not limit or n <= 0 or size < limit * 1e9:
        return ''
    return 'La quarantaine occupe %.0f Go (%d fichier%s), au-delà du seuil de %d Go : videz-la dans Paramètres si les ' \
           'encodages vous conviennent.' % (size / 1e9, n, 's' if n > 1 else '', limit)


def quarantine_check():
    """Mesure la quarantaine ; une ligne au journal quand elle franchit le seuil (une seule fois par depassement)."""
    QUARANTINE.update(quarantine_info(), t=time.time())
    alert = quarantine_alert()
    if alert and not QUARANTINE['alerted']:
        journal.warn('system', alert)
    QUARANTINE['alerted'] = bool(alert)


def quarantine_loop():
    while True:
        try:
            quarantine_check()
        except Exception as e:
            journal.error('system', 'mesure de la quarantaine : %s' % e)
        time.sleep(600)


def throughput(window=6 * 3600):
    """Debit recent de la ferme (octets de source traites par seconde, tous hosts confondus), mesure sur les
    fichiers termines dans la fenetre ; None si trop peu de donnees."""
    now = time.time()
    r = db.one("SELECT COUNT(*) n, COALESCE(SUM(src_size),0) s, MIN(started) t0 FROM jobs "
               "WHERE status IN ('done','skipped') AND finished>? AND started IS NOT NULL", (now - window,))
    if not r or (r['n'] or 0) < 2 or not r['t0'] or now - r['t0'] < 600:
        return None
    return r['s'] / (now - r['t0'])


def queue_by_series(rate=None):
    """File par serie ou film, dans l'ordre de passage : fichiers, octets restants, place a gagner estimee (ratio
    mesure sur les fichiers termines, -50 % sinon) et fin estimee au rythme recent."""
    ratio = measured_ratio()
    rows = db.q("SELECT series, COUNT(*) n, "
                "SUM(CASE WHEN status='queued' THEN src_size ELSE src_size*(100-progress)/100 END) s "
                "FROM jobs WHERE status IN ('queued','claimed','encoding','uploading') GROUP BY series "
                "ORDER BY MAX(urgent) DESC, " +
                ("MAX(src_size) DESC" if db.get_settings().get('queue_order') == 'biggest' else "MIN(batch), MIN(id)"))
    out, acc = [], 0
    for r in rows:
        acc += r['s'] or 0
        out.append({'series': r['series'], 'n': r['n'], 'remaining': int(r['s'] or 0),
                    'gain_est': int((r['s'] or 0) * (1 - ratio)), 'eta_s': int(acc / rate) if rate else None})
    return out, ratio


_GAIN = {'t': 0.0, 'ratio': 0.5, 'by': {}, 'files': {}}


def measured_ratio():
    """Taille du resultat rapportee a la source, mesuree sur les fichiers termines ; 0.5 sans historique."""
    t = db.one("SELECT COALESCE(SUM(src_size),0) a, COALESCE(SUM(out_size),0) b FROM jobs "
               "WHERE status='done' AND src_size>0 AND out_size>0")
    return (t['b'] / t['a']) if t and t['a'] else 0.5


def file_gain(size, codec, probe, ratio, kept=()):
    """Place que le reencodage devrait faire gagner sur ce fichier, en octets (estimation) : la part mesuree en
    moyenne, reduite pour une source deja peu gourmande pour sa definition (meme debit de reference que
    transfer_value). 0 pour un fichier deja en HEVC ou garde tel quel."""
    if not size or not probe or (codec or '') in kept or (codec or '') in ('hevc', 'h265'):
        return 0
    g = size * max(0.0, 1 - ratio)
    dur, h = probe.get('duration') or 0, probe.get('height') or 1080
    if dur:
        ref = next(k for hh, k in _REF_KBPS if h <= hh + 8)
        g *= min(1.0, size * 8 / dur / 1000 / ref)
    return int(g)


def gain_estimates(force=False):
    """{serie ou film: octets a gagner} pour les fichiers pas encore encodes, gardee 5 min en memoire. Simple
    indication : rien n'est jamais mis en file automatiquement d'apres ce chiffre."""
    now = time.time()
    if force or now - _GAIN['t'] > 300:
        ratio = measured_ratio()
        kept = config.kept_codecs(db.get_settings())
        by, files = {}, {}
        for e in db.q('SELECT path, series, size, codec, probe FROM episodes WHERE probe IS NOT NULL'):
            g = file_gain(e['size'], e['codec'], json.loads(e['probe'] or '{}'), ratio, kept)
            if g:
                by[e['series']] = by.get(e['series'], 0) + g
                files[e['path']] = g
        _GAIN.update(t=now, ratio=ratio, by=by, files=files)
    return _GAIN


def queue_remaining():
    """Octets de source qui restent a traiter dans la file (en attente + reste des encodages en cours)."""
    r = db.one("SELECT COALESCE(SUM(CASE WHEN status='queued' THEN src_size ELSE src_size*(100-progress)/100 END),0) s "
               "FROM jobs WHERE status IN ('queued','claimed','encoding','uploading')")
    return int(r['s'] or 0)


def start_background():
    for f in ('hub.db', 'hub.db-wal', 'hub.db-shm'):
        private(os.path.join(config.DATA_DIR, f))
    d = os.path.join(config.DATA_DIR, 'backups')
    for f in _backups(d):
        private(os.path.join(d, f))
    os.makedirs(config.STAGING_DIR, exist_ok=True)
    for f in os.listdir(config.STAGING_DIR):
        if f.endswith('.part'):
            _rm(os.path.join(config.STAGING_DIR, f))
    requeue_pending_verifications()
    threading.Thread(target=verify_loop, daemon=True, name='verify').start()
    threading.Thread(target=reaper_loop, daemon=True, name='reaper').start()
    threading.Thread(target=quarantine_loop, daemon=True, name='quarantine').start()
    threading.Thread(target=staging_loop, daemon=True, name='staging').start()
    threading.Thread(target=backup_loop, daemon=True, name='backup').start()
