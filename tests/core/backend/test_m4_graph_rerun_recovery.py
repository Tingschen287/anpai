"""Recovery of a panel rerun after an uncertain controller read."""
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import graph_dispatch
import test_m4_graph_rerun as rerun_tests


class PanelRerunRecoveryTests(unittest.TestCase):
    setUp = rerun_tests.GraphRerunActionTests.setUp
    action = rerun_tests.GraphRerunActionTests.action

    def test_read_timeout_after_start_reuses_the_original_attempt(self):
        original = graph_dispatch._controller
        started = []
        injected = []

        def fail_first_read_after_start(root, *args, **kwargs):
            if args[0] == 'read-node' and started and not injected:
                injected.append(True)
                raise TimeoutError('synthetic post-start read timeout')
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                started.append(result)
            return result

        with patch.object(graph_dispatch, '_controller', side_effect=fail_first_read_after_start):
            try:
                response = self.action('legal', 'post-start-timeout')
            except APIError:
                response = None
        self.assertTrue(injected)
        actions = self.store.list_action_invocations()['items']
        pending = next(item for item in actions if item['action'] == 'rerun_node')
        before = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(before[k]) for k in ('starts', 'runs', 'launches')), (1, 0, 0))
        self.assertEqual(pending['status'], 'unknown')
        self.assertEqual(response, (201, pending))
        _, pending_view = self.backend.handle('get_action_invocation', {'id': pending['id']}, {}, None, {})
        self.assertEqual(pending_view, pending)
        status, recovered = self.action('legal', 'post-start-timeout')
        self.assertEqual((status, recovered['id'], recovered['status']), (201, pending['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        after = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(after[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        from core.testing.m4_graph_ready import control
        import hashlib
        case = self.cases['legal']
        node = control(self.fixture.project(case), 'read-node', case['node'])['node']
        event = node['status_history'][-1]
        reason = 'anpai-graph-rerun:' + pending['id']
        self.assertEqual(event['reason_digest']['sha256'], hashlib.sha256(reason.encode()).hexdigest())
        receipt = self.backend.dispatch_ledger.graph_run(after['runs'][0]['id'])
        self.assertEqual((receipt['attempt'], receipt['event_id']),
                         (after['starts'][0]['attempt'], after['starts'][0]['event_id']))
        self.assertEqual(self.action('legal', 'post-start-timeout'), (status, recovered))

    def _timeout_after_start(self, key):
        original = graph_dispatch._controller
        started = []
        def fail_read(root, *args, **kwargs):
            if args[0] == 'read-node' and started:
                raise TimeoutError('synthetic read outage')
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                started.append(result)
            return result
        with patch.object(graph_dispatch, '_controller', side_effect=fail_read):
            result = self.action('legal', key)
        self.assertEqual(result[1]['status'], 'unknown')
        return result

    def test_controller_outage_and_unmatching_receipt_stay_unknown(self):
        import copy
        _, pending = self._timeout_after_start('unknown-controller')
        with patch.object(graph_dispatch, '_controller', side_effect=OSError('synthetic outage')):
            status, offline = self.action('legal', 'unknown-controller')
        self.assertEqual((status, offline['id'], offline['status']), (201, pending['id'], 'unknown'))
        original = graph_dispatch._controller
        calls = []
        def different_owner(root, *args, **kwargs):
            calls.append(args[0])
            result = original(root, *args, **kwargs)
            if args[0] == 'read-node':
                result = copy.deepcopy(result)
                result['node']['status_history'][-1]['actor']['id'] = 'fixture-other'
            return result
        with patch.object(graph_dispatch, '_controller', side_effect=different_owner):
            status, mismatch = self.action('legal', 'unknown-controller')
        self.assertEqual((status, mismatch['id'], mismatch['status']), (201, pending['id'], 'unknown'))
        self.assertNotIn('start', calls)
        self.assertEqual(self.fixture._runs(), [])
        self.assertEqual(self.fixture._launches(), [])
        status, recovered = self.action('legal', 'unknown-controller')
        self.assertEqual((status, recovered['id'], recovered['status']), (201, pending['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_lost_start_reply_recovers_after_service_restart(self):
        from core.backend import Backend, ledger
        from core.testing import TestMode, load
        root = self.fixture.root
        original = graph_dispatch._controller
        def lose_reply(project, *args, **kwargs):
            result = original(project, *args, **kwargs)
            if args[0] == 'start':
                raise TimeoutError('synthetic lost start reply')
            return result
        with patch.object(graph_dispatch, '_controller', side_effect=lose_reply):
            status, pending = self.action('legal', 'restart-after-start')
        self.assertEqual((status, pending['status']), (201, 'unknown'))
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
        status, recovered = self.action('legal', 'restart-after-start')
        self.assertEqual((status, recovered['id'], recovered['status']), (201, pending['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        _, view = self.backend.handle('get_action_invocation', {'id': pending['id']}, {}, None, {})
        self.assertEqual(view, recovered)

    def test_unknown_launch_is_never_sent_again(self):
        from core.backend import dispatching
        activate = dispatching._activate
        def lose_handoff(backend, pending):
            activate(backend, pending)
            raise RuntimeError('synthetic lost launch result')
        with patch.object(dispatching, '_activate', side_effect=lose_handoff):
            with self.assertRaises(APIError) as error:
                self.action('legal', 'unknown-launch')
        self.assertEqual((error.exception.status, error.exception.code), (409, 'GRAPH_RERUN_UNCONFIRMED'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        status, pending = self.action('legal', 'unknown-launch')
        self.assertEqual((status, pending['status']), (201, 'unknown'))
        status, again = self.action('legal', 'unknown-launch')
        self.assertEqual(again, pending)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        self.assertEqual(len(self.fixture._launches()), 1)

    def test_crash_after_run_commit_never_replays_unknown_input(self):
        from core.backend import dispatching
        with patch.object(dispatching, '_activate', side_effect=SystemExit('synthetic crash before input')):
            with self.assertRaises(SystemExit):
                self.action('legal', 'crash-after-run-commit')
        self.store.recover_interrupted()
        status, pending = self.action('legal', 'crash-after-run-commit')
        self.assertEqual((status, pending['status']), (201, 'unknown'))
        self.assertEqual(self.action('legal', 'crash-after-run-commit'), (status, pending))
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 0))
        self.assertEqual(self.fixture._launches(), [])

    def test_concurrent_recovery_uses_one_run_and_launch(self):
        from concurrent.futures import ThreadPoolExecutor
        _, pending = self._timeout_after_start('concurrent-recovery')
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda _: self.action('legal', 'concurrent-recovery'), range(2)))
        self.assertEqual(replies[0], replies[1])
        self.assertEqual((replies[0][1]['id'], replies[0][1]['status']), (pending['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_revoked_task_supervision_blocks_recovery(self):
        from core.store import StoreError
        self._timeout_after_start('revoked-task')
        with patch.object(self.store, 'require_task_supervisor', side_effect=StoreError('FORBIDDEN')):
            with self.assertRaises(APIError) as error:
                self.action('legal', 'revoked-task')
        self.assertEqual(error.exception.status, 403)
        self.assertEqual(self.fixture._runs(), [])
        self.assertEqual(self.fixture._launches(), [])

    def test_revoked_permission_blocks_recovery(self):
        self._timeout_after_start('revoked-recovery')
        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit'])
        with self.assertRaises(APIError) as error:
            self.action('legal', 'revoked-recovery')
        self.assertEqual(error.exception.status, 403)
        self.assertEqual(self.fixture._runs(), [])
        self.assertEqual(self.fixture._launches(), [])

    def test_expired_handoff_lease_can_recover_the_original_start(self):
        from core.backend.sessions import now
        original = graph_dispatch._controller
        renew = self.store.renew_lease
        handles = []
        def capture(resource, lease_id, generation, expires_at, **kwargs):
            handles.append((resource, lease_id, generation))
            return renew(resource, lease_id, generation, expires_at, **kwargs)
        def expire(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'read-events':
                renew(*handles[-1], now(-1))
            return result
        with patch.object(self.store, 'renew_lease', side_effect=capture), \
                patch.object(graph_dispatch, '_controller', side_effect=expire):
            with self.assertRaises(APIError) as error:
                self.action('legal', 'expired-before-launch')
        self.assertEqual((error.exception.status, error.exception.code), (409, 'GRAPH_RERUN_UNCONFIRMED'))
        action = self.store.list_action_invocations()['items'][0]
        self.assertEqual(action['status'], 'failed')  # The original gate record stays immutable.
        _, pending = self.backend.handle('get_action_invocation', {'id': action['id']}, {}, None, {})
        self.assertEqual(pending['status'], 'unknown')
        self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (0, 0))
        status, recovered = self.action('legal', 'expired-before-launch')
        self.assertEqual((status, recovered['id'], recovered['status']), (201, action['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_malformed_post_start_read_stays_unknown_until_rechecked(self):
        original = graph_dispatch._controller
        started = []
        injected = []
        def malformed(root, *args, **kwargs):
            result = original(root, *args, **kwargs)
            if args[0] == 'start':
                started.append(True)
            if args[0] == 'read-node' and started and not injected:
                injected.append(True)
                result['node']['attempts'] = []
            return result
        with patch.object(graph_dispatch, '_controller', side_effect=malformed):
            status, pending = self.action('legal', 'malformed-read')
        self.assertTrue(injected)
        self.assertEqual((status, pending['status']), (201, 'unknown'))
        self.assertEqual(self.fixture._runs(), [])
        self.assertEqual(self.fixture._launches(), [])
        status, recovered = self.action('legal', 'malformed-read')
        self.assertEqual((status, recovered['id'], recovered['status']), (201, pending['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_proven_pre_start_timeout_can_start_once_on_retry(self):
        original = graph_dispatch._controller
        injected = []
        def before_start(root, *args, **kwargs):
            if args[0] == 'read-project' and not injected:
                injected.append(True)
                raise TimeoutError('synthetic pre-start timeout')
            return original(root, *args, **kwargs)
        with patch.object(graph_dispatch, '_controller', side_effect=before_start):
            status, pending = self.action('legal', 'pre-start-timeout')
        self.assertEqual((status, pending['status']), (201, 'unknown'))
        before = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(before[k]) for k in ('starts', 'runs', 'launches')), (0, 0, 0))
        status, recovered = self.action('legal', 'pre-start-timeout')
        self.assertEqual((status, recovered['id'], recovered['status']), (201, pending['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        after = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(after[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))

    def test_missing_plugin_receipt_never_replays_the_plugin(self):
        from core.backend import m3_routes
        original = m3_routes._record_rerun_receipt
        def interrupt(backend, action_id, stage, evidence):
            if stage == 'invoked':
                raise SystemExit('synthetic process interruption')
            return original(backend, action_id, stage, evidence)
        with patch.object(m3_routes, '_record_rerun_receipt', side_effect=interrupt):
            with self.assertRaises(SystemExit):
                self.action('legal', 'lost-plugin-receipt')
        self.store.recover_interrupted()
        with patch.object(self.backend.m3.host, 'request', side_effect=AssertionError('plugin repeated')):
            status, pending = self.action('legal', 'lost-plugin-receipt')
        self.assertEqual((status, pending['status']), (201, 'unknown'))
        self.assertEqual(self.fixture._runs(), [])
        self.assertEqual(self.fixture._launches(), [])

    def test_changed_request_with_original_key_is_rejected(self):
        import copy
        _, pending = self._timeout_after_start('immutable-original-key')
        case = self.cases['legal']
        changed = copy.deepcopy(case['body'])
        changed['arguments']['expected_attempt'] = 2
        with self.assertRaises(APIError) as error:
            self.backend.handle('post_plugins_id_actions_action', {'id': 'graph', 'action': 'rerun_node'}, {},
                                changed, {'Idempotency-Key': 'immutable-original-key'})
        self.assertEqual(error.exception.status, 409)
        self.assertEqual(self.store.get_action_invocation(pending['id'])['status'], 'unknown')
        self.assertEqual(self.fixture._runs(), [])
        self.assertEqual(self.fixture._launches(), [])

    def test_two_service_instances_reconcile_same_action_only_once(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from core.backend import Backend, ledger
        from core.testing import TestMode, load
        _, pending = self._timeout_after_start('two-service-recovery')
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
        def invoke(backend):
            case = self.cases['legal']
            barrier.wait(timeout=5)
            return backend.handle('post_plugins_id_actions_action', {'id': 'graph', 'action': 'rerun_node'}, {},
                                  case['body'], {'Idempotency-Key': 'two-service-recovery'})
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(invoke, (self.backend, other)))
        self.assertTrue(all(status == 201 and action['id'] == pending['id']
                            and action['status'] in ('unknown', 'succeeded') for status, action in replies))
        status, confirmed = self.action('legal', 'two-service-recovery')
        self.assertEqual((status, confirmed['id'], confirmed['status']), (201, pending['id'], 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'legal'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches')), (1, 1, 1))
        self.assertEqual(len(self.fixture._launches()), 1)


class RerunReceiptIsolationTests(unittest.TestCase):
    def test_panel_recovery_cannot_consume_another_handoffs_failed_check(self):
        import hashlib
        from types import SimpleNamespace
        from unittest.mock import Mock
        from core.backend import dispatching, graph_handoff

        task = {'id': 'fixture-task', 'graph_ref': {'project': 'fixture-project', 'node': 'build'}}
        reason = 'anpai-graph-rerun:fixture-action'
        mid = 'fixture-handoff'
        failed = {'event_type': 'verification_failed', 'event_id': 'failed-check', 'attempt': 2,
                  'actor': {'id': 'fixture-worker'},
                  'reason_digest': {'length': len(mid), 'sha256': hashlib.sha256(mid.encode()).hexdigest()}}
        start = {'event_type': 'node_started', 'event_id': 'foreign-start', 'attempt': 2,
                 'actor': {'id': 'fixture-worker', 'model': 'fixture-model'}, 'reason_digest': {}}
        node = {'status_history': [start, failed]}
        linked = {**task['graph_ref'], 'attempt': 2, 'event_id': 'foreign-start', 'run_id': 'foreign-run'}
        ledger = Mock()
        ledger.has_unlinked_graph_runs.return_value = False
        ledger.graph_handoff_claimed.return_value = True
        store = Mock()
        store.get_run.return_value = {'id': 'foreign-run', 'task_id': task['id'],
                                      'executor': 'fixture-worker', 'status': 'done'}
        store.get_turn.return_value = {'state': 'succeeded'}
        backend = SimpleNamespace(store=store, dispatch_ledger=ledger)
        with patch.object(graph_handoff, 'handoff_id', return_value=mid):
            normal = dispatching._reconcile_graph(backend, task, 'fixture-worker', 'fixture-model',
                                                  reason, node, [linked])
            self.assertEqual(normal['failure_event_id'], 'failed-check')
            with self.assertRaises(dispatching.DispatchBlocked):
                dispatching._reconcile_graph(backend, task, 'fixture-worker', 'fixture-model',
                                             reason, node, [linked], allow_handoff_recovery=False)
