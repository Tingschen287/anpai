"""Real Graph controller and backend dispatch with isolated, synthetic projects."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, graph_dispatch, ledger
from core.backend.events import rows
from core.store.dispatch import DispatchLedger
from core.testing import TestMode, load
from core.testing.m4_graph_dispatch import GraphDispatch
from core.testing.m4_graph_ready import control, write


class GraphDispatchTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix='m4-dispatch-', dir='/private/tmp')
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.workspace = self.root / 'workspace'
        self.workspace.mkdir()
        config = self.root / 'test.json'
        config.write_text('{}', encoding='utf-8')
        self.testmode = TestMode(load(config))
        self.store = ledger(self.root / 'data')
        self.addCleanup(self.store.close)
        connectors = self.testmode.connectors(self.store, self.workspace, self.root / 'data')
        self.backend = Backend(self.store, self.root / 'data', connectors)
        self.addCleanup(self.backend.close)
        self.testmode.attach(self.backend)
        self.backend.m3.start()
        self.testmode.prepare()
        self.fixture = GraphDispatch(self.testmode)
        self.cases = self.fixture.setup({'op': 'm4', 'cmd': 'setup', 'point': '03'})

    def dispatch(self, name, key):
        case = self.cases[name]
        return self.backend.handle('post_task_dispatch', {'id': case['task']}, {}, case['body'],
                                   {'Idempotency-Key': key, **case['headers']})

    def observation(self, name):
        self.assertEqual(self.fixture.settle({'op': 'm4', 'cmd': 'settle'}), {'idle': True})
        return self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': name})['observation']

    def assert_no_effects(self, name):
        observed = self.observation(name)
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (0, 0, 0))

    def test_waiting_and_unauthorized_hit_distinct_real_guards(self):
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            status, _ = self.dispatch('waiting', 'waiting')
            self.assertEqual(status, 409)
            self.assertTrue(any(call.args[1] == 'start' for call in controller.call_args_list))
        self.assert_no_effects('waiting')
        with patch.object(graph_dispatch, '_controller', wraps=graph_dispatch._controller) as controller:
            with self.assertRaises(APIError) as denied:
                self.dispatch('unauthorized', 'unauthorized')
            self.assertEqual(denied.exception.status, 403)
            controller.assert_not_called()
        self.assert_no_effects('unauthorized')
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(self.dispatch('legal', 'legal')[0], 201)
        self.assertEqual(len(self.observation('legal')['launches']), 1)

    def test_concurrent_replay_binds_actual_controller_start_and_fake_process(self):
        barrier = threading.Barrier(2)

        def send():
            barrier.wait(timeout=5)
            return self.dispatch('legal', 'same-key')

        with ThreadPoolExecutor(max_workers=2) as pool:
            a, b = [future.result(timeout=30) for future in (pool.submit(send), pool.submit(send))]
        self.assertEqual(a, b)
        self.assertEqual(a[0], 201)
        observed = self.observation('legal')
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))
        start, run, launch = (observed[key][0] for key in ('starts', 'runs', 'launches'))
        self.assertLess(start['order'], launch['order'])
        expected = ('dispatch-right', 'build', 1)
        for row in (start, run, launch):
            self.assertEqual(tuple(row[key] for key in ('project', 'node', 'attempt')), expected)
        self.assertEqual(launch['run_id'], run['id'])
        self.assertEqual(self.store.get_run(run['id'])['task_id'], self.cases['legal']['task'])
        receipt = self.backend.dispatch_ledger.graph_run(run['id'])
        self.assertEqual(receipt['event_id'], start['event_id'])
        reopened = ledger(self.root / 'data')
        try:
            self.assertEqual(DispatchLedger(reopened).graph_run(run['id']), receipt)
            self.assertIsNone(DispatchLedger(reopened).graph_run('missing-run'))
        finally:
            reopened.close()
        actual = control(self.fixture.projects['dispatch-right'], 'read-events')['events']
        self.assertEqual([row['event_id'] for row in actual if row['event_type'] == 'node_started'],
                         [start['event_id']])
        self.assertEqual(self.dispatch('legal', 'same-key'), a)
        self.assertEqual(self.dispatch('legal', 'different-key')[0], 409)
        self.assertEqual(len(self.observation('legal')['starts']), 1)

    def test_start_failure_creates_no_session_run_or_process_and_new_key_can_succeed(self):
        before = rows(self.store, 'SELECT id FROM sessions')
        original = graph_dispatch._controller

        def fail_start(root, *args):
            if args[0] == 'start':
                raise ValueError('synthetic controller rejection')
            return original(root, *args)

        with patch.object(graph_dispatch, '_controller', side_effect=fail_start):
            self.assertEqual(self.dispatch('legal', 'failed-start')[0], 409)
        self.assert_no_effects('legal')
        self.assertEqual(rows(self.store, 'SELECT id FROM sessions'), before)
        self.assertEqual(self.dispatch('legal', 'failed-start')[0], 409)
        self.assertEqual(self.dispatch('legal', 'new-key')[0], 201)
        self.assertEqual(len(self.observation('legal')['starts']), 1)

    def test_bad_project_binding_and_disabled_graph_fail_closed(self):
        connection = self.backend.m3.graph_builtin
        config = connection.cwd / 'projects.json'
        original = json.loads(config.read_text())
        link = self.workspace / 'symlinked-project'
        link.symlink_to(self.fixture.projects['dispatch-right'], target_is_directory=True)
        cases = [
            {'dispatch-right': '../outside'},
            {'dispatch-right': 'symlinked-project'},
            {'dispatch-right': 'm4-dispatch/dispatch-left'},
            {'dispatch-left': 'm4-dispatch/dispatch-left', 'dispatch-right': 'm4-dispatch/dispatch-left'},
        ]
        for index, binding in enumerate(cases):
            with self.subTest(binding=index):
                write(config.parent, config.name, json.dumps(binding))
                self.assertEqual(self.dispatch('legal', 'bad-' + str(index))[0], 409)
                self.assert_no_effects('legal')
        write(config.parent, config.name, json.dumps(original))
        access = self.store.get_plugin_access('graph')
        self.backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {},
                            {'enabled': False, 'grants': access['grants']},
                            {'If-Match': f'"{access["revision"]}"', 'Idempotency-Key': 'disable-graph'})
        self.assertEqual(self.dispatch('legal', 'disabled')[0], 409)
        self.assert_no_effects('legal')
        access = self.store.get_plugin_access('graph')
        self.backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {},
                            {'enabled': True, 'grants': access['grants']},
                            {'If-Match': f'"{access["revision"]}"', 'Idempotency-Key': 'enable-graph'})
        self.assertEqual(self.dispatch('legal', 'enabled')[0], 201)
        self.assertEqual(len(self.observation('legal')['starts']), 1)

    def test_legacy_run_entry_also_requires_a_real_start(self):
        _, bots = self.backend.handle('get_bots', {}, {}, None, {})
        worker = next(bot for bot in bots['items'] if bot['name'] == 'graph-worker')
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': worker['studio']},
                                    'legacy-session')

        def run_input(name):
            case = self.cases[name]
            return {'task_id': case['task'], 'task_revision': case['body']['task_revision'],
                    'executor': worker['id'], 'bot_version': worker['version'], 'session_id': session['id'],
                    'model': 'fixture-model', 'effort': 'low'}

        with self.assertRaises(APIError) as denied:
            self.backend.handle('post_runs', {}, {}, run_input('waiting'), {'Idempotency-Key': 'legacy-wait'})
        self.assertEqual(denied.exception.status, 409)
        self.assert_no_effects('waiting')
        task_before = self.store.get_task(self.cases['legal']['task'])
        barrier = threading.Barrier(2)

        def send():
            barrier.wait(timeout=5)
            return self.backend.handle('post_runs', {}, {}, run_input('legal'),
                                       {'Idempotency-Key': 'legacy-legal'})

        with ThreadPoolExecutor(max_workers=2) as pool:
            result, replay = [future.result(timeout=30) for future in (pool.submit(send), pool.submit(send))]
        self.assertEqual(result, replay)
        status, run = result
        self.assertEqual(status, 201)
        observed = self.observation('legal')
        self.assertEqual(tuple(len(observed[key]) for key in ('starts', 'runs', 'launches')), (1, 1, 1))
        self.assertEqual(observed['runs'][0]['id'], run['id'])
        self.assertEqual(observed['launches'][0]['run_id'], run['id'])
        self.assertEqual(self.store.get_task(task_before['id']), task_before)


if __name__ == '__main__':
    unittest.main()
