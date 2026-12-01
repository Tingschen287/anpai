"""Exercise the real offline plugin through the service-owned host and ledger."""
import asyncio
import concurrent.futures
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

from core.backend import Backend, ledger, seed
from core.backend._m3_runtime import CLOSE_TIMEOUT
from core.backend.registry import validate
from core.backend.sessions import content_ref, load_text
from core.store import schedule_rules


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = ledger(self.root)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')

        async def triage(_):
            return {'category': 'message', 'urgency': 'normal', 'summary': 'safe summary'}

        self.backend = Backend(self.store, self.root, m3_config={
            'plugin_sources': {'dingtalk': ['dingtalk']}, 'triage': triage})
        self.addCleanup(self.backend.close)
        bot = dict(seed.DEFAULT)
        bot['listen'] = {'version': 1, 'rules': [{'match': {'source': 'dingtalk'}, 'route': 'list'}]}
        self.store.create_bot('bot1', 'Bot', bot)

    def bundled_source(self):
        bundle = self.root / 'bundle'
        source = bundle / 'plugins' / 'dingtalk'
        source.mkdir(parents=True)
        repository = Path(__file__).resolve().parents[3]
        names = ('manifest.json', 'mapping.py', 'plugin.py', 'upstream.py', 'synthetic.ndjson')
        release = (f'plugins/dingtalk/{name}' for name in names)
        tracked = subprocess.run(['git', 'ls-files', '--', *release], cwd=repository, check=True,
                                 capture_output=True, text=True).stdout.splitlines()
        for relative in tracked:
            path = repository / relative
            if path.is_symlink() or not path.is_file():
                raise ValueError('内置插件发布文件必须是非链接普通文件')
            shutil.copy2(path, source / Path(relative).name, follow_symlinks=False)
        return bundle, source

    def start_with_bundle(self, bundle):
        module = bundle / 'core' / 'backend' / '_m3_runtime.py'
        with mock.patch('core.backend._m3_runtime.__file__', str(module)):
            self.backend.start()

    def test_source_start_copies_only_plugin_release_files(self):
        bundle, source = self.bundled_source()
        (source / 'credentials.json').write_text('{"app_key":"synthetic-key"}')
        (source / 'm3.json').write_text('{"secrets":["synthetic-key"]}')
        self.start_with_bundle(bundle)
        copied = self.root / 'plugins' / 'dingtalk'
        self.assertEqual({path.name for path in copied.iterdir()},
                         {'manifest.json', 'mapping.py', 'plugin.py', 'upstream.py', 'synthetic.ndjson'})
        self.assertFalse((copied / 'credentials.json').exists())
        self.assertFalse((copied / 'm3.json').exists())

    def test_source_start_rejects_symlinked_release_file(self):
        bundle, source = self.bundled_source()
        target = self.root / 'synthetic-private.py'
        target.write_text('synthetic-private = True\n')
        (source / 'upstream.py').unlink()
        (source / 'upstream.py').symlink_to(target)
        with self.assertRaises(ValueError):
            self.start_with_bundle(bundle)
        self.assertFalse((self.root / 'plugins' / 'dingtalk' / 'upstream.py').exists())

    def test_source_start_rejects_symlinked_plugin_directory(self):
        bundle = self.root / 'bundle'
        (bundle / 'plugins').mkdir(parents=True)
        (bundle / 'plugins' / 'dingtalk').symlink_to(
            Path(__file__).resolve().parents[3] / 'plugins' / 'dingtalk', target_is_directory=True)
        with self.assertRaises(ValueError):
            self.start_with_bundle(bundle)
        self.assertFalse((self.root / 'plugins' / 'dingtalk').exists())

    def test_source_start_rejects_symlinked_plugin_root(self):
        target = self.root / 'plugin-root-target'
        target.mkdir()
        (self.root / 'plugins').symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.backend.start()
        self.assertEqual(list(target.iterdir()), [])

    def test_source_start_rejects_symlinked_plugin_target(self):
        plugins = self.root / 'plugins'
        plugins.mkdir()
        target = self.root / 'plugin-target'
        target.mkdir()
        (plugins / 'dingtalk').symlink_to(target, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.backend.start()
        self.assertEqual(list(target.iterdir()), [])

    def test_source_start_fills_missing_files_and_preserves_preseeded_config(self):
        configured = self.root / 'plugins' / 'dingtalk'
        configured.mkdir(parents=True)
        config = configured / 'm3.json'
        config.write_text('{"plugin_sources":{"dingtalk":["dingtalk"]}}')
        config.chmod(0o600)
        self.backend.start()
        self.assertEqual(config.read_text(), '{"plugin_sources":{"dingtalk":["dingtalk"]}}')
        self.assertEqual((configured / 'plugin.py').read_bytes(),
                         (Path(__file__).resolve().parents[3] / 'plugins' / 'dingtalk' / 'plugin.py').read_bytes())
        self.assertIn('dingtalk', self.backend.m3.host.connections)

    def start_synthetic_plugin(self, mode):
        plugins = self.root / 'synthetic-plugins'
        directory = plugins / 'fixture'
        directory.mkdir(parents=True)
        script = Path(__file__).resolve().parents[1] / 'plugin_host' / 'fixtures' / 'fake_plugin.py'
        (directory / 'manifest.json').write_text(json.dumps({
            'id': 'fixture', 'name': 'Synthetic', 'version': '1',
            'run': [sys.executable, str(script), mode], 'activation': ['startup'],
            'events': [], 'panels': [], 'subscriptions': [], 'permissions': [], 'actions': [],
        }))
        self.backend.m3.config['plugin_dir'] = plugins
        self.backend.start()

    def plugin_settings(self, enabled, revision=None):
        if revision is None:
            revision = self.store.get_plugin_access('fixture')['revision']
        status, result = self.backend.handle('patch_v1_plugins_id', {'id': 'fixture'}, {},
            {'enabled': enabled, 'grants': []},
            {'If-Match': f'"{revision}"', 'Idempotency-Key': f'fixture-settings-{revision}'})
        self.assertEqual(status, 200)
        validate('Plugin', result)
        return result

    def test_r8_healthy_plugin_survives_repeated_manual_enable_and_disable(self):
        self.start_synthetic_plugin('normal')
        host = self.backend.m3.host
        runtime = []
        for cycle in range(host.max_starts + 1):
            with self.subTest(cycle=cycle):
                enabled = self.plugin_settings(True)
                self.assertEqual(host.status('fixture')['state'], 'running')
                process = host.connections['fixture'].process
                disabled = self.plugin_settings(False)
                self.assertEqual(host.status('fixture')['state'], 'stopped')
                self.assertIsNotNone(process.returncode)
                runtime.append((enabled.get('runtime'), disabled.get('runtime')))
        self.assertEqual(host.status('fixture')['attempts'], 0)
        self.assertEqual(runtime, [({'state': 'running'}, {'state': 'disconnected'})] * (host.max_starts + 1))

    def test_r8_patch_reports_launch_failure_and_restart_limit(self):
        self.start_synthetic_plugin('crash')
        self.backend.m3.host.max_starts = 1
        result = self.plugin_settings(True, revision=1)
        self.assertTrue(result['enabled'])
        self.assertEqual(result.get('runtime'), {'state': 'crashed', 'reason': 'process exited'})
        blocked = self.plugin_settings(True)
        self.assertEqual(blocked['runtime'], {'state': 'crashed', 'reason': 'restart limited'})
        self.assertEqual(self.plugin_settings(True, revision=1),
                         {**result, 'runtime': blocked['runtime']})

    def test_offline_plugin_requires_grant_and_commits_before_cursor(self):
        self.backend.start()
        access = self.store.get_plugin_access('dingtalk')
        self.assertFalse(access['enabled'])
        self.assertEqual(self.backend.m3.host.status('dingtalk')['state'], 'stopped')
        host = self.backend.m3.host
        connection = host.connections['dingtalk']
        # The macOS system python3 launcher uses Python.app, which the headless
        # acceptance sandbox blocks. Keep the shipped script and arguments, but
        # use the same Python 3.12 interpreter as the test process.
        self.assertEqual(connection.manifest['run'][0], 'python3')
        connection.manifest['run'][0] = sys.executable
        sending_ack, allow_ack, ack_sent, routed = (threading.Event() for _ in range(4))
        send = host._send
        process = self.backend.m3.process

        async def observe_send(connection, packet):
            if connection.manifest['id'] == 'dingtalk' and packet.get('result') == {'accepted': True}:
                # The host only acknowledges after intake.receive has committed.
                sending_ack.set()
                await asyncio.to_thread(allow_ack.wait)
                await send(connection, packet)
                ack_sent.set()
            else:
                await send(connection, packet)

        async def observe_process(event_id):
            try:
                return await process(event_id)
            finally:
                routed.set()

        with mock.patch.object(host, '_send', side_effect=observe_send), \
                mock.patch.object(self.backend.m3, 'process', side_effect=observe_process):
            try:
                self.store.update_plugin_access('dingtalk', expected_revision=access['revision'],
                                                enabled=True, grants=['events.emit'])
                self.backend.m3.sync_plugin('dingtalk')
                self.assertEqual(host.status('dingtalk')['state'], 'running')
                pid = host.status('dingtalk')['pid']
                directory = self.root / 'plugins' / 'dingtalk'
                cursor = directory / 'data' / 'cursor.json'
                record = {'message_id': 'm1', 'sender_id': 'u1', 'text': 'password=synthetic'}
                line = json.dumps(record) + '\n'
                with (directory / 'synthetic.ndjson').open('a', encoding='utf-8') as stream:
                    stream.write(line)

                self.assertTrue(sending_ack.wait(10) or sending_ack.is_set(), 'event was not committed')
                events = self.store.list_events()['items']
                self.assertEqual(len(events), 1)
                self.assertEqual(events[0]['source'], 'dingtalk')
                self.assertFalse(cursor.exists(), 'cursor advanced before the committed event was acknowledged')
                allow_ack.set()
                self.assertTrue(ack_sent.wait(10) or ack_sent.is_set(), 'event acknowledgement was not sent')
                self.assertTrue(routed.wait(10) or routed.is_set(), 'event was not routed')
                event = self.store.get_event(events[0]['id'])
                self.assertEqual((event['route'], event['source'], event['trust'], event['triage']['summary']),
                                 ('list', 'dingtalk', 'external', 'safe summary'))
                ref = content_ref(self.backend, event['raw_ref']['sha256'], 'local')
                self.assertNotIn('synthetic', load_text(self.backend, ref))

                # Shutdown follows the acknowledgement in the same pipe. A clean
                # reply therefore means the plugin has handled it and saved its cursor.
                self.backend.close()
                self.assertEqual(json.loads(cursor.read_text()), {'version': 1, 'offset': len(line.encode())})
                with self.assertRaises(ProcessLookupError):
                    os.kill(pid, 0)
            finally:
                allow_ack.set()


class CloseTests(unittest.TestCase):
    """close() is bounded and never leaves a plugin process or raises at its caller."""
    FIXTURE = Path(__file__).resolve().parents[1] / 'plugin_host' / 'fixtures' / 'fake_plugin.py'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.store = ledger(self.root)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.backend = Backend(self.store, self.root, m3_config={
            'plugin_sources': {}, 'triage': None})
        self.addCleanup(self.backend.close)

    def tearDown(self):
        self.backend.close()
        self.assertEqual(self.live_fixture_pids(), [])

    def install(self, mode, *, enabled=True):
        plugins = self.root / 'plugins'
        directory = plugins / 'fixture'
        directory.mkdir(parents=True, exist_ok=True)
        script = directory / 'fake_plugin.py'
        script.write_bytes(self.FIXTURE.read_bytes())
        (directory / 'manifest.json').write_text(json.dumps({
            'id': 'fixture', 'name': 'Synthetic', 'version': '1',
            'run': [sys.executable, str(script), mode], 'activation': ['startup'],
            'events': [], 'panels': [], 'subscriptions': [], 'permissions': [], 'actions': [],
        }))
        self.backend.m3.config['plugin_dir'] = plugins
        self.backend.start()
        if enabled:
            self.enable()
        return self.backend.m3.host.connections['fixture']

    def enable(self):
        """Turn the fixture on through the API, as an owner would."""
        revision = self.store.get_plugin_access('fixture')['revision']
        status, result = self.backend.handle('patch_v1_plugins_id', {'id': 'fixture'}, {},
            {'enabled': True, 'grants': []},
            {'If-Match': f'"{revision}"', 'Idempotency-Key': f'fixture-on-{revision}'})
        self.assertEqual(status, 200)
        validate('Plugin', result)

    def dead(self, pid):
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_spawn_without_a_loop_returns_a_cancelled_future(self):
        future = self.backend.m3._spawn(asyncio.sleep(0))
        self.assertTrue(future.cancelled())

    def test_close_releases_sync_thread_waiting_for_initialize(self):
        connection = self.install('init_hang', enabled=False)
        finished = threading.Event()
        errors = []

        def enable():
            try:
                self.enable()
            except BaseException as exc:
                errors.append(exc)
            finally:
                finished.set()

        thread = threading.Thread(target=enable, name='test-plugin-enable', daemon=True)
        thread.start()
        deadline = time.monotonic() + 5
        while not connection.pending and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertTrue(connection.pending)
        pid = connection.process.pid
        self.backend.close()
        self.assertTrue(finished.wait(CLOSE_TIMEOUT), 'sync_plugin remained blocked after close')
        self.assertEqual(errors, [])
        self.dead(pid)

    def test_close_stops_a_running_plugin_gracefully(self):
        """The plugin's own I/O tasks live until the host has stopped it, so the
        shutdown reply is read. The old close() cancelled them first, which turned
        every shutdown into a 1s deadline miss followed by a kill."""
        connection = self.install('normal')
        self.wait_running(connection)
        pid = connection.process.pid
        began = time.monotonic()
        self.backend.close()
        self.assertLess(time.monotonic() - began, self.backend.m3.host.stop_timeout)
        # 'stopped' with no reason means the shutdown reply was read; 'timed_out'
        # is what the old close() produced on every call.
        self.assertEqual((connection.state, connection.reason), ('stopped', None))
        self.assertIsNotNone(connection.process.returncode)
        self.dead(pid)

    def test_close_leaves_plugin_io_tasks_alive_until_host_stops(self):
        """The old close() cancelled the pipes before asking the plugin to shut down."""
        connection = self.install('normal')
        self.wait_running(connection)
        runtime = self.backend.m3
        pid = connection.process.pid
        original = runtime.host.close
        alive = {}

        async def observing():
            alive['pipes'] = all(not task.done() for task in connection.tasks)
            await original()
        runtime.host.close = observing
        self.backend.close()
        runtime.host.close = original
        self.assertEqual(alive, {'pipes': True})
        self.dead(pid)

    def wait_running(self, connection):
        deadline = time.monotonic() + 10
        while connection.state != 'running' and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(connection.state, 'running')

    def test_close_kills_slow_plugin_and_reaps_process(self):
        """A plugin that outlives the shutdown deadline is killed and collected."""
        connection = self.install('shutdown_slow')
        self.wait_running(connection)
        self.backend.m3.host.stop_timeout = .05
        pid = connection.process.pid
        began = time.monotonic()
        self.backend.close()
        self.assertLess(time.monotonic() - began, CLOSE_TIMEOUT)
        self.dead(pid)
        self.assertEqual(connection.process.returncode, -9)
        self.assertEqual(connection.state, 'timed_out')
        self.assertTrue(connection.reaped)

    def test_close_kills_when_graceful_shutdown_exceeds_its_bound(self):
        """host.close() itself hanging is cut off at the budget, the process is killed
        and collected, and close() still returns inside CLOSE_TIMEOUT."""
        connection = self.install('normal')
        self.wait_running(connection)
        pid = connection.process.pid
        runtime = self.backend.m3

        async def stuck():
            await asyncio.sleep(60)

        with mock.patch.object(runtime.host, 'close', stuck):
            began = time.monotonic()
            with self.assertLogs('core.backend._m3_runtime', 'WARNING') as logs:
                self.backend.close()
        self.assertLess(time.monotonic() - began, CLOSE_TIMEOUT)
        self.assertTrue(any("killing: ['fixture']" in line for line in logs.output), logs.output)
        self.dead(pid)

    def test_close_kills_synchronously_when_the_loop_is_stuck(self):
        """If the loop never runs stop(), close() still kills from the caller's thread
        and returns instead of raising TimeoutError into its caller."""
        connection = self.install('normal')
        self.wait_running(connection)
        pid = connection.process.pid
        runtime = self.backend.m3
        never = concurrent.futures.Future()

        with mock.patch.object(runtime, '_spawn'), \
                mock.patch.object(asyncio, 'run_coroutine_threadsafe',
                                  lambda coro, loop: (coro.close(), never)[1]):
            began = time.monotonic()
            with self.assertLogs('core.backend._m3_runtime', 'WARNING') as logs:
                self.backend.close()
        self.assertLess(time.monotonic() - began, CLOSE_TIMEOUT * 2)
        self.assertTrue(any('did not finish (TimeoutError)' in line for line in logs.output), logs.output)
        self.assertTrue(any('fixture' in line for line in logs.output), logs.output)
        self.dead(pid)
        self.assertIsNone(runtime.loop)

    def test_close_is_idempotent(self):
        self.backend.close()
        self.backend.close()

    def test_close_signals_poll_loop_instead_of_cancelling(self):
        """A poll leaves at its safe point; cancelling it could interrupt a fork."""
        self.install('normal', enabled=False)
        runtime = self.backend.m3
        runtime._ensure_loop()
        seen = {}

        async def round_in_progress():
            seen['task'] = asyncio.current_task()
            await runtime._idle(60)

        def start_round():
            runtime._graph_task = asyncio.ensure_future(round_in_progress())

        runtime.loop.call_soon_threadsafe(start_round)
        deadline = time.monotonic() + 5
        while 'task' not in seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertIn('task', seen)
        poll = seen['task']
        began = time.monotonic()
        self.backend.close()
        self.assertLess(time.monotonic() - began, CLOSE_TIMEOUT)
        self.assertTrue(poll.done())
        self.assertFalse(poll.cancelled())
        self.assertIsNone(runtime.loop)

    def test_restart_then_close_inside_the_launch_window_leaves_nothing_behind(self):
        """The exact shape of the field failures: a backend is restarted with a plugin
        enabled and closed while the plugin is still 'initializing'."""
        self.install('normal')
        self.restart()
        connection = self.backend.m3.host.connections['fixture']
        deadline = time.monotonic() + 10
        while connection.state != 'initializing' and time.monotonic() < deadline:
            time.sleep(.0005)
        began = time.monotonic()
        self.backend.close()                         # Inside the launch window.
        self.assertLess(time.monotonic() - began, CLOSE_TIMEOUT)
        self.assertIsNone(self.backend.m3.loop)
        self.assertEqual(self.live_fixture_pids(), [])

    def test_close_does_not_spend_other_due_slots(self):
        """A scan stuck in initialize must not claim the round's other due slots once halt is set."""
        self.backend.start()
        runtime = self.backend.m3
        fake = Path(__file__).resolve().parents[1] / 'plugin_host' / 'fixtures' / 'fake_plugin.py'
        runtime.schedule_builtin.manifest['run'] = [sys.executable, str(fake), 'init_hang']
        past = schedule_rules.utc_stamp(datetime.now(UTC) - timedelta(minutes=10))
        body = {'kind': 'daily', 'schedule': '* * * * *', 'timezone': 'UTC'}
        for name in ('a', 'b', 'c'):
            runtime.plans.create(body | {'id': name}, past)
        access = self.store.get_plugin_access('schedule')
        self.store.update_plugin_access('schedule', expected_revision=access['revision'], enabled=True,
                                        grants=list(access['declared_permissions']))
        runtime._ensure_loop()
        runtime.loop.call_soon_threadsafe(runtime._start_schedule_poll)
        connection = runtime.schedule_builtin
        deadline = time.monotonic() + 5
        while not connection.pending and time.monotonic() < deadline:
            time.sleep(.005)
        self.assertEqual(connection.state, 'initializing')

        def slot_rows():
            return [tuple(row) for row in self.store._conn.execute(
                'SELECT plan_id,number,result FROM schedule_attempts ORDER BY seq')]

        def plan_rows():
            return [tuple(row) for row in self.store._conn.execute(
                'SELECT id,revision,last_confirmed_nominal_utc FROM schedule_plans ORDER BY id')]

        before = slot_rows()
        held = {row[0] for row in before}
        others = [name for name in ('a', 'b', 'c') if name not in held]
        self.assertEqual(len(held), 1)
        self.assertEqual(len(others), 2)
        plans = plan_rows()
        failures = {name: sum(row[2] in ('failed', 'ack_lost', 'exhausted') for row in before if row[0] == name)
                    for name in others}
        pid = connection.process.pid
        self.backend.close()
        after = slot_rows()
        self.assertEqual([row for row in after if row[0] in others], [])
        self.assertEqual({name: sum(row[2] in ('failed', 'ack_lost', 'exhausted') for row in after if row[0] == name)
                          for name in others}, failures)
        self.assertEqual(plan_rows(), plans)
        self.dead(pid)

    def restart(self):
        """Close and reopen the backend on the same ledger, as a service restart would."""
        self.backend.close()
        self.store.close()
        self.store = ledger(self.root)
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.root, m3_config={'plugin_sources': {}, 'triage': None})
        self.backend.m3.config['plugin_dir'] = self.root / 'plugins'
        self.addCleanup(self.backend.close)
        self.backend.start()

    def live_fixture_pids(self):
        out = subprocess.run(['ps', '-axo', 'pid,command'], capture_output=True, text=True).stdout
        return [line.split()[0] for line in out.splitlines()
                if 'fake_plugin.py' in line and str(self.root) in line]


if __name__ == '__main__':
    unittest.main()
