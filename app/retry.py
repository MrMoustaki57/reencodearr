"""Nouvelles tentatives espacees pour les appels qui echouent par delai depasse ou panne passagere (hub 1.39.0) :
annonce a Jellyfin, relecture Sonarr / Radarr. 1 min, 5 min, 15 min, 1 h puis 3 h ; abandon (journal) apres la
derniere. Garde en memoire : un redemarrage du hub oublie les tentatives en attente (rien de grave, le scan normal
de Jellyfin / Sonarr / Radarr finit par voir le fichier)."""
import threading
import time

from . import journal

DELAYS = (60, 300, 900, 3600, 3 * 3600)
_lock = threading.Lock()
_pending = []           # [prochaine heure, essai deja fait, categorie, libelle, fonction, args]


def later(cat, label, fn, *args, attempt=0, base=None):
    """Programme fn(*args) apres l'echec numero attempt+1. False si toutes les tentatives sont epuisees."""
    if attempt >= len(DELAYS):
        journal.warn(cat, '%s : abandon apres %d nouvelles tentatives' % (label, len(DELAYS)))
        return False
    with _lock:
        _pending.append([(base or time.time()) + DELAYS[attempt], attempt + 1, cat, label, fn, args])
    return True


def pending():
    with _lock:
        return len(_pending)


def run_due(now=None):
    """Lance les tentatives arrivees a echeance. Renvoie le nombre de reussites."""
    now = now or time.time()
    with _lock:
        due = [p for p in _pending if p[0] <= now]
        _pending[:] = [p for p in _pending if p[0] > now]
    ok = 0
    for _, attempt, cat, label, fn, args in due:
        try:
            fn(*args)
            ok += 1
            journal.info(cat, '%s : reussi a la tentative %d' % (label, attempt + 1))
        except Exception as e:
            journal.warn(cat, '%s : tentative %d en echec (%s)' % (label, attempt + 1, str(e)[:120]))
            later(cat, label, fn, *args, attempt=attempt, base=now)
    return ok


def loop():
    while True:
        time.sleep(20)
        try:
            run_due()
        except Exception as e:
            journal.error('system', 'nouvelles tentatives : %s' % e)


def start_background():
    threading.Thread(target=loop, daemon=True, name='retry').start()
