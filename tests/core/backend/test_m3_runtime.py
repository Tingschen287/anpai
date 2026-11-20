"""Exercise the real offline plugin through the service-owned host and ledger."""
import json
import os
import shutil
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from core.backend import Backend, ledger, seed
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
        self.backend.start()

    def wait_for(self, check):
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            value = check()
            if value:
                return value
            time.sleep(.02)
        self.fail('timed out waiting for plugin event')

    def test_source_start_copies_only_plugin_release_files(self):
        original_copytree = shutil.copytree
        snapshot = self.root / 'source-with-private-files'

        def copy_with_private_files(source, destination, **kwargs):
            original_copytree(source, snapshot)
            (snapshot / 'credentials.json').write_text('{"app_key":"synthetic-key"}')
            (snapshot / 'm3.json').write_text('{"secrets":["synthetic-key"]}')
            return original_copytree(snapshot, destination, **kwargs)

        with mock.patch('core.backend._m3_runtime.shutil.copytree', side_effect=copy_with_private_files):
            self.backend.m3.start()
        copied = self.root / 'plugins' / 'dingtalk'
        self.assertEqual({path.name for path in copied.iterdir()},
                         {'manifest.json', 'mapping.py', 'plugin.py', 'upstream.py', 'synthetic.ndjson'})
        self.assertFalse((copied / 'credentials.json').exists())
        self.assertFalse((copied / 'm3.json').exists())

    def test_offline_plugin_requires_grant_and_commits_before_cursor(self):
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
