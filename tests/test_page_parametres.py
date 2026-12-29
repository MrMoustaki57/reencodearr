"""Hub 1.46.0 : page Paramètres par rubriques. Vérifie, sans navigateur, que chaque champ lu à l'enregistrement
existe une seule fois dans le formulaire, et que chaque réglage du hub y est envoyé (sinon il se perdrait en silence).

Lancer depuis le dossier du projet : python tests/test_page_parametres.py
"""
import os
import re
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
from app import db  # noqa: E402

js = open(os.path.join(ROOT, 'app', 'static', 'app.js'), encoding='utf-8').read()
form = js[js.index('async function loadSettings('):js.index('const disksForm')]
read = js[js.index('const disksForm'):js.index("if (id === 'sn_test')")] + \
    js[js.index('function transferForm()'):js.index('// Page rangée par rubriques')]

ids = re.findall(r"\b(?:numIn|txtIn|keyIn|selIn|check)\('(\w+)'", form)
for p in ('jf', 'jf2'):                     # les deux serveurs Jellyfin partagent le meme modele
    ids += [p + x for x in re.findall(r"\b(?:txtIn|keyIn)\(p \+ '(\w+)'", form)]
assert len(ids) == len(set(ids)), 'champ en double : %s' % sorted(i for i in ids if ids.count(i) > 1)
used = set(re.findall(r"\$\('#(\w+)'\)\.(?:value|checked)", read))
assert len(used) > 60 and used <= set(ids), 'champ lu mais absent du formulaire : %s' % sorted(used - set(ids))
assert set(ids) - used == {'bk_secrets'}, 'champ affiché mais jamais enregistré : %s' % sorted(set(ids) - used)
print('  ok  : %d champs, chacun affiché une fois et enregistré' % len(used))

save = js[js.index("if (id === 'saveAll')"):js.index("toast('Paramètres enregistrés.')")]
sent = {k for k in db.DEFAULTS if re.search(r'\b%s: ' % k, save)} | {'fragile', 'pool'}       # disksForm
# known_ips, setup_done : réservés au hub ; paused : bouton de la file ; hardlink_wait : sans case à ce jour
hidden = set(db.DEFAULTS) - sent
assert hidden == {'known_ips', 'setup_done', 'paused', 'hardlink_wait'}, hidden
print('  ok  : tous les réglages du hub sont envoyés')

panes = re.findall(r"^  \['(\w+)', ", js[js.index('const PANES'):js.index('const PANE_STORE')], re.M)
bodies = re.findall(r'^    (\w+):$', form, re.M)
assert panes == bodies and len(panes) == 9, (panes, bodies)

# hub ouvert en http://<ip> : navigator.clipboard absent, toute copie doit passer par copyText et son repli
copy = js[js.index('async function copyText('):js.index('function dialog(')]
assert "execCommand('copy')" in copy and not re.search(r'navigator\.clipboard\??\.', js.replace(copy, '')), 'copie sans repli http'
print('  ok  : les boutons Copier marchent aussi en http')
print('tests page Paramètres : OK')
