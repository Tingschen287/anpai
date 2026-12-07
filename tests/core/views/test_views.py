import hashlib
import http.client
import json
import tempfile
import unittest
from pathlib import Path

from core.backend import Backend, ledger
from core.api import LocalService
from core.backend.sessions import save_text
from core.backend import views_routes
from core.views import read_view, rebuild, render_view


class LedgerViewTests(unittest.TestCase):
    def setUp(self):
        temporary = self.enterContext(tempfile.TemporaryDirectory())
        self.root = Path(temporary)
        self.store = ledger(self.root / 'data')
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.root / 'data')
        self.addCleanup(self.backend.close)
        self.service = LocalService(self.root / 'data', self.backend, self.backend.events).start()
        self.addCleanup(self.service.close)
        self.store.create_bot('worker', 'Worker', {'type': 'worker'})
        self.store.create_session('session', 'worker', 'fake', 'human', '.')
        with self.store._write():
            self.store._conn.execute("INSERT INTO input_resources VALUES('resource','fake',NULL,0)")
            self.store._conn.execute("INSERT INTO session_input_resources VALUES('session','resource')")
        self.refs = {kind: save_text(self.backend, 'Synthetic ' + kind, 'local')
                     for kind in ('task', 'stop', 'handoff', 'decision')}
        self.task('fixture-task', 'view-fixture', self.refs['task'])
        self.task('other-fixture-task', 'other-fixture', self.refs['task'])
        self.add_run('fixture-stop', 'interrupted', 'failed', self.refs['stop'])
        self.add_run('fixture-handoff', 'succeeded', 'done', self.refs['handoff'])
        self.decision('fixture-decision', 'view-fixture', self.refs['decision'])
        self.decision('other-fixture-decision', 'other-fixture', self.refs['decision'])

    def task(self, identifier, project, ref):
        self.store.create_task(identifier, {'title': identifier, 'owner_bot': 'worker', 'change': False,
            'graph_ref': {'project': project, 'node': 'n1'}}, 'local')
        if identifier != 'fixture-task':
            return
        with self.store._write():
            self.store._conn.execute("INSERT INTO projection_context VALUES(?,'running')", (identifier,))
            self.store._conn.execute("UPDATE tasks SET state='running',evidence=?,revision=2 WHERE id=?",
                                     (json.dumps([ref]), identifier))
            self.store._conn.execute('DELETE FROM projection_context WHERE task_id=?', (identifier,))

    def add_run(self, identifier, turn_state, run_state, ref):
        data = {'task_id': 'fixture-task', 'executor': 'worker', 'model': 'fixture', 'effort': 'low',
                'session_id': 'session', 'bot_version': 1, 'task_revision': 2}
        self.store.create_run(identifier, data, status='running')
        self.store.create_turn(identifier, 'session')
        if turn_state == 'interrupted':
            self.store.transition_turn(identifier, 'cancel_pending')
            self.store.add_turn_stop_evidence(identifier, 'execution_stopped', ref)
        self.store.transition_turn(identifier, turn_state)
        if identifier == 'fixture-handoff':
            self.store.append_message('session', {'mid': identifier, 'thread': 'fixture-task',
                'from': 'worker', 'to': 'worker', 'kind': 'handoff', 'trust': 'owner',
                'hop': 0, 'body_ref': ref}, turn_id=identifier)
        self.store.transition_run(identifier, run_state)

    def decision(self, identifier, project, ref):
        action = {'target': {'kind': 'core'}, 'action': 'fixture',
                  'arguments': {'project': project, 'ref': ref}}
        self.store.create_decision(identifier, identifier, ['yes', 'no'], 'no',
                                   action=action, action_approve_option='yes')

    def call(self, method, path, body=None, key='fixture-key'):
        payload = None if body is None else json.dumps(body).encode()
        connection = http.client.HTTPConnection(*self.service.address, timeout=4)
        try:
            connection.request(method, path, payload, {'Authorization': 'Bearer ' + self.service.token,
                'Idempotency-Key': key, 'Content-Type': 'application/json'})
            response = connection.getresponse()
            return response.status, json.loads(response.read())
        finally:
            connection.close()

    def expected(self, view, kind):
        identifier = 'fixture-' + kind
        state = {'task': 'running', 'stop': 'paused', 'handoff': 'done', 'decision': 'open'}[kind]
        return f'| {identifier} | {state} | [{identifier}]({self.refs[kind]["path"]}) |'

    def test_views_match_only_the_selected_projects_ledger_facts(self):
        for view, kind in (('board', 'task'), ('stop', 'stop'),
                           ('handoff', 'handoff'), ('inbox', 'decision')):
            with self.subTest(view=view):
                records = read_view(self.store, view, project='view-fixture')
                self.assertEqual([row['id'] for row in records], ['fixture-' + kind])
                text = render_view(view, records)
                self.assertTrue(text.startswith('<!-- 由安排生成，勿手改 -->\n'))
                self.assertIn(self.expected(view, kind) + '\n', text)
                self.assertNotIn('other-fixture', text)

    def test_rebuild_replaces_forged_text_with_stable_bytes_and_legacy_fields(self):
        root = self.root / 'exports'
        before = self.store.get_task('fixture-task'), self.store.list_decisions()
        expected = {}
        for view, kind in (('board', 'task'), ('stop', 'stop'),
                           ('handoff', 'handoff'), ('inbox', 'decision')):
            records = read_view(self.store, view, project='view-fixture')
            expected[view] = render_view(view, records).encode()
            root.mkdir(exist_ok=True)
            (root / (view + '.md')).write_text('UNTRUSTED_FORGED_ROW\n')
        for _ in range(2):
            rebuild(self.store, root, project='view-fixture')
            for view, body in expected.items():
                self.assertEqual((root / (view + '.md')).read_bytes(), body)
        self.assertEqual(before, (self.store.get_task('fixture-task'), self.store.list_decisions()))
        legacy = views_routes.get_views_handoff_export(
            self.backend, {}, {'project': 'view-fixture'}, None, {})[1]['markdown']
        self.assertIn('| 会话 | 归哪个主会话 | 交接 | 停点 |', legacy)
        self.assertIn(f"| session | Worker | {self.refs['handoff']['path']} | interrupted |", legacy)

    def test_existing_http_views_and_rebuild_action_use_the_same_renderer(self):
        status, body = self.call('GET', '/v1/views/board?project=view-fixture')
        self.assertEqual(status, 200)
        self.assertIn(self.expected('board', 'task'), body['markdown'])
        views_routes.startup(self.backend)
        views_routes.configure(self.backend, self.root / 'actions')
        request = {'target': {'kind': 'core'}, 'action': 'rebuild_views',
                   'arguments': {'project': 'view-fixture'}}
        status, action = self.call('POST', '/v1/actions', request)
        self.assertEqual((status, action['status'], action['executed'], action['shadow']),
                         (201, 'succeeded', True, False))
        output_ref = action['output_ref']
        self.assertEqual(hashlib.sha256(json.dumps(
            {'project': 'view-fixture', 'views': ['board', 'stop', 'handoff', 'inbox']},
            ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode()).hexdigest(),
            output_ref['sha256'])
        for view in ('board', 'stop', 'handoff', 'inbox'):
            if view == 'inbox':
                body = views_routes.get_views_inbox(
                    self.backend, {}, {'project': 'view-fixture'}, None, {})
            else:
                body = self.call('GET', f'/v1/views/{view}?project=view-fixture')
            self.assertEqual(body[0], 200)
            self.assertEqual((self.root / 'actions' / (view + '.md')).read_bytes(),
                             body[1]['markdown'].encode())
        status, replay = self.call('POST', '/v1/actions', request)
        self.assertEqual((status, replay['id'], replay['status']), (201, action['id'], 'succeeded'))


if __name__ == '__main__':
    unittest.main()
