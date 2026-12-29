"""The supervisor's stdio MCP adapter: complete tool schemas and field-level local refusals."""
import json
import os
import subprocess
import sys
import unittest
from unittest.mock import patch

from core.cli.command import CliError
from core.connectors import _supervisor_tools as tools
from core.connectors._supervisor_launch import TOOL_SERVER

BOT = 'a' * 32
TASK = {'title': '补全主管工具 schema', 'owner_bot': BOT, 'change': True}


class SupervisorToolSchemaTests(unittest.TestCase):
    def test_list_offers_exactly_eight_tools_for_a_workspace_enabled_launch(self):
        request = {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'}
        listed = tools.reply(request, workspace_read=True)
        self.assertEqual([tool['name'] for tool in listed['result']['tools']],
                         ['status', 'ask', 'task', 'task_close', 'dispatch', 'run', 'read_file', 'list_dir'])
        self.assertEqual([tool['name'] for tool in tools.reply(request)['result']['tools']],
                         ['status', 'ask', 'task', 'task_close', 'dispatch', 'run'])
        for tool in listed['result']['tools']:
            schema = tool['inputSchema']
            self.assertEqual(schema['type'], 'object', tool['name'])
            self.assertIs(schema['additionalProperties'], False, tool['name'])
            self.assertTrue(tool['description'])

    def test_task_schema_states_types_and_required_fields(self):
        schema = tools.input_schema('task')
        self.assertEqual((schema['required'], list(schema['properties'])), (['input'], ['input', 'idempotency_key']))
        inner = schema['properties']['input']
        self.assertEqual(inner['type'], 'object')
        self.assertEqual(inner['required'], ['title', 'owner_bot', 'change'])
        self.assertIs(inner['additionalProperties'], False)
        props = inner['properties']
        self.assertEqual((props['title']['type'], props['title']['minLength']), ('string', 1))
        self.assertEqual((props['owner_bot']['type'], props['owner_bot']['minLength']), ('string', 1))
        self.assertEqual(props['change']['type'], 'boolean')
        self.assertEqual(props['line_id']['type'], ['string', 'null'])
        self.assertEqual(props['graph_ref']['type'], ['object', 'null'])
        self.assertEqual(sorted(props['graph_ref']['properties']), ['node', 'project'])
        # The model is told where owner_bot comes from, how to format title brief, and what change means.
        self.assertIn('首行用 8–14 字简写任务简要', props['title']['description'])
        self.assertIn('换行后可写完整任务要求和验收标准', props['title']['description'])
        self.assertIn('supervisor_bot_id', props['owner_bot']['description'])
        self.assertIn('bot_id', props['owner_bot']['description'])
        self.assertIn('true', props['change']['description'])
        self.assertIn('false', props['change']['description'])

    def test_dispatch_schema_takes_an_integer_revision_and_a_role_name(self):
        schema = tools.input_schema('dispatch')
        self.assertEqual(sorted(schema['required']), ['input', 'task_id'])
        self.assertEqual((schema['properties']['task_id']['type'], schema['properties']['task_id']['minLength']),
                         ('string', 1))
        inner = schema['properties']['input']
        self.assertEqual(inner['required'], ['task_revision', 'role'])
        self.assertIs(inner['additionalProperties'], False)
        self.assertEqual(sorted(inner['properties']),
                         ['effort_reason', 'override_reason', 'role', 'task_revision'])
        self.assertEqual((inner['properties']['task_revision']['type'], inner['properties']['task_revision']['minimum']),
                         ('integer', 1))
        self.assertEqual(inner['properties']['role']['type'], 'string')
        self.assertEqual(inner['properties']['role']['pattern'], '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$')
        for key in ('override_reason', 'effort_reason'):
            self.assertEqual(inner['properties'][key]['type'], 'string')
            self.assertIn(key, inner['properties'])
            self.assertNotIn(key, inner['required'])

    def test_task_close_schema_takes_task_id_revision_and_terminal_state(self):
        schema = tools.input_schema('task_close')
        self.assertEqual(sorted(schema['required']), ['input', 'task_id'])
        self.assertEqual(sorted(schema['properties']), ['idempotency_key', 'input', 'task_id'])
        self.assertEqual((schema['properties']['task_id']['type'], schema['properties']['task_id']['minLength']),
                         ('string', 1))
        inner = schema['properties']['input']
        self.assertEqual(inner['required'], ['task_revision', 'state'])
        self.assertIs(inner['additionalProperties'], False)
        self.assertEqual(sorted(inner['properties']), ['state', 'task_revision'])
        self.assertEqual((inner['properties']['task_revision']['type'], inner['properties']['task_revision']['minimum']),
                         ('integer', 1))
        self.assertEqual(inner['properties']['state']['type'], 'string')
        self.assertEqual(inner['properties']['state']['enum'], ['done', 'dropped'])
        self.assertIn('task_close', tools.COMMANDS)
        self.assertIn('change=true', tools.COMMANDS['task_close'])

    def test_ask_and_run_schemas_name_every_field(self):
        ask = tools.input_schema('ask')['properties']['input']
        self.assertEqual(ask['required'], ['context', 'options', 'recommend'])
        self.assertEqual(sorted(ask['properties']), ['action', 'action_approve_option', 'context', 'options',
                                                     'recommend'])
        self.assertEqual((ask['properties']['options']['type'], ask['properties']['options']['minItems'],
                          ask['properties']['options']['items']['type']), ('array', 1, 'string'))
        run = tools.input_schema('run')['properties']['input']
        self.assertEqual(run['required'], ['task_id', 'executor', 'model', 'effort', 'session_id', 'bot_version',
                                           'task_revision'])
        self.assertEqual(sorted(run['properties']), sorted([*run['required'], 'override_reason', 'effort_reason']))
        for key in ('task_id', 'executor', 'model', 'effort', 'session_id'):
            self.assertEqual((run['properties'][key]['type'], run['properties'][key]['minLength']), ('string', 1), key)
        for key in ('bot_version', 'task_revision'):
            self.assertEqual((run['properties'][key]['type'], run['properties'][key]['minimum']), ('integer', 1), key)

    def test_status_takes_no_arguments(self):
        schema = tools.input_schema('status')
        self.assertEqual(schema, {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False})
        self.assertIn('supervisor_bot_id', tools.COMMANDS['status'])
        self.assertIn('dispatch_roles', tools.COMMANDS['status'])
        self.assertIn('自己名下小弟任务的 active_runs 实时状态', tools.COMMANDS['status'])

    def test_status_mcp_reply_preserves_the_run_summary(self):
        body = {'service': 'anpai', 'supervisor_bot_id': BOT, 'session_id': 'lead-session', 'dispatch_roles': [],
                'active_runs': [{'task_id': 'task', 'task_title': '任务', 'task_state': 'running', 'run_id': 'run',
                                 'executor_bot_id': 'b' * 32, 'executor_name': 'Worker', 'status': 'running',
                                 'verdict': 'pending', 'session_id': 'worker-session'}]}
        with patch.object(tools, 'exchange', return_value=(200, body)), \
                patch.dict(os.environ, {'ANPAI_SESSION': 'session-value'}):
            reply = tools.reply({'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call', 'params': {'name': 'status'}})
        self.assertFalse(reply['result']['isError'])
        self.assertEqual(json.loads(reply['result']['content'][0]['text']), body)


class SupervisorToolCallTests(unittest.TestCase):
    def call(self, name, arguments):
        with patch.object(tools, 'exchange', return_value=(200, {'service': 'anpai'})) as exchange, \
                patch.dict(os.environ, {'ANPAI_SESSION': 'session-value'}):
            try:
                return 'ok', tools.call_tool(name, arguments), exchange.call_args
            except CliError as exc:
                return 'err', exc.code, exc.message

    def test_whitelist_is_unchanged(self):
        for name in ('wait', 'Bash', 'Read', 'status --all', '', None, 3, ['task']):
            with self.subTest(name=name):
                self.assertEqual(self.call(name, {})[1], 'FORBIDDEN')
        for method in ('resources/list', 'prompts/get', 'shutdown'):
            reply = tools.reply({'jsonrpc': '2.0', 'id': 7, 'method': method})
            self.assertEqual(reply['error']['code'], -32601)
        reply = tools.reply({'jsonrpc': '2.0', 'id': 8, 'method': 'tools/call', 'params': 'task'})
        self.assertEqual(reply['error']['code'], -32602)
        self.assertIsNone(tools.reply({'jsonrpc': '2.0', 'method': 'notifications/initialized'}))

    def test_string_change_is_refused_locally_naming_the_field_not_the_value(self):
        _, code, message = self.call('task', {'input': {**TASK, 'change': '合并'}})
        self.assertEqual(code, 'INVALID_REQUEST')
        self.assertIn('anpai_task.input.change', message)
        self.assertIn('布尔值', message)
        self.assertNotIn('合并', message)

    def test_wrong_types_and_missing_fields_name_the_field(self):
        cases = [
            ('task', {'input': {'title': 'x', 'owner_bot': BOT}}, 'anpai_task.input 缺少必填字段：change。'),
            ('task', {'input': {**TASK, 'owner_bot': 7}}, 'anpai_task.input.owner_bot 应为字符串，现在是整数。'),
            ('task', {'input': {**TASK, 'title': ''}}, 'anpai_task.input.title 不能是空字符串。'),
            ('task', {'input': {**TASK, 'graph_ref': {'project': 'p'}}}, 'anpai_task.input.graph_ref 缺少必填字段：node。'),
            ('task', {'input': 'merge'}, 'anpai_task.input 应为对象，现在是字符串。'),
            ('task', {'title': 'x'}, 'anpai_task 缺少必填字段：input。'),
            ('dispatch', {'task_id': 'abc', 'input': {'role': 'code'}}, 'anpai_dispatch.input 缺少必填字段：task_revision。'),
            ('dispatch', {'task_id': 'abc', 'input': {'task_revision': '1', 'role': 'code'}},
             'anpai_dispatch.input.task_revision 应为不小于 1 的整数，现在是字符串。'),
            ('dispatch', {'task_id': 'abc', 'input': {'task_revision': 0, 'role': 'code'}},
             'anpai_dispatch.input.task_revision 不能小于 1。'),
            ('dispatch', {'input': {'task_revision': 1, 'role': 'code'}}, 'anpai_dispatch 缺少必填字段：task_id。'),
            ('dispatch', {'task_id': 'abc', 'input': {'task_revision': 1, 'role': 'bad role'}},
             'anpai_dispatch.input.role 格式不对：以字母或数字开头，只含字母、数字、_ . -，最长 64 位。'),
            ('task_close', {'task_id': 'abc', 'input': {'state': 'done'}},
             'anpai_task_close.input 缺少必填字段：task_revision。'),
            ('task_close', {'task_id': 'abc', 'input': {'task_revision': '1', 'state': 'done'}},
             'anpai_task_close.input.task_revision 应为不小于 1 的整数，现在是字符串。'),
            ('task_close', {'task_id': 'abc', 'input': {'task_revision': 1, 'state': 'running'}},
             'anpai_task_close.input.state 取值无效，只能是以下之一："done"、"dropped"。'),
            ('task_close', {'task_id': 'abc', 'input': {'task_revision': 1, 'state': 'done', 'evidence': []}},
             'anpai_task_close.input 含未定义的字段，只允许：task_revision、state。'),
            ('task_close', {'input': {'task_revision': 1, 'state': 'done'}},
             'anpai_task_close 缺少必填字段：task_id。'),
            ('ask', {'input': {'context': 'q', 'options': [], 'recommend': 'a'}}, 'anpai_ask.input.options 至少要有 1 项。'),
            ('ask', {'input': {'context': 'q', 'options': [1], 'recommend': 'a'}},
             'anpai_ask.input.options[0] 应为字符串，现在是整数。'),
            ('run', {'input': {'task_id': 't', 'executor': 'e', 'model': 'm', 'effort': 'low', 'session_id': 's',
                               'bot_version': '1', 'task_revision': 1}},
             'anpai_run.input.bot_version 应为不小于 1 的整数，现在是字符串。'),
            ('run', {'input': {'task_id': 't', 'executor': 'e', 'model': 'm', 'effort': 'low', 'session_id': 's',
                               'bot_version': 1}},
             'anpai_run.input 缺少必填字段：task_revision。'),
            ('status', {'input': {}}, 'anpai_status 含未定义的字段，只允许：空对象。'),
            ('task', ['x'], 'anpai_task 的参数必须是对象，现在是数组。'),
        ]
        for name, arguments, expected in cases:
            with self.subTest(name=name, arguments=arguments):
                _, code, message = self.call(name, arguments)
                self.assertEqual(code, 'INVALID_REQUEST')
                self.assertEqual(message, expected)

    def test_unknown_fields_list_the_accepted_names_and_never_the_key_sent(self):
        _, code, message = self.call('task', {'input': {**TASK, 'SECRET_KEY_sent-by-model': 1}})
        self.assertEqual(code, 'INVALID_REQUEST')
        self.assertEqual(message, 'anpai_task.input 含未定义的字段，只允许：title、owner_bot、change、line_id、graph_ref。')
        _, code, message = self.call('status', {'SECRET_KEY_sent-by-model': 1})
        self.assertEqual(code, 'INVALID_REQUEST')
        self.assertEqual(message, 'anpai_status 含未定义的字段，只允许：空对象。')
        self.assertNotIn('SECRET', message)

    def test_no_request_leaves_the_adapter_for_a_refused_call(self):
        with patch.object(tools, 'exchange') as exchange:
            for name, arguments in (('task', {'input': {**TASK, 'change': '合并'}}), ('status', {'input': {}}),
                                    ('wait', {}), ('read_file', {'input': {'path': 'notes.md'}}),
                                    ('list_dir', {'input': {}})):
                with self.subTest(name=name), self.assertRaises(CliError):
                    tools.call_tool(name, arguments)
            exchange.assert_not_called()

    def test_workspace_calls_use_the_typed_route(self):
        with patch.object(tools, 'base_endpoint', return_value=('127.0.0.1', 18761)), \
                patch.object(tools, 'session_value', return_value='session-value'), \
                patch.object(tools, 'exchange', return_value=(200, {})) as exchange:
            for name, body in (('read_file', {'path': 'notes.md'}), ('list_dir', {})):
                with self.subTest(name=name):
                    self.assertEqual(tools.call_tool(name, {'input': body}, workspace_read=True), (200, {}))
                    self.assertEqual(exchange.call_args.args[2:6],
                                     ('POST', '/v1/supervisor/tools', 'session-value', 'session-value'))
                    self.assertEqual(exchange.call_args.args[7], {'tool': name, 'input': body})

    def test_valid_calls_carry_the_typed_body_to_the_existing_routes(self):
        cases = [
            ('status', {}, '/v1/supervisor/tools', {'tool': 'status'}),
            ('task', {'input': TASK}, '/v1/supervisor/tools', {'tool': 'task', 'input': TASK}),
            ('ask', {'input': {'context': 'q', 'options': ['a', 'b'], 'recommend': 'a'}}, '/v1/supervisor/tools',
             {'tool': 'ask', 'input': {'context': 'q', 'options': ['a', 'b'], 'recommend': 'a'}}),
            ('task_close', {'task_id': 'abc', 'input': {'task_revision': 3, 'state': 'dropped'}},
             '/v1/supervisor/tools',
             {'tool': 'task_close', 'task_id': 'abc', 'input': {'task_revision': 3, 'state': 'dropped'}}),
            ('dispatch', {'task_id': 'abc', 'input': {'task_revision': 1, 'role': 'code'}}, '/v1/supervisor/tools',
             {'tool': 'dispatch', 'task_id': 'abc', 'input': {'task_revision': 1, 'role': 'code'}}),
            ('run', {'input': {'task_id': 't', 'executor': BOT, 'model': 'm', 'effort': 'low', 'session_id': 's',
                               'bot_version': 1, 'task_revision': 1, 'effort_reason': 'why'}}, '/v1/runs',
             {'task_id': 't', 'executor': BOT, 'model': 'm', 'effort': 'low', 'session_id': 's', 'bot_version': 1,
              'task_revision': 1, 'effort_reason': 'why'}),
        ]
        for name, arguments, path, body in cases:
            with self.subTest(name=name):
                status, result, call = self.call(name, arguments)
                self.assertEqual((status, result), ('ok', (200, {'service': 'anpai'})))
                self.assertEqual(call.args[:4], ('127.0.0.1', 18761, 'POST', path))
                self.assertEqual(call.args[4:6], ('session-value', 'session-value'))  # bearer and session header
                self.assertEqual(call.args[7], body)
                self.assertTrue(call.args[8])  # a fresh idempotency key
        _, _, call = self.call('task', {'input': TASK, 'idempotency_key': 'retry-same'})
        self.assertEqual(call.args[8], 'retry-same')
        self.assertEqual(self.call('task', {'input': TASK, 'idempotency_key': ''}),
                         ('err', 'INVALID_REQUEST', '幂等键必须是非空字符串。'))

    def test_tool_result_wraps_the_refusal_as_text_without_a_value(self):
        reply = tools.reply({'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call',
                             'params': {'name': 'task', 'arguments': {'input': dict(TASK, change='合并')}}})
        self.assertEqual(reply['id'], 3)
        self.assertTrue(reply['result']['isError'])
        body = json.loads(reply['result']['content'][0]['text'])
        self.assertEqual(body['error']['code'], 'INVALID_REQUEST')
        self.assertIn('change', body['error']['message'])
        self.assertNotIn('合并', body['error']['message'])

    def test_the_isolated_server_process_answers_list_and_refuses_before_any_network(self):
        env = {'ANPAI_BASE_URL': 'http://127.0.0.1:1', 'PATH': os.environ.get('PATH', '')}
        lines = [
            {'jsonrpc': '2.0', 'id': 0, 'method': 'initialize'},
            {'jsonrpc': '2.0', 'id': 1, 'method': 'tools/list'},
            {'jsonrpc': '2.0', 'id': 2, 'method': 'tools/call',
             'params': {'name': 'task', 'arguments': {'input': {**TASK, 'change': '合并'}}}},
            {'jsonrpc': '2.0', 'id': 3, 'method': 'tools/call', 'params': {'name': 'wait'}},
            {'jsonrpc': '2.0', 'id': 4, 'method': 'tools/call', 'params': {'name': 'status'}},
        ]
        run = subprocess.run([sys.executable, '-I', '-B', str(TOOL_SERVER)],
                             input=''.join(json.dumps(line) + '\n' for line in lines), env=env, cwd=TOOL_SERVER.parents[2],
                             capture_output=True, text=True, timeout=20, check=True)
        replies = [json.loads(line) for line in run.stdout.splitlines()]
        self.assertEqual([reply['id'] for reply in replies], [0, 1, 2, 3, 4])
        self.assertEqual([tool['name'] for tool in replies[1]['result']['tools']],
                         ['status', 'ask', 'task', 'task_close', 'dispatch', 'run'])
        refused = json.loads(replies[2]['result']['content'][0]['text'])['error']
        self.assertEqual((replies[2]['result']['isError'], refused['code']), (True, 'INVALID_REQUEST'))
        self.assertIn('anpai_task.input.change', refused['message'])
        # No session value is present, so even a valid call stops locally before the HTTP route.
        missing = json.loads(replies[4]['result']['content'][0]['text'])['error']
        self.assertEqual(missing['code'], 'INVALID_REQUEST')
        self.assertIn('ANPAI_SESSION', missing['message'])


if __name__ == '__main__':
    unittest.main()
