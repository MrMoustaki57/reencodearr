"""Reencodearr : API, interface web et point d'entree des agents."""
import asyncio
import json
import logging
import os
import re
import shlex
import time
from contextlib import asynccontextmanager

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from . import agents, arrguard, backup, bandwidth, config, damaged, db, disks, holds, jobs, journal, library, metrics, notify, originals, posters, pretest, publicapi, radarr, retry, security, sonarr, space, truenas, vmaf, wake

HERE = os.path.dirname(os.path.abspath(__file__))
AGENT_FILE = os.path.join(os.path.dirname(HERE), 'agent', 'agent.py')
FFMPEG_URL = os.environ.get(
    'AGENT_FFMPEG_URL',
    'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-linux64-gpl-8.1.tar.xz')
FFMPEG_URL_WINDOWS = os.environ.get(
    'AGENT_FFMPEG_URL_WINDOWS',
    'https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n8.1-latest-win64-gpl-8.1.zip')
# Python embarque (zip, sans installation) pour les agents Windows
PYTHON_URL_WINDOWS = os.environ.get(
    'AGENT_PYTHON_URL_WINDOWS', 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-embed-amd64.zip')
COOKIE = 'rh_session'


@asynccontextmanager
async def lifespan(app):
    os.makedirs(config.DATA_DIR, exist_ok=True)
    os.makedirs(config.STAGING_DIR, exist_ok=True)
    os.makedirs(config.POSTER_DIR, exist_ok=True)
    db.init(os.path.join(config.DATA_DIR, 'hub.db'))
    # Installation existante (compte deja cree avant l'assistant) : on ne le propose pas.
    if security.has_users() and not db.has_setting('setup_done'):
        db.set_settings({'setup_done': True})
    if publicapi.ensure_key():
        journal.info('auth', "cle d'API lecture creee (Parametres > API pour les outils tiers)")
    if security.ensure_admin(config.ADMIN_USER, config.ADMIN_PASSWORD):
        journal.info('auth', 'compte %s cree depuis ADMIN_PASSWORD' % config.ADMIN_USER)
    if not security.has_users():
        print('=' * 60, "\n Premier lancement : ouvrez l'interface web pour creer le compte\n"
              " administrateur et configurer Sonarr, Radarr et TMDB.\n" + '=' * 60, flush=True)
    journal.info('system', 'Reencodearr %s demarre (series %s, films %s%s)' % (
        config.VERSION, config.SERIES_DIR, config.MOVIES_DIR, '' if os.path.isdir(config.MOVIES_DIR) else ' : dossier absent'))
    # migration : d'anciens refus pour gain insuffisant avaient marque a tort des episodes comme defectueux
    for r in db.q("SELECT path,issues FROM episodes WHERE issues LIKE '%gain insuffisant%'"):
        keep = [i for i in json.loads(r['issues']) if 'gain insuffisant' not in i.get('msg', '')]
        db.run('UPDATE episodes SET issues=?,bad=? WHERE path=?',
               (json.dumps(keep), 1 if library.is_bad(keep) else 0, r['path']))
    fixed = library.repair_skip_flags()
    if fixed:
        journal.info('system', '%d fichier(s) deja compact(s) marque(s) a tort comme defectueux : corrige(s)' % fixed)
    jobs.start_background()
    library.start_background()
    notify.start_background()
    bandwidth.start_background()
    disks.start_background()
    arrguard.start_background()
    retry.start_background()
    pretest.start_background()
    wake.start_background()
    publicapi.start_background()
    damaged.start_background()
    originals.start_background()
    yield
    try:                    # arret du hub : les annonces Jellyfin groupees en attente partent quand meme
        await asyncio.wait_for(asyncio.to_thread(bandwidth.flush_refresh, None, True), 30)
    except Exception:
        pass


app = FastAPI(title='Reencodearr', lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)


# Politique de contenu : l'interface ne charge que ses propres fichiers. Un texte venu d'ailleurs (nom de fichier,
# reponse d'un agent) qui echapperait a l'echappement ne peut ni executer de script ni envoyer de donnees dehors.
_CSP = ("default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        "connect-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'")
_SECURITY_HEADERS = ((b'x-frame-options', b'DENY'), (b'x-content-type-options', b'nosniff'),
                     (b'referrer-policy', b'same-origin'), (b'content-security-policy', _CSP.encode()))
_NO_STORE = (b'cache-control', b'no-store')     # reponses de l'API (reglages, export avec cles...) : jamais en cache


class SecurityHeaders:
    """L'interface ne doit pas pouvoir etre affichee dans le cadre d'un autre site (clics pieges) ni ses reponses
    interpretees avec un autre type que celui annonce. Middleware ASGI pur : les envois des agents (plusieurs Go)
    passent sans etre mis en memoire."""

    def __init__(self, inner):
        self.inner = inner

    async def __call__(self, scope, receive, send):
        if scope['type'] != 'http':
            return await self.inner(scope, receive, send)

        extra = _SECURITY_HEADERS + ((_NO_STORE,) if scope['path'].startswith('/api/') else ())

        async def send_with_headers(msg):
            if msg['type'] == 'http.response.start':
                have = {k.lower() for k, _ in msg.get('headers', [])}
                msg = dict(msg, headers=list(msg.get('headers', [])) + [h for h in extra if h[0] not in have])
            await send(msg)
        await self.inner(scope, receive, send_with_headers)


app.add_middleware(SecurityHeaders)


class _HideCodes(logging.Filter):
    """Journal des acces d'uvicorn (sortie du conteneur) : ni cle d'API ni code d'installation dans les adresses."""
    SECRET = re.compile(r'((?:apikey=)|(?:/enroll/))[^&/\s"]+', re.I)

    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(self.SECRET.sub(r'\1***', a) if isinstance(a, str) else a for a in record.args)
        return True


logging.getLogger('uvicorn.access').addFilter(_HideCodes())


# ------------------------------------------------------------------ dependances
def ui(request: Request):
    if request.method not in ('GET', 'HEAD') and request.headers.get('x-requested-with') != 'reencode':
        raise HTTPException(403, 'en-tete manquant')
    user = security.session_user(request.cookies.get(COOKIE))
    if not user:
        raise HTTPException(401, 'non connecte')
    return user


def agent(request: Request):
    auth = request.headers.get('authorization', '')
    if not auth.startswith('Bearer '):
        raise HTTPException(401)
    row, rotated = security.host_by_token(auth[7:])
    if not row:
        raise HTTPException(401)
    if rotated:
        journal.info('agent', '%s utilise son nouveau jeton : l ancien sera refuse dans 10 minutes' % row['name'])
    db.run('UPDATE hosts SET last_seen=? WHERE id=?', (time.time(), row['id']))
    return row


def reader(request: Request):
    """API /api/v1 (lecture seule, outils tiers) : cle d'API lecture (en-tete X-Api-Key ou ?apikey=), ou session de
    l'interface. Seules des routes GET l'utilisent : la cle ne donne acces a aucune action ni aux reglages."""
    given = publicapi.given_key(request)
    if given:
        if publicapi.key_ok(given):     # cle lecture, ou cle ecriture (qui permet aussi de lire)
            return 'apikey'
        raise HTTPException(401, "cle d'API invalide")
    user = security.session_user(request.cookies.get(COOKIE))
    if not user:
        raise HTTPException(401, "cle d'API manquante (en-tete X-Api-Key ou parametre apikey)")
    return user


def writer(request: Request):
    """POST /api/v1/requests et /api/v1/damaged/... : cle d'API ecriture seulement (pas la cle lecture, pas la session web : une page
    piegee ne peut pas deposer de demande au nom de l'utilisateur connecte)."""
    kind = publicapi.key_kind(publicapi.given_key(request))
    if kind == 'write':
        return 'apikey-write'
    if kind == 'read':
        raise HTTPException(403, "cle d'API lecture : cette route demande la cle ecriture")
    raise HTTPException(401, "cle d'API ecriture manquante ou invalide (en-tete X-Api-Key)")


MAX_JSON = 2 << 20      # aucun corps JSON legitime (reglages, fichier de configuration importe) n'approche 2 Mo


async def _json(request, strict=True):
    """Corps JSON d'une requete : toujours un objet, de taille bornee (les routes ouvertes sans connexion ne doivent
    pas pouvoir remplir la memoire du hub). strict=False : un corps absent ou invalide vaut {}."""
    size = request.headers.get('content-length')
    if size and size.isdigit() and int(size) > MAX_JSON:
        raise HTTPException(413, 'corps trop volumineux')
    raw = bytearray()
    async for chunk in request.stream():
        raw += chunk
        if len(raw) > MAX_JSON:
            raise HTTPException(413, 'corps trop volumineux')
    try:
        b = json.loads(bytes(raw))
        if b'\\u' in raw:       # demi-caractere (\\ud800) : impossible a enregistrer ou a comparer ensuite
            json.dumps(b, ensure_ascii=False).encode()
    except (ValueError, RecursionError):    # RecursionError : listes imbriquees par milliers
        b = None
    if not isinstance(b, dict):
        if strict:
            raise HTTPException(400, 'corps invalide')
        return {}
    return b


def _int(v):
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return 0


def _clean_info(info):
    """Etat envoye par un agent (GPU, version, ffmpeg) : types et longueurs imposes avant de l'enregistrer et de
    l'afficher. Un agent n'est pas l'administrateur : ce qu'il envoie ne doit pas pouvoir toucher l'interface."""
    if not isinstance(info, dict):
        return {}
    out = {}
    if isinstance(info.get('gpus'), list):
        out['gpus'] = [{'id': str(g['id'])[:16], 'name': str(g.get('name') or '')[:80],
                        'mem_total': _int(g.get('mem_total')), 'mem_used': _int(g.get('mem_used'))}
                       for g in info['gpus'][:64] if isinstance(g, dict) and g.get('id') is not None]
    for k, n in (('platform', 80), ('version', 20), ('ffmpeg', 260), ('nvenc_error', 200), ('waiting', 200)):
        if info.get(k) is not None:
            out[k] = str(info[k])[:n]
    for k in ('nvenc', 'qsv', 'vaapi', 'amf', 'self_update'):
        if isinstance(info.get(k), bool):
            out[k] = info[k]
    # conditions de travail (agent >= 1.8.0) : True / False / None (non detectable), temperature en degres
    c = info.get('conditions')
    if isinstance(c, dict):
        out['conditions'] = {k: c[k] for k in ('ac', 'user') if k in c and (c[k] is None or isinstance(c[k], bool))}
        if 'temp' in c and (c['temp'] is None or (isinstance(c['temp'], (int, float)) and -50 < c['temp'] < 200)):
            out['conditions']['temp'] = None if c['temp'] is None else round(c['temp'])
    # lecture directe des sources sur le partage (agent >= 1.10.0)
    d = info.get('direct')
    if isinstance(d, dict):
        out['direct'] = {'used': _int(d.get('used')), 'fallback': _int(d.get('fallback')),
                         'why': str(d.get('why') or '')[:200]}
    return out


def base_url(request):
    return (db.get_settings()['public_url'] or config.PUBLIC_URL or str(request.base_url)).rstrip('/')


def remote_url():
    """Adresse du hub pour les hosts a distance (relais HTTPS), '' si non configuree."""
    return (db.get_settings().get('remote_url') or '').rstrip('/')


def _check_url(value, label):
    v = str(value or '').strip().rstrip('/')
    if v and not re.match(r'https?://[^/\s]+', v):
        raise HTTPException(400, "%s : elle doit commencer par http:// ou https://" % label)
    if re.search(r'[\s\'"`$<>\\|;&(){}]', v):   # elle est recopiee dans les scripts d'installation
        raise HTTPException(400, "%s : caractere non autorise" % label)
    return v


# ------------------------------------------------------------------ authentification
@app.post('/api/login')
async def login(request: Request, response: Response):
    if request.headers.get('x-requested-with') != 'reencode':
        raise HTTPException(403)
    body = await _json(request)
    ip = request.client.host if request.client else '?'
    # scrypt occupe le processeur un instant : hors de la boucle d'evenements, pour ne pas figer agents et interface
    token, err = await run_in_threadpool(security.login, str(body.get('username', ''))[:200],
                                         str(body.get('password', '')), ip, request.headers.get('user-agent', ''))
    if err == 'trop':
        journal.warn('auth', 'connexion bloquee (trop d echecs) depuis %s' % ip)
        raise HTTPException(429, 'trop de tentatives, reessayez dans quelques minutes')
    if err:
        journal.warn('auth', 'echec de connexion pour "%s" depuis %s' % (str(body.get('username', ''))[:40], ip))
        raise HTTPException(401, 'identifiants incorrects')
    if security.new_address(ip):
        journal.warn('auth', 'connexion de %s depuis une adresse jamais vue : %s' % (body.get('username'), ip))
    else:
        journal.info('auth', 'connexion de %s depuis %s' % (body.get('username'), ip))
    _set_session_cookie(request, response, token)
    return {'ok': True}


def _set_session_cookie(request, response, token):
    secure = request.headers.get('x-forwarded-proto', request.url.scheme) == 'https'
    response.set_cookie(COOKIE, token, httponly=True, samesite='strict', secure=secure,
                        max_age=security.SESSION_TTL, path='/')


# ------------------------------------------------------------------ assistant de premier lancement
@app.get('/api/setup')
def setup_state():
    """Public : indique a l'interface s'il faut afficher l'assistant (et s'il faut creer le compte admin)."""
    admin_needed = not security.has_users()
    return {'admin_needed': admin_needed, 'done': not admin_needed and db.get_settings()['setup_done'],
            'version': config.VERSION}


@app.post('/api/setup/admin')
async def setup_admin(request: Request, response: Response):
    """Public, mais seulement tant qu'aucun compte n'existe : cree l'admin puis ouvre sa session."""
    if request.headers.get('x-requested-with') != 'reencode':
        raise HTTPException(403)
    b = await _json(request)
    user, pw = str(b.get('username', '')).strip(), str(b.get('password', ''))
    err = await run_in_threadpool(security.create_first_admin, user, pw)
    if err:
        raise HTTPException(409 if 'existe' in err else 400, err)
    ip = request.client.host if request.client else '?'
    journal.info('auth', 'assistant : compte administrateur %s cree depuis %s' % (user, ip))
    security.new_address(ip)
    _set_session_cookie(request, response, security.open_session(user, ip, request.headers.get('user-agent', '')))
    return {'ok': True}


@app.post('/api/setup/finish')
def setup_finish(user=Depends(ui)):
    db.set_settings({'setup_done': True})
    journal.info('system', '%s termine l assistant de premier lancement' % user)
    return {'ok': True}


@app.post('/api/setup/restart')
def setup_restart(user=Depends(ui)):
    db.set_settings({'setup_done': False})
    journal.info('system', '%s relance l assistant de premier lancement' % user)
    return {'ok': True}


@app.post('/api/logout')
def logout(request: Request, response: Response, user=Depends(ui)):
    security.logout(request.cookies.get(COOKIE))
    response.delete_cookie(COOKIE, path='/')
    return {'ok': True}


@app.get('/api/sessions')
def sessions(request: Request, user=Depends(ui)):
    return {'sessions': security.sessions(user, request.cookies.get(COOKIE))}


@app.post('/api/sessions/close-others')
def sessions_close(request: Request, user=Depends(ui)):
    n = security.close_other_sessions(user, request.cookies.get(COOKIE))
    ip = request.client.host if request.client else '?'
    journal.warn('auth', '%s ferme ses %d autre(s) session(s) depuis %s' % (user, n, ip))
    return {'closed': n}


@app.get('/api/me')
def me(user=Depends(ui)):
    return {'user': user, 'version': config.VERSION}


@app.post('/api/password')
async def password(request: Request, user=Depends(ui)):
    b = await _json(request)
    journal.info('auth', '%s change son mot de passe' % user)
    if not await run_in_threadpool(security.change_password, user, str(b.get('old', '')), str(b.get('new', ''))):
        raise HTTPException(400, 'ancien mot de passe incorrect ou nouveau trop court (8 caracteres minimum)')
    return {'ok': True}


# ------------------------------------------------------------------ series et films
MOVIE_LIKE = config.MOVIE_PREFIX + '%'


def _kept_sql():
    """Liste SQL des codecs laisses tels quels (constantes internes, pas de saisie utilisateur)."""
    return "(" + ",".join("'%s'" % c for c in sorted(config.kept_codecs(db.get_settings()))) + ")"


def _group_rows(movies=False):
    """Une ligne par serie (ou par film) : comptages, taille, etat du dernier lot d'encodage, scan en cours."""
    where = 'WHERE series %s LIKE ?' % ('' if movies else 'NOT')
    kept = _kept_sql()
    rows = db.q("SELECT series, COUNT(*) n, SUM(size) size, SUM(codec IN ('hevc','h265')) hevc, "
                "SUM(probe IS NULL) pending, SUM(bad) bad, "
                "SUM(CASE WHEN probe IS NOT NULL AND codec NOT IN %s THEN size ELSE 0 END) todo_size, "
                "SUM(CASE WHEN probe IS NOT NULL AND codec NOT IN %s THEN 1 ELSE 0 END) todo "
                "FROM episodes %s GROUP BY series" % (kept, kept, where), (MOVIE_LIKE,))
    jobs_by = {}
    for r in db.q("SELECT j.series, j.status, COUNT(*) c FROM jobs j JOIN series_state s "
                  "ON s.series=j.series AND s.batch=j.batch GROUP BY j.series, j.status"):
        jobs_by.setdefault(r['series'], {})[r['status']] = r['c']
    main_file = {}
    if movies:      # le plus gros fichier d'un film est le film lui-meme (les autres : bonus, extraits...)
        # MAX(size) : SQLite donne alors les autres colonnes de cette meme ligne ; un seul sondage a relire par film
        for e in db.q('SELECT series, codec, probe, MAX(size) FROM episodes %s GROUP BY series' % where, (MOVIE_LIKE,)):
            p = json.loads(e['probe']) if e['probe'] else {}
            main_file[e['series']] = {'codec': e['codec'] or '', 'height': p.get('height'), 'duration': p.get('duration')}
    gains = jobs.gain_estimates()['by']
    modes = jobs.group_modes()
    out = []
    with library._scan_lock:
        scans = {k: list(v) for k, v in library.scan_progress.items()}
    for r in rows:
        js = jobs_by.get(r['series'], {})
        total = sum(v for k, v in js.items() if k != 'canceled')
        sc = scans.get(r['series'])
        row = {'name': library.display(r['series']), 'episodes': r['n'], 'size': r['size'] or 0, 'hevc': r['hevc'] or 0,
               'pending_probe': r['pending'] or 0, 'bad': r['bad'] or 0,
               'todo': r['todo'] or 0, 'todo_size': r['todo_size'] or 0, 'gain_est': gains.get(r['series'], 0),
               'batch': {'total': total, 'done': js.get('done', 0) + js.get('skipped', 0), 'failed': js.get('failed', 0),
                         'active': sum(js.get(k, 0) for k in config.ACTIVE),
                         'running': sum(js.get(k, 0) for k in ('claimed', 'encoding', 'uploading', 'verifying'))},
               'scan': sc if sc else None, 'mode': modes.get(r['series'], '')}
        if movies:
            row.update(main_file.get(r['series'], {}))
        out.append(row)
    return out


def _queued():
    return db.one("SELECT COUNT(*) c FROM jobs WHERE status='queued'")['c']


@app.get('/api/status')
def status(user=Depends(ui)):
    """Etat leger pour l'en-tete (compteur de la file), interroge toutes les 3 s."""
    alerts = [a for a in (jobs.staging_alert(), jobs.quarantine_alert(), jobs.restore_alert(), jobs.copy_alert(), bandwidth.paths_alert()) if a]
    alerts += ['Agent en retard sur %s : %s au lieu de %s depuis plus de 2 h' % h for h in agents.late_hosts()]
    sp = space.alert()
    if sp:
        alerts.append(sp)
    alerts += disks.alerts()
    n = publicapi.pending_count()
    if n:
        alerts.append("%d demande(s) de réencodage d'un outil tiers en attente de validation : onglet File" % n)
    n = jobs.held()
    if n:
        alerts.append('%d fichier(s) en attente de leur torrent (lien physique) : encodés quand le torrent sera retiré' % n)
    return {'queued': _queued(), 'paused': db.get_settings()['paused'], 'failures': jobs.failures_count(),
            'alerts': alerts, 'transfer': bandwidth.status(), 'disks': disks.status()}


@app.get('/api/series')
def series(user=Depends(ui)):
    s = db.get_settings()
    return {'series': _group_rows(), 'paused': s['paused'], 'sonarr': sonarr.configured(), 'queued': _queued()}


@app.get('/api/movies')
def movies(user=Depends(ui)):
    s = db.get_settings()
    return {'movies': _group_rows(movies=True), 'paused': s['paused'], 'radarr': radarr.configured(), 'queued': _queued(),
            'dir_ok': os.path.isdir(config.MOVIES_DIR)}


def _files(key):
    out = []
    last = {r['path']: r for r in db.q(
        'SELECT j.* FROM jobs j JOIN (SELECT path, MAX(id) m FROM jobs WHERE series=? GROUP BY path) x '
        'ON x.m=j.id', (key,))}
    gains = jobs.gain_estimates()['files']
    for e in db.q('SELECT * FROM episodes WHERE series=? ORDER BY path', (key,)):
        p = json.loads(e['probe']) if e['probe'] else {}
        j = last.get(e['path'])
        plain = library.display(e['path'])
        out.append({'path': e['path'], 'file': plain.split('/', 1)[1] if '/' in plain else plain,
                    'size': e['size'], 'gain_est': gains.get(e['path'], 0), 'codec': e['codec'], 'height': p.get('height'), 'duration': p.get('duration'),
                    'bad': bool(e['bad']), 'issues': [i['msg'] for i in json.loads(e['issues'])],
                    'job': {'status': j['status'], 'progress': j['progress'], 'error': j['error']} if j else None})
    return out


@app.get('/api/duplicates')
def duplicates(user=Depends(ui)):
    """Doublons probables (rapport seulement : le hub ne supprime ni ne deplace rien)."""
    groups = library.duplicates()
    return {'groups': groups, 'wasted': sum(g['wasted'] for g in groups)}


@app.get('/metrics')
def prometheus_metrics():
    """Metriques Prometheus (pas de session : un Prometheus du reseau local les lit ; jamais via le relais)."""
    if not (db.get_settings().get('metrics') or {}).get('enabled', True):
        raise HTTPException(404)
    return PlainTextResponse(metrics.render(), media_type='text/plain; version=0.0.4')


@app.get('/api/quality')
def quality_samples(user=Depends(ui)):
    """Derniers fichiers mesures par VMAF, avec leurs captures avant / apres."""
    rows = db.q("SELECT id, series, path, vmaf, finished, status, src_size, out_size FROM jobs WHERE vmaf IS NOT NULL "
                "ORDER BY finished DESC LIMIT 100")
    return {'min_score': (db.get_settings().get('vmaf') or {}).get('min_score'), 'every': vmaf.conf().get('every'),
            'jobs': [{'id': r['id'], 'series': library.display(r['series']), 'file': r['path'].rsplit('/', 1)[-1],
                      'vmaf': r['vmaf'], 'finished': r['finished'], 'status': r['status'], 'in_size': r['src_size'],
                      'out_size': r['out_size'], 'captures': vmaf.capture_list(r['id'])} for r in rows]}


@app.get('/api/quality/{job_id}/{name}')
def quality_capture(job_id: int, name: str, user=Depends(ui)):
    if not re.fullmatch(r'[oe][1-3]\.jpg', name):
        raise HTTPException(404)
    p = os.path.join(vmaf.CAPTURE_DIR, str(job_id), name)
    if not os.path.isfile(p):
        raise HTTPException(404)
    return FileResponse(p, media_type='image/jpeg')


@app.get('/api/space')
def space_info(user=Depends(ui)):
    return space.info()


@app.put('/api/groups/mode')
async def group_mode(request: Request, user=Depends(ui)):
    """Traitement d'une serie / d'un film : '' (normal), 'high' (qualite haute), 'never' (jamais reencoder)."""
    body = await _json(request)
    name = str(body.get('name') or '')
    key = library.movie_key(name) if body.get('movie') else name
    if not name or not db.one('SELECT 1 FROM episodes WHERE series=? LIMIT 1', (key,)):
        raise HTTPException(404, 'serie ou film inconnu')
    try:
        n = await run_in_threadpool(jobs.set_group_mode, key, str(body.get('mode') or ''))
    except ValueError:
        raise HTTPException(400, 'mode inconnu')
    return {'ok': True, 'removed': n}


@app.get('/api/series/{name}/episodes')
def episodes(name: str, user=Depends(ui)):
    return {'episodes': _files(name), 'mode': jobs.group_mode(name)}


@app.get('/api/movies/{name}/files')
def movie_files(name: str, user=Depends(ui)):
    return {'files': _files(library.movie_key(name)), 'mode': jobs.group_mode(library.movie_key(name))}


@app.get('/api/poster/{name}')
def poster(name: str, kind: str = '', user=Depends(ui)):
    """Affiche d'une serie, ou d'un film avec ?kind=movie : cache -> fichier local -> Sonarr/Radarr -> TMDB -> OMDb."""
    movie = kind == 'movie'
    key = library.movie_key(name) if movie else name
    hdr = {'Cache-Control': 'private, max-age=86400'}
    path, hit = posters.cached(key)
    if path:
        return FileResponse(path, media_type='image/jpeg', headers=hdr)
    if hit:
        raise HTTPException(404)
    try:
        root = library.abs_path(config.MOVIE_PREFIX + name if movie else name)
    except ValueError:
        raise HTTPException(404)
    names = ('poster.jpg', 'folder.jpg', 'cover.jpg', 'poster.png', 'folder.png')
    if movie:
        names = (name + '-poster.jpg', name + '.jpg') + names
    for f in names:
        p = os.path.join(root if os.path.isdir(root) else os.path.dirname(root), f)
        if (os.path.isdir(root) or f.startswith(name)) and os.path.isfile(p):
            return FileResponse(p, headers=hdr)
    data = None
    arr = radarr if movie else sonarr
    if arr.configured():
        try:
            data = arr.poster(name)
        except Exception:
            data = None
    data = data or posters.lookup(name, 'movie' if movie else 'tv')
    saved = posters.store(key, data)
    if saved:
        return FileResponse(saved, media_type='image/jpeg', headers=hdr)
    raise HTTPException(404)


@app.delete('/api/posters/cache')
def posters_clear(user=Depends(ui)):
    n = posters.clear_cache()
    journal.info('posters', 'cache des affiches vide : %d fichier(s)' % n)
    return {'removed': n}


@app.post('/api/settings/posters-test')
def posters_test(user=Depends(ui)):
    try:
        res = posters.test()
    except Exception as e:
        raise HTTPException(400, str(e))
    if not res:
        raise HTTPException(400, 'aucune cle renseignee')
    return res


@app.post('/api/actions')
async def actions(request: Request, user=Depends(ui)):
    """Corps : {action, series: [noms]} ; avec kind='movie', les noms sont des films (onglet Films)."""
    b = await _json(request)
    if not isinstance(b.get('series', []), list):
        raise HTTPException(400, 'corps invalide')
    # hors de la boucle d'evenements : la mise en file relit la bibliotheque et lance ffprobe, ce qui pouvait
    # figer tout le hub (interface et agents) pendant de longues secondes
    return await run_in_threadpool(_action, b, user)


def _action(b, user):
    movie = b.get('kind') == 'movie'
    act, shown = b.get('action'), [str(n) for n in b.get('series', [])]
    keys = [library.movie_key(n) for n in shown] if movie else shown
    what = 'film(s)' if movie else 'serie(s)'
    arr, arr_name = (radarr, 'Radarr') if movie else (sonarr, 'Sonarr')
    if act not in ('scan', 'encode', 'cancel', 'hand_over', 'unmonitor'):
        journal.error('action', 'action inconnue recue de %s : %r' % (user, act))
        raise HTTPException(400, 'action inconnue : %r' % (act,))
    journal.info('action', '%s : %s sur %d %s : %s' % (user, act, len(shown), what, ', '.join(shown[:5]) + ('...' if len(shown) > 5 else '')))
    if act == 'scan':
        level = b.get('level') or db.get_settings()['scan']['level']
        n = library.enqueue_scan(keys, 'full' if level == 'full' else 'quick')
        journal.info('scan', 'scan %s lance : %d fichier(s) en attente' % (level, n))
        return {'queued': n}
    if act == 'encode':
        library.refresh()
        while library.probe_pending():
            pass
        rep = jobs.enqueue(keys, retry_bad=bool(b.get('retry_bad')))
        journal.info('queue', 'mise en file : %(enqueued)d ajoute(s), %(already_hevc)d deja HEVC, %(already_modern)d AV1/VP9 ignore(s), %(skipped_compact)d deja compact(s), %(skipped_bad)d defectueux ignore(s), %(already_queued)d deja en file, %(not_probed)d pas encore analyse(s), %(held)d abime(s) suivi(s) par Leanarr' % rep)
        return rep
    if act == 'unmonitor':
        if not arr.configured():
            raise HTTPException(400, "%s n'est pas configure (Parametres)" % arr_name)
        out = {'done': [], 'already': [], 'incomplete': {}, 'missing': [], 'errors': {}}
        for n, k in zip(shown, keys):
            ok, why = library.group_complete(k)
            if not ok:
                out['incomplete'][n] = why
                continue
            try:
                res, msg = radarr.unmonitor_movie(n) if movie else sonarr.unmonitor_series(n)
            except Exception as e:
                out['errors'][n] = str(e)
                continue
            {'fait': out['done'], 'deja': out['already'], 'absent': out['missing']}[res].append(n)
            if res == 'fait':
                journal.info(arr_name.lower(), '%s : suivi desactive dans %s (demande de %s)' % (n, arr_name, user))
        return out
    if act == 'cancel':
        n = jobs.cancel_series(keys)
        journal.info('queue', 'annulation : %d fichier(s) retire(s) de la file (les encodages en cours sont arretes)' % n)
        return {'canceled': n}
    if act == 'hand_over':
        n = damaged.hand_over_bad(keys)
        journal.info('action', '%s confie %d fichier(s) defectueux a Leanarr' % (user, n))
        return {'reported': n}
    raise HTTPException(400, 'action inconnue')


# ------------------------------------------------------------------ file d'attente
@app.get('/api/queue')
def queue(user=Depends(ui)):
    names = {h['id']: h['name'] for h in db.q('SELECT id,name FROM hosts')}
    rows = db.q("SELECT * FROM jobs WHERE status IN ('queued','claimed','encoding','uploading','verifying') "
                "ORDER BY " + jobs.order_sql() + " LIMIT 500")
    rows += db.q("SELECT * FROM jobs WHERE status IN ('done','failed','canceled','skipped') ORDER BY finished DESC LIMIT 80")
    rate = jobs.throughput()
    by_series, ratio = jobs.queue_by_series(rate)
    return {'paused': db.get_settings()['paused'], 'queued': _queued(), 'disks': disks.status(), 'trials': jobs.trials(),
            'eta_s': int(jobs.queue_remaining() / rate) if rate else None,
            'gain_est': sum(x['gain_est'] for x in by_series), 'ratio': round(ratio, 3),
            'by_series': [dict(x, series=library.display(x['series']), movie=library.is_movie(x['series']))
                          for x in by_series[:60]],
            'jobs': [{'id': r['id'], 'series': library.display(r['series']), 'kind': 'movie' if library.is_movie(r['series']) else 'series',
                      'file': r['path'].rsplit('/', 1)[-1],
                      'status': r['status'], 'progress': r['progress'], 'phase': r['phase'], 'speed': r['speed'],
                      'host': names.get(r['host_id']), 'gpu': r['gpu'], 'error': r['error'], 'attempts': r['attempts'],
                      'in_size': r['src_size'], 'out_size': r['out_size'], 'started': r['started']} for r in rows]}


@app.get('/api/logs')
def get_logs(request: Request, user=Depends(ui)):
    q = request.query_params
    try:
        limit, before = int(q.get('limit') or 300), int(q['before']) if q.get('before') else None
    except ValueError:
        raise HTTPException(400, 'limit / before : nombre attendu')
    return {'logs': journal.query(limit=limit, level=q.get('level'), source=q.get('source') or None,
                                  text=q.get('q') or None, before=before),
            'sources': [r['source'] for r in db.q('SELECT DISTINCT source FROM logs ORDER BY source')]}


@app.delete('/api/logs')
def clear_logs(request: Request, user=Depends(ui)):
    if request.query_params.get('confirm') != 'yes':
        raise HTTPException(400, 'confirmation requise')
    n = journal.clear()
    journal.warn('system', '%s vide le journal (%d ligne(s))' % (user, n))
    return {'removed': n}


@app.post('/api/jobs/{job_id}/cancel')
def job_cancel(job_id: int, user=Depends(ui)):
    jobs.cancel_job(job_id)
    journal.info('queue', '%s annule le job %d' % (user, job_id))
    return {'ok': True}


@app.post('/api/jobs/{job_id}/prioritize')
async def job_prioritize(job_id: int, request: Request, user=Depends(ui)):
    force = bool((await _json(request, strict=False)).get('force'))
    r = jobs.prioritize_job(job_id, force=force)
    if not r['ok']:
        raise HTTPException(409, 'ce fichier n\'est plus en attente')
    journal.info('queue', '%s %s le job %d%s' % (user, 'force' if force else 'met en priorite', job_id,
                 ' (job %d interrompu)' % r['preempted'] if r['preempted'] else ''))
    r['paused'] = db.get_settings()['paused']
    return r


@app.post('/api/jobs/{job_id}/try')
def job_try(job_id: int, user=Depends(ui)):
    """Essai : ce seul fichier est encode, la file reste en pause pour les autres."""
    if not jobs.try_job(job_id):
        raise HTTPException(409, "ce fichier n'est plus en attente")
    journal.info('queue', '%s essaie le job %d (la file reste en pause)' % (user, job_id))
    return {'ok': True}


@app.post('/api/jobs/{job_id}/retry')
def job_retry(job_id: int, user=Depends(ui)):
    ok = jobs.retry_job(job_id)
    journal.info('queue', '%s relance le job %d : %s' % (user, job_id, 'remis en file' if ok else 'impossible'))
    return {'ok': ok}


# ------------------------------------------------------------------ echecs
@app.get('/api/failures')
def failures(user=Depends(ui)):
    """Echecs definitifs pas encore relances ni ecartes, regroupes par cause."""
    names = {h['id']: h['name'] for h in db.q('SELECT id,name FROM hosts')}
    known = {r['path'] for r in db.q("SELECT path FROM episodes WHERE path IN (SELECT path FROM jobs WHERE status='failed')")}
    groups = {}
    for r in jobs.open_failures():
        groups.setdefault(jobs.cause_of(r['error']), []).append(
            {'id': r['id'], 'series': library.display(r['series']), 'kind': 'movie' if library.is_movie(r['series']) else 'series',
             'file': r['path'].rsplit('/', 1)[-1], 'error': r['error'], 'host': names.get(r['host_id']), 'gpu': r['gpu'],
             'attempts': r['attempts'], 'finished': r['finished'], 'size': r['src_size'], 'exists': r['path'] in known})
    order = [k for k, *_ in jobs.CAUSES]
    out = [{'cause': k, 'label': jobs.CAUSE_INFO[k][0], 'hint': jobs.CAUSE_INFO[k][1], 'jobs': groups[k]}
           for k in sorted(groups, key=lambda k: (-len(groups[k]), order.index(k)))]
    return {'groups': out, 'total': sum(len(g['jobs']) for g in out)}


def _failure_ids(b):
    ids = b.get('ids')
    if not isinstance(ids, list) or not ids or len(ids) > 5000 or not all(isinstance(i, int) for i in ids):
        raise HTTPException(400, 'ids : liste de numeros de jobs attendue')
    return ids


@app.post('/api/failures/retry')
async def failures_retry(request: Request, user=Depends(ui)):
    b = await _json(request)
    ids = _failure_ids(b)
    front = b.get('front') is True
    n = jobs.retry_failures(ids, front)
    journal.info('queue', '%s relance %d echec(s) sur %d%s' % (user, n, len(ids), ' en tete de file' if front else ''))
    return {'retried': n, 'paused': db.get_settings()['paused']}


@app.post('/api/failures/dismiss')
async def failures_dismiss(request: Request, user=Depends(ui)):
    ids = _failure_ids(await _json(request))
    n = jobs.dismiss_failures(ids)
    journal.info('queue', '%s ecarte %d echec(s)' % (user, n))
    return {'dismissed': n}


@app.post('/api/failures/hand_over')
async def failures_hand_over(request: Request, user=Depends(ui)):
    """Fichiers confies a Leanarr : signales dans la liste, rien n'est retire ni demande a Sonarr / Radarr."""
    ids = _failure_ids(await _json(request))
    n = await run_in_threadpool(damaged.hand_over_failures, ids)
    journal.info('action', '%s confie %d fichier(s) abime(s) a Leanarr' % (user, n))
    return {'reported': n}


# ------------------------------------------------------------------ fichiers abimes suivis avec Leanarr
@app.get('/api/damaged')
def damaged_list(user=Depends(ui)):
    return {'items': damaged.listing(), 'library': damaged.library_progress(), 'holds': holds.listing()}


@app.post('/api/damaged/{did}/ignore')
def damaged_ignore(did: int, user=Depends(ui)):
    try:
        v = damaged.ignore(did)
    except damaged.DamagedError as e:
        raise _req_error(e)
    journal.info('action', '%s ecarte %s de la liste des fichiers abimes' % (user, v['path']))
    return v


@app.post('/api/holds/{hid}/release')
def hold_release(hid: int, user=Depends(ui)):
    try:
        v = holds.release(hid)
    except damaged.DamagedError as e:
        raise _req_error(e)
    journal.info('action', '%s libere %s (reparation)' % (user, v['path']))
    return v


# ------------------------------------------------------------------ statistiques
def _host_stats(week):
    """Statistiques par PC et par carte (hub 1.42.0) : fichiers, place gagnee, gain moyen, temps moyen par fichier,
    debit en encodage, echecs (definitifs, hors sources abimees reperees d'avance), cette semaine."""
    rows = db.q("SELECT j.host_id, COALESCE(j.gpu,'') gpu, "
                "SUM(j.status='done' AND j.src_size>0 AND j.out_size>0) n, "
                "SUM(CASE WHEN j.status='done' AND j.out_size>0 THEN j.src_size-j.out_size ELSE 0 END) saved, "
                "SUM(CASE WHEN j.status='done' AND j.out_size>0 THEN j.src_size ELSE 0 END) src, "
                "SUM(j.status='failed') failed, SUM(j.status='skipped') skipped, "
                "SUM(j.status='done' AND j.out_size>0 AND j.finished>?) wn, "
                "SUM(CASE WHEN j.status='done' AND j.out_size>0 AND j.finished>? THEN j.src_size-j.out_size ELSE 0 END) wsaved "
                "FROM jobs j WHERE j.host_id IS NOT NULL AND j.status IN ('done','failed','skipped') "
                "GROUP BY j.host_id, COALESCE(j.gpu,'')", (week, week))
    times = {}
    for r in db.q("SELECT host_id, COALESCE(gpu,'') gpu, started, finished FROM jobs WHERE host_id IS NOT NULL "
                  "AND status='done' AND src_size>0 AND out_size>0 AND started>0"):
        times.setdefault((r['host_id'], r['gpu']), []).append((r['started'], r['finished']))
    rows = [dict(r, busy=jobs.busy_seconds(times.get((r['host_id'], r['gpu']), []))) for r in rows]
    hosts = {h['id']: dict(h) for h in db.q('SELECT id,name,info FROM hosts')}

    def gpu_name(hid, gpu):
        if gpu == 'cpu':
            return 'CPU'
        try:
            info = json.loads((hosts.get(hid) or {}).get('info') or '{}')
        except (ValueError, TypeError):
            info = {}
        g = next((x for x in info.get('gpus') or [] if str(x.get('id')) == gpu), None)
        return (g or {}).get('name') or {'qsv': 'Intel Quick Sync', 'vaapi': 'VAAPI', 'amf': 'AMD AMF'}.get(gpu) or \
            ('GPU ' + gpu if gpu else '?')

    def card(r, name):
        n, src, busy = r['n'] or 0, r['src'] or 0, r['busy'] or 0
        tried = n + (r['failed'] or 0)
        return {'name': name, 'n': n, 'saved': r['saved'] or 0, 'week_n': r['wn'] or 0, 'week_saved': r['wsaved'] or 0,
                'gain_pct': round(100 * (r['saved'] or 0) / src, 1) if src else None,
                'min_per_file': round(busy / n / 60, 1) if n and busy else None,
                # debit pendant qu'il encode (Go de source par heure)
                'gb_per_hour': round(src / busy * 3600 / 1e9, 1) if busy else None,
                'failed': r['failed'] or 0, 'skipped': r['skipped'] or 0,
                'fail_pct': round(100 * (r['failed'] or 0) / tried, 1) if tried else None}

    out = {}
    for r in rows:
        h = out.setdefault(r['host_id'], {'rows': [], 'name': (hosts.get(r['host_id']) or {}).get('name') or '?'})
        h['rows'].append(r)
    res = []
    for hid, h in out.items():
        tot = {k: sum((r[k] or 0) for r in h['rows']) for k in ('n', 'saved', 'src', 'busy', 'failed', 'skipped', 'wn', 'wsaved')}
        x = card(tot, h['name'])
        x['gpus'] = sorted((card(r, gpu_name(hid, r['gpu'])) for r in h['rows'] if r['gpu'] and (r['n'] or r['failed'])),
                           key=lambda g: -g['saved'])
        res.append(x)
    return sorted(res, key=lambda x: -x['saved'])


@app.get('/api/stats')
def stats(user=Depends(ui)):
    """Espace gagne par les encodages valides (jobs 'done' avec taille avant/apres)."""
    done = "status='done' AND src_size>0 AND out_size>0"
    t = db.q("SELECT COUNT(*) n, COALESCE(SUM(src_size),0) a, COALESCE(SUM(out_size),0) b, MIN(finished) first, "
             "COALESCE(SUM(finished-started),0) busy FROM jobs WHERE " + done)[0]
    before, after = t['a'] or 0, t['b'] or 0
    ratio = (after / before) if before else None

    day = 86400
    daily = db.q("SELECT CAST(finished/%d AS INTEGER) d, COUNT(*) n, SUM(src_size-out_size) saved FROM jobs WHERE %s "
                 "AND finished IS NOT NULL GROUP BY d ORDER BY d" % (day, done))
    top = db.q("SELECT series, COUNT(*) n, SUM(src_size) a, SUM(out_size) b FROM jobs WHERE %s "
               "GROUP BY series ORDER BY SUM(src_size-out_size) DESC LIMIT 8" % done)
    week = time.time() - 7 * day
    hosts = _host_stats(week)
    rate = jobs.throughput()

    # Ce qui reste a encoder, estime avec le ratio mesure (repli : -50 %).
    todo = db.q("SELECT COUNT(*) n, COALESCE(SUM(size),0) s FROM episodes "
                "WHERE probe IS NOT NULL AND bad=0 AND codec NOT IN " + _kept_sql())[0]
    r = ratio if ratio else 0.5
    return {
        'done': t['n'] or 0, 'before': before, 'after': after, 'saved': before - after,
        'percent': round(100 * (1 - ratio), 1) if ratio is not None else None,
        'busy_s': t['busy'] or 0, 'first': t['first'],
        'daily': [{'day': d['d'] * day, 'n': d['n'], 'saved': d['saved'] or 0} for d in daily],
        'series': [{'name': library.display(x['series']), 'movie': library.is_movie(x['series']), 'n': x['n'], 'before': x['a'], 'after': x['b'],
                    'saved': x['a'] - x['b']} for x in top],
        'hosts': hosts,
        'todo': {'files': todo['n'] or 0, 'size': todo['s'] or 0, 'estimated_saving': int(todo['s'] * (1 - r)),
                 'ratio_used': round(r, 3), 'measured': ratio is not None,
                 'eta_s': int(todo['s'] / rate) if rate else None},
        'rate_gb_per_hour': round(rate * 3600 / 1e9, 1) if rate else None,
    }


# ------------------------------------------------------------------ API pour les outils tiers (lecture seule)
def _agent_state(h):
    """Etat d'un agent en un mot (codes stables pour les outils tiers, meme logique que l'onglet Hosts)."""
    v = _host_view(h, '')
    w = v['wake'] or {}
    if not v['online']:
        if w.get('etat') == 'veille':
            return 'sleeping'
        if w.get('waking') or w.get('etat') == 'reveil':
            return 'waking'
        return 'offline'
    if v['update']['updating'] or v['update']['draining']:
        return 'updating'
    if v['running']:
        return 'paused' if (v['waiting'] or '').startswith(('jeu en cours', 'carte utilisee')) else 'working'
    if not v['enabled']:
        return 'disabled'
    if v['waiting']:
        return 'paused'
    return 'available'


@app.get('/api/v1/status')
def v1_status(who=Depends(reader)):
    agents_out = []
    for h in db.q('SELECT * FROM hosts ORDER BY name'):
        info = json.loads(h['info'] or '{}')
        n = db.one("SELECT COUNT(*) c FROM jobs WHERE host_id=? AND status IN ('claimed','encoding','uploading')",
                   (h['id'],))['c']
        agents_out.append({'name': h['name'], 'state': _agent_state(h), 'enabled': bool(h['enabled']),
                           'online': bool(h['last_seen'] and time.time() - h['last_seen'] < 45),
                           'version': info.get('version'), 'running': n,
                           'lastSeen': publicapi._ts(h['last_seen'])})
    return {'appName': 'Reencodearr', 'version': config.VERSION, 'paused': db.get_settings()['paused'],
            'queued': _queued(), 'agents': agents_out}


@app.get('/api/v1/items')
def v1_items(request: Request, who=Depends(reader)):
    kind = request.query_params.get('type') or None
    if kind not in (None, 'movie', 'episode'):
        raise HTTPException(400, 'type : movie ou episode')
    since = publicapi.parse_since(request.query_params.get('since'))
    if since is None:
        raise HTTPException(400, 'since : date ISO 8601 (2026-12-01 ou 2026-12-01T20:00:00Z) ou horodatage Unix')
    return publicapi.items(kind, since)


@app.get('/api/v1/items/{source}/{arr_id}')
def v1_item(source: str, arr_id: int, who=Depends(reader)):
    if source not in ('radarr', 'sonarr'):
        raise HTTPException(400, 'source : radarr ou sonarr')
    it = publicapi.item(source, arr_id)
    if not it:
        raise HTTPException(404, 'pas reencode')
    return it


@app.get('/api/v1/stats')
def v1_stats(who=Depends(reader)):
    return publicapi.stats()


@app.get('/api/v1/queue')
def v1_queue(request: Request, who=Depends(reader)):
    try:
        limit = max(1, min(int(request.query_params.get('limit') or 200), 5000))
    except ValueError:
        raise HTTPException(400, 'limit : nombre entier')
    names = {h['id']: h['name'] for h in db.q('SELECT id,name FROM hosts')}
    rows = db.q("SELECT * FROM jobs WHERE status IN ('queued','claimed','encoding','uploading','verifying') "
                "ORDER BY " + jobs.order_sql() + " LIMIT ?", (limit,))
    codecs = {r['path']: r['codec'] for r in db.q(
        "SELECT e.path, e.codec FROM episodes e JOIN jobs j ON j.path=e.path WHERE j.status IN "
        "('queued','claimed','encoding','uploading','verifying')")}
    running = db.one("SELECT COUNT(*) c FROM jobs WHERE status IN ('claimed','encoding','uploading','verifying')")['c']
    return {'paused': db.get_settings()['paused'], 'queued': _queued(), 'running': running,
            'items': [{'id': r['id'], 'type': 'movie' if library.is_movie(r['path']) else 'episode',
                       'title': library.display(r['series']), 'path': library.abs_path(r['path']),
                       'status': r['status'], 'progress': r['progress'], 'phase': r['phase'],
                       'host': names.get(r['host_id']), 'sizeBefore': r['src_size'],
                       'codecBefore': codecs.get(r['path']), 'priority': bool(r['urgent']),
                       'startedAt': publicapi._ts(r['started']) if r['status'] != 'queued' else None}
                      for r in rows]}


def _req_error(e):
    return HTTPException(e.status, str(e))


@app.post('/api/v1/requests')
async def v1_request_create(request: Request, who=Depends(writer)):
    """Un outil tiers propose un reencodage (au lieu d'un telechargement). Le hub le met en attente de validation
    dans l'onglet File : rien n'est lance sans accord."""
    b = await _json(request)
    source = str(b.get('source') or '').lower()
    try:
        arr_id = int(b.get('arrId'))
    except (TypeError, ValueError):
        raise HTTPException(400, 'arrId : nombre entier (episodeFileId Sonarr ou movieId Radarr)')
    if source not in ('radarr', 'sonarr'):
        raise HTTPException(400, 'source : radarr ou sonarr')
    try:
        view, created = await run_in_threadpool(publicapi.create_request, source, arr_id)
    except publicapi.RequestError as e:
        raise _req_error(e)
    return JSONResponse(view, status_code=202 if created else 200)


@app.get('/api/v1/requests')
def v1_requests(request: Request, who=Depends(reader)):
    st = request.query_params.get('status') or None
    if st not in (None, 'pending', 'accepted', 'rejected'):
        raise HTTPException(400, 'status : pending, accepted ou rejected')
    return publicapi.list_requests(st)


@app.get('/api/v1/requests/{rid}')
def v1_request(rid: int, who=Depends(reader)):
    r = db.one('SELECT * FROM api_requests WHERE id=?', (rid,))
    if not r:
        raise HTTPException(404, 'demande inconnue')
    return publicapi.request_view(r)


@app.get('/api/v1/damaged')
def v1_damaged(request: Request, who=Depends(reader)):
    st = request.query_params.get('status') or None
    if st not in (None, 'all') + damaged.STATUSES:
        raise HTTPException(400, 'status : all, ' + ', '.join(damaged.STATUSES))
    return damaged.listing(st)


@app.get('/api/v1/damaged/{did}')
def v1_damaged_one(did: int, who=Depends(reader)):
    try:
        return damaged.view(did)
    except damaged.DamagedError as e:
        raise _req_error(e)


@app.post('/api/v1/damaged/{did}/replacing')
def v1_damaged_replacing(did: int, who=Depends(writer)):
    """Leanarr s'occupe de ce fichier : plus de reencodage pendant 48 h (rappeler pour prolonger)."""
    try:
        return damaged.replacing(did)
    except damaged.DamagedError as e:
        raise _req_error(e)


@app.post('/api/v1/damaged/{did}/replaced')
async def v1_damaged_replaced(did: int, request: Request, who=Depends(writer)):
    """Le nouveau fichier est en place : controle en arriere-plan, resultat dans GET /api/v1/damaged/{id}."""
    arr_id, name = _new_file(await _json(request, strict=False))
    try:
        return JSONResponse(await run_in_threadpool(damaged.replaced, did, arr_id, name), status_code=202)
    except damaged.DamagedError as e:
        raise _req_error(e)


def _new_file(b):
    """(arrId, fileName) facultatifs du corps d'une annonce « c'est remplace »."""
    arr_id, name = b.get('arrId'), b.get('fileName')
    if arr_id is not None and (type(arr_id) is not int or not 0 < arr_id < 2 ** 63):
        raise HTTPException(400, 'arrId : nombre entier (episodeFileId Sonarr ou movieId Radarr)')
    if name is not None and (not isinstance(name, str) or not name or len(name) > 1000):
        raise HTTPException(400, 'fileName : nom du nouveau fichier, sans dossier')
    return arr_id, name


# ------------------------------------------------------------------ titres en reparation (signalements)
async def _v1(fn, *args):
    try:
        return await run_in_threadpool(fn, *args)
    except (damaged.DamagedError, publicapi.RequestError) as e:
        raise _req_error(e)


def _arr(source, arr_id):
    source = str(source or '').lower()
    if source not in ('radarr', 'sonarr'):
        raise HTTPException(400, 'source : radarr ou sonarr')
    if type(arr_id) is not int or not 0 < arr_id < 2 ** 63:
        raise HTTPException(400, 'arrId : nombre entier (episodeFileId Sonarr ou movieId Radarr)')
    return source, arr_id


@app.get('/api/v1/files/{source}/{arr_id}')
async def v1_file(source: str, arr_id: int, who=Depends(reader)):
    """Ce que le hub sait d'un fichier de la videotheque, reencode ou non."""
    return await _v1(holds.file_card, *_arr(source, arr_id))


@app.get('/api/v1/holds')
def v1_holds(request: Request, who=Depends(reader)):
    st = request.query_params.get('status') or None
    if st not in (None, 'all') + holds.STATUSES:
        raise HTTPException(400, 'status : all, ' + ', '.join(holds.STATUSES))
    return holds.listing(st)


@app.post('/api/v1/holds')
async def v1_hold_create(request: Request, who=Depends(writer)):
    """Un outil tiers repare ce titre : plus de reencodage pendant 48 h."""
    b = await _json(request)
    view, created = await _v1(holds.create, *_arr(b.get('source'), b.get('arrId')), b)
    return JSONResponse(view, status_code=201 if created else 200)


@app.get('/api/v1/holds/{hid}')
async def v1_hold(hid: int, who=Depends(reader)):
    return await _v1(holds.view, hid)


@app.post('/api/v1/holds/{hid}/renew')
async def v1_hold_renew(hid: int, request: Request, who=Depends(writer)):
    return await _v1(holds.renew, hid, await _json(request, strict=False))


@app.post('/api/v1/holds/{hid}/release')
async def v1_hold_release(hid: int, request: Request, who=Depends(writer)):
    return await _v1(holds.release, hid, (await _json(request, strict=False)).get('outcome'))


@app.post('/api/v1/holds/{hid}/replaced')
async def v1_hold_replaced(hid: int, request: Request, who=Depends(writer)):
    """Le remplacant est en place : controle en arriere-plan, resultat dans GET /api/v1/holds/{id}."""
    arr_id, name = _new_file(await _json(request, strict=False))
    return JSONResponse(await _v1(holds.replaced, hid, arr_id, name), status_code=202)


@app.get('/api/requests')
def requests_list(user=Depends(ui)):
    return {'requests': publicapi.list_requests(limit=50), 'pending': publicapi.pending_count()}


@app.post('/api/requests/{rid}/{decision}')
def requests_decide(rid: int, decision: str, user=Depends(ui)):
    if decision not in ('accept', 'reject'):
        raise HTTPException(404)
    try:
        return publicapi.decide(rid, decision == 'accept', user)
    except publicapi.RequestError as e:
        raise _req_error(e)


@app.get('/api/apikey')
def apikey_get(user=Depends(ui)):
    return {'key': publicapi.read_key(), 'write_key': publicapi.write_key()}


@app.post('/api/apikey/regenerate')
async def apikey_regenerate(request: Request, user=Depends(ui)):
    kind = (await _json(request, strict=False)).get('kind') or 'read'
    if kind not in ('read', 'write'):
        raise HTTPException(400, 'kind : read ou write')
    return {'key': publicapi.regenerate(kind), 'kind': kind}


# ------------------------------------------------------------------ parametres
def _mask(s):
    s = json.loads(json.dumps(s))
    for k in ('sonarr', 'radarr'):
        if s[k]['api_key']:
            s[k]['api_key'] = '********'
    for k in ('tmdb_key', 'omdb_key'):
        if s['posters'][k]:
            s['posters'][k] = '********'
    for k in ('jellyfin_key', 'jellyfin2_key', 'jellyfin_refresh_key', 'jellyfin2_refresh_key'):
        if s['transfer'].get(k):
            s['transfer'][k] = '********'
    if s['pool']['api_key']:
        s['pool']['api_key'] = '********'
    return s


@app.get('/api/settings')
def get_settings(user=Depends(ui)):
    q = jobs.quarantine_info()
    jobs.QUARANTINE.update(q, t=time.time())
    return {'settings': _mask(db.get_settings()), 'quarantine': q}


def _coerce(default, v):
    """Ramene une valeur au type de sa valeur par defaut (protege la base contre un fichier importe bancal)."""
    if isinstance(default, bool):
        if isinstance(v, str):
            return v.strip().lower() in ('1', 'true', 'oui', 'yes', 'on')
        return bool(v)
    if isinstance(default, int):
        return int(v)
    if isinstance(default, float):
        return float(v)
    if isinstance(default, str):
        return str(v)
    return v


def _clean_settings(b):
    """Valide et normalise un lot de parametres (formulaire ou fichier importe). Leve HTTPException(400)."""
    b = {k: v for k, v in b.items() if k in db.DEFAULTS and k not in ('setup_done', 'known_ips')}   # reserves au hub
    try:
        for k in list(b):
            d = db.DEFAULTS[k]
            if isinstance(d, dict):
                if not isinstance(b[k], dict):
                    raise HTTPException(400, '%s : objet attendu' % k)
                b[k] = {a: _coerce(d[a], v) for a, v in b[k].items() if a in d}
            else:
                b[k] = _coerce(d, b[k])
    except (TypeError, ValueError, OverflowError):
        raise HTTPException(400, 'valeur invalide dans les parametres')
    ko = b.get('keep_original')
    if isinstance(ko, dict):
        for k, hi in (('days', 60), ('min_free_gb', 100000)):
            if k in ko:
                ko[k] = max(0, min(hi, ko[k]))
    if 'quarantine_alert_gb' in b:
        b['quarantine_alert_gb'] = max(0, min(100000, b['quarantine_alert_gb']))
    q = b.get('quality')
    if q:
        for k, hi in (('cq', 51), ('lookahead', 64), ('bframes', 4), ('cpu_crf', 51), ('maxrate_pct', 300)):
            if k in q:
                q[k] = max(0, min(hi, q[k]))
        if 'qsv_quality' in q:
            q['qsv_quality'] = max(1, min(51, q['qsv_quality']))
        if 'amd_qp' in q:
            q['amd_qp'] = max(1, min(51, q['amd_qp']))
        if 'qsv_preset' in q and q['qsv_preset'] not in ('veryfast', 'faster', 'fast', 'medium', 'slow', 'slower',
                                                         'veryslow'):
            q['qsv_preset'] = 'slow'
        if 'preset' in q and q['preset'] not in ('p1', 'p2', 'p3', 'p4', 'p5', 'p6', 'p7'):
            q['preset'] = 'p6'
        if 'tune' in q and q['tune'] not in ('hq', 'll', 'ull', 'lossless'):
            q['tune'] = 'hq'
        if 'cpu_preset' in q and q['cpu_preset'] not in ('ultrafast', 'superfast', 'veryfast', 'faster', 'fast',
                                                         'medium', 'slow', 'slower', 'veryslow'):
            q['cpu_preset'] = 'medium'
    if b.get('replace_mode') not in (None, 'replace', 'quarantine'):
        raise HTTPException(400, 'replace_mode invalide')
    sc = b.get('scan')
    if sc:
        if 'level' in sc and sc['level'] not in ('quick', 'full'):
            sc['level'] = 'quick'
        if 'concurrency' in sc:
            sc['concurrency'] = max(1, min(16, sc['concurrency']))
    for k in ('sonarr', 'radarr'):
        sn = b.get(k)
        if sn:
            if sn.get('api_key') == '********':
                sn['api_key'] = db.get_settings()[k]['api_key']
            elif 'api_key' in sn:
                sn['api_key'] = sn['api_key'].strip()
            if 'url' in sn:
                sn['url'] = sn['url'].strip().rstrip('/')
    pc = b.get('posters')
    if pc:
        cur = db.get_settings()['posters']
        for k in ('tmdb_key', 'omdb_key'):
            if pc.get(k) == '********':
                pc[k] = cur[k]
            elif k in pc:
                pc[k] = pc[k].strip()
        if 'language' in pc and not re.fullmatch(r'[a-z]{2}-[A-Z]{2}', pc['language']):
            pc['language'] = 'fr-FR'
    if 'public_url' in b:
        b['public_url'] = _check_url(b['public_url'], 'URL publique du hub')
    if 'remote_url' in b:
        b['remote_url'] = _check_url(b['remote_url'], 'Adresse du hub pour les hosts a distance')
    tr = b.get('transfer')
    if isinstance(tr, dict):
        for p in ('jellyfin', 'jellyfin2'):
            for k in (p + '_key', p + '_refresh_key'):
                if tr.get(k) == '********':
                    tr[k] = db.get_settings()['transfer'].get(k, '')
                elif k in tr:
                    tr[k] = re.sub(r'[^0-9A-Za-z]', '', str(tr[k] or ''))[:64]
            if p + '_paths' in tr:
                tr[p + '_paths'] = ', '.join('%s=%s' % ab for ab in bandwidth.parse_paths(tr[p + '_paths'])
                                             if all(re.fullmatch(r'/[\w ./+-]{0,200}', x) for x in ab))[:600]
            if p + '_url' in tr:
                tr[p + '_url'] = _check_url(tr[p + '_url'], 'Adresse de Jellyfin')
        if 'remote_max_mbs' in tr:
            tr['remote_max_mbs'] = max(0.0, min(10000.0, float(tr['remote_max_mbs'] or 0)))
        if 'jellyfin_pct' in tr:
            tr['jellyfin_pct'] = max(5, min(100, int(tr['jellyfin_pct'] or 0)))
        if 'night_mbs' in tr:
            tr['night_mbs'] = max(0.0, min(10000.0, float(tr['night_mbs'] or 0)))
        for k in ('night_from', 'night_to'):
            if k in tr:
                tr[k] = max(0, min(23, int(tr[k] or 0)))
        if 'jellyfin_group' in tr:
            tr['jellyfin_group'] = tr['jellyfin_group'] is True
        if 'relay_ips' in tr:
            tr['relay_ips'] = ','.join(x for x in re.split(r'[\s,;]+', str(tr['relay_ips'] or ''))
                                       if re.fullmatch(r'[0-9a-fA-F:.]{2,45}', x))[:300]
    fr = b.get('fragile')
    if isinstance(fr, dict):
        fr.pop('renewed', None)         # date du clic « nouveaux disques » : reservee au hub
        if 'max_mbs' in fr:             # en dessous de 5 Mo/s, un gros film mettrait des heures a partir
            fr['max_mbs'] = 0 if fr['max_mbs'] <= 0 else max(5, min(10000, fr['max_mbs']))
        if 'hours' in fr:
            fr['hours'] = fr['hours'].replace(' ', '')
            if fr['hours'] and (not disks.HOURS.match(fr['hours']) or fr['hours'][:5] == fr['hours'][6:]):
                raise HTTPException(400, 'Disques fragiles, horaires : format HH:MM-HH:MM, par exemple 01:00-09:00')
    pl = b.get('pool')
    if isinstance(pl, dict):
        if 'url' in pl:
            pl['url'] = _check_url(pl['url'], 'Adresse du TrueNAS')
            if pl['url'] and not pl['url'].startswith('https://'):
                raise HTTPException(400, 'Adresse du TrueNAS : https:// obligatoire (le TrueNAS revoque une cle envoyee en clair)')
        if 'name' in pl:
            pl['name'] = re.sub(r'[^\w.-]', '', pl['name'])[:60] or 'DATA2'
        if 'user' in pl:
            pl['user'] = re.sub(r'[^\w.@-]', '', pl['user'])[:60]
        if pl.get('api_key') == '********':
            pl['api_key'] = db.get_settings()['pool']['api_key']
        elif 'api_key' in pl:
            pl['api_key'] = re.sub(r'[^\w.-]', '', pl['api_key'])[:200]
    wk = b.get('wake')
    if isinstance(wk, dict):
        if 'url' in wk:
            wk['url'] = _check_url(wk['url'], 'Adresse du service de reveil')
        if 'client' in wk:
            wk['client'] = str(wk['client'] or '').strip().lower()
            if not re.fullmatch(r'[a-z0-9-]{1,40}', wk['client']):
                raise HTTPException(400, 'nom aupres du service de reveil : minuscules, chiffres et tirets')
    nt = b.get('notify')
    if isinstance(nt, dict):
        if 'url' in nt:
            nt['url'] = _check_url(nt['url'], 'Adresse du service d alertes')
        if 'recipient' in nt:
            nt['recipient'] = re.sub(r'[^\w.@+-]', '', str(nt['recipient'] or 'admin'))[:60] or 'admin'
    for k in ('sonarr', 'radarr'):
        u = (b.get(k) or {}).get('url')
        if u and not re.match(r'https?://[^/\s]+', u):
            raise HTTPException(400, "URL %s : elle doit commencer par http:// ou https://" % k.capitalize())
    if 'tolerance_s' in b:
        b['tolerance_s'] = max(0.0, b['tolerance_s'])
    if 'min_gain_pct' in b:
        b['min_gain_pct'] = max(0, min(90, b['min_gain_pct']))
    if 'max_attempts' in b:
        b['max_attempts'] = max(1, min(10, b['max_attempts']))
    if 'lease_s' in b:      # bail d'un agent sans nouvelles : trop court, un transfert lent serait repris ailleurs
        b['lease_s'] = max(60, min(86400, b['lease_s']))
    if 'queue_order' in b and b['queue_order'] not in jobs.QUEUE_ORDERS:
        raise HTTPException(400, 'ordre de la file : order ou biggest')
    if 'high_delta' in b:
        b['high_delta'] = max(1, min(10, int(b['high_delta'] or 4)))
    spc = b.get('space')
    if isinstance(spc, dict):
        if 'alert_pct' in spc:
            spc['alert_pct'] = max(0, min(100, int(spc['alert_pct'] or 0)))
        if 'label' in spc:
            spc['label'] = re.sub(r'[^\w .()-]', '', str(spc['label'] or ''))[:30] or 'DATA2'
    ac = b.get('audio_compat')
    if isinstance(ac, dict):
        if 'enabled' in ac:
            ac['enabled'] = bool(ac['enabled'])
        if 'bitrate_kbps' in ac:
            ac['bitrate_kbps'] = max(192, min(1024, int(float(ac['bitrate_kbps'] or 384))))
    bc = b.get('backup_copy')
    if isinstance(bc, dict):
        if 'dir' in bc:
            v = str(bc['dir'] or '').strip().rstrip('/')
            if v and not re.fullmatch(r'/[\w ./+-]{1,200}', v):
                raise HTTPException(400, 'Dossier de copie : chemin absolu attendu, par exemple /backup-copy')
            bc['dir'] = v
        if 'keep' in bc:
            bc['keep'] = max(1, min(30, int(bc['keep'] or 4)))
    vm = b.get('vmaf')
    if isinstance(vm, dict):
        for k, lo, hi in (('every', 0, 1000), ('seconds', 5, 120), ('min_score', 0, 100)):
            if k in vm:
                vm[k] = max(lo, min(hi, int(float(vm[k] or 0))))
        if 'keep_below' in vm:
            vm['keep_below'] = bool(vm['keep_below'])
    av = b.get('av1')
    if isinstance(av, dict):
        if 'reencode' in av:
            av['reencode'] = bool(av['reencode'])
        if 'max_growth_pct' in av:
            av['max_growth_pct'] = min(1000, max(0, int(av['max_growth_pct'] or 0)))
    return b


@app.post('/api/settings/jellyfin-test')
async def jellyfin_test(request: Request, user=Depends(ui)):
    b = await _json(request)
    cur = db.get_settings()['transfer']
    p = 'jellyfin2' if b.get('slot') == 2 else 'jellyfin'
    url = _check_url(str(b.get('url') or cur[p + '_url'] or ''), 'Adresse de Jellyfin')
    key = str(b.get('key') or '')
    key = cur[p + '_key'] if key in ('', '********') else re.sub(r'[^0-9A-Za-z]', '', key)
    if not url or not key:
        raise HTTPException(400, 'adresse ou cle API de Jellyfin manquante')
    try:
        n, outside = await asyncio.to_thread(bandwidth.test, url, key)
    except Exception as e:
        raise HTTPException(502, 'Jellyfin injoignable ou cle refusee : %s' % str(e)[:150])
    return {'sessions': n, 'watching': outside}


@app.post('/api/settings/jellyfin-refresh-test')
async def jellyfin_refresh_test(request: Request, user=Depends(ui)):
    """Verifie la cle « Reencodearr » sans rien faire relire : Media/Updated avec une liste vide."""
    b = await _json(request)
    cur = db.get_settings()['transfer']
    p = 'jellyfin2' if b.get('slot') == 2 else 'jellyfin'
    url = _check_url(str(b.get('url') or cur[p + '_url'] or ''), 'Adresse de Jellyfin')
    key = str(b.get('key') or '')
    key = cur.get(p + '_refresh_key', '') if key in ('', '********') else re.sub(r'[^0-9A-Za-z]', '', key)
    if not url or not key:
        raise HTTPException(400, 'adresse ou cle « Reencodearr » de Jellyfin manquante')
    try:
        await asyncio.to_thread(bandwidth.media_updated, url, key, [])
    except Exception as e:
        raise HTTPException(502, 'Jellyfin injoignable ou cle refusee : %s' % str(e)[:150])
    return {'ok': True}


@app.post('/api/settings/notify-test')
def notify_test(user=Depends(ui)):
    if not notify.configured():
        raise HTTPException(400, 'adresse du service d alertes non reglee')
    ok = notify.send('test-%d' % time.time(), notify.fmt('✅', 'Test', '🟢', 'Alertes Reencodearr actives',
                     'Ce message confirme que le hub sait vous prévenir.'), wait=True)
    if not ok:
        raise HTTPException(502, 'envoi refuse ou service injoignable (voir le Journal, source notify)')
    return {'ok': True}


@app.post('/api/settings/pool-test')
async def pool_test(user=Depends(ui)):
    """Lit l'etat du pool avec les reglages enregistres."""
    p = db.get_settings()['pool']
    if not truenas.configured(p):
        raise HTTPException(400, 'adresse, utilisateur ou cle du TrueNAS manquants')
    truenas.forget_pin()        # test demande a la main : le certificat actuel est accepte
    try:
        d = await asyncio.to_thread(truenas.pool, p, p['name'])
    except Exception as e:
        raise HTTPException(502, 'etat du pool illisible : %s' % str(e)[:200])
    op, pct = disks.operation(d)
    return {'name': p['name'], 'status': d.get('status'), 'operation': disks.LABEL.get(op, op), 'pct': pct}


@app.post('/api/disks/renewed')
def disks_renewed(user=Depends(ui)):
    """Bouton « Nouveaux disques installes » : coupe le mode fragile et remet les annonces Jellyfin fichier par
    fichier. Ne touche pas a la pause de la file."""
    db.set_settings({'fragile': {'enabled': False, 'renewed': int(time.time())}, 'transfer': {'jellyfin_group': False}})
    journal.info('action', '%s : nouveaux disques installes, mode « disques fragiles » coupe, annonces Jellyfin '
                           'episode par episode' % user)
    return {'ok': True, 'paused': db.get_settings()['paused']}


@app.put('/api/settings')
async def put_settings(request: Request, user=Depends(ui)):
    b = _clean_settings(await _json(request))
    sonarr._cache['t'] = radarr._cache['t'] = 0
    db.set_settings(b)
    journal.info('action', '%s modifie les parametres : %s' % (user, ', '.join(sorted(b)) or '-'))
    return {'ok': True}


# ------------------------------------------------------------------ export / import de la configuration
@app.get('/api/settings/sections')
def settings_sections(user=Depends(ui)):
    return {'sections': backup.sections_info()}


@app.get('/api/settings/export')
def settings_export(request: Request, user=Depends(ui)):
    secs = [s for s in (request.query_params.get('sections') or '').split(',') if s] or None
    secrets = request.query_params.get('secrets') in ('1', 'true', 'yes')
    data = backup.export(secs, secrets)
    journal.info('action', '%s exporte la configuration (%s%s)' % (
        user, ', '.join(data['sections']) or '-', ', avec les cles API' if secrets else ''))
    name = 'reencodearr-config-%s.json' % time.strftime('%Y%m%d-%H%M')
    return JSONResponse(data, headers={'Content-Disposition': 'attachment; filename="%s"' % name})


@app.post('/api/settings/import')
async def settings_import(request: Request, user=Depends(ui)):
    """Corps : {data: <fichier exporte>, sections: [...] (facultatif), dry_run: bool}.

    Une cle API absente du fichier (export sans les cles) garde la valeur deja enregistree."""
    b = await _json(request)
    try:
        parsed = backup.parse(b.get('data'))
    except ValueError as e:
        raise HTTPException(400, str(e))
    found = [{'id': s, 'label': backup.SECTIONS[s][0], 'secrets': backup.has_secrets(parsed[s])} for s in parsed]
    meta = b['data']
    info = {'found': found, 'hub_version': str(meta.get('hub_version', '')),
            'exported_at': str(meta.get('exported_at', '')), 'secrets_included': bool(meta.get('secrets_included'))}
    if b.get('dry_run'):
        return {'ok': True, **info}
    wanted = b.get('sections')
    chosen = [s for s in parsed if not isinstance(wanted, list) or s in wanted]
    if not chosen:
        raise HTTPException(400, 'aucune categorie choisie')
    patch = {}
    for s in chosen:
        patch.update(parsed[s])
    patch = _clean_settings(patch)
    sonarr._cache['t'] = radarr._cache['t'] = 0
    db.set_settings(patch)
    journal.info('action', '%s importe la configuration : %s' % (user, ', '.join(chosen)))
    return {'ok': True, 'applied': chosen, **info}


@app.post('/api/settings/sonarr-test')
def sonarr_test(user=Depends(ui)):
    try:
        return {'ok': True, **sonarr.test()}
    except Exception as e:
        journal.error('sonarr', 'test de connexion : %s' % e)
        raise HTTPException(400, str(e))


@app.post('/api/settings/radarr-test')
def radarr_test(user=Depends(ui)):
    try:
        return {'ok': True, **radarr.test()}
    except Exception as e:
        journal.error('radarr', 'test de connexion : %s' % e)
        raise HTTPException(400, str(e))


@app.delete('/api/quarantine')
def purge(request: Request, user=Depends(ui)):
    if request.query_params.get('confirm') != 'yes':
        raise HTTPException(400, 'confirmation requise')
    info = jobs.purge_quarantine()
    journal.warn('action', '%s vide la quarantaine : %d fichier(s) supprime(s) definitivement' % (user, info['files']))
    return info


@app.get('/api/originals')
def originals_list(user=Depends(ui)):
    return originals.listing()


@app.post('/api/originals/{oid}/restore')
def originals_restore(oid: int, user=Depends(ui)):
    try:
        path = originals.restore(oid)
    except ValueError as e:
        raise HTTPException(409, str(e))
    journal.warn('action', '%s remet un original en place : %s' % (user, path))
    return {'ok': True}


# ------------------------------------------------------------------ hotes
def _host_view(h, hub_url):
    info = json.loads(h['info'] or '{}')
    running = db.q("SELECT gpu, series, path, progress, phase FROM jobs WHERE host_id=? AND status IN "
                   "('claimed','encoding','uploading')", (h['id'],))
    return {'id': h['id'], 'name': h['name'], 'enabled': bool(h['enabled']),
            'online': bool(h['last_seen'] and time.time() - h['last_seen'] < 45),
            'last_seen': h['last_seen'], 'gpus': info.get('gpus', []),
            'gpus_enabled': json.loads(h['gpus_enabled'] or '[]'),
            'platform': info.get('platform'), 'agent_version': info.get('version'),
            'update': agents.view(h, info, hub_url),
            'ffmpeg': info.get('ffmpeg'), 'nvenc': info.get('nvenc'), 'nvenc_error': info.get('nvenc_error'),
            'qsv': bool(info.get('qsv')), 'vaapi': bool(info.get('vaapi')), 'amf': bool(info.get('amf')),
            'policy': agents.policy(h), 'waiting': info.get('waiting') or '', 'conditions': info.get('conditions') or {},
            'direct': info.get('direct') or {}, 'wake': wake.view(h), 'idle_why': '' if running else wake.idle_why(h),
            'token_pending': bool(h['token_next']), 'token_rotated': h['token_rotated'],
            'policy_supported': agents.vtuple(info.get('version')) >= (1, 8, 0),
            'reusable_key': bool(db.one('SELECT 1 FROM enroll_codes WHERE host_id=?', (h['id'],))),
            'running': [{'gpu': r['gpu'], 'series': library.display(r['series']), 'file': r['path'].rsplit('/', 1)[-1],
                         'progress': r['progress'], 'phase': r['phase']} for r in running]}


@app.get('/api/hosts')
def hosts(request: Request, user=Depends(ui)):
    url = base_url(request)
    return {'hosts': [_host_view(h, url) for h in db.q('SELECT * FROM hosts ORDER BY name')],
            'agent_latest': agents.latest()}


@app.post('/api/hosts/enroll')
async def enroll(request: Request, user=Depends(ui)):
    """Commande d'installation d'un host. Corps facultatif : {"os": "linux" | "windows", "reusable": bool}.
    reusable : machine non persistante qui relance la commande a chaque demarrage et retrouve le meme host."""
    b = await _json(request, strict=False)
    windows = b.get('os') == 'windows'
    reusable = bool(b.get('reusable'))
    remote = bool(b.get('remote'))
    url = remote_url() if remote else base_url(request)
    if remote and not url:
        raise HTTPException(400, "renseignez d'abord l'adresse du hub pour les hosts a distance (Parametres)")
    code = security.new_enroll_code(reusable, remote)
    journal.info('agent', '%s genere %s pour %s (%s%s)' % (
        user, 'une cle reutilisable' if reusable else 'un code d enrolement (valable 1 h)', url,
        'Windows' if windows else 'Linux', ', host a distance' if remote else ''))
    if windows:
        command = ("powershell -NoProfile -ExecutionPolicy Bypass -Command \"irm '%s/enroll/%s/windows' | iex\""
                   % (_ps(url), code))
    else:
        command = "curl -fsSL %s | sudo bash" % shlex.quote('%s/enroll/%s' % (url, code))
    return {'command': command, 'expires_in': security.REUSABLE_FIRST_USE if reusable else 3600, 'url': url,
            'os': 'windows' if windows else 'linux', 'reusable': reusable, 'remote': remote}


@app.patch('/api/hosts/{host_id}')
async def host_patch(host_id: int, request: Request, user=Depends(ui)):
    b = await _json(request)
    h = db.one('SELECT * FROM hosts WHERE id=?', (host_id,))
    if not h:
        raise HTTPException(404)
    if 'gpus_enabled' in b and not isinstance(b['gpus_enabled'], list):
        raise HTTPException(400, 'gpus_enabled : liste attendue')
    if 'policy' in b:
        try:
            pol = agents.check_policy(b['policy'])
        except ValueError as e:
            raise HTTPException(400, str(e))
        db.run('UPDATE hosts SET policy=? WHERE id=?', (json.dumps(pol), host_id))
    if 'wake_auto' in b:        # case de l'onglet Hosts : ne touche a aucun autre reglage du host
        if not isinstance(b['wake_auto'], bool):
            raise HTTPException(400, 'wake_auto : vrai ou faux attendu')
        pol = agents.policy(db.one('SELECT * FROM hosts WHERE id=?', (host_id,)))
        db.run('UPDATE hosts SET policy=? WHERE id=?', (json.dumps(dict(pol, wake_auto=b['wake_auto'])), host_id))
    if 'enabled' in b:
        db.run('UPDATE hosts SET enabled=? WHERE id=?', (1 if b['enabled'] else 0, host_id))
    if 'gpus_enabled' in b:
        known = {str(g['id']) for g in json.loads(h['info'] or '{}').get('gpus', [])}
        wanted = [str(g) for g in b['gpus_enabled'] if str(g) in known]
        db.run('UPDATE hosts SET gpus_enabled=? WHERE id=?', (json.dumps(wanted), host_id))
    if b.get('name'):
        try:
            db.run('UPDATE hosts SET name=? WHERE id=?', (str(b['name'])[:60], host_id))
        except Exception:
            raise HTTPException(400, 'nom deja utilise')
    journal.info('agent', '%s modifie le host %d : %s' % (user, host_id, json.dumps(
        {k: b[k] for k in ('enabled', 'gpus_enabled', 'name', 'policy', 'wake_auto') if k in b})[:300]))
    return {'ok': True}


@app.post('/api/hosts/{host_id}/rotate-token')
def host_rotate(host_id: int, user=Depends(ui)):
    h = db.one('SELECT * FROM hosts WHERE id=?', (host_id,))
    if not h:
        raise HTTPException(404)
    security.rotate_host_token(host_id)
    journal.info('agent', '%s renouvelle le jeton de %s' % (user, h['name']))
    return {'ok': True}


@app.post('/api/hosts/{host_id}/update')
def host_update(host_id: int, user=Depends(ui)):
    h = db.one('SELECT * FROM hosts WHERE id=?', (host_id,))
    if not h:
        raise HTTPException(404)
    if not (h['last_seen'] and time.time() - h['last_seen'] < 45):
        raise HTTPException(400, 'host hors ligne : la mise a jour se fait quand l agent est connecte')
    return {'ok': True, **agents.request(h, user)}


@app.delete('/api/hosts/{host_id}')
def host_delete(host_id: int, user=Depends(ui)):
    for j in db.q("SELECT id FROM jobs WHERE host_id=? AND status IN ('claimed','encoding','uploading')", (host_id,)):
        jobs.fail(j['id'], host_id, 'hote supprime')
    db.run('DELETE FROM hosts WHERE id=?', (host_id,))
    db.run('DELETE FROM enroll_codes WHERE host_id=?', (host_id,))   # revoque sa cle reutilisable
    journal.warn('agent', '%s retire le host %d' % (user, host_id))
    return {'ok': True}


# ------------------------------------------------------------------ cote agent
ENROLL_SH = r'''#!/bin/bash
# Installation de l'agent Reencodearr (genere par le hub, code a usage unique).
set -euo pipefail
HUB=__HUB__
CODE=__CODE__
FFMPEG_URL=__FFURL__
DIR=/opt/reencodearr-agent
[ "$(id -u)" = 0 ] || { echo "Lancez ce script en root (sudo)."; exit 1; }
command -v python3 >/dev/null || { echo "python3 est requis."; exit 1; }
command -v curl >/dev/null || { echo "curl est requis."; exit 1; }
mkdir -p "$DIR"
curl -fsSL "$HUB/agent/agent.py" -o "$DIR/agent.py"
FF="$(command -v ffmpeg || true)"
# jellyfin-ffmpeg (paquet jellyfin-ffmpeg7) : NVENC et Quick Sync, compatible avec les pilotes NVIDIA anterieurs a 570
[ -x /usr/lib/jellyfin-ffmpeg/ffmpeg ] && FF=/usr/lib/jellyfin-ffmpeg/ffmpeg
ENC="$([ -n "$FF" ] && "$FF" -hide_banner -encoders 2>/dev/null || true)"
if ! grep -q hevc_nvenc <<<"$ENC" || ! grep -q hevc_qsv <<<"$ENC"; then
  echo "ffmpeg avec NVENC et Quick Sync absent : telechargement d'une version statique..."
  DRV="$(nvidia-smi --query-gpu=driver_version --format=csv,noheader 2>/dev/null | head -n1 || true)"
  if [ -n "$DRV" ] && [ "${DRV%%.*}" -lt 570 ] 2>/dev/null; then
    echo "Attention : pilote NVIDIA $DRV. Ce ffmpeg exige le pilote 570 ou plus : NVENC ne marchera pas."
    echo "  Mettez le pilote a jour, ou installez jellyfin-ffmpeg7 (depot repo.jellyfin.org) puis relancez cette commande."
  fi
  command -v xz >/dev/null || { echo "xz-utils est requis (apt install xz-utils)."; exit 1; }
  curl -fsSL "$FFMPEG_URL" -o "$DIR/ffmpeg.tar.xz"
  tar -xJf "$DIR/ffmpeg.tar.xz" -C "$DIR" --strip-components=2 --wildcards '*/bin/ffmpeg' '*/bin/ffprobe'
  rm -f "$DIR/ffmpeg.tar.xz"
  FF="$DIR/ffmpeg"
fi
# GPU Intel (Quick Sync) : ffmpeg a besoin du pilote VA-API Intel et du runtime oneVPL du systeme
if grep -qs 0x8086 /sys/class/drm/card*/device/vendor && ! grep -q libmfx-gen <<<"$(ldconfig -p 2>/dev/null || true)"; then
  echo "GPU Intel detecte : pour l'utiliser (Quick Sync), installez ses bibliotheques puis relancez l'agent :"
  echo "  sudo apt install intel-media-va-driver libmfx-gen1.2   (Debian / Ubuntu)"
fi
# GPU AMD (VAAPI) : pilote VA-API de Mesa
if grep -qs 0x1002 /sys/class/drm/card*/device/vendor && ! ls /usr/lib/*/dri/radeonsi_drv_video.so >/dev/null 2>&1; then
  echo "GPU AMD detecte : pour l'utiliser (VAAPI), installez son pilote VA-API puis relancez l'agent :"
  echo "  sudo apt install mesa-va-drivers   (Debian / Ubuntu)"
fi
python3 "$DIR/agent.py" register --hub "$HUB" --code "$CODE" --name "$(hostname)" --ffmpeg "$FF" --dir "$DIR"
cat > /etc/systemd/system/reencodearr-agent.service <<UNIT
[Unit]
Description=Reencodearr agent
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=/usr/bin/env python3 $DIR/agent.py run --dir $DIR
Restart=always
RestartSec=10

[Install]
WantedBy=multi-user.target
UNIT
systemctl daemon-reload
systemctl enable --now reencodearr-agent
echo "Agent installe. Il apparait dans l'onglet Hosts du hub."
'''


# Script PowerShell (Windows 10/11, Windows Server 2016 et plus). Relancable : chaque execution remet l'agent a la
# version du hub. Avec une cle reutilisable, une tache planifiee relit ce script a chaque demarrage : une VM non
# persistante se reinstalle et retrouve le meme host. Le script reste en ASCII (PowerShell 5.1 lit mal l'UTF-8).
ENROLL_PS1 = r"""# Installation de l'agent Reencodearr sous Windows (genere par le hub).
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
$Hub = '__HUB__'
$Code = '__CODE__'
$Reusable = $__REUSABLE__
$FfmpegUrl = '__FFURL__'
$PythonUrl = '__PYURL__'
$Dir = Join-Path $env:ProgramData 'Reencodearr-agent'
$TaskName = 'Reencodearr agent'
$Py = Join-Path $Dir 'python\python.exe'
$Agent = Join-Path $Dir 'agent.py'
$Icacls = Join-Path $env:SystemRoot 'System32\icacls.exe'

$me = New-Object Security.Principal.WindowsPrincipal([Security.Principal.WindowsIdentity]::GetCurrent())
if (-not $me.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)) {
  throw 'Lancez cette commande dans un PowerShell ouvert en administrateur.'
}

function Invoke-Native([string]$exe, [string[]]$params) {
  # sortie d'un programme sans que PowerShell 5.1 prenne son stderr pour une erreur
  $old = $ErrorActionPreference; $ErrorActionPreference = 'Continue'
  try { $out = & $exe @params 2>&1 | ForEach-Object { "$_" } } finally { $ErrorActionPreference = $old }
  return @($out)
}

function Install-Agent {
  # dossier neuf : ecriture reservee a SYSTEM et aux administrateurs (l'agent verifie ces droits a chaque demarrage)
  if (-not (Test-Path $Dir)) {
    New-Item -ItemType Directory -Force -Path $Dir | Out-Null
    & $Icacls $Dir /inheritance:r /grant:r '*S-1-5-18:(OI)(CI)F' '*S-1-5-32-544:(OI)(CI)F' '*S-1-5-32-545:(OI)(CI)RX' | Out-Null
  }
  if (-not (Test-Path $Py)) {
    Write-Host 'Telechargement de Python (version embarquee, sans installation)...'
    $zip = Join-Path $Dir 'python.zip'
    Invoke-WebRequest -UseBasicParsing -Uri $PythonUrl -OutFile $zip
    Expand-Archive -Path $zip -DestinationPath (Join-Path $Dir 'python') -Force
    Remove-Item $zip -Force
  }
  Invoke-WebRequest -UseBasicParsing -Uri "$Hub/agent/agent.py" -OutFile $Agent
  $script:Ff = Join-Path $Dir 'ffmpeg\ffmpeg.exe'
  if (-not (Test-Path $script:Ff)) {
    $sys = Get-Command ffmpeg.exe -ErrorAction SilentlyContinue
    $encoders = if ($sys) { Invoke-Native $sys.Source @('-hide_banner', '-encoders') } else { @() }
    if (($encoders -match 'hevc_nvenc') -and ($encoders -match 'hevc_qsv')) {
      $script:Ff = $sys.Source
    } else {
      Write-Host 'Telechargement de ffmpeg avec NVENC et Quick Sync...'
      $zip = Join-Path $Dir 'ffmpeg.zip'; $tmp = Join-Path $Dir 'ffmpeg-tmp'
      Invoke-WebRequest -UseBasicParsing -Uri $FfmpegUrl -OutFile $zip
      if (Test-Path $tmp) { Remove-Item $tmp -Recurse -Force }
      Expand-Archive -Path $zip -DestinationPath $tmp -Force
      New-Item -ItemType Directory -Force -Path (Join-Path $Dir 'ffmpeg') | Out-Null
      Get-ChildItem $tmp -Recurse -Include ffmpeg.exe, ffprobe.exe | Move-Item -Destination (Join-Path $Dir 'ffmpeg') -Force
      Remove-Item $zip, $tmp -Recurse -Force
    }
  }
  if (-not (Get-Command nvidia-smi.exe -ErrorAction SilentlyContinue)) {
    Write-Host 'nvidia-smi introuvable : pas de GPU NVIDIA. Un GPU Intel (Quick Sync) sera utilise s il est present, sinon seul le CPU (lent).' -ForegroundColor Yellow
  }
}

function Register-Agent {
  $out = Invoke-Native $Py @($Agent, 'register', '--hub', $Hub, '--code', $Code, '--name', $env:COMPUTERNAME,
                              '--ffmpeg', $script:Ff, '--dir', $Dir)
  $rc = $LASTEXITCODE
  $out | Write-Host
  if ($rc -ne 0) { throw "Enregistrement aupres du hub impossible : $(@($out | Where-Object { $_ })[-1])" }
}

function Stop-Agent {
  Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
  Get-CimInstance Win32_Process -Filter "Name='python.exe'" -ErrorAction SilentlyContinue |
    Where-Object { $_.ExecutablePath -eq $Py } | ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }
}

# boucle qui fait tourner l'agent ; apres une mise a jour (bouton du hub), l'agent s'arrete et repart ici
$run = @'
$ErrorActionPreference = 'Continue'
$Dir = '__DIR__'
$Hub = '__HUB__'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
$env:PYTHONIOENCODING = 'utf-8'
while ($true) {
  try { Invoke-WebRequest -UseBasicParsing -Uri "$Hub/agent/agent.py" -OutFile "$Dir\agent.py.new"
        Move-Item "$Dir\agent.py.new" "$Dir\agent.py" -Force } catch { }
  if (Test-Path "$Dir\agent.log") { Move-Item "$Dir\agent.log" "$Dir\agent.prev.log" -Force }
  if (Test-Path "$Dir\agent.err.log") { Move-Item "$Dir\agent.err.log" "$Dir\agent.prev.err.log" -Force }
  Start-Process -FilePath "$Dir\python\python.exe" -ArgumentList "-u `"$Dir\agent.py`" run --dir `"$Dir`"" `
    -WorkingDirectory $Dir -NoNewWindow -Wait -RedirectStandardOutput "$Dir\agent.log" -RedirectStandardError "$Dir\agent.err.log"
  Start-Sleep -Seconds 5
}
'@
# cle reutilisable : a chaque demarrage, relire ce script sur le hub (reinstallation, nouvel enregistrement)
$boot = @'
$ProgressPreference = 'SilentlyContinue'
[Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor 3072
$ReencodearrBoot = $true
# hub injoignable (relais coupe, hub arrete...) : apres 3 essais, l'agent deja inscrit demarre quand meme ; il
# rejoint le hub tout seul des qu'il revient. Sans config.json il n'est pas inscrit et ne peut rien faire : on
# retente l'inscription sans fin. Chaque erreur est notee dans boot.log.
$fails = 0
$log = Join-Path $PSScriptRoot 'boot.log'
while ($true) {
  try { Invoke-Expression (Invoke-RestMethod -UseBasicParsing -Uri '__HUB__/enroll/__CODE__/windows') }
  catch {
    $err = "$(Get-Date -Format 'dd/MM HH:mm:ss') $_" -replace '/enroll/[^/\s]+', '/enroll/***'
    Write-Host $err
    if ((Test-Path $log) -and (Get-Item $log).Length -gt 200KB) { Remove-Item $log -Force -ErrorAction SilentlyContinue }
    Add-Content -Path $log -Value $err -Encoding UTF8 -ErrorAction SilentlyContinue
    $fails++
    if ($fails -ge 3 -and (Test-Path (Join-Path $PSScriptRoot 'config.json')) -and
        (Test-Path (Join-Path $PSScriptRoot 'run.ps1'))) { & (Join-Path $PSScriptRoot 'run.ps1') }
    Start-Sleep -Seconds 30
  }
}
'@

Install-Agent
$run.Replace('__DIR__', $Dir) | Set-Content -Path (Join-Path $Dir 'run.ps1') -Encoding ASCII
if ($ReencodearrBoot) {
  # demarrage de la machine (tache planifiee, cle reutilisable) : nouvel enregistrement puis l'agent tourne
  Register-Agent
  & (Join-Path $Dir 'run.ps1')
  return
}

Stop-Agent
if ($Reusable) {
  $boot | Set-Content -Path (Join-Path $Dir 'boot.ps1') -Encoding ASCII
  & $Icacls (Join-Path $Dir 'boot.ps1') /inheritance:r /grant:r '*S-1-5-18:F' '*S-1-5-32-544:F' | Out-Null
  $file = 'boot.ps1'
} else {
  Register-Agent
  $file = 'run.ps1'
}
$action = New-ScheduledTaskAction -Execute 'powershell.exe' `
  -Argument "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$(Join-Path $Dir $file)`""
$settings = New-ScheduledTaskSettingsSet -ExecutionTimeLimit ([TimeSpan]::Zero) -RestartCount 999 `
  -RestartInterval (New-TimeSpan -Minutes 1) -StartWhenAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger (New-ScheduledTaskTrigger -AtStartup) `
  -Settings $settings -Principal $principal -Force | Out-Null
$BootLog = Join-Path $Dir 'boot.log'
Remove-Item $BootLog -Force -ErrorAction SilentlyContinue
$started = Get-Date
Start-ScheduledTask -TaskName $TaskName
Write-Host "Agent installe dans $Dir (tache planifiee '$TaskName', compte SYSTEM, au demarrage)."
if ($Reusable) {
  # c'est la tache qui inscrit la machine : ne pas annoncer un succes avant d'avoir vu config.json ecrit
  Write-Host 'Inscription aupres du hub...'
  $conf = Join-Path $Dir 'config.json'
  $done = $false
  for ($i = 0; $i -lt 45 -and -not $done; $i++) {
    Start-Sleep -Seconds 2
    $done = (Test-Path $conf) -and (Get-Item $conf).LastWriteTime -ge $started
  }
  if (-not $done) {
    $why = if (Test-Path $BootLog) { Get-Content $BootLog -Tail 1 -Encoding UTF8 } else { 'aucune erreur notee pour l instant' }
    Write-Host "ATTENTION : la machine n'est pas encore inscrite aupres du hub, l'agent ne travaille pas." -ForegroundColor Yellow
    Write-Host "Derniere erreur : $why" -ForegroundColor Yellow
    Write-Host "Nouvel essai toutes les 30 secondes, sans rien faire. Journal des essais : $BootLog"
    return
  }
  Write-Host 'Machine inscrite aupres du hub.' -ForegroundColor Green
}
Write-Host "Il apparait dans l'onglet Hosts du hub. Journal : $Dir\agent.log"
"""


def _ps(value):
    """Chaine PowerShell entre apostrophes."""
    return str(value).replace("'", "''")


def _script_url(code, request):
    """Adresse du hub ecrite dans le script d'installation : celle des hosts a distance pour un code « a distance »."""
    return (security.code_remote(code) and remote_url()) or base_url(request)


@app.get('/enroll/{code}/windows', response_class=PlainTextResponse)
async def enroll_script_windows(code: str, request: Request):
    if not security.code_valid(code):
        raise HTTPException(404, 'code invalide ou expire')
    reusable = bool(db.one('SELECT reusable FROM enroll_codes WHERE code_hash=?', (security.sha(code),))['reusable'])
    return (ENROLL_PS1.replace('__HUB__', _ps(_script_url(code, request))).replace('__CODE__', _ps(code))
            .replace('$__REUSABLE__', '$true' if reusable else '$false')
            .replace('__FFURL__', _ps(FFMPEG_URL_WINDOWS)).replace('__PYURL__', _ps(PYTHON_URL_WINDOWS)))


@app.get('/enroll/{code}', response_class=PlainTextResponse)
async def enroll_script(code: str, request: Request):
    if not security.code_valid(code):
        raise HTTPException(404, 'code invalide ou expire')
    return ENROLL_SH.replace('__HUB__', shlex.quote(_script_url(code, request))).replace(
        '__CODE__', shlex.quote(code)).replace('__FFURL__', shlex.quote(FFMPEG_URL))


@app.get('/agent/agent.py')
async def agent_file():
    return FileResponse(AGENT_FILE, media_type='text/x-python')


def _real_gpus(info):
    """GPU actives d'office sur un nouveau host : tous, sauf le worker CPU."""
    return [str(g['id']) for g in info.get('gpus') or [] if str(g['id']) != 'cpu']


@app.post('/api/agent/register')
async def agent_register(request: Request):
    b = await _json(request)
    code = str(b.get('code', ''))
    key = security.consume_code(code)
    if not key:
        raise HTTPException(403, 'code invalide, expire ou deja utilise')
    old = key['host_id'] and db.one('SELECT * FROM hosts WHERE id=?', (key['host_id'],))
    if old:
        # cle reutilisable : la machine (VM non persistante) s'est reinstallee. Meme host, nouveau jeton : l'ancien
        # processus ne peut plus rien faire, ses jobs repartent en file sans tentative perdue.
        token = security.new_host_token()
        info = json.loads(old['info'] or '{}')
        info.update(_clean_info(b.get('info')))
        db.run('UPDATE hosts SET token_hash=?,info=?,last_seen=?,agent_update=NULL,token_next=NULL,token_next_hash=NULL,'
               'token_prev_hash=NULL,token_prev_until=NULL WHERE id=?',
               (security.sha(token), json.dumps(info), time.time(), old['id']))
        for j in db.q("SELECT id FROM jobs WHERE host_id=? AND status IN %s" % jobs.RUNNING_SQL, (old['id'],)):
            db.run('UPDATE jobs SET cancel=4 WHERE id=?', (j['id'],))
            jobs.fail(j['id'], old['id'], 'machine redemarree')
        journal.info('agent', '%s s est reenregistre (cle reutilisable)' % old['name'])
        return {'token': token, 'host_id': old['id'], 'name': old['name']}
    name = re.sub(r'[\x00-\x1f\x7f]', '', str(b.get('name') or 'host'))[:50].strip() or 'host'
    base, i = name, 1
    while db.one('SELECT 1 FROM hosts WHERE name=?', (name,)):
        i += 1
        name = '%s-%d' % (base, i)
    token = security.new_host_token()
    pol = json.dumps({'remote': True}) if key.get('remote') else '{}'
    info = _clean_info(b.get('info'))
    # l'agent annonce ses GPU des l'inscription : on les active ici, le premier heartbeat ne les verrait plus comme nouveaux
    gpus = json.dumps(_real_gpus(info))
    hid = db.run('INSERT INTO hosts(name,token_hash,enabled,gpus_enabled,info,last_seen,created,policy) '
                 'VALUES(?,?,?,?,?,?,?,?)', (name, security.sha(token), 1, gpus, json.dumps(info), time.time(), time.time(), pol))
    if key['reusable']:
        security.bind_code(code, hid)
    journal.info('agent', 'nouveau host enregistre : %s (id %d)%s%s' % (
        name, hid, ' avec une cle reutilisable' if key['reusable'] else '', ', a distance' if key.get('remote') else ''))
    return {'token': token, 'host_id': hid, 'name': name}


@app.post('/api/agent/heartbeat')
async def agent_heartbeat(request: Request, host=Depends(agent)):
    b = await _json(request)
    info = _clean_info(b.get('info'))
    first = not json.loads(host['info'] or '{}').get('gpus') and info.get('gpus')
    gpus_enabled = host['gpus_enabled']
    if first:   # premiere detection : on active les vrais GPU (pas le worker CPU)
        gpus_enabled = json.dumps(_real_gpus(info))
    old = json.loads(host['info'] or '{}')
    if info.get('nvenc') is False and old.get('nvenc_error') != info.get('nvenc_error'):
        journal.error('agent', '%s : NVENC ne fonctionne pas : %s' % (host['name'], info.get('nvenc_error')))
    elif info.get('nvenc') and old.get('nvenc') is False:
        journal.info('agent', '%s : NVENC fonctionne de nouveau' % host['name'])
    if first:
        journal.info('agent', '%s : GPU detectes : %s' % (host['name'], ', '.join('%s (%s)' % (g['name'], g['id']) for g in info['gpus'])))
    db.run('UPDATE hosts SET info=?,gpus_enabled=? WHERE id=?', (json.dumps(info), gpus_enabled, host['id']))
    todo = agents.on_heartbeat(host, info)
    if todo is None and agents.maybe_auto(host, info):     # agent en retard et sans fichier en cours
        todo = 'update'
    if todo == 'kick':      # agent < 1.4.0 : il s'arrete sur un 401 et Docker le relance avec le nouvel agent.py
        raise HTTPException(401, 'mise a jour : redemarrage demande')
    # adresse publique configuree : un agent qui joint le hub par une autre adresse (hub demenage) bascule dessus
    # (agent >= 1.7.0), apres avoir verifie qu'elle repond et reconnait son jeton. Un host a distance recoit
    # l'adresse du relais (ou aucune) : il ne doit jamais basculer sur l'adresse locale, et inversement.
    if agents.policy(host)['remote']:
        hub_url = remote_url()
    else:
        hub_url = (db.get_settings()['public_url'] or config.PUBLIC_URL).rstrip('/')
    return {'enabled': bool(host['enabled']), 'gpus_enabled': json.loads(gpus_enabled or '[]'),
            # un essai attend : l'agent doit demander du travail meme si la file est en pause
            'paused': db.get_settings()['paused'] and not jobs.trials(), 'update': todo == 'update', 'hub_url': hub_url,
            'policy': agents.policy(host),
            # jeton renouvele (bouton de l'onglet Hosts, agent >= 1.11.0) : l'agent l'enregistre puis s'en sert
            **({'new_token': host['token_next']} if host['token_next'] else {})}


@app.post('/api/agent/policy')
async def agent_policy(request: Request, host=Depends(agent)):
    """Reglages changes depuis l'icone du PC (agent >= 1.14.0) : seulement ce qui concerne la personne assise
    devant (inactivite, priorite) ; le reste des conditions ne se regle que dans l'onglet Hosts."""
    b = await _json(request)
    changes = {k: b[k] for k in ('idle_only', 'idle_minutes', 'low_priority', 'game_pause') if k in b}
    if not changes:
        raise HTTPException(400, 'rien a changer')
    merged = dict(agents.policy(host), **changes)
    try:
        p = agents.check_policy(merged)
    except ValueError as e:
        raise HTTPException(400, str(e))
    db.run('UPDATE hosts SET policy=? WHERE id=?', (json.dumps(p), host['id']))
    journal.info('agent', '%s : conditions changees depuis le PC (%s)' % (
        host['name'], ', '.join('%s=%s' % kv for kv in sorted(changes.items()))))
    return {'policy': p}


@app.post('/api/agent/claim')
async def agent_claim(request: Request, host=Depends(agent)):
    b = await _json(request)
    if agents.pending(host) or agents.draining(host):    # mise a jour en cours ou attendue : plus de nouveau job
        return {'job': None}
    job = jobs.claim(host, str(b.get('gpu')), ahead=b.get('ahead') is True)
    return {'job': job}


def _token(request):
    return request.headers.get('X-Job-Token') or None


def _own_job(job_id, host, request, statuses=('claimed', 'encoding', 'uploading')):
    j = db.one('SELECT * FROM jobs WHERE id=?', (job_id,))
    if not jobs.owns(j, host['id'], _token(request)) or j['status'] not in statuses:
        raise HTTPException(409, 'job non attribue a cet hote')
    return j


@app.get('/api/agent/jobs/{job_id}/source')
async def agent_source(job_id: int, request: Request, host=Depends(agent)):
    j = _own_job(job_id, host, request)
    path = library.abs_path(j['path'])
    limits = []
    if agents.policy(host).get('remote') and bandwidth.rate():
        limits.append(bandwidth.throttle)
    if disks.fragile():
        limits.append(disks.throttle)
    if not limits:
        return FileResponse(path, media_type='application/octet-stream')
    # envoi au debit permis : ligne montante de la maison partagee avec Jellyfin (host a distance), disques fragiles
    size = os.path.getsize(path)
    try:
        rng = bandwidth.parse_range(request.headers.get('range'), size)
    except ValueError:
        return Response(status_code=416, headers={'Content-Range': 'bytes */%d' % size})
    start, end = rng or (0, size - 1)
    headers = {'Accept-Ranges': 'bytes', 'Content-Length': str(end - start + 1)}
    if rng:
        headers['Content-Range'] = 'bytes %d-%d/%d' % (start, end, size)
    return StreamingResponse(bandwidth.stream_file(path, start, end, limits=limits), status_code=206 if rng else 200,
                             media_type='application/octet-stream', headers=headers)


@app.post('/api/agent/jobs/{job_id}/progress')
async def agent_progress(job_id: int, request: Request, host=Depends(agent)):
    b = await _json(request)
    try:
        pct = max(0.0, min(100.0, float(b.get('progress') or 0)))
    except (TypeError, ValueError):
        pct = 0.0
    cancel = jobs.progress(job_id, host['id'], pct, str(b.get('phase', ''))[:20],
                           str(b.get('speed', ''))[:20], _token(request))
    return {'cancel': cancel}


@app.post('/api/agent/jobs/{job_id}/quality')
async def agent_quality(job_id: int, request: Request, host=Depends(agent)):
    """Note VMAF mesuree par le PC avant l'envoi (agent >= 1.20.0)."""
    v = (await _json(request)).get('vmaf')
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not 0 <= v <= 100:
        raise HTTPException(400, 'vmaf : nombre de 0 a 100 attendu')
    if not jobs.set_quality(job_id, host['id'], _token(request), float(v)):
        raise HTTPException(409, 'job non attribue a cet hote')
    return {'ok': True}


def _result_limit(j):
    # Un resultat valide est plus petit que la source ; l'AV1 -> HEVC peut grossir de 1000 % au plus (reglage).
    # Au-dela, c'est un envoi anormal qui ne doit pas pouvoir remplir le disque du hub.
    return (j['src_size'] or 0) * 11 + (256 << 20)


def _int_header(request, name):
    v = request.headers.get(name)
    return int(v) if v and v.isdigit() else None


@app.get('/api/agent/jobs/{job_id}/result')
async def agent_result_status(job_id: int, request: Request, host=Depends(agent)):
    """Envoi en morceaux (agent >= 1.12.0) : octets deja recus, pour reprendre apres une coupure."""
    j = _own_job(job_id, host, request)
    return {'received': jobs.chunk_size(jobs.chunk_part(job_id, _token(request))), 'chunk_max': CHUNK_MAX}


_UPLOADS = {}               # job -> envoi en cours


def _write_upload(job_id, me, f, chunk):
    """Un seul envoi ecrit a la fois pour un job : le plus recent. Un ancien envoi reste ouvert ne peut ni remplir le
    disque a cote, ni modifier un fichier deja recu et en cours de verification."""
    if _UPLOADS.get(job_id) is not me:
        raise ConnectionError('envoi remplace par un plus recent')
    f.write(chunk)
    f.flush()                # rien en attente qui serait ecrit apres coup


CHUNK_MAX = 256 << 20       # taille maximale d'un morceau (l'agent envoie 64 Mo : passe aussi les relais limites a 100 Mo)


async def _result_chunk(j, request, host, offset):
    """Un morceau d'un envoi en plusieurs fois : en-tetes X-Upload-Offset (position du morceau) et X-Upload-Total
    (taille du fichier entier). Un morceau coupe en route garde ce qui est arrive : l'agent redemande ou reprendre."""
    total = _int_header(request, 'x-upload-total')
    if total is None or total > _result_limit(j):
        raise HTTPException(413 if total else 400, 'taille totale absente ou trop grande')
    token = _token(request)
    part = jobs.chunk_part(j['id'], token)
    have = jobs.chunk_size(part)
    if offset > have:
        return JSONResponse({'detail': 'reprendre a %d' % have, 'received': have}, status_code=416)
    received = 0
    _UPLOADS[j['id']] = me = object()
    try:
        with open(part, 'r+b' if have else 'wb') as f:
            f.seek(offset)
            f.truncate()
            async for chunk in request.stream():
                received += len(chunk)
                if received > CHUNK_MAX or offset + received > total:
                    raise IOError('morceau trop volumineux')
                await disks.throttle(len(chunk))
                _write_upload(j['id'], me, f, chunk)
    except IOError as e:
        if 'volumineux' in str(e):
            jobs._rm(part)
            raise HTTPException(413, 'morceau trop volumineux')
        raise HTTPException(400, 'envoi interrompu')
    except Exception:
        raise HTTPException(400, 'envoi interrompu')
    if _UPLOADS.get(j['id']) is not me:
        raise HTTPException(400, 'envoi interrompu')
    del _UPLOADS[j['id']]
    have = offset + received
    if have < total:
        return {'received': have}
    if not jobs.accept_upload(j['id'], host['id'], token, part):
        journal.warn('queue', 'job %d : resultat de %s refuse, le job ne lui appartient plus' % (j['id'], host['name']))
        raise HTTPException(409, 'job non attribue a cet hote')
    journal.info('queue', 'job %d : fichier encode recu de %s (%.2f Go, en morceaux), verification en cours' % (
        j['id'], host['name'], total / 1e9))
    return {'status': 'verifying', 'received': have}


@app.put('/api/agent/jobs/{job_id}/result')
async def agent_result(job_id: int, request: Request, host=Depends(agent)):
    j = _own_job(job_id, host, request)
    offset = _int_header(request, 'x-upload-offset')
    if offset is not None:
        return await _result_chunk(j, request, host, offset)
    limit = _result_limit(j)
    expected = request.headers.get('content-length')
    if expected and expected.isdigit() and int(expected) > limit:
        raise HTTPException(413, 'resultat trop volumineux')
    part = jobs.upload_part(job_id)
    received = 0
    _UPLOADS[job_id] = me = object()
    try:
        with open(part, 'wb') as f:
            async for chunk in request.stream():
                received += len(chunk)
                if received > limit:
                    raise IOError('resultat trop volumineux')
                await disks.throttle(len(chunk))
                _write_upload(job_id, me, f, chunk)
        if _UPLOADS.get(job_id) is not me:
            raise ConnectionError('envoi remplace par un plus recent')
        del _UPLOADS[job_id]
        if expected and expected.isdigit() and received != int(expected):
            raise IOError('%d octets recus sur %s' % (received, expected))
    except Exception:
        jobs._rm(part)
        raise HTTPException(400, 'envoi interrompu')
    # le bail a pu expirer pendant un long envoi et le job etre repris ailleurs : on reverifie avant d'accepter
    if not jobs.accept_upload(job_id, host['id'], _token(request), part):
        journal.warn('queue', 'job %d : resultat de %s refuse, le job ne lui appartient plus' % (job_id, host['name']))
        raise HTTPException(409, 'job non attribue a cet hote')
    journal.info('queue', 'job %d : fichier encode recu de %s (%.2f Go), verification en cours' % (
        job_id, host['name'], received / 1e9))
    return {'status': 'verifying'}


@app.post('/api/agent/jobs/{job_id}/fail')
async def agent_fail(job_id: int, request: Request, host=Depends(agent)):
    b = await _json(request)
    # requeue : l'agent rend le fichier parce que ses conditions de travail ne sont plus remplies (portable
    # debranche, PC de nouveau utilise...) : remis en file sans tentative perdue
    jobs.fail(job_id, host['id'], str(b.get('reason', 'echec'))[:300], final=bool(b.get('final')), token=_token(request),
              requeue=bool(b.get('requeue')), skip=bool(b.get('skip')))
    return {'ok': True}


# ------------------------------------------------------------------ interface
app.mount('/static', StaticFiles(directory=os.path.join(HERE, 'static')), name='static')


@app.get('/')
async def index():
    return FileResponse(os.path.join(HERE, 'static', 'index.html'), headers={'Cache-Control': 'no-cache'})


@app.exception_handler(OverflowError)
async def number_error(request, exc):
    """Nombre demesure dans une adresse ou un corps : demande invalide, pas une panne du hub."""
    return JSONResponse({'detail': 'nombre hors limites'}, status_code=400)


@app.exception_handler(HTTPException)
async def http_error(request, exc):
    return JSONResponse({'detail': exc.detail}, status_code=exc.status_code)
