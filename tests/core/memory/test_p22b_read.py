"""Synthetic session credentials, shared content, gate actions and observations."""
import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from core.backend.registry import LOCAL
from core.backend.sessions import save_text
from core.gate import guards
from core.gate.supervisor import SupervisorGate
from core.lines_knowledge import weekly_review
from core.store import StoreError
from core.store.memory_batch import MemoryBatches, entry_id
from core.memory.workspace import capture, root as workspace

sys.path.insert(0, str(Path(__file__).resolve().parent))
import test_p22_read as fixture
from test_p22_read import request, ROOT


class SessionMemoryTests(unittest.TestCase):
    setUp = fixture.MemoryReadTests.setUp
    add = fixture.MemoryReadTests.add

    def session(self, trust):
        return self.control.session(self.root, cli='codex', trust=trust)['id']

    def call(self, method, path, token, body=None, *, key='p22b'):
        return request(self.service, method, path, body, headers={
            'Authorization': 'Bearer ' + token, 'X-Anpai-Session': token,
            'Idempotency-Key': key})[:2]

    def action(self, token, memory_id, *, key='p22b-action', callback=True):
        headers = {'X-Anpai-Session': token, 'Idempotency-Key': key}
        if callback:
            headers['Authorization'] = 'Bearer ' + token
        return request(self.service, 'POST', '/v1/actions', {
            'target': {'kind': 'core'}, 'action': 'read_shared_memory',
            'arguments': {'memory_id': memory_id}}, headers=headers)[:2]

    def test_callback_cli_and_shared_content_object_permissions(self):
        item = self.add('owner.md', 'Synthetic owner memory\n')
        unrelated = save_text(self.backend, 'Synthetic unshared body', LOCAL)
        owner, external = self.session('owner'), self.session('external')
        self.assertEqual(self.call('GET', '/v1/memory', owner),
                         (200, {'items': [item], 'next_after': None}))
        path = '/v1/content/' + item['content_ref']['sha256']
        code, content = self.call('GET', path, owner)
        self.assertEqual((code, content['text']), (200, 'Synthetic owner memory\n'))
        self.assertEqual(self.call('GET', '/v1/content/' + unrelated['sha256'], owner)[0], 403)
        for path in ('/v1/memory', path):
            self.assertIn(self.call('GET', path, external)[0], (403, 404))
            self.assertIn(request(self.service, 'GET', path, headers={'X-Anpai-Session': external})[0], (403, 404))
        env = {'PATH': os.defpath, 'HOME': str(self.root), 'PYTHONDONTWRITEBYTECODE': '1',
               'ANPAI_PYTHON': sys.executable, 'ANPAI_BASE_URL': 'http://%s:%s' % self.service.address,
               'ANPAI_SESSION_AUTH': '1', 'ANPAI_SESSION': owner}
        result = subprocess.run([str(ROOT / 'bin/anpai'), 'memory', '--json'], cwd=self.root,
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), {'items': [item], 'next_after': None})
        env['ANPAI_SESSION'] = external
        result = subprocess.run([str(ROOT / 'bin/anpai'), 'memory', '--json'], cwd=self.root,
                                env=env, capture_output=True, text=True, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn('Synthetic owner memory', result.stdout)

    def test_shared_index_authorizes_session_owned_content_only(self):
        creator, reader, external = self.session('owner'), self.session('owner'), self.session('external')
        principal = self.backend.authenticate_session(creator)['principal']
        text = 'Synthetic session-owned shared body\n'
        ref = save_text(self.backend, text, principal)
        self.shared.joinpath('session-owned.md').write_text(text)
        relative = '03.knowledge/memory/session-owned.md'
        MemoryBatches(self.store).register(relative, sha256=ref['sha256'], kind='existing',
                                           origin=capture(workspace(self.backend)))
        item = {'id': entry_id(relative), 'content_ref': ref}
        self.assertEqual(self.call('GET', '/v1/memory', reader), (200, {'items': [item], 'next_after': None}))
        path = '/v1/content/' + ref['sha256']
        self.assertEqual(self.call('GET', path, reader)[1]['text'], text)
        self.assertEqual(request(self.service, 'GET', path)[0], 200)
        self.assertEqual(request(self.service, 'GET', path, headers={'X-Anpai-Session': external})[0], 403)
        self.assertEqual(self.action(reader, item['id'], key='p22b-session-owned')[1]['status'], 'succeeded')
        unshared = save_text(self.backend, 'Synthetic unshared session body', principal)
        self.assertEqual(request(self.service, 'GET', '/v1/content/' + unshared['sha256'])[0], 403)

    def test_formal_action_uses_gate_context_and_denies_external(self):
        item = self.add('action.md', 'SYNTHETIC-ACTION-CONTEXT\n')
        owner, external = self.session('owner'), self.session('external')
        status, action = self.action(owner, item['id'])
        self.assertEqual((status, action['outcome'], action['status'], action['executed'], action['shadow']),
                         (201, 'allow', 'succeeded', True, False))
        counts = self.control.observers['memory_access'](self.root, session_id=owner)
        self.assertEqual(counts, {'mounts': 1, 'reads': 1, 'context_hits': 1})
        checks = self.store.get_action_invocation(action['id'])['checks']
        self.assertGreaterEqual(len(checks), 2)
        self.assertTrue(all(check['outcome'] == 'allow' for check in checks))
        code, content = self.call('GET', '/v1/content/' + action['output_ref']['sha256'], owner)
        self.assertEqual(code, 200)
        self.assertIn('SYNTHETIC-ACTION-CONTEXT', json.loads(content['text'])['context'])
        status, replay = self.action(owner, item['id'])
        self.assertEqual((status, replay['id']), (201, action['id']))
        self.assertEqual(self.control.observers['memory_access'](self.root, session_id=owner), counts)
        status, denied = self.action(external, item['id'], key='p22b-external', callback=False)
        self.assertEqual((status, denied['outcome'], denied['executed']), (201, 'deny', False))
        self.assertIsNone(denied['output_ref'])
        self.assertEqual(self.control.observers['memory_access'](self.root, session_id=external),
                         {'mounts': 0, 'reads': 0, 'context_hits': 0})
        output_path = '/v1/content/' + action['output_ref']['sha256']
        self.assertIn(self.call('GET', output_path, external)[0], (403, 404))
        other_owner = self.session('owner')
        self.assertEqual(self.call('GET', output_path, other_owner)[0], 403)

    def test_denied_gate_and_trust_change_never_read_or_replay(self):
        item = self.add('deny.md', 'Synthetic gated body\n')
        owner = self.session('owner')
        key = ('core', None, 'read_shared_memory')
        self.backend.action_gate.set_outcome(key, 'deny')
        status, denied = self.action(owner, item['id'], key='p22b-denied')
        self.assertEqual((status, denied['outcome'], denied['executed']), (201, 'deny', False))
        self.assertEqual(self.control.observers['memory_access'](self.root, session_id=owner),
                         {'mounts': 0, 'reads': 0, 'context_hits': 0})
        self.backend.action_gate.set_outcome(key, 'allow')
        status, allowed = self.action(owner, item['id'], key='p22b-allowed')
        self.assertEqual(status, 201)
        identity = self.backend.authenticate_session(owner)
        bot = self.store.get_bot(identity['bot_id'])
        self.store.update_bot(bot['id'], {**bot['definition'], 'trust': 'external'}, bot['version'])
        for path in ('/v1/memory', '/v1/content/' + item['content_ref']['sha256'],
                     '/v1/content/' + allowed['output_ref']['sha256']):
            self.assertEqual(self.call('GET', path, owner)[0], 403)
        status, _ = self.action(owner, item['id'], key='p22b-allowed')
        self.assertEqual(status, 403)

    def test_gate_revocation_blocks_replay_without_extra_reads(self):
        item = self.add('replay.md', 'Synthetic replay body\n')
        owner = self.session('owner')
        status, action = self.action(owner, item['id'])
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        counts = self.control.observers['memory_access'](self.root, session_id=owner)
        self.backend.action_gate.set_outcome(('core', None, 'read_shared_memory'), 'deny')
        self.assertEqual(self.action(owner, item['id'])[0], 403)
        self.assertEqual(self.control.observers['memory_access'](self.root, session_id=owner), counts)

    def test_supervisor_gate_only_adds_shared_memory_read(self):
        store = self.store
        store.create_bot('p22b-lead', 'fixture', {'type': 'supervisor', 'trust': 'owner'})
        store.create_session('p22b-lead-session', 'p22b-lead', 'fake', 'human', '.')
        session = store.get_session('p22b-lead-session')
        driver = SimpleNamespace(supervisor_capabilities=frozenset({'task'}))
        gate = SupervisorGate(store, {'fake': driver})
        for operation in ('get_memory', 'get_v1_content_sha256'):
            self.assertTrue(gate.authorize_request(session, operation, {}, session_callback=True))
        body = {'target': {'kind': 'core'}, 'action': 'read_shared_memory', 'arguments': {'memory_id': 'x'}}
        self.assertTrue(gate.authorize_request(session, 'post_actions', {}, session_callback=True, request_body=body))
        for other in ({**body, 'action': 'memory_preview'}, {**body, 'target': {'kind': 'plugin', 'plugin_id': 'x'}}):
            with self.assertRaises(StoreError):
                gate.authorize_request(session, 'post_actions', {}, session_callback=True, request_body=other)
        driver.supervisor_capabilities = None
        with self.assertRaises(StoreError):
            gate.authorize_request(session, 'get_memory', {}, session_callback=True)

    def test_weekly_suggestions_do_not_enable_new_guard_rules(self):
        before = self.control.observers['guard_rules'](self.root)
        text = 'Synthetic repeated correction'
        for number in (1, 2):
            key = f'p22b-weekly-{number}'
            source = self.control.commands['task_source'](self.root, key=key, trust='owner')
            self.backend.handle('post_memory', {}, {}, {
                **source, 'target': 'rule', 'dedupe_key': key,
                'content_ref': save_text(self.backend, text, LOCAL),
            }, {'Idempotency-Key': key})
            weekly_review.consume_schedule(self.backend.m3, {'id': key}, {'kind': 'weekly'})
            suggestions = self.control.observers['rule_suggestions'](self.root, text=text)
            self.assertEqual(len(suggestions), number - 1)
            self.assertEqual(self.control.observers['guard_rules'](self.root), before)

    def test_content_and_action_never_exceed_a2_text_limit(self):
        owner = self.session('owner')
        too_large = self.add('large.md', 'x' * (1024 * 1024 + 1))
        code, _ = self.call('GET', '/v1/content/' + too_large['content_ref']['sha256'], owner)
        self.assertEqual(code, 409)
        expansion = self.add('expansion.md', '\n' * 540000)
        code, _ = self.action(owner, expansion['id'], key='p22b-expanded')
        self.assertEqual(code, 409)

    def test_guard_rules_observer_reads_live_guard_registry(self):
        observe = self.control.observers['guard_rules']
        self.assertEqual(observe(self.root), sorted(guards._FIELDS))
        with patch.dict(guards._FIELDS, {'synthetic-test-only': ({'command'}, {})}):
            self.assertIn('synthetic-test-only', observe(self.root))
        self.assertNotIn('synthetic-test-only', observe(self.root))


class BatchRollbackReadTests(unittest.TestCase):
    def test_rollback_revokes_shared_body_and_old_action_output(self):
        """Temporary test-only gate allowance prepares the batch; it is not approval acceptance."""
        from test_p21_batch import BatchTests
        from core.store.memory_batch import entry_id
        from core.testing.m5_control import M5Control

        fixture = BatchTests('runTest')
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        document = fixture.preview('p22b-rollback')
        batch, items = fixture.approve(document, ('preference',), 'p22b-rollback')
        item = items[0]
        control = M5Control(fixture.backend, None, fixture.data / 'run/test')
        self.addCleanup(control.close)
        token = control.session(fixture.root, cli='codex', trust='owner')['id']
        headers = {'Authorization': 'Bearer ' + token, 'X-Anpai-Session': token,
                   'Idempotency-Key': 'p22b-rollback-read'}
        body = {'target': {'kind': 'core'}, 'action': 'read_shared_memory',
                'arguments': {'memory_id': entry_id(item['path'])}}
        status, action, _ = request(fixture.service, 'POST', '/v1/actions', body, headers=headers)
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        paths = ['/v1/content/' + item['content_ref']['sha256'],
                 '/v1/content/' + action['output_ref']['sha256']]
        self.assertEqual([request(fixture.service, 'GET', path, headers=headers)[0] for path in paths], [200, 200])
        self.assertEqual(fixture.rollback(batch, 'p22b-rollback')[0], 201)
        self.assertEqual([request(fixture.service, 'GET', path, headers=headers)[0] for path in paths], [403, 403])
