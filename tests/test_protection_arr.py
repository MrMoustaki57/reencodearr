"""Protection des fichiers reencodes contre les mises a niveau de Sonarr / Radarr (hub 1.38.0) :
  - une serie ou un film avec un job passe sur une copie de son profil « ... - Reencodage protege » sans mise a niveau,
    le suivi ne change pas ; une seule copie par profil d'origine, reutilisee ;
  - etiquette « reencodearr » sur les series / films dont un fichier est termine ;
  - rien pour une serie sans job, ni pour un profil deja sans mise a niveau, ni quand le reglage est coupe ;
  - la copie suit l'original (formats, nom) ; une ancienne copie est retrouvee par son nom, une orpheline laissee.
Faux Sonarr / Radarr en memoire (serveur HTTP local).

Lancer depuis le dossier du projet : python tests/test_protection_arr.py
"""
import copy
import http.server
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time

TMP = tempfile.mkdtemp(prefix='rh-arr-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from app import arrguard, db, journal  # noqa: E402

db.init(os.path.join(TMP, 'data', 'hub.db'))


def ok(msg):
    print('  ok  :', msg)


def prof(i, name, up=True, fmt=0):
    return {'id': i, 'name': name, 'upgradeAllowed': up, 'cutoff': 7, 'items': [{'quality': {'id': 7}}],
            'minFormatScore': 0, 'cutoffFormatScore': fmt, 'formatItems': []}


APPS = {
    'sonarr': {'qualityprofile': [prof(1, 'HD'), prof(2, 'Sans upgrade', up=False),
                                  prof(9, 'Vieux - Reencodage protege', up=False)],
               'series': [{'id': 11, 'title': 'Lost', 'path': '/tv/Lost', 'qualityProfileId': 1, 'monitored': True},
                          {'id': 12, 'title': 'Suits', 'path': '/tv/Suits', 'qualityProfileId': 1, 'monitored': False},
                          {'id': 13, 'title': 'ALF', 'path': '/tv/ALF', 'qualityProfileId': 2, 'monitored': True},
                          {'id': 14, 'title': 'Autre', 'path': '/tv/Autre', 'qualityProfileId': 1, 'monitored': True}]},
    'radarr': {'qualityprofile': [prof(1, '1080p')],
               'movie': [{'id': 21, 'title': 'Heat', 'year': 1995, 'path': '/films/Heat (1995)', 'qualityProfileId': 1,
                          'monitored': True}], 'tag': [{'id': 4, 'label': 'jellyfin'}]},
}
APPS['sonarr']['tag'] = []
CALLS = []


def handler(app):
    class H(http.server.BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def reply(self, obj, code=200):
            b = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header('Content-Length', str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def parts(self):
            m = re.match(r'/api/v3/(\w+)(?:/(\d+))?', self.path)
            return m.group(1), (int(m.group(2)) if m.group(2) else None)

        def do_GET(self):
            kind, i = self.parts()
            rows = APPS[app][kind]
            self.reply(next(r for r in rows if r['id'] == i) if i else rows)

        def do_POST(self):
            kind, _ = self.parts()
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            body['id'] = max([r['id'] for r in APPS[app][kind]] + [0]) + 1
            APPS[app][kind].append(body)
            CALLS.append((app, 'POST', kind, body['id']))
            self.reply(body, 201)

        def do_PUT(self):
            kind, i = self.parts()
            body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
            rows = APPS[app][kind]
            rows[[r['id'] for r in rows].index(i)] = body
            CALLS.append((app, 'PUT', kind, i, self.path))
            self.reply(body, 202)
    return H


ports = {}
for app in APPS:
    srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), handler(app))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    ports[app] = srv.server_port
db.set_settings({'sonarr': {'url': 'http://127.0.0.1:%d' % ports['sonarr'], 'api_key': 'k'},
                 'radarr': {'url': 'http://127.0.0.1:%d' % ports['radarr'], 'api_key': 'k'}})
journal.info = journal.warn = lambda *a, **k: None


def job(series, status='queued'):
    db.run("INSERT INTO jobs(path,series,batch,status,created,src_size,src_mtime) VALUES(?,?,1,?,?,1,1)",
           (series + '/x.mkv', series, status, time.time()))


def entry(app, kind, i):
    return next(r for r in APPS[app][kind] if r['id'] == i)


def by_name(app, name):
    return next((p for p in APPS[app]['qualityprofile'] if p['name'] == name), None)


job('Lost')
job('Suits', 'done')
job('ALF', 'encoding')
job('.films/Heat (1995)', 'done')
job('Inconnue')
job('Autre', 'failed')                         # seulement en echec : l'original reste, rien a proteger

assert arrguard.run_once() == 3, arrguard.STATUS
cp = by_name('sonarr', 'HD - Reencodage protege')
assert cp and cp['upgradeAllowed'] is False and cp['items'] == by_name('sonarr', 'HD')['items']
assert entry('sonarr', 'series', 11)['qualityProfileId'] == cp['id'] == entry('sonarr', 'series', 12)['qualityProfileId']
assert entry('sonarr', 'series', 11)['monitored'] is True and entry('sonarr', 'series', 12)['monitored'] is False
assert entry('sonarr', 'series', 13)['qualityProfileId'] == 2, 'profil deja sans mise a niveau : inchange'
assert entry('sonarr', 'series', 14)['qualityProfileId'] == 1, 'serie seulement en echec : inchangee'
assert [c for c in CALLS if c[1] == 'POST' and c[2] == 'qualityprofile'] == [('sonarr', 'POST', 'qualityprofile', cp['id']),
                                                ('radarr', 'POST', 'qualityprofile', 2)], 'une copie par profil'
assert all('moveFiles=false' in c[4] for c in CALLS if c[1] == 'PUT' and c[2] in ('series', 'movie'))
rc = by_name('radarr', '1080p - Reencodage protege')
assert rc and entry('radarr', 'movie', 21)['qualityProfileId'] == rc['id']
assert '1 introuvable' in arrguard.STATUS['msg'], arrguard.STATUS
tg = APPS['sonarr']['tag']
assert tg == [{'label': 'reencodearr', 'id': 1}], tg
assert entry('sonarr', 'series', 12)['tags'] == [1], 'serie avec un fichier termine : etiquette'
assert not entry('sonarr', 'series', 11).get('tags') and not entry('sonarr', 'series', 13).get('tags'), 'pas encore'
assert [x['label'] for x in APPS['radarr']['tag']] == ['jellyfin', 'reencodearr']
assert entry('radarr', 'movie', 21)['tags'] == [5]
ok('series et film avec un job : copie sans mise a niveau, suivi inchange, une seule copie par profil')
ok('etiquette « reencodearr » creee une fois et posee des qu un fichier est termine')

CALLS.clear()
assert arrguard.run_once() == 0 and not CALLS, 'deuxieme passe : rien a faire'
job('Autre')
assert arrguard.run_once() == 1 and [c for c in CALLS if c[1] == 'POST'] == [], 'copie reutilisee'
ok('passe suivante : rien de refait ; copie existante reutilisee pour une nouvelle serie')

hd = by_name('sonarr', 'HD')
hd.update(name='HD MULTi', cutoffFormatScore=400, formatItems=[{'format': 3, 'score': 400}])
CALLS.clear()
arrguard.run_once()
cp = by_name('sonarr', 'HD MULTi - Reencodage protege')
assert cp and cp['cutoffFormatScore'] == 400 and cp['formatItems'] == hd['formatItems'] and not cp['upgradeAllowed']
assert by_name('sonarr', 'Vieux - Reencodage protege')['upgradeAllowed'] is False, 'orpheline laissee telle quelle'
ok('la copie suit l original (nom, formats) ; copie orpheline laissee')

# ancienne copie (script TrueNAS) retrouvee par son nom
APPS['radarr']['qualityprofile'] += [prof(5, '4K'), prof(6, '4K - Reencodage protege', up=False)]
APPS['radarr']['movie'].append({'id': 22, 'title': 'Ran', 'year': 1985, 'path': '/films/Ran (1985)',
                                'qualityProfileId': 5, 'monitored': True})
job('.films/Ran (1985)', 'done')
n = len(APPS['radarr']['qualityprofile'])
arrguard.run_once()
assert entry('radarr', 'movie', 22)['qualityProfileId'] == 6 and len(APPS['radarr']['qualityprofile']) == n
ok('ancienne copie retrouvee par son nom, pas de doublon')

db.set_settings({'sonarr': {'protect': False}})
APPS['sonarr']['series'].append({'id': 15, 'title': 'Monk', 'path': '/tv/Monk', 'qualityProfileId': 1,
                                 'monitored': True})
job('Monk')
arrguard.run_once()
assert entry('sonarr', 'series', 15)['qualityProfileId'] == 1, 'reglage coupe : rien'
ok('reglage sonarr.protect coupe : Sonarr laisse tel quel')

shutil.rmtree(TMP, ignore_errors=True)
print('tests protection Sonarr / Radarr : OK')
