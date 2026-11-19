"""Reasons open only the owner-rule gate; all execution guards remain in force."""
import concurrent.futures
import json
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger
from core.backend.events import rows
from core.identity import ProofAuthority
from core.store import StoreError
from core.testing import Probe
from test_dispatching import Worker
from test_backend import Proofs
from test_tasks import TaskFixture


class CapturingWorker(Worker):
    def __init__(self):
        super().__init__()
        self.opened = []

    def start(self, session, executor):
        self.opened.append(dict(executor))
        return super().start(session, executor)


class OverrideTests(TaskFixture):
    def open_backend(self):
        self.store = ledger(self.directory)
        self.addCleanup(self.store.close)
        self.worker = CapturingWorker()
        self.backend = Backend(self.store, self.directory, {'fake': self.worker})
        self.addCleanup(self.backend.close)
        self.backend.probe = Probe()
        self.backend.probe.dispatch_quota = {'tiers': {'frontier': 'ok'}}
        self.workspace = self.directory / 'workspace'
        self.workspace.mkdir(exist_ok=True)
        self.worker.workspace = self.workspace

    def rules(self, worker, *ops):
        rules = [{'id': 'rule-' + op, 'op': op, 'target': worker['id'],
                  'quote': 'owner ' + op + ' password=quote-secret'} for op in ops]
        (self.workspace / 'owner-rules.json').write_text(json.dumps({'rules': rules}))

    def test_active_task_effort_rejections_do_not_prepare_orphan_sessions(self):
        _, worker, _, _, body = self.setup_run(reasoning=True)
        held = []
        self.worker.send = lambda turn, text: held.append(turn)
        self.call('post_runs', body)
        idle, _ = self.session(worker)
        opened = len(self.worker.opened)
        stored = rows(self.store, 'SELECT id FROM sessions')
        request = {**body, 'session_id': idle['id'], 'effort': 'high', 'effort_reason': '需要推理'}
        for _ in range(3):
            self.error('CONFLICT', 'post_runs', request)
        self.assertEqual(len(self.worker.opened), opened)
        self.assertEqual(rows(self.store, 'SELECT id FROM sessions'), stored)
        held[0].finish('succeeded')

    def setup_run(self, reasoning=False):
        owner, worker = self.typed_bot('supervisor'), self.typed_bot('worker')
        if reasoning:
            definition = {k: v for k, v in worker.items() if k not in ('id', 'version')}
            definition['executors'] = [{'cli': 'fake', 'model': 'gpt-6.1-sol', 'effort': 'low',
                                        'reasoning': {'default': '低', 'min': '低', 'max': '高'}}]
            worker = self.call('put_bots_id', definition, id=worker['id'], headers={'If-Match': '"1"'})[1]
        session, worker_headers = self.session(worker)
        task = self.task(owner)
        return owner, worker, session, worker_headers, self.run_input(task, session)

    def typed_bot(self, kind, *, name=None, trust='owner'):
        # Names and brief prose are deliberately unrelated to the authority fact.
        definition = {'name': name or 'arbitrary', 'avatar': 'A', 'type': kind, 'mode': 'resident',
                      'executors': [{'cli': 'fake', 'model': 'm1', 'effort': 'low'}],
                      'studio': 'test', 'brief': 'test/brief.md',
                      'listen': {'version': 1, 'rules': []}, 'trust': trust}
        return self.call('post_bots', definition)[1]

    def denial_audits(self):
        return [json.loads(row['response']) for row in rows(
            self.store, "SELECT response FROM idempotency WHERE method='INTERNAL' AND path='/dispatch/denied'")]

    def assert_reason_denied(self, body, headers):
        opened, sent = len(self.worker.opened), len(self.worker.sent)
        runs = rows(self.store, 'SELECT id FROM runs')
        audits = len(self.denial_audits())
        self.assertEqual(self.error('FORBIDDEN', 'post_runs', body, headers=headers), 403)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), runs)
        self.assertEqual((len(self.worker.opened), len(self.worker.sent)), (opened, sent))
        self.assertEqual(len(self.denial_audits()), audits + 1)
        self.assertEqual(self.denial_audits()[-1]['code'], 'FORBIDDEN')

    def test_window_and_supervisor_can_override_and_adjust_effort(self):
        owner, worker, _, _, body = self.setup_run(reasoning=True)
        _, supervisor = self.session(owner)
        self.rules(worker, 'demote', 'disable')
        for headers in ({}, supervisor):
            with self.subTest(caller=headers != {}):
                task = self.task(owner)
                request = {**body, 'task_id': task['id'], 'effort': 'high',
                           'override_reason': 'owner 决定覆盖', 'effort_reason': '需要推理'}
                run = self.call('post_runs', request, headers=headers)[1]
                self.wait_done(run)
                self.assertEqual(run['effort'], 'high')
                context = run['dispatch_context']
                self.assertEqual(context['override_reason'], request['override_reason'])
                self.assertEqual(context['effort_reason'], request['effort_reason'])
                self.assertEqual(context['bot_id'], owner['id'] if headers else None)
                self.assertEqual([hit['id'] for hit in context['owner_rules']], ['rule-demote', 'rule-disable'])
        self.assertEqual(self.denial_audits(), [])

    def test_non_supervisors_denied_even_when_task_owner_and_normal_dispatch_survives(self):
        _, _, _, _, body = self.setup_run(reasoning=True)
        for kind in ('worker', 'executor', 'reviewer', 'review', 'plugin', 'lead'):
            bot = self.typed_bot(kind, name='supervisor')
            _, headers = self.session(bot)
            task = self.task(bot)  # Task.owner_bot is not a supervisor grant.
            request = {**body, 'task_id': task['id']}
            for field in ('override_reason', 'effort_reason'):
                with self.subTest(kind=kind, field=field):
                    self.assert_reason_denied({**request, field: '拒绝 token=denial-secret'}, headers)
            self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        for audit in self.denial_audits():
            self.assertEqual(audit['caller']['role'], 'owner')
            self.assertIn('token=[REDACTED]', json.dumps(audit))
        self.assertNotIn('denial-secret', '\n'.join(self.store._conn.iterdump()))
        # A refusal must not poison the original idempotency key or ordinary dispatch.
        denied = {**request, 'effort_reason': '没有权限'}
        self.error('FORBIDDEN', 'post_runs', denied, headers=headers, key='retry-normal')
        run = self.call('post_runs', request, headers=headers, key='retry-normal')[1]
        self.wait_done(run)

    def test_event_external_and_forged_session_bindings_are_denied(self):
        owner, worker, _, worker_headers, body = self.setup_run()
        for origin, role in (('event', 'external'), ('event', 'owner'), ('human', 'external')):
            sid = uuid.uuid4().hex
            self.store.create_session(sid, owner['id'], 'fake', origin, 'test', bot_version=owner['version'])
            token = self.backend.identities.issue(sid, owner['id'], role)
            for field in ('override_reason', 'effort_reason'):
                with self.subTest(origin=origin, role=role, field=field):
                    self.assert_reason_denied({**body, field: '有原因也不行'}, {'X-Anpai-Session': token})
        # A token claiming the supervisor bot cannot borrow a worker's ledger session.
        sid = uuid.uuid4().hex
        self.store.create_session(sid, worker['id'], 'fake', 'human', 'test', bot_version=worker['version'])
        borrowed = self.backend.identities.issue(sid, owner['id'], 'owner')
        for headers in ({'X-Anpai-Session': 'invented'}, {'X-Anpai-Session': borrowed}, worker_headers):
            self.assert_reason_denied({**body, 'override_reason': '伪装主管'}, headers)
        # Conversely a worker token and a supervisor's requested execution session remain
        # the worker's identity; RunInput.session_id is never the caller's authority.
        supervisor_session, _ = self.session(owner)
        borrowed_body = self.run_input(self.store.get_task(body['task_id']), supervisor_session)
        self.assert_reason_denied({**borrowed_body, 'effort_reason': '借用会话'}, worker_headers)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(self.worker.sent, [])

    def test_supervisor_identity_survives_unrelated_bot_edit_and_restart(self):
        owner, worker, _, _, body = self.setup_run()
        _, headers = self.session(owner)
        definition = self.store.get_bot(owner['id'])['definition']
        definition['name'] = 'renamed without changing authority'
        self.call('put_bots_id', definition, id=owner['id'], headers={'If-Match': '"1"'})
        self.rules(worker, 'disable')
        request = {**body, 'override_reason': '仍是主管'}
        run = self.call('post_runs', request, headers=headers, key='supervisor-edit')[1]
        self.wait_done(run)
        self.backend.close()
        self.store.close()
        self.open_backend()
        self.backend.start()
        self.assertEqual(self.call('post_runs', request, headers=headers, key='supervisor-edit')[1], run)
        self.assertEqual(self.worker.sent, [])

    def test_worker_and_reviewer_cannot_dispatch_without_a_reason_either(self):
        _, _, _, _, body = self.setup_run()
        for kind in ('worker', 'reviewer'):
            caller = self.typed_bot(kind)
            _, headers = self.session(caller)
            request = {**body, 'task_id': self.task(caller)['id']}
            self.assert_reason_denied({**request, 'override_reason': '无权强派'}, headers)
            self.assert_reason_denied({**request, 'effort_reason': '无权调整'}, headers)
            self.error('FORBIDDEN', 'post_runs', request, headers=headers)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        run = self.call('post_runs', body)[1]
        self.wait_done(run)

    def test_forged_principal_and_bot_versions_do_not_grant_supervisor_rights(self):
        owner, worker, _, worker_headers, body = self.setup_run()
        session, headers = self.session(owner)
        who = self.backend.authenticate_session(headers['X-Anpai-Session'])
        with patch.object(self.backend, 'authenticate_session', return_value={**who, 'principal': 'local'}):
            self.assert_reason_denied({**body, 'override_reason': '伪装窗口'}, headers)
        with patch.object(self.backend, 'authenticate_session', return_value={**who, 'role': 'window'}):
            self.assert_reason_denied({**body, 'effort_reason': '伪装窗口'}, headers)
        definition = self.store.get_bot(owner['id'])['definition']
        definition['type'] = 'worker'
        self.call('put_bots_id', definition, id=owner['id'], headers={'If-Match': '"1"'})
        self.assert_reason_denied({**body, 'override_reason': '旧主管已撤权'}, headers)
        definition = self.store.get_bot(worker['id'])['definition']
        definition['type'] = 'supervisor'
        self.call('put_bots_id', definition, id=worker['id'], headers={'If-Match': '"1"'})
        self.assert_reason_denied({**body, 'override_reason': '旧执行会话不升权'}, worker_headers)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])

    def wait_done(self, run):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            if self.store.get_run(run['id'])['status'] == 'done':
                return
            time.sleep(.01)
        self.fail('run did not settle')

    def test_all_hits_redacted_and_bound_to_principal_replay_and_restart(self):
        owner, worker, session, _, body = self.setup_run()
        _, headers = self.session(owner)
        self.rules(worker, 'demote', 'disable')
        for reason in (None, '', ' \n\t'):
            request = body if reason is None else {**body, 'override_reason': reason}
            with self.assertRaises(APIError) as caught:
                self.call('post_runs', request, headers=headers)
            self.assertIn(caught.exception.status, (400, 409))
            if reason is None:
                self.assertIn('rule-demote', caught.exception.message)
                self.assertIn('owner demote', caught.exception.message)
        self.assertEqual(self.worker.sent, [])
        request = {**body, 'override_reason': '需要强派 token=reason-secret'}
        with self.assertNoLogs(level='WARNING'):
            run = self.call('post_runs', request, headers=headers, key='override')[1]
        self.wait_done(run)
        context = run['dispatch_context']
        self.assertEqual((context['principal'], context['bot_id']),
                         ('session:' + self.backend.authenticate_session(headers['X-Anpai-Session'])['session_id'], owner['id']))
        self.assertEqual(context['override_reason'], '需要强派 token=[REDACTED]')
        self.assertEqual([hit['id'] for hit in context['owner_rules']], ['rule-demote', 'rule-disable'])
        self.assertTrue(all(hit['owner_quote'].endswith('password=[REDACTED]') for hit in context['owner_rules']))
        for secret in ('quote-secret', 'reason-secret'):
            self.assertNotIn(secret, '\n'.join(self.store._conn.iterdump()))
        self.assertEqual(self.call('post_runs', request, headers=headers, key='override')[1], run)
        self.assertEqual(len(self.worker.sent), 1)
        self.backend.close()
        self.store.close()
        self.open_backend()
        self.backend.start()
        restored = self.call('get_runs_id', id=run['id'])[1]
        self.assertEqual(restored['dispatch_context'], context)
        self.assertEqual(self.call('get_v1_tasks_id_runs', id=body['task_id'])[1]['items'][0]['dispatch_context'], context)
        self.assertEqual(self.call('post_runs', request, headers=headers, key='override')[1], run)
        self.assertEqual(self.worker.sent, [])

    def test_prefer_allows_explicit_without_reason(self):
        _, worker, _, _, body = self.setup_run()
        self.rules(worker, 'prefer')
        run = self.call('post_runs', body)[1]
        self.wait_done(run)
        self.assertEqual(run['executor'], worker['id'])
        self.assertEqual(run['dispatch_context']['owner_rules'], [])

    def test_owner_reason_cannot_bypass_model_effort_lease_or_unknown(self):
        _, worker, session, _, body = self.setup_run()
        self.rules(worker, 'disable')
        body['override_reason'] = 'owner 的覆盖原因'
        for changes in ({'model': 'invalid'}, {'effort': 'over-max'}, {'effort': 'high', 'effort_reason': '需要'}):
            self.error('CONFLICT', 'post_runs', {**body, **changes})
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=session['id'])[1]
        self.error('CONFLICT', 'post_runs', body)
        self.call('post_session_lease_release', {k: lease[k] for k in ('lease_id', 'generation')}, id=session['id'])
        self.store.transition_session(session['id'], 'unknown')
        self.error('CONFLICT', 'post_runs', body)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(self.worker.sent, [])

    def test_effort_reason_range_model_and_frontier_checks_then_actual_launch(self):
        _, worker, session, _, body = self.setup_run(reasoning=True)
        self.rules(worker, 'disable')
        body['override_reason'] = '覆盖规则'
        for reason in (None, '', ' \t\n'):
            request = {**body, 'effort': 'high'}
            if reason is not None:
                request['effort_reason'] = reason
            with self.assertRaises(APIError):
                self.call('post_runs', request)
        for changes in ({'effort': 'max'}, {'effort': 'over-max'}, {'model': 'invalid'}):
            self.error('CONFLICT', 'post_runs', {**body, **changes, 'effort_reason': '复杂'})
        for quota in (None, {'tiers': {'frontier': 'ok'}, 'slots': {'balanced': {'limit': 1, 'used': 1}}}):
            self.backend.probe.dispatch_quota = quota
            self.error('CONFLICT', 'post_runs', {**body, 'effort': 'high', 'effort_reason': '复杂'})
        self.backend.probe.dispatch_quota = {'tiers': {'frontier': 'ok'}}
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=session['id'])[1]
        before = len(self.worker.opened)
        self.error('CONFLICT', 'post_runs', {**body, 'effort': 'high', 'effort_reason': '复杂'})
        self.assertEqual(len(self.worker.opened), before)
        self.call('post_session_lease_release', {k: lease[k] for k in ('lease_id', 'generation')}, id=session['id'])
        request = {**body, 'effort': 'high', 'effort_reason': '复杂 api_key=effort-secret'}
        run = self.call('post_runs', request)[1]
        self.wait_done(run)
        self.assertEqual((run['effort'], self.worker.opened[-1]['effort']), ('high', 'high'))
        self.assertNotEqual(run['session_id'], session['id'])
        self.assertEqual(run['dispatch_context']['effort_reason'], '复杂 api_key=[REDACTED]')
        self.assertNotIn('effort-secret', '\n'.join(self.store._conn.iterdump()))

    def test_a18_resume_rejects_effort_override_mismatched_to_version(self):
        _, _, _, _, body = self.setup_run(reasoning=True)
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        self.backend.proofs = Proofs()
        run = self.call('post_runs', {**body, 'effort': 'high', 'effort_reason': '需要推理'})[1]
        self.wait_done(run)
        self.store.transition_session(run['session_id'], 'ended')
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=run['session_id'])[1]
        with self.assertRaises(APIError) as rejected:
            self.call('post_session_resume', {'lease_id': lease['lease_id'], 'generation': lease['generation'],
                'confirm': True, 'proof': 'p' * 32}, id=run['session_id'])
        self.assertEqual(rejected.exception.code, 'CONFLICT')
        self.assertIn('配置', rejected.exception.message)

    def test_a18_resume_uses_requested_model_not_reported_actual_model(self):
        _, _, session, _, body = self.setup_run()
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        self.backend.proofs = Proofs()
        self.worker.send = lambda turn, text: turn.finish('succeeded', {'model': 'actual-model'})
        run = self.call('post_runs', body)[1]
        self.wait_done(run)
        self.assertEqual(self.store.get_run(run['id'])['model'], 'actual-model')
        self.store.transition_session(session['id'], 'ended')
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=session['id'])[1]
        loaded = []
        self.worker.resume = lambda old, new, executor: loaded.append(executor)
        resumed = self.call('post_session_resume', {'lease_id': lease['lease_id'],
            'generation': lease['generation'], 'confirm': True, 'proof': 'p' * 32}, id=session['id'])[1]
        self.assertEqual((resumed['bot_version'], loaded[0]['model'], loaded[0]['effort']), (1, 'm1', 'low'))

    def test_a18_mismatch_rejection_commits_confirmed_unknown_run_settlement(self):
        owner, worker, _, _, initial = self.setup_run(reasoning=True)
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        self.backend.proofs = Proofs()
        held = []
        self.worker.send = lambda turn, text: held.append(turn)
        for action in ('cancel', 'redispatch'):
            with self.subTest(action=action):
                task = self.store.get_task(initial['task_id']) if action == 'cancel' else self.task(owner)
                run = self.call('post_runs', {**initial, 'task_id': task['id'],
                    'effort': 'high', 'effort_reason': '需要推理'})[1]
                held[-1].finish('unknown', {'code': 'LOST_RESULT'})
                deadline = time.monotonic() + 5
                while self.store.get_run(run['id'])['status'] != 'unknown' and time.monotonic() < deadline:
                    time.sleep(.01)
                self.assertEqual(self.store.get_run(run['id'])['status'], 'unknown')
                self.assertTrue(held[-1].stopped('execution_stopped', {'process': 'exited'}))
                sid = run['session_id']
                lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)[1]
                request = {'lease_id': lease['lease_id'], 'generation': lease['generation'],
                           'confirm': True, 'proof': 'p' * 32}
                for _ in range(2):
                    with self.assertRaises(APIError) as rejected:
                        self.call('post_session_resume', request, id=sid, key='retry-mismatch')
                    self.assertEqual((rejected.exception.status, rejected.exception.code), (409, 'CONFLICT'))
                    self.assertIn('配置', rejected.exception.message)
                    self.assertEqual(self.store.get_run(run['id'])['status'], 'failed')
                self.assertEqual(len(rows(self.store, 'SELECT turn_id FROM turn_unknown_resolutions WHERE turn_id=?',
                                          run['id'])), 1)
                self.call('post_session_lease_release', {k: lease[k] for k in ('lease_id', 'generation')}, id=sid)
                if action == 'redispatch':
                    new_session, _ = self.session(worker)
                    replacement = self.make_run(task, new_session)
                    held[-1].finish('succeeded')
                    self.wait_done(replacement)
                self.assertEqual(self.patch_task(task, {'state': 'dropped'})['state'], 'dropped')

    def test_a18_mismatch_with_terminal_run_does_not_consume_resume_proof(self):
        _, _, _, _, body = self.setup_run(reasoning=True)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        authority = self.backend.proofs = ProofAuthority(self.store, 'local', b'x' * 32)
        run = self.call('post_runs', {**body, 'effort': 'high', 'effort_reason': '需要推理'})[1]
        self.wait_done(run)
        sid = run['session_id']
        self.store.transition_session(sid, 'ended')
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)[1]
        proof = authority.issue_resume(b'fixture-peer', uuid.uuid4().hex, sid,
                                       lease['lease_id'], lease['generation'])['proof']
        request = {'lease_id': lease['lease_id'], 'generation': lease['generation'],
                   'confirm': True, 'proof': proof}
        before = len(rows(self.store, 'SELECT key FROM idempotency'))
        for _ in range(2):
            with self.assertRaises(APIError) as rejected:
                self.call('post_session_resume', request, id=sid, key='terminal-mismatch')
            self.assertEqual((rejected.exception.status, rejected.exception.code), (409, 'CONFLICT'))
            self.assertIn('配置', rejected.exception.message)
            self.assertEqual(len(rows(self.store, 'SELECT key FROM idempotency')), before)
            self.assertEqual(self.store.get_run(run['id'])['status'], 'done')
        with patch.object(self.store, 'require_resume_executor'):
            status, resumed = self.call('post_session_resume', request, id=sid, key='terminal-mismatch')
        self.assertEqual(status, 201)
        self.assertNotEqual(resumed['id'], sid)
        self.error('HUMAN_PROOF_REQUIRED', 'post_session_resume', request, id=sid)

    def test_a18_mismatch_rolls_back_unknown_turn_if_run_already_terminal(self):
        _, _, _, _, body = self.setup_run(reasoning=True)
        self.store.register_principal('local', 'human', 'mac_signed')
        self.store.register_owner('local')
        authority = self.backend.proofs = ProofAuthority(self.store, 'local', b'x' * 32)
        held = []
        self.worker.send = lambda turn, text: held.append(turn)
        run = self.call('post_runs', {**body, 'effort': 'high', 'effort_reason': '需要推理'})[1]
        held[0].finish('unknown', {'code': 'LOST_RESULT'})
        deadline = time.monotonic() + 5
        while self.store.get_run(run['id'])['status'] != 'unknown' and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertEqual(self.store.get_run(run['id'])['status'], 'unknown')
        self.assertTrue(held[0].stopped('execution_stopped', {'process': 'exited'}))
        self.store.transition_run(run['id'], 'failed')
        sid = run['session_id']
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=sid)[1]
        proof = authority.issue_resume(b'fixture-peer', uuid.uuid4().hex, sid,
                                       lease['lease_id'], lease['generation'])['proof']
        request = {'lease_id': lease['lease_id'], 'generation': lease['generation'],
                   'confirm': True, 'proof': proof}
        before = len(rows(self.store, 'SELECT key FROM idempotency'))
        self.assertEqual(self.error('CONFLICT', 'post_session_resume', request, id=sid), 409)
        self.assertEqual(len(rows(self.store, 'SELECT key FROM idempotency')), before)
        self.assertEqual(rows(self.store, 'SELECT turn_id FROM turn_unknown_resolutions WHERE turn_id=?', run['id']), [])
        with patch.object(self.store, 'require_resume_executor'):
            self.assertEqual(self.call('post_session_resume', request, id=sid)[0], 201)
        self.assertEqual(len(rows(self.store, 'SELECT turn_id FROM turn_unknown_resolutions WHERE turn_id=?',
                                  run['id'])), 1)

    def test_a18_old_version_resume_loads_original_executor(self):
        _, worker, session, _, _ = self.setup_run()
        self.store.register_principal('owner', 'human', 'mac_signed')
        self.store.register_owner('owner')
        self.backend.proofs = Proofs()
        self.store.transition_session(session['id'], 'ended')
        changed = {k: v for k, v in worker.items() if k not in ('id', 'version')}
        changed['executors'] = [{'cli': 'fake', 'model': 'new-model', 'effort': 'high'}]
        self.call('put_bots_id', changed, id=worker['id'], headers={'If-Match': '"1"'})
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=session['id'])[1]
        seen = []
        self.worker.resume = lambda old, new, executor: seen.append(executor)
        resumed = self.call('post_session_resume', {'lease_id': lease['lease_id'], 'generation': lease['generation'],
            'confirm': True, 'proof': 'p' * 32}, id=session['id'])[1]
        self.assertEqual((resumed['bot_version'], seen[0]['model'], seen[0]['effort']), (1, 'm1', 'low'))

    def test_a10_expired_window_effort_races_late_renewal(self):
        owner, _, session, _, body = self.setup_run(reasoning=True)
        clock = [datetime(2030, 1, 1, tzinfo=timezone.utc)]
        format_time = lambda value: value.isoformat().replace('+00:00', 'Z')
        request = {**body, 'effort': 'high', 'effort_reason': '需要推理'}
        with patch('core.store.sqlite._now', side_effect=lambda: format_time(clock[0])), \
                patch('core.backend.sessions.now',
                      side_effect=lambda seconds=0: format_time(clock[0] + timedelta(seconds=seconds))):
            old = self.call('post_session_lease_acquire', {'holder': 'window'}, id=session['id'])[1]
            resource = self.store.lease_status(session['id'])['resource_id']
            self.error('CONFLICT', 'post_runs', request)
            clock[0] += timedelta(seconds=30)
            barrier = threading.Barrier(2)

            def dispatch():
                barrier.wait()
                return self.call('post_runs', request)[1]

            def renew():
                barrier.wait()
                try:
                    self.store.renew_lease(resource, old['lease_id'], old['generation'],
                                           format_time(clock[0] + timedelta(seconds=30)))
                    return 'renewed'
                except StoreError as error:
                    return error.code

            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                future = pool.submit(dispatch)
                renewal = pool.submit(renew)
                run = future.result(timeout=10)
                self.assertEqual(renewal.result(timeout=10), 'CONFLICT')
            self.wait_done(run)
            self.assertNotEqual(run['session_id'], session['id'])
            self.assertEqual(run['effort'], 'high')
            self.store.release_lease(resource, old['lease_id'], old['generation'])
            self.store.acquire_lease(resource, 'local', 'terminal', format_time(clock[0] + timedelta(seconds=30)))
            clock[0] += timedelta(seconds=30)
            next_task = self.task(owner)
            self.error('CONFLICT', 'post_runs', {**request, 'task_id': next_task['id']})

    def test_frontier_unknown_exhausted_do_not_launch_or_fallback(self):
        _, worker, session, _, body = self.setup_run(reasoning=True)
        self.rules(worker, 'disable')
        definition = self.store.get_bot(worker['id'])['definition']
        definition['executors'][0]['reasoning']['max'] = '最高'
        worker = self.call('put_bots_id', definition, id=worker['id'], headers={'If-Match': '"2"'})[1]
        session, _ = self.session(worker)
        body = {**self.run_input(self.store.get_task(body['task_id']), session),
                'override_reason': '覆盖规则', 'effort_reason': '必须用最高', 'effort': 'max'}
        for status in ('unknown', 'exhausted'):
            self.backend.probe.dispatch_quota = {'tiers': {'frontier': status}}
            with self.assertRaises(APIError) as caught:
                self.call('post_runs', body)
            self.assertIn('owner', caught.exception.message)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(self.worker.sent, [])

    def test_reason_does_not_allow_self_review(self):
        _, worker, _, headers, body = self.setup_run()
        self.rules(worker, 'disable')
        run = self.call('post_runs', {**body, 'override_reason': '只解除规则'})[1]
        self.wait_done(run)
        self.error('FORBIDDEN', 'post_reviews', {'task_id': body['task_id'], 'revision': body['task_revision'],
                   'verdict': 'pass', 'notes_ref': {'path': 'reviews/notes.md', 'sha256': 'a' * 64}}, headers=headers)

    def test_reasoning_quota_failure_stays_stopped_after_bot_settings_change(self):
        _, worker, _, _, body = self.setup_run(reasoning=True)
        self.bot('successor')
        def fail_after_update(turn, text):
            self.worker.sent.append((turn.session['bot_id'], turn.id, text))
            definition = self.store.get_bot(worker['id'])['definition']
            definition['executors'][0].pop('reasoning')
            self.call('put_bots_id', definition, id=worker['id'], headers={'If-Match': '"2"'})
            turn.finish('failed', {'code': 'QUOTA_EXHAUSTED'})
        self.worker.send = fail_after_update
        run = self.call('post_runs', body)[1]
        time.sleep(.15)
        self.assertEqual(self.store.get_run(run['id'])['status'], 'failed')
        self.assertEqual(len(rows(self.store, 'SELECT id FROM runs')), 1)
        self.assertEqual(len(self.worker.sent), 1)


class CompletionRaceTests(TaskFixture):
    def test_new_run_and_completion_are_serialized_in_the_same_transaction(self):
        owner, worker = self.bot('owner'), self.bot('worker')
        _, reviewer = self.session(self.bot('reviewer'))
        self.backend.probe = Probe()
        self.backend.probe.hold_status = 'queued'
        for turn in range(40):
            task = self.patch_task(self.task(owner, change=False), {'state': 'running'})
            self.review(task, reviewer)
            session, _ = self.session(worker)
            barrier = threading.Barrier(2)
            def operation(which):
                barrier.wait(timeout=5)
                try:
                    if which == 'run':
                        self.make_run(task, session)
                    else:
                        self.patch_task(task, {'state': 'done'})
                    return True
                except APIError as exc:
                    self.assertIn(exc.status, (409, 422))
                    return False
            with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                self.assertEqual(sum(pool.map(operation, ('run', 'done'))), 1)
            final = self.store.get_task(task['id'])
            runs = self.call('get_v1_tasks_id_runs', id=task['id'])[1]['items']
            self.assertFalse(final['state'] == 'done' and runs)
        # Force each ordering as well, independent of the OS scheduler.
        for first in ('run', 'done'):
            task = self.patch_task(self.task(owner, change=False), {'state': 'running'})
            self.review(task, reviewer)
            session, _ = self.session(worker)
            if first == 'run':
                self.make_run(task, session)
                self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=task['id'],
                           headers={'If-Match': f'"{task["revision"]}"'})
            else:
                self.patch_task(task, {'state': 'done'})
                self.error('CONFLICT', 'post_runs', self.run_input(task, session))
