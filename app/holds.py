"""Titres en reparation (hub 1.52.0) : un membre a signale un probleme, un outil tiers cherche un meilleur fichier.

Comme pour les fichiers abimes (damaged), le hub ne choisit, ne telecharge et ne retire rien. Il fait deux choses :
  - ne plus reencoder ce fichier pendant la reparation, meme sous un autre nom ;
  - controler le remplacant annonce : trous, lecture, duree, et langues exigees. Un fichier sans elles est REFUSE.

Etats d'une ligne :
  active     reparation en cours, reencodage bloque jusqu'a hold_until (HOLD_S, a renouveler, MAX_S au plus)
  checking   remplacant annonce, controle en cours
  healthy    remplacant accepte, blocage leve ; released : libere sans controle ; expired : plus de nouvelles

Langues exigees (accept) : liste de combinaisons, une seule suffit. « japonais + francais, ou japonais sous-titre
francais » s'ecrit [{audio: [jpn, fre]}, {audio: [jpn], subtitles: [fre]}].
"""
import json
import re
import threading
import time

from . import damaged, db, disks, jobs, journal, library, publicapi

HOLD_S = 48 * 3600
MAX_S = 14 * 86400          # renouvellements compris : un signalement oublie ne bloque pas un titre pour toujours
LIVE_SQL = "('active','checking')"
STATUSES = ('active', 'checking', 'healthy', 'released', 'expired')
OUTCOMES = ('repaired', 'abandoned')
MAX_COMBOS, MAX_LANGS, MAX_TEXT = 6, 8, 300
_LANG_RE = re.compile(r'^[a-z]{2,3}$')
_probes = threading.Semaphore(2)        # fiches de fichiers : deux lectures du disque a la fois au plus
HoldError = damaged.DamagedError


# ------------------------------------------------------------------ langues exigees
def _lang_list(v, field):
    if v is None:
        return []
    if not isinstance(v, list) or len(v) > MAX_LANGS:
        raise HoldError(400, '%s : liste de codes de langue (%d au plus)' % (field, MAX_LANGS))
    out = []
    for x in v:
        x = library.lang(x) if isinstance(x, str) else ''
        if not _LANG_RE.match(x) or x == 'und':
            raise HoldError(400, '%s : codes de langue a 2 ou 3 lettres (fre, jpn...)' % field)
        if x not in out:
            out.append(x)
    return out


def parse_accept(b):
    """Combinaisons acceptees, d'apres le corps de la demande. None : le corps n'en parle pas."""
    combos = b.get('accept')
    if combos is None:
        if b.get('requiredAudio') is None and b.get('requiredSubtitles') is None:
            return None
        combos = [{'audio': b.get('requiredAudio'), 'subtitles': b.get('requiredSubtitles')}]
    elif b.get('requiredAudio') is not None or b.get('requiredSubtitles') is not None:
        raise HoldError(400, 'accept, ou requiredAudio / requiredSubtitles, mais pas les deux')
    if not isinstance(combos, list) or len(combos) > MAX_COMBOS or not all(isinstance(c, dict) for c in combos):
        raise HoldError(400, 'accept : liste de {audio, subtitles} (%d au plus)' % MAX_COMBOS)
    out = [{'audio': _lang_list(c.get('audio'), 'audio'), 'subtitles': _lang_list(c.get('subtitles'), 'subtitles')}
           for c in combos]
    if b.get('accept') is not None and any(not c['audio'] and not c['subtitles'] for c in out):
        raise HoldError(400, 'accept : combinaison vide')
    return [c for c in out if c['audio'] or c['subtitles']]


def _text(b, field):
    v = b.get(field)
    if v is None:
        return None
    if isinstance(v, int) and not isinstance(v, bool):
        v = str(v)
    if not isinstance(v, str) or len(v) > MAX_TEXT:
        raise HoldError(400, '%s : texte de %d caracteres au plus' % (field, MAX_TEXT))
    return v


def _names(codes):
    return ' + '.join(codes)


def missing(accept, s):
    """'' si le fichier (resume s) convient, sinon la raison du refus."""
    if not accept:
        return ''
    audio, subs = library.langs(s.get('alangs')), library.langs(s.get('slangs'))
    lacks = []
    for c in accept:
        a, t = [x for x in c['audio'] if x not in audio], [x for x in c['subtitles'] if x not in subs]
        if not a and not t:
            return ''
        lacks.append(' et '.join(filter(None, [a and 'audio ' + _names(a), t and 'sous-titres ' + _names(t)])))
    why = 'langue exigee absente : ' + ', ou '.join(dict.fromkeys(lacks))
    unknown = [n for n, k in (('audio', 'alangs'), ('sous-titres', 'slangs'))
               if any(library.lang(x) == 'und' for x in s.get(k) or [])]
    # sans etiquette n'est pas absent : a l'outil tiers d'ecouter avant de chercher encore
    return why + (' (piste sans langue indiquee : %s)' % ', '.join(unknown) if unknown else '')


# ------------------------------------------------------------------ blocage
def blocked(series, now):
    """(chemins, cles d'episode) bloques dans cette serie / ce film. Appele par damaged.blocker."""
    paths, keys = set(), set()
    for r in db.q("SELECT path,last_check FROM holds WHERE series=? AND (status='checking' OR (status='active' "
                  'AND hold_until>?))', (series, now)):
        paths.add(r['path'])
        last = json.loads(r['last_check']) if r['last_check'] else {}
        if last.get('path'):        # remplacant refuse
            paths.add(last['path'])
        keys.add(jobs._ep_key(r['path']))
    return paths, keys - {None}


def _row(hid):
    r = db.one('SELECT * FROM holds WHERE id=?', (hid,))
    if not r:
        raise HoldError(404, 'blocage inconnu')
    return r


def _until(r, now):
    return min(now + HOLD_S, r['created'] + MAX_S)


def create(source, arr_id, b):
    """Bloque un fichier, sain ou non. Renvoie (vue, cree ?) ; un blocage deja en cours est renvoye tel quel."""
    accept, reason, report = parse_accept(b), _text(b, 'reason'), _text(b, 'reportId')
    path = publicapi.resolve(source, arr_id)
    now = time.time()
    with db.tx():
        old = db.one('SELECT id FROM holds WHERE path=? AND status IN ' + LIVE_SQL, (path,))
        if old:
            hid = old['id']
        else:
            e = db.one('SELECT series,size,mtime,probe FROM episodes WHERE path=?', (path,))
            if not e:
                raise HoldError(404, 'fichier introuvable dans la bibliotheque du hub')
            queued = damaged.clear_queue(path, e['series'], MSG, now)
            hid = db.run('INSERT INTO holds(source,arr_id,path,series,size,mtime,probe,reason,report_id,accept,status,'
                         "created,updated,hold_until,requeue) VALUES(?,?,?,?,?,?,?,?,?,?,'active',?,?,?,?)",
                         (source, arr_id, path, e['series'], e['size'], e['mtime'], e['probe'], reason, report,
                          json.dumps(accept or []), now, now, now + HOLD_S, int(bool(queued))))
    if not old:
        journal.info('holds', '%s : reparation annoncee (%s), reencodage bloque 48 h' % (path, reason or 'sans motif'))
    return view(hid), not old


MSG = 'titre en reparation (signalement), reencodage bloque'


def renew(hid, b):
    """Prolonge de 48 h. Le corps peut changer les langues exigees."""
    accept = parse_accept(b)
    now = time.time()
    with db.tx():
        r = _row(hid)
        if r['status'] != 'active' or r['hold_until'] <= now:
            raise HoldError(409, 'blocage termine ou controle en cours (%s)' % r['status'])
        db.run('UPDATE holds SET hold_until=?,updated=?,accept=? WHERE id=?',
               (_until(r, now), now, r['accept'] if accept is None else json.dumps(accept), hid))
    return view(hid)


def _requeue(r, path=None):
    """Le fichier etait en file quand la reparation a commence : il y retourne (un remplacant deja en HEVC, non)."""
    if r['requeue']:
        jid, why = jobs.enqueue_file(path or r['path'])
        journal.info('holds', '%s : %s' % (path or r['path'], 'remis en file' if jid else 'pas remis en file, ' + why))


def release(hid, outcome=None):
    if outcome not in (None,) + OUTCOMES:
        raise HoldError(400, 'outcome : ' + ' ou '.join(OUTCOMES))
    with db.tx():
        r = _row(hid)
        if r['status'] not in ('active', 'checking'):
            raise HoldError(409, 'blocage deja termine (%s)' % r['status'])
        db.run("UPDATE holds SET status='released',outcome=?,hold_until=NULL,updated=? WHERE id=?",
               (outcome, time.time(), hid))
    journal.info('holds', '%s : blocage leve (%s)' % (r['path'], outcome or 'libere'))
    _requeue(r)
    return view(hid)


def replaced(hid, arr_id=None, name=None):
    with db.tx():
        r = _row(hid)
        if r['status'] not in ('active', 'checking'):
            raise HoldError(409, 'blocage deja termine (%s)' % r['status'])
        db.run("UPDATE holds SET status='checking',new_arr_id=?,new_name=?,updated=? WHERE id=?",
               (arr_id, name, time.time(), hid))
    damaged.wake()
    return view(hid)


def tidy(now=None):
    now = now or time.time()
    for r in db.q("SELECT * FROM holds WHERE status='active' AND hold_until<=?", (now,)):
        db.run("UPDATE holds SET status='expired',hold_until=NULL,updated=? WHERE id=? AND status='active' "
               'AND hold_until<=?', (now, r['id'], now))
        journal.warn('holds', '%s : reparation sans nouvelles, blocage leve' % r['path'])
        _requeue(r)


# ------------------------------------------------------------------ controle du remplacant
def _finish(r, result, detail, warnings=(), new=None, s=None):
    now = time.time()
    last = {'result': result, 'detail': detail, 'warnings': list(warnings), 'path': new['path'] if new else None, 'at': now}
    ok, refused = result == 'healthy', result in ('damaged', 'missing_language')
    with db.tx():
        cur = db.one('SELECT status,updated FROM holds WHERE id=?', (r['id'],))
        if cur['status'] != 'checking' or cur['updated'] != r['updated']:
            return          # nouvelle annonce ou liberation pendant le controle : elle l'emporte
        db.run('UPDATE holds SET status=?,hold_until=?,last_check=?,refusals=refusals+?,updated=? WHERE id=?',
               ('healthy' if ok else 'active', None if ok else _until(r, now), json.dumps(last), int(refused), now, r['id']))
        if ok:
            db.run('UPDATE episodes SET holes=0,probe=?,codec=? WHERE path=? AND size=? AND mtime=?',
                   (json.dumps(s), s['codec'], new['path'], new['size'], new['mtime']))
    (journal.info if ok else journal.warn)('holds', '%s : %s, %s' % (
        (new or r)['path'], 'remplacant accepte' if ok else 'remplacant refuse' if refused else 'controle a refaire', detail))
    if ok:
        _requeue(r, new['path'])


def check_once():
    """Controle les remplacants annonces. Renvoie le nombre de controles faits."""
    if disks.pool_hold():
        return 0
    rows = db.q("SELECT * FROM holds WHERE status='checking' ORDER BY updated")
    if not rows:
        return 0
    library.refresh()
    for r in rows:
        try:
            new, why = damaged.find_new(r)
            if not new:
                _finish(r, 'missing', why)
                continue
            defect, warnings, _, s = damaged.inspect(library.abs_path(new['path']), json.loads(r['probe'] or 'null'))
            lack = '' if defect else missing(json.loads(r['accept'] or '[]'), s)
        except Exception as e:      # Sonarr muet, fichier retire pendant la lecture : l'outil refera l'annonce
            _finish(r, 'error', 'controle impossible : %s' % e)
            continue
        if defect:
            _finish(r, 'damaged', defect, new=new)
        elif lack:
            _finish(r, 'missing_language', lack, warnings, new)
        else:
            _finish(r, 'healthy', 'trous, lecture, duree et langues exigees : rien a signaler', warnings, new, s)
    return len(rows)


# ------------------------------------------------------------------ vues
def _view(r):
    last = json.loads(r['last_check']) if r['last_check'] else None
    if last:
        last = {'result': last['result'], 'detail': last['detail'], 'warnings': last['warnings'],
                'path': library.abs_path(last['path']) if last['path'] else None, 'at': publicapi._ts(last['at'])}
    p = json.loads(r['probe'] or 'null') or {}
    live = r['status'] in ('active', 'checking')
    return {'id': r['id'], 'source': r['source'], 'arrId': r['arr_id'],
            'type': 'movie' if library.is_movie(r['path']) else 'episode', 'title': library.display(r['series']),
            'path': library.abs_path(r['path']), 'reason': r['reason'], 'reportId': r['report_id'],
            'accept': json.loads(r['accept'] or '[]'), 'audioLanguagesBefore': sorted(library.langs(p.get('alangs'))),
            'status': r['status'], 'outcome': r['outcome'], 'createdAt': publicapi._ts(r['created']),
            'updatedAt': publicapi._ts(r['updated']), 'holdUntil': publicapi._ts(r['hold_until']),
            'maxUntil': publicapi._ts(r['created'] + MAX_S) if live else None,
            'refusals': r['refusals'], 'lastCheck': last}


def view(hid):
    return _view(_row(hid))


def listing(status=None):
    """status : un etat, 'all', ou rien (blocages en cours)."""
    if status == 'all':
        return [_view(r) for r in db.q('SELECT * FROM holds ORDER BY id')]
    if status:
        return [_view(r) for r in db.q('SELECT * FROM holds WHERE status=? ORDER BY id', (status,))]
    return [_view(r) for r in db.q('SELECT * FROM holds WHERE status IN %s ORDER BY id' % LIVE_SQL)]


# ------------------------------------------------------------------ fiche d'un fichier
def file_card(source, arr_id):
    """Tout ce que le hub sait d'un fichier, reencode ou non. Les pistes sont relues dans le fichier ; si le disque
    est occupe (pool en reconstruction) ou le fichier illisible, la derniere analyse sert et tracks vaut null."""
    path = publicapi.resolve(source, arr_id)
    e = db.one('SELECT * FROM episodes WHERE path=?', (path,))
    if not e:
        raise HoldError(404, 'fichier introuvable dans la bibliotheque du hub')
    p, tracks = json.loads(e['probe'] or 'null') or {}, None
    if not disks.pool_hold():
        try:
            with _probes:
                d = library.ffprobe(library.abs_path(path))
            if d and d.get('streams'):
                p, tracks = library.summarize(d), library.tracks(d)
        except Exception:
            pass
    done = db.one("SELECT finished,src_size,src_codec,src_tracks,vmaf FROM jobs WHERE out_path=? AND status='done' "
                  'AND out_size=? ORDER BY id DESC LIMIT 1', (path, e['size']))
    job = db.one('SELECT status,progress FROM jobs WHERE path=? AND status IN %s' % publicapi.ACTIVE_SQL, (path,))
    bad = db.one('SELECT id,status,detail FROM damaged WHERE path=? AND status IN %s' % damaged.LIVE_SQL, (path,))
    paths = [r for r in db.q('SELECT * FROM holds WHERE series=? AND status IN ' + LIVE_SQL, (e['series'],))
             if r['path'] == path or (jobs._ep_key(path) and jobs._ep_key(r['path']) == jobs._ep_key(path))]
    subs = p.get('slangs')
    return {'source': source, 'arrId': arr_id, 'type': 'movie' if library.is_movie(path) else 'episode',
            'title': library.display(e['series']), 'path': library.abs_path(path), 'size': e['size'],
            'modifiedAt': publicapi._ts(e['mtime']), 'codec': p.get('codec') or None,
            'resolution': publicapi.resolution(p.get('width'), p.get('height')), 'duration': p.get('duration') or None,
            'audioLanguages': sorted(library.langs(p.get('alangs'))),
            'subtitleLanguages': None if subs is None else sorted(library.langs(subs)),
            'unlabelledAudio': sum(library.lang(x) == 'und' for x in p.get('alangs') or []),
            'unlabelledSubtitles': None if subs is None else sum(library.lang(x) == 'und' for x in subs),
            'tracks': tracks,
            'reencoded': {'finishedAt': publicapi._ts(done['finished']), 'sizeBefore': done['src_size'],
                          'codecBefore': done['src_codec'], 'vmaf': done['vmaf'],
                          'tracksBefore': json.loads(done['src_tracks']) if done['src_tracks'] else None} if done else None,
            'job': {'status': job['status'], 'progress': job['progress']} if job else None,
            'neverReencode': jobs.group_mode(e['series']) == 'never', 'seeding': jobs.hardlinked(path),
            'holesChecked': e['holes'] is not None, 'missingPercent': round(100 * e['holes'], 1) if e['holes'] else None,
            'damaged': {'id': bad['id'], 'status': bad['status'], 'detail': bad['detail']} if bad else None,
            'hold': _view(paths[-1]) if paths else None}
