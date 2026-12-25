"""Review independence, current evidence, outstanding runs and transactional races."""
import concurrent.futures
import http.client
import json
import socket
import struct
import subprocess
import sys
import threading
from unittest.mock import patch

from core.api import APIError, LocalService
from core.backend.registry import validate
from core.store import StoreError
from tests.core.backend.test_tasks import TaskFixture


class ReviewTests(TaskFixture):
    def participants(self):
        owner, worker, failed, reviewer = (self.bot(name) for name in ('owner', 'worker', 'failed', 'reviewer'))
        sessions = [self.session(bot) for bot in (owner, worker, failed, reviewer)]
        return (owner, worker, failed, reviewer), sessions

    def test_a16_review_rejects_missing_or_corrupt_notes_and_evidence(self):
        owner, reviewer = self.bot('owner'), self.bot('reviewer')
        _, headers = self.session(reviewer)
        task = self.task(owner)
        def submit(notes):
            return self.call('post_reviews', {'task_id': task['id'], 'revision': task['revision'],
                'verdict': 'pass', 'notes_ref': notes}, headers=headers)
        missing = {'path': 'reviews/missing', 'sha256': 'a' * 64}
        with self.assertRaises(APIError) as rejected:
            submit(missing)
        self.assertEqual(rejected.exception.code, 'CONFLICT')
        notes = self.call('post_v1_content', {'text': '真实验收说明', 'media_type': 'text/plain'})[1]
        path = self.directory / notes['path']
        original = path.read_bytes()
        path.write_bytes(b'corrupt')
        with self.assertRaises(APIError) as rejected:
            submit(notes)
        self.assertEqual(rejected.exception.code, 'CONFLICT')
        path.unlink()
        with self.assertRaises(APIError):
            submit(notes)
        path.write_bytes(original)
        task = self.patch_task(task, {'evidence': [missing]})
        with self.assertRaises(APIError):
            submit(notes)
        evidence = self.call('post_v1_content', {'text': '真实产物', 'media_type': 'text/plain'})[1]
        task = self.patch_task(task, {'evidence': [evidence]})
        self.assertEqual(submit(notes)[0], 201)

    def test_a16_completion_rejects_legacy_missing_notes_until_reviewed_again(self):
        owner, reviewer = self.bot('owner'), self.bot('reviewer')
        _, headers = self.session(reviewer)
        missing = {'path': 'reviews/legacy-missing', 'sha256': 'a' * 64}
        (self.directory / 'content' / 'aa').mkdir(parents=True, exist_ok=True)
        for change in (True, False):
            with self.subTest(change=change):
                task = self.patch_task(self.task(owner, change=change), {'state': 'running'})
                # Simulate an old version that allowed an unregistered, nonexistent reference.
                with patch.object(self.store, '_check_content_ref'), \
                        patch('core.intake.content.ContentFiles.read', return_value='legacy'):
                    self.call('post_reviews', {'task_id': task['id'], 'revision': task['revision'],
                        'verdict': 'pass', 'notes_ref': missing}, headers=headers)
                with self.assertRaises(APIError) as rejected:
                    self.patch_task(task, {'state': 'done'})
                self.assertEqual((rejected.exception.status, rejected.exception.code), (422, 'REVIEW_REQUIRED'))
                self.assertIn('重新验收', rejected.exception.message)
                self.assertEqual(self.store.get_task(task['id'])['state'], 'running')
                self.review(task, headers)
                self.assertEqual(self.patch_task(task, {'state': 'done'})['state'], 'done')

    def test_a16_completion_rechecks_notes_and_evidence_files(self):
        owner, reviewer = self.bot('owner'), self.bot('reviewer')
        _, headers = self.session(reviewer)
        for change in (True, False):
            for target in ('notes', 'evidence'):
                for damage in ('missing', 'corrupt'):
                    with self.subTest(change=change, target=target, damage=damage):
                        label = f'{change}-{target}-{damage}'
                        notes, evidence = self.content('notes-' + label), self.content('evidence-' + label)
                        task = self.patch_task(self.task(owner, change=change),
                                               {'state': 'running', 'evidence': [evidence]})
                        self.call('post_reviews', {'task_id': task['id'], 'revision': task['revision'],
                            'verdict': 'pass', 'notes_ref': notes}, headers=headers)
                        path = self.directory / (notes if target == 'notes' else evidence)['path']
                        if damage == 'missing':
                            path.unlink()
                        else:
                            path.write_bytes(b'corrupt')
                        with self.assertRaises(APIError) as rejected:
                            self.patch_task(task, {'state': 'done'})
                        self.assertEqual(rejected.exception.code, 'REVIEW_REQUIRED')
                        self.assertIn('重新验收', rejected.exception.message)
                        if target == 'evidence':
                            task = self.patch_task(task, {'evidence': [self.content('replacement-' + label)]})
                        self.call('post_reviews', {'task_id': task['id'], 'revision': task['revision'],
                            'verdict': 'pass', 'notes_ref': self.content('new-notes-' + label)}, headers=headers)
                        self.assertEqual(self.patch_task(task, {'state': 'done'})['state'], 'done')

    def test_self_review_is_forbidden_for_owner_and_every_prior_executor(self):
        (owner, worker, failed, reviewer), sessions = self.participants()
        task = self.task(owner)
        self.settle(self.make_run(task, sessions[1][0]))
        self.settle(self.make_run(task, sessions[2][0]), 'failed')
        body = {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass',
                'notes_ref': {'path': 'reviews/a', 'sha256': 'a' * 64}}
        for _, headers in sessions[:3]:
            self.assertEqual(self.error('FORBIDDEN', 'post_reviews', body, headers=headers), 403)
        self.error('FORBIDDEN', 'post_reviews', body)  # bearer alone is not a bot
        for field, value in (('reviewer_bot', reviewer['id']), ('run_watermark', 0)):
            self.error('INVALID_REQUEST', 'post_reviews', {**body, field: value}, headers=sessions[1][1])
        changed = {k: v for k, v in worker.items() if k not in ('id', 'version')}
        changed['name'] = 'renamed'
        changed['executors'] = [{'cli': 'fake', 'model': 'another', 'effort': 'high'}]
        changed = self.call('put_bots_id', changed, id=worker['id'], headers={'If-Match': '"1"'})[1]
        _, new_headers = self.session(changed)
        self.error('FORBIDDEN', 'post_reviews', body, headers=new_headers)
        accepted = self.review(task, sessions[3][1])
        validate('Review', accepted)
        self.assertEqual(accepted['reviewer_bot'], reviewer['id'])
        self.assertGreater(accepted['run_watermark'], 0)

    def test_no_review_or_completion_with_queued_running_or_unknown_runs(self):
        (owner, _, _, _), sessions = self.participants()
        for status in ('queued', 'running', 'unknown'):
            with self.subTest(status=status):
                task = self.patch_task(self.task(owner), {'state': 'running'})
                run = self.store.create_run('run-' + status, self.run_input(task, sessions[1][0]), status='queued')
                if status != 'queued':
                    self.store.transition_run(run['id'], status)
                self.assertEqual(self.error('REVIEW_REQUIRED', 'post_reviews',
                    {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass',
                     'notes_ref': {'path': 'n', 'sha256': 'a' * 64}}, headers=sessions[3][1]), 422)
                self.assertEqual(self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'},
                    id=task['id'], headers={'If-Match': f'"{task["revision"]}"'}), 422)
                self.store.transition_run(run['id'], 'failed')
                self.assertEqual(self.review(task, sessions[3][1])['verdict'], 'pass')

    def test_latest_review_evidence_and_new_run_invalidate_old_pass(self):
        (owner, _, _, _), sessions = self.participants()
        task = self.patch_task(self.task(owner), {'state': 'running'})
        done = lambda: self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=task['id'],
                                  headers={'If-Match': f'"{task["revision"]}"'})
        done()
        first = self.review(task, sessions[3][1])
        self.review(task, sessions[3][1], 'fail')
        done()
        self.review(task, sessions[3][1], 'rework')
        done()
        self.review(task, sessions[3][1])
        old_task = task
        task = self.patch_task(task, {'evidence': [self.content('产物')]})
        done()
        self.error('CONFLICT', 'post_reviews', {'task_id': task['id'], 'revision': old_task['revision'],
                   'verdict': 'pass', 'notes_ref': {'path': 'n', 'sha256': 'a' * 64}}, headers=sessions[3][1])
        before_run = self.review(task, sessions[3][1])
        run = self.make_run(task, sessions[1][0])
        self.settle(run, 'failed')
        done()  # even a failed run invalidates the previous pass
        final = self.review(task, sessions[3][1])
        self.assertGreater(final['run_watermark'], before_run['run_watermark'])
        completed = self.patch_task(task, {'state': 'done'})
        self.assertEqual(completed['state'], 'done')
        self.error('CONFLICT', 'post_runs', self.run_input(completed, sessions[1][0]))
        self.error('CONFLICT', 'post_reviews', {'task_id': task['id'], 'revision': task['revision'],
                   'verdict': 'pass', 'notes_ref': {'path': 'n', 'sha256': 'a' * 64}}, headers=sessions[3][1])
        all_reviews = self.call('get_v1_tasks_id_reviews', id=task['id'])[1]['items']
        self.assertEqual((all_reviews[0], all_reviews[-1]), (first, final))
        page1 = self.call('get_v1_tasks_id_reviews', id=task['id'], query={'limit': '2'})[1]
        page2 = self.call('get_v1_tasks_id_reviews', id=task['id'],
                          query={'after': str(page1['next_after']), 'limit': '2'})[1]
        self.assertEqual(page1['items'] + page2['items'], all_reviews[:4])
        self.assertEqual(self.call('get_v1_tasks_id_runs', id=task['id'])[1]['items'][0]['status'], 'failed')

    def test_read_only_task_with_unsettled_run_still_needs_settling(self):
        (owner, _, _, _), sessions = self.participants()
        for status in ('queued', 'running', 'unknown'):
            with self.subTest(status=status):
                task = self.patch_task(self.task(owner, change=False), {'state': 'running'})
                run = self.store.create_run('run-' + status, self.run_input(task, sessions[1][0]), status='queued')
                if status != 'queued':
                    self.store.transition_run(run['id'], status)
                self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=task['id'],
                           headers={'If-Match': f'"{task["revision"]}"'})
                self.assertEqual(self.store.get_task(task['id'])['state'], 'running')

    def test_read_only_task_auto_closes_when_run_done(self):
        (owner, _, _, _), sessions = self.participants()
        task = self.patch_task(self.task(owner, change=False), {'state': 'running'})
        run = self.make_run(task, sessions[1][0])
        watermark = self.backend.events.snapshot()['high_watermark']
        self.settle(run, 'done')
        closed = self.store.get_task(task['id'])
        self.assertEqual((closed['state'], closed['revision']), ('done', task['revision']))
        events = self.backend.events.page(watermark, 100)['items']
        self.assertEqual([(e['type'], e['data']['id'], e['data']['state']) for e in events
                          if e['type'] == 'task.updated'], [('task.updated', task['id'], 'done')])
        lifecycle = [json.loads(row[0]) for row in self.store._conn.execute(
            "SELECT data FROM lifecycle_events WHERE kind='task.updated' "
            "AND json_extract(data,'$.id')=? ORDER BY seq", (task['id'],))]
        self.assertEqual(lifecycle[-1]['state'], 'done')

    def test_failed_read_only_run_does_not_auto_close_and_can_be_closed_manually(self):
        (owner, _, _, _), sessions = self.participants()
        for status in ('failed', 'unknown'):
            with self.subTest(status=status):
                worker_session, _ = self.session(self.store.get_bot(sessions[1][0]['bot_id']))
                task = self.patch_task(self.task(owner, change=False), {'state': 'running'})
                run = self.make_run(task, worker_session)
                self.settle(run, status)
                self.assertEqual(self.store.get_task(task['id'])['state'], 'running')
                if status == 'failed':
                    self.assertEqual(self.patch_task(task, {'state': 'done'})['state'], 'done')
                else:
                    self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=task['id'],
                               headers={'If-Match': f'"{task["revision"]}"'})

    def test_write_task_run_done_still_requires_independent_review(self):
        (owner, _, _, _), sessions = self.participants()
        task = self.patch_task(self.task(owner, change=True), {'state': 'running'})
        run = self.make_run(task, sessions[1][0])
        self.settle(run, 'done')
        self.assertEqual(self.store.get_task(task['id'])['state'], 'running')
        self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=task['id'],
                   headers={'If-Match': f'"{task["revision"]}"'})
        self.review(task, sessions[3][1])
        self.assertEqual(self.patch_task(task, {'state': 'done'})['state'], 'done')

    def test_graph_owned_read_only_task_does_not_auto_close(self):
        owner, worker = self.bot('owner'), self.bot('worker')
        session, _ = self.session(worker)
        task = self.call('post_tasks', {'title': 'graph', 'owner_bot': owner['id'], 'change': False,
                                        'graph_ref': {'project': 'p', 'node': 'n'}})[1]
        with self.store._write():
            db = self.store._conn
            db.execute('INSERT INTO projection_context VALUES(?,?)', (task['id'], 'running'))
            db.execute("UPDATE tasks SET state='running' WHERE id=?", (task['id'],))
            db.execute('DELETE FROM projection_context WHERE task_id=?', (task['id'],))
        task = self.store.get_task(task['id'])
        run = self.store.create_run('graph-readonly-run', self.run_input(task, session), status='running',
                                    workspace=self.directory.parent / 'workspace')
        self.store.transition_run(run['id'], 'done')
        self.assertEqual(self.store.get_task(task['id'])['state'], 'running')

    def test_read_only_auto_close_rechecks_existing_pass_review_content(self):
        (owner, _, _, _), sessions = self.participants()
        task = self.patch_task(self.task(owner, change=False), {'state': 'running'})
        notes = self.content('验收说明')
        self.call('post_reviews', {'task_id': task['id'], 'revision': task['revision'],
                                   'verdict': 'pass', 'notes_ref': notes}, headers=sessions[3][1])
        (self.directory / notes['path']).write_bytes(b'corrupt')
        run = self.make_run(task, sessions[1][0])
        self.settle(run, 'done')
        self.assertEqual(self.store.get_task(task['id'])['state'], 'running')

    def test_finished_run_retries_do_not_change_or_duplicate_events(self):
        (owner, _, _, _), sessions = self.participants()
        task = self.task(owner)
        run = self.make_run(task, sessions[1][0])
        finished = self.store.transition_run(run['id'], 'failed', tokens_out=4)
        events = self.backend.events.page(0, 100)
        self.assertEqual(self.store.transition_run(run['id'], 'failed', tokens_out=4), finished)
        self.assertEqual(self.backend.events.page(0, 100), events)
        with self.assertRaises(StoreError):
            self.store.transition_run(run['id'], 'failed', tokens_out=5)

    def test_concurrent_review_retry_and_conflicting_key(self):
        (owner, _, _, _), sessions = self.participants()
        task = self.task(owner)
        barrier = threading.Barrier(6)
        def submit(_):
            barrier.wait()
            return self.review(task, sessions[3][1], key='same-review')
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(submit, range(6)))
        self.assertTrue(all(r == results[0] for r in results))
        body = {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'fail',
                'notes_ref': {'path': 'reviews/notes.md', 'sha256': 'a' * 64}}
        self.error('IDEMPOTENCY_CONFLICT', 'post_reviews', body, headers=sessions[3][1], key='same-review')
        self.assertEqual(self.call('get_v1_tasks_id_reviews', id=task['id'])[1]['items'], [results[0]])

    def test_concurrent_new_run_and_completion_cannot_both_succeed(self):
        (owner, _, _, _), sessions = self.participants()
        task = self.patch_task(self.task(owner), {'state': 'running'})
        self.review(task, sessions[3][1])
        barrier = threading.Barrier(2)
        def attempt(kind):
            barrier.wait()
            try:
                if kind == 'run':
                    return kind, self.make_run(task, sessions[1][0])
                return kind, self.patch_task(task, {'state': 'done'})
            except APIError as exc:
                return kind, exc.code
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            result = dict(pool.map(attempt, ('run', 'done')))
        self.assertEqual(sum(isinstance(x, dict) for x in result.values()), 1)
        self.assertIn(next(x for x in result.values() if isinstance(x, str)), ('CONFLICT', 'REVIEW_REQUIRED'))

    def test_saved_review_and_run_survive_restart_without_replay(self):
        (owner, _, _, _), sessions = self.participants()
        task = self.patch_task(self.task(owner), {'state': 'running'})
        review = self.review(task, sessions[3][1])
        run = self.make_run(task, sessions[1][0], key='crash-run')
        self.store.transition_run(run['id'], 'running', tokens_in=7)
        watermark = self.backend.events.snapshot()['high_watermark']
        self.store.close()
        self.open_backend()
        self.assertEqual(self.store.recover_interrupted()['runs'], 1)
        self.assertEqual(self.store.recover_interrupted()['runs'], 0)
        self.assertEqual(self.store.get_run(run['id'])['status'], 'unknown')
        self.assertEqual(self.store.get_run(run['id'])['tokens_in'], 7)
        recovered_events = self.backend.events.page(watermark, 100)['items']
        self.assertEqual([(e['type'], e['data']['status']) for e in recovered_events],
                         [('run.finished', 'unknown')])
        self.assertEqual(self.call('get_v1_tasks_id_reviews', id=task['id'])[1]['items'], [review])
        self.assertEqual(self.make_run(task, sessions[1][0], key='crash-run'), run)
        self.assertEqual(len(self.call('get_v1_tasks_id_runs', id=task['id'])[1]['items']), 1)
        self.error('REVIEW_REQUIRED', 'patch_tasks_id', {'state': 'done'}, id=task['id'],
                   headers={'If-Match': f'"{task["revision"]}"'})

    def test_review_commit_probe_fires_once_after_persistence(self):
        (owner, _, _, _), sessions = self.participants()
        task = self.task(owner)
        hits = []
        class Probe:
            def reached(probe, name):
                hits.append((name, len(self.store._conn.execute('SELECT id FROM reviews').fetchall())))
        self.backend.probe = Probe()
        review = self.review(task, sessions[3][1], key='probe')
        self.assertEqual(self.review(task, sessions[3][1], key='probe'), review)
        self.assertEqual(hits, [('review_saved', 1)])

    def test_process_death_after_review_commit_preserves_review(self):
        (owner, _, _, reviewer), sessions = self.participants()
        task = self.task(owner)
        notes = self.content()
        self.store.close()
        program = '''
import json, os, sys
from core.backend import Backend, ledger
store = ledger(sys.argv[1])
backend = Backend(store, sys.argv[1])
token = backend.identities.issue(sys.argv[2], sys.argv[3], 'owner')
class Crash:
    def reached(self, boundary):
        if boundary == 'review_saved':
            os._exit(86)
backend.probe = Crash()
body = {'task_id': sys.argv[4], 'revision': 1, 'verdict': 'pass',
        'notes_ref': json.loads(sys.argv[5])}
backend.handle('post_reviews', {}, {}, body,
               {'Idempotency-Key': 'crash-review', 'X-Anpai-Session': token})
'''
        child = subprocess.run([sys.executable, '-c', program, str(self.directory), sessions[3][0]['id'],
                                reviewer['id'], task['id'], json.dumps(notes)], timeout=15, capture_output=True)
        self.assertEqual(child.returncode, 86, child.stderr.decode())
        self.open_backend()
        self.store.recover_interrupted()
        reviews = self.call('get_v1_tasks_id_reviews', id=task['id'])[1]['items']
        self.assertEqual(len(reviews), 1)
        self.assertEqual((reviews[0]['reviewer_bot'], reviews[0]['verdict']), (reviewer['id'], 'pass'))
        self.assertEqual(self.store.get_task(task['id']), task)

    def test_http_and_websocket_catchup_agree_with_task_history(self):
        (owner, _, _, _), sessions = self.participants()
        service = LocalService(self.directory / 'api', backend=self.backend, events=self.backend.events).start()
        self.addCleanup(service.close)

        def request(method, path, body=None, headers=None):
            conn = http.client.HTTPConnection(*service.address, timeout=5)
            h = {'Authorization': 'Bearer ' + service.token, 'Idempotency-Key': 'http-' + path + method,
                 **(headers or {})}
            conn.request(method, path, json.dumps(body).encode() if body is not None else None, h)
            response = conn.getresponse()
            result = response.status, json.loads(response.read())
            conn.close()
            return result

        status, snapshot = request('GET', '/v1/snapshot')
        self.assertEqual(status, 200)
        def subscribe(after):
            client = socket.create_connection(service.address, timeout=5)
            self.addCleanup(client.close)
            client.sendall((f'GET /v1/stream?epoch={snapshot["epoch"]}&after={after} HTTP/1.1\r\n'
                            f'Host: {service.authority}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n'
                            'Sec-WebSocket-Version: 13\r\nSec-WebSocket-Key: MDEyMzQ1Njc4OWFiY2RlZg==\r\n'
                            f'Authorization: Bearer {service.token}\r\n\r\n').encode())
            handshake = b''
            while not handshake.endswith(b'\r\n\r\n'):
                part = client.recv(1)
                if not part:
                    raise EOFError('websocket handshake closed')
                handshake += part
            self.assertIn(b' 101 ', handshake)
            return client

        sock = subscribe(snapshot['high_watermark'])
        status, task = request('POST', '/v1/tasks', {'title': 'http', 'owner_bot': owner['id'], 'change': True})
        self.assertEqual(status, 201)
        status, task = request('PATCH', '/v1/tasks/' + task['id'], {'state': 'running'},
                               {'If-Match': f'"{task["revision"]}"'})
        self.assertEqual(status, 200)
        status, run = request('POST', '/v1/runs', self.run_input(task, sessions[1][0]))
        self.assertEqual(status, 201)
        self.settle(run, 'failed')
        body = {'task_id': task['id'], 'revision': task['revision'], 'verdict': 'pass',
                'notes_ref': self.content()}
        status, review = request('POST', '/v1/reviews', body, sessions[3][1])
        self.assertEqual(status, 201)
        status, replay = request('GET', f'/v1/stream/events?after={snapshot["high_watermark"]}')
        self.assertEqual(status, 200)

        def exact(size):
            data = b''
            while len(data) < size:
                part = sock.recv(size - len(data))
                if not part:
                    raise EOFError('websocket closed')
                data += part
            return data

        def read_event():
            header = exact(2)
            size = header[1] & 127
            if size == 126:
                size = struct.unpack('!H', exact(2))[0]
            elif size == 127:
                size = struct.unpack('!Q', exact(8))[0]
            return json.loads(exact(size))

        received = [read_event() for _ in replay['items']]
        self.assertEqual(received, replay['items'])
        self.assertEqual(request('GET', '/v1/tasks/' + task['id'] + '/reviews')[1]['items'], [review])
        self.assertEqual(request('GET', '/v1/tasks/' + task['id'] + '/runs')[1]['items'][0]['status'], 'failed')
        self.assertEqual(request('GET', '/v1/tasks', headers={'Authorization': 'Bearer wrong'})[0], 401)
        self.assertEqual(request('GET', '/v1/tasks', headers={'Origin': 'https://example.invalid'})[0], 403)
        sock.close()
        last_seq = received[-1]['seq']
        status, updated = request('PATCH', '/v1/tasks/' + task['id'], {'state': 'waiting'},
                                  {'If-Match': f'"{task["revision"]}"', 'Idempotency-Key': 'after-disconnect'})
        self.assertEqual((status, updated['state']), (200, 'waiting'))
        status, missed = request('GET', f'/v1/stream/events?after={last_seq}')
        self.assertEqual(status, 200)
        self.assertEqual(len(missed['items']), 1)
        sock = subscribe(last_seq)
        self.assertEqual(read_event(), missed['items'][0])
