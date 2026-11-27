"""Exercise the real offline plugin through the service-owned host and ledger."""
import asyncio
import concurrent.futures
import gc
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from core.backend import Backend, ledger, seed
from core.backend._m3_runtime import CLOSE_TIMEOUT
from core.backend.registry import validate
from core.backend.sessions import content_ref, load_text
from core.plugin_host import PluginHost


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

    def wait_for(self, check):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(.02)
        self.fail('timed out waiting for plugin event')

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
        self.store.update_plugin_access('dingtalk', expected_revision=access['revision'],
                                        enabled=True, grants=['events.emit'])
        self.backend.m3.sync_plugin('dingtalk')
        self.assertEqual(self.backend.m3.host.status('dingtalk')['state'], 'running')
        pid = self.backend.m3.host.status('dingtalk')['pid']
        directory = self.root / 'plugins' / 'dingtalk'
        record = {'message_id': 'm1', 'sender_id': 'u1', 'text': 'password=synthetic'}
        with (directory / 'synthetic.ndjson').open('a', encoding='utf-8') as stream:
            stream.write(json.dumps(record) + '\n')

        event = self.wait_for(lambda: next((item for item in self.store.list_events()['items']
                                            if item['route'] == 'list'), None))
        self.wait_for(lambda: (directory / 'data' / 'cursor.json').exists())
        self.assertEqual((event['source'], event['trust'], event['triage']['summary']),
                         ('dingtalk', 'external', 'safe summary'))
        ref = content_ref(self.backend, event['raw_ref']['sha256'], 'local')
        self.assertNotIn('synthetic', load_text(self.backend, ref))
        self.backend.close()
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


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

    def install(self, mode, *, enabled=True):
        plugins = self.root / 'plugins'
        directory = plugins / 'fixture'
        directory.mkdir(parents=True, exist_ok=True)
        (directory / 'manifest.json').write_text(json.dumps({
            'id': 'fixture', 'name': 'Synthetic', 'version': '1',
            'run': [sys.executable, str(self.FIXTURE), mode], 'activation': ['startup'],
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

    def test_close_while_plugin_is_still_launching_is_bounded_and_reaps_it(self):
        """Root cause: a cancel landing inside create_subprocess_exec deadlocks asyncio's
        own teardown, so close() must not cancel the launch and must still reap it."""
        self.install('normal', enabled=False)
        runtime = self.backend.m3
        original = PluginHost.start
        release = threading.Event()
        entered = threading.Event()

        async def slow_start(self_, plugin_id):
            # Hold the launch open past close()'s grace, like a slow fork, without
            # blocking the loop thread (a real fork releases the GIL but not the loop).
            entered.set()
            await asyncio.to_thread(release.wait, 10)
            return await original(self_, plugin_id)

        with mock.patch.object(PluginHost, 'start', slow_start):
            # The owner enables the plugin from a request thread; its launch then hangs.
            threading.Thread(target=self.enable, daemon=True).start()
            self.assertTrue(entered.wait(5))
            began = time.monotonic()
            with self.assertLogs('core.backend._m3_runtime', 'WARNING') as logs:
                self.backend.close()   # Returns although the launch never landed.
            release.set()
        self.assertLess(time.monotonic() - began, CLOSE_TIMEOUT)
        self.assertTrue(any('did not settle' in line for line in logs.output), logs.output)
        self.assertIsNone(runtime.loop)
        self.assertTrue(runtime.thread is None or not runtime.thread.is_alive())
        self.assertTrue(all(task.done() for c in runtime.host.connections.values()
                            for task in c.tasks))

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

    def test_close_leaves_tasks_it_does_not_own_alone(self):
        """close() cancels only what the runtime submitted. A coroutine another caller
        put on the loop, and the plugin's own pipe tasks, are still alive when the host
        stops the plugin. The old close() cancelled every task it saw first."""
        connection = self.install('normal')
        self.wait_running(connection)
        runtime = self.backend.m3
        pid = connection.process.pid
        bystander = asyncio.run_coroutine_threadsafe(asyncio.sleep(60), runtime.loop)
        original = runtime.host.close
        alive = {}

        async def observing():
            alive['bystander'] = not bystander.done()
            alive['pipes'] = all(not task.done() for task in connection.tasks)
            await original()
        runtime.host.close = observing
        self.backend.close()
        # The bystander is left pending on purpose and goes down with the loop. Collect
        # it now so asyncio's "Task was destroyed" line lands here, not in a later test.
        gc.collect()
        runtime.host.close = original
        self.assertEqual(alive, {'bystander': True, 'pipes': True})
        self.dead(pid)

    def wait_running(self, connection):
        deadline = time.monotonic() + 10
        while connection.state != 'running' and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(connection.state, 'running')

    def test_close_kills_plugin_that_ignores_shutdown_and_returns(self):
        """Graceful shutdown is bounded: a plugin that never answers is killed, not waited for."""
        connection = self.install('shutdown_hang')
        self.wait_running(connection)
        pid = connection.process.pid
        began = time.monotonic()
        self.backend.close()
        self.assertLess(time.monotonic() - began, CLOSE_TIMEOUT)
        self.dead(pid)
        self.assertIsNotNone(connection.process.returncode)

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

    def test_close_never_cancels_a_poll_loop_that_may_be_forking(self):
        """The poll loops launch plugins themselves (host.start), so one cancelled at the
        wrong moment is the same deadlock. close() asks it to leave instead, and the loop
        finishes the round it is in: a task awaiting a launch is left alone and bounded."""
        self.install('normal', enabled=False)
        runtime = self.backend.m3
        runtime._ensure_loop()       # Nothing is enabled, so start() never opened a loop.
        seen = {}

        async def round_in_progress():
            # Stands in for `await self.host.start(...)`: uninterruptible while it runs.
            seen['task'] = asyncio.current_task()
            await asyncio.Event().wait()

        async def start_round():
            runtime._graph_task = asyncio.ensure_future(round_in_progress())
            await asyncio.Event().wait()     # Keeps the round "in flight" for the test.

        asyncio.run_coroutine_threadsafe(start_round(), runtime.loop)
        deadline = time.monotonic() + 5
        while 'task' not in seen and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertIn('task', seen)
        poll = seen['task']
        began = time.monotonic()
        with self.assertLogs('core.backend._m3_runtime', 'WARNING') as logs:
            self.backend.close()
        self.assertLess(time.monotonic() - began, CLOSE_TIMEOUT)
        self.assertFalse(poll.cancelled())             # Asked to leave, not cancelled.
        self.assertTrue(any('did not settle' in line for line in logs.output), logs.output)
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
