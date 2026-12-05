"""Controle des langues audio (hub 1.25.8) : un MP4 marque « und » ressort d'un Matroska sans langue, ce n'est pas
une difference ; « fre » et « fra » sont la meme langue ; une vraie difference reste refusee.
Lancer depuis le dossier du projet : python tests/test_langues.py
"""
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TMP = tempfile.mkdtemp(prefix='rh-langues-')
os.environ.update(DATA_DIR=os.path.join(TMP, 'data'), SERIES_DIR=os.path.join(TMP, 'series'),
                  MOVIES_DIR=os.path.join(TMP, 'films'))
sys.path.insert(0, ROOT)
from app import jobs  # noqa: E402


def same(a, b):
    return [jobs.same_lang(x) for x in a] == [jobs.same_lang(x) for x in b]


assert same(['und'], [None]), 'MP4 « und » -> MKV sans langue'
assert same(['und', 'fre'], ['', 'fra'])
assert same(['UND'], ['zxx']) and same(['FRE'], ['fra']) and same(['ger'], ['deu'])
assert not same(['fre'], ['eng']), 'une vraie difference reste refusee'
assert not same(['fre', 'eng'], ['eng', 'fre']), 'ordre des pistes inverse : refuse'
assert not same(['fre'], [None]), 'une langue connue perdue reste refusee'
print('  ok  : und / sans langue / zxx equivalents, fre = fra, vraies differences refusees')
print('tests langues audio : OK')
