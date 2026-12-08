"""Rediscover a pending Graph rerun without the original client key."""
import unittest
from unittest.mock import patch

import test_m4_graph_rerun_recovery as prior


class RerunRediscoveryTests(unittest.TestCase):
    setUp = prior.PanelRerunRecoveryTests.setUp
    action = prior.PanelRerunRecoveryTests.action
    _timeout_after_start = prior.PanelRerunRecoveryTests._timeout_after_start

    def test_directory_offers_recovery_for_a_proven_unstarted_attempt(self):
        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit', 'actions.invoke', 'panels.update'])
        self.backend.m3.graph_builtin.manifest['run'][-1] = str(self.fixture.workspace)
        _, pending = self._timeout_after_start('directory-source')
        case = self.cases['legal']
        status, page = self.backend.handle('get_graph_nodes', {'project': case['project']}, {}, None, {})
        node = next(item for item in page['items'] if item['id'] == case['node'])
        self.assertEqual((status, node['status'], node['latest_attempt']), (200, 'running', 2))
        self.assertIs(node.get('rerun_recoverable'), True)
        self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (0, 0))
        self.assertEqual(self.store.get_action_invocation(pending['id'])['status'], 'unknown')

    def test_directory_hides_recovery_when_grant_is_revoked(self):
        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit', 'actions.invoke', 'panels.update'])
        self.backend.m3.graph_builtin.manifest['run'][-1] = str(self.fixture.workspace)
        self._timeout_after_start('directory-revoked')
        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit', 'panels.update'])
        case = self.cases['legal']
        _, page = self.backend.handle('get_graph_nodes', {'project': case['project']}, {}, None, {})
        node = next(item for item in page['items'] if item['id'] == case['node'])
        self.assertNotIn('rerun_recoverable', node)
        self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (0, 0))

    def test_directory_version_changes_when_run_is_created(self):
        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit', 'actions.invoke', 'panels.update'])
        self.backend.m3.graph_builtin.manifest['run'][-1] = str(self.fixture.workspace)
        self._timeout_after_start('directory-version')
        case = self.cases['legal']
        def page():
            return self.backend.handle('get_graph_nodes', {'project': case['project']}, {}, None, {})[1]
        before = page()
        self.assertTrue(next(item for item in before['items'] if item['id'] == case['node'])['rerun_recoverable'])
        self.assertEqual(self.action('legal', 'directory-version')[1]['status'], 'succeeded')
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        after = page()
        self.assertNotIn('rerun_recoverable', next(item for item in after['items'] if item['id'] == case['node']))
        self.assertNotEqual(before['version'], after['version'])

    def test_lookup_refuses_foreign_missing_and_unlinked_evidence(self):
        import copy
        from core.backend import graph_dispatch, graph_rerun_lookup
        _, pending = self._timeout_after_start('lookup-evidence')
        case = self.cases['legal']
        ref = {'project': case['project'], 'node': case['node']}
        root = self.fixture.project(case)
        node = graph_dispatch._controller(root, 'read-node', case['node'])['node']
        lookup = graph_rerun_lookup.find_unstarted
        self.assertEqual(lookup(self.backend, ref, 1, node)['id'], pending['id'])
        foreign = copy.deepcopy(node)
        foreign['status_history'][-1]['reason_digest']['sha256'] = '0' * 64
        self.assertIsNone(lookup(self.backend, ref, 1, foreign))
        self.assertIsNone(lookup(self.backend, ref, 2, node))
        malformed = copy.deepcopy(node)
        malformed['status_history'][-1]['actor'] = 'invalid'
        self.assertIsNone(lookup(self.backend, ref, 1, malformed))
        original = graph_rerun_lookup._receipt
        def missing(backend, action_id, stage):
            return None if stage == 'invoked' else original(backend, action_id, stage)
        with patch.object(graph_rerun_lookup, '_receipt', side_effect=missing):
            self.assertIsNone(lookup(self.backend, ref, 1, node))
        with patch.object(self.backend.dispatch_ledger, 'has_unlinked_graph_runs', return_value=True):
            self.assertIsNone(lookup(self.backend, ref, 1, node))
        with patch.object(self.backend.dispatch_ledger, 'graph_attempts',
                          return_value=[{'attempt': 2, 'event_id': 'another-start'}]):
            self.assertIsNone(lookup(self.backend, ref, 1, node))
        self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (0, 0))

    def test_new_client_key_recovers_after_service_restart(self):
        from core.backend import Backend, ledger
        from core.testing import TestMode, load
        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit', 'actions.invoke', 'panels.update'])
        _, pending = self._timeout_after_start('before-service-restart')
        before = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(before[k]) for k in ('starts', 'runs', 'launches')), (1, 0, 0))
        root = self.fixture.root
        self.backend.close()
        self.store.close()
        self.store = ledger(root / 'data')
        self.addCleanup(self.store.close)
        mode = TestMode(load(root / 'test.json'))
        self.backend = Backend(self.store, root / 'data', mode.connectors(self.store, root / 'workspace', root / 'data'))
        self.addCleanup(self.backend.close)
        mode.attach(self.backend)
        mode.prepare()
        self.backend.start()
        self.fixture.backend, self.fixture.store, self.fixture.testmode = self.backend, self.store, mode
        self.fixture.wait(lambda: self.backend.m3.graph_builtin is not None
                          and self.backend.m3.graph_builtin.state == 'running')
        self.backend.m3.graph_builtin.manifest['run'][-1] = str(self.fixture.workspace)
        case = self.cases['legal']
        _, page = self.backend.handle('get_graph_nodes', {'project': case['project']}, {}, None, {})
        node = next(item for item in page['items'] if item['id'] == case['node'])
        self.assertEqual((node['status'], node['latest_attempt'], node.get('rerun_recoverable')),
                         ('running', 2, True))
        with patch.object(self.backend.m3.host, 'request', side_effect=AssertionError('plugin repeated')):
            status, restored = self.action('legal', 'after-service-restart')
        self.assertEqual((status, restored['id'], restored['status']), (201, pending['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        after = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(after[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_new_key_reuses_confirmed_action_with_existing_run(self):
        from core.backend import graph_dispatch, graph_rerun_lookup
        _, original = self._timeout_after_start('original-confirmed')
        status, settled = self.action('legal', 'original-confirmed')
        self.assertEqual((status, settled['id'], settled['status']), (201, original['id'], 'succeeded'))
        case = self.cases['legal']
        ref = {'project': case['project'], 'node': case['node']}
        node = graph_dispatch._controller(self.fixture.project(case), 'read-node', case['node'])['node']
        action, linked = graph_rerun_lookup.find_bound(self.backend, ref, 1, node)
        self.assertEqual(action['id'], original['id'])
        self.assertIsInstance(linked['run_id'], str)
        self.assertIsNone(graph_rerun_lookup.find_unstarted(self.backend, ref, 1, node))
        status, replay = self.action('legal', 'new-after-confirmation')
        self.assertEqual((status, replay['id'], replay['status']), (201, original['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_lookup_refuses_mismatched_linked_run_evidence(self):
        import copy
        from core.backend import graph_dispatch, graph_rerun_lookup
        _, original = self._timeout_after_start('linked-evidence')
        self.assertEqual(self.action('legal', 'linked-evidence')[1]['status'], 'succeeded')
        case = self.cases['legal']
        ref = {'project': case['project'], 'node': case['node']}
        node = graph_dispatch._controller(self.fixture.project(case), 'read-node', case['node'])['node']
        action, receipt = graph_rerun_lookup.find_bound(self.backend, ref, 1, node)
        self.assertEqual(action['id'], original['id'])
        run = self.store.get_run(receipt['run_id'])
        graph = self.backend.dispatch_ledger.graph_run(receipt['run_id'])
        with patch.object(self.backend.dispatch_ledger, 'graph_run',
                          return_value={**graph, 'event_id': 'foreign-start'}):
            self.assertIsNone(graph_rerun_lookup.find_bound(self.backend, ref, 1, node))
        with patch.object(self.store, 'get_run', return_value={**run, 'executor': 'foreign-executor'}):
            self.assertIsNone(graph_rerun_lookup.find_bound(self.backend, ref, 1, node))
        # Completion may replace the reported model; the start was bound to
        # the immutable requested model in the run.created event instead.
        with patch.object(self.store, 'get_run', return_value={**run, 'model': 'reported-model'}):
            self.assertEqual(graph_rerun_lookup.find_bound(self.backend, ref, 1, node)[0]['id'], original['id'])
        foreign = copy.deepcopy(node)
        foreign['status_history'][-1]['actor']['model'] = 'foreign-model'
        self.assertIsNone(graph_rerun_lookup.find_bound(self.backend, ref, 1, foreign))
        original_receipt = graph_rerun_lookup._receipt
        def wrong_action(backend, action_id, stage):
            if stage == 'run':
                return {**receipt, 'action_id': 'foreign-action'}
            return original_receipt(backend, action_id, stage)
        with patch.object(graph_rerun_lookup, '_receipt', side_effect=wrong_action):
            self.assertIsNone(graph_rerun_lookup.find_bound(self.backend, ref, 1, node))

    def test_new_key_does_not_send_unknown_existing_run(self):
        from core.backend import dispatching
        _, original = self._timeout_after_start('unknown-original')
        with patch.object(dispatching, '_activate', side_effect=SystemExit('synthetic crash before send')):
            with self.assertRaises(SystemExit):
                self.action('legal', 'unknown-original')
        self.store.recover_interrupted()
        with patch.object(dispatching, '_activate', side_effect=AssertionError('input repeated')):
            status, replay = self.action('legal', 'unknown-new-client')
        self.assertEqual((status, replay['id'], replay['status']), (201, original['id'], 'unknown'))
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 0))

    def test_distinct_new_keys_on_two_services_do_not_duplicate_run_or_input(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from core.backend import Backend, ledger
        from core.testing import TestMode, load
        _, original = self._timeout_after_start('concurrent-original')
        root = self.fixture.root
        other_store = ledger(root / 'data')
        self.addCleanup(other_store.close)
        mode = TestMode(load(root / 'test.json'))
        other = Backend(other_store, root / 'data', mode.connectors(other_store, root / 'workspace', root / 'data'))
        self.addCleanup(other.close)
        mode.attach(other)
        other.m3.start()
        mode.prepare()
        self.fixture.wait(lambda: other.m3.graph_builtin is not None and other.m3.graph_builtin.state == 'running')
        barrier = threading.Barrier(2)
        def invoke(pair):
            backend, key = pair
            case = self.cases['legal']
            barrier.wait(timeout=5)
            return backend.handle('post_plugins_id_actions_action', {'id': 'graph', 'action': 'rerun_node'}, {},
                                  case['body'], {'Idempotency-Key': key})
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(invoke, ((self.backend, 'client-a'), (other, 'client-b'))))
        self.assertTrue(all(status == 201 and action['id'] == original['id']
                            and action['status'] in ('unknown', 'succeeded') for status, action in replies))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        for key in ('client-a', 'client-b'):
            status, replay = self.action('legal', key)
            self.assertEqual((status, replay['id'], replay['status']), (201, original['id'], 'succeeded'))
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        self.assertEqual(len(self.fixture._launches()), 1)

    def test_new_client_key_recovers_the_same_controller_attempt(self):
        _, pending = self._timeout_after_start('closed-client')
        before = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(before[k]) for k in ('starts', 'runs', 'launches')), (1, 0, 0))
        # No local click or key survives in this request. The server must find
        # the action linked to the already-started controller attempt.
        with patch.object(self.backend.m3.host, 'request', side_effect=AssertionError('plugin repeated')):
            status, restored = self.action('legal', 'new-client-key')
        self.assertEqual((status, restored['id'], restored['status']), (201, pending['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        after = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(after[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        receipt = self.backend.dispatch_ledger.graph_run(after['runs'][0]['id'])
        self.assertEqual((receipt['event_id'], receipt['attempt']),
                         (after['starts'][0]['event_id'], after['starts'][0]['attempt']))

    def test_directory_hides_recovery_when_action_gate_refuses(self):
        from core.api import APIError
        from core.gate import GRAPH_RERUN

        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit', 'actions.invoke', 'panels.update'])
        self.backend.m3.graph_builtin.manifest['run'][-1] = str(self.fixture.workspace)
        self._timeout_after_start('directory-gate-refusal')
        case = self.cases['legal']
        for outcome in ('deny', 'decision'):
            with self.subTest(outcome=outcome):
                self.backend.action_gate.set_outcome(GRAPH_RERUN, outcome)
                with self.assertRaises(APIError) as refused:
                    self.action('legal', 'directory-gate-' + outcome)
                self.assertEqual((refused.exception.status, refused.exception.code), (403, 'FORBIDDEN'))
                _, page = self.backend.handle('get_graph_nodes', {'project': case['project']}, {}, None, {})
                node = next(item for item in page['items'] if item['id'] == case['node'])
                self.assertNotIn('rerun_recoverable', node)
        self.backend.action_gate.set_outcome(GRAPH_RERUN, 'allow')
        _, page = self.backend.handle('get_graph_nodes', {'project': case['project']}, {}, None, {})
        node = next(item for item in page['items'] if item['id'] == case['node'])
        self.assertIs(node.get('rerun_recoverable'), True)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 0, 0))
