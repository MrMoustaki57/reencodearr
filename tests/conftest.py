"""pytest : chaque fichier tests/test_*.py est un script autonome (code au niveau du module, base et variables
d'environnement propres, remplacement de fonctions de l'agent). Importes ensemble dans un seul processus, ils se
marchent dessus et echouent des la collecte. Ici, chaque script devient un test lance dans son propre processus,
exactement comme « python tests/test_xxx.py » (ce que fait la CI).

  python -m pytest tests            # tous les scripts
  python -m pytest tests -k pistes  # un seul
"""
import os
import subprocess
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def pytest_pycollect_makemodule(module_path, parent):
    if module_path.name.startswith('test_'):
        return ScriptFile.from_parent(parent, path=module_path)
    return None


class ScriptFile(pytest.File):
    def collect(self):
        yield ScriptItem.from_parent(self, name=self.path.stem)


class ScriptFailed(Exception):
    pass


class ScriptItem(pytest.Item):
    def runtest(self):
        p = subprocess.run([sys.executable, str(self.path)], cwd=ROOT, capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=900)
        if p.returncode != 0:
            raise ScriptFailed('code %d\n%s\n%s' % (p.returncode, p.stdout[-4000:], p.stderr[-4000:]))

    def repr_failure(self, excinfo):
        if isinstance(excinfo.value, ScriptFailed):
            return str(excinfo.value)
        return super().repr_failure(excinfo)

    def reportinfo(self):
        return self.path, 0, 'script %s' % self.path.name
