"""Fichiers abimes confies a Leanarr (hub 1.48.0).

Regle : quand un fichier est abime, un seul outil choisit et remplace, Leanarr. Le hub repere, tient la liste, ne
reencode pas, puis controle le nouveau fichier. Il ne retire rien et ne demande plus rien a Sonarr / Radarr.

Leanarr interroge la liste (GET /api/v1/damaged) : si l'un des deux est arrete, rien ne se perd. Etats d'une ligne :
  open       abime, a remplacer ; un fichier troue n'est jamais mis en file
  replacing  Leanarr s'en occupe (POST .../replacing) : aucun reencodage de cet episode / ce film. Le blocage expire
             HOLD_S apres la derniere annonce, et la ligne redevient open
  checking   Leanarr annonce le remplacement (POST .../replaced) : le hub controle le nouveau fichier
  healthy    nouveau fichier sain, blocage leve. Sinon retour a open (encore abime) ou replacing (introuvable)
  ignored    ecarte a la main dans l'interface (fausse alerte) ; closed : change ou retire sans annonce

D'ou viennent les lignes : les echecs « source abimee », le controle des trous de toute la bibliotheque (episodes.holes,
chaque fichier regarde une fois, puis a chaque changement), et le bouton « Confier a Leanarr ».
"""
import json
import os
import re
import threading
import time

from . import db, disks, journal, library, pretest, publicapi, radarr, sonarr

HOLD_S = 48 * 3600
SETTLE_S = 600          # fichier tout juste ecrit : peut-etre encore en cours de copie
BATCH = 500             # fichiers regardes par passage (un stat chacun)
EVERY_S = 120
MIN_DURATION = 0.9      # nouveau fichier plus court que 90 % de l'ancien : refuse
LIVE = ('open', 'replacing', 'checking')
LIVE_SQL = "('open','replacing','checking')"
STATUSES = LIVE + ('healthy', 'ignored', 'closed')
HOLD_MSG = 'fichier abimé, confié à Leanarr'
_wake = threading.Event()


class DamagedError(Exception):
    def __init__(self, status, msg):
        super().__init__(msg)
        self.status = status


def _name(path):
    return path.rsplit('/', 1)[-1]


# ------------------------------------------------------------------ liste
def report(path, defect, detail, share=None):
    """Ajoute un fichier a la liste. Renvoie True s'il vient d'y entrer (False : deja suivi, ecarte ou disparu)."""
    with db.tx():
        e = db.one('SELECT series,size,mtime,probe FROM episodes WHERE path=?', (path,))
        if not e or db.one('SELECT 1 FROM damaged WHERE path=? AND (status IN %s OR (status=? AND size=? AND mtime=?))'
                           % LIVE_SQL, (path, 'ignored', e['size'], e['mtime'])):
            return False
        now = time.time()
        db.run('INSERT INTO damaged(path,series,size,mtime,defect,share,detail,probe,status,found,updated,bad_files) '
               "VALUES(?,?,?,?,?,?,?,?,'open',?,?,?)",
               (path, e['series'], e['size'], e['mtime'], defect, share, detail, e['probe'], now, now,
                json.dumps([{'name': _name(path), 'size': e['size']}])))
    journal.warn('damaged', '%s : %s, a remplacer par Leanarr' % (path, detail))
    return True


def hand_over(path, detail):
    """Bouton « Confier a Leanarr » : passe outre une mise a l'ecart precedente."""
    db.run("UPDATE damaged SET status='closed',updated=? WHERE path=? AND status='ignored'", (time.time(), path))
    if report(path, *_defect(detail)):
        return True
    return bool(db.one('SELECT 1 FROM damaged WHERE path=? AND status IN %s' % LIVE_SQL, (path,)))


def hand_over_bad(series_names):
    """Fichiers marques defectueux de ces series / films. Renvoie le nombre de fichiers suivis."""
    n = 0
    for name in series_names:
        for e in db.q('SELECT path,issues FROM episodes WHERE series=? AND bad=1', (name,)):
            msgs = [i.get('msg') or '' for i in json.loads(e['issues'] or '[]') if i.get('src') in library.BAD_SOURCES]
            n += hand_over(e['path'], ' | '.join(m for m in msgs if m) or 'marque defectueux')
    return n


def hand_over_failures(ids):
    """Echecs confies a Leanarr : la ligne quitte l'onglet Echecs. Renvoie le nombre de fichiers suivis."""
    n = 0
    for i in ids:
        j = db.one("SELECT path,error FROM jobs WHERE id=? AND status='failed'", (i,))
        if j and hand_over(j['path'], j['error'] or 'source abimee'):
            db.run("UPDATE jobs SET dismissed=1 WHERE path=? AND status='failed'", (j['path'],))
            n += 1
    return n


def _defect(error):
    """(type, detail, part manquante) d'apres un message d'echec."""
    m = re.search(r'environ (\d{1,3}) % du contenu manque', error)
    return ('holes', error, int(m.group(1)) / 100) if m else ('damaged', error)


def sync_failures():
    """Les sources abimees de l'onglet Echecs entrent seules dans la liste."""
    from . import jobs
    return sum(report(j['path'], *_defect(j['error'])) for j in jobs.open_failures()
               if jobs.cause_of(j['error']) == 'damaged')


def tidy(now=None):
    """Blocages expires, et fichiers changes ou retires sans annonce."""
    now = now or time.time()
    for r in db.q("SELECT id,path FROM damaged WHERE status='replacing' AND hold_until<=?", (now,)):
        db.run("UPDATE damaged SET status='open',hold_until=NULL,updated=? WHERE id=? AND status='replacing' "
               'AND hold_until<=?', (now, r['id'], now))
        journal.warn('damaged', '%s : plus de nouvelles de Leanarr depuis 48 h, blocage leve' % r['path'])
    db.run("UPDATE damaged SET status='closed',updated=? WHERE status='open' AND NOT EXISTS(SELECT 1 FROM episodes e "
           'WHERE e.path=damaged.path AND e.size=damaged.size AND e.mtime=damaged.mtime)', (now,))


# ------------------------------------------------------------------ blocage du reencodage
def blocker(series):
    """Fonction chemin -> raison de ne pas reencoder ('' : rien) pour les fichiers de cette serie / ce film."""
    from . import holds
    from .jobs import _ep_key
    rows = db.q('SELECT path,status,defect,hold_until FROM damaged WHERE series=? AND status IN %s' % LIVE_SQL, (series,))
    now, paths, keys = time.time(), set(), set()
    for r in rows:
        busy = r['status'] == 'checking' or (r['status'] == 'replacing' and (r['hold_until'] or 0) > now)
        if busy or r['defect'] == 'holes':
            paths.add(r['path'])
        if busy:            # le nouveau fichier peut arriver sous un autre nom avant l'annonce
            keys.add(_ep_key(r['path']))
    keys.discard(None)
    hpaths, hkeys = holds.blocked(series, now)

    def why(path):
        key = _ep_key(path) if keys or hkeys else None
        if path in paths or key in keys:
            return HOLD_MSG
        return holds.MSG if path in hpaths or key in hkeys else ''
    return why


# ------------------------------------------------------------------ annonces de Leanarr
def _row(did):
    r = db.one('SELECT * FROM damaged WHERE id=?', (did,))
    if not r:
        raise DamagedError(404, 'fichier inconnu de la liste')
    return r


def clear_queue(path, series, msg, now):
    """Retire de la file cet episode / ce film, meme sous un autre nom. 409 s'il est deja en cours d'encodage.
    Renvoie le nombre de fichiers retires."""
    from .jobs import _ep_key
    key = _ep_key(path)
    same = [j for j in db.q('SELECT id,path,status FROM jobs WHERE series=? AND status IN %s' % publicapi.ACTIVE_SQL,
                            (series,)) if j['path'] == path or (key and _ep_key(j['path']) == key)]
    if any(j['status'] != 'queued' for j in same):
        raise DamagedError(409, 'encodage en cours sur ce fichier, reessayez apres')
    for j in same:
        db.run("UPDATE jobs SET status='canceled',error=?,finished=? WHERE id=?", (msg, now, j['id']))
    return len(same)


def replacing(did):
    """« Je m'en occupe » : bloque le reencodage pour HOLD_S ; rappeler pour prolonger."""
    now = time.time()
    with db.tx():
        r = _row(did)
        if r['status'] not in ('open', 'replacing'):
            raise DamagedError(409, 'deja traite (%s)' % r['status'])
        clear_queue(r['path'], r['series'], HOLD_MSG, now)
        db.run("UPDATE damaged SET status='replacing',hold_until=?,updated=? WHERE id=?", (now + HOLD_S, now, did))
    if r['status'] == 'open':
        journal.info('damaged', '%s : Leanarr s en occupe, reencodage bloque' % r['path'])
    return view(did)


def replaced(did, arr_id=None, name=None):
    """« C'est remplace » : controle en arriere-plan. arr_id : nouvel episodeFileId / movieId ; name : nouveau nom."""
    with db.tx():
        r = _row(did)
        if r['status'] not in LIVE:
            raise DamagedError(409, 'deja traite (%s)' % r['status'])
        db.run("UPDATE damaged SET status='checking',new_arr_id=?,new_name=?,updated=? WHERE id=?",
               (arr_id, name, time.time(), did))
    _wake.set()
    return view(did)


def ignore(did):
    """Fausse alerte : ecartee a la main, jusqu'a ce que le fichier change."""
    r = _row(did)
    if r['status'] not in LIVE:
        raise DamagedError(409, 'deja traite (%s)' % r['status'])
    db.run("UPDATE damaged SET status='ignored',hold_until=NULL,updated=? WHERE id=?", (time.time(), did))
    return view(did)


# ------------------------------------------------------------------ controle du nouveau fichier
def find_new(r):
    """(fiche episodes du nouveau fichier, '') ou (None, raison)."""
    from .jobs import _ep_key
    if r['new_arr_id']:
        try:
            path = publicapi.resolve('radarr' if library.is_movie(r['path']) else 'sonarr', r['new_arr_id'])
        except publicapi.RequestError as e:
            return None, str(e)
        rows = db.q('SELECT * FROM episodes WHERE path=?', (path,))
    else:
        rows = db.q('SELECT * FROM episodes WHERE series=?', (r['series'],))
        if r['new_name']:
            rows = [e for e in rows if _name(e['path']) == r['new_name']]
        else:
            key = _ep_key(r['path'])
            rows = [e for e in rows if e['path'] == r['path'] or (key and _ep_key(e['path']) == key)]
    rows = [e for e in rows if (e['path'], e['size'], e['mtime']) != (r['path'], r['size'], r['mtime'])]
    if not rows:
        return None, 'aucun nouveau fichier trouve'
    if len(rows) > 1:
        return None, 'plusieurs fichiers possibles : preciser arrId ou fileName'
    return rows[0], ''


def _langs(probe):
    return library.langs((probe or {}).get('alangs'))


def inspect(path, before):
    """(defaut ou None, avertissements, part manquante, resume ffprobe) du fichier, compare a l'analyse de l'ancien."""
    share = pretest.holes(path)
    if share:
        return pretest.holes_text(share), [], share, None
    d = library.ffprobe(path)
    s = library.summarize(d) if d and d.get('streams') else None
    if not s or not s['codec']:
        return 'illisible ou sans piste video', [], None, None
    old = (before or {}).get('duration') or 0
    if old and s['duration'] < old * MIN_DURATION:
        return 'trop court : %d min au lieu de %d' % (s['duration'] // 60, old // 60), [], None, s
    lost = sorted(_langs(before) - _langs(s))
    return None, ['langue(s) absente(s) du nouveau fichier : ' + ', '.join(lost)] if lost else [], None, s


def _finish(r, status, result, detail, warnings=(), new=None, defect=None, share=None):
    now = time.time()
    last = {'result': result, 'detail': detail, 'warnings': list(warnings), 'path': new['path'] if new else None, 'at': now}
    with db.tx():
        # une nouvelle annonce ou une mise a l'ecart pendant le controle l'emporte
        cur = db.one('SELECT status,updated FROM damaged WHERE id=?', (r['id'],))
        if cur['status'] != 'checking' or cur['updated'] != r['updated']:
            return
        hold = now + HOLD_S if status == 'replacing' else None
        db.run('UPDATE damaged SET status=?,hold_until=?,last_check=?,updated=? WHERE id=?',
               (status, hold, json.dumps(last), now, r['id']))
        if not new:
            return
        db.run('UPDATE episodes SET holes=? WHERE path=? AND size=? AND mtime=?',
               (share or 0, new['path'], new['size'], new['mtime']))
        # l'echec portait sur l'ancien fichier ; le lien Sonarr / Radarr aussi
        db.run("UPDATE jobs SET dismissed=1 WHERE path IN (?,?) AND status='failed'", (r['path'], new['path']))
        db.run('DELETE FROM arr_links WHERE path IN (?,?)', (r['path'], new['path']))
        if status == 'open':        # le nouveau est abime a son tour : meme ligne, nouveau fichier
            bad = json.loads(r['bad_files'] or '[]') + [{'name': _name(new['path']), 'size': new['size']}]
            db.run("UPDATE damaged SET status='closed' WHERE path=? AND id!=? AND status IN %s" % LIVE_SQL,
                   (new['path'], r['id']))
            db.run('UPDATE damaged SET path=?,series=?,size=?,mtime=?,defect=?,share=?,detail=?,bad_files=? WHERE id=?',
                   (new['path'], new['series'], new['size'], new['mtime'], defect, share, detail, json.dumps(bad), r['id']))


def check_once():
    """Controle les fichiers annonces comme remplaces. Renvoie le nombre de controles faits."""
    if disks.pool_hold():
        return 0
    rows = db.q("SELECT * FROM damaged WHERE status='checking' ORDER BY updated")
    if not rows:
        return 0
    library.refresh()
    for r in rows:
        try:
            new, why = find_new(r)
            if not new:
                _finish(r, 'replacing', 'missing', why)
                journal.warn('damaged', '%s : remplacement annonce, mais %s' % (r['path'], why))
                continue
            defect, warnings, share, _ = inspect(library.abs_path(new['path']), json.loads(r['probe'] or 'null'))
        except Exception as e:      # Sonarr muet, fichier retire pendant la lecture... : Leanarr refera l'annonce
            _finish(r, 'replacing', 'error', 'controle impossible : %s' % e)
            journal.warn('damaged', '%s : controle impossible : %s' % (r['path'], e))
            continue
        if defect:
            _finish(r, 'open', 'damaged', defect, new=new, defect='holes' if share else 'damaged', share=share)
            journal.warn('damaged', '%s : nouveau fichier refuse, %s' % (new['path'], defect))
        else:
            _finish(r, 'healthy', 'healthy', 'trous, lecture et duree : rien a signaler', warnings, new)
            journal.info('damaged', '%s : nouveau fichier sain%s' % (
                new['path'], ' (%s)' % ' ; '.join(warnings) if warnings else ''))
    return len(rows)


# ------------------------------------------------------------------ controle de toute la bibliotheque
def library_once(now=None):
    """Cherche les trous dans les fichiers pas encore regardes, HEVC compris : un stat chacun, et quelques blocs lus
    pour les suspects. Renvoie (regardes, abimes)."""
    now = now or time.time()
    if not pretest.may_read():
        return 0, 0
    done, bad, reads = [], 0, 0
    for r in db.q('SELECT path,size,mtime FROM episodes WHERE holes IS NULL LIMIT ?', (BATCH,)):
        try:
            p = library.abs_path(r['path'])
            st = os.stat(p)
            if (st.st_size, int(st.st_mtime)) != (r['size'], r['mtime']):
                continue                # l'inventaire n'a pas encore vu ce changement
            if now - max(st.st_mtime, st.st_ctime) < SETTLE_S:
                continue
            if pretest.suspect(st):
                if reads >= pretest.HOLE_READS:
                    continue            # au prochain passage
                reads += 1
            share = pretest.holes(p, st)
        except (OSError, ValueError):
            continue
        done.append((share, r['path'], r['size'], r['mtime']))
        if share:
            bad += report(r['path'], 'holes', pretest.holes_text(share), share)
    if done:
        with db.tx() as c:
            c.executemany('UPDATE episodes SET holes=? WHERE path=? AND size=? AND mtime=?', done)
    return len(done), bad


def library_progress():
    r = db.one('SELECT COUNT(*) total, COUNT(holes) checked FROM episodes')
    return {'total': r['total'], 'checked': r['checked']}


# ------------------------------------------------------------------ identifiants Sonarr / Radarr
def link_once(now=None):
    """Relie les fichiers de la liste a Sonarr (episodeFileId) ou Radarr (movieId), comme les fichiers reencodes."""
    now = now or time.time()
    groups = {}
    for r in db.q('SELECT d.path,d.series,l.arr_id,l.checked FROM damaged d LEFT JOIN arr_links l ON l.path=d.path '
                  'WHERE d.status IN %s' % LIVE_SQL):
        if r['checked'] is None or r['checked'] < now - (publicapi.MISS_S if r['arr_id'] is None else publicapi.RECHECK_S):
            groups.setdefault(r['series'], []).append(r['path'])
    for g, paths in groups.items():
        movie = library.is_movie(g)
        if not (radarr if movie else sonarr).configured():
            continue
        try:
            (publicapi._link_movie if movie else publicapi._link_series)(g, paths, now)
        except Exception as e:
            print('damaged liaison :', e, flush=True)


# ------------------------------------------------------------------ vues
_VIEW_SQL = 'SELECT d.*, l.arr_id, l.arr_path FROM damaged d LEFT JOIN arr_links l ON l.path=d.path '


def _view(r):
    movie = library.is_movie(r['path'])
    last = json.loads(r['last_check']) if r['last_check'] else None
    if last:
        last = {'result': last['result'], 'detail': last['detail'], 'warnings': last['warnings'],
                'path': library.abs_path(last['path']) if last['path'] else None, 'at': publicapi._ts(last['at'])}
    return {'id': r['id'], 'source': 'radarr' if movie else 'sonarr', 'arrId': r['arr_id'],
            'type': 'movie' if movie else 'episode', 'title': library.display(r['series']),
            'path': library.abs_path(r['path']), 'arrPath': r['arr_path'], 'size': r['size'],
            'defect': r['defect'], 'missingPercent': round(100 * r['share'], 1) if r['share'] else None,
            'detail': r['detail'], 'status': r['status'], 'foundAt': publicapi._ts(r['found']),
            'updatedAt': publicapi._ts(r['updated']), 'holdUntil': publicapi._ts(r['hold_until']),
            'badFiles': json.loads(r['bad_files'] or '[]'), 'lastCheck': last}


def view(did):
    return _view(db.one(_VIEW_SQL + 'WHERE d.id=?', (_row(did)['id'],)))


def listing(status=None):
    """status : un etat, 'all', ou rien (lignes a traiter)."""
    if status == 'all':
        return [_view(r) for r in db.q(_VIEW_SQL + 'ORDER BY d.id')]
    if status:
        return [_view(r) for r in db.q(_VIEW_SQL + 'WHERE d.status=? ORDER BY d.id', (status,))]
    return [_view(r) for r in db.q(_VIEW_SQL + 'WHERE d.status IN %s ORDER BY d.id' % LIVE_SQL)]


# ------------------------------------------------------------------ boucle
def wake():
    """Controle demande : la boucle repart sans attendre son prochain passage."""
    _wake.set()


def loop():
    from . import holds
    time.sleep(90)
    while True:
        _wake.clear()
        for step in (check_once, holds.check_once, tidy, holds.tidy, sync_failures, library_once, link_once):
            try:
                step()
            except Exception as e:
                journal.error('system', 'fichiers abimes (%s) : %s' % (step.__module__ + '.' + step.__name__, e))
        _wake.wait(EVERY_S)


def start_background():
    threading.Thread(target=loop, daemon=True, name='damaged').start()
