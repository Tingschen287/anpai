"""An acknowledged Graph submission proves a lost rerun handoff was delivered."""
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import dispatching
import test_m4_graph_rerun_recovery as recovery_tests


class CompletedRerunReceiptTests(unittest.TestCase):
    setUp = recovery_tests.PanelRerunRecoveryTests.setUp
    action = recovery_tests.PanelRerunRecoveryTests.action

    def test_verified_handoff_confirms_lost_launch_receipt_without_relaunch(self):
        activate = dispatching._activate

        def lose_reply(backend, pending):
            activate(backend, pending)
            raise TimeoutError('synthetic lost launch confirmation')

        with patch.object(dispatching, '_activate', side_effect=lose_reply):
            with self.assertRaises(APIError) as error:
                self.action('legal', 'lost-confirmation')
        self.assertEqual(error.exception.code, 'GRAPH_RERUN_UNCONFIRMED')
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})
        run_id = self.fixture._runs()[0]['id']
        action_id = self.store.list_action_invocations()['items'][0]['id']
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'handoff'})['observation']
        self.assertEqual((self.store.get_run(run_id)['status'], self.store.get_turn(run_id)['state'],
                          observed['state']), ('done', 'succeeded', 'submitted'))
        self.assertIsNotNone(self.backend.dispatch_ledger.graph_submission(run_id))
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches', 'submits')),
                         (1, 1, 1, 1))
        status, replay = self.action('legal', 'lost-confirmation')
        _, view = self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})
        self.assertEqual((status, replay['id'], replay['status'], view['status']),
                         (201, action_id, 'succeeded', 'succeeded'))
        again = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'handoff'})['observation']
        self.assertEqual(tuple(len(again[k]) for k in ('starts', 'runs', 'launches', 'submits')),
                         (1, 1, 1, 1))

    def test_action_read_alone_persists_confirmation_after_verified_handoff(self):
        from core.backend import m3_routes
        activate = dispatching._activate

        def lose_reply(backend, pending):
            activate(backend, pending)
            raise TimeoutError('synthetic lost launch confirmation')

        with patch.object(dispatching, '_activate', side_effect=lose_reply):
            with self.assertRaises(APIError):
                self.action('legal', 'read-before-replay')
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})
        run_id = self.fixture._runs()[0]['id']
        action_id = self.store.list_action_invocations()['items'][0]['id']
        self.assertIsNotNone(self.backend.dispatch_ledger.graph_submission(run_id))
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
        status, view = self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})
        self.assertEqual((status, view['id'], view['status']), (200, action_id, 'succeeded'))
        self.assertEqual(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'),
                         {'action_id': action_id, 'run_id': run_id})
        status, replay = self.action('legal', 'read-before-replay')
        self.assertEqual((status, replay['id'], replay['status']), (201, action_id, 'succeeded'))
        observed = self.fixture.observe({'op': 'm4', 'cmd': 'observe', 'name': 'handoff'})['observation']
        self.assertEqual(tuple(len(observed[k]) for k in ('starts', 'runs', 'launches', 'submits')),
                         (1, 1, 1, 1))

    def test_confirmation_rejects_missing_and_mismatched_evidence(self):
        import copy
        from core.backend import graph_dispatch, graph_rerun_confirmation, m3_routes
        activate = dispatching._activate
        def lose_reply(backend, pending):
            activate(backend, pending)
            raise TimeoutError('synthetic lost launch confirmation')
        with patch.object(dispatching, '_activate', side_effect=lose_reply):
            with self.assertRaises(APIError):
                self.action('legal', 'evidence-check')
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})
        run_id = self.fixture._runs()[0]['id']
        action_id = self.store.list_action_invocations()['items'][0]['id']
        action = self.store.get_action_invocation(action_id)
        submission = self.backend.dispatch_ledger.graph_submission(run_id)
        self.assertIsNotNone(submission)

        for replacement in (None, {**submission, 'run_id': 'other-run'},
                            {**submission, 'handoff_id': 'other-handoff'},
                            {**submission, 'event_id': 'other-event'}):
            with self.subTest(submission=replacement), patch.object(
                    self.backend.dispatch_ledger, 'graph_submission', return_value=replacement):
                self.assertFalse(graph_rerun_confirmation.confirm_completed(self.backend, action))
                self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
        receipt = graph_rerun_confirmation._receipt
        def conflicting(store, identity, stage):
            if stage == 'not-sent':
                return {'action_id': action_id, 'run_id': run_id}
            return receipt(store, identity, stage)
        with patch.object(graph_rerun_confirmation, '_receipt', side_effect=conflicting):
            self.assertFalse(graph_rerun_confirmation.confirm_completed(self.backend, action))
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
        get_session = self.store.get_session
        def wrong_session(session_id):
            return {**get_session(session_id), 'bot_id': 'other-worker'}
        with patch.object(self.store, 'get_session', side_effect=wrong_session):
            self.assertFalse(graph_rerun_confirmation.confirm_completed(self.backend, action))
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
        with patch.object(graph_dispatch, '_controller', side_effect=OSError('synthetic outage')):
            self.assertFalse(graph_rerun_confirmation.confirm_completed(self.backend, action))
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
        original = graph_dispatch._controller
        def different_start(root, *args, **kwargs):
            result = copy.deepcopy(original(root, *args, **kwargs))
            if args[0] == 'read-node':
                event = next(e for e in result['node']['status_history']
                             if e['event_type'] == 'node_started' and e['attempt'] == 2)
                event['reason_digest']['sha256'] = '0' * 64
            return result
        with patch.object(graph_dispatch, '_controller', side_effect=different_start):
            self.assertFalse(graph_rerun_confirmation.confirm_completed(self.backend, action))
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
        def malformed_actor(root, *args, **kwargs):
            result = copy.deepcopy(original(root, *args, **kwargs))
            if args[0] == 'read-node':
                event = next(e for e in result['node']['status_history']
                             if e['event_type'] == 'node_started' and e['attempt'] == 2)
                event['actor'] = 'invalid'
            return result
        with patch.object(graph_dispatch, '_controller', side_effect=malformed_actor):
            self.assertFalse(graph_rerun_confirmation.confirm_completed(self.backend, action))
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
        self.assertTrue(graph_rerun_confirmation.confirm_completed(self.backend, action))
        self.assertEqual(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'),
                         {'action_id': action_id, 'run_id': run_id})
        self.assertTrue(graph_rerun_confirmation.confirm_completed(self.backend, action))
        self.assertEqual(len(self.fixture._launches()), 1)

    def _completed_but_unconfirmed(self, key):
        activate = dispatching._activate

        def lose_reply(backend, pending):
            activate(backend, pending)
            raise TimeoutError('synthetic lost launch confirmation')

        with patch.object(dispatching, '_activate', side_effect=lose_reply), self.assertRaises(APIError):
            self.action('legal', key)
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})
        run_id = self.fixture._runs()[0]['id']
        action_id = self.store.list_action_invocations()['items'][0]['id']
        self.assertIsNotNone(self.backend.dispatch_ledger.graph_submission(run_id))
        return action_id, run_id

    def test_nested_confirmation_never_calls_controller(self):
        from core.backend import graph_dispatch, graph_rerun_confirmation, m3_routes

        action_id, run_id = self._completed_but_unconfirmed('nested-confirmation')
        action = self.store.get_action_invocation(action_id)
        with self.store._write(), patch.object(graph_dispatch, '_controller') as controller:
            self.assertFalse(graph_rerun_confirmation.confirm_completed(self.backend, action))
            controller.assert_not_called()
            self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
        self.assertTrue(graph_rerun_confirmation.confirm_completed(self.backend, action))
        self.assertEqual(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'),
                         {'action_id': action_id, 'run_id': run_id})

    def test_controller_wait_does_not_block_unrelated_conversation(self):
        import subprocess
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from core.backend import graph_dispatch

        action_id, run_id = self._completed_but_unconfirmed('ordinary-during-confirm')
        worker = self.store.get_bot(self.store.get_run(run_id)['executor'])
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': 'rerun-worker'},
                                    'ordinary-confirm-session')
        lease = self.fixture.call('post_session_lease_acquire', {'holder': 'window'},
                                  'ordinary-confirm-lease', id=session['id'])
        ref = self.fixture.call('post_v1_content', {'text': 'Synthetic question', 'media_type': 'text/plain'},
                                'ordinary-confirm-content')
        message = {'mid': 'ordinary-confirm-message', 'thread': session['id'], 'to': worker['id'],
                   'kind': 'question', 'body_ref': ref}
        fence = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        entered, release, handoff = (threading.Event() for _ in range(3))
        driver = self.backend.connectors['fake']
        send = driver.send

        def detect(turn, text):
            if turn.session['id'] == session['id']:
                handoff.set()
            return send(turn, text)

        def blocked_controller(*_args, **_kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError('synthetic controller barrier expired')
            raise subprocess.TimeoutExpired('synthetic-controller', 30)

        with patch.object(graph_dispatch, '_controller', side_effect=blocked_controller), \
                patch.object(driver, 'send', side_effect=detect), ThreadPoolExecutor(max_workers=2) as pool:
            reading = pool.submit(self.backend.handle, 'get_action_invocation', {'id': action_id}, {}, None, {})
            try:
                self.assertTrue(entered.wait(5), 'confirmation did not reach the controller')
                sending = pool.submit(self.fixture.call, 'post_sessions_id_messages', message,
                                      'ordinary-confirm-send', fence, id=session['id'])
                self.assertTrue(handoff.wait(3), 'ordinary input was blocked by confirmation')
            finally:
                release.set()
            self.assertEqual(reading.result(timeout=10)[1]['status'], 'unknown')
            self.assertTrue(sending.result(timeout=10)['turn'])

    def test_same_key_retry_never_reads_controller_in_writer_transaction(self):
        import subprocess
        from core.backend import graph_dispatch

        self._completed_but_unconfirmed('retry-controller-lock')
        observations = []

        def timeout(*args, **_kwargs):
            observations.append((args[1], self.store._conn.in_transaction))
            raise subprocess.TimeoutExpired('synthetic-controller', 30)

        with patch.object(graph_dispatch, '_controller', side_effect=timeout):
            status, replay = self.action('legal', 'retry-controller-lock')
        self.assertEqual((status, replay['status']), (201, 'unknown'))
        self.assertTrue(observations)
        self.assertFalse(any(in_transaction for _command, in_transaction in observations), observations)

    def _assert_binding_change_rejected(self, kind):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from core.backend import graph_dispatch, m3_routes

        action_id, run_id = self._completed_but_unconfirmed('binding-change-' + kind)
        entered, release, changed = (threading.Event() for _ in range(3))
        controller = graph_dispatch._controller
        get_run = self.store.get_run
        get_submission = self.backend.dispatch_ledger.graph_submission

        def delayed_controller(root, *args, **kwargs):
            value = controller(root, *args, **kwargs)
            if args[0] == 'read-node':
                entered.set()
                if not release.wait(10):
                    raise RuntimeError('synthetic controller barrier expired')
            return value

        def changed_run(identity):
            value = get_run(identity)
            return {**value, 'task_id': 'unrelated-task'} if changed.is_set() and identity == run_id else value

        def changed_submission(identity):
            value = get_submission(identity)
            return ({**value, 'handoff_id': 'unrelated-handoff'} if changed.is_set()
                    and identity == run_id and value is not None else value)

        with patch.object(graph_dispatch, '_controller', side_effect=delayed_controller), \
                patch.object(self.store, 'get_run', side_effect=changed_run if kind == 'run' else get_run), \
                patch.object(self.backend.dispatch_ledger, 'graph_submission',
                             side_effect=changed_submission if kind == 'handoff' else get_submission), \
                ThreadPoolExecutor(max_workers=1) as pool:
            reading = pool.submit(self.backend.handle, 'get_action_invocation', {'id': action_id}, {}, None, {})
            try:
                self.assertTrue(entered.wait(5), 'confirmation did not read the node')
                changed.set()
            finally:
                release.set()
            status, view = reading.result(timeout=10)
        self.assertEqual((status, view['status']), (200, 'unknown'))
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))

    def test_changed_run_binding_during_controller_read_is_not_confirmed(self):
        self._assert_binding_change_rejected('run')

    def test_changed_handoff_binding_during_controller_read_is_not_confirmed(self):
        self._assert_binding_change_rejected('handoff')

    def test_retry_controller_wait_does_not_block_unrelated_conversation(self):
        import subprocess
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from core.backend import graph_dispatch

        key = 'ordinary-during-retry'
        _action_id, run_id = self._completed_but_unconfirmed(key)
        worker = self.store.get_bot(self.store.get_run(run_id)['executor'])
        session = self.fixture.call('post_sessions', {'bot_id': worker['id'], 'workdir': 'rerun-worker'},
                                    'ordinary-retry-session')
        lease = self.fixture.call('post_session_lease_acquire', {'holder': 'window'},
                                  'ordinary-retry-lease', id=session['id'])
        ref = self.fixture.call('post_v1_content', {'text': 'Synthetic question', 'media_type': 'text/plain'},
                                'ordinary-retry-content')
        message = {'mid': 'ordinary-retry-message', 'thread': session['id'], 'to': worker['id'],
                   'kind': 'question', 'body_ref': ref}
        fence = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        entered, release, handoff = (threading.Event() for _ in range(3))
        driver = self.backend.connectors['fake']
        send = driver.send

        def detect(turn, text):
            if turn.session['id'] == session['id']:
                handoff.set()
            return send(turn, text)

        def blocked_controller(*_args, **_kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError('synthetic controller barrier expired')
            raise subprocess.TimeoutExpired('synthetic-controller', 30)

        with patch.object(graph_dispatch, '_controller', side_effect=blocked_controller), \
                patch.object(driver, 'send', side_effect=detect), ThreadPoolExecutor(max_workers=2) as pool:
            retrying = pool.submit(self.action, 'legal', key)
            try:
                self.assertTrue(entered.wait(5), 'retry did not reach the controller')
                sending = pool.submit(self.fixture.call, 'post_sessions_id_messages', message,
                                      'ordinary-retry-send', fence, id=session['id'])
                self.assertTrue(handoff.wait(3), 'ordinary input was blocked by retry')
            finally:
                release.set()
            self.assertEqual(retrying.result(timeout=10)[1]['status'], 'unknown')
            self.assertTrue(sending.result(timeout=10)['turn'])
