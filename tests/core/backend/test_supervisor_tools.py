"""The typed supervisor tools over the real ledger: field-level refusals and the status self-report."""
import uuid

from core.api import APIError
from core.backend.events import rows
from core.backend.registry import validate

from tests.core.backend.test_tasks import TaskFixture

BOT_ID = 'a' * 32
TASK = {'title': '补全主管工具 schema', 'owner_bot': BOT_ID, 'change': True}


class SupervisorToolTests(TaskFixture):
    def setUp(self):
        super().setUp()
        (self.directory.parent / 'workspace' / 'test' / 'brief.md').write_text('Registered job brief')
        self.lead = self.bot('lead', kind='supervisor')
        self.session_row, self.headers = self.session(self.lead)
        self.worker = self.bot('worker')
        self.reviewer = self.bot('reviewer', kind='reviewer')
        self.bot('code-hard', kind='code-hard')

    def tool(self, body, headers=None):
        return self.call('post_supervisor_tool', body, headers=headers or self.headers)

    def refusal(self, status, code, body, headers=None):
        with self.assertRaises(APIError) as caught:
            self.tool(body, headers)
        error = caught.exception
        self.assertEqual((error.status, error.code), (status, code), error.message)
        # The HTTP layer wraps exactly this envelope; it stays inside the published Error schema.
        validate('Error', {'error': {'code': error.code, 'message': error.message, 'request_id': 'f' * 32}})
        return error.message

    def running_turn(self, session=None):
        turn = uuid.uuid4().hex
        self.store.create_turn(turn, (session or self.session_row)['id'])
        self.addCleanup(self.store.transition_turn, turn, 'succeeded')
        return turn

    def test_status_reports_the_calling_supervisor_and_its_dispatch_roles(self):
        self.running_turn()
        status, body = self.tool({'tool': 'status'})
        window = self.call('get_status')[1]
        self.assertEqual(status, 200)
        self.assertEqual((body['supervisor_bot_id'], body['session_id']), (self.lead['id'], self.session_row['id']))
        # Without a saved table the roles follow the Bot types, as _role_policy does.
        self.assertEqual(body['dispatch_roles'], ['code', 'code-hard', 'lookup', 'review', 'reviewer', 'worker'])
        self.assertEqual({key: body[key] for key in window}, window)
        self.assertEqual(set(body), set(window) | {'supervisor_bot_id', 'session_id', 'dispatch_roles', 'active_runs'})
        self.assertEqual(body['active_runs'], [])
        for key in ('name', 'definition', 'executors', 'brief', 'studio'):
            self.assertNotIn(key, body)

    def test_status_roles_follow_the_saved_table(self):
        self.call('put_dispatch_rules', {'roles': {'code': {'primary': [self.worker['id']]}}, 'rules': []},
                  headers={'If-Match': '"0"'})
        self.running_turn()
        _, body = self.tool({'tool': 'status'})
        self.assertEqual(body['dispatch_roles'], ['code'])

    def test_get_status_keeps_its_published_shapes(self):
        _, window = self.call('get_status')
        worker_session, worker_headers = self.session(self.worker)
        task = self.task(self.lead, change=False)
        self.store.create_run('owned-run', self.run_input(task, worker_session), status='running')
        self.assertEqual(self.call('get_status'), (200, window))
        self.running_turn()
        status, plain = self.backend.handle('get_status', {}, {}, None, self.headers, session_callback=True)
        self.assertEqual((status, plain), (200, window))
        validate('Status', plain)
        self.assertNotIn('supervisor_bot_id', plain)
        status, brief = self.backend.handle('get_status', {}, {}, None, worker_headers, session_callback=True)
        self.assertEqual((status, brief), (200, {'service': 'anpai', 'contract_version': window['contract_version'],
                                                 'session_id': worker_session['id'], 'state': worker_session['state']}))

    def test_status_runs_are_scoped_to_the_task_owner(self):
        other = self.bot('other lead', kind='supervisor')
        other_session, other_headers = self.session(other)
        worker_session, _ = self.session(self.worker)
        # A created a task for B. Both tasks have the same executor.
        creator = 'session:' + self.session_row['id']
        for task_id, owner in (('task-a', self.lead), ('task-b', other)):
            task = self.store.create_task(task_id, {'title': task_id, 'owner_bot': owner['id'], 'change': False},
                                          creator)
            self.store.create_run('run-' + task_id, self.run_input(task, worker_session), status='running')
        self.store.transition_run('run-task-a', 'done', verdict='pass')
        self.running_turn()
        self.running_turn(other_session)

        for headers, task_id, task_state, status, verdict in (
                (self.headers, 'task-a', 'done', 'succeeded', 'pass'),
                (other_headers, 'task-b', 'running', 'running', 'pending')):
            with self.subTest(task_id=task_id):
                _, body = self.tool({'tool': 'status'}, headers)
                self.assertEqual(body['active_runs'], [{
                    'task_id': task_id, 'task_title': task_id, 'task_state': task_state,
                    'run_id': 'run-' + task_id,
                    'executor_bot_id': self.worker['id'], 'executor_name': self.worker['name'],
                    'status': status, 'verdict': verdict, 'session_id': worker_session['id'],
                }])

    def test_status_run_title_is_cleaned_and_redacted_before_truncation(self):
        configured = 'fixture-credential-' + 'z' * 125
        self.backend.intake.files.secrets = (configured,)
        title = f'查\u202e看\x00\n{configured}\tpassword=fixture-value ' + '测' * 120
        task = self.store.create_task('t', {'title': title, 'owner_bot': self.lead['id'], 'change': False}, 'local')
        worker_session, _ = self.session(self.worker)
        self.store.create_run('run', self.run_input(task, worker_session), status='running')
        self.running_turn()

        _, body = self.tool({'tool': 'status'})
        summary = body['active_runs'][0]['task_title']
        self.assertEqual(len(summary), 120)
        self.assertEqual(summary, ('查看 [REDACTED] password=[REDACTED] ' + '测' * 120)[:120])
        self.assertEqual(self.store.get_task(task['id'])['title'], title)

    def test_status_limits_runs_and_prefers_active_then_latest_finished(self):
        worker_session, _ = self.session(self.worker)
        finished = [f'finished-{n:02}' for n in range(22, -1, -1)]
        for run_id in ('running', 'unknown', *finished, 'queued'):
            task = self.store.create_task(
                'task-' + run_id, {'title': 'Work', 'owner_bot': self.lead['id'], 'change': False}, 'local')
            self.store.create_run(run_id, self.run_input(task, worker_session),
                                  status='queued' if run_id == 'queued' else 'running')
            if run_id == 'unknown':
                self.store.transition_run(run_id, 'unknown')
            elif run_id.startswith('finished-'):
                self.store.transition_run(run_id, 'done')
        self.running_turn()

        _, body = self.tool({'tool': 'status'})
        self.assertEqual([run['run_id'] for run in body['active_runs']],
                         ['unknown', 'running', *reversed(finished[-18:])])

    def test_status_is_still_one_read_per_turn_and_closed_to_other_sessions(self):
        self.running_turn()
        self.assertEqual(self.tool({'tool': 'status'})[0], 200)
        with self.assertRaises(APIError) as again:
            self.tool({'tool': 'status'})
        self.assertEqual((again.exception.status, again.exception.code), (403, 'FORBIDDEN'))
        _, worker_headers = self.session(self.worker)
        with self.assertRaises(APIError) as outsider:
            self.tool({'tool': 'status'}, worker_headers)
        self.assertEqual((outsider.exception.status, outsider.exception.code), (403, 'FORBIDDEN'))
        for tool in ('wait', 'Bash', 'scorecard', 'run', None, ''):
            with self.subTest(tool=tool), self.assertRaises(APIError) as refused:
                self.tool({'tool': tool, 'input': {}})
            self.assertEqual((refused.exception.status, refused.exception.code), (403, 'FORBIDDEN'))

    def test_string_change_is_refused_naming_the_field_and_type(self):
        message = self.refusal(400, 'INVALID_REQUEST', {'tool': 'task', 'input': {**TASK, 'change': '合并'}})
        self.assertEqual(message, '字段 change 应为布尔值（true 或 false），现在是字符串。')
        self.assertEqual(rows(self.store, 'SELECT id FROM tasks'), [])
        # The plain route behind the tool says the same thing.
        with self.assertRaises(APIError) as direct:
            self.call('post_tasks', {**TASK, 'change': '合并'})
        self.assertEqual((direct.exception.status, direct.exception.code, direct.exception.message),
                         (400, 'INVALID_REQUEST', message))

    def test_other_bad_task_fields_are_named_without_their_values(self):
        cases = [
            ({'tool': 'task', 'input': {'title': 'x', 'owner_bot': BOT_ID}}, '请求体缺少必填字段：change。'),
            ({'tool': 'task', 'input': {**TASK, 'title': ''}}, '字段 title 不能为空。'),
            ({'tool': 'task', 'input': {**TASK, 'graph_ref': {'project': 'SECRET-project'}}},
             '字段 graph_ref 格式无效，应为对象（字段：project、node） 或 null。'),
            ({'tool': 'task', 'input': {**TASK, 'SECRET_KEY_sent-by-model': 'SECRET-value'}},
             '请求体含未定义的字段，只允许：title、owner_bot、change、line_id、graph_ref。'),
            ({'tool': 'task', 'input': 'SECRET-text'}, '请求体应为对象（字段：title、owner_bot、change、line_id、graph_ref），'
                                                    '现在是字符串。'),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                message = self.refusal(400, 'INVALID_REQUEST', body)
                self.assertEqual(message, expected)
                self.assertNotIn('SECRET', message)
        self.assertEqual(rows(self.store, 'SELECT id FROM tasks'), [])

    def test_unknown_owner_bot_asks_for_a_bot_id_without_echoing_the_guess(self):
        message = self.refusal(404, 'NOT_FOUND', {'tool': 'task', 'input': {**TASK, 'owner_bot': '平台工程师 Felix'}})
        self.assertEqual(message, '未找到对应的 owner_bot，请传入有效的 bot_id（32 位十六进制，不是名字）。')
        self.assertNotIn('Felix', message)
        self.assertEqual(rows(self.store, 'SELECT id FROM tasks'), [])
        with self.assertRaises(APIError) as direct:
            self.call('post_tasks', {**TASK, 'owner_bot': 'no-such-bot'})
        self.assertEqual((direct.exception.status, direct.exception.code, direct.exception.message),
                         (404, 'NOT_FOUND', message))
        # The supervisor's own id, as the status tool reports it, is accepted.
        created = self.tool({'tool': 'task', 'input': {**TASK, 'owner_bot': self.lead['id']}})[1]
        self.assertEqual((created['owner_bot'], created['change']), (self.lead['id'], True))

    def test_tool_envelope_problems_name_the_missing_or_extra_field(self):
        cases = [
            ({'tool': 'task'}, '此工具缺少字段：input。'),
            ({'tool': 'ask'}, '此工具缺少字段：input。'),
            ({'tool': 'status', 'input': {}}, '含未定义的字段，只允许：tool。'),
            # The existing order is kept: a dispatch without a usable task_id is told about that first.
            ({'tool': 'dispatch', 'input': {'task_revision': 1, 'role': 'code'}},
             '顶层 task_id 必须是不含斜杠的非空字符串。'),
            ({'tool': 'dispatch', 'task_id': 'a/b', 'input': {'task_revision': 1, 'role': 'code'}},
             '顶层 task_id 必须是不含斜杠的非空字符串。'),
            ({'tool': 'dispatch', 'task_id': 'SECRET-id', 'input': {'task_revision': 1, 'role': 'code'}, 'x': 1},
             '含未定义的字段，只允许：input、task_id、tool。'),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                message = self.refusal(400, 'INVALID_REQUEST', body)
                self.assertEqual(message, expected)
                self.assertNotIn('SECRET', message)

    def test_role_dispatch_names_the_bad_field_on_both_routes(self):
        task = self.task(self.lead, headers=self.headers)
        good = {'task_revision': task['revision'], 'role': 'code'}
        cases = [
            ({'role': 'code'}, '缺少必填字段：task_revision。'),
            ({'task_revision': '1', 'role': 'code'}, 'task_revision 应为不小于 1 的整数（任务当前的 revision）。'),
            ({'task_revision': True, 'role': 'code'}, 'task_revision 应为不小于 1 的整数（任务当前的 revision）。'),
            ({'task_revision': 1}, '缺少必填字段：role。'),
            ({'task_revision': 1, 'role': 'bad role'}, 'role 应为有效岗位名（字母、数字、_ . -，以字母或数字开头，'
                                                      '最长 64 位）；可用岗位见 status 的 dispatch_roles。'),
            ({'task_revision': 1, 'role': 'code', 'executor': 'SECRET-worker'},
             '含未定义的字段，只允许：task_revision、role、override_reason、effort_reason。'),
            ({'task_revision': 1, 'role': 'code', 'override_reason': '   '}, 'override_reason 应为 1–2048 个字符的非空白字符串。'),
        ]
        for inner, expected in cases:
            with self.subTest(inner=inner):
                message = self.refusal(400, 'INVALID_REQUEST', {'tool': 'dispatch', 'task_id': task['id'], 'input': inner})
                self.assertEqual(message, expected)
                with self.assertRaises(APIError) as direct:
                    self.call('post_task_dispatch', inner, id=task['id'], headers=self.headers)
                self.assertEqual((direct.exception.status, direct.exception.code, direct.exception.message),
                                 (400, 'INVALID_REQUEST', expected))
                self.assertNotIn('SECRET', message)
        self.assertEqual(rows(self.store, 'SELECT id FROM runs'), [])

    def test_ask_and_legacy_run_name_the_bad_field(self):
        message = self.refusal(400, 'INVALID_REQUEST', {'tool': 'ask', 'input': {
            'context': 'q', 'options': ['甲', '乙'], 'recommend': 'SECRET-choice'}})
        self.assertEqual(message, 'recommend 应为非空字符串，且必须是 options 中的一项。')
        self.assertNotIn('SECRET-choice', message)
        message = self.refusal(400, 'INVALID_REQUEST', {'tool': 'ask', 'input': {
            'context': 'q', 'options': ['甲'], 'recommend': '甲', 'approver': 'SECRET-name'}})
        self.assertEqual(message, '含未定义的字段，只允许：context、options、recommend、action、action_approve_option。')
        with self.assertRaises(APIError) as legacy:
            self.call('post_runs', {'task_id': 't', 'executor': 'e', 'model': 'm', 'effort': 'low', 'session_id': 's',
                                    'bot_version': 'SECRET-version', 'task_revision': 1}, headers=self.headers)
        self.assertEqual((legacy.exception.status, legacy.exception.code, legacy.exception.message),
                         (400, 'INVALID_REQUEST', '字段 bot_version 应为不小于 1 的整数，现在是字符串。'))

    def test_valid_task_and_ask_still_succeed_through_the_tools(self):
        task = self.tool({'tool': 'task', 'input': {**TASK, 'owner_bot': self.lead['id']}})[1]
        self.assertEqual((task['owner_bot'], task['change'], task['created_by']),
                         (self.lead['id'], True, 'session:' + self.session_row['id']))
        decision = self.tool({'tool': 'ask', 'input': {'context': 'q', 'options': ['甲', '乙'], 'recommend': '甲'}})[1]
        self.assertEqual((decision['state'], decision['recommend']), ('open', '甲'))

    def close_task(self, task, state, headers=None):
        return self.tool({'tool': 'task_close', 'task_id': task['id'],
                          'input': {'task_revision': task['revision'], 'state': state}}, headers=headers)

    def test_task_close_closes_own_read_only_and_reviewed_write_tasks(self):
        read_only = self.patch_task(self.task(self.lead, change=False), {'state': 'running'})
        closed = self.close_task(read_only, 'done')[1]
        self.assertEqual((closed['state'], closed['revision']), ('done', read_only['revision']))

        write = self.patch_task(self.task(self.lead, change=True), {'state': 'running'})
        self.refusal(422, 'REVIEW_REQUIRED', {
            'tool': 'task_close', 'task_id': write['id'],
            'input': {'task_revision': write['revision'], 'state': 'done'}})
        (_, reviewer_headers) = self.session(self.reviewer)
        self.review(write, reviewer_headers)
        headers = {'X-Anpai-Session': self.headers['X-Anpai-Session'],
                   'Idempotency-Key': uuid.uuid4().hex}
        original = dict(headers)
        status, body = self.backend.handle(
            'post_supervisor_tool', {}, {},
            {'tool': 'task_close', 'task_id': write['id'],
             'input': {'task_revision': write['revision'], 'state': 'done'}}, headers)
        self.assertEqual((status, body['state']), (200, 'done'))
        self.assertEqual(headers, original)

        droppable = self.patch_task(self.task(self.lead, change=False), {'state': 'running'})
        self.assertEqual(self.close_task(droppable, 'dropped')[1]['state'], 'dropped')

    def test_task_close_cannot_close_another_supervisors_task(self):
        other = self.bot('other lead', kind='supervisor')
        self.session(other)
        task = self.patch_task(self.task(other, change=False), {'state': 'running'})
        self.refusal(403, 'FORBIDDEN', {
            'tool': 'task_close', 'task_id': task['id'],
            'input': {'task_revision': task['revision'], 'state': 'done'}})

    def test_task_close_refuses_to_drop_task_with_active_run(self):
        task = self.patch_task(self.task(self.lead, change=False), {'state': 'running'})
        worker_session, _ = self.session(self.worker)
        self.store.create_run('active-task-close', self.run_input(task, worker_session), status='running')
        self.refusal(409, 'TURN_STOP_UNCONFIRMED', {
            'tool': 'task_close', 'task_id': task['id'],
            'input': {'task_revision': task['revision'], 'state': 'dropped'}})

    def test_task_close_names_invalid_fields_without_echoing_values(self):
        task = self.patch_task(self.task(self.lead, change=False), {'state': 'running'})
        revision = task['revision']
        cases = [
            ({'tool': 'task_close', 'task_id': task['id'],
              'input': {'task_revision': revision, 'state': 'running'}},
             'state 取值无效，应为以下之一："done"、"dropped"。'),
            ({'tool': 'task_close', 'task_id': task['id'],
              'input': {'task_revision': revision, 'state': 'done', 'evidence': []}},
             '含未定义的字段，只允许：task_revision、state。'),
            ({'tool': 'task_close', 'task_id': task['id'],
              'input': {'task_revision': 0, 'state': 'done'}},
             'task_revision 应为不小于 1 的整数。'),
            ({'tool': 'task_close', 'task_id': task['id'], 'input': {'state': 'done'}},
             '缺少必填字段：task_revision。'),
            ({'tool': 'task_close', 'input': {'task_revision': revision, 'state': 'done'}},
             '顶层 task_id 必须是不含斜杠的非空字符串。'),
            ({'tool': 'task_close', 'task_id': 'a/b',
              'input': {'task_revision': revision, 'state': 'done'}},
             '顶层 task_id 必须是不含斜杠的非空字符串。'),
        ]
        for body, expected in cases:
            with self.subTest(body=body):
                message = self.refusal(400, 'INVALID_REQUEST', body)
                self.assertEqual(message, expected)
                self.assertNotIn('SECRET', message)


if __name__ == '__main__':
    import unittest
    unittest.main()
