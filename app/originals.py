"""Originaux gardes apres remplacement (hub 1.50.0).

Avec « garder l'original en quarantaine », chaque original remplace va dans .quarantaine/originaux et est note dans la
table originals. Au bout de keep_original.days jours, il est efface tout seul, a condition que le fichier reencode
(ou une autre version du meme episode / film) soit bien en place ; sinon il reste, et le hub le signale. D'ici la, on
peut le remettre a sa place. Seuls les fichiers notes ici sont effaces : le reste de la quarantaine (fichiers abimes,
mis de cote a la main) ne l'est jamais automatiquement.

Si la place libre descend sous keep_original.min_free_gb, les plus anciens partent en avance, puis les nouveaux
originaux ne sont plus gardes : le disque ne doit pas se remplir a cause de ce filet de securite.
"""
import json
import os
import threading
import time

from . import config, db, journal, library

EVERY = 900
MIN_KEEP_S = 6 * 3600       # meme quand la place manque, un original recent reste au moins ce temps
_lock = threading.Lock()
_low = [False]


def conf(s=None):
    return (s or db.get_settings()).get('keep_original') or {}


def days(c=None):
    return max(0, int((c or conf()).get('days') or 0))


def free_bytes(path):
    """Place libre du disque qui porte path ; None si elle est illisible."""
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize
    except (OSError, AttributeError):
        return None


def mode(s, src):
    """'quarantine' ou 'replace' pour ce remplacement : le reglage, sauf si la place manque."""
    if s['replace_mode'] != 'quarantine' or not days(conf(s)):
        return s['replace_mode']        # 0 jour : quarantaine sans fin, videe a la main (comportement d'origine)
    limit = float(conf(s).get('min_free_gb') or 0) * 1e9
    free = free_bytes(os.path.dirname(src))
    if limit and free is not None and free < limit:
        purge(short=limit - free)
        free = free_bytes(os.path.dirname(src))
    low = bool(limit and free is not None and free < limit)
    if low != _low[0]:
        _low[0] = low
        if low:
            journal.warn('replace', 'moins de %.0f Go libres : les originaux ne sont plus gardes apres remplacement' % (
                limit / 1e9))
        else:
            journal.info('replace', 'assez de place : les originaux sont de nouveau gardes %d jour(s)' % days(conf(s)))
    return 'replace' if low else 'quarantine'


def dest_for(rel):
    """Emplacement libre en quarantaine : un original garde plus tot n'est jamais ecrase."""
    dest = library.quarantine_dest(rel, 'originaux')
    base, ext = os.path.splitext(dest)
    i = 1
    while os.path.exists(dest):
        i += 1
        dest = '%s (%d)%s' % (base, i, ext)
    return dest


def note(job_id, rel, new_rel, dest, size):
    """Avant le deplacement : si le hub s'arrete au milieu, la ligne sans fichier est simplement oubliee ensuite."""
    db.run('INSERT INTO originals(job_id,path,new_path,dest,size,moved) VALUES(?,?,?,?,?,?)',
           (job_id, rel, new_rel, dest, size, time.time()))


def _inside(dest):
    d = os.path.realpath(dest)
    return any(d.startswith(os.path.realpath(r) + os.sep) for r in library.quarantine_roots())


def _new_in_place(r):
    """Le fichier reencode est-il la (ou une autre version du meme episode, choisie depuis par Sonarr / Leanarr) ?"""
    from . import jobs
    key = jobs._ep_key(r['path'])
    others = [e['path'] for e in db.q('SELECT path FROM episodes WHERE series=?', (library.group_of(r['path']),))
              if key and jobs._ep_key(e['path']) == key]
    for rel in [r['new_path']] + others:
        try:
            if os.path.getsize(library.abs_path(rel)) > r['size'] * 0.03:      # pas un fichier vide ou une bande-annonce
                return True
        except OSError:
            pass
    return False


def _forget(r):
    db.run('DELETE FROM originals WHERE id=?', (r['id'],))


def purge(now=None, short=0):
    """Efface les originaux gardes depuis assez longtemps. short : octets qui manquent, les plus anciens partent alors
    en avance (jamais avant MIN_KEEP_S). Renvoie (nombre, octets) effaces."""
    now = now or time.time()
    keep = days() * 86400
    n = size = 0
    if not keep:
        return 0, 0
    with _lock:
        for r in db.q('SELECT * FROM originals ORDER BY moved'):
            age = now - r['moved']
            if age < keep and not (size < short and age >= MIN_KEEP_S):
                break               # du plus ancien au plus recent : les suivants sont plus jeunes encore
            try:
                st = os.stat(r['dest'])
            except FileNotFoundError:
                _forget(r)          # vide a la main, ou deplacement jamais fait
                continue
            except OSError:
                continue            # disque injoignable : on ne conclut rien
            if st.st_size != r['size'] or not _inside(r['dest']):
                if not r['stuck']:
                    db.run('UPDATE originals SET stuck=1 WHERE id=?', (r['id'],))
                    journal.warn('replace', 'original garde non efface (fichier inattendu) : %s' % r['dest'])
                continue
            if not _new_in_place(r):
                if not r['stuck']:
                    db.run('UPDATE originals SET stuck=1 WHERE id=?', (r['id'],))
                    journal.warn('replace', 'original garde plus longtemps, son remplacant a disparu : %s' % r['path'])
                continue
            try:
                os.remove(r['dest'])
            except OSError as e:
                journal.warn('replace', 'original garde impossible a effacer (%s) : %s' % (e.strerror or e, r['path']))
                continue
            _prune(os.path.dirname(r['dest']))
            _forget(r)
            n, size = n + 1, size + r['size']
    if n:
        journal.info('replace', '%d original(aux) efface(s) apres %s : %.1f Go liberes' % (
            n, 'manque de place' if short else '%d jour(s)' % days(), size / 1e9))
    return n, size


def _prune(d):
    """Retire les dossiers devenus vides, sans remonter au-dessus de .quarantaine/originaux."""
    tops = {os.path.join(r, 'originaux') for r in library.quarantine_roots()}
    while _inside(d) and os.path.normpath(d) not in {os.path.normpath(t) for t in tops}:
        try:
            os.rmdir(d)
        except OSError:
            return
        d = os.path.dirname(d)


def kept_size():
    return int(db.one('SELECT COALESCE(SUM(size),0) s FROM originals')['s'])


def listing(limit=200):
    c = conf()
    rows = db.q('SELECT * FROM originals ORDER BY moved DESC LIMIT ?', (limit,))
    t = db.one('SELECT COUNT(*) n, COALESCE(SUM(size),0) s, COALESCE(SUM(stuck),0) k FROM originals')
    return {'n': t['n'], 'size': t['s'], 'stuck': t['k'], 'days': days(c), 'low': _low[0],
            'files': [{'id': r['id'], 'file': r['path'].rsplit('/', 1)[-1], 'group': library.display(library.group_of(r['path'])),
                       'size': r['size'], 'moved': r['moved'], 'until': r['moved'] + days(c) * 86400 if days(c) else None,
                       'stuck': bool(r['stuck'])} for r in rows]}


def restore(oid):
    """Remet l'original a sa place et retire le fichier reencode. Renvoie son chemin ; ValueError si impossible."""
    from . import arrguard, bandwidth, jobs
    with _lock:
        r = db.one('SELECT * FROM originals WHERE id=?', (int(oid),))
        if not r:
            raise ValueError('original introuvable, il a peut-etre deja ete efface')
        src, new = library.abs_path(r['path']), library.abs_path(r['new_path'])
        try:
            ok = os.path.getsize(r['dest']) == r['size'] and _inside(r['dest'])
        except OSError:
            ok = False
        if not ok:
            raise ValueError('original introuvable en quarantaine')
        j = db.one('SELECT * FROM jobs WHERE id=?', (r['job_id'],))
        same = os.path.normpath(src) == os.path.normpath(new)
        if not same and os.path.exists(src):
            raise ValueError('un autre fichier porte deja le nom de l original')
        try:
            now_size = os.path.getsize(new)
        except OSError:
            now_size = None
        if now_size is not None and (not j or now_size != j['out_size']):
            raise ValueError('le fichier reencode a ete remplace depuis, rien n est touche')
        if db.one('SELECT 1 FROM jobs WHERE path IN (?,?) AND status IN %s' % str(config.ACTIVE), (r['path'], r['new_path'])):
            raise ValueError('ce fichier est dans la file, attendez la fin')
        a = library.ffprobe(r['dest'])
        if not a or not a.get('streams'):
            raise ValueError('original illisible, rien n est touche')
        os.makedirs(os.path.dirname(src), exist_ok=True)
        os.replace(r['dest'], src)
        if not same and now_size is not None:
            os.remove(new)
        _prune(os.path.dirname(r['dest']))
        info, st = library.summarize(a), os.stat(src)
        db.run('DELETE FROM episodes WHERE path IN (?,?)', (r['path'], r['new_path']))
        db.run('INSERT INTO episodes(path,series,size,mtime,probe,codec) VALUES(?,?,?,?,?,?)',
               (r['path'], library.group_of(r['path']), st.st_size, int(st.st_mtime), json.dumps(info), info['codec']))
        db.run('DELETE FROM arr_links WHERE path IN (?,?)', (r['path'], r['new_path']))
        _forget(r)
    if j:
        db.run('UPDATE jobs SET out_path=NULL WHERE id=?', (j['id'],))
        jobs._skip(j['id'], j, RESTORED)
    bandwidth.refresh(new, src)
    arrguard.rescan(library.group_of(r['path']))
    return r['path']


RESTORED = 'original remis en place a la demande'


def loop():
    while True:
        time.sleep(EVERY)
        try:
            purge()
        except Exception as e:
            journal.error('replace', 'originaux gardes : %s' % e)


def start_background():
    threading.Thread(target=loop, daemon=True, name='originaux').start()
