import ast
import asyncio
import copy
import errno
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from core.plugin_host import Authorization, PluginError, PluginHost, validate_manifest
from core.plugin_host.schema import MANIFEST, RPC, loads, valid

FIXTURE = Path(__file__).parent / 'fixtures' / 'fake_plugin.py'
ROOT = Path(__file__).resolve().parents[3]


def manifest(mode='normal', pid='test'):
    return dict(id=pid, name='Synthetic', version='1', run=[sys.executable, str(FIXTURE), mode],
                activation=['startup'], events=['synthetic'], panels=[], subscriptions=[],
                permissions=['events.emit', 'actions.invoke'], actions=[dict(id='echo', title='Echo',
                effect='local', parameters=dict(type='object', properties={}, required=[], additionalProperties=False))])


class SchemaTests(unittest.TestCase):
    def test_contract_fixtures(self):
        for name, schema in [('manifest', MANIFEST), ('plugin', RPC)]:
            fixtures = json.loads((ROOT / 'contracts' / (name + '.fixtures.json')).read_text())
            for value in fixtures['positive']:
                self.assertTrue(valid(schema, value, schema), value)
            for value in fixtures['negative']:
                self.assertFalse(valid(schema, value, schema), value)

    def test_manifest_rejections(self):
        mutations = [lambda m: m.pop('name'), lambda m: m.update(id='../bad'),
                     lambda m: m.update(run='sh -c bad'), lambda m: m.update(run=[]),
                     lambda m: m['actions'].append(copy.deepcopy(m['actions'][0])),
                     lambda m: m['actions'][0]['parameters'].update(required=['missing']),
                     lambda m: m['actions'][0]['parameters'].update(properties={'x': {'type': 'object'}}),
                     lambda m: m['actions'][0]['parameters'].update(properties={'x': {'type': 'string', 'enum': [1]}}),
                     lambda m: m['actions'][0]['parameters'].update(properties={'x': {'type': 'string', '$ref': 'x'}})]
        for mutate in mutations:
            m = manifest()
            mutate(m)
            with self.assertRaises(ValueError):
                validate_manifest(m)

    def test_no_plugin_or_database_dependencies(self):
        for path in (ROOT / 'core' / 'plugin_host').glob('*.py'):
            for node in ast.walk(ast.parse(path.read_text())):
                names = [x.name for x in node.names] if isinstance(node, ast.Import) else (
                    [node.module or ''] if isinstance(node, ast.ImportFrom) else [])
                self.assertFalse(any(n.split('.')[0] in ('plugins', 'sqlite3', 'sqlite') for n in names))


class HostTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.auth = Authorization(True, frozenset({'events.emit', 'actions.invoke'}), frozenset({'synthetic'}))
        self.received = asyncio.Queue()
        async def emit(pid, params, auth):
            self.received.put_nowait((pid, params, auth))
            return {'accepted': True}
        self.host = PluginHost(authorize=lambda _: self.auth, emit=emit, gate=lambda *_: True,
                               timeout=.5, stop_timeout=.1, backoff=10)

    async def asyncTearDown(self):
        await self.host.close()
        for c in self.host.connections.values():
            if c.process:
                self.assertIsNotNone(c.process.returncode)
                with self.assertRaises(ProcessLookupError):
                    os.kill(c.process.pid, 0)
        self.tmp.cleanup()

    def install(self, mode='normal', pid='test', modify=None):
        m = manifest(mode, pid)
        if modify:
            modify(m)
        directory = Path(self.tmp.name) / pid
        directory.mkdir(exist_ok=True)
        (directory / 'manifest.json').write_text(json.dumps(m))
        return m

    async def wait_state(self, pid, states):
        async with asyncio.timeout(3):
            while self.host.status(pid)['state'] not in states:
                await asyncio.sleep(0)  # Yield to real pipe readiness, never guess elapsed time.
        c = self.host.connections[pid]
        if c.cleanup:
            await c.cleanup
        return self.host.status(pid)

    async def start(self, mode='normal', pid='test', modify=None):
        self.install(mode, pid, modify)
        self.assertFalse(self.host.discover(self.tmp.name))
        await self.host.start(pid)

    async def invoke(self, pid='test'):
        return await self.host.request(pid, 'action.invoke', dict(invocation_id='i', action='echo', arguments={}))

    async def test_discovery_rejects_duplicates_and_keeps_healthy(self):
        self.install(pid='good')
        self.install(pid='bad', modify=lambda m: m.update(run='no shell'))
        self.install(pid='dup1', modify=lambda m: m.update(id='duplicate'))
        self.install(pid='dup2', modify=lambda m: m.update(id='duplicate'))
        errors = self.host.discover(self.tmp.name)
        self.assertEqual(len(errors), 3)
        self.assertEqual(set(self.host.connections), {'good'})
        await self.host.activate('startup')
        self.assertEqual(self.host.status('good')['state'], 'running')
        self.install(pid='new_duplicate', modify=lambda m: m.update(id='good'))
        self.assertTrue(self.host.discover(self.tmp.name))
        with self.assertRaisesRegex(PluginError, 'duplicate plugin id'):
            await self.host.start('good')

    async def test_argv_env_pid_and_shutdown(self):
        args = ['$(touch NEVER)', '; exit 3', 'a b']
        with patch.dict(os.environ, {'ANPAI_TOKEN': 'secret', 'AWS_SECRET_ACCESS_KEY': 'secret'}):
            await self.start('env', modify=lambda m: m['run'].extend(args))
        _, p, _ = await asyncio.wait_for(self.received.get(), 2)
        value = json.loads(p['raw_text'])
        self.assertNotEqual(value['pid'], os.getpid())
        self.assertEqual(value['argv'], args)
        self.assertNotIn('ANPAI_TOKEN', value['env'])
        self.assertNotIn('AWS_SECRET_ACCESS_KEY', value['env'])
        self.assertNotIn('HOME', value['env'])
        await self.host.stop('test')
        self.assertEqual(self.host.status('test')['state'], 'stopped')

    async def test_utf8_splits_and_coalesced_packets(self):
        await self.start('split')
        for _ in range(2):
            _, p, a = await asyncio.wait_for(self.received.get(), 2)
            self.assertEqual(p['raw_text'], '中文')
            self.assertEqual(a.trust, 'external')

    async def test_malformed_protocol_disconnects(self):
        modes = ['nonjson', 'version', 'notification', 'batch', 'wrong_id', 'reverse',
                 'plugin_id', 'trust', 'oversize', 'stdout']
        # A healthy peer remains usable throughout every fault.
        self.install(pid='good')
        for mode in modes:
            self.install(mode, mode)
        self.assertFalse(self.host.discover(self.tmp.name))
        await self.host.start('good')
        for mode in modes:
            with self.subTest(mode=mode):
                try:
                    await self.host.start(mode)
                except PluginError:
                    pass
                await self.wait_state(mode, {'quarantined'})
                self.assertTrue(self.received.empty())
                self.assertIn('output_ref', await self.invoke('good'))

    async def test_lifetime_and_duplicate_ids(self):
        for mode in ('preinit', 'bad_init_result', 'duplicate', 'postshutdown'):
            self.install(mode, mode)
        self.host.discover(self.tmp.name)
        for mode in ('preinit', 'bad_init_result'):
            with self.assertRaises(PluginError):
                await self.host.start(mode)
            await self.wait_state(mode, {'quarantined'})
        await self.host.start('duplicate')
        await self.wait_state('duplicate', {'quarantined'})
        self.assertLessEqual(self.received.qsize(), 1)
        while not self.received.empty():
            self.received.get_nowait()
        await self.host.start('postshutdown')
        await self.host.stop('postshutdown')
        self.assertTrue(self.received.empty())
        self.assertEqual(self.host.status('postshutdown')['state'], 'quarantined')

    async def test_close_during_initialize_releases_start(self):
        self.install('init_hang')
        self.assertFalse(self.host.discover(self.tmp.name))
        c = self.host.connections['test']
        starting = asyncio.create_task(self.host.start('test'))
        async with asyncio.timeout(2):
            while not c.pending:
                await asyncio.sleep(0)
        await asyncio.wait_for(self.host.close(), 2)
        with self.assertRaisesRegex(PluginError, 'host closed'):
            await starting
        self.assertIsNotNone(c.process.returncode)
        self.assertTrue(c.reaped)

    async def test_start_after_close_is_rejected(self):
        self.install()
        self.assertFalse(self.host.discover(self.tmp.name))
        await self.host.close()
        with self.assertRaisesRegex(PluginError, 'host closed'):
            await self.host.start('test')
        self.assertIsNone(self.host.connections['test'].process)

    async def test_hangs_crash_and_stderr_are_isolated(self):
        for mode in ('normal', 'init_hang', 'request_hang', 'noread', 'stderr', 'crash', 'shutdown_hang'):
            self.install(mode, mode)
        self.host.discover(self.tmp.name)
        await self.host.start('normal')
        for mode in ('init_hang', 'crash'):
            with self.assertRaises(PluginError):
                await self.host.start(mode)
            await self.wait_state(mode, {'timed_out', 'crashed', 'lost'})
        await self.host.start('request_hang')
        with self.assertRaises(PluginError):
            await self.invoke('request_hang')
        await self.wait_state('request_hang', {'timed_out'})
        await self.host.start('noread')
        # Fill the actual OS stdin pipe with valid schema-bound payloads.
        self.host.connections['noread'].manifest['actions'][0]['parameters']['properties']['text'] = {'type': 'string'}
        with self.assertRaises(PluginError):
            await self.host.request('noread', 'action.invoke', dict(invocation_id='i', action='echo', arguments={'text': 'x' * 900000}))
        await self.wait_state('noread', {'timed_out'})
        try:
            await self.host.start('stderr')
        except PluginError:
            pass
        await self.wait_state('stderr', {'quarantined'})
        logs = self.host.logs('stderr')
        self.assertLessEqual(len(logs), 64)
        self.assertNotIn('secret', json.dumps(logs))
        self.assertNotIn('password', json.dumps(logs))
        await self.host.start('shutdown_hang')
        await self.host.stop('shutdown_hang')
        self.assertIn('output_ref', await self.invoke('normal'))

    async def test_permissions_revocation_and_disable_old_connection(self):
        await self.start('controlled')
        self.assertEqual((await self.invoke())['output_ref']['path'], 'accepted')
        await asyncio.wait_for(self.received.get(), 2)
        self.auth = Authorization(True, frozenset({'actions.invoke'}), frozenset({'synthetic'}))
        self.assertEqual((await self.invoke())['output_ref']['path'], 'denied')
        self.auth = Authorization(False)
        with self.assertRaises(PluginError):
            await self.invoke()
        # Internal wire probe asks the still-connected peer to submit a new emit.
        result = await self.host._request(self.host.connections['test'], 'action.invoke',
            dict(invocation_id='i', action='echo', arguments={}))
        self.assertEqual(result['output_ref']['path'], 'denied')
        self.assertTrue(self.received.empty())

    async def test_missing_declared_or_granted_source_permissions(self):
        for mode in ('undeclared', 'ungranted', 'source'):
            self.install('source' if mode == 'source' else 'event', mode,
                         (lambda m: m.update(permissions=[])) if mode == 'undeclared' else None)
        self.host.discover(self.tmp.name)
        for pid in ('undeclared', 'ungranted', 'source'):
            self.auth = Authorization(True, frozenset() if pid == 'ungranted' else frozenset({'events.emit'}), frozenset({'synthetic'}))
            await self.host.start(pid)
            # Host request response is processed after the preceding event request.
            c = self.host.connections[pid]
            await self.host._request(c, 'shutdown', {})
        self.assertTrue(self.received.empty())

    async def test_restart_backoff_and_limit(self):
        now = [0]
        self.host.clock = lambda: now[0]
        self.install('crash')
        self.host.discover(self.tmp.name)
        for attempt in range(3):
            with self.assertRaises(PluginError):
                await self.host.start('test')
            with self.assertRaisesRegex(PluginError, 'restart limited'):
                await self.host.start('test')
            now[0] += 100
        with self.assertRaisesRegex(PluginError, 'restart limited'):
            await self.host.start('test')
        self.assertEqual(self.host.status('test')['attempts'], 3)

    async def test_bounded_queue_and_action_gate(self):
        blocked = asyncio.Event()
        async def slow(*_):
            await blocked.wait()
            return {'accepted': True}
        self.host.handlers['event.emit'] = slow
        self.install('valid_flood', 'flood')
        self.install(pid='good')
        self.host.discover(self.tmp.name)
        await self.host.start('good')
        try:
            await self.host.start('flood')
        except PluginError:
            pass
        await self.wait_state('flood', {'quarantined'})
        self.assertIn('output_ref', await self.invoke('good'))
        self.host.gate = None
        with self.assertRaisesRegex(PluginError, 'gate denied'):
            await self.invoke('good')
        self.host.gate = lambda *_: True
        self.host.connections['good'].manifest['actions'][0]['effect'] = 'external'
        with self.assertRaisesRegex(PluginError, 'gate denied'):
            await self.invoke('good')

    async def test_reap_tolerates_zombie_only_group(self):
        # A start_new_session child that exited but was not yet waited leaves a zombie-only
        # group. Darwin answers killpg there with EPERM and kill(pid, 0) with success; _reap
        # must treat that like ESRCH and still collect the child.
        child = subprocess.Popen([sys.executable, '-c', 'pass'], start_new_session=True,
                                 stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait)
        deadline = time.monotonic() + 5
        state = ''
        while time.monotonic() < deadline:
            state = subprocess.run(['ps', '-o', 'stat=', '-p', str(child.pid)], capture_output=True,
                                   text=True, check=False).stdout.strip()
            if state.startswith('Z'):
                break
            time.sleep(.01)
        self.assertTrue(state.startswith('Z'), 'child is not an unreaped zombie')
        os.kill(child.pid, 0)  # the zombie still answers a liveness probe
        if sys.platform == 'darwin':
            with self.assertRaises(PermissionError):
                os.killpg(child.pid, 0)  # the exact errno the reaper used to raise

        async def wait():
            return child.wait()

        conn = SimpleNamespace(reaped=False, cleanup=None, tasks=[], process=SimpleNamespace(
            pid=child.pid, stdin=child.stdin, wait=wait))
        await self.host._reap(conn)
        self.assertTrue(conn.reaped)
        self.assertEqual(child.returncode, 0)

    async def test_reap_does_not_swallow_other_kill_errors(self):
        class Process:
            pid = 1

            @staticmethod
            async def wait():  # pragma: no cover - must not run after an unexpected error
                raise AssertionError('wait ran after an unexpected kill error')

        for code in (errno.EACCES, errno.EIO):
            with self.subTest(errno=code):
                conn = SimpleNamespace(reaped=False, cleanup=None, tasks=[],
                                       process=SimpleNamespace(pid=1, stdin=None, wait=Process.wait))
                with patch('core.plugin_host.host.os.killpg', side_effect=OSError(code, 'synthetic kill failure')):
                    with self.assertRaises(OSError) as raised:
                        await self.host._reap(conn)
                self.assertEqual(raised.exception.errno, code)
                self.assertFalse(conn.reaped)

    async def test_reap_propagates_eperm_for_a_live_child_without_hanging(self):
        child = await asyncio.create_subprocess_exec(
            sys.executable, '-c', 'import time; time.sleep(30)', stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL, start_new_session=True)
        conn = SimpleNamespace(reaped=False, cleanup=None, tasks=[], process=child)
        start = time.monotonic()
        try:
            with patch('core.plugin_host.host.os.killpg', side_effect=PermissionError(errno.EPERM, 'synthetic')):
                try:
                    await asyncio.wait_for(self.host._reap(conn), timeout=.5)
                except PermissionError as exc:
                    self.assertEqual(exc.errno, errno.EPERM)
                except TimeoutError:
                    self.fail('EPERM was swallowed and the live child was still being waited on after 0.5 seconds')
                else:
                    self.fail('EPERM was swallowed for a live child')
            self.assertLess(time.monotonic() - start, .5)
            self.assertIsNone(child.returncode)
            self.assertFalse(conn.reaped)
        finally:
            if child.returncode is None:
                child.kill()
            await asyncio.wait_for(child.wait(), 2)
            child.stdin.close()

    async def test_reap_collects_child_after_eperm_or_esrch(self):
        for code in (errno.EPERM, errno.ESRCH):
            with self.subTest(errno=code):
                process = SimpleNamespace(pid=1, stdin=Mock(), wait=AsyncMock())
                conn = SimpleNamespace(reaped=False, cleanup=object(), tasks=[], process=process)
                with patch('core.plugin_host.host.os.killpg', side_effect=OSError(code, 'synthetic failure')):
                    await self.host._reap(conn)
                process.wait.assert_awaited_once()
                process.stdin.close.assert_called_once()
                self.assertTrue(conn.reaped)
                self.assertIsNone(conn.cleanup)

    async def test_process_group_cleanup(self):
        await self.start('grandchild')
        _, p, _ = await asyncio.wait_for(self.received.get(), 2)
        child = int(p['raw_text'])
        await self.host.stop('test')
        # macOS reaps the orphan asynchronously; query process state until gone/zombie.
        async with asyncio.timeout(3):
            while True:
                proc = await asyncio.create_subprocess_exec('ps', '-o', 'stat=', '-p', str(child), stdout=asyncio.subprocess.PIPE)
                out, _ = await proc.communicate()
                if not out.strip() or out.strip().startswith(b'Z'):
                    break
                await asyncio.sleep(0)
