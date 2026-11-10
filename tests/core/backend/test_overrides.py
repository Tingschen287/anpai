"""Reasons open only the owner-rule gate; all execution guards remain in force."""
import concurrent.futures
import json
import threading
import time

from core.api import APIError
from core.backend import Backend, ledger
from core.backend.events import rows
from core.testing import Probe
from test_dispatching import Worker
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

    def setup_run(self, reasoning=False):
        owner, worker = self.bot('owner'), self.bot('worker')
        if reasoning:
            definition = {k: v for k, v in worker.items() if k not in ('id', 'version')}
            definition['executors'] = [{'cli': 'fake', 'model': 'gpt-6.1-sol', 'effort': 'low',
                                        'reasoning': {'default': '低', 'min': '低', 'max': '高'}}]
            worker = self.call('put_bots_id', definition, id=worker['id'], headers={'If-Match': '"1"'})[1]
        session, worker_headers = self.session(worker)
        task = self.task(owner)
        return owner, worker, session, worker_headers, self.run_input(task, session)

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
        self.backend.probe = Probe()
        self.backend.probe.hold_status = 'queued'
        for turn in range(40):
            task = self.patch_task(self.task(owner, change=False), {'state': 'running'})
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
            session, _ = self.session(worker)
            if first == 'run':
                self.make_run(task, session)
                self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=task['id'],
                           headers={'If-Match': f'"{task["revision"]}"'})
            else:
                self.patch_task(task, {'state': 'done'})
                self.error('CONFLICT', 'post_runs', self.run_input(task, session))
