import time
import json
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, Connector, ledger
from core.backend.events import rows
from test_tasks import TaskFixture


class Worker(Connector):
    version, capabilities = 'test', {}

    def __init__(self):
        self.sent, self.quota, self.unknown = [], set(), set()
        self.principals = []

    def start(self, session, executor):
        return 'native-' + session['id']

    def send(self, turn, text):
        self.sent.append((turn.session['bot_id'], turn.id, text))
        self.principals.append(turn.principal)
        if turn.session['bot_id'] in self.quota:
            turn.finish('failed', {'code': 'QUOTA_EXHAUSTED'})
        elif turn.session['bot_id'] in self.unknown:
            turn.finish('unknown', {'code': 'LOST_RESULT'})
        else:
            turn.output('finished\n')
            turn.event('usage', {'input_tokens': 3})
            turn.finish('succeeded')


class DispatchingTests(TaskFixture):
    def open_backend(self):
        self.store = ledger(self.directory)
        self.addCleanup(self.store.close)
        self.worker = Worker()
        self.backend = Backend(self.store, self.directory, {'fake': self.worker})
        self.addCleanup(self.backend.close)

    def wait_for_runs(self, count):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            found = rows(self.store, 'SELECT id FROM runs ORDER BY rowid')
            if len(found) == count:
                current = [self.store.get_run(row['id']) for row in found]
                if all(run['status'] in ('done', 'failed', 'unknown') for run in current):
                    return current
            time.sleep(.02)
        self.fail('runs did not settle')

    def freeze_lease_clock(self):
        self.clock = datetime(2030, 1, 1, tzinfo=timezone.utc)
        format_time = lambda value: value.isoformat().replace('+00:00', 'Z')
        self.enterContext(patch('core.store.sqlite._now', side_effect=lambda: format_time(self.clock)))
        self.enterContext(patch('core.backend.sessions.now',
                                side_effect=lambda seconds=0: format_time(self.clock + timedelta(seconds=seconds))))

    def assert_lease_dispatch_rejected(self, task, session, headers, old):
        self.assertEqual(self.error('CONFLICT', 'post_runs', self.run_input(task, session), headers=headers), 409)
        status = self.store.lease_status(session['id'], lease_id=old['lease_id'],
                                         generation=old['generation'], principal='local')
        self.assertEqual((status['generation'], status['lease_id']), (old['generation'], old['lease_id']))
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(rows(self.store, 'SELECT mid FROM messages'), [])
        self.assertEqual(self.worker.sent, [])

    def test_dispatch_reclaims_expired_window_and_fences_old_handle(self):  # M2 12
        self.freeze_lease_clock()
        owner, worker = self.bot('owner', kind='lead'), self.bot('worker')
        _, owner_headers = self.session(owner)
        session, _ = self.session(worker)
        task = self.task(owner, headers=owner_headers)
        old = self.call('post_session_lease_acquire', {'holder': 'window'}, id=session['id'])[1]
        self.clock += timedelta(seconds=30)  # expiry itself is already expired
        sent = []
        self.worker.send = lambda turn, text: sent.append((turn, text))
        status, run = self.call('post_runs', self.run_input(task, session), headers=owner_headers)
        self.assertEqual(status, 201)
        self.assertEqual(len(sent), 1)
        turn = sent[0][0]
        self.assertEqual(turn.handle[1], old['generation'] + 1)
        self.assertTrue(self.store.lease_status(session['id'], lease_id=turn.handle[0],
                                               generation=turn.handle[1], principal=turn.principal)['can_write'])

        # Even if the old expiry is still in the future, its replaced fence cannot write.
        self.clock -= timedelta(seconds=1)
        ref = self.call('post_v1_content', {'text': 'stale', 'media_type': 'text/plain'})[1]
        body = {'mid': 'stale', 'thread': session['id'], 'to': worker['id'],
                'kind': 'question', 'body_ref': ref}
        old_headers = {'X-Anpai-Lease': old['lease_id'], 'X-Anpai-Fence': str(old['generation'])}
        self.assertEqual(self.error('CONFLICT', 'post_sessions_id_messages', body,
                                    headers=old_headers, id=session['id']), 409)
        self.assertEqual(len(sent), 1)
        self.assertEqual([row['kind'] for row in rows(self.store, 'SELECT kind FROM messages')], ['dispatch'])
        turn.finish('succeeded')
        self.assertEqual(self.wait_for_runs(1)[0]['id'], run['id'])

    def test_dispatch_rejects_unexpired_foreign_window_lease(self):  # M2 12
        self.freeze_lease_clock()
        owner, worker = self.bot('owner', kind='lead'), self.bot('worker')
        _, owner_headers = self.session(owner)
        session, _ = self.session(worker)
        task = self.task(owner, headers=owner_headers)
        old = self.call('post_session_lease_acquire', {'holder': 'window'}, id=session['id'])[1]
        self.clock += timedelta(seconds=29)
        self.assert_lease_dispatch_rejected(task, session, owner_headers, old)

    def test_dispatch_rejects_expired_unconfirmed_terminal_lease(self):  # M2 12
        self.freeze_lease_clock()
        owner, worker = self.bot('owner', kind='lead'), self.bot('worker')
        _, owner_headers = self.session(owner)
        session, _ = self.session(worker)
        task = self.task(owner, headers=owner_headers)
        old = self.call('post_session_lease_acquire', {'holder': 'terminal'}, id=session['id'])[1]
        self.clock += timedelta(seconds=30)
        with patch.object(self.store, 'acquire_lease', wraps=self.store.acquire_lease) as acquire:
            self.assert_lease_dispatch_rejected(task, session, owner_headers, old)
        acquire.assert_called_once()

    def test_dispatch_does_not_reclaim_while_turn_is_unsettled(self):  # M2 06, 12, 13
        self.freeze_lease_clock()
        owner, worker = self.bot('owner', kind='lead'), self.bot('worker')
        _, owner_headers = self.session(owner)
        task = self.task(owner, headers=owner_headers)
        for state in ('running', 'cancel_pending', 'unknown'):
            with self.subTest(state=state):
                session, _ = self.session(worker)
                old = self.call('post_session_lease_acquire', {'holder': 'window'}, id=session['id'])[1]
                self.store.create_turn('previous-' + state, session['id'])
                self.store.transition_session(session['id'], 'busy')
                if state != 'running':
                    self.store.transition_turn('previous-' + state, state)
                if state == 'unknown':
                    self.store.transition_session(session['id'], 'unknown')
                self.clock += timedelta(seconds=30)
                self.assert_lease_dispatch_rejected(task, session, owner_headers, old)

    def test_dispatch_delivers_finishes_and_replays_without_redo(self):
        owner, worker = self.bot('owner', kind='lead'), self.bot('worker')
        session, _ = self.session(worker)
        task = self.task(owner)
        run = self.make_run(task, session, key='once')
        settled, = self.wait_for_runs(1)
        self.assertEqual((settled['status'], settled['tokens_in'], settled['tokens_out']), ('done', 3, None))
        self.assertEqual(settled['id'], self.store.get_turn(run['id'])['id'])
        messages = rows(self.store, 'SELECT kind,"from","to",thread FROM messages')
        self.assertEqual([(m['kind'], m['thread']) for m in messages], [('dispatch', task['id']), ('handoff', task['id'])])
        self.assertEqual(self.make_run(task, session, key='once'), run)
        self.assertEqual(len(self.worker.sent), 1)
        self.assertEqual(self.worker.principals, ['local'])

    def test_dispatch_captures_the_authenticated_bot_principal(self):
        owner, worker = self.bot('owner', kind='lead'), self.bot('worker')
        _owner_session, headers = self.session(owner)
        session, _ = self.session(worker)
        task = self.task(owner, headers=headers)
        self.make_run(task, session, headers=headers)
        self.wait_for_runs(1)
        identity = self.backend.authenticate_session(headers['X-Anpai-Session'])
        self.assertEqual(self.worker.principals, [identity['principal']])

    def test_rule_rejection_keeps_quote_and_masks_credentials(self):
        owner, worker = self.bot('owner', kind='lead'), self.bot('worker')
        session, _ = self.session(worker)
        workspace = self.directory / 'workspace'
        workspace.mkdir()
        self.worker.workspace = workspace
        rules = {'rules': [{'id': 'no-worker', 'op': 'disable', 'target': worker['id'],
                            'quote': '别派这个执行者 password=synthetic-secret'}]}
        (workspace / 'owner-rules.json').write_text(json.dumps(rules))
        with self.assertRaises(APIError) as caught:
            self.make_run(self.task(owner), session)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'CONFLICT'))
        self.assertIn('no-worker', caught.exception.message)
        self.assertIn('别派这个执行者', caught.exception.message)
        self.assertNotIn('synthetic-secret', caught.exception.message)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(self.worker.sent, [])

    def test_dispatch_uses_frozen_policy_date_and_current_selection(self):
        owner, first, second = self.bot('owner', kind='lead'), self.bot('first'), self.bot('second')
        workspace = self.directory / 'workspace'
        workspace.mkdir()
        self.worker.workspace = workspace
        rules = {'rules': [{'id': 'prefer-second', 'op': 'prefer', 'target': second['id'],
                            'quote': '这两天优先第二位', 'since': '2026-11-04', 'until': '2026-11-12'}]}
        (workspace / 'owner-rules.json').write_text(json.dumps(rules))
        from core.testing import Probe
        self.backend.probe = Probe()
        for index, day in enumerate((3, 4, 9, 10, 12, 13), 1):
            with self.subTest(day=day):
                self.backend.probe.policy_at = datetime(2026, 11, day, tzinfo=timezone.utc)
                session, _ = self.session(owner)
                run = self.make_run(self.task(owner), session)
                self.assertEqual(run['executor'], second['id'] if 4 <= day <= 12 else first['id'])
                self.wait_for_runs(index)

    def test_quota_switches_once_but_unknown_never_does(self):
        owner, first, second = self.bot('owner', kind='lead'), self.bot('first'), self.bot('second')
        session, _ = self.session(first)
        self.worker.quota.add(first['id'])
        task = self.task(owner)
        self.make_run(task, session)
        runs = self.wait_for_runs(2)
        self.assertEqual([(run['executor'], run['status']) for run in runs],
                         [(first['id'], 'failed'), (second['id'], 'done')])
        self.assertNotEqual(runs[0]['session_id'], runs[1]['session_id'])
        self.assertEqual(len(self.worker.sent), 2)

        other = self.bot('other')
        other_session, _ = self.session(other)
        self.worker.unknown.add(other['id'])
        self.make_run(task, other_session)
        time.sleep(.15)
        self.assertEqual(self.store.get_run(rows(self.store, 'SELECT id FROM runs ORDER BY rowid DESC LIMIT 1')[0]['id'])['status'],
                         'unknown')
        self.assertEqual(len(rows(self.store, 'SELECT id FROM runs')), 3)
        self.assertEqual(len(self.worker.sent), 3)

    def test_restart_preserves_identity_for_idempotent_retry_only(self):
        owner = self.bot('owner', kind='lead')
        _session, headers = self.session(owner)
        token = headers['X-Anpai-Session']
        body = {'title': 'persisted', 'owner_bot': owner['id'], 'change': True}
        task = created = self.call('post_tasks', body, headers=headers, key='task-key')
        worker, reviewer = self.bot('worker'), self.bot('reviewer')
        worker_session, _ = self.session(worker)
        _reviewer_session, reviewer_headers = self.session(reviewer)
        run_body = self.run_input(task[1], worker_session)
        run = self.call('post_runs', run_body, headers=headers, key='run-key')
        self.wait_for_runs(1)
        review = self.review(task[1], reviewer_headers, key='review-key')
        self.store.close()
        self.open_backend()
        self.backend.start()
        self.assertEqual(self.backend.identities.token(_session['id']), token)
        self.assertEqual(self.call('post_tasks', body, headers=headers, key='task-key'), created)
        self.assertEqual(self.call('post_runs', run_body, headers=headers, key='run-key'), run)
        self.assertEqual(self.review(task[1], reviewer_headers, key='review-key'), review)
        self.assertEqual(self.worker.sent, [])
        with self.assertRaises(APIError) as caught:
            self.call('post_tasks', body, headers=headers, key='new-work')
        self.assertEqual(caught.exception.code, 'CONFLICT')


if __name__ == '__main__':
    import unittest
    unittest.main()
