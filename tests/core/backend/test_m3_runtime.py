"""Exercise the real offline plugin through the service-owned host and ledger."""
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core.backend import Backend, ledger, seed
from core.backend.registry import validate
from core.backend.sessions import content_ref, load_text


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


if __name__ == '__main__':
    unittest.main()
