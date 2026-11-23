import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from core.api import APIError
from core.backend.decisions import (OPERATIONS, delivery_for_session, expire_decision)
from core.identity import ProofAuthority, ProofError, SessionIdentities
from core.store import Store


class DecisionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = self.tmp.name + '/db'
        self.store = Store(self.db)
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        self.store.create_bot('bot', 'Lead', {'trust': 'owner'})
        self.store.create_session('s1', 'bot', 'claude', 'human', '/work')
        self.store.create_session('s2', 'bot', 'claude', 'human', '/work')
        self.now = 1000.0
        self.key = b'k' * 32
        self.ctx = SimpleNamespace(store=self.store, local_principal='owner', identities=SessionIdentities())
        self.ctx.authenticate_session = lambda token: {
            'principal': 'bot-' + token, 'role': 'owner', 'bot_id': 'bot', 'session_id': token
        } if token in ('s1', 's2') else None
        self.ctx.proof_authority = ProofAuthority(self.store, 'owner', self.key, clock=lambda: self.now)
        self.count = 0

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def call(self, operation, body=None, *, path=None, headers=None, query=None):
        return OPERATIONS[operation](self.ctx, path or {}, query or {}, body, headers or {})

    def create(self, session='s1', key='create', body=None):
        headers = {'Idempotency-Key': key}
        if session:
            headers['X-Anpai-Session'] = session
        body = body or {'context': '选择', 'options': ['是', '否'], 'recommend': '是'}
        return self.call('post_decisions', body, headers=headers)[1]

    def proof(self, decision, answer='是'):
        self.count += 1
        return self.ctx.proof_authority.issue(b'peer', f'{self.count:032x}', decision['id'], answer)['proof']

    def answer(self, decision, proof, answer='是', key='answer', headers=None):
        h = {'Idempotency-Key': key}
        h.update(headers or {})
        return self.call('post_decisions_id_answer', {'answer': answer, 'proof': proof},
                         path={'id': decision['id']}, headers=h)

    def error(self, status, function, *args, **kwargs):
        with self.assertRaises(APIError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.status, status)
        return caught.exception.code

    def test_create_is_idempotent_authenticated_and_publishes(self):
        decision = self.create()
        self.assertEqual(self.create(), decision)
        self.assertEqual(self.error(409, self.create, body={'context': 'other', 'options': ['是'], 'recommend': '是'}), 'IDEMPOTENCY_CONFLICT')
        self.error(403, self.create, session='unknown')
        events = self.store.stream_events()['items']
        self.assertEqual([(e['type'], e['data']['id']) for e in events], [('decision.created', decision['id'])])

    def test_list_scopes_bot_to_asking_session_and_paginates(self):
        d1, d2 = self.create(), self.create('s2', 'second')
        items = self.call('get_decisions', headers={'X-Anpai-Session': 's1'})[1]['items']
        self.assertEqual(items, [d1])
        page = self.call('get_decisions', query={'limit': ['1']})[1]
        self.assertEqual(page['items'], [d1])
        self.assertEqual(self.call('get_decisions', query={'after': [str(page['next_after'])]})[1]['items'], [d2])
        self.error(403, self.call, 'get_decisions', headers={'X-Anpai-Session': 's1'}, query={'bot': ['other']})

    def test_supervisor_wait_is_forbidden_without_blocking_other_roles(self):
        decision = self.create()
        wait_headers = {'X-Anpai-Session': 's1', 'X-Anpai-Wait': decision['id']}
        for version, role in enumerate(('supervisor', 'lead'), 1):
            self.store.update_bot('bot', {'type': role}, version)
            with self.subTest(role=role):
                with self.assertRaises(APIError) as caught:
                    self.call('get_decisions', headers=wait_headers)
                self.assertEqual((caught.exception.status, caught.exception.code, caught.exception.message),
                                 (403, 'FORBIDDEN', '结束本轮，答复会作为新消息送来'))
                one_shot = self.call('get_decisions', headers={'X-Anpai-Session': 's1'})[1]
                self.assertEqual(one_shot['items'], [decision])
        self.store.update_bot('bot', {'type': 'worker'}, 3)
        self.assertEqual(self.call('get_decisions', headers=wait_headers)[1]['items'], [decision])
        self.assertEqual(self.store.get_decision(decision['id'])['state'], 'open')

    def test_valid_answer_and_restart_retry_keep_audit_and_one_delivery(self):
        d = self.create()
        other = self.create('s2', 'second')
        proof = self.proof(d, '否')
        _, answered = self.answer(d, proof, '否')
        self.assertEqual((answered['answer'], answered['answered_by'], answered['answered_via']), ('否', 'owner', 'mac_signed'))
        self.assertEqual(delivery_for_session(self.ctx, d['id'], 's1')['answer'], '否')
        self.assertIsNone(delivery_for_session(self.ctx, d['id'], 's2'))
        self.assertEqual(self.store.get_decision(other['id'])['state'], 'open')
        self.store.close()
        self.store = Store(self.db)
        self.ctx.store = self.store
        self.ctx.proof_authority = ProofAuthority(self.store, 'owner', self.key, clock=lambda: self.now)
        self.assertEqual(self.answer(d, proof, '否')[1], answered)
        self.error(409, self.answer, d, proof, '否', 'new-key')
        expired = expire_decision(self.ctx, d['id'])
        for field in ('answer', 'answered_by', 'answered_via'):
            self.assertEqual(expired[field], answered[field])
        self.assertEqual(len([e for e in self.store.stream_events()['items'] if e['type'] == 'decision.answered']), 1)

    def test_invalid_proof_wrong_binding_expiry_and_browser_are_rejected(self):
        d, other = self.create(), self.create('s2', 'second')
        proof = self.proof(d)
        self.error(403, self.answer, other, proof)
        self.error(403, self.answer, d, proof, '否')
        self.error(400, self.answer, d, proof, 'outside')
        self.error(403, self.answer, d, 'fake')
        self.error(403, self.answer, d, proof, headers={'X-Anpai-Session': 's1'})
        self.error(403, self.answer, d, proof, headers={'Origin': 'http://127.0.0.1:1'})
        self.ctx.local_principal = 'someone-else'
        self.error(403, self.answer, d, proof)
        self.ctx.local_principal = 'owner'
        self.now += 60
        self.error(403, self.answer, d, proof)
        self.assertEqual(self.store.get_decision(d['id'])['state'], 'open')

    def test_issue_retry_and_consumed_proof(self):
        d = self.create()
        authority = self.ctx.proof_authority
        a = authority.issue(b'peer', 'a' * 32, d['id'], '是')
        self.assertEqual(authority.issue(b'peer', 'a' * 32, d['id'], '是'), a)
        other = ProofAuthority(self.store, 'other-owner', self.key, clock=lambda: self.now)
        self.assertNotEqual(other.issue(b'peer', 'a' * 32, d['id'], '是')['proof'], a['proof'])
        self.store.close()
        self.store = Store(self.db)
        self.ctx.store = self.store
        authority = self.ctx.proof_authority = ProofAuthority(self.store, 'owner', self.key, clock=lambda: self.now)
        self.assertEqual(authority.issue(b'peer', 'a' * 32, d['id'], '是'), a)
        with self.assertRaises(ProofError) as error:
            authority.issue(b'peer', 'a' * 32, d['id'], '否')
        self.assertEqual(error.exception.code, 'CONFLICT')
        self.answer(d, a['proof'])
        with self.assertRaises(ProofError) as error:
            authority.issue(b'peer', 'a' * 32, d['id'], '是')
        self.assertEqual(error.exception.code, 'CONFLICT')

    def test_two_answers_race_and_expiry_preserves_winner(self):
        d = self.create()
        proofs = [self.proof(d, a) for a in ('是', '否')]
        def respond(args):
            answer, proof = args
            try:
                return self.answer(d, proof, answer, key=answer)[0]
            except APIError as exc:
                return exc.status
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(respond, zip(('是', '否'), proofs)))
        self.assertCountEqual(results, [201, 409])
        original = self.store.get_decision(d['id'])
        self.assertEqual(expire_decision(self.ctx, d['id'])['answer'], original['answer'])

    def test_action_fails_closed_and_denial_hook_receives_denial(self):
        body = {'context': 'act', 'options': ['是', '否'], 'recommend': '是',
                'action': {'target': {'kind': 'core'}, 'action': 'act', 'arguments': {}},
                'action_approve_option': '是'}
        d = self.create(body=body)
        proof = self.proof(d, '否')
        self.error(501, self.answer, d, proof, '否')
        self.assertEqual(self.store.get_decision(d['id'])['state'], 'open')
        seen = []
        self.ctx.record_decision_gate = lambda store, decision, kind: seen.append(kind)
        self.answer(d, proof, '否')
        self.assertEqual(seen, ['denial'])

    def test_invalid_fields_and_disconnected_session_rejected(self):
        self.error(400, self.create, body={'context': 'x', 'options': ['yes'], 'recommend': 'no'})
        self.error(400, self.create, body={'context': 'x', 'options': ['yes'], 'recommend': 'yes', 'answered_by': 'owner'})
        self.store.transition_session('s1', 'ended')
        self.error(409, self.create)


if __name__ == '__main__':
    unittest.main()
