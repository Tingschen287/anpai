"""Role dispatch through the backend registry and the real ledger."""
import time
import uuid
from unittest.mock import patch

from core.backend.events import rows
from core.store import StoreError
from test_tasks import TaskFixture


class RoleDispatchTests(TaskFixture):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.backend.close)
        self.workspace = self.directory.parent / 'workspace'
        (self.workspace / 'test' / 'brief.md').write_text('Registered job brief')
        self.lead = self.bot('lead', kind='supervisor')
        self.session_id, self.headers = self.session(self.lead)
        self.task_row = self.task(self.lead, headers=self.headers)
        self.request = {'task_revision': self.task_row['revision'], 'role': 'code'}

    def dispatch(self, key=None, request=None):
        return self.call('post_task_dispatch', request or self.request, headers=self.headers,
                         id=self.task_row['id'], key=key)

    def blocks(self, task, request_id):
        turn = uuid.uuid4().hex
        self.store.create_turn(turn, self.session_id['id'])
        try:
            return self.call('get_task_dispatch_blocks', id=task['id'], headers=self.headers,
                             query={'request_id': request_id})[1]['items']
        finally:
            self.store.transition_turn(turn, 'succeeded')

    def worker(self, name):
        bot = self.bot(name)
        (self.workspace / name).mkdir()
        definition = self.store.get_bot(bot['id'])['definition']
        return self.call('put_bots_id', {**definition, 'studio': name},
                         headers={'If-Match': '"1"'}, id=bot['id'])[1]

    def test_block_is_correlated_and_original_key_never_dispatches(self):
        status, denied = self.dispatch(key='same')
        self.assertEqual(status, 409)
        request_id = denied['error']['request_id']
        report, = self.blocks(self.task_row, request_id)
        self.assertEqual((report['request_id'], report['reason_code'], report['stage']),
                         (request_id, 'NO_ELIGIBLE_EXECUTOR', 'selection'))
        self.assertTrue(report['next_action'])
        self.assertNotIn('run_id', report)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        worker = self.worker('worker')
        self.assertEqual(self.dispatch(key='same'), (status, denied))
        _, result = self.dispatch(key='new')
        self.assertEqual(result['run']['executor'], worker['id'])
        self.assertEqual(len(rows(self.store, 'SELECT id FROM runs')), 1)

    def test_rules_compare_and_swap_and_unavailable_candidate(self):
        first, second = self.worker('first'), self.worker('second')
        rules = {'roles': {'code': {'primary': [first['id'], second['id']]}}, 'rules': []}
        status, saved = self.call('put_dispatch_rules', rules, headers={'If-Match': '"0"'})
        self.assertEqual((status, saved), (200, {'revision': 1, **rules}))
        self.error('CONFLICT', 'put_dispatch_rules', rules, headers={'If-Match': '"0"'})
        self.error('FORBIDDEN', 'get_dispatch_rules', headers=self.headers)
        get_bot = self.store.get_bot

        def get(candidate, *args):
            if candidate == first['id']:
                raise StoreError('UNAVAILABLE')
            return get_bot(candidate, *args)

        with patch.object(self.store, 'get_bot', side_effect=get):
            _, result = self.dispatch()
        self.assertEqual(result['run']['executor'], second['id'])

    def test_missing_or_changed_brief_does_not_create_run(self):
        worker = self.worker('worker')
        brief = self.workspace / 'test' / 'brief.md'
        original = brief.read_text()
        brief.unlink()
        status, denied = self.dispatch()
        self.assertEqual((status, denied['error']['code']), (409, 'CONFLICT'))
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        brief.write_text(original)
        self.dispatch()
        task = self.task(self.lead, headers=self.headers)
        brief.write_text('Changed without a Bot update')
        status, denied = self.call('post_task_dispatch', self.request, id=task['id'], headers=self.headers)
        self.assertEqual(status, 409)
        report, = self.blocks(task, denied['error']['request_id'])
        self.assertEqual(report['reason_code'], 'BRIEF_UNAVAILABLE')
        self.assertEqual(len(rows(self.store, 'SELECT id FROM runs')), 1)
        self.assertEqual(len(rows(self.store, 'SELECT id FROM sessions WHERE bot_id=?', worker['id'])), 1)


    def test_rejected_turn_admission_rolls_back_session_run_and_messages(self):
        worker = self.worker('worker')
        with patch.object(self.store, 'create_turn', side_effect=StoreError('CONFLICT')):
            status, denied = self.dispatch()
        self.assertEqual(status, 409)
        report, = self.blocks(self.task_row, denied['error']['request_id'])
        self.assertEqual(report['request_id'], denied['error']['request_id'])
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])
        self.assertEqual(rows(self.store, 'SELECT id FROM sessions WHERE bot_id=?', worker['id']), [])
        self.assertEqual(rows(self.store, 'SELECT mid FROM messages'), [])
        self.assertEqual(self.store.get_task(self.task_row['id'])['state'], 'new')

    def test_confirmed_quota_failure_reselects_inside_the_role(self):
        first, unassigned, second = (self.worker(name) for name in ('first', 'unassigned', 'second'))
        routing = {'roles': {'code': {'primary': [first['id'], second['id']]}}, 'rules': []}
        self.call('put_dispatch_rules', routing, headers={'If-Match': '"0"'})
        launches = []

        def send(turn, text):
            bot = turn.session['bot_id']
            launches.append((bot, text))
            if bot == first['id']:
                turn.finish('failed', {'code': 'QUOTA_EXHAUSTED'})
            else:
                turn.finish('succeeded')

        self.backend.connectors['fake'].send = send
        self.assertEqual(self.dispatch()[0], 201)
        deadline = time.monotonic() + 4
        while len(launches) < 2 and time.monotonic() < deadline:
            time.sleep(.02)
        self.assertEqual([entry[0] for entry in launches], [first['id'], second['id']])
        self.assertTrue(all('Registered job brief' in text for _, text in launches))
        self.assertEqual(rows(self.store, 'SELECT id FROM sessions WHERE bot_id=?', unassigned['id']), [])
