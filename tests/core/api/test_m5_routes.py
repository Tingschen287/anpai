"""Exercise M5 dispatch through the HTTP service and signed-answer ledger."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from core.api import LocalService
from core.backend import Backend, ledger
from core.gate import ActionGate, bind_gate
from core.identity import ProofAuthority
from core.store import StoreError
from test_service import request


class M5RoutesTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.store = ledger(Path(directory))
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.proofs = ProofAuthority(self.store, 'local', b'k' * 32)
        self.backend = Backend(self.store, directory, proofs=self.proofs)
        self.service = LocalService(directory, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        for module in ('distribution_routes', 'lines_routes', 'views_routes',
                       'memory_read_routes', 'memory_write_routes', 'workspace_actions',
                       'candidate_actions', 'guarded_actions', 'views_events', 'lines_events',
                       'candidate_approval'):
            self.install(module)

    def call(self, method, path, data=None, *, key='key', headers=None, auth=True):
        return request(self.service, method, path, data, auth=auth,
                       headers={'Idempotency-Key': key, **(headers or {})})[:2]

    def assert_error(self, result, status, code):
        self.assertEqual((result[0], result[1]['error']['code']), (status, code))

    def install(self, module, **handlers):
        self.enterContext(patch.dict(sys.modules, {'core.backend.' + module: SimpleNamespace(**handlers)}))

    def test_a2_operations_are_registered_and_missing_domains_stay_closed(self):
        operations = {
            ('GET', '/v1/lines'): 'get_lines',
            ('POST', '/v1/lines'): 'post_lines',
            ('GET', '/v1/distribution'): 'get_distribution',
            ('POST', '/v1/distribution'): 'post_distribution',
            ('POST', '/v1/distribution/sync'): 'post_distribution_sync',
            ('GET', '/v1/distribution/check'): 'get_distribution_check',
            ('GET', '/v1/views/board'): 'get_views_board',
            ('GET', '/v1/views/stop'): 'get_views_stop',
            ('GET', '/v1/views/handoff'): 'get_views_handoff',
            ('GET', '/v1/memory'): 'get_memory',
            ('POST', '/v1/memory'): 'post_memory',
        }
        for (method, path), operation in operations.items():
            with self.subTest(operation=operation):
                self.assertIn(operation, self.backend.operations)
                body = {} if method == 'POST' else None
                self.assert_error(self.call(method, path, body), 501, 'NOT_IMPLEMENTED')
                self.assert_error(self.call(method, path, body, auth=False), 401, 'UNAUTHENTICATED')

    def test_a2_route_forwards_context_to_the_named_domain(self):
        handler = Mock(return_value=(200, {'markdown': 'synthetic view'}))
        self.install('views_routes', get_views_board=handler)
        self.assertEqual(self.call('GET', '/v1/views/board?project=fixture'),
                         (200, {'markdown': 'synthetic view'}))
        backend, params, query, body, headers = handler.call_args.args
        self.assertIs(backend, self.backend)
        self.assertEqual((params, query, body, headers['Idempotency-Key']),
                         ({}, {'project': 'fixture'}, None, 'key'))
        self.assert_error(self.call('GET', '/v1/views/stop'), 501, 'NOT_IMPLEMENTED')

    def test_workspace_actions_require_matching_plugin_path(self):
        body = {'target': {'kind': 'plugin', 'plugin_id': 'workspace'},
                'action': 'initialize', 'arguments': {'path': '/fixture'}}
        route = '/v1/plugins/workspace/actions/initialize'
        self.assert_error(self.call('POST', route, body), 501, 'NOT_IMPLEMENTED')
        self.assert_error(self.call('POST', '/v1/actions', body), 400, 'INVALID_REQUEST')
        self.assert_error(self.call('POST', '/v1/plugins/workspace/actions/mount', body),
                          400, 'INVALID_REQUEST')
        self.assertEqual(self.store.list_action_invocations()['items'], [])
        handler = Mock(return_value=(201, {'id': 'synthetic-action'}))
        self.install('workspace_actions', initialize=handler)
        self.assertEqual(self.call('POST', route, body), (201, {'id': 'synthetic-action'}))
        self.assertEqual(handler.call_args.args[3], body)
        handler.assert_called_once()

    def test_core_action_requires_named_domain_and_is_not_advertised_early(self):
        body = {'target': {'kind': 'core'}, 'action': 'wrap', 'arguments': {}}
        self.assert_error(self.call('POST', '/v1/actions', body), 501, 'NOT_IMPLEMENTED')
        _, directory = self.call('GET', '/v1/actions')
        self.assertNotIn('wrap', {entry['id'] for entry in directory['items']})
        self.assertEqual(self.store.list_action_invocations()['items'], [])
        handler = Mock(return_value=(201, {'id': 'wrap-fixture'}))
        self.install('candidate_actions', wrap=handler)
        self.assertEqual(self.call('POST', '/v1/actions', body), (201, {'id': 'wrap-fixture'}))
        handler.assert_called_once()

    def test_guard_dispatch_preserves_session_context_without_granting_other_actions(self):
        self.store.create_bot('bot', 'Fixture', {'type': 'worker', 'trust': 'owner'})
        self.store.create_session('session', 'bot', 'codex', 'human', '/fixture')
        issued = self.backend.identities.issue('session', 'bot', 'owner')
        handler = Mock(return_value=(201, {'id': 'guard-fixture'}))
        self.install('guarded_actions', guarded_tool=handler)
        self.install('candidate_actions', wrap=handler)
        body = {'target': {'kind': 'core'}, 'action': 'guarded_tool', 'arguments': {}}
        status, _ = self.call('POST', '/v1/actions', body, headers={'X-Anpai-Session': issued})
        self.assertEqual(status, 201)
        self.assertTrue(handler.call_args.args[4].get('X-Anpai-Session') == issued)
        self.assert_error(self.call('POST', '/v1/actions', {**body, 'action': 'wrap'},
                                    headers={'X-Anpai-Session': issued}), 403, 'FORBIDDEN')
        self.assert_error(self.call('POST', '/v1/actions', body, auth=False,
                                    headers={'X-Anpai-Session': issued, 'Authorization': 'Bearer ' + issued}),
                          403, 'FORBIDDEN')
        handler.assert_called_once()

    def event_input(self, key):
        status, ref = self.call('POST', '/v1/content', {'text': 'synthetic', 'media_type': 'text/plain'})
        self.assertEqual(status, 201)
        return {'source': 'fixture', 'sender_id': 'synthetic', 'dedupe_key': key, 'raw_ref': ref}

    def test_event_consumers_run_only_for_insert_and_keep_source_trust(self):
        view, line = Mock(), Mock()
        self.install('views_events', record_event=view)
        self.install('lines_events', record_event=line)
        body = self.event_input('event')
        status, event = self.call('POST', '/v1/events', body, key='event')
        self.assertEqual((status, event['trust']), (201, 'external'))
        self.assertEqual(self.call('POST', '/v1/events', body, key='event'), (201, event))
        self.assertEqual(self.call('POST', '/v1/events', body, key='different')[1]['id'], event['id'])
        for consumer in (view, line):
            consumer.assert_called_once()
            backend, received = consumer.call_args.args
            self.assertIs(backend, self.backend)
            self.assertEqual((received['id'], received['trust'], received['raw_ref']),
                             (event['id'], 'external', body['raw_ref']))

    def test_failed_event_receipt_rolls_back_and_can_be_retried(self):
        consumer = Mock(side_effect=StoreError('CONFLICT'))
        self.install('views_events', record_event=consumer)
        body = self.event_input('retry')
        self.assert_error(self.call('POST', '/v1/events', body, key='retry'), 409, 'CONFLICT')
        self.assertEqual(self.store.list_events()['items'], [])
        consumer.side_effect = None
        self.assertEqual(self.call('POST', '/v1/events', body, key='retry')[0], 201)
        self.assertEqual(consumer.call_count, 2)

    def decision(self, identifier):
        return self.store.create_decision(identifier, 'synthetic', ['yes', 'no'], 'no',
            action={'target': {'kind': 'core'}, 'action': 'accept_candidate', 'arguments': {}},
            action_approve_option='yes')

    def answer(self, decision, proof, *, key='answer', headers=None):
        path = '/v1/decisions/' + decision['id'] + '/answer'
        return self.call('POST', path, {'answer': 'yes', 'proof': proof}, key=key, headers=headers)

    def test_missing_decision_handler_preserves_the_open_decision_and_unused_proof(self):
        decision = self.decision('candidate')
        proof = self.proofs.issue(b'fixture', '0' * 32, decision['id'], 'yes')['proof']
        self.assert_error(self.answer(decision, proof), 501, 'NOT_IMPLEMENTED')
        self.assertEqual(self.store.get_decision(decision['id']), decision)
        self.assertEqual(self.store.list_action_invocations()['items'], [])
        handler = Mock()
        self.install('candidate_approval', record_answer=handler)
        self.assert_error(self.answer(decision, proof), 403, 'FORBIDDEN')
        handler.assert_not_called()
        self.assertEqual(self.store.get_decision(decision['id']), decision)
        gate = ActionGate({('core', None, 'accept_candidate'): {
            'effect': 'external', 'outcome': 'allow', 'parameters': {'type': 'object'}}})
        bind_gate(self.store, gate)
        self.assertEqual(self.answer(decision, proof)[0], 201)
        handler.assert_called_once()
        backend, updated, kind, verdict = handler.call_args.args
        self.assertIs(backend, self.backend)
        self.assertEqual((updated['answered_by'], updated['answered_via'], kind, verdict['outcome']),
                         ('local', 'mac_signed', 'approval', 'allow'))
        self.assertEqual(self.answer(decision, proof)[0], 201)
        self.assertEqual(handler.call_count, 1)

    def test_unbound_proof_and_browser_origin_never_reach_the_decision_domain(self):
        decision, other = self.decision('candidate'), self.decision('other')
        proof = self.proofs.issue(b'fixture', '1' * 32, other['id'], 'yes')['proof']
        handler = Mock()
        self.install('candidate_approval', record_answer=handler)
        self.assert_error(self.answer(decision, proof), 403, 'HUMAN_PROOF_REQUIRED')
        self.assert_error(self.answer(other, proof, headers={'Origin': self.service.origin}),
                          403, 'HUMAN_PROOF_REQUIRED')
        handler.assert_not_called()
