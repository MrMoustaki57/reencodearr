"""Lecture de l'etat d'un pool sur le TrueNAS (hub 1.45.0) : API JSON-RPC 2.0 par WebSocket (wss://.../api/current,
TrueNAS 25.04 et plus). Une seule question est posee, pool.query ; la cle est celle d'un utilisateur en lecture seule.

Toujours en TLS : le TrueNAS revoque une cle envoyee en clair. Son certificat est en general auto-signe : le hub
retient l'empreinte vue a la premiere connexion et n'envoie plus la cle si elle change (bouton « Enregistrer et
tester » pour accepter le nouveau certificat). Client WebSocket minimal, en bibliotheque standard.
"""
import base64
import hashlib
import json
import os
import secrets
import socket
import ssl
import struct
import time
from urllib.parse import urlsplit

from . import config

TIMEOUT = 15
MAX_MSG = 8 << 20
PIN_FILE = os.path.join(config.DATA_DIR, 'truenas-cert.json')
_GUID = '258EAFA5-E914-47DA-95CA-C5AB0DC85B11'


def configured(p):
    return bool(p.get('url') and p.get('user') and p.get('api_key'))


def _pins():
    try:
        with open(PIN_FILE) as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def forget_pin():
    try:
        os.remove(PIN_FILE)
    except OSError:
        pass


def _check_pin(where, der):
    got, pins = hashlib.sha256(der).hexdigest(), _pins()
    if where not in pins:
        with open(PIN_FILE, 'w') as f:
            json.dump({where: got}, f)
    elif pins[where] != got:
        raise RuntimeError('le certificat du TrueNAS a change : cle non envoyee. Si c\'est normal, « Enregistrer et '
                           'tester » dans les Parametres')


class _WS:
    def __init__(self, url):
        u = urlsplit(url)
        if u.scheme != 'https':
            raise RuntimeError('adresse https:// obligatoire')
        host, port = u.hostname, u.port or 443
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE         # certificat auto-signe : controle par son empreinte, ci-dessous
        self.end = time.monotonic() + TIMEOUT
        raw = socket.create_connection((host, port), timeout=TIMEOUT)
        try:
            self.s = ctx.wrap_socket(raw, server_hostname=host)
        except BaseException:
            raw.close()
            raise
        self.buf = b''
        self.id = 0
        try:
            _check_pin('%s:%d' % (host, port), self.s.getpeercert(binary_form=True))
            self._handshake(host, port)
        except BaseException:
            self.s.close()
            raise

    def _handshake(self, host, port):
        key = base64.b64encode(secrets.token_bytes(16)).decode()
        self.s.sendall(('GET /api/current HTTP/1.1\r\nHost: %s:%d\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                        'Sec-WebSocket-Key: %s\r\nSec-WebSocket-Version: 13\r\n\r\n' % (host, port, key)).encode())
        while b'\r\n\r\n' not in self.buf:
            self._more()
        head, self.buf = self.buf.split(b'\r\n\r\n', 1)
        lines = head.decode('latin-1').split('\r\n')
        want = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        got = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(':') for ln in lines[1:])}
        if ' 101' not in lines[0] or got.get('sec-websocket-accept') != want:
            raise RuntimeError('pas d\'API JSON-RPC a cette adresse (%s)' % lines[0][:80])

    def _more(self):
        left = self.end - time.monotonic()
        if left <= 0 or len(self.buf) > MAX_MSG:
            raise RuntimeError('reponse trop longue ou trop lente')
        self.s.settimeout(left)
        d = self.s.recv(65536)
        if not d:
            raise RuntimeError('connexion fermee par le TrueNAS')
        self.buf += d

    def _take(self, n):
        if n > MAX_MSG:
            raise RuntimeError('reponse trop longue')
        while len(self.buf) < n:
            self._more()
        out, self.buf = self.buf[:n], self.buf[n:]
        return out

    def _send(self, op, data):
        n, mask = len(data), secrets.token_bytes(4)
        head = bytes([0x80 | op]) + (bytes([0x80 | n]) if n < 126 else bytes([0x80 | 126]) + struct.pack('>H', n)
                                     if n < 65536 else bytes([0x80 | 127]) + struct.pack('>Q', n))
        self.s.sendall(head + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _message(self):
        out = b''
        while True:
            a, b = self._take(2)
            n = b & 127
            if n == 126:
                n = struct.unpack('>H', self._take(2))[0]
            elif n == 127:
                n = struct.unpack('>Q', self._take(8))[0]
            data, op = self._take(n), a & 15
            if op == 9:
                self._send(10, data)
            elif op == 8:
                raise RuntimeError('connexion fermee par le TrueNAS')
            elif op in (0, 1, 2):
                out += data
                if len(out) > MAX_MSG:
                    raise RuntimeError('reponse trop longue')
                if a & 0x80:
                    return out

    def call(self, method, params):
        self.id += 1
        self._send(1, json.dumps({'jsonrpc': '2.0', 'id': self.id, 'method': method, 'params': params}).encode())
        while True:
            r = json.loads(self._message())
            if r.get('id') != self.id:          # notification du serveur
                continue
            if r.get('error'):
                e = r['error']
                raise RuntimeError('%s : %s' % (method, ((e.get('data') or {}).get('reason') or e.get('message')
                                                         or 'erreur')[:150]))
            return r.get('result')

    def close(self):
        try:
            self._send(8, b'')
        except OSError:
            pass
        self.s.close()


def pool(p, name):
    """Description du pool (status, scan, expand...) ; leve une exception si elle ne peut pas etre lue."""
    ws = _WS(p['url'])
    try:
        r = ws.call('auth.login_ex', [{'mechanism': 'API_KEY_PLAIN', 'username': p['user'], 'api_key': p['api_key']}])
        if (r or {}).get('response_type') != 'SUCCESS':
            raise RuntimeError('cle API refusee par le TrueNAS (%s)' % (r or {}).get('response_type'))
        rows = ws.call('pool.query', [[['name', '=', name]]])
        if not rows:
            raise RuntimeError('pool %s introuvable, ou cle sans droit de lecture' % name)
        return rows[0]
    finally:
        ws.close()
