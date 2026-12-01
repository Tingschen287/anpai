"""Regression tests for the M5 observer and authenticated plugin receipts."""
import asyncio
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from core.backend import Backend, ledger, seed
from core.store import StoreError
from core.testing import TestMode, load
from core.testing.m5_control import M5Control


class ObserverTests(unittest.TestCase):
    def test_older_test_fixture_can_clean_up_without_an_observer(self):
        original_rmdir = os.rmdir
        with TemporaryDirectory(dir='/tmp') as directory:
            root = Path(directory)
            data = root / 'data'
            config = root / 'test.json'
            config.write_text('{}', encoding='utf-8')
            (root / 'workspace').mkdir()
            mode = TestMode(load(config))
            store = ledger(data)
            backend = Backend(store, data, mode.connectors(store, root / 'workspace', data))
            self.addCleanup(mode.close)
            try:
                mode.attach(backend)
                self.assertIs(os.rmdir, original_rmdir)
            finally:
                backend.close()
                store.close()

    def test_explicit_observer_releases_hooks_and_keeps_cursor_on_restart(self):
        original_rmdir = os.rmdir
        root = Path(self.enterContext(TemporaryDirectory(dir='/tmp'))).resolve()
        data = root / 'data'
        state = data / 'run/test'
        state.mkdir(parents=True)
        exports = root / 'exports'
        exports.mkdir()
        backend = SimpleNamespace(data_dir=data, store=None)
        previous = []
        for fixture_root in (str(root), None):
            control = M5Control(backend, fixture_root, state)
            try:
                # The second start resumes the previous cursor without an explicit root.
                self.assertIsNot(os.rmdir, original_rmdir)
                observe = {'cmd': 'observe', 'channel': 'fs', 'root': str(exports)}
                self.assertEqual(control.handle(observe)['records'], previous)
                self.assertTrue(control.handle({'cmd': 'probe', 'root': str(exports)})['hit'])
                records = control.handle(observe)['records']
                self.assertEqual(records[:len(previous)], previous)
                self.assertGreater(len(records), len(previous))
                previous = records
            finally:
                control.close()
            self.assertIs(os.rmdir, original_rmdir)


class PluginReceiptTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        store = self.store = ledger(root)
        self.addCleanup(store.close)
        store.register_principal('local', 'human', 'mac_signed')
        store.register_principal('plugin:fixture', 'plugin', 'stdio')
        self.backend = Backend(store, root, m3_config={'plugin_sources': {'fixture': ['synthetic']}})
        self.addCleanup(self.backend.close)
        runtime = self.backend.m3
        # Run the normal backend wiring without background plugin launch.
        with patch.object(runtime, 'start'):
            self.backend.start()
        runtime.host.connections['fixture'] = SimpleNamespace(process=None, manifest={
            'id': 'fixture', 'events': ['synthetic'], 'permissions': ['events.emit'], 'panels': []})
        store.register_plugin('fixture', 'a' * 64, enabled=True, declared_permissions=['events.emit'])
        store.update_plugin_access('fixture', expected_revision=1, grants=['events.emit'])
        store.create_bot('worker', 'fixture', seed.DEFAULT)
        line = {'name': 'fixture', 'lead_bot': 'worker', 'handbook_dir': 'fixture',
                'schedule': '0 1 * * *', 'trust': 'owner', 'inputs': {'version': 1, 'rules': [
                    {'match': {'source': 'synthetic'}, 'route': 'list'}]}}
        self.line = self.backend.handle('post_lines', {}, {}, line, {'Idempotency-Key': 'line'})[1]

    def emit(self, **context):
        runtime = self.backend.m3
        params = {'source': 'synthetic', 'sender_id': 'fixture', 'dedupe_key': 'one',
                  'raw_text': 'Synthetic event', **context}
        return asyncio.run(runtime.host.handlers['event.emit']('fixture', params, runtime.authorize('fixture')))

    def tasks(self):
        return self.backend.handle('get_tasks', {}, {}, None, {})[1]['items']

    def test_plugin_event_creates_one_line_task_across_replay(self):
        for _ in range(2):
            self.assertEqual(self.emit(), {'accepted': True})
        self.assertEqual(len(self.store.list_events()['items']), 1)
        tasks = self.tasks()
        self.assertEqual([(t['line_id'], t['owner_bot'], t['graph_ref']) for t in tasks],
                         [(self.line['id'], 'worker', None)])

    def test_plugin_receipt_and_line_task_share_the_intake_transaction(self):
        with patch.object(self.store, 'create_task', side_effect=StoreError('CONFLICT')):
            with self.assertRaisesRegex(StoreError, 'CONFLICT'):
                self.emit(group_id='group', thread_id='thread')
        self.assertEqual(self.store.list_events()['items'], [])
        self.assertEqual(self.tasks(), [])
        self.assertEqual(self.emit(group_id='group', thread_id='thread'), {'accepted': True})
        events = self.store.list_events()['items']
        self.assertEqual(len(events), 1)
        self.assertEqual(self.backend.m3.bindings.ledger.source_plugin(events[0]['id']), 'fixture')
        self.assertEqual(len(self.tasks()), 1)
