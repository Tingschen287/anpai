"""Controller reads needed to check a Graph dispatch against its real Run."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.backend import Backend, _m3_runtime, graph_dispatch, ledger
from core.store import Store, StoreError
from core.testing import TestMode, load
from core.testing.m4_graph_dispatch import GraphDispatch


class GraphRerunReadTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='m4-rerun-read-', dir='/private/tmp')
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / 'workspace'
        workspace.mkdir()
        config = root / 'test.json'
        config.write_text('{}', encoding='utf-8')
        mode = TestMode(load(config))
        self.store = ledger(root / 'data')
        self.addCleanup(self.store.close)
        connectors = mode.connectors(self.store, workspace, root / 'data')
        self.backend = Backend(self.store, root / 'data', connectors)
        self.addCleanup(self.backend.close)
        mode.attach(self.backend)
        self.backend.m3.start()
        mode.prepare()
        self.fixture = GraphDispatch(mode)
        self.cases = self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '03'})

    def test_real_next_node_events_and_run_agree(self):
        case = self.cases['legal']
        root = self.fixture.projects[case['project']]
        self.assertIn(case['node'], [row['id'] for row in graph_dispatch._controller(root, 'next')])
        status, response = self.backend.handle(
            'post_task_dispatch', {'id': case['task']}, {}, case['body'],
            {'Idempotency-Key': 'rerun-read-check', **case['headers']})
        self.assertEqual(status, 201)
        self.assertEqual(self.fixture.settle({'op': 'm4', 'cmd': 'settle'}), {'idle': True})
        run = response['run']
        receipt = self.backend.dispatch_ledger.graph_run(run['id'])
        self.assertNotIn(case['node'], [row['id'] for row in graph_dispatch._controller(root, 'next')])
        node = graph_dispatch._controller(root, 'read-node', case['node'])['node']
        self.assertEqual((node['id'], node['status'], node['attempts'][-1]['attempt']),
                         (case['node'], 'running', receipt['attempt']))
        events = graph_dispatch._controller(root, 'read-events', '--limit', '500')['events']
        starts = [row for row in events if row['event_type'] == 'node_started'
                  and row['node_id'] == case['node']]
        self.assertEqual(len(starts), 1)
        self.assertEqual((starts[0]['event_id'], starts[0]['attempt'], starts[0]['actor']['id']),
                         (receipt['event_id'], receipt['attempt'], run['executor']))
        self.assertEqual(self.backend.store.get_run(run['id'])['task_id'], case['task'])

    def test_list_response_is_not_accepted_for_other_commands(self):
        response = SimpleNamespace(returncode=0, stdout=json.dumps({'ok': True, 'result': []}).encode())
        with patch.object(graph_dispatch.subprocess, 'run', return_value=response):
            with self.assertRaises(ValueError):
                graph_dispatch._controller(Path('/private/tmp'), 'read-node', 'build')


class LocalActionStoreTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory(prefix='m4-local-action-', dir='/private/tmp')
        self.addCleanup(temporary.cleanup)
        self.store = Store(Path(temporary.name) / 'ledger.db')
        self.addCleanup(self.store.close)
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_plugin('graph', 'a' * 64)

    def action(self, name, *, effect='local', status='queued', shadow=False):
        return self.store.create_action_invocation(
            name, 'owner', {'kind': 'plugin', 'plugin_id': 'graph'}, 'rerun_node', {},
            effect=effect, outcome='allow', status=status, shadow=shadow)

    def test_start_records_a_second_gate_check_and_executed_atomically(self):
        self.action('one')
        running = self.store.start_local_action('one')
        self.assertEqual((running['status'], running['executed'], running['shadow']), ('running', 1, 0))
        self.assertEqual([(check['outcome'], check['shadow']) for check in running['checks']],
                         [('allow', 0), ('allow', 0)])
        with self.assertRaises(StoreError):
            self.store.start_local_action('one')
        self.assertEqual(self.store.get_action_invocation('one'), running)
        finished = self.store.record_gate_check('one', 'allow', shadow=False, status='succeeded')
        self.assertEqual((finished['status'], finished['executed']), ('succeeded', 1))

    def test_start_refuses_shadow_and_missing_invocations_without_writes(self):
        shadow = self.action('shadow', effect='external', status='shadowed', shadow=True)
        for action_id in ('shadow', 'missing'):
            with self.subTest(action_id=action_id), self.assertRaises(StoreError):
                self.store.start_local_action(action_id)
        self.assertEqual(self.store.get_action_invocation('shadow'), shadow)

    def test_only_one_concurrent_start_claim_succeeds(self):
        self.action('race')
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait(timeout=5)
            try:
                return self.store.start_local_action('race')['status']
            except StoreError:
                return 'rejected'

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: claim(), range(2)))
        self.assertCountEqual(results, ['running', 'rejected'])
        self.assertEqual(len(self.store.get_action_invocation('race')['checks']), 2)


class GraphUpgradeTests(unittest.TestCase):
    def test_same_release_does_not_change_access_revision_on_restart(self):
        with tempfile.TemporaryDirectory(prefix='m4-graph-restart-', dir='/private/tmp') as temporary:
            data = Path(temporary) / 'data'
            store = ledger(data)
            self.addCleanup(store.close)
            first = Backend(store, data)
            first.m3.start()
            before = store.get_plugin_access('graph')
            first.close()
            second = Backend(store, data)
            self.addCleanup(second.close)
            second.m3.start()
            self.assertEqual(store.get_plugin_access('graph'), before)

    def test_known_release_upgrades_and_unknown_entry_is_untouched(self):
        with tempfile.TemporaryDirectory(prefix='m4-graph-upgrade-', dir='/private/tmp') as temporary:
            root = Path(temporary)
            source, installed = root / 'source', root / 'installed'
            source.mkdir()
            installed.mkdir()
            old = {'manifest.json': b'known old manifest', 'plugin.py': b'known old entry'}
            new = {'manifest.json': b'new manifest', 'plugin.py': b'new entry'}
            hashes = {name: hashlib.sha256(content).hexdigest() for name, content in old.items()}
            for name in old:
                (source / name).write_bytes(new[name])
                (installed / name).write_bytes(old[name])
            with patch.dict(_m3_runtime._CURRENT_GRAPH, hashes):
                (installed / 'plugin.py').write_bytes(b'unknown entry')
                self.assertFalse(_m3_runtime._stage_graph(source, installed))
                self.assertEqual((installed / 'manifest.json').read_bytes(), old['manifest.json'])
                self.assertEqual((installed / 'plugin.py').read_bytes(), b'unknown entry')
                (installed / 'plugin.py').write_bytes(old['plugin.py'])
                self.assertTrue(_m3_runtime._stage_graph(source, installed))
                self.assertEqual({name: (installed / name).read_bytes() for name in new}, new)


if __name__ == '__main__':
    unittest.main()
