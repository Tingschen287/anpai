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
