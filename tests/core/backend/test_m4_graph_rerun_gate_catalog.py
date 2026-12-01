"""An explicit action catalog must never acquire an implicit Graph action."""
from pathlib import Path
import tempfile
import unittest

from core.backend import Backend, graph_dispatch, ledger
from core.gate import ActionGate, GRAPH_RERUN, GRAPH_RERUN_PARAMETERS
from core.testing import TestMode, load
from core.testing.m4_graph_rerun import GraphRerun

from core.testing.safe_temp import test_directory


REQUEST = {'target': {'kind': 'plugin', 'plugin_id': 'graph'}, 'action': 'rerun_node',
           'arguments': {'project': 'synthetic', 'node': 'build',
                         'expected_status': 'rework', 'expected_attempt': 1}}


class GraphRerunCatalogTests(unittest.TestCase):
    def test_defaults_only_apply_when_catalog_is_omitted(self):
        self.assertEqual(ActionGate().evaluate(REQUEST)['outcome'], 'allow')
        other = ('plugin', 'example', 'action')
        registration = {'effect': 'external', 'outcome': 'deny', 'parameters': {'type': 'object'}}
        for catalog in ({}, {other: registration}):
            gate = ActionGate(catalog)
            self.assertEqual(gate.catalog, catalog)
            self.assertEqual(gate.evaluate(REQUEST)['outcome'], 'deny')
        explicit_graph = {GRAPH_RERUN: {'effect': 'local', 'outcome': 'deny',
                                        'parameters': GRAPH_RERUN_PARAMETERS}}
        self.assertEqual(ActionGate(explicit_graph).evaluate(REQUEST)['outcome'], 'deny')

    def test_missing_action_is_denied_before_any_dispatch_side_effect(self):
        temporary = tempfile.TemporaryDirectory(prefix='m4-catalog-deny-', dir=test_directory('/private/tmp'))
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        workspace = root / 'workspace'
        workspace.mkdir()
        config = root / 'test.json'
        config.write_text('{}', encoding='utf-8')
        mode = TestMode(load(config))
        store = ledger(root / 'data')
        self.addCleanup(store.close)
        backend = Backend(store, root / 'data', mode.connectors(store, workspace, root / 'data'),
                          m3_config={'catalog': {}})
        self.addCleanup(backend.close)
        mode.attach(backend)
        backend.m3.start()
        mode.prepare()
        fixture = GraphRerun(mode)
        cases = fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '05'})
        fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'rework'})
        case = cases['legal']
        self.assertIn('actions.invoke', store.get_plugin_access('graph')['grants'])
        graph_events = fixture.project(case) / '4.eval/control/events.jsonl'
        before_events = graph_events.read_bytes()
        before_actions = store.list_action_invocations()['items']
        verdict = backend.action_gate.evaluate(case['body'], path=('graph', 'rerun_node'),
                                               declared_effect='local')['outcome']
        try:
            status, _ = backend.handle('post_plugins_id_actions_action',
                {'id': 'graph', 'action': 'rerun_node'}, {}, case['body'],
                {'Idempotency-Key': 'explicit-catalog-deny'})
        except graph_dispatch.APIError as exc:
            status = exc.status
        self.assertTrue(fixture.settle({'op': 'm4', 'cmd': 'settle'})['idle'])
        observed = fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        counts = tuple(len(observed[key]) for key in ('starts', 'runs', 'launches'))
        self.assertEqual((status, verdict, counts), (403, 'deny', (0, 0, 0)))
        self.assertEqual(graph_events.read_bytes(), before_events)
        self.assertEqual(store.list_action_invocations()['items'], before_actions)


if __name__ == '__main__':
    unittest.main()
