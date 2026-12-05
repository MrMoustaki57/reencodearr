"""Telechargement en plusieurs connexions (agent 1.15.0) : la source arrive en 4 morceaux simultanes (requetes Range),
chaque morceau reprend apres une coupure, et l'agent revient a une seule connexion si le serveur ignore Range.

Aucun GPU ni ffmpeg necessaire. Lancer depuis le dossier du projet : python tests/test_telechargement_parallele.py
"""
import http.server
import os
import re
import sys
import tempfile
import threading
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, 'agent'))
import agent  # noqa: E402

agent.log = lambda m: None
agent._retry_wait = lambda *a: None
DATA = os.urandom(3 * 1000 * 1000 + 17)
state = {'range': True, 'cut': set(), 'conns': 0, 'max': 0, 'live': 0}
lock = threading.Lock()


class H(http.server.BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_GET(self):
        with lock:
            state['conns'] += 1
            state['live'] += 1
            state['max'] = max(state['max'], state['live'])
        try:
            time.sleep(0.1)     # laisse aux autres morceaux le temps de demarrer : on verifie qu'ils se chevauchent
            m = re.match(r'bytes=(\d+)-(\d*)', self.headers.get('Range') or '')
            if m and state['range']:
                a = int(m.group(1))
                b = int(m.group(2)) if m.group(2) else len(DATA) - 1
                body = DATA[a:b + 1]
                self.send_response(206)
                self.send_header('Content-Range', 'bytes %d-%d/%d' % (a, b, len(DATA)))
            else:
                a, body = 0, DATA
                self.send_response(200)
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            if a in state['cut']:       # coupure au milieu du morceau
                state['cut'].discard(a)
                self.wfile.write(body[:len(body) // 2])
                self.wfile.flush()
                self.connection.close()
                return
            self.wfile.write(body)
        except (ConnectionResetError, BrokenPipeError):
            pass                        # le client a lache la connexion (repli sans Range)
        finally:
            with lock:
                state['live'] -= 1


srv = http.server.ThreadingHTTPServer(('127.0.0.1', 0), H)
threading.Thread(target=srv.serve_forever, daemon=True).start()
agent.CFG.update(hub='http://127.0.0.1:%d' % srv.server_port, token='t')
agent.PARALLEL_MIN = 1000
agent.KeepAlive.every = 0.05
job = {'id': 1, 'size': len(DATA), 'token': 'x'}
reports = []
dest = os.path.join(tempfile.mkdtemp(), 'src.mkv')

agent.download_parallel(job, dest, lambda *a: reports.append(a) and False)
assert open(dest, 'rb').read() == DATA
assert state['max'] >= 2 and state['conns'] == 4, state
ok = print
ok('  ok  : 4 morceaux simultanes, fichier identique')

step = -(-len(DATA) // 4)
state.update(conns=0, cut={step, 3 * step})
agent.download_parallel(job, dest, lambda *a: False)
assert open(dest, 'rb').read() == DATA and state['conns'] == 6, state
ok('  ok  : deux morceaux coupes reprennent ou ils en etaient')

state.update(conns=0, range=False)
agent.download_parallel(job, dest, lambda *a: False)
assert open(dest, 'rb').read() == DATA, 'repli une connexion'
ok('  ok  : serveur sans Range : repli sur une seule connexion')

agent.PARALLEL_MIN = 10 ** 9
state.update(conns=0, range=True)
agent.download_parallel(job, dest, lambda *a: False)
assert open(dest, 'rb').read() == DATA and state['conns'] == 1
ok('  ok  : petite source : une seule connexion')
srv.shutdown()
print('tests telechargement en plusieurs connexions : OK')
