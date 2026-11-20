"""anpai 命令对 core/api 的本机服务加 fixture 后端。

当前服务骨架会在 backend.handle 之前拒绝 X-Anpai-Session。
需要决定成功路径的测试把第一次读取这个头的结果藏起来，让请求落到 fixture。
不打这个补丁的测试确认：服务拒绝时命令原样失败，不编造决定 id。
"""
import copy
import json
import os
import secrets
import socket
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path

from core.api import LocalService
from core.api.service import Handler
from core.cli.command import classify_decision, error_body, find_decision, load_token, outcome

ROOT = Path(__file__).resolve().parents[3]
BIN = ROOT / 'bin' / 'anpai'
CLEAR = ('ANPAI_SESSION', 'ANPAI_BASE_URL', 'ANPAI_TOKEN_FILE', 'ANPAI_DATA_DIR',
         'ANPAI_RUNTIME_DIR', 'ANPAI_IDEMPOTENCY_KEY', 'ANPAI_HTTP_TIMEOUT')


def error_payload(code, message, request_id):
    return {'error': {'code': code, 'message': message, 'request_id': request_id}}


class FixtureBackend:
    """测试用决定账。幂等和答复只活在这个进程里，不写 SQLite。"""

    def __init__(self):
        self.calls = []
        self.seen = []
        self.decisions = {}
        self.order = []
        self.idem = {}
        self.mode = 'ok'
        self.get_count = 0
        self.lock = threading.RLock()

    def handle(self, operation_id, path_params, query, body, headers):
        with self.lock:
            self.calls.append(operation_id)
            session = headers.get('X-Anpai-Session')
            if operation_id == 'get_status':
                self.seen.append({'op': 'get_status', 'session': session})
                return 200, {'service': 'anpai', 'contract_version': '1.0.0-draft.1',
                             'connectors': [], 'plugins': [], 'tripped': False}
            if operation_id == 'post_decisions':
                return self.create(body, headers, session)
            if operation_id == 'get_decisions':
                return self.list_decisions(query, session, headers)
            if operation_id == 'post_task_dispatch':
                self.seen.append({'op': operation_id, 'session': session, 'key': headers.get('Idempotency-Key'),
                                  'body': body, 'task_id': path_params['id']})
                return 201, {'run': {'id': 'role-run', 'task_id': path_params['id']}}
            if operation_id in ('post_tasks', 'post_runs', 'post_reviews'):
                self.seen.append({'op': operation_id, 'session': session, 'key': headers.get('Idempotency-Key'),
                                  'body': body})
                return 201, {'id': operation_id + '-id', 'task_id': body.get('task_id')}
            return 501, error_payload('NOT_IMPLEMENTED', 'NOT_IMPLEMENTED', 'fixture')

    def create(self, body, headers, session):
        key = headers.get('Idempotency-Key')
        self.seen.append({'op': 'post_decisions', 'session': session, 'key': key, 'body': body})
        if self.mode == 'error_with_id':
            return 500, {'id': 'forged-id', 'error': {'code': 'NOT_IMPLEMENTED', 'message': 'boom', 'request_id': 'fixture-err'}}
        if self.mode == 'not_json_shape':
            return 201, {'context': 'partial'}
        canonical = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':'))
        slot = self.idem.get((session, key))
        if slot:
            previous, status, payload = slot
            if previous != canonical:
                return 409, error_payload('IDEMPOTENCY_CONFLICT', 'IDEMPOTENCY_CONFLICT', 'fixture-conflict')
            return status, copy.deepcopy(payload)
        if self.mode == 'omit_id':
            payload = {'context': body.get('context'), 'options': body.get('options'), 'recommend': body.get('recommend')}
            self.idem[(session, key)] = (canonical, 201, payload)
            return 201, copy.deepcopy(payload)
        decision_id = 'dec-' + secrets.token_hex(8)
        decision = {'context': body.get('context'), 'options': list(body.get('options') or []),
                    'recommend': body.get('recommend'), 'action': body.get('action'), 'id': decision_id,
                    'state': 'open', 'answer': None, 'answered_by': None, 'answered_via': None,
                    'action_approve_option': body.get('action_approve_option')}
        self.decisions[decision_id] = decision
        self.order.append(decision_id)
        stored = copy.deepcopy(decision)
        self.idem[(session, key)] = (canonical, 201, stored)
        return 201, copy.deepcopy(stored)

    def list_decisions(self, query, session, headers):
        self.seen.append({'op': 'get_decisions', 'session': session, 'after': query.get('after'),
                          'wait': headers.get('X-Anpai-Wait')})
        self.get_count += 1
        if session == 'supervisor-session' and headers.get('X-Anpai-Wait') is not None:
            return 403, error_payload('FORBIDDEN', '结束本轮，答复会作为新消息送来', 'fixture-wait')
        if self.mode == 'fail_get' and self.get_count > 1:
            return 500, error_payload('NOT_IMPLEMENTED', 'injected', 'fixture-get')
        after = int(query.get('after') or 0)
        items, last = [], None
        for index, decision_id in enumerate(self.order, start=1):
            if index <= after:
                continue
            items.append(copy.deepcopy(self.decisions[decision_id]))
            last = index
            if len(items) >= 100:
                break
        more = last is not None and last < len(self.order)
        return 200, {'items': items, 'next_after': last if more else None}

    def answer(self, decision_id, answer):
        with self.lock:
            item = self.decisions[decision_id]
            item['state'] = 'answered'
            item['answer'] = answer
            item['answered_by'] = 'owner-fixture'
            item['answered_via'] = 'mac_signed'

    def expire(self, decision_id):
        with self.lock:
            self.decisions[decision_id]['state'] = 'expired'


def install_session_passthrough(test):
    """骨架在 do_GET/do_POST 里先读 X-Anpai-Session 并直接 403。

    这些方法和 request 在类体里绑的是同一个函数，只改 request 不会生效。
    测试让这一次读空，后面的读取和后端仍看见原值。
    """
    real = Handler.do_GET

    def request(self):
        original = self.headers.get_all
        state = {'seen': False}

        def get_all(name, failobj=None):
            if str(name).lower() == 'x-anpai-session' and not state['seen']:
                state['seen'] = True
                return [] if failobj is None else failobj
            return original(name, failobj)

        self.headers.get_all = get_all
        try:
            return real(self)
        finally:
            self.headers.get_all = original

    names = ('request', 'do_GET', 'do_POST', 'do_PUT', 'do_PATCH')
    previous = {name: getattr(Handler, name) for name in names}
    for name in names:
        setattr(Handler, name, request)

    def restore():
        for name, value in previous.items():
            setattr(Handler, name, value)

    test.addCleanup(restore)


class ServiceCase(unittest.TestCase):
    passthrough = False

    def setUp(self):
        BIN.chmod(0o755)
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.backend = FixtureBackend()
        self.service = LocalService(self.tmp.name, backend=self.backend).start()
        self.addCleanup(self.service.close)
        if self.passthrough:
            install_session_passthrough(self)
        self.decoy = Path(self.tmp.name) / 'ledger.sqlite3'
        self.decoy.write_text('do-not-touch')
        self.decoy_mtime = self.decoy.stat().st_mtime_ns
        self.token_file = Path(self.tmp.name) / 'run' / 'token'

    def env(self, **extra):
        env = os.environ.copy()
        for name in CLEAR:
            env.pop(name, None)
        env['PYTHONDONTWRITEBYTECODE'] = '1'
        env['ANPAI_BASE_URL'] = 'http://%s:%s' % self.service.address
        env['ANPAI_TOKEN_FILE'] = str(self.token_file)
        env['PATH'] = os.path.expanduser('~/.local/bin') + os.pathsep + env.get('PATH', '')
        env.update(extra)
        return env

    def cli(self, args, stdin=None, env=None, timeout=10):
        return subprocess.run([str(BIN), *args], input=stdin, text=True, capture_output=True,
                              env=env if env is not None else self.env(), timeout=timeout, cwd=str(ROOT))

    def assert_decoy(self):
        self.assertEqual(self.decoy.stat().st_mtime_ns, self.decoy_mtime)
        self.assertEqual(self.decoy.read_text(), 'do-not-touch')

    def assert_error(self, proc, code=None):
        self.assertNotEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, '')
        self.assertEqual(proc.stdout.count('\n'), 1)
        body = json.loads(proc.stdout)
        self.assertNotIn('id', body)
        self.assertEqual(set(body), {'error'})
        self.assertEqual(set(body['error']), {'code', 'message', 'request_id'})
        if code:
            self.assertEqual(body['error']['code'], code)
        self.assert_decoy()
        return body

    def assert_ok(self, proc):
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(proc.stderr, '')
        self.assertEqual(proc.stdout.count('\n'), 1)
        self.assert_decoy()
        return json.loads(proc.stdout)


class GateTests(ServiceCase):
    def test_status_without_session_reads_token_and_fixture(self):
        self.assertEqual(stat.S_IMODE(self.token_file.stat().st_mode), 0o600)
        body = self.assert_ok(self.cli(['status']))
        self.assertEqual(body['service'], 'anpai')
        self.assertEqual(body['contract_version'], '1.0.0-draft.1')
        self.assertEqual(self.backend.calls, ['get_status'])
        self.assertIsNone(self.backend.seen[0]['session'])

    def test_status_with_session_is_rejected_without_fake_id(self):
        proc = self.cli(['status'], env=self.env(ANPAI_SESSION='bot-session'))
        self.assert_error(proc, 'FORBIDDEN')
        self.assertEqual(self.backend.calls, [])

    def test_ask_session_rejection_does_not_forge_id(self):
        proc = self.cli(['ask', '--context', '问题', '--option', '甲', '--option', '乙', '--recommend', '甲'],
                        env=self.env(ANPAI_SESSION='bot-session', ANPAI_IDEMPOTENCY_KEY='once'))
        body = self.assert_error(proc, 'FORBIDDEN')
        self.assertNotIn('dec-', proc.stdout)
        self.assertNotIn('id', body)
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.backend.decisions, {})

    def test_wait_service_error_returns_immediately(self):
        started = time.monotonic()
        proc = self.cli(['wait', 'dec-missing', '--timeout', '30'], env=self.env(ANPAI_SESSION='bot-session'))
        self.assertLess(time.monotonic() - started, 2)
        self.assert_error(proc, 'FORBIDDEN')
        self.assertEqual(self.backend.calls, [])

    def test_loose_token_never_calls_the_service(self):
        loose = Path(self.tmp.name) / 'loose'
        loose.write_text(self.token_file.read_text())
        loose.chmod(0o644)
        proc = self.cli(['status'], env=self.env(ANPAI_TOKEN_FILE=str(loose)))
        self.assert_error(proc, 'UNAUTHENTICATED')
        self.assertEqual(self.backend.calls, [])
        self.assertNotIn(self.token_file.read_text().strip(), proc.stdout)

    def test_symlink_token_is_rejected(self):
        link = Path(self.tmp.name) / 'token-link'
        link.symlink_to(self.token_file)
        proc = self.cli(['status'], env=self.env(ANPAI_TOKEN_FILE=str(link)))
        self.assert_error(proc, 'UNAUTHENTICATED')
        self.assertEqual(self.backend.calls, [])

    def test_wrong_token_is_unauthenticated(self):
        other = Path(self.tmp.name) / 'other-token'
        other.write_text('not-the-service-token\n')
        other.chmod(0o600)
        proc = self.cli(['status'], env=self.env(ANPAI_TOKEN_FILE=str(other)))
        self.assert_error(proc, 'UNAUTHENTICATED')
        self.assertEqual(self.backend.calls, [])

    def test_missing_session_does_not_call_service(self):
        proc = self.cli(['ask', '--context', '问题', '--option', '甲', '--option', '乙', '--recommend', '甲'])
        self.assert_error(proc, 'INVALID_REQUEST')
        self.assertIn('ANPAI_SESSION', proc.stdout)
        self.assertEqual(self.backend.calls, [])

    def test_bad_recommend_does_not_call_service(self):
        proc = self.cli(['ask', '--context', '问题', '--option', '甲', '--recommend', '不在选项里'],
                        env=self.env(ANPAI_SESSION='bot-session'))
        self.assert_error(proc, 'INVALID_REQUEST')
        self.assertEqual(self.backend.calls, [])

    def test_public_base_url_is_rejected_before_the_token(self):
        proc = self.cli(['status'], env=self.env(ANPAI_BASE_URL='http://example.com/secret', ANPAI_TOKEN_FILE='/no/such/token'))
        body = self.assert_error(proc, 'INVALID_REQUEST')
        self.assertIn('127.0.0.1', body['error']['message'])
        self.assertEqual(self.backend.calls, [])


class HappyPathTests(ServiceCase):
    passthrough = True

    def ask(self, *args, key='key-1', session='bot-session', stdin=None):
        command = ['ask', *args] if args else ['ask']
        if key is not None and '--idempotency-key' not in args:
            command += ['--idempotency-key', key]
        return self.cli(command, stdin=stdin, env=self.env(ANPAI_SESSION=session, ANPAI_IDEMPOTENCY_KEY='from-env'))

    def test_ask_returns_server_id_and_retries_same_body(self):
        first = self.assert_ok(self.ask('--context', '标记-α', '--option', '甲', '--option', '乙', '--recommend', '甲'))
        second = self.assert_ok(self.ask('--context', '标记-α', '--option', '甲', '--option', '乙', '--recommend', '甲'))
        self.assertEqual(first, second)
        self.assertEqual(first['id'], next(iter(self.backend.decisions)))
        self.assertEqual(first['context'], '标记-α')
        self.assertEqual(first['state'], 'open')
        self.assertIsNone(first['answer'])
        self.assertEqual(len(self.backend.decisions), 1)
        self.assertEqual(self.backend.calls, ['post_decisions', 'post_decisions'])
        self.assertEqual(self.backend.seen[0]['session'], 'bot-session')
        self.assertEqual(self.backend.seen[0]['key'], 'key-1')
        self.assertEqual(self.backend.seen[0]['body']['options'], ['甲', '乙'])

    def test_stdin_decision_and_env_key(self):
        payload = json.dumps({'context': '从输入来', 'options': ['yes', 'no'], 'recommend': 'yes'}, ensure_ascii=False)
        proc = self.cli(['ask'], stdin=payload, env=self.env(ANPAI_SESSION='bot-session', ANPAI_IDEMPOTENCY_KEY='env-key'))
        body = self.assert_ok(proc)
        self.assertEqual(body['recommend'], 'yes')
        self.assertEqual(self.backend.seen[0]['key'], 'env-key')
        self.assertEqual(self.backend.seen[0]['body']['context'], '从输入来')

    def test_flag_key_overrides_env_and_conflict_has_no_id(self):
        self.assert_ok(self.ask('--context', '一', '--option', '甲', '--option', '乙', '--recommend', '甲', '--idempotency-key', 'flag-key', key=None))
        proc = self.ask('--context', '二', '--option', '甲', '--option', '乙', '--recommend', '甲', '--idempotency-key', 'flag-key', key=None)
        self.assert_error(proc, 'IDEMPOTENCY_CONFLICT')
        self.assertEqual(len(self.backend.decisions), 1)
        self.assertEqual(self.backend.seen[0]['key'], 'flag-key')

    def test_generated_keys_do_not_collapse_two_asks(self):
        env = self.env(ANPAI_SESSION='bot-session')
        one = self.assert_ok(self.cli(['ask', '--context', '一', '--option', '甲', '--recommend', '甲'], env=env))
        two = self.assert_ok(self.cli(['ask', '--context', '二', '--option', '甲', '--recommend', '甲'], env=env))
        self.assertNotEqual(one['id'], two['id'])
        self.assertNotEqual(self.backend.seen[0]['key'], self.backend.seen[1]['key'])
        self.assertTrue(self.backend.seen[0]['key'])

    def test_task_run_dispatch_and_review_read_contract_json(self):
        env = self.env(ANPAI_SESSION='bot-session')
        cases = [
            (['task', 'create'], {'title': 'work', 'owner_bot': 'a', 'change': True}, 'post_tasks'),
            (['run'], {'task_id': 't', 'executor': 'b'}, 'post_runs'),
            (['dispatch', 't'], {'executor': 'b'}, 'post_runs'),
            (['review', 't'], {'revision': 1, 'verdict': 'pass'}, 'post_reviews'),
        ]
        for argv, body, operation in cases:
            with self.subTest(operation=operation, argv=argv):
                result = self.assert_ok(self.cli(argv, stdin=json.dumps(body), env=env))
                self.assertEqual(result['id'], operation + '-id')
                self.assertEqual(self.backend.seen[-1]['op'], operation)
                if operation != 'post_tasks':
                    self.assertEqual(self.backend.seen[-1]['body']['task_id'], 't')

    def test_role_dispatch_forwards_task_path_and_retains_run_output(self):
        body = {'role': 'code', 'task_revision': 3, 'task_id': 't'}
        proc = self.cli(['dispatch', 't', '--idempotency-key', 'dispatch-key'],
                        stdin=json.dumps(body), env=self.env(ANPAI_SESSION='bot-session'))
        self.assertEqual(self.assert_ok(proc), {'id': 'role-run', 'task_id': 't'})
        self.assertEqual(self.backend.seen[-1], {'op': 'post_task_dispatch', 'session': 'bot-session',
            'task_id': 't', 'key': 'dispatch-key', 'body': {'role': 'code', 'task_revision': 3}})

    def test_server_omitted_id_is_not_invented(self):
        self.backend.mode = 'omit_id'
        proc = self.ask('--context', '问题', '--option', '甲', '--recommend', '甲')
        body = self.assert_error(proc, 'INVALID_REQUEST')
        self.assertNotIn('context', body)
        self.assertNotIn('问题', proc.stdout)

    def test_error_body_id_is_stripped(self):
        self.backend.mode = 'error_with_id'
        proc = self.ask('--context', '问题', '--option', '甲', '--recommend', '甲')
        self.assert_error(proc, 'NOT_IMPLEMENTED')
        self.assertNotIn('forged-id', proc.stdout)
        self.assertEqual(self.backend.calls, ['post_decisions'])

    def test_supervisor_wait_fails_fast_with_server_migration_hint(self):
        created = self.assert_ok(self.ask('--context', '主管不等待', '--option', 'yes', '--recommend', 'yes',
                                         session='supervisor-session'))
        started = time.monotonic()
        proc = self.cli(['wait', created['id'], '--timeout', '5'],
                        env=self.env(ANPAI_SESSION='supervisor-session'))
        self.assertLess(time.monotonic() - started, 3)
        body = self.assert_error(proc, 'FORBIDDEN')
        self.assertIn('结束本轮', body['error']['message'])
        self.assertIn('新消息', body['error']['message'])
        self.assertEqual(self.backend.decisions[created['id']]['state'], 'open')
        self.assertEqual(self.backend.seen[-1]['wait'], created['id'])

    def test_wait_returns_the_answer(self):
        created = self.assert_ok(self.ask('--context', '等答复', '--option', 'yes', '--option', 'no', '--recommend', 'yes'))
        proc = subprocess.Popen([str(BIN), 'wait', created['id'], '--timeout', '5'], text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=self.env(ANPAI_SESSION='bot-session'), cwd=str(ROOT))
        time.sleep(0.3)
        self.backend.answer(created['id'], 'yes')
        stdout, stderr = proc.communicate(timeout=8)
        self.assertEqual(proc.returncode, 0, stdout + stderr)
        self.assertEqual(stderr, '')
        body = json.loads(stdout)
        self.assertEqual(body['id'], created['id'])
        self.assertEqual(body['answer'], 'yes')
        self.assertEqual(body['state'], 'answered')
        self.assertEqual(body['answered_via'], 'mac_signed')
        self.assert_decoy()

    def test_wait_timeout_is_nonzero_without_id(self):
        created = self.assert_ok(self.ask('--context', '超时', '--option', '甲', '--recommend', '甲'))
        started = time.monotonic()
        proc = self.cli(['wait', created['id'], '--timeout', '0.4'], env=self.env(ANPAI_SESSION='bot-session'))
        self.assertLess(time.monotonic() - started, 2)
        self.assert_error(proc, 'TIMEOUT')
        self.assertNotIn(created['id'], proc.stdout)

    def test_wait_expired_without_answer_is_an_error(self):
        created = self.assert_ok(self.ask('--context', '过期', '--option', '甲', '--recommend', '甲'))
        self.backend.expire(created['id'])
        started = time.monotonic()
        proc = self.cli(['wait', created['id'], '--timeout', '5'], env=self.env(ANPAI_SESSION='bot-session'))
        self.assertLess(time.monotonic() - started, 2)
        self.assert_error(proc, 'CONFLICT')
        self.assertNotIn(created['id'], proc.stdout)

    def test_wait_stops_on_later_get_failure(self):
        created = self.assert_ok(self.ask('--context', '中断', '--option', '甲', '--recommend', '甲'))
        self.backend.mode = 'fail_get'
        started = time.monotonic()
        proc = self.cli(['wait', created['id'], '--timeout', '10'], env=self.env(ANPAI_SESSION='bot-session'))
        self.assertLess(time.monotonic() - started, 2)
        self.assert_error(proc, 'NOT_IMPLEMENTED')
        self.assertEqual(self.backend.get_count, 2)


class OfflineTests(unittest.TestCase):
    def setUp(self):
        BIN.chmod(0o755)

    def cli(self, args, env=None, stdin=None):
        base = os.environ.copy()
        for name in CLEAR:
            base.pop(name, None)
        base['PYTHONDONTWRITEBYTECODE'] = '1'
        base['PATH'] = os.path.expanduser('~/.local/bin') + os.pathsep + base.get('PATH', '')
        if env:
            base.update(env)
        return subprocess.run([str(BIN), *args], input=stdin, text=True, capture_output=True,
                              env=base, timeout=5, cwd=str(ROOT))

    def test_help_documents_parameters(self):
        for args, required in (
            (['--help'], ('ask', 'wait', 'status', 'ANPAI_SESSION', '0600', 'X-Anpai-Session')),
            (['ask', '--help'], ('--context', '--option', '--recommend', '--idempotency-key',
                                 'DecisionInput', 'ANPAI_SESSION', 'ANPAI_BASE_URL', 'ANPAI_TOKEN_FILE',
                                 '0600', '不会编造')),
            (['wait', '--help'], ('决定 id', '--timeout', '300', '不输出决定 id',
                                 '主管', '结束本轮', '新消息', '其他角色')),
            (['status', '--help'], ('/v1/status', 'ANPAI_SESSION')),
        ):
            proc = self.cli(args)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            for text in required:
                self.assertIn(text, proc.stdout, args)

    def test_usage_error_is_json(self):
        proc = self.cli([])
        self.assertEqual(proc.returncode, 2)
        body = json.loads(proc.stdout)
        self.assertNotIn('id', body)
        self.assertEqual(body['error']['code'], 'INVALID_REQUEST')

    def test_one_stalled_response_is_not_retried(self):
        token = 'stall-token-value'
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'token'
        path.write_text(token + '\n')
        path.chmod(0o600)
        sock = socket.socket()
        sock.bind(('127.0.0.1', 0))
        sock.listen(5)
        self.addCleanup(sock.close)
        accepted = []
        stop = threading.Event()

        def accept_loop():
            sock.settimeout(0.2)
            while not stop.is_set():
                try:
                    conn, _addr = sock.accept()
                except TimeoutError:
                    continue
                accepted.append(1)
                try:
                    while not stop.is_set():
                        conn.settimeout(0.2)
                        if not conn.recv(1024):
                            break
                except OSError:
                    pass
                conn.close()

        threading.Thread(target=accept_loop, daemon=True).start()
        self.addCleanup(stop.set)
        started = time.monotonic()
        proc = self.cli(['ask', '--context', '问题', '--option', '甲', '--recommend', '甲'], env={
            'ANPAI_BASE_URL': 'http://127.0.0.1:%d' % sock.getsockname()[1],
            'ANPAI_TOKEN_FILE': str(path),
            'ANPAI_SESSION': 'bot-session',
            'ANPAI_HTTP_TIMEOUT': '0.4',
            'ANPAI_IDEMPOTENCY_KEY': 'stall-key',
        })
        elapsed = time.monotonic() - started
        stop.set()
        self.assertLess(elapsed, 1.5)
        self.assertEqual(accepted, [1])
        self.assertNotEqual(proc.returncode, 0)
        body = json.loads(proc.stdout)
        self.assertNotIn('id', body)
        self.assertEqual(body['error']['code'], 'UNAVAILABLE')
        self.assertNotIn(token, proc.stdout)

    def test_sources_do_not_touch_the_store(self):
        text = '\n'.join(path.read_text() for path in (ROOT / 'core/cli').glob('*.py'))
        text += (ROOT / 'bin' / 'anpai').read_text()
        lowered = text.lower()
        self.assertNotIn('sqlite', lowered)
        self.assertNotIn('core.store', text)
        self.assertNotIn('core.api', text)


class PureTests(unittest.TestCase):
    def test_outcome_never_keeps_a_fake_id(self):
        err, ok = outcome(201, {'id': 'dec-1', 'state': 'open'}, True)
        self.assertIsNone(err)
        self.assertEqual(ok['id'], 'dec-1')
        err, ok = outcome(201, {'context': '只有正文'}, True)
        self.assertIsNone(ok)
        self.assertNotIn('id', err)
        err, ok = outcome(500, {'id': 'forged-id', 'error': {'code': 'NOT_IMPLEMENTED', 'message': 'boom', 'request_id': 'r'}}, True)
        self.assertIsNone(ok)
        self.assertEqual(set(err), {'error'})
        self.assertNotIn('forged-id', json.dumps(err))
        err, ok = outcome(200, {'service': 'anpai'}, False)
        self.assertEqual(ok['service'], 'anpai')

    def test_classify_and_pages(self):
        self.assertEqual(classify_decision({'id': 'd', 'state': 'open', 'answer': None}), 'pending')
        self.assertEqual(classify_decision({'id': 'd', 'state': 'answered', 'answer': '甲'}), 'ready')
        self.assertEqual(classify_decision({'id': 'd', 'state': 'expired', 'answer': '甲'}), 'ready')
        self.assertEqual(classify_decision({'id': 'd', 'state': 'expired', 'answer': None}), 'expired')
        self.assertEqual(classify_decision({'state': 'answered', 'answer': '甲'}), 'bad')
        pages = [
            (200, {'items': [{'id': 'other', 'state': 'open', 'answer': None}], 'next_after': 1}),
            (200, {'items': [{'id': 'wanted', 'state': 'open', 'answer': None}], 'next_after': None}),
        ]

        def fetch(after):
            self.assertEqual(after, None if not pages or pages[0][1]['items'][0]['id'] == 'other' else 1)
            return pages.pop(0)

        err, found = find_decision(fetch, 'wanted')
        self.assertIsNone(err)
        self.assertEqual(found['id'], 'wanted')
        err, found = find_decision(lambda _after: (200, {'items': [], 'next_after': 1}), 'wanted')
        self.assertIsNone(found)
        self.assertEqual(err['error']['code'], 'INVALID_REQUEST')

    def test_load_token_requires_0600(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / 'token'
        path.write_text('abc\n')
        path.chmod(0o600)
        self.assertEqual(load_token(path), 'abc')
        path.chmod(0o644)
        with self.assertRaises(Exception) as caught:
            load_token(path)
        self.assertEqual(caught.exception.code, 'UNAUTHENTICATED')
        self.assertIsInstance(error_body('TIMEOUT', '等待答复超时')['error']['request_id'], str)
