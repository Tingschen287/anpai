"""Standard-library HTTP/WS, contract checks and read-only acceptance helpers."""
import base64
from contextlib import contextmanager
import functools
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import socket
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from urllib.parse import urlsplit
import uuid

from driver import configure, REAL_POINTS

ROOT = Path(__file__).resolve().parents[3]
API = json.loads((ROOT / 'contracts/openapi.json').read_text())
WS_SCHEMA = json.loads((ROOT / 'contracts/ws.schema.json').read_text())
REAL = os.getenv('ANPAI_M1_REAL_CLAUDE') == '1'
MOCK = os.getenv('ANPAI_M1_MOCK') == '1'
_call_tmp = tempfile.TemporaryDirectory(prefix='m1-call-budget-')


def uid():
    return uuid.uuid4().hex


def check(schema, value, root=API):
    """Validate the JSON Schema vocabulary used by the M1 response schemas."""
    if '$ref' in schema:
        target = root
        for part in schema['$ref'].removeprefix('#/').split('/'):
            target = target[part]
        check(target, value, root)
    def matches(s):
        try:
            check(s, value, root)
            return True
        except AssertionError:
            return False
    for s in schema.get('allOf', []):
        check(s, value, root)
    for key in ('anyOf', 'oneOf'):
        if key in schema:
            count = sum(matches(s) for s in schema[key])
            assert (count == 1 if key == 'oneOf' else count > 0), key
    if 'not' in schema:
        assert not matches(schema['not']), 'not'
    if 'if' in schema:
        check(schema.get('then' if matches(schema['if']) else 'else', {}), value, root)
    if 'const' in schema:
        assert value == schema['const'], 'const'
    if 'enum' in schema:
        assert value in schema['enum'], 'enum'
    kinds = {'null': value is None, 'object': isinstance(value, dict),
             'array': isinstance(value, list), 'string': isinstance(value, str),
             'boolean': type(value) is bool, 'integer': type(value) is int,
             'number': type(value) in (int, float)}
    if 'type' in schema:
        types = schema['type'] if isinstance(schema['type'], list) else [schema['type']]
        assert any(kinds[t] for t in types), 'type'
    if isinstance(value, dict):
        assert set(schema.get('required', [])) <= value.keys(), 'required'
        props = schema.get('properties', {})
        if schema.get('additionalProperties') is False:
            assert value.keys() <= props.keys(), 'additionalProperties'
        for k, v in value.items():
            check(props.get(k, {}), v, root)
    if isinstance(value, list):
        assert len(value) >= schema.get('minItems', 0), 'minItems'
        if schema.get('uniqueItems'):
            assert len({json.dumps(x, sort_keys=True) for x in value}) == len(value)
        for v in value:
            check(schema.get('items', {}), v, root)
    if isinstance(value, str):
        assert len(value) >= schema.get('minLength', 0), 'minLength'
        assert len(value) <= schema.get('maxLength', float('inf')), 'maxLength'
        assert re.search(schema.get('pattern', ''), value), 'pattern'
        if schema.get('format') == 'date-time':
            from datetime import datetime
            datetime.fromisoformat(value.replace('Z', '+00:00'))
    if type(value) in (int, float):
        assert value >= schema.get('minimum', -float('inf')), 'minimum'
        assert value <= schema.get('maximum', float('inf')), 'maximum'


def acceptance(fn):
    @functools.wraps(fn)
    def wrapped(self):
        try:
            fn(self)
        except (unittest.SkipTest, AssertionError):
            raise
        except Exception as exc:
            self.fail(f'{self.stage}: {type(exc).__name__}（入口缺失或响应无效；不回显正文/凭据）')
    return wrapped


class Stream:
    """RFC6455 client: real upgrade, masked client frames, ping and fragments."""
    def __init__(self, case, snapshot, headers=None, expected=101, query=''):
        self.case = case
        u = urlsplit(case.base)
        self.sock = socket.create_connection((u.hostname, u.port or 80), case.timeout)
        case.addCleanup(self.sock.close)
        key = base64.b64encode(os.urandom(16)).decode()
        h = {'Host': u.netloc, 'Upgrade': 'websocket', 'Connection': 'Upgrade',
             'Sec-WebSocket-Key': key, 'Sec-WebSocket-Version': '13',
             'Authorization': 'Bearer ' + case.token}
        h.update(headers or {})
        path = f'/v1/stream?epoch={snapshot["epoch"]}&after={snapshot["high_watermark"]}' + query
        request = f'GET {path} HTTP/1.1\r\n' + ''.join(f'{k}: {v}\r\n' for k, v in h.items() if v is not None) + '\r\n'
        self.sock.sendall(request.encode('ascii'))
        self.buf = b''
        while b'\r\n\r\n' not in self.buf:
            self.buf += self.exact(1, buffered=False)
            assert len(self.buf) < 65536, 'WS headers too large'
        head, self.buf = self.buf.split(b'\r\n\r\n', 1)
        lines = head.decode('ascii').split('\r\n')
        status = int(lines[0].split()[1])
        assert status in ((expected,) if isinstance(expected, int) else expected), f'WS upgrade HTTP {status}, expected {expected}'
        if status == 101:
            response = {k.lower(): v for k, v in (line.split(':', 1) for line in lines[1:])}
            accept = base64.b64encode(hashlib.sha1((key + '258EAFA5-E914-47DA-95CA-C5AB0DC85B11').encode()).digest()).decode()
            assert response['sec-websocket-accept'].strip() == accept, 'WS accept'
            assert response['upgrade'].strip() == 'websocket', 'WS upgrade'

    def exact(self, n, buffered=True):
        data = self.buf[:n] if buffered else b''
        if buffered:
            self.buf = self.buf[len(data):]
        while len(data) < n:
            part = self.sock.recv(n-len(data))
            assert part, 'WS connection closed before expected event'
            data += part
        return data

    def send(self, opcode, body):
        mask = os.urandom(4)
        assert len(body) < 126
        self.sock.sendall(bytes([128 | opcode, 128 | len(body)]) + mask + bytes(b ^ mask[i % 4] for i, b in enumerate(body)))

    def event(self):
        text = b''
        while True:
            a, b = self.exact(2)
            assert not b & 128, 'server frames must not be masked'
            n = b & 127
            n = struct.unpack('!H' if n == 126 else '!Q', self.exact(2 if n == 126 else 8))[0] if n >= 126 else n
            assert n <= 2**21, 'WS frame too large'
            body = self.exact(n)
            opcode = a & 15
            if opcode == 9:
                self.send(10, body)
                continue
            if opcode == 10:
                continue
            assert opcode in (0, 1), 'WS closed or non-text event'
            text += body
            assert len(text) <= 2**21, 'WS message too large'
            if a & 128:
                value = json.loads(text.decode('utf-8'))
                check(WS_SCHEMA, value, WS_SCHEMA)
                return value

    def until(self, kind, predicate=lambda e: True):
        self.case.stage = 'WS 等待 ' + kind
        deadline = time.monotonic() + self.case.timeout
        events = []
        while time.monotonic() < deadline:
            e = self.event()
            events.append(e)
            if e['type'] == kind and predicate(e):
                return events
        raise AssertionError('WS expected event not received')


class Case(unittest.TestCase):
    @contextmanager
    def subTest(self, msg=None, **params):
        with super().subTest(msg, **params):
            try:
                yield
            except (unittest.SkipTest, AssertionError):
                raise
            except Exception as exc:
                self.fail(f'{self.stage}: {type(exc).__name__}（测试入口或配置缺失）')

    def setUp(self):
        self.stage = '测试配置'
        self.real_case = REAL and self._testMethodName.split('_')[1] in REAL_POINTS
        try:
            self.cfg = json.loads(Path(os.environ['ANPAI_M1_CONFIG']).read_text()) if os.getenv('ANPAI_M1_CONFIG') else {}
            if not self.cfg and not MOCK:
                tmp = tempfile.TemporaryDirectory(prefix='m1-', dir='/private/tmp' if sys.platform == 'darwin' else None)
                self.addCleanup(tmp.cleanup)
                self.cfg = configure(Path(tmp.name), self._testMethodName.split('_')[1],
                                     os.getenv('ANPAI_M1_CALLS', str(Path(_call_tmp.name) / 'calls.jsonl')))
                self.addCleanup(lambda: self.control('cleanup'))
                self.timeout = self.cfg['timeout']
                self.control('launch_service')
            self.timeout = float(self.cfg.get('timeout', 1 if MOCK else 60))
            self.base = self.cfg.get('base_url', 'http://127.0.0.1:18761')
            self.token = Path(self.cfg['token_file']).read_text().strip() if self.cfg.get('token_file') else 'fixture-only'
            if MOCK:
                probe = socket.socket()
                probe.bind(('127.0.0.1', 0))
                port = probe.getsockname()[1]
                probe.close()
                self.base = f'http://127.0.0.1:{port}'
                log = tempfile.TemporaryFile()
                self.addCleanup(log.close)
                proc = subprocess.Popen([sys.executable, '-B', '-m', 'contracts.mock_service', '--port', str(port)], cwd=ROOT, stdout=log, stderr=log)
                def stop():
                    if proc.poll() is None:
                        proc.terminate()
                    try:
                        proc.wait(timeout=3)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait()
                self.addCleanup(stop)
                for _ in range(100):
                    if proc.poll() is not None:
                        self.fail('假服务启动失败：确认 mock 的 jsonschema 依赖已在 PYTHONPATH')
                    try:
                        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=.1)
                        conn.connect()
                        conn.close()
                        break
                    except OSError:
                        time.sleep(.03)
                else:
                    self.fail('假服务启动超时')
        except AssertionError:
            raise
        except Exception as exc:
            self.fail(f'测试配置不可用: {type(exc).__name__}')

    def http(self, method, path, data=None, expected=200, headers=None, key=None):
        self.stage = method + ' ' + path.split('?')[0]
        u = urlsplit(self.base)
        assert u.scheme == 'http', '本机契约使用 HTTP；隧道须在本机提供 HTTP 端口'
        conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=self.timeout)
        h = {'Authorization': 'Bearer ' + self.token}
        if method != 'GET':
            h.update({'Idempotency-Key': key or uid(), 'Content-Type': 'application/json'})
        h.update(headers or {})
        try:
            conn.request(method, path, None if data is None else json.dumps(data, ensure_ascii=False).encode(), h)
            response = conn.getresponse()
            status = response.status
            self.response_headers = dict((k.lower(), v) for k, v in response.getheaders())
            raw = response.read(2**22)
            value = json.loads(raw)
        finally:
            conn.close()
        allowed = (expected,) if isinstance(expected, int) else expected
        assert status in allowed, f'{self.stage}: HTTP {status}, expected {allowed}'
        bare = path.split('?')[0]
        for template, ops in API['paths'].items():
            pattern = re.sub(r'\{[^}]+\}', '[^/]+', template)
            if re.fullmatch(pattern, bare) and method.lower() in ops:
                content = ops[method.lower()]['responses'].get(str(status), {}).get('content', {})
                schema = content.get('application/json', {}).get('schema')
                if schema:
                    check(schema, value)
                break
        if status >= 400:
            assert set(value) == {'error'} and {'code', 'message', 'request_id'} <= value['error'].keys(), 'JSON error contract'
        return value

    def control(self, operation, **values):
        self.stage = '测试配置控制: ' + operation
        assert self.cfg.get('isolated') is True, '只允许在 isolated=true 的测试配置中控制生命周期/故障/签名 UI'
        command = self.cfg.get('control_argv')
        assert command, '缺少 control_argv：产品测试适配器尚未提供'
        p = subprocess.run(command, input=json.dumps({'operation': operation, **values}), text=True, capture_output=True, timeout=self.timeout)
        value = json.loads(p.stdout)
        if p.returncode and value.get('error', '').startswith('待 owner 试用:'):
            self.skipTest(value['error'])
        assert p.returncode == 0, f'{operation}: ' + value.get('error', f'控制命令退出 {p.returncode}')
        if operation in ('launch_app', 'launch_service', 'restart_service') and self.cfg.get('token_file'):
            self.token = Path(self.cfg['token_file']).read_text().strip()
        if operation == 'fault' and values.get('scenario') != 'clear':
            self.addCleanup(lambda: self.control('fault', scenario='clear'))
        return value

    def cli(self, verb, body=None, key=None, success=True):
        self.stage = 'anpai ' + verb
        argv = self.cfg.get(verb + '_argv', ['anpai', verb])
        env = dict(os.environ, **self.cfg.get('cli_env', {}))
        env.update(ANPAI_BASE_URL=self.base, ANPAI_IDEMPOTENCY_KEY=key or uid())
        p = subprocess.run(argv, input=json.dumps(body) if body else None, text=True, capture_output=True, env=env, timeout=self.timeout)
        assert (p.returncode == 0) == success, f'anpai {verb}: 退出码 {p.returncode}'
        value = json.loads(p.stdout)
        if not success:
            assert 'error' in value and 'id' not in value, '失败必须返回 JSON 错误，不能伪造成功 ID'
        return value

    def sql(self, query):
        self.stage = 'sqlite3 -readonly'
        db = self.cfg.get('db')
        assert db and Path(db).is_file(), '缺少实际服务数据库；禁止自行建库补洞'
        assert query.lstrip().upper().startswith(('SELECT ', 'PRAGMA INTEGRITY_CHECK', 'PRAGMA FOREIGN_KEY_CHECK'))
        p = subprocess.run(['sqlite3', '-readonly', '-json', db, query], text=True, capture_output=True, timeout=self.timeout)
        assert p.returncode == 0, '只读 SQL 核对失败'
        return json.loads(p.stdout or '[]')

    def bot(self):
        data = {'name': 'm1-' + uid(), 'avatar': 'M1', 'type': 'acceptance', 'mode': 'resident',
                'executors': [({'cli': 'claude-code', 'model': 'sonnet', 'effort': 'low'} if self.real_case else
                               self.cfg.get('test_executor', {'cli': 'fake', 'model': 'fixture', 'effort': 'low'}))],
                'studio': self.cfg.get('studio', 'm1'), 'brief': self.cfg.get('brief', 'm1/brief.md'),
                'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
        return self.http('POST', '/v1/bots', data, 201), data

    def session(self, fake=False):
        previous = self.real_case
        if fake:
            self.real_case = False
        bot, _ = self.bot()
        self.real_case = previous
        return self.http('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': self.cfg.get('studio', 'm1')}, 201)

    def lease(self, s, holder='window'):
        return self.http('POST', f'/v1/sessions/{s["id"]}/lease/acquire', {'holder': holder}, 201)

    def fence(self, lease):
        return {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}

    def content(self, text):
        return self.http('POST', '/v1/content', {'text': text, 'media_type': 'text/plain'}, 201)

    def send(self, s, lease, text, key=None):
        data = {'mid': uid(), 'thread': s['id'], 'to': s['bot_id'], 'kind': 'question', 'body_ref': self.content(text)}
        return self.http('POST', f'/v1/sessions/{s["id"]}/messages', data, 201, self.fence(lease), key)

    def history(self, s):
        items, after = [], 0
        for _ in range(500):
            page = self.http('GET', f'/v1/sessions/{s["id"]}/messages?after={after}&limit=50')
            items += page['items']
            if page['next_after'] is None:
                return items
            assert page['next_after'] > after, 'history cursor must advance'
            after = page['next_after']
        self.fail('history pagination did not terminate')

    def text(self, s):
        return ''.join(self.http('GET', '/v1/content/' + x['message']['body_ref']['sha256'])['text'] for x in self.history(s))

    def decision(self, context=None):
        return self.http('POST', '/v1/decisions', {'context': context or 'm1-' + uid(), 'options': ['yes', 'no'], 'recommend': 'yes'}, 201)

    def reply(self, s, receipt):
        history = self.history(s)
        incoming = next(m for m in history if m['message']['mid'] == receipt['message']['mid'])
        return ''.join(self.http('GET', '/v1/content/' + m['message']['body_ref']['sha256'])['text']
                       for m in history if m['seq'] > incoming['seq'] and m['message']['from'] != incoming['message']['from'])

    def decisions(self):
        return self.http('GET', '/v1/decisions')['items']

    def find_decision(self, marker):
        return self.wait(lambda: next((d for d in self.decisions() if marker in d['context']), None))

    def wait(self, fn):
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            value = fn()
            if value:
                return value
            time.sleep(.1)
        self.fail(self.stage + ': 等待状态超时')

    def turn(self, s, receipt):
        return self.http('GET', f'/v1/sessions/{s["id"]}/turns/{receipt["turn"]["id"]}')

    def done(self, s, receipt):
        return self.wait(lambda: (t if (t := self.turn(s, receipt))['state'] not in ('running', 'cancel_pending') else None))

    def stream(self, snapshot=None, **kwargs):
        self.stage = '真实 WS /v1/stream'
        return Stream(self, snapshot or self.http('GET', '/v1/snapshot'), **kwargs)

    def answer(self, d, key=None, lose_response=False):
        proof = self.control('proof', decision_id=d['id'], answer=d['options'][0])['proof']
        body = {'answer': d['options'][0], 'proof': proof}
        if lose_response:
            u = urlsplit(self.base)
            conn = http.client.HTTPConnection(u.hostname, u.port or 80, timeout=self.timeout)
            try:
                conn.request('POST', f'/v1/decisions/{d["id"]}/answer', json.dumps(body),
                             {'Authorization': 'Bearer ' + self.token, 'Idempotency-Key': key, 'Content-Type': 'application/json'})
            finally:
                conn.close()  # Deliberately never read the answer response.
            saved = self.wait(lambda: next((x for x in self.decisions() if x['id'] == d['id'] and x['state'] == 'answered'), None))
            return saved, body
        return self.http('POST', f'/v1/decisions/{d["id"]}/answer', body, 201, key=key), body

    def observe(self, s):
        return self.control('observe', session_id=s['id'])

    def no_replay(self, s, before):
        for _ in range(2):
            self.control('wait_recovery_cycle')
            after = self.observe(s)
            for k in ('connector_starts', 'deliveries'):
                self.assertEqual(after[k], before[k], k + ': 禁止自动重派/重送')
        self.assertEqual(next(x for x in self.http('GET', '/v1/sessions')['items'] if x['id'] == s['id'])['state'], 'unknown')

    def running_fake(self, text='M1_WAIT'):
        s = self.session(fake=True)
        lease, ws = self.lease(s), self.stream()
        receipt = self.send(s, lease, text)
        ws.until('session.output', lambda e: e['data']['turn_id'] == receipt['turn']['id'])
        return s, lease, receipt, ws

    def inject(self, s, **payload):
        self.control('fault', scenario='inject', session_id=s['id'], **payload)

    def identity(self, s):
        return self.wait(lambda: self.control('session_identity', session_id=s['id']))['anpai_session']
