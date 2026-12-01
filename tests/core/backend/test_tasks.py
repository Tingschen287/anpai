"""Task/run service tests against the real ledger and registered session identities."""
import concurrent.futures
import json
import tempfile
import threading
import unittest
import uuid
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, Connector, ledger
from core.backend.registry import validate
from core.store import StoreError
from core.testing.m4_graph_ready import control, write, write_project

from core.testing.safe_temp import test_directory


def close_dispatch_fixture(case, backend):
    """Stop test work before the fixture closes its ledger."""
    from core.backend import dispatching
    from core.connectors import service

    def track(module):
        workers = []

        def create_worker(**kwargs):
            worker = threading.Thread(**kwargs)
            workers.append(worker)
            return worker

        case.enterContext(patch.object(module, 'threading',
                                       SimpleNamespace(Thread=create_worker, Lock=threading.Lock)))
        return workers

    pumps = track(service)
    watchers = track(dispatching)

    def close():
        backend.close()
        # Shutdown stops producers. Pumps may still have a terminal write.
        for worker in (*pumps, *watchers):
            worker.join(timeout=15)
            case.assertFalse(worker.is_alive(), f'{worker.name} still running at ledger teardown')

    case.addCleanup(close)


class FakeConnector(Connector):
    version, capabilities = 'test', {}
    supervisor_capabilities = frozenset({'conversation', 'decision', 'task', 'dispatch', 'ledger_read_once'})

    def start(self, session, executor):
        return 'native-' + session['id']

    def send(self, turn, text):
        pass


class TaskFixture(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.directory = Path(tmp.name) / 'data'
        (self.directory.parent / 'workspace' / 'test').mkdir(parents=True)
        self.open_backend()
        for connector in self.backend.connectors.values():
            workspace = getattr(connector, 'workspace', self.directory.parent / 'workspace')
            (workspace / 'test').mkdir(parents=True, exist_ok=True)

    def open_backend(self):
        self.store = ledger(self.directory)
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.directory, {'fake': FakeConnector()})
        close_dispatch_fixture(self, self.backend)

    def call(self, operation, body=None, *, key=None, headers=None, query=None, **params):
        headers = {'Idempotency-Key': key or uuid.uuid4().hex, **(headers or {})}
        return self.backend.handle(operation, params, query or {}, body, headers)

    def error(self, code, operation, body=None, **kwargs):
        with self.assertRaises(APIError) as cm:
            self.call(operation, body, **kwargs)
        self.assertEqual(cm.exception.code, code)
        return cm.exception.status

    def bot(self, name, trust='owner', *, kind='worker'):
        data = {'name': name, 'avatar': 'A', 'type': kind, 'mode': 'resident',
                'executors': [{'cli': 'fake', 'model': 'm1', 'effort': 'low'}],
                'studio': 'test', 'brief': 'test/brief.md',
                'listen': {'version': 1, 'rules': []}, 'trust': trust}
        return self.call('post_bots', data)[1]

    def session(self, bot):
        result = self.call('post_sessions', {'bot_id': bot['id'], 'workdir': 'test'})[1]
        return result, {'X-Anpai-Session': self.backend.identities.token(result['id'])}

    def task(self, owner, change=True, headers=None):
        return self.call('post_tasks', {'title': 'work', 'owner_bot': owner['id'], 'change': change},
                         headers=headers)[1]

    def patch_task(self, task, body, *, headers=None, key=None):
        return self.call('patch_tasks_id', body, headers={'If-Match': f'"{task["revision"]}"',
                         **(headers or {})}, key=key, id=task['id'])[1]

    def run_input(self, task, session):
        bot = self.store.get_bot(session['bot_id'], session['bot_version'])
        spec = next(item for item in bot['definition']['executors'] if item['cli'] == session['cli'])
        return {'task_id': task['id'], 'executor': session['bot_id'], 'model': spec['model'],
                'effort': spec['effort'], 'session_id': session['id'],
                'bot_version': session['bot_version'], 'task_revision': task['revision']}

    def make_run(self, task, session, *, headers=None, key=None):
        return self.call('post_runs', self.run_input(task, session), headers=headers, key=key)[1]

    def settle(self, run, status='done'):
        if status == 'done':
            self.store.transition_run(run['id'], 'running')
        result = self.store.transition_run(run['id'], status)
        turn_state = {'done': 'succeeded', 'failed': 'failed', 'unknown': 'unknown'}[status]
        self.store.transition_turn(run['id'], turn_state)
        self.store.transition_session(run['session_id'], 'unknown' if status == 'unknown' else 'idle')
        return result

    def content(self, text='验收说明'):
        return self.call('post_v1_content', {'text': text, 'media_type': 'text/plain'})[1]

    def review(self, task, headers, verdict='pass', key=None):
        body = {'task_id': task['id'], 'revision': task['revision'], 'verdict': verdict,
                'notes_ref': self.content()}
        return self.call('post_reviews', body, headers=headers, key=key)[1]


class TaskTests(TaskFixture):
    def test_create_snapshot_pages_and_session_identity(self):
        owner = self.bot('owner')
        _, headers = self.session(owner)
        one = self.task(owner, headers=headers)
        two = self.task(owner)
        self.assertEqual(one['created_by'], 'session:' + self.backend.authenticate_session(
            headers['X-Anpai-Session'])['session_id'])
        self.assertEqual(two['created_by'], 'local')
        for item in (one, two):
            validate('Task', item)
            self.assertEqual((item['state'], item['revision'], item['evidence']), ('new', 1, []))
        first = self.call('get_tasks', query={'limit': '1'})[1]
        second = self.call('get_tasks', query={'limit': '1', 'after': str(first['next_after'])})[1]
        self.assertEqual([first['items'][0]['id'], second['items'][0]['id']], [one['id'], two['id']])
        self.assertIsNone(second['next_after'])
        snapshot = self.backend.events.snapshot()
        self.assertEqual(snapshot['objects']['tasks'], [one, two])
        events = self.backend.events.page(0, 100)['items']
        self.assertEqual([e['data'] for e in events if e['type'] == 'task.updated'], [one, two])
        self.error('INVALID_REQUEST', 'post_tasks', {'title': 'x', 'owner_bot': owner['id'],
                   'change': True, 'created_by': 'fake'})
        self.error('INVALID_REQUEST', 'get_tasks', query={'after': '-1'})
        self.error('FORBIDDEN', 'get_tasks', headers={'X-Anpai-Session': 'invented'})

    def test_read_single_task_with_session_authorization(self):
        owner, external = self.bot('owner'), self.bot('external', 'external')
        session, headers = self.session(external)
        visible, hidden = self.task(owner), self.task(owner)
        self.make_run(visible, session)
        expected = {**visible, 'state': 'running'}
        self.assertEqual(self.call('get_tasks_id', id=visible['id'])[1], expected)
        self.assertEqual(self.call('get_tasks_id', id=visible['id'], headers=headers)[1], expected)
        self.error('FORBIDDEN', 'get_tasks_id', id=hidden['id'], headers=headers)
        self.error('NOT_FOUND', 'get_tasks_id', id='missing')

    def test_run_version_session_and_revision_binding(self):
        owner, worker, other = self.bot('owner'), self.bot('worker'), self.bot('other')
        first, _ = self.session(worker)
        task = self.task(owner)
        original = self.make_run(task, first)
        replacement = {k: v for k, v in worker.items() if k not in ('id', 'version')}
        replacement['executors'] = [{'cli': 'fake', 'model': 'm2', 'effort': 'high'}]
        updated = self.call('put_bots_id', replacement, id=worker['id'],
                            headers={'If-Match': '"1"'})[1]
        second, _ = self.session(updated)
        self.error('CONFLICT', 'post_runs', self.run_input(task, second))
        self.settle(original)
        settled_original = {**original, 'status': 'done'}
        newer = self.make_run(task, second)
        self.assertEqual((original['bot_version'], newer['bot_version']), (1, 2))
        validate('Run', original)
        self.settle(newer)
        settled_newer = {**newer, 'status': 'done'}
        for index, changes in enumerate(({'executor': other['id']}, {'bot_version': 2}, {'task_revision': 99})):
            with self.subTest(changes=changes):
                data = {**self.run_input(task, first), **changes}
                self.assertEqual(self.error('CONFLICT', 'post_runs', data), 409)
                # The Store must reject the binding itself, before a database constraint does.
                with self.assertRaises(StoreError) as caught:
                    self.store.create_run('invalid-binding-' + str(index), data,
                                          workspace=self.directory.parent / 'workspace')
                self.assertEqual(caught.exception.code, 'CONFLICT')
                self.assertIsNone(caught.exception.__cause__)
        running_task = self.patch_task(task, {'state': 'running'})
        self.error('CONFLICT', 'post_runs', self.run_input(task, second))
        self.assertEqual(self.call('get_runs_id', id=original['id'])[1], settled_original)
        self.assertEqual(self.call('get_v1_tasks_id_runs', id=task['id'])[1]['items'], [settled_original, settled_newer])
        self.assertGreater(running_task['revision'], task['revision'])

    def test_graph_owned_task_requires_a_configured_controller(self):
        owner, worker = self.bot('owner'), self.bot('worker')
        session, _ = self.session(worker)
        task = self.call('post_tasks', {'title': 'graph', 'owner_bot': owner['id'], 'change': True,
                                        'graph_ref': {'project': 'p', 'node': 'n'}})[1]
        self.assertEqual(self.error('CONFLICT', 'post_runs', self.run_input(task, session),
                                    key='graph-first'), 409)
        self.assertEqual(self.call('get_v1_tasks_id_runs', id=task['id'])[1]['items'], [])
        self.assertEqual(self.call('get_tasks_id', id=task['id'])[1], task)

    def test_graph_owned_task_first_dispatch_preserves_graph_state(self):
        project_temp = tempfile.TemporaryDirectory(prefix='m4-task-graph-', dir=test_directory('/private/tmp'))
        self.addCleanup(project_temp.cleanup)
        workspace = Path(project_temp.name) / 'workspace'
        (workspace / 'test').mkdir(parents=True)
        self.backend.connectors['fake'].workspace = workspace
        project = workspace / 'fixture-project'
        write_project(project, 'fixture-project')
        control(project, 'init', '--actor', 'fixture-planner')
        self.backend.m3.start()
        self.addCleanup(self.backend.close)
        connection = self.backend.m3.graph_builtin
        write(connection.cwd, 'projects.json', json.dumps({'fixture-project': 'fixture-project'}))
        access = self.store.get_plugin_access('graph')
        self.call('patch_v1_plugins_id', {'enabled': True, 'grants': []}, id='graph',
                  headers={'If-Match': f'"{access["revision"]}"'})
        owner, worker = self.bot('owner'), self.bot('worker')
        session, _ = self.session(worker)
        task = self.call('post_tasks', {'title': 'graph', 'owner_bot': owner['id'], 'change': True,
                                        'graph_ref': {'project': 'fixture-project', 'node': 'build'}})[1]
        barrier = threading.Barrier(2)
        def submit(_):
            barrier.wait()
            return self.make_run(task, session, key='graph-first')
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            runs = list(pool.map(submit, range(2)))
        self.assertEqual(runs[0], runs[1])
        self.assertEqual(runs[0]['status'], 'running')
        self.assertEqual(len(self.call('get_v1_tasks_id_runs', id=task['id'])[1]['items']), 1)
        self.assertEqual(self.call('get_tasks_id', id=task['id'])[1], task)

    def test_retry_concurrency_and_restart_do_not_duplicate(self):
        owner, worker = self.bot('owner'), self.bot('worker')
        session, _ = self.session(worker)
        body = {'title': 'once', 'owner_bot': owner['id'], 'change': True}
        barrier = threading.Barrier(8)
        def submit():
            barrier.wait()
            return self.call('post_tasks', body, key='same')
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: submit(), range(8)))
        self.assertTrue(all(r == results[0] for r in results))
        task = results[0][1]
        self.error('IDEMPOTENCY_CONFLICT', 'post_tasks', {**body, 'title': 'different'}, key='same')
        run = self.make_run(task, session, key='run-key')
        self.assertEqual(self.make_run(task, session, key='run-key'), run)
        self.error('IDEMPOTENCY_CONFLICT', 'post_runs', {**self.run_input(task, session), 'model': 'other'},
                   key='run-key')
        before = self.backend.events.page(0, 100)
        self.store.close()
        self.open_backend()
        self.assertEqual(self.call('post_tasks', body, key='same'), results[0])
        self.assertEqual(self.make_run(task, session, key='run-key'), run)
        self.assertEqual(self.backend.events.page(0, 100), before)
        self.assertEqual(len(self.call('get_tasks')[1]['items']), 1)
        self.assertEqual(len(self.call('get_v1_tasks_id_runs', id=task['id'])[1]['items']), 1)

    def test_if_match_concurrent_updates_have_one_winner(self):
        task = self.task(self.bot('owner'))
        barrier = threading.Barrier(2)
        def submit(number):
            barrier.wait()
            try:
                return self.patch_task(task, {'evidence': [{'path': f'{number}.txt', 'sha256': str(number) * 64}]})
            except APIError as exc:
                return exc.code
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(submit, (1, 2)))
        self.assertEqual(sum(isinstance(x, dict) for x in results), 1)
        self.assertIn('CONFLICT', results)
        self.assertEqual(self.store.get_task(task['id'])['revision'], 2)

    def test_external_session_only_reads_authorized_task(self):
        owner, external = self.bot('owner'), self.bot('external', 'external')
        session, headers = self.session(external)
        visible, hidden = self.task(owner), self.task(owner)
        run = self.make_run(visible, session)
        self.assertEqual([t['id'] for t in self.call('get_tasks', headers=headers)[1]['items']], [visible['id']])
        self.assertEqual(self.call('get_runs_id', id=run['id'], headers=headers)[1], run)
        self.error('FORBIDDEN', 'get_v1_tasks_id_runs', id=hidden['id'], headers=headers)
        self.error('FORBIDDEN', 'post_runs', self.run_input(visible, session), headers=headers)
        self.error('FORBIDDEN', 'get_tasks', query={'bot': owner['id']}, headers=headers)
        self.error('NOT_FOUND', 'get_task_projection', id=visible['id'], headers=headers)

    def test_r10_downgraded_reviewer_reads_only_related_tasks(self):
        owner = self.bot('owner')
        reviewer = self.bot('reviewer', kind='reviewer')
        _, headers = self.session(reviewer)
        worker, _ = self.session(self.bot('worker'))
        owned, hidden = self.task(reviewer), self.task(owner)
        run = self.store.create_run('unrelated-run', self.run_input(hidden, worker), status='running')
        self.store.transition_run(run['id'], 'done')
        review = self.review(hidden, headers)

        def read(operation, *, id=None, query=None):
            params = {} if id is None else {'id': id}
            return self.backend.handle(operation, params, query or {}, None, headers,
                                       session_callback=True)[1]

        protected = [
            ('get_tasks_id', hidden['id']),
            ('get_runs_id', run['id']),
            ('get_v1_tasks_id_runs', hidden['id']),
            ('get_v1_tasks_id_reviews', hidden['id']),
            ('get_run_scorecard', run['id']),
        ]
        self.assertEqual({item['id'] for item in read('get_tasks')['items']},
                         {owned['id'], hidden['id']})
        for operation, resource in protected:
            self.assertTrue(read(operation, id=resource))
        self.assertEqual(read('get_v1_tasks_id_reviews', id=hidden['id'])['items'], [review])

        replacement = {key: value for key, value in reviewer.items() if key not in ('id', 'version')}
        self.call('put_bots_id', {**replacement, 'trust': 'external'}, id=reviewer['id'],
                  headers={'If-Match': '"1"'})

        with self.subTest(operation='get_tasks'):
            self.assertEqual([item['id'] for item in read('get_tasks')['items']], [owned['id']])
        with self.subTest(operation='get_tasks with foreign bot'):
            with self.assertRaises(APIError) as denied:
                read('get_tasks', query={'bot': owner['id']})
            self.assertEqual((denied.exception.status, denied.exception.code), (403, 'FORBIDDEN'))
        for operation, resource in protected:
            with self.subTest(operation=operation):
                with self.assertRaises(APIError) as denied:
                    read(operation, id=resource)
                self.assertEqual((denied.exception.status, denied.exception.code), (403, 'FORBIDDEN'))
        self.assertEqual(read('get_tasks_id', id=owned['id']), owned)

    def test_projection_keeps_terminal_observation_readable_until_retry(self):
        owner, reviewer = self.bot('owner'), self.bot('reviewer')
        _, headers = self.session(reviewer)
        ref = {'project': 'p', 'node': 'n'}
        task = self.call('post_tasks', {'title': 'graph', 'owner_bot': owner['id'], 'change': True,
                                        'graph_ref': ref})[1]
        # There is no plugin host in this worktree; seed only its authenticated observation.
        with self.store._write():
            db = self.store._conn
            db.execute('INSERT INTO plugins VALUES(?,?,1)', ('graph', 'a' * 64))
            db.execute('INSERT INTO grants VALUES(?,?)', ('graph', 'tasks.project'))
            db.execute('INSERT INTO projection_owners VALUES(?,?)', (task['id'], 'graph'))
            db.execute('INSERT INTO task_projection_observations VALUES(?,?,?,?,?,?)',
                       (task['id'], 'graph', json.dumps(ref), 1, 'running', 'running'))
        self.error('CONFLICT', 'get_task_projection', id=task['id'])
        with self.store._write():
            db.execute('INSERT INTO task_projection_applications VALUES(?,?)', (task['id'], 1))
            db.execute('INSERT INTO task_projection_observations VALUES(?,?,?,?,?,?)',
                       (task['id'], 'graph', json.dumps(ref), 2, 'accepted', 'done'))
        pending = self.call('get_task_projection', id=task['id'])[1]
        self.assertEqual((pending['applied'], pending['blocked_reason']), (False, 'REVIEW_REQUIRED'))
        self.review(task, headers)
        awaiting_retry = self.call('get_task_projection', id=task['id'])[1]
        self.assertEqual((awaiting_retry['applied'], awaiting_retry['blocked_reason']),
                         (False, 'REVIEW_REQUIRED'))
        with self.store._write():
            db.execute('INSERT INTO task_projection_applications VALUES(?,?)', (task['id'], 2))
        applied = self.call('get_task_projection', id=task['id'])[1]
        self.assertEqual((applied['applied'], applied['blocked_reason'], applied['state']), (True, None, 'done'))


if __name__ == '__main__':
    unittest.main()
