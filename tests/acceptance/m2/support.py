"""HTTP/WS helpers for the M2 acceptance suite. No App window, no ledger writes."""
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
import uuid

HERE = Path(__file__).resolve().parent
M1 = HERE.parent / 'm1'
ROOT = HERE.parents[2]
REAL = {
    'acp': os.getenv('ANPAI_M2_REAL_ACP') == '1',
    'codex': os.getenv('ANPAI_M2_REAL_CODEX') == '1',
    'grok': os.getenv('ANPAI_M2_REAL_GROK') == '1',
}
DAYS = ('2026-11-03', '2026-11-04', '2026-11-09', '2026-11-10', '2026-11-12', '2026-11-13')

sys.path.insert(0, str(M1))
_saved_driver = sys.modules.get('driver')
sys.modules.pop('driver', None)
try:
    _spec = importlib.util.spec_from_file_location('anpai_m1_support', M1 / 'support.py')
    m1s = importlib.util.module_from_spec(_spec)
    sys.modules['anpai_m1_support'] = m1s
    _spec.loader.exec_module(m1s)
finally:
    if _saved_driver is None:
        sys.modules.pop('driver', None)
    else:
        sys.modules['driver'] = _saved_driver
    sys.path.remove(str(M1))

import driver

check, Stream = m1s.check, m1s.Stream
API = m1s.API


def uid():
    return uuid.uuid4().hex


def run_cmd(argv, **kwargs):
    """ps and lsof always see LC_ALL=C. Other commands keep the caller's env."""
    env = kwargs.pop('env', None)
    if argv and os.path.basename(str(argv[0])) in ('ps', 'lsof'):
        env = {**(os.environ if env is None else env), 'LC_ALL': 'C'}
        kwargs['env'] = env
    elif env is not None:
        kwargs['env'] = env
    return subprocess.run(argv, **kwargs)


class Case(unittest.TestCase):
    def setUp(self):
        self.point = self._testMethodName.split('_')[1]
        self.stage = '测试配置'
        if self.point in ('19', '20'):
            self.skipTest('待 owner 试用: 见 tests/acceptance/m2/OWNER-TRIAL.md；后台禁止打开 App 窗口')
        if self.point == '18' and not any(REAL.values()):
            self.skipTest('SKIP: 真 ACP/Codex/Grok 默认关闭（ANPAI_M2_REAL_ACP / ANPAI_M2_REAL_CODEX / ANPAI_M2_REAL_GROK）')
        try:
            tmp = tempfile.TemporaryDirectory(prefix='m2-', dir='/private/tmp' if sys.platform == 'darwin' else None)
            self.addCleanup(tmp.cleanup)
            self.cfg = driver.configure(tmp.name, self.point)
            self.root = Path(self.cfg['fixture_root'])
            self.timeout = 60
            self.addCleanup(lambda: self.control('cleanup'))
            self.control('launch_service')
            self.base = self.cfg['base_url']
            self.token = Path(self.cfg['token_file']).read_text(encoding='utf-8').strip()
        except unittest.SkipTest:
            raise
        except Exception as exc:
            self.fail(f'测试配置不可用: {type(exc).__name__}: {exc}'[:400])

    def http(self, method, path, data=None, expected=200, headers=None, key=None):
        status, value = self.raw(method, path, data, headers, key)
        allowed = (expected,) if isinstance(expected, int) else tuple(expected)
        code = value.get('error', {}).get('code') if isinstance(value, dict) else None
        bare = path.split('?')[0]
        if status not in allowed:
            if status == 501 or code == 'NOT_IMPLEMENTED' or (status == 404 and not self.route_known(method, bare)):
                self.fail(f'未实现入口: {method} {bare}（HTTP {status} {code or "NOT_IMPLEMENTED"}）')
            self.fail(f'{method} {bare}: HTTP {status} {code or ""}，期望 {allowed}')
        return value

    def route_known(self, method, path):
        import re
        bare = path.split('?')[0]
        for template, ops in API['paths'].items():
            pattern = re.sub(r'\{[^}]+\}', '[^/]+', template)
            if re.fullmatch(pattern, bare) and method.lower() in ops:
                return True
        return False

    def raw(self, method, path, data=None, headers=None, key=None):
        self.stage = method + ' ' + path.split('?')[0]
        import http.client
        from urllib.parse import urlsplit
        u = urlsplit(self.base)
        conn = http.client.HTTPConnection(u.hostname, u.port, timeout=self.timeout)
        h = {'Authorization': 'Bearer ' + self.token}
        if method != 'GET':
            h.update({'Idempotency-Key': key or uid(), 'Content-Type': 'application/json'})
        h.update(headers or {})
        try:
            conn.request(method, path, None if data is None else json.dumps(data, ensure_ascii=False).encode(), h)
            response = conn.getresponse()
            status, raw = response.status, response.read(2**22)
            self.response_headers = {k.lower(): v for k, v in response.getheaders()}
        finally:
            conn.close()
        try:
            value = json.loads(raw)
        except json.JSONDecodeError:
            self.fail(f'{self.stage}: 响应不是 JSON（HTTP {status}）')
        bare = path.split('?')[0]
        for template, ops in API['paths'].items():
            import re
            pattern = re.sub(r'\{[^}]+\}', '[^/]+', template)
            if re.fullmatch(pattern, bare) and method.lower() in ops:
                schema = ops[method.lower()]['responses'].get(str(status), {}).get('content', {}).get('application/json', {}).get('schema')
                if schema:
                    check(schema, value)
                break
        if status >= 400:
            self.assertEqual(set(value), {'error'})
            self.assertTrue({'code', 'message', 'request_id'} <= value['error'].keys())
        return status, value

    def control(self, operation, **values):
        self.stage = '测试配置控制: ' + operation
        proc = run_cmd(self.cfg['control_argv'], input=json.dumps({'operation': operation, **values}),
                       text=True, capture_output=True, timeout=self.timeout)
        try:
            value = json.loads(proc.stdout or '{}')
        except json.JSONDecodeError:
            self.fail(f'{operation}: 控制命令没有 JSON 输出')
        if not isinstance(value, dict):
            if proc.returncode:
                self.fail(f'{operation}: 控制命令退出 {proc.returncode}')
            return value
        err = str(value.get('error', ''))
        if proc.returncode and err.startswith('待 owner 试用:'):
            self.skipTest(err)
        if proc.returncode:
            if 'unknown scenario' in err:
                self.fail(f'未实现入口: 测试故障 {values.get("scenario", operation)}（E1 不认识该场景）')
            self.fail(f'{operation}: {err[:300]}')
        if operation in ('launch_service', 'launch_app', 'restart_service'):
            self.token = Path(self.cfg['token_file']).read_text(encoding='utf-8').strip()
        if operation == 'fault' and values.get('scenario') not in (None, 'clear'):
            self.addCleanup(lambda: self.control('fault', scenario='clear'))
        return value

    def sql(self, query):
        self.stage = 'sqlite3 -readonly'
        self.assertTrue(query.lstrip().upper().startswith(('SELECT ', 'PRAGMA INTEGRITY_CHECK', 'PRAGMA FOREIGN_KEY_CHECK')))
        proc = run_cmd(['sqlite3', '-readonly', '-json', self.cfg['db'], query], text=True, capture_output=True, timeout=self.timeout)
        self.assertEqual(proc.returncode, 0, proc.stderr[-200:])
        return json.loads(proc.stdout or '[]')

    def wait(self, fn, what):
        deadline = time.monotonic() + self.timeout
        while time.monotonic() < deadline:
            value = fn()
            if value:
                return value
            time.sleep(0.05)
        self.fail('等待超时: ' + what)

    def bot(self, role, executors=None, studio='m2/a'):
        body = {'name': role + '-' + uid()[:8], 'avatar': role[:2].upper(), 'type': role,
                'mode': 'resident', 'executors': executors or [{'cli': 'fake', 'model': 'fixture', 'effort': 'low'}],
                'studio': studio, 'brief': 'm2/brief.md', 'listen': {'version': 1, 'rules': []}, 'trust': 'owner'}
        return self.http('POST', '/v1/bots', body, 201), body

    def session(self, bot, workdir):
        return self.http('POST', '/v1/sessions', {'bot_id': bot['id'], 'workdir': workdir}, 201)

    def lease(self, session, holder='window'):
        return self.http('POST', f'/v1/sessions/{session["id"]}/lease/acquire', {'holder': holder}, 201)

    def fence(self, lease):
        return {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}

    def content(self, text):
        return self.http('POST', '/v1/content', {'text': text, 'media_type': 'text/plain'}, 201)

    def send(self, session, lease, text, kind='question', key=None):
        data = {'mid': uid(), 'thread': session['id'], 'to': session['bot_id'], 'kind': kind,
                'body_ref': self.content(text)}
        return self.http('POST', f'/v1/sessions/{session["id"]}/messages', data, 201, self.fence(lease), key), data

    def idle(self, session):
        lease = self.lease(session)
        receipt, _ = self.send(session, lease, 'M2_IDLE')
        self.wait(lambda: (t if (t := self.turn(session, receipt))['state'] not in ('running', 'cancel_pending') else None),
                  'M2_IDLE 完成')
        return self.control('session_identity', session_id=session['id'])['anpai_session'], lease

    def turn(self, session, receipt):
        return self.http('GET', f'/v1/sessions/{session["id"]}/turns/{receipt["turn"]["id"]}')

    def task_body(self, owner, change=True):
        return {'title': 'm2-' + uid()[:8], 'owner_bot': owner['id'], 'change': change, 'line_id': None, 'graph_ref': None}

    def task(self, owner, change=True):
        return self.http('POST', '/v1/tasks', self.task_body(owner, change), 201)

    def run_body(self, task, executor, session):
        spec = executor['executors'][0]
        return {'task_id': task['id'], 'executor': executor['id'], 'model': spec['model'], 'effort': spec['effort'],
                'session_id': session['id'], 'bot_version': executor['version'], 'task_revision': task['revision']}

    def dispatch_run(self, task, executor, session):
        return self.http('POST', '/v1/runs', self.run_body(task, executor, session), 201)

    def wait_run(self, run):
        return self.wait(lambda: (item if (item := self.http('GET', '/v1/runs/' + run['id']))['status']
                                 in ('done', 'failed', 'unknown') else None), 'Run 退出 queued/running')

    def audit(self):
        path = self.root / 'data/run/test/audit.jsonl'
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding='utf-8').splitlines() if line.strip()]

    def starts(self, native):
        return [row for row in self.audit() if row.get('event') == 'start' and row.get('native_id') == native]

    def tool_text(self, session_id):
        self.assertTrue(session_id.isalnum())
        rows = self.sql("SELECT payload FROM turn_events e JOIN session_turns t ON t.id=e.turn_id "
                        f"WHERE t.session_id='{session_id}' AND e.kind='tool_result';")
        chunks = []
        for row in rows:
            payload = json.loads(row['payload'])
            content = payload.get('content', '')
            if isinstance(content, str):
                chunks.append(content)
        return '\n'.join(chunks)

    def rules(self, items):
        path = self.root / 'workspace/m2/owner-rules.json'
        path.write_text(json.dumps({'version': 1, 'rules': items}, ensure_ascii=False), encoding='utf-8')
        return path

    def stream(self, snapshot=None, **kwargs):
        self.stage = '真实 WS /v1/stream'
        return Stream(self, snapshot or self.http('GET', '/v1/snapshot'), **kwargs)

    def real_pending(self):
        """Fake/自动部分已经通过。真连接器默认不跑，避免把 SKIP 记成通过。"""
        enabled = [name for name, on in REAL.items() if on]
        if enabled:
            self.fail('未实现入口: 真 ' + ','.join(enabled) + ' 的发现→派工→两轮标记→工具→交回')
        self.skipTest('SKIP: 自动部分已跑完；真 ACP/Codex/Grok 默认关闭（ANPAI_M2_REAL_ACP / ANPAI_M2_REAL_CODEX / ANPAI_M2_REAL_GROK）')

    def window_pending(self, what):
        self.skipTest(f'待 owner 试用: {what}。见 tests/acceptance/m2/OWNER-TRIAL.md；后台禁止打开窗口')
