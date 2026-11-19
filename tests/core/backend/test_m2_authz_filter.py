"""L4 regressions against real ledger transactions and offline connectors."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import threading

from core.api import APIError
from core.backend import seed
from core.backend.events import rows
from core.backend.redact import redact
from core.backend.sessions import save_text
from core.channel import Actor, Channel, ChannelError
from core.store import StoreError
from test_tasks import FakeConnector, TaskFixture


class ToolPolicyFake(FakeConnector):
    external_isolation = 'tool_policy'


class L4PermissionsTests(TaskFixture):
    def typed(self, name, kind, trust='owner'):
        return self.call('post_bots', {
            'name': name, 'avatar': 'A', 'type': kind, 'mode': 'resident',
            'executors': [{'cli': 'fake', 'model': 'm1', 'effort': 'low'}],
            'studio': 'test', 'brief': 'test/brief.md',
            'listen': {'version': 1, 'rules': []}, 'trust': trust})[1]

    def test_worker_dispatch_denied_before_active_task_with_free_workdir(self):
        owner = self.typed('owner', 'supervisor')
        worker = self.typed('worker', 'worker')
        _, supervisor_headers = self.session(owner)
        first, _ = self.session(worker)
        (self.directory.parent / 'workspace' / 'free').mkdir()
        second = self.call('post_sessions', {'bot_id': worker['id'], 'workdir': 'free'})[1]
        worker_headers = {'X-Anpai-Session': self.backend.identities.token(second['id'])}
        task = self.task(owner)
        run = self.make_run(task, first, headers=supervisor_headers)

        self.assertEqual(self.error('FORBIDDEN', 'post_runs', self.run_input(task, second),
                                    headers=worker_headers), 403)
        with self.assertRaises(StoreError) as caught:
            self.store.create_run('unauthorized', self.run_input(task, second),
                                  principal='session:' + second['id'],
                                  workspace=self.directory.parent / 'workspace')
        self.assertEqual(caught.exception.code, 'FORBIDDEN')
        self.assertEqual([item['id'] for item in self.call('get_v1_tasks_id_runs', id=task['id'])[1]['items']],
                         [run['id']])

    def test_supervisor_dispatch_rejects_occupied_workdir(self):
        owner = self.typed('owner', 'supervisor')
        worker = self.typed('worker', 'worker')
        supervisor, headers = self.session(owner)
        first, _ = self.session(worker)
        second, _ = self.session(worker)
        one, two = self.task(owner), self.task(owner)
        self.make_run(one, first, headers=headers)

        with self.assertRaises(APIError) as caught:
            self.make_run(two, second, headers=headers)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'CONFLICT'))
        self.assertIn('WORKDIR_BUSY', caught.exception.message)
        with self.assertRaises(StoreError) as caught:
            self.store.create_run('busy', self.run_input(two, second),
                                  principal='session:' + supervisor['id'],
                                  workspace=self.directory.parent / 'workspace')
        self.assertIn('WORKDIR_BUSY', str(caught.exception))
        self.assertEqual(self.call('get_v1_tasks_id_runs', id=two['id'])[1]['items'], [])

    def test_read_only_task_rejects_second_active_run(self):
        owner = self.typed('owner', 'supervisor')
        worker = self.typed('worker', 'worker')
        supervisor, headers = self.session(owner)
        first, _ = self.session(worker)
        second, _ = self.session(worker)
        task = self.task(owner, change=False)
        run = self.make_run(task, first, headers=headers)

        with self.assertRaises(APIError) as caught:
            self.make_run(task, second, headers=headers)
        self.assertEqual((caught.exception.status, caught.exception.code), (409, 'CONFLICT'))
        self.assertIn('TASK_RUN_ACTIVE', caught.exception.message)
        with self.assertRaises(StoreError) as caught:
            self.store.create_run('read-only-duplicate', self.run_input(task, second),
                                  principal='session:' + supervisor['id'],
                                  workspace=self.directory.parent / 'workspace')
        self.assertIn('TASK_RUN_ACTIVE', str(caught.exception))
        self.assertEqual([item['id'] for item in self.call('get_v1_tasks_id_runs', id=task['id'])[1]['items']],
                         [run['id']])

    def test_seeded_supervisor_old_session_can_mutate_after_rename(self):
        self.backend.connectors['claude-code'] = FakeConnector()
        supervisor = seed.ensure(self.store)
        _, headers = self.session(supervisor)
        patch_task, dispatch_task = self.task(supervisor), self.task(supervisor)
        executor, _ = self.session(self.typed('worker', 'worker'))
        renamed = {**seed.DEFAULT, 'name': 'renamed supervisor'}
        self.call('put_bots_id', renamed, id=supervisor['id'], headers={'If-Match': '"1"'})
        barrier = threading.Barrier(2)

        def mutate(operation, body, **kwargs):
            barrier.wait(timeout=5)
            try:
                return self.call(operation, body, **kwargs)[0]
            except APIError as exc:
                return exc.status

        with ThreadPoolExecutor(2) as pool:
            patch = pool.submit(mutate, 'patch_tasks_id', {'state': 'running'},
                                id=patch_task['id'], headers={**headers, 'If-Match': '"1"'})
            run = pool.submit(mutate, 'post_runs', self.run_input(dispatch_task, executor),
                              headers=headers)
            self.assertEqual([patch.result(), run.result()], [200, 201])

        self.call('put_bots_id', {**renamed, 'type': 'worker'}, id=supervisor['id'],
                  headers={'If-Match': '"2"'})
        self.assertEqual(self.error('FORBIDDEN', 'patch_tasks_id', {'state': 'running'},
                                    id=dispatch_task['id'], headers={**headers, 'If-Match': '"1"'}), 403)
        self.assertEqual(self.error('FORBIDDEN', 'post_runs', self.run_input(dispatch_task, executor),
                                    headers=headers), 403)

        other_definition = {**seed.DEFAULT, 'name': 'different bot', 'type': 'worker'}
        other = self.store.create_bot('other-bot', other_definition['name'], other_definition)
        _, other_headers = self.session(other)
        self.call('put_bots_id', {**other_definition, 'type': 'supervisor'}, id=other['id'],
                  headers={'If-Match': '"1"'})
        other_task = self.task(other)
        self.assertEqual(self.error('FORBIDDEN', 'patch_tasks_id', {'state': 'running'},
                                    id=other_task['id'], headers={**other_headers, 'If-Match': '"1"'}), 403)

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
        self.settle(local)
        second, _ = self.session(worker)
        run = self.make_run(task, second, headers=own)
        self.assertEqual(self.store.list_messages(run['session_id'])['items'][-1]['from'], owner['id'])
        self.settle(run)
        self.assertEqual(self.make_run(self.task(owner), own_session, headers=own)['executor'], worker['id'])

    def test_a04_late_run_completion_does_not_create_read_only_exemption(self):
        owner = self.typed('owner', 'supervisor')
        worker, reviewer = self.typed('worker', 'worker'), self.typed('reviewer', 'worker')
        self.backend.connectors['fake'] = ToolPolicyFake()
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

    def test_forward_excludes_event_session_even_when_explicit(self):
        sender = self.typed('sender', 'supervisor')
        target = self.typed('target', 'worker')
        session, headers = self.session(sender)
        channel = Channel(self.store)
        actor = Actor.from_bot(self.store, sender['id'], session['id'])
        ref = save_text(self.backend, 'forwarded fixture', sender['id'])
        body = {'mid': 'forwarded', 'thread': 'channel', 'kind': 'receipt',
                'to': target['id'], 'body_ref': ref}
        self.assertEqual(self.error('NOT_FOUND', 'post_messages_mid_forward', body,
                                    headers=headers, mid='source'), 404)
        channel.deliver(dict(body, mid='source', to=sender['id']), actor=actor, session_id=session['id'])
        event = self.store.create_session('event-session', target['id'], 'fake', 'event', 'test')
        self.store.transition_session(event['id'], 'idle')
        self.store.transition_session(event['id'], 'busy')
        self.assertEqual(self.error('FORBIDDEN', 'post_sessions_id_messages', body,
                                    headers={'X-Anpai-Lease': 'fixture', 'X-Anpai-Fence': '1'},
                                    id=event['id']), 403)
        with self.subTest(selection='bot'):
            self.assertEqual(self.error('FORBIDDEN', 'post_messages_mid_forward', body,
                                        headers=headers, mid='source'), 403)
        with self.subTest(selection='session'):
            with self.assertRaises(ChannelError) as refused:
                channel.forward('source', dict(body, mid='explicit'), actor=actor, session_id=event['id'])
            self.assertEqual(refused.exception.code, 'FORBIDDEN')
        self.assertEqual(self.store.list_messages(event['id'])['items'], [])

        human, _ = self.session(target)
        self.store.transition_session(human['id'], 'busy')
        self.store.transition_session(event['id'], 'idle')
        status, receipt = self.call('post_messages_mid_forward', dict(body, mid='human'),
                                    headers=headers, mid='source')
        self.assertEqual((status, receipt['session_id']), (201, human['id']))


class L4FilterTests(TaskFixture):
    def test_late_tool_result_masks_credential_suffixes_and_preserves_counts(self):
        opaque = {'OPENAI_API_KEY': 'fixture-key-value', 'Ci_Token': 'fixture-token-value',
                  'service_secret': 'fixture-secret-value', 'DB_PASSWORD': 'fixture-pass-value'}
        ordinary = {'input_tokens': 41, 'max_tokens': 100, 'text': 'plain-identifier-' * 10,
                    'sha256': hashlib.sha256(b'irrelevant fixture data').hexdigest()}
        owner, executor = self.bot('owner'), self.bot('executor')
        session, _ = self.session(executor)
        ordinary['session_id'] = session['id']

        def send(turn, text):
            turn.finish('succeeded')
            turn.event('tool_result', {'details': [opaque | ordinary], 'content': json.dumps(opaque)})

        self.backend.connectors['fake'].send = send
        run = self.make_run(self.task(owner), session)
        masked = dict.fromkeys(opaque, '[REDACTED]')
        expected = {'details': [masked | ordinary], 'content': json.dumps(masked)}
        stored = rows(self.store, 'SELECT payload, late FROM turn_events WHERE turn_id=? AND kind=?',
                      run['id'], 'tool_result')
        self.assertEqual(stored[0]['late'], 1)
        self.assertEqual(json.loads(stored[0]['payload']), expected)
        streamed = [item['data']['payload'] for item in self.backend.events.page(0, 100)['items']
                    if item['type'] == 'session.turn_event' and item['data']['kind'] == 'tool_result']
        self.assertEqual(streamed, [expected])

    def test_token_suffix_and_numeric_credential_fields_are_masked(self):
        fields = {'_TOKEN': 'fixture-token', '__tOkEn': 144, 'service.prod-worker_TOKEN': 'fixture-other',
                  'DB_PASSWORD': -2400}
        ordinary = {'input_tokens': 41, 'max_tokens': 100, 'total_tokens': 50, 'token_count': 3,
                    'secret_santa': 'gift', 'text': 'plain-identifier-' * 10,
                    'sha256': hashlib.sha256(b'fixture data').hexdigest(), 'session_id': 'session-123'}
        self.assertEqual(redact(fields | ordinary), dict.fromkeys(fields, '[REDACTED]') | ordinary)
        self.assertEqual(redact('_ToKeN=fixture-value {"DB_PASSWORD": -2.4e+8}'),
                         '_ToKeN=[REDACTED] {"DB_PASSWORD": "[REDACTED]"}')

    def test_late_tool_result_preserves_unmatched_embedded_json_bytes(self):
        content = ('{ "precision": 0.123456789012345678901, "large": 1e309, '
                   '"item": 1, "item": 2, "FIXTURE_TOKEN": [42] }')
        owner, executor = self.bot('owner'), self.bot('executor')
        session, _ = self.session(executor)

        def send(turn, text):
            turn.finish('succeeded')
            turn.event('tool_result', {'content': content})

        self.backend.connectors['fake'].send = send
        run = self.make_run(self.task(owner), session)
        stored = rows(self.store, 'SELECT payload,late FROM turn_events WHERE turn_id=? AND kind=?',
                      run['id'], 'tool_result')
        self.assertEqual(stored[0]['late'], 1)
        expected = content.encode('utf-8')
        self.assertEqual(json.loads(stored[0]['payload'])['content'].encode('utf-8'), expected)
        streamed = [item['data']['payload']['content'].encode('utf-8')
                    for item in self.backend.events.page(0, 100)['items']
                    if item['type'] == 'session.turn_event' and item['data']['kind'] == 'tool_result']
        self.assertEqual(streamed, [expected])

    def test_json_escaped_secret_is_masked_before_upload_and_artifact_hashes(self):
        secret = 'fixture 顶部\nfixture "尾部"\\end'
        lines = [json.dumps({'fixture': secret}, ensure_ascii=flag) for flag in (True, False)]
        alternate = lines[0].replace(r'\n', r'\u000a')
        data = '\n'.join([*lines, alternate])
        filtered = '\n'.join([json.dumps({'fixture': '[REDACTED]'})] * 3)
        body = {'text': data, 'media_type': 'text/plain'}
        old = self.call('post_v1_content', body)[1]
        self.backend.intake.files.secrets = (secret,)
        worker = self.backend.connectors['fake']
        worker.workspace = self.directory / 'workspace'
        studio = worker.workspace / 'test'
        studio.mkdir(parents=True)

        def send(turn, text):
            (studio / 'fixture.jsonl').write_text(data, encoding='utf-8')
            turn.finish('succeeded')
            turn.event('tool_result', {'content': alternate})

        worker.send = send
        owner, executor = self.bot('owner'), self.bot('executor')
        session, _ = self.session(executor)
        run = self.make_run(self.task(owner), session)
        stored = rows(self.store, 'SELECT payload,late FROM turn_events WHERE turn_id=? AND kind=?',
                      run['id'], 'tool_result')
        self.assertEqual(stored[0]['late'], 1)
        self.assertEqual(json.loads(json.loads(stored[0]['payload'])['content']), {'fixture': '[REDACTED]'})
        status, new = self.call('post_v1_content', body)
        self.assertEqual(status, 201)
        attached = self.store.list_messages(session['id'])['items'][-1]['body_ref']
        for ref, expected in ((new, filtered), (attached, '\nArtifact: fixture.jsonl\n' + filtered), (old, data)):
            with self.subTest(path=ref['path']):
                self.assertEqual(ref['sha256'], hashlib.sha256(expected.encode()).hexdigest())
                result = self.call('get_v1_content_sha256', sha256=ref['sha256'])[1]
                self.assertEqual(result['text'], expected)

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
            turn.output(multiline + '\n')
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
