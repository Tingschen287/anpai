import time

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

    def test_dispatch_delivers_finishes_and_replays_without_redo(self):
        owner, worker = self.bot('owner'), self.bot('worker')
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
        owner, worker = self.bot('owner'), self.bot('worker')
        _owner_session, headers = self.session(owner)
        session, _ = self.session(worker)
        task = self.task(owner, headers=headers)
        self.make_run(task, session, headers=headers)
        self.wait_for_runs(1)
        identity = self.backend.authenticate_session(headers['X-Anpai-Session'])
        self.assertEqual(self.worker.principals, [identity['principal']])

    def test_quota_switches_once_but_unknown_never_does(self):
        owner, first, second = self.bot('owner'), self.bot('first'), self.bot('second')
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
        owner = self.bot('owner')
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
