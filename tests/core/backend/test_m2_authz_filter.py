"""L4 regressions against real ledger transactions and offline connectors."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import threading

from core.backend.events import rows
from core.backend.sessions import save_text
from core.channel import Actor, Channel
from test_tasks import TaskFixture


class L4PermissionsTests(TaskFixture):
    def typed(self, name, kind, trust='owner'):
        return self.call('post_bots', {
            'name': name, 'avatar': 'A', 'type': kind, 'mode': 'resident',
            'executors': [{'cli': 'fake', 'model': 'm1', 'effort': 'low'}],
            'studio': 'test', 'brief': 'test/brief.md',
            'listen': {'version': 1, 'rules': []}, 'trust': trust})[1]

    def test_a03_concurrent_mutations_require_task_supervisor(self):
        owner = self.typed('owner', 'supervisor')
        other = self.typed('other', 'supervisor')
        worker = self.typed('worker', 'worker')
        task = self.task(owner)
        own_session, own = self.session(owner)
        _, unrelated = self.session(other)
        worker_session, worker_headers = self.session(worker)
        barrier = threading.Barrier(2)

        def attempt(kind):
            barrier.wait(timeout=5)
            if kind == 'run':
                return self.error('FORBIDDEN', 'post_runs', self.run_input(task, worker_session),
                                  headers=worker_headers)
            return self.error('FORBIDDEN', 'patch_tasks_id', {'state': 'running'}, id=task['id'],
                              headers={'If-Match': '"1"', **unrelated})

        with ThreadPoolExecutor(2) as pool:
            self.assertEqual(list(pool.map(attempt, ('run', 'patch'))), [403, 403])
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        task = self.patch_task(task, {'state': 'running'}, headers=own)
        supervisor_session, _ = self.session(other)
        self.assertEqual(self.error('FORBIDDEN', 'post_runs', self.run_input(task, supervisor_session)), 403)
        local = self.make_run(task, worker_session)
        stored = self.store.list_messages(local['session_id'])['items']
        self.assertEqual(stored[-1]['from'], 'local')
        second, _ = self.session(worker)
        run = self.make_run(task, second, headers=own)
        self.assertEqual(self.store.list_messages(run['session_id'])['items'][-1]['from'], owner['id'])
        self.assertEqual(self.make_run(self.task(owner), own_session, headers=own)['executor'], worker['id'])

    def test_a04_late_run_completion_does_not_create_read_only_exemption(self):
        owner = self.typed('owner', 'supervisor')
        worker, reviewer = self.typed('worker', 'worker'), self.typed('reviewer', 'worker')
        driver = self.backend.connectors['fake']
        driver.external_isolation = 'tool_policy'
        task = self.patch_task(self.task(owner, change=False), {'state': 'running'})
        session, _ = self.session(worker)
        _, reviewer_headers = self.session(reviewer)
        run = self.make_run(task, session)
        revision = {'If-Match': f'"{task["revision"]}"'}
        self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=task['id'], headers=revision)
        self.settle(run)
        self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=task['id'], headers=revision)
        self.review(task, reviewer_headers)
        self.assertEqual(self.patch_task(task, {'state': 'done'})['state'], 'done')

    def test_a15_wrong_recipient_and_out_of_order_forward_never_enter_ledger(self):
        sender = self.typed('sender', 'worker')
        recipient = self.typed('recipient', 'worker')
        stranger = self.typed('stranger', 'worker', 'external')
        session, headers = self.session(recipient)
        self.session(stranger)
        _, unrelated_headers = self.session(self.typed('unrelated', 'worker'))
        _, sender_headers = self.session(sender)
        lease = self.call('post_session_lease_acquire', {'holder': 'window'}, id=session['id'])[1]
        fence = {'X-Anpai-Lease': lease['lease_id'], 'X-Anpai-Fence': str(lease['generation'])}
        ref = save_text(self.backend, 'private message', 'local')
        body = {'mid': 'input', 'thread': 'channel', 'kind': 'receipt',
                'to': sender['id'], 'body_ref': ref}

        self.assertEqual(self.error('FORBIDDEN', 'post_sessions_id_messages', body,
                                    headers=fence, id=session['id']), 403)
        self.assertEqual(rows(self.store, 'SELECT mid FROM messages'), [])
        forward = dict(body, mid='next')
        self.assertEqual(self.error('NOT_FOUND', 'post_messages_mid_forward', forward,
                                    headers=headers, mid='source'), 404)
        Channel(self.store).deliver(dict(body, mid='source', to=recipient['id']),
                                    actor=Actor.from_bot(self.store, sender['id']), session_id=session['id'])
        self.assertEqual(self.error('FORBIDDEN', 'post_messages_mid_forward', forward,
                                    headers=unrelated_headers, mid='source'), 403)
        self.assertEqual(self.error('FORBIDDEN', 'post_messages_mid_forward',
                                    dict(forward, body_ref=save_text(self.backend, 'unshared', 'local')),
                                    headers=headers, mid='source'), 403)
        self.assertEqual(self.error('FORBIDDEN', 'post_messages_mid_forward', dict(forward, to=stranger['id']),
                                    headers=sender_headers, mid='source'), 403)
        self.assertEqual(self.call('post_messages_mid_forward', forward, headers=headers, mid='source')[0], 201)
        self.assertEqual(rows(self.store, 'SELECT mid FROM messages ORDER BY rowid'),
                         [{'mid': 'source'}, {'mid': 'next'}])


class L4FilterTests(TaskFixture):
    def test_a17_filters_structured_stream_and_handoff_before_hashing(self):
        worker = self.backend.connectors['fake']
        worker.workspace = self.directory / 'workspace'
        studio = worker.workspace / 'test'
        studio.mkdir(parents=True)
        known = 'fixture-registered-value-73'
        multiline = 'fixture-multiline-start\nfixture-multiline-end'
        field = 'fixture-opaque-value-19'
        self.backend.intake.files.secrets = (known, multiline)

        def send(turn, text):
            turn.output('log ' + known[:10])
            turn.output(known[10:] + '\n')
            for line in multiline.splitlines():
                turn.output(line + '\n')
            turn.event('tool_result', {'content': 'tool ' + known + '\n',
                                       'details': [{'api_key': field, 'ordinary': known}]})
            (studio / 'fixture.txt').write_text(f'file {known}\npassword={field}', encoding='utf-8')
            turn.finish('succeeded')
            turn.event('tool_result', {'content': known, 'details': {'authorization': field}})

        worker.send = send
        owner, executor = self.bot('owner'), self.bot('executor')
        session, _ = self.session(executor)
        self.addCleanup(self.backend.close)
        run = self.make_run(self.task(owner), session)
        self.assertEqual(self.store.get_turn(run['id'])['state'], 'succeeded')
        expected = ('log [REDACTED]\n[REDACTED]\ntool [REDACTED]\n'
                    '\nArtifact: fixture.txt\nfile [REDACTED]\npassword=[REDACTED]')
        history = self.store.list_messages(session['id'])['items']
        ref = history[-1]['body_ref']
        self.assertEqual(ref['sha256'], hashlib.sha256(expected.encode()).hexdigest())
        self.assertEqual((self.directory / ref['path']).read_text(), expected)
        page = self.backend.events.page(0, 100)
        late = [event['data']['payload'] for event in page['items']
                if event['type'] == 'session.turn_event' and event['data']['late']]
        self.assertEqual(late, [{'content': '[REDACTED]', 'details': {'authorization': '[REDACTED]'}}])
        stream = json.dumps(page)
        persisted = '\n'.join(self.store._conn.iterdump())
        for secret in (known, field, *multiline.splitlines()):
            self.assertNotIn(secret, stream)
            self.assertNotIn(secret, persisted)
        self.assertIn('"api_key": "[REDACTED]"', stream)
