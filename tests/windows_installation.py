"""Windows seulement, en administrateur (CI) : la commande d'installation reutilisable, pour de vrai (PowerShell 5.1,
Python embarque, tache planifiee en compte SYSTEM), devant un faux hub qui refuse les premieres inscriptions.
  - l'installation n'annonce pas de succes et affiche la derniere erreur ;
  - la tache retente l'inscription au-dela de 3 echecs, les note dans boot.log (sans la cle), puis l'agent demarre ;
  - une nouvelle installation, hub en marche, annonce la machine inscrite.

  python tests/windows_installation.py   (environ 4 minutes)
"""
import http.server
import json
import os
import re
import shutil
import subprocess
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
D = os.path.join(os.environ['ProgramData'], 'Reencodearr-agent')
KEY, PORT = 'CleSecreteDeTest', 18099
URL = 'http://127.0.0.1:%d' % PORT
SEEN = {'register': 0, 'heartbeat': 0, 'refuse': 5}

src = open(os.path.join(ROOT, 'app', 'main.py'), encoding='utf-8').read()
pyurl = re.search(r"'(https://www\.python\.org/[^']+embed-amd64\.zip)'", src).group(1)
SCRIPT = re.search(r'ENROLL_PS1 = r"""(.*?)"""', src, re.S).group(1)
for a, b in (('__HUB__', URL), ('__CODE__', KEY), ('$__REUSABLE__', '$true'), ('__PYURL__', pyurl), ('__FFURL__', 'inutile')):
    SCRIPT = SCRIPT.replace(a, b)


class Hub(http.server.BaseHTTPRequestHandler):
    def send(self, body, code=200, kind='application/json'):
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/enroll/%s/windows' % KEY:
            self.send(SCRIPT.encode('ascii'), kind='text/plain; charset=utf-8')
        elif self.path == '/agent/agent.py':
            with open(os.path.join(ROOT, 'agent', 'agent.py'), 'rb') as f:
                self.send(f.read(), kind='text/x-python')
        else:
            self.send(b'{}', 404)

    def do_POST(self):
        self.rfile.read(int(self.headers.get('Content-Length') or 0))
        if self.path == '/api/agent/register':
            SEEN['register'] += 1
            if SEEN['register'] <= SEEN['refuse']:
                self.send(b'{"detail":"hub en panne"}', 503)
            else:
                self.send(json.dumps({'token': 'x' * 43, 'host_id': 1, 'name': 'pc'}).encode())
        elif self.path == '/api/agent/heartbeat':
            SEEN['heartbeat'] += 1
            self.send(json.dumps({'enabled': True, 'gpus_enabled': [], 'paused': True, 'update': False, 'hub_url': '',
                                  'policy': {}}).encode())
        else:
            self.send(b'{"job":null}')

    def log_message(self, *a):
        pass


def ps(cmd):
    # la CI lance ce test depuis PowerShell 7 : sans ses modules, que PowerShell 5.1 prendrait pour les siens
    env = {k: v for k, v in os.environ.items() if k.upper() != 'PSMODULEPATH'}
    p = subprocess.run(['powershell', '-NoProfile', '-ExecutionPolicy', 'Bypass', '-Command', cmd],
                       capture_output=True, text=True, errors='replace', timeout=400, env=env)
    return p.stdout + p.stderr


def stop():
    ps("Stop-ScheduledTask 'Reencodearr agent' -ErrorAction SilentlyContinue; "
       "Get-CimInstance Win32_Process -Filter \"Name='python.exe'\" | Where-Object { $_.ExecutablePath -like '*Reencodearr-agent*' } | "
       "ForEach-Object { Stop-Process -Id $_.ProcessId -Force }")


def wait(what, fn, seconds):
    end = time.time() + seconds
    while time.time() < end:
        if fn():
            return
        time.sleep(1)
    raise AssertionError('%s : rien en %d s (%s)' % (what, seconds, SEEN))


def read(name):
    try:
        with open(os.path.join(D, name), encoding='utf-8-sig', errors='replace') as f:
            return f.read()
    except OSError:
        return ''


# l'icone mesure l'inactivite de la session (code C# compile par PowerShell 5.1) ; le service, lui, recoit 0 de Windows
asrc = open(os.path.join(ROOT, 'agent', 'agent.py'), encoding='utf-8').read()
cs = re.search(r"\$cs = @'\n(.*?)\n'@", asrc, re.S).group(1)
tmp = os.path.join(os.environ['TEMP'], 'rh-icone.cs')
with open(tmp, 'w', encoding='utf-8-sig') as f:
    f.write(cs)
out = ps("Add-Type -TypeDefinition (Get-Content -Raw -Encoding UTF8 '%s') -ReferencedAssemblies System.Windows.Forms, "
         "System.Drawing -ErrorAction Stop; 'inactif=' + [Reencodearr.Idle]::Seconds()" % tmp)
assert re.search(r'inactif=\d+', out), out
print('  ok  : l icone sait mesurer l inactivite (%s)' % out.strip())

INSTALL = "irm '%s/enroll/%s/windows' | iex" % (URL, KEY)
server = http.server.ThreadingHTTPServer(('127.0.0.1', PORT), Hub)
threading.Thread(target=server.serve_forever, daemon=True).start()
shutil.rmtree(D, ignore_errors=True)
os.makedirs(os.path.join(D, 'ffmpeg'))
for n in ('ffmpeg.exe', 'ffprobe.exe'):      # le vrai ffmpeg pese plus de 100 Mo et ne sert pas ici
    open(os.path.join(D, 'ffmpeg', n), 'w').close()
try:
    out = ps(INSTALL)
    print(out)
    assert 'pas encore inscrite' in out and 'hub en panne' in out and 'Machine inscrite' not in out, 'succes annonce a tort'
    print('  ok  : inscription refusee : l installation le dit, avec l erreur')
    wait('inscription', lambda: read('config.json'), 200)
    boot = read('boot.log')
    print(boot)
    assert boot.count('hub en panne') == SEEN['refuse'] and KEY not in boot, 'boot.log'
    wait('agent demarre', lambda: SEEN['heartbeat'] and 'demarre' in read('agent.log'), 60)
    print('  ok  : inscription retentee au-dela de 3 echecs, erreurs notees sans la cle, agent demarre')
    stop()
    out = ps(INSTALL)
    print(out)
    assert 'Machine inscrite' in out and 'ATTENTION' not in out, 'reinstallation'
    print('  ok  : reinstallation : machine annoncee inscrite')
finally:
    stop()
    ps("Unregister-ScheduledTask 'Reencodearr agent' -Confirm:$false")
print('installation Windows : OK')
