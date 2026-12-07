"""Protection des fichiers reencodes contre les mises a niveau de Sonarr / Radarr (hub 1.38.0).

Des qu'une serie ou un film a un job (en file, en cours ou termine), le hub passe la serie Sonarr / le film Radarr
sur une copie de son profil de qualite nommee « <profil> - Reencodage protege », identique a l'original sauf
upgradeAllowed = False : Sonarr / Radarr ne telechargent plus une autre version par-dessus le fichier reencode. Le
suivi (monitored) ne change pas : les nouveaux episodes d'une serie en cours arrivent toujours. Des qu'un fichier
est reencode, la serie / le film recoit aussi l'etiquette (tag) « reencodearr », pour les filtrer dans Sonarr / Radarr.

La copie suit l'original : si le profil d'origine change (formats, qualites, nom), la copie est mise a jour a la passe
suivante. Le lien copie -> original est garde dans data/arr-protect.json ; une copie sans lien connu (creee avant,
par exemple par l'ancien script de TrueNAS) est retrouvee par son nom, sinon laissee telle quelle (elle protege deja).

Reprend et remplace le script niaflyx-reencode-profile-guard de TrueNAS, qui lisait l'ancienne base du hub.
Reglages : sonarr.protect / radarr.protect (actifs par defaut). Une erreur n'arrete jamais la file.
"""
import json
import os
import threading
import time

from . import config, db, journal, library, radarr, retry, sonarr

SUFFIX = ' - Reencodage protege'
TAG = 'reencodearr'                     # etiquette posee sur les series / films dont un fichier est reencode
PASS_S = 300
STATE_FILE = os.path.join(config.DATA_DIR, 'arr-protect.json')
_lock = threading.Lock()
STATUS = {'last': 0, 'protected': 0, 'errors': 0, 'msg': ''}
_IGNORED = ('id', 'name', 'upgradeAllowed')
RESCAN_DELAY_S = 60
_rescans = {}           # serie / film -> heure de la demande (regroupe les episodes d'une meme serie)


def _state():
    try:
        with open(STATE_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def _save(d):
    tmp = STATE_FILE + '.tmp'
    with open(tmp, 'w') as f:
        json.dump(d, f)
    os.replace(tmp, STATE_FILE)


def _body(p):
    return {k: v for k, v in p.items() if k not in _IGNORED}


def _apps():
    """(nom, module, chemin API de l'entree, liste, recherche) des applications configurees et a proteger."""
    out = []
    if sonarr.configured() and sonarr.cfg().get('protect', True):
        out.append(('sonarr', sonarr, 'series', lambda: sonarr.series_list(0), sonarr.find_series))
    if radarr.configured() and radarr.cfg().get('protect', True):
        out.append(('radarr', radarr, 'movie', lambda: radarr.movie_list(0), radarr.find_movie))
    return out


def sync_copies(app, mod, state):
    """Met les copies protegees au niveau de leur original. Renvoie {id original: copie} et tous les profils."""
    profiles = mod._req('/api/v3/qualityprofile')
    by_id = {p['id']: p for p in profiles}
    links = state.setdefault(app, {})
    copies = {}
    for p in profiles:
        if not p['name'].endswith(SUFFIX):
            continue
        orig = by_id.get(links.get(str(p['id'])))
        if orig is None:
            base = p['name'][:-len(SUFFIX)]
            orig = next((o for o in profiles if o['name'] == base), None)
            if orig is None:
                continue                        # copie orpheline : elle protege deja, on n'y touche pas
            links[str(p['id'])] = orig['id']
        copies[orig['id']] = p
        want = dict(_body(orig), id=p['id'], name=orig['name'] + SUFFIX, upgradeAllowed=False)
        if _body(p) != _body(want) or p['name'] != want['name'] or p.get('upgradeAllowed'):
            mod._req('/api/v3/qualityprofile/%d' % p['id'], 'PUT', want)
            journal.info(app, 'profil « %s » mis a jour depuis « %s »' % (want['name'], orig['name']))
    for cid in [c for c in links if int(c) not in by_id]:
        del links[cid]                          # copie supprimee a la main
    return copies, by_id


def tag_id(mod, cache):
    """Id de l'etiquette TAG dans Sonarr / Radarr, creee si besoin."""
    if 'tag' not in cache:
        t = next((x for x in mod._req('/api/v3/tag') if x.get('label', '').lower() == TAG), None)
        cache['tag'] = (t or mod._req('/api/v3/tag', 'POST', {'label': TAG}))['id']
    return cache['tag']


def protect_entry(app, mod, kind, entry, copies, by_id, state, tag=None):
    """Passe une serie / un film sur la copie protegee de son profil, et pose l'etiquette tag (id) si donnee.
    True si quelque chose a change."""
    cur = by_id.get(entry.get('qualityProfileId'))
    copy = None
    if cur is not None and cur.get('upgradeAllowed') and not cur['name'].endswith(SUFFIX):
        copy = copies.get(cur['id'])
        if copy is None:
            new = dict(_body(cur), name=cur['name'] + SUFFIX, upgradeAllowed=False)
            copy = mod._req('/api/v3/qualityprofile', 'POST', new)
            copies[cur['id']] = by_id[copy['id']] = copy
            state.setdefault(app, {})[str(copy['id'])] = cur['id']
            journal.info(app, 'profil « %s » cree (sans mise a niveau)' % copy['name'])
    add_tag = tag is not None and tag not in (entry.get('tags') or [])
    if copy is None and not add_tag:
        return False                            # deja sans mise a niveau (copie protegee ou profil choisi ainsi)
    full = mod._req('/api/v3/%s/%d' % (kind, entry['id']), timeout=60)
    monitored = full.get('monitored')
    if copy is not None:
        full['qualityProfileId'] = copy['id']
    if add_tag:
        full['tags'] = sorted(set(full.get('tags') or []) | {tag})
    mod._req('/api/v3/%s/%d?moveFiles=false' % (kind, entry['id']), 'PUT', full, timeout=60)
    entry.update(qualityProfileId=full.get('qualityProfileId'), tags=full['tags'] if add_tag else entry.get('tags'))
    if copy is not None:
        journal.info(app, '%s : profil « %s » (Sonarr / Radarr ne remplaceront plus les fichiers reencodes)' % (
            full.get('title') or entry.get('title'), copy['name']))
        if mod._req('/api/v3/%s/%d' % (kind, entry['id']), timeout=60).get('monitored') != monitored:
            journal.warn(app, '%s : le suivi a change pendant la protection' % full.get('title'))
    return True


def groups():
    """{serie ou film: au moins un fichier termine ?} pour ceux qui ont un job en file, en cours ou termine."""
    return {r['series']: bool(r['d']) for r in db.q(
        "SELECT series, MAX(status='done') d FROM jobs WHERE status IN "
        "('queued','claimed','encoding','uploading','verifying','done') GROUP BY series")}


def run_once():
    """Une passe complete. Renvoie le nombre d'entrees modifiees (profil et/ou etiquette) pendant cette passe."""
    with _lock:
        state, done, errors, missing = _state(), 0, 0, 0
        keys = groups()
        for app, mod, kind, listing, find in _apps():
            try:
                copies, by_id = sync_copies(app, mod, state)
                cache = {}
                listing()                       # liste fraiche : les profils viennent peut-etre de changer
                for key in keys:
                    if library.is_movie(key) != (app == 'radarr'):
                        continue
                    e = find(library.display(key))
                    if not e:
                        missing += 1
                        continue
                    try:
                        tag = tag_id(mod, cache) if keys[key] else None
                        done += protect_entry(app, mod, kind, e, copies, by_id, state, tag)
                    except Exception as ex:
                        errors += 1
                        journal.warn(app, '%s : protection impossible : %s' % (library.display(key), ex))
            except Exception as ex:
                errors += 1
                journal.warn(app, 'protection des fichiers reencodes impossible : %s' % ex)
        _save(state)
        STATUS.update(last=time.time(), protected=STATUS['protected'] + done, errors=errors,
                      msg='%d protege(s), %d introuvable(s), %d erreur(s)' % (done, missing, errors))
        return done


# ------------------------------------------------------------------ relecture apres remplacement (hub 1.39.0)
def rescan(key):
    """Apres un remplacement : Sonarr / Radarr reliront la serie / le film (nouveau nom, nouvelle taille) au lieu de
    decouvrir plus tard un « fichier disparu ». Regroupe : une seule relecture par serie toutes les RESCAN_DELAY_S."""
    movie = library.is_movie(key)
    mod = radarr if movie else sonarr
    if mod.configured() and mod.cfg().get('rescan', True):
        with _lock_rescan:
            _rescans.setdefault(key, time.time())


_lock_rescan = threading.Lock()


def _rescan_one(key):
    movie = library.is_movie(key)
    mod, name = (radarr if movie else sonarr), library.display(key)
    e = (radarr.find_movie if movie else sonarr.find_series)(name)
    if not e:
        journal.warn('radarr' if movie else 'sonarr', '%s : introuvable, relecture impossible' % name)
        return
    body = {'name': 'RescanMovie', 'movieId': e['id']} if movie else {'name': 'RescanSeries', 'seriesId': e['id']}
    mod._req('/api/v3/command', 'POST', body, timeout=60)


def flush_rescans(now=None):
    """Envoie les relectures demandees depuis plus de RESCAN_DELAY_S. Renvoie le nombre envoye."""
    now = now or time.time()
    with _lock_rescan:
        due = [k for k, t in _rescans.items() if now - t >= RESCAN_DELAY_S]
        for k in due:
            del _rescans[k]
    n = 0
    for key in due:
        app = 'radarr' if library.is_movie(key) else 'sonarr'
        try:
            _rescan_one(key)
            n += 1
        except Exception as e:
            journal.warn(app, '%s : relecture impossible (%s), nouvel essai plus tard' % (library.display(key), e))
            retry.later(app, 'relecture de %s' % library.display(key), _rescan_one, key)
    return n


def loop():
    time.sleep(30)
    last = 0
    while True:
        try:
            flush_rescans()
        except Exception as e:
            journal.error('system', 'relecture Sonarr / Radarr : %s' % e)
        if time.time() - last >= PASS_S:
            last = time.time()
            try:
                run_once()
            except Exception as e:
                journal.error('system', 'protection Sonarr / Radarr : %s' % e)
        time.sleep(30)


def start_background():
    threading.Thread(target=loop, daemon=True, name='arr-protect').start()
