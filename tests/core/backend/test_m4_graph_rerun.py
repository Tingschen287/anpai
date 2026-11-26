"""Controller reads needed to check a Graph dispatch against its real Run."""
import json
from pathlib import Path
from types import SimpleNamespace
import tempfile
import unittest
from unittest.mock import patch

from core.backend import Backend, graph_dispatch, ledger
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


if __name__ == '__main__':
    unittest.main()
