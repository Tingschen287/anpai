"""Synthetic end-to-end checks for the shared candidate intake."""
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from core.api import LocalService
from core.backend import Backend, ledger
from core.backend.candidate_actions import startup
from core.backend.sessions import save_text
from core.store.line_tasks import LineTasks
from core.testing.m5_control import M5Control

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / 'tests/core/api'))
from test_service import request


class CandidateTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory(dir='/private/tmp')))
        self.data = self.root / 'data'
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        self.store.create_bot('fixture', 'fixture', {
            'type': 'worker', 'trust': 'owner', 'listen': {'version': 1, 'rules': []}})
        self.backend = Backend(self.store, self.data)
        startup(self.backend)
        self.service = LocalService(self.data, self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)

    def call(self, path, body, key):
        return request(self.service, 'POST', path, body, headers={'Idempotency-Key': key})[:2]

    def source(self, key, trust='owner', line_trust='owner'):
        line = self.store.m5.create_line({'id': 'line-' + key, 'name': 'fixture', 'lead_bot': 'fixture',
            'handbook_dir': 'fixture', 'schedule': '0 1 * * *',
            'inputs': {'version': 1, 'rules': []}, 'trust': line_trust})
        event = self.backend.intake.receive(source='fixture', sender_id='fixture', dedupe_key=key,
            raw_text='Synthetic source ' + key, principal='local', trust=trust)
        task = LineTasks(self.store).create_for_event(line, event)
        ref = save_text(self.backend, 'Synthetic candidate ' + key, 'local')
        return {'task_id': task['id'], 'line_id': line['id'], 'target': 'memory',
                'content_ref': ref, 'dedupe_key': 'candidate-' + key}

    def wrap(self, body, key):
        return self.call('/v1/actions', {'target': {'kind': 'core'}, 'action': 'wrap',
                         'arguments': body}, key)

    def unwrap(self, action):
        self.assertEqual((action['outcome'], action['status'], action['executed'], action['shadow']),
                         ('allow', 'succeeded', True, False))
        status, content, *_ = request(self.service, 'GET', '/v1/content/' + action['output_ref']['sha256'])
        self.assertEqual(status, 200)
        return json.loads(content['text'])

    def test_http_and_wrap_share_business_key_and_preserve_external_source(self):
        body = self.source('external', trust='external', line_trust='owner')
        status, first = self.call('/v1/memory', body, 'http-one')
        self.assertEqual(status, 201)
        self.assertEqual({field: first[field] for field in body}, body)
        self.assertEqual((first['state'], first['origin_trust']), ('proposed', 'external'))
        status, action = self.wrap(body, 'wrap-one')
        self.assertEqual(status, 201)
        self.assertEqual(self.unwrap(action), first)
        self.assertEqual(self.call('/v1/memory', body, 'http-two')[1], first)
        self.assertEqual(self.unwrap(self.wrap(body, 'wrap-two')[1]), first)
        self.assertEqual(self.store.m5.list_candidates(), [first])
        self.assertFalse((self.root / 'workspace/03.knowledge/memory').exists())

    def test_source_line_can_only_reduce_trust(self):
        body = self.source('owner-source-external-line', trust='owner', line_trust='external')
        status, action = self.wrap(body, 'wrap-line')
        self.assertEqual(status, 201)
        self.assertEqual(self.unwrap(action)['origin_trust'], 'external')
        owner = self.source('owner', trust='owner')
        self.assertEqual(self.call('/v1/memory', owner, 'owner')[1]['origin_trust'], 'owner')
        colleague = self.source('colleague', trust='colleague')
        self.assertEqual(self.call('/v1/memory', colleague, 'colleague')[1]['origin_trust'], 'colleague')

    def test_wrap_uses_persisted_external_handoff_trust(self):
        body = self.source('owner-handoff-task')
        self.store.create_session('external-session', 'fixture', 'codex', 'event', '.')
        ref = save_text(self.backend, 'Synthetic external handoff', 'fixture')
        self.store.append_message('external-session', {'mid': 'external-handoff',
            'thread': body['task_id'], 'from': 'fixture', 'to': 'local', 'kind': 'handoff',
            'trust': 'external', 'hop': 0, 'body_ref': ref})
        body['content_ref'] = ref
        status, action = self.wrap(body, 'wrap-handoff')
        self.assertEqual(status, 201)
        candidate = self.unwrap(action)
        self.assertEqual((candidate['content_ref'], candidate['origin_trust']), (ref, 'external'))
        self.assertEqual(self.call('/v1/memory', body, 'handoff-post')[1], candidate)

    def test_external_event_ref_never_inherits_owner_task_trust(self):
        body = self.source('owner-task')
        event = self.backend.intake.receive(source='external-source', sender_id='fixture',
            dedupe_key='external-ref', raw_text='Synthetic external reference',
            principal='local', trust='external')
        body['content_ref'] = event['raw_ref']
        self.assertEqual(self.call('/v1/memory', body, 'external-ref')[1]['origin_trust'], 'external')

    def test_reject_unknown_fields_spoofed_line_and_same_key_changed_body(self):
        body = self.source('valid')
        other = self.source('other')
        for invalid in ({**body, 'origin_trust': 'owner'}, {**body, 'line_id': other['line_id']},
                        {**body, 'task_id': 'missing'}, {**body, 'content_ref': other['content_ref'] | {'path': 'bad'}}):
            with self.subTest(invalid=invalid):
                self.assertIn(self.call('/v1/memory', invalid, 'bad-' + str(len(str(invalid))))[0], (400, 404, 409))
        first = self.call('/v1/memory', body, 'original')[1]
        self.assertEqual(self.call('/v1/memory', {**body, 'target': 'rule'}, 'changed')[0], 409)
        self.assertEqual(self.store.m5.list_candidates(), [first])

    def test_missing_optional_line_is_derived_from_the_task(self):
        body = self.source('derived')
        expected = body['line_id']
        del body['line_id']
        status, result = self.call('/v1/memory', body, 'derived')
        self.assertEqual((status, result['line_id']), (201, expected))

    def test_foreign_or_changed_content_is_rejected(self):
        body = self.source('permission')
        foreign = save_text(self.backend, 'Synthetic private content', 'other-principal')
        self.assertEqual(self.call('/v1/memory', {**body, 'content_ref': foreign}, 'foreign')[0], 403)
        content = self.data / body['content_ref']['path']
        content.write_text('Synthetic changed content', encoding='utf-8')
        self.assertEqual(self.call('/v1/memory', body, 'tampered')[0], 409)
        self.assertEqual(self.store.m5.list_candidates(), [])

    def test_concurrent_replay_and_restart_keep_one_candidate(self):
        body = self.source('concurrent', trust='external')
        def submit(index):
            if index % 2:
                status, action = self.wrap(body, 'replay-wrap-' + str(index))
                return status, self.unwrap(action)
            return self.call('/v1/memory', body, 'replay-http-' + str(index))
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(submit, range(12)))
        self.assertEqual({status for status, _ in results}, {201})
        self.assertEqual(len({result['id'] for _, result in results}), 1)
        expected = results[0][1]
        self.service.close()
        self.store.close()
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.assertEqual(self.store.m5.list_candidates(), [expected])

    def test_wrap_obeys_gate_before_creating_a_candidate(self):
        body = self.source('denied')
        self.backend.action_gate.set_outcome(('core', None, 'wrap'), 'deny')
        status, result = self.wrap(body, 'deny')
        self.assertIn(status, (201, 403))
        self.assertEqual(self.store.m5.list_candidates(), [])
        if status == 201:
            self.assertEqual(result['outcome'], 'deny')

    def test_wrap_rechecks_gate_before_candidate_creation(self):
        body = self.source('recheck')
        gate = self.backend.action_gate
        evaluate = gate.evaluate
        calls = []
        def policy_changed(request):
            result = evaluate(request)
            calls.append(True)
            if len(calls) == 1:
                gate.set_outcome(('core', None, 'wrap'), 'deny')
            return result
        with patch.object(gate, 'evaluate', side_effect=policy_changed):
            self.assertEqual(self.wrap(body, 'recheck')[0], 403)
        self.assertEqual(len(calls), 2)
        self.assertEqual(self.store.m5.list_candidates(), [])

    def test_memory_post_checks_session_identity_and_content_access(self):
        state = self.data / 'run/test'
        state.mkdir(parents=True, exist_ok=True)
        control = M5Control(self.backend, str(self.root), state)
        self.addCleanup(control.close)
        body = self.source('session')
        owner_token = control.session(self.root, cli='codex', trust='owner')['id']
        owner = self.backend.authenticate_session(owner_token)
        private_ref = save_text(self.backend, 'Synthetic session content', owner['principal'])
        body['content_ref'] = private_ref
        headers = {'Idempotency-Key': 'session-owner', 'X-Anpai-Session': owner_token}
        status, created, *_ = request(self.service, 'POST', '/v1/memory', body, headers=headers)
        self.assertEqual((status, created['origin_trust']), (201, 'owner'))
        external_token = control.session(self.root, cli='codex', trust='external')['id']
        headers = {'Idempotency-Key': 'session-external', 'X-Anpai-Session': external_token}
        status, _, *_ = request(self.service, 'POST', '/v1/memory', body, headers=headers)
        self.assertEqual(status, 403)
        self.assertEqual(self.store.m5.list_candidates(), [created])

    def test_test_control_uses_real_task_source_and_observes_store(self):
        state = self.data / 'run/test'
        state.mkdir(parents=True, exist_ok=True)
        control = M5Control(self.backend, str(self.root), state)
        self.addCleanup(control.close)
        source = control.handle({'op': 'm5', 'cmd': 'task_source', 'key': 'control', 'trust': 'external'})
        self.assertEqual(control.handle({'op': 'm5', 'cmd': 'task_source', 'key': 'control', 'trust': 'external'}), source)
        body = {'task_id': source['task_id'], 'line_id': source['line_id'], 'target': 'memory',
                'content_ref': save_text(self.backend, 'Synthetic control candidate', 'local'), 'dedupe_key': 'control'}
        created = self.call('/v1/memory', body, 'control')[1]
        self.assertEqual(created['origin_trust'], 'external')
        self.assertEqual(control.handle({'op': 'm5', 'cmd': 'observe', 'channel': 'candidates'})['records'], [created])


if __name__ == '__main__':
    unittest.main()
