"""SQLite : une seule connexion protégée par un verrou (le serveur tourne en un seul processus)."""
import json
import os
import sqlite3
import threading
from contextlib import contextmanager

_lock = threading.RLock()
_conn = None
_settings_json = None      # reglages fusionnes avec les valeurs par defaut, gardes en memoire (un seul processus)
_settings_ver = None       # PRAGMA data_version lors de la mise en cache : change si un autre processus ecrit la base

DEFAULTS = {
    'known_ips': [],
    'quarantine_alert_gb': 200,       # alerte quand la quarantaine depasse ce volume (0 = jamais)                  # adresses deja vues a la connexion (alerte sur une nouvelle adresse)
    'quality': {'cq': 28, 'preset': 'p6', 'tune': 'hq', 'lookahead': 32, 'bframes': 3,
                'cpu_crf': 28, 'cpu_preset': 'medium', 'maxrate_pct': 70,
                # GPU Intel (Quick Sync, agent >= 1.6.0) : qualite constante ICQ, meme echelle que le CQ de NVENC
                'qsv_quality': 25, 'qsv_preset': 'slow',
                # GPU AMD (VAAPI sous Linux, AMF sous Windows ; agent >= 1.9.0) : QP constant
                'amd_qp': 24},
    'replace_mode': 'replace',        # replace = supprime l'original ; quarantine = le garde dans .quarantaine
    # originaux gardes en quarantaine (hub 1.50.0, voir originals) : effaces apres days jours (0 = jamais, a la main) ;
    # sous min_free_gb Go libres, ils ne sont plus gardes
    'keep_original': {'days': 2, 'min_free_gb': 1000},
    'rename': {'enabled': True, 'strip_tag': True, 'pad3': False},
    'tolerance_s': 2.0,
    'min_gain_pct': 5,
    # AV1 -> HEVC (compatibilite) : le resultat peut etre plus gros, jusqu'a max_growth_pct % de plus que l'original
    'av1': {'reencode': False, 'max_growth_pct': 50},
    # controle de qualite VMAF (hub 1.33.0) : 1 fichier sur every (0 = jamais), extrait de seconds s ; sous
    # min_score, l'original est garde si keep_below
    # piste audio compatible (hub 1.34.0, agent >= 1.16.0) : pour une langue qui n'a que du DTS / TrueHD, ajout d'une
    # piste E-AC3 (bitrate_kbps, 5.1 au plus) ; les pistes d'origine restent toutes
    'audio_compat': {'enabled': True, 'bitrate_kbps': 384},
    # fichier a lien physique (hub 1.39.0) : encore partage par un torrent (meme fichier dans le dossier de
    # telechargement) ; on l'encode quand le torrent est retire, sinon la place ne serait pas liberee
    'hardlink_wait': True,
    # ordre de la file (hub 1.42.0) : 'order' = ordre de mise en file (serie par serie), 'biggest' = les plus gros
    # fichiers d'abord (le plus de place liberee vite) ; un fichier passe en tete reste toujours prioritaire
    'queue_order': 'order',
    # serie / film marque « qualite haute » (hub 1.40.0) : reglages de qualite abaisses de high_delta (CQ, CRF, ICQ, QP)
    'high_delta': 4,
    # test d'avance des sources a risque (vieux .avi, MPEG-2, son MP3...) : une source abimee ne part pas a l'encodage
    'pretest': True,
    # disque des medias (hub 1.40.0) : nom affiche et seuil d'alerte (% plein, 0 = pas d'alerte)
    'space': {'label': 'DATA2', 'alert_pct': 95},
    'metrics': {'enabled': True},
    # copie quotidienne de la sauvegarde vers un second support (hub 1.37.0) : dossier monte dans le conteneur
    # (partage NFS du Synology), keep copies gardees ; vide = pas de copie
    'backup_copy': {'dir': '', 'keep': 4},
    'vmaf': {'every': 1, 'seconds': 20, 'min_score': 87, 'keep_below': True},
    'scan': {'level': 'quick', 'concurrency': 2},
    # fin du suivi automatique : desactivee par defaut (choix explicite de l'utilisateur), voir sonarr.on_series_progress
    # protect (hub 1.38.0) : series / films reencodes passes sur une copie de leur profil sans mise a niveau, voir arrguard
    # rescan (hub 1.39.0) : relecture de la serie / du film juste apres chaque remplacement
    'sonarr': {'url': '', 'api_key': '', 'unmonitor_done': False, 'protect': True, 'rescan': True},
    'radarr': {'url': '', 'api_key': '', 'unmonitor_done': False, 'protect': True, 'rescan': True},
    'posters': {'tmdb_key': '', 'omdb_key': '', 'language': 'fr-FR'},
    'public_url': '',
    # alertes sur le telephone : notifier HTTP (WhatsApp de Niaflyx : POST /events), vide = aucune alerte
    # finished (hub 1.39.0) : message quand une serie / un film est entierement traite
    'notify': {'url': '', 'recipient': 'admin', 'finished': True},
    # hosts a distance (hub 1.31.0) : debit total des envois de sources (Mo/s, 0 = sans limite), reduit a jellyfin_pct %
    # pendant une lecture Jellyfin depuis l'exterieur ; relay_ips : adresses du relais des spectateurs exterieurs
    # (deux serveurs Jellyfin possibles : jellyfin_* et jellyfin2_*)
    'transfer': {'remote_max_mbs': 25, 'jellyfin_url': '', 'jellyfin_key': '', 'jellyfin2_url': '', 'jellyfin2_key': '',
                 'jellyfin_pct': 40, 'relay_ips': '',
                 # heures creuses (hub 1.32.0) : de night_from a night_to h, plafond night_mbs (0 = pas de changement)
                 'night_mbs': 35, 'night_from': 1, 'night_to': 7,
                 # rafraichissement cible de Jellyfin apres remplacement (hub 1.32.0) : cle dediee + correspondance
                 # des dossiers « hub=Jellyfin » par serveur
                 'jellyfin_refresh_key': '', 'jellyfin_paths': '', 'jellyfin2_refresh_key': '', 'jellyfin2_paths': '',
                 # annonces groupees par serie / film (hub 1.42.0) ; False = une annonce par fichier, tout de suite
                 'jellyfin_group': True},
    # adresse du hub pour les hosts « a distance » (amis, famille : relais HTTPS) ; les hosts du reseau local
    # gardent public_url. Vide : pas d'installation a distance.
    'remote_url': '',
    # PC reveille a la demande (hub 1.43.0) : service de reveil partage (niaflyx-reveil, POST /besoin et /fini),
    # vide = pas de reveil ; client = nom du hub aupres du service (minuscules, chiffres, tirets)
    'wake': {'url': '', 'client': 'reencodearr'},
    # menager des disques fatigues (hub 1.45.0, voir disks) : un fichier lu a la fois, debit max_mbs (Mo/s, 0 = aucun
    # plafond), plage horaire HH:MM-HH:MM (vide = toute la journee) ; renewed : date du clic « nouveaux disques »
    'fragile': {'enabled': False, 'max_mbs': 30, 'hours': '01:00-09:00', 'renewed': 0},
    # etat du pool ZFS lu sur le TrueNAS (hub 1.45.0) : file retenue pendant une reconstruction ou un controle
    'pool': {'url': '', 'user': '', 'api_key': '', 'name': 'DATA2', 'hold': True},
    'max_attempts': 2,
    'lease_s': 300,
    'paused': False,
    'setup_done': False,              # assistant de premier lancement termine (ou passe)
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS logs(id INTEGER PRIMARY KEY AUTOINCREMENT, ts REAL, level TEXT, source TEXT, message TEXT);
CREATE INDEX IF NOT EXISTS logs_ts ON logs(ts);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS users(username TEXT PRIMARY KEY, pw_hash TEXT, created REAL);
CREATE TABLE IF NOT EXISTS sessions(token_hash TEXT PRIMARY KEY, username TEXT, expires REAL);
CREATE TABLE IF NOT EXISTS hosts(
  id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, token_hash TEXT, enabled INTEGER DEFAULT 1,
  gpus_enabled TEXT, info TEXT, last_seen REAL, created REAL);
CREATE TABLE IF NOT EXISTS enroll_codes(code_hash TEXT PRIMARY KEY, expires REAL, used INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS episodes(
  path TEXT PRIMARY KEY, series TEXT, size INTEGER, mtime INTEGER, probe TEXT, codec TEXT,
  bad INTEGER DEFAULT 0, issues TEXT DEFAULT '[]', scanned_at REAL);
CREATE INDEX IF NOT EXISTS ep_series ON episodes(series);
CREATE TABLE IF NOT EXISTS series_state(series TEXT PRIMARY KEY, batch INTEGER);
CREATE TABLE IF NOT EXISTS group_prefs(series TEXT PRIMARY KEY, mode TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS jobs(
  id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT, series TEXT, batch INTEGER, status TEXT,
  host_id INTEGER, gpu TEXT, progress REAL DEFAULT 0, phase TEXT DEFAULT '', speed TEXT DEFAULT '',
  attempts INTEGER DEFAULT 0, error TEXT DEFAULT '', src_size INTEGER, src_mtime INTEGER,
  out_size INTEGER, cancel INTEGER DEFAULT 0, created REAL, started REAL, finished REAL, lease_until REAL);
CREATE UNIQUE INDEX IF NOT EXISTS jobs_active ON jobs(path)
  WHERE status IN ('queued','claimed','encoding','uploading','verifying');
CREATE INDEX IF NOT EXISTS jobs_series ON jobs(series, batch);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, batch, id);
CREATE INDEX IF NOT EXISTS jobs_path ON jobs(path, id);
CREATE INDEX IF NOT EXISTS jobs_finished ON jobs(finished);
CREATE INDEX IF NOT EXISTS logs_source ON logs(source);
CREATE TABLE IF NOT EXISTS arr_links(
  path TEXT PRIMARY KEY, source TEXT NOT NULL, arr_id INTEGER, arr_path TEXT, checked REAL);
CREATE INDEX IF NOT EXISTS arr_links_id ON arr_links(source, arr_id);
CREATE TABLE IF NOT EXISTS api_requests(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, arr_id INTEGER NOT NULL, path TEXT NOT NULL, title TEXT,
  status TEXT NOT NULL, created REAL, decided REAL, note TEXT DEFAULT '', job_id INTEGER);
CREATE INDEX IF NOT EXISTS api_requests_status ON api_requests(status, id);
CREATE TABLE IF NOT EXISTS damaged(
  id INTEGER PRIMARY KEY AUTOINCREMENT, path TEXT NOT NULL, series TEXT NOT NULL, size INTEGER, mtime INTEGER,
  defect TEXT NOT NULL, share REAL, detail TEXT, probe TEXT, status TEXT NOT NULL, found REAL, updated REAL,
  hold_until REAL, new_arr_id INTEGER, new_name TEXT, last_check TEXT, bad_files TEXT DEFAULT '[]');
CREATE TABLE IF NOT EXISTS originals(
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER, path TEXT NOT NULL, new_path TEXT NOT NULL, dest TEXT NOT NULL,
  size INTEGER, moved REAL, stuck INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS originals_moved ON originals(moved);
CREATE TABLE IF NOT EXISTS holds(
  id INTEGER PRIMARY KEY AUTOINCREMENT, source TEXT NOT NULL, arr_id INTEGER NOT NULL, path TEXT NOT NULL,
  series TEXT NOT NULL, size INTEGER, mtime INTEGER, probe TEXT, reason TEXT, report_id TEXT, accept TEXT,
  status TEXT NOT NULL, outcome TEXT, created REAL, updated REAL, hold_until REAL, new_arr_id INTEGER, new_name TEXT,
  last_check TEXT, refusals INTEGER DEFAULT 0, requeue INTEGER DEFAULT 0);
CREATE UNIQUE INDEX IF NOT EXISTS holds_live ON holds(path) WHERE status IN ('active','checking');
CREATE INDEX IF NOT EXISTS holds_series ON holds(series, status);
CREATE UNIQUE INDEX IF NOT EXISTS damaged_live ON damaged(path) WHERE status IN ('open','replacing','checking');
CREATE INDEX IF NOT EXISTS damaged_series ON damaged(series, status);
"""


def init(path):
    global _conn, _settings_json
    _settings_json = None
    os.makedirs(os.path.dirname(path), exist_ok=True)
    _conn = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
    _conn.row_factory = sqlite3.Row
    _conn.execute('PRAGMA journal_mode=WAL')
    _conn.executescript(SCHEMA)
    cols = {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}
    if 'claim_token' not in cols:     # jeton de reservation (hub 1.11.1)
        _conn.execute('ALTER TABLE jobs ADD COLUMN claim_token TEXT')
    if 'agent_update' not in {r[1] for r in _conn.execute('PRAGMA table_info(hosts)')}:   # hub 1.12.0
        _conn.execute('ALTER TABLE hosts ADD COLUMN agent_update TEXT')
    if 'reusable' not in {r[1] for r in _conn.execute('PRAGMA table_info(enroll_codes)')}:   # hub 1.13.0
        # cle reutilisable (machine non persistante) : rattachee au host qu'elle a cree
        _conn.execute('ALTER TABLE enroll_codes ADD COLUMN reusable INTEGER DEFAULT 0')
        _conn.execute('ALTER TABLE enroll_codes ADD COLUMN host_id INTEGER')
    if 'dismissed' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:   # hub 1.17.0 : vue Echecs
        _conn.execute('ALTER TABLE jobs ADD COLUMN dismissed INTEGER DEFAULT 0')
    if 'policy' not in {r[1] for r in _conn.execute('PRAGMA table_info(hosts)')}:   # hub 1.18.0 : conditions de travail
        _conn.execute("ALTER TABLE hosts ADD COLUMN policy TEXT DEFAULT '{}'")
    if 'token_next_hash' not in {r[1] for r in _conn.execute('PRAGMA table_info(hosts)')}:   # hub 1.21.0
        # renouvellement du jeton d'un agent : nouveau jeton remis au heartbeat, ancien accepte encore 10 min
        for col in ('token_next_hash TEXT', 'token_next TEXT', 'token_prev_hash TEXT', 'token_prev_until REAL',
                    'token_rotated REAL'):
            _conn.execute('ALTER TABLE hosts ADD COLUMN ' + col)
    if 'remote' not in {r[1] for r in _conn.execute('PRAGMA table_info(enroll_codes)')}:   # hub 1.23.0
        # code d'installation d'un host a distance : le script et le host utilisent l'adresse remote_url
        _conn.execute('ALTER TABLE enroll_codes ADD COLUMN remote INTEGER DEFAULT 0')
    if 'urgent' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:   # hub 1.29.0 : repartition
        # urgent : fichier passe en tete (priorite, relance « en tete ») ; avoid_* : machine a eviter apres une
        # erreur passagere ; free_retries : reprises sans penalite deja accordees
        for col in ('urgent INTEGER DEFAULT 0', 'avoid_host INTEGER', 'avoid_until REAL',
                    'free_retries INTEGER DEFAULT 0'):
            _conn.execute('ALTER TABLE jobs ADD COLUMN ' + col)
    if 'vmaf' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:     # hub 1.33.0 : qualite mesuree
        _conn.execute('ALTER TABLE jobs ADD COLUMN vmaf REAL')
    if 'hold_until' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:  # hub 1.39.0 : torrent
        _conn.execute('ALTER TABLE jobs ADD COLUMN hold_until REAL')
    if 'pretest' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:     # hub 1.40.0 : test source
        # NULL : pas encore teste ; 1 : source lisible ou sans risque ; 0 : abimee ; 2 : relance, pas de test
        _conn.execute('ALTER TABLE jobs ADD COLUMN pretest INTEGER')
    if 'holes' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:       # hub 1.47.0 : fichier troue
        _conn.execute('ALTER TABLE jobs ADD COLUMN holes INTEGER')      # NULL : pas encore regarde ; 0 : complet
    if 'out_path' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:    # hub 1.44.0 : API tiers
        # out_path : fichier reencode (chemin relatif, apres renommage) ; src_codec : codec video d'origine
        _conn.execute('ALTER TABLE jobs ADD COLUMN out_path TEXT')
        _conn.execute('ALTER TABLE jobs ADD COLUMN src_codec TEXT')
    if 'trial' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:       # hub 1.45.0 : essai en pause
        _conn.execute('ALTER TABLE jobs ADD COLUMN trial INTEGER DEFAULT 0')
    if 'vmaf_pc' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:     # hub 1.51.0 : note mesuree par le PC
        _conn.execute('ALTER TABLE jobs ADD COLUMN vmaf_pc REAL')
    if 'src_tracks' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:  # hub 1.52.0
        # pistes de l'original (type, codec, langue, titre...), notees juste avant son remplacement
        _conn.execute('ALTER TABLE jobs ADD COLUMN src_tracks TEXT')
    if 'better' not in {r[1] for r in _conn.execute('PRAGMA table_info(jobs)')}:      # hub 1.50.0 : 2e essai
        # 1 : note VMAF trop basse au premier essai, reencode une fois en meilleure qualite
        _conn.execute('ALTER TABLE jobs ADD COLUMN better INTEGER DEFAULT 0')
    if 'holes' not in {r[1] for r in _conn.execute('PRAGMA table_info(episodes)')}:   # hub 1.48.0 : toute la bibliotheque
        _conn.execute('ALTER TABLE episodes ADD COLUMN holes REAL')     # NULL : pas encore regarde ; sinon part vide
    _conn.execute('CREATE INDEX IF NOT EXISTS ep_holes ON episodes(path) WHERE holes IS NULL')
    _conn.execute('CREATE INDEX IF NOT EXISTS jobs_out ON jobs(out_path) WHERE out_path IS NOT NULL')
    if 'ip' not in {r[1] for r in _conn.execute('PRAGMA table_info(sessions)')}:   # hub 1.21.0 : sessions ouvertes
        for col in ('ip TEXT', 'agent TEXT', 'created REAL', 'last_seen REAL'):
            _conn.execute('ALTER TABLE sessions ADD COLUMN ' + col)


@contextmanager
def tx():
    """Transaction atomique (BEGIN IMMEDIATE) : sert à réserver un épisode sans doublon."""
    with _lock:
        _conn.execute('BEGIN IMMEDIATE')
        try:
            yield _conn
            _conn.execute('COMMIT')
        except BaseException:
            _conn.execute('ROLLBACK')
            raise


def q(sql, args=()):
    with _lock:
        return _conn.execute(sql, args).fetchall()


def one(sql, args=()):
    r = q(sql, args)
    return r[0] if r else None


def run(sql, args=()):
    with _lock:
        cur = _conn.execute(sql, args)
        return cur.lastrowid


def backup_to(target):
    """Copie la base ouverte dans la connexion sqlite3 target (sauvegarde a chaud, coherente)."""
    with _lock:
        _conn.backup(target)


def get_settings():
    """Reglages fusionnes avec les valeurs par defaut. Lus tres souvent (chaque signe de vie d'un agent, chaque
    rafraichissement de l'interface) : la base n'est relue qu'apres une modification. Chaque appel renvoie sa
    propre copie, que l'appelant peut modifier."""
    global _settings_json, _settings_ver
    with _lock:
        # une modification faite hors du hub (sqlite3, script d'administration : pause...) est prise en compte a chaud
        ver = _conn.execute('PRAGMA data_version').fetchone()[0]
        if ver != _settings_ver:
            _settings_json, _settings_ver = None, ver
        if _settings_json is None:
            out = json.loads(json.dumps(DEFAULTS))
            for r in q('SELECT key,value FROM settings'):
                v = json.loads(r['value'])
                if isinstance(out.get(r['key']), dict) and isinstance(v, dict):
                    out[r['key']].update(v)
                elif r['key'] in out:
                    out[r['key']] = v
            _settings_json = json.dumps(out)
        return json.loads(_settings_json)


def has_setting(key):
    return one('SELECT 1 FROM settings WHERE key=?', (key,)) is not None


def set_settings(patch):
    global _settings_json
    with _lock:
        cur = get_settings()
        try:
            for k, v in patch.items():
                if k not in DEFAULTS:
                    continue
                if isinstance(DEFAULTS[k], dict) and isinstance(v, dict):
                    merged = dict(cur[k])
                    merged.update({a: b for a, b in v.items() if a in DEFAULTS[k]})
                    v = merged
                run('INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                    (k, json.dumps(v)))
        finally:
            _settings_json = None
