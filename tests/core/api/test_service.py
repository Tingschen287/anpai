"""Real loopback tests for the API transport and its injectable business seam."""
import base64
import hashlib
import http.client
import json
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock
from pathlib import Path
from urllib.parse import urlencode

from core.api import APIError, LocalService, MemoryEvents

ROOT = Path(__file__).resolve().parents[3]
API = json.loads((ROOT / 'contracts/openapi.json').read_text())
FIXTURES = json.loads((ROOT / 'contracts/http.fixtures.json').read_text())
EVENTS = json.loads((ROOT / 'contracts/ws.fixtures.json').read_text())['positive']
HANDSHAKES = json.loads((ROOT / 'contracts/handshake.fixtures.json').read_text())


def request(service, method='GET', path='/v1/status', data=None, headers=None, auth=True, drop=()):
    h = {'Idempotency-Key': 'test-key', 'If-Match': '"1"',
         'X-Anpai-Lease': 'lease-1', 'X-Anpai-Fence': '1'}
    if auth:
        h['Authorization'] = 'Bearer ' + service.token
    h.update(headers or {})
    for name in drop:
        h.pop(name, None)
    if data is not None:
        data = json.dumps(data, ensure_ascii=False).encode()
        h['Content-Type'] = 'application/json'
    conn = http.client.HTTPConnection(*service.address, timeout=4)
    try:
        conn.request(method, path, data, h)
        response = conn.getresponse()
        body = response.read()
        return response.status, json.loads(body), response.headers
    finally:
        conn.close()


def read_exact(sock, size):
    data = b''
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise EOFError('unexpected websocket EOF')
        data += part
    return data


def frame(sock):
    head = read_exact(sock, 2)
    if head[1] & 128:
        raise AssertionError('server frames must not be masked')
    size = head[1] & 127
    if size == 126:
        size = struct.unpack('!H', read_exact(sock, 2))[0]
    elif size == 127:
        size = struct.unpack('!Q', read_exact(sock, 8))[0]
    return head[0] & 15, read_exact(sock, size)


def client_frame(sock, opcode, data=b''):
    assert len(data) < 126
    mask = b'\x01\x02\x03\x04'
    sock.sendall(bytes([0x80 | opcode, 0x80 | len(data)]) + mask +
                 bytes(c ^ mask[i % 4] for i, c in enumerate(data)))


def upgrade(service, query, headers=None, auth=True):
    sock = socket.create_connection(service.address, timeout=4)
    sock.settimeout(4)
    h = {'Host': '%s:%s' % service.address, 'Upgrade': 'websocket',
         'Connection': 'Upgrade', 'Sec-WebSocket-Version': '13',
         'Sec-WebSocket-Key': base64.b64encode(b'0123456789abcdef').decode()}
    if auth:
        h['Authorization'] = 'Bearer ' + service.token
    h.update(headers or {})
    head = 'GET /v1/stream?%s HTTP/1.1\r\n' % query
    head += ''.join('%s: %s\r\n' % pair for pair in h.items()) + '\r\n'
    sock.sendall(head.encode('ascii'))
    reply = b''
    while not reply.endswith(b'\r\n\r\n'):
        reply += read_exact(sock, 1)
        if len(reply) > 16384:
            raise AssertionError('oversized HTTP response headers')
    return sock, int(reply.split(b' ', 2)[1]), reply


def event(service, index):
    item = EVENTS[index]
    return service.events.publish(item['type'], item['data'])


class FixtureBackend:
    """Fixture-only fake: it validates the exact samples, not real identities."""
    def __init__(self):
        self.fixtures = {API['paths'][f['path']][f['method']]['operationId']: f
                         for f in FIXTURES}
        self.calls = []

    def handle(self, operation_id, path_params, query, body, headers):
        f = self.fixtures[operation_id]
        self.calls.append((operation_id, path_params))
        if body != f.get('request'):
            return 400, {'error': {'code': 'INVALID_REQUEST', 'message': 'fixture',
                                   'request_id': 'fixture'}}
        op = API['paths'][f['path']][f['method']]
        return int(next(iter(op['responses']))), f['response']


class ServiceCase(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.service = LocalService(self.directory.name, events=MemoryEvents(epoch='fixture')).start()
        self.addCleanup(self.service.close)

    @property
    def origin(self):
        return 'http://%s:%s' % self.service.address

    def test_backend_error_keeps_code_and_readable_message(self):
        class Backend:
            def handle(self, *args):
                raise APIError(409, 'CONFLICT', 'owner 规则 no-worker：别派这个执行者')
        self.service.backend = Backend()
        status, body, _ = request(self.service)
        self.assertEqual(status, 409)
        self.assertEqual(body['error']['code'], 'CONFLICT')
        self.assertEqual(body['error']['message'], 'owner 规则 no-worker：别派这个执行者')

    def test_single_instance_and_token_file(self):
        service = self.service
        self.assertEqual(service.address[0], '127.0.0.1')
        token_files = [p for p in Path(self.directory.name).rglob('*')
                       if p.is_file() and p.read_text().strip() == service.token]
        self.assertEqual(len(token_files), 1)
        token_file = token_files[0]
        self.assertEqual(token_file.stat().st_mode & 0o777, 0o600)
        sentinel = Path(self.directory.name, 'preserve.txt')
        sentinel.write_text('unchanged')
        with self.assertRaises((OSError, RuntimeError)):
            LocalService(self.directory.name).start()
        self.assertEqual(token_file.read_text().strip(), service.token)
        script = ('from core.api import LocalService\n'
                  'import sys\n'
                  'try: LocalService(sys.argv[1]).start()\n'
                  'except (OSError, RuntimeError): sys.exit(0)\n'
                  'sys.exit(1)\n')
        proc = subprocess.run([sys.executable, '-c', script, self.directory.name],
                              cwd=ROOT, capture_output=True, timeout=10)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        service.close()
        replacement = LocalService(self.directory.name).start()
        self.addCleanup(replacement.close)
        self.assertNotEqual(service.token, replacement.token)
        self.assertEqual(sentinel.read_text(), 'unchanged')


    def test_occupied_port_without_fallback_fails_and_releases_lock(self):
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            port = occupied.getsockname()[1]
            with tempfile.TemporaryDirectory() as directory:
                with self.assertRaises(OSError):
                    LocalService(directory, port=port).start()
                self.assertFalse(Path(directory, 'run', 'port').exists())
                replacement = LocalService(directory).start()
                replacement.close()

    def test_fallback_port_writes_and_removes_private_port_file(self):
        with socket.socket() as occupied:
            occupied.bind(('127.0.0.1', 0))
            occupied.listen()
            preferred = occupied.getsockname()[1]
            with tempfile.TemporaryDirectory() as directory:
                service = LocalService(directory, port=preferred, fallback_port=True).start()
                port_file = Path(directory, 'run', 'port')
                try:
                    actual = service.address[1]
                    self.assertNotEqual(actual, preferred)
                    self.assertTrue(1 <= actual <= 65535)
                    self.assertEqual(port_file.read_bytes(), ('%d\n' % actual).encode('ascii'))
                    self.assertEqual(port_file.stat().st_mode & 0o777, 0o600)
                    self.assertEqual(request(service)[0], 200)
                finally:
                    service.close()
                self.assertFalse(port_file.exists())
                self.assertIsNone(service._lock_fd)

    def test_port_unlink_failure_still_releases_service_lock(self):
        with tempfile.TemporaryDirectory() as directory:
            service = LocalService(directory).start()
            port_file = service.data_dir / 'run' / 'port'
            real_unlink = os.unlink

            def deny_port_unlink(path, *args, **kwargs):
                if Path(path) == port_file:
                    raise PermissionError('injected port unlink failure')
                return real_unlink(path, *args, **kwargs)

            with mock.patch('core.api.service.os.unlink', side_effect=deny_port_unlink):
                with self.assertRaises(PermissionError):
                    service.close()
            self.assertIsNone(service._lock_fd)
            self.assertTrue(port_file.exists())
            replacement = LocalService(directory).start()
            replacement.close()

    def test_lock_held_until_inflight_http_handler_finishes(self):
        entered, release, closed = threading.Event(), threading.Event(), threading.Event()
        class Backend:
            def handle(self, *args):
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('handler release timed out')
                return 200, {'service': 'fake'}
        with tempfile.TemporaryDirectory() as directory:
            service = LocalService(directory, backend=Backend()).start()
            def call_handler():
                try:
                    request(service)
                except OSError:
                    pass  # close may disconnect the client while backend finishes
            worker = threading.Thread(target=call_handler)
            worker.start()
            self.assertTrue(entered.wait(3))
            def close_service():
                service.close()
                closed.set()
            closer = threading.Thread(target=close_service)
            closer.start()
            try:
                self.assertFalse(closed.wait(1.2), 'lock released while business handler is running')
                with self.assertRaises((OSError, RuntimeError)):
                    LocalService(directory).start()
            finally:
                release.set()
                worker.join(5)
                closer.join(5)
                service.close()
            self.assertTrue(closed.is_set())
            replacement = LocalService(directory).start()
            replacement.close()

    def test_expired_retention_requires_new_snapshot(self):
        with tempfile.TemporaryDirectory() as directory:
            service = LocalService(directory, events=MemoryEvents(epoch='fixture', max_events=2)).start()
            try:
                for i in range(3):
                    event(service, i)
                self.assertEqual(request(service, path='/v1/stream/events?epoch=fixture&after=0')[0], 410)
                ws, status, _ = upgrade(service, 'epoch=fixture&after=0')
                ws.close()
                self.assertEqual(status, 410)
                code, snapshot, _ = request(service, path='/v1/snapshot')
                self.assertEqual((code, snapshot['high_watermark']), (200, 3))
                ws, status, _ = upgrade(service, 'epoch=fixture&after=3')
                try:
                    self.assertEqual(status, 101)
                    expected = event(service, 3)
                    self.assertEqual(json.loads(frame(ws)[1]), expected)
                finally:
                    ws.close()
            finally:
                service.close()

    def test_http_security_and_bootstrap_cookie(self):
        s = self.service
        self.assertEqual(request(s)[0], 200)
        cases = [({'Authorization': 'Bearer bad'}, True, 401),
                 ({}, False, 401), ({'Host': 'evil.invalid'}, True, 403),
                 ({'Origin': 'http://evil.invalid'}, True, 403)]
        for headers, auth, status in cases:
            with self.subTest(headers=headers, auth=auth):
                self.assertEqual(request(s, headers=headers, auth=auth)[0], status)
        self.assertEqual(request(s, path='/v1/status?token=' + s.token, auth=False)[0], 401)
        self.assertEqual(request(s, headers={'X-Anpai-Session': 'unknown'})[0], 403)
        self.assertEqual(request(s, 'POST', '/v1/auth/browser',
                                 headers={'Origin': self.origin}, drop=('Idempotency-Key',))[0], 400)
        code, body, headers = request(s, 'POST', '/v1/auth/browser',
                                      headers={'Origin': self.origin})
        self.assertEqual((code, body['expires_in']), (200, 300))
        cookie = headers['Set-Cookie']
        self.assertIn('HttpOnly', cookie)
        self.assertIn('SameSite=Strict', cookie)
        self.assertIn('Path=/v1', cookie)
        cookie = cookie.split(';', 1)[0]
        self.assertEqual(request(s, headers={'Cookie': cookie}, auth=False)[0], 401)
        self.assertEqual(request(s, 'POST', '/v1/decisions/d/answer',
                                 {'answer': 'yes', 'proof': cookie}, auth=False)[0], 401)
        self.assertIn(request(s, 'POST', '/v1/decisions/d/answer',
                              {'answer': 'yes', 'proof': cookie},
                              headers={'Cookie': cookie})[0], (403, 501))
        self.assertEqual(request(s, 'POST', '/v1/auth/browser',
                                 headers={'Origin': 'http://evil.invalid'})[0], 403)
        ws, status, _ = upgrade(s, 'epoch=fixture&after=0',
                                {'Cookie': cookie, 'Origin': self.origin}, auth=False)
        self.addCleanup(ws.close)
        self.assertEqual(status, 101)

    def test_websocket_auth_and_handshake_fixtures(self):
        s = self.service
        for i in range(10):
            event(s, i)
        for values in HANDSHAKES['positive']:
            ws, status, head = upgrade(s, urlencode(values))
            ws.close()
            self.assertEqual(status, 101)
            accept = base64.b64encode(hashlib.sha1(
                b'MDEyMzQ1Njc4OWFiY2RlZg==258EAFA5-E914-47DA-95CA-C5AB0DC85B11').digest())
            self.assertIn(b'Sec-WebSocket-Accept: ' + accept, head)
        for values in HANDSHAKES['negative']:
            # HTTP query values are strings; JSON string "1" must be sent quoted.
            query = urlencode({k: json.dumps(v) if k == 'after' and isinstance(v, str) else v
                               for k, v in values.items()})
            ws, status, _ = upgrade(s, query)
            ws.close()
            self.assertEqual(status, 400, values)
        for headers, auth, expected in [({}, False, 401),
                                        ({'Authorization': 'Bearer wrong'}, True, 401),
                                        ({'Host': 'evil.invalid'}, True, 403),
                                        ({'Origin': 'http://evil.invalid'}, True, 403)]:
            ws, status, _ = upgrade(s, 'epoch=fixture&after=0', headers, auth)
            ws.close()
            self.assertEqual(status, expected)
        ws, status, _ = upgrade(s, 'epoch=fixture&after=0&token=' + s.token, auth=False)
        ws.close()
        self.assertEqual(status, 401)
        for query, expected in [('epoch=old&after=0', 410), ('epoch=fixture&after=99', 400)]:
            ws, status, _ = upgrade(s, query)
            ws.close()
            self.assertEqual(status, expected)

    def test_ws_frames_ping_close_and_mask_validation(self):
        s = self.service
        ws, status, _ = upgrade(s, 'epoch=fixture&after=0')
        self.addCleanup(ws.close)
        self.assertEqual(status, 101)
        client_frame(ws, 9, b'hello')
        self.assertEqual(frame(ws), (10, b'hello'))
        client_frame(ws, 8, struct.pack('!H', 1000))
        opcode, payload = frame(ws)
        self.assertEqual((opcode, payload[:2]), (8, struct.pack('!H', 1000)))
        ws2, status, _ = upgrade(s, 'epoch=fixture&after=0')
        self.addCleanup(ws2.close)
        self.assertEqual(status, 101)
        ws2.sendall(b'\x81\x00')  # client frames are required to be masked
        opcode, payload = frame(ws2)
        self.assertEqual((opcode, payload[:2]), (8, struct.pack('!H', 1002)))


    def test_cookie_expiration_closes_active_websocket(self):
        with tempfile.TemporaryDirectory() as directory:
            service = LocalService(directory, events=MemoryEvents(epoch='fixture'), cookie_ttl=1).start()
            self.addCleanup(service.close)
            origin = 'http://%s:%s' % service.address
            code, _, headers = request(service, 'POST', '/v1/auth/browser', headers={'Origin': origin})
            self.assertEqual(code, 200)
            cookie = headers['Set-Cookie'].split(';', 1)[0]
            ws, status, _ = upgrade(service, 'epoch=fixture&after=0',
                                    {'Origin': origin, 'Cookie': cookie}, auth=False)
            self.addCleanup(ws.close)
            self.assertEqual(status, 101)
            opcode, payload = frame(ws)
            self.assertEqual((opcode, payload[:2]), (8, struct.pack('!H', 4401)))
            ws2, status, _ = upgrade(service, 'epoch=fixture&after=0',
                                     {'Origin': origin, 'Cookie': cookie}, auth=False)
            ws2.close()
            self.assertEqual(status, 401)
            service.close()

    def test_snapshot_includes_same_commit_as_watermark(self):
        task = EVENTS[0]
        objects = {'bots': [], 'sessions': [], 'tasks': [task['data']], 'decisions': []}
        self.service.events.publish(task['type'], task['data'], objects=objects)
        code, snapshot, _ = request(self.service, path='/v1/snapshot')
        self.assertEqual((code, snapshot['high_watermark']), (200, 1))
        self.assertEqual(snapshot['objects'], objects)
        ws, status, _ = upgrade(self.service, 'epoch=fixture&after=1')
        self.addCleanup(ws.close)
        self.assertEqual(status, 101)
        next_event = event(self.service, 1)
        self.assertEqual(json.loads(frame(ws)[1]), next_event)

    def test_snapshot_disconnect_pages_and_catchup_live_seam(self):
        s = self.service
        code, snapshot, _ = request(s, path='/v1/snapshot')
        self.assertEqual(code, 200)
        self.assertEqual((snapshot['epoch'], snapshot['high_watermark']), ('fixture', 0))
        ws, status, _ = upgrade(s, urlencode({'epoch': snapshot['epoch'], 'after': snapshot['high_watermark']}))
        self.assertEqual(status, 101)
        received = []
        def apply(item):
            if not received or item['seq'] > received[-1]['seq']:
                self.assertEqual(item['seq'], len(received) + 1)
                received.append(item)
        for i in range(2):
            expected = event(s, i)
            opcode, payload = frame(ws)
            self.assertEqual(opcode, 1)
            self.assertEqual(json.loads(payload), expected)
            if i == 0:
                apply(expected)
                apply(expected)  # duplicate delivery is ignored; event 2 is dropped
        ws.close()
        for i in range(2, 6):
            event(s, i)
        after = received[-1]['seq']
        while True:
            code, page, _ = request(s, path='/v1/stream/events?' +
                                    urlencode({'epoch': 'fixture', 'after': after, 'limit': 2}))
            self.assertEqual(code, 200)
            for item in page['items']:
                apply(item)
            if page['next_after'] is None:
                break
            after = page['next_after']
        after = received[-1]['seq']
        event(s, 6)  # committed between the last page and the new subscription
        ws, status, _ = upgrade(s, urlencode({'epoch': 'fixture', 'after': after}))
        self.addCleanup(ws.close)
        self.assertEqual(status, 101)
        opcode, payload = frame(ws)
        self.assertEqual(opcode, 1)
        apply(json.loads(payload))
        event(s, 7)
        apply(json.loads(frame(ws)[1]))
        self.assertEqual([e['seq'] for e in received], list(range(1, 9)))
        self.assertEqual([e['type'] for e in received], [e['type'] for e in EVENTS[:8]])
        self.assertEqual(request(s, path='/v1/stream/events?epoch=old&after=0')[0], 410)
        self.assertEqual(request(s, path='/v1/stream/events?after=99')[0], 400)
        self.assertEqual(request(s, path='/v1/stream/events?limit=0')[0], 400)
        code, current, _ = request(s, path='/v1/snapshot')
        self.assertEqual((code, current['epoch'], current['high_watermark']), (200, 'fixture', 8))


class FixtureRoutes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.directory = tempfile.TemporaryDirectory()
        cls.backend = FixtureBackend()
        cls.service = LocalService(cls.directory.name, backend=cls.backend,
                                   events=MemoryEvents(epoch='fixture')).start()

    @classmethod
    def tearDownClass(cls):
        cls.service.close()
        cls.directory.cleanup()

    def check_fixture(self, f):
        path = re.sub(r'\{([^}]+)\}', lambda m: 'a' * 64 if m[1] == 'sha256' else 'fixture', f['path'])
        headers = {'Origin': 'http://%s:%s' % self.service.address} if path == '/v1/auth/browser' else {}
        if path in ('/v1/stream/events', '/v1/snapshot'):
            self.service.events = MemoryEvents(epoch='fixture')
            indexes = [1] if path.endswith('/events') else range(10)
            for i in indexes:
                event(self.service, i)
        request_path = path + ('?' + urlencode(f['query']) if f.get('query') else '')
        status, body, _ = request(self.service, f['method'].upper(), request_path, f.get('request'), headers)
        op = API['paths'][f['path']][f['method']]
        self.assertEqual(status, int(next(iter(op['responses']))), f['path'])
        self.assertEqual(body, f['response'])
        if path == '/v1/stream/events':
            status, body, _ = request(self.service, path=path + '?bot=fixture')
            self.assertEqual((status, body), (200, f['response']))
        if path not in {'/v1/snapshot', '/v1/stream/events', '/v1/auth/browser'}:
            self.assertEqual(self.backend.calls[-1][0], op['operationId'])
        if f.get('negative_request') is not None:
            status, _, _ = request(self.service, f['method'].upper(), request_path, f['negative_request'], headers)
            self.assertEqual(status, 400, f['path'])


for index, fixture in enumerate(FIXTURES):
    def test(self, fixture=fixture):
        self.check_fixture(fixture)
    setattr(FixtureRoutes, 'test_route_%02d_%s' % (index, fixture['method']), test)


if __name__ == '__main__':
    unittest.main()
