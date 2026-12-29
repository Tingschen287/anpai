"""Stdio MCP adapter for the supported anpai commands. No shell or generic HTTP access."""
import json
from pathlib import Path
import re
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.cli.command import CliError, base_endpoint, exchange, http_timeout, idempotency_key, session_value
from core.connectors.supervisor import WORKSPACE_READ_TOOLS

COMMANDS = {
    'status': ('调 anpai_status 查看服务健康、自身 supervisor_bot_id（建任务时填入 owner_bot 的 32 位 bot_id）、'
               '可用的 dispatch_roles，以及自己名下小弟任务的 active_runs 实时状态。每轮只能查一次。'),
    'ask': ('anpai ask. 提交一个要人定的问题：input 填 context、options、recommend，然后结束本轮。'
            '答复会作为新一轮送达。'),
    'task': ('anpai task. 建任务：input 填 title、owner_bot（你的 32 位 bot_id，取 anpai_status 返回的 '
             'supervisor_bot_id）和 change（布尔值 true/false）。'),
    'task_close': ('anpai task_close. 收口自己名下任务：顶层 task_id，input 填 task_revision（整数）和 '
                   'state（"done" 或 "dropped"）。写任务（change=true）标 done 前仍须已有独立验收通过。'),
    'dispatch': ('anpai dispatch. 按岗位给任务派执行者：顶层 task_id，input 填 task_revision（整数）和 '
                 'role（anpai_status 返回的 dispatch_roles 之一）。'),
    'run': ('anpai run. 旧式派工，直接指定执行者。input 填 task_id、executor、model、effort、session_id、'
            'bot_version、task_revision。'),
    'read_file': ('仅供 owner 人工主管读取已登记工作区内的 UTF-8 文本。input 填相对 path，可指定起止行。'
                  '每次最多 400 行、64 KiB。只读，无写入或 Shell 权限。'),
    'list_dir': ('仅供 owner 人工主管列出已登记工作区内的单层目录。input 可填相对 path，省略时列出根目录。'
                 '每次最多 200 条。只读，无写入或 Shell 权限。'),
}
WORKSPACE_READ_ARG = '--workspace-read'
MAX_MESSAGE = 1024 * 1024
# Mirrors ms.openapi.json Role: the service accepts the same names for role dispatch.
_ROLE = '^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$'
_REASON = {'type': 'string', 'minLength': 1, 'pattern': '\\S'}
_GRAPH_REF = {'type': ['object', 'null'],
              'properties': {'project': {'type': 'string', 'minLength': 1, 'description': '项目 ID'},
                             'node': {'type': 'string', 'minLength': 1, 'description': '节点 ID'}},
              'required': ['project', 'node'], 'additionalProperties': False,
              'description': '可选。Graph 项目与节点；不用时省略或传 null。'}
_WORKSPACE_PATH = {'type': 'string', 'maxLength': 512, 'description': '工作区内的相对路径'}
INPUTS = {
    'read_file': {
        'type': 'object',
        'properties': {
            'path': {**_WORKSPACE_PATH, 'minLength': 1},
            'start_line': {'type': 'integer', 'minimum': 1, 'description': '起始行，默认 1'},
            'end_line': {'type': 'integer', 'minimum': 1, 'description': '结束行（包含），不得小于起始行'},
        },
        'required': ['path'],
        'additionalProperties': False,
    },
    'list_dir': {
        'type': 'object',
        'properties': {'path': {**_WORKSPACE_PATH, 'description': '目录的相对路径，默认 "."'}},
        'required': [],
        'additionalProperties': False,
    },
    'ask': {
        'type': 'object',
        'description': 'DecisionInput。',
        'properties': {
            'context': {'type': 'string', 'minLength': 1, 'description': '要问的问题'},
            'options': {'type': 'array', 'items': {'type': 'string', 'minLength': 1}, 'minItems': 1,
                        'description': '可选答案，至少一项'},
            'recommend': {'type': 'string', 'minLength': 1, 'description': '你推荐的答案，必须是 options 之一'},
            'action': {'type': ['object', 'null'],
                       'properties': {'target': {'type': 'object',
                                                 'properties': {'kind': {'type': 'string', 'enum': ['core', 'plugin']},
                                                                'plugin_id': {'type': 'string', 'minLength': 1}},
                                                 'required': ['kind'], 'additionalProperties': False},
                                      'action': {'type': 'string', 'minLength': 1},
                                      'arguments': {'type': 'object'}},
                       'required': ['target', 'action', 'arguments'], 'additionalProperties': False,
                       'description': '可选。答复后要触发的动作；不用时省略或传 null。'},
            'action_approve_option': {'type': ['string', 'null'], 'minLength': 1,
                                      'description': '可选。带 action 时必填，且必须是 options 之一；'
                                                     '没有 action 时为 null。'},
        },
        'required': ['context', 'options', 'recommend'],
        'additionalProperties': False,
    },
    'task': {
        'type': 'object',
        'description': 'TaskInput。',
        'properties': {
            'title': {'type': 'string', 'minLength': 1,
                      'description': '任务标题；首行用 8–14 字简写任务简要（显示在小弟头像下方），换行后可写完整任务要求和验收标准'},
            'owner_bot': {'type': 'string', 'minLength': 1,
                          'description': '负责这件活的主管 bot_id（32 位十六进制），不是名字。'
                                         '填 anpai_status 返回的 supervisor_bot_id'},
            'change': {'type': 'boolean',
                       'description': '布尔值：true 表示要改代码或状态，false 表示只读调研'},
            'line_id': {'type': ['string', 'null'], 'description': '可选。业务线 ID'},
            'graph_ref': _GRAPH_REF,
        },
        'required': ['title', 'owner_bot', 'change'],
        'additionalProperties': False,
    },
    'task_close': {
        'type': 'object',
        'description': 'TaskCloseInput。',
        'properties': {
            'task_revision': {'type': 'integer', 'minimum': 1,
                              'description': '任务当前修订号，正整数'},
            'state': {'type': 'string', 'enum': ['done', 'dropped'],
                      'description': '目标终态：done（已完成）或 dropped（已取消）'},
        },
        'required': ['task_revision', 'state'],
        'additionalProperties': False,
    },
    'dispatch': {
        'type': 'object',
        'description': 'DispatchInput。',
        'properties': {
            'task_revision': {'type': 'integer', 'minimum': 1,
                              'description': '任务当前修订号，正整数（取自任务或创建回执的 revision）'},
            'role': {'type': 'string', 'pattern': _ROLE,
                     'description': '岗位名，须是 anpai_status 返回的 dispatch_roles 之一'},
            'override_reason': {'type': 'string', 'minLength': 1, 'pattern': '\\S', 'maxLength': 2048,
                                'description': '可选。覆盖分工表规则的原因，至少一个非空白字符。'},
            'effort_reason': {'type': 'string', 'minLength': 1, 'pattern': '\\S', 'maxLength': 2048,
                              'description': '可选。调整思考档位的原因，至少一个非空白字符。'},
        },
        'required': ['task_revision', 'role'],
        'additionalProperties': False,
    },
    'run': {
        'type': 'object',
        'description': 'RunInput。',
        'properties': {
            'task_id': {'type': 'string', 'minLength': 1, 'description': '任务 ID'},
            'executor': {'type': 'string', 'minLength': 1, 'description': '执行者的 bot_id'},
            'model': {'type': 'string', 'minLength': 1, 'description': '执行者的模型'},
            'effort': {'type': 'string', 'minLength': 1, 'description': '执行者的档位'},
            'session_id': {'type': 'string', 'minLength': 1, 'description': '执行者会话 ID'},
            'bot_version': {'type': 'integer', 'minimum': 1, 'description': '执行者 Bot 的版本号，正整数'},
            'task_revision': {'type': 'integer', 'minimum': 1, 'description': '任务当前修订号，正整数'},
            'override_reason': {'type': 'string', 'minLength': 1, 'pattern': '\\S',
                                'description': '可选。覆盖分工表规则的原因，至少一个非空白字符。'},
            'effort_reason': {'type': 'string', 'minLength': 1, 'pattern': '\\S',
                              'description': '可选。调整思考档位的原因，至少一个非空白字符。'},
        },
        'required': ['task_id', 'executor', 'model', 'effort', 'session_id', 'bot_version', 'task_revision'],
        'additionalProperties': False,
    },
}
# bool before int: bool is an int subclass and must report as its own kind.
_KINDS = (('boolean', bool), ('integer', int), ('string', str), ('array', list), ('object', dict),
          ('null', type(None)))
_NAMES = {'object': '对象', 'array': '数组', 'string': '字符串', 'integer': '整数',
          'boolean': '布尔值（true 或 false）', 'null': 'null'}
_HINTS = {'\\S': '至少含一个非空白字符', _ROLE: '以字母或数字开头，只含字母、数字、_ . -，最长 64 位'}


def input_schema(name):
    properties, required = {}, []
    if name != 'status':
        properties['input'] = INPUTS[name]
        required.append('input')
    if name in ('dispatch', 'task_close'):
        properties['task_id'] = {'type': 'string', 'minLength': 1, 'description': '任务 ID'}
        required.append('task_id')
    if name != 'status':
        properties['idempotency_key'] = {'type': 'string', 'description': '可选。重试时沿用同一个键。'}
    return {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}


def _types(schema):
    kind = schema.get('type', 'object')
    return kind if isinstance(kind, list) else [kind]


def _kind(value):
    for kind, python in _KINDS:
        if isinstance(value, python):
            return kind
    return type(value).__name__


def _expected(schema):
    text = ' 或 '.join(_NAMES[kind] for kind in _types(schema))
    if 'minimum' in schema:
        text = f'不小于 {schema["minimum"]} 的' + text
    if 'maxLength' in schema:
        text = f'{schema["maxLength"]} 个字符以内的' + text
    return text


def _problem(schema, value, path):
    """First reason `value` is outside `schema`: the field and its expected type, never the value."""
    kind = _kind(value)
    if kind not in _types(schema):
        return f'{path} 应为{_expected(schema)}，现在是{_NAMES.get(kind, kind)}。'
    if 'enum' in schema and not any(type(value) is type(option) and value == option for option in schema['enum']):
        choices = '、'.join(json.dumps(option, ensure_ascii=False) for option in schema['enum'])
        return f'{path} 取值无效，只能是以下之一：{choices}。'
    if isinstance(value, str):
        if len(value) < schema.get('minLength', 0):
            return f'{path} 不能是空字符串。' if schema.get('minLength') == 1 else f'{path} 太短。'
        if 'maxLength' in schema and len(value) > schema['maxLength']:
            return f'{path} 不能超过 {schema["maxLength"]} 个字符。'
        if 'pattern' in schema and not re.search(schema['pattern'], value):
            return f'{path} 格式不对：{_HINTS.get(schema["pattern"], "须匹配 " + schema["pattern"])}。'
    if kind == 'integer' and 'minimum' in schema and value < schema['minimum']:
        return f'{path} 不能小于 {schema["minimum"]}。'
    if kind == 'array':
        if len(value) < schema.get('minItems', 0):
            return f'{path} 至少要有 {schema["minItems"]} 项。'
        for index, item in enumerate(value):
            found = _problem(schema.get('items', {}), item, f'{path}[{index}]')
            if found:
                return found
    if kind == 'object':
        props = schema.get('properties', {})
        missing = [key for key in schema.get('required', []) if key not in value]
        if missing:
            return f'{path} 缺少必填字段：{"、".join(missing)}。'
        if schema.get('additionalProperties') is False and value.keys() - props.keys():
            return f'{path} 含未定义的字段，只允许：{"、".join(props) or "空对象"}。'
        for key, item in value.items():
            if key in props:
                found = _problem(props[key], item, f'{path}.{key}')
                if found:
                    return found
    return None


def call_tool(name, arguments, *, workspace_read=False):
    if (not isinstance(name, str) or name not in COMMANDS
            or (name in WORKSPACE_READ_TOOLS and not workspace_read)):
        raise CliError('FORBIDDEN', '此工具超出主管能力白名单。')
    schema = input_schema(name)
    if not isinstance(arguments, dict):
        raise CliError('INVALID_REQUEST',
                       f'anpai_{name} 的参数必须是对象，现在是{_NAMES.get(_kind(arguments), _kind(arguments))}。')
    # Same gate as before (required keys, no unknown keys, typed fields); now it names the field.
    problem = _problem(schema, arguments, 'anpai_' + name)
    if problem:
        raise CliError('INVALID_REQUEST', problem)
    values = dict(arguments)
    key = values.pop('idempotency_key', None)
    if key is not None and (not isinstance(key, str) or not key):
        raise CliError('INVALID_REQUEST', '幂等键必须是非空字符串。')
    host, port = base_endpoint(None)
    token = session_value(True)
    path = '/v1/runs' if name == 'run' else '/v1/supervisor/tools'
    body = values['input'] if name == 'run' else {'tool': name, **values}
    return exchange(host, port, 'POST', path, token, token, http_timeout(None, default='30'),
                    body, idempotency_key(key))


def reply(message, *, workspace_read=False):
    method = message.get('method')
    if 'id' not in message:  # Notifications have no reply.
        return None
    response = {'jsonrpc': '2.0', 'id': message['id']}
    if method == 'initialize':
        result = {'protocolVersion': '2024-11-05', 'serverInfo': {'name': 'anpai', 'version': '1'},
                  'capabilities': {'tools': {}}}
    elif method == 'ping':
        result = {}
    elif method == 'tools/list':
        result = {'tools': [{'name': name, 'description': description, 'inputSchema': input_schema(name)}
                            for name, description in COMMANDS.items()
                            if workspace_read or name not in WORKSPACE_READ_TOOLS]}
    elif method == 'tools/call':
        params = message.get('params')
        if not isinstance(params, dict):
            return {**response, 'error': {'code': -32602, 'message': 'Invalid tool parameters'}}
        try:
            status, body = call_tool(params.get('name'), params.get('arguments', {}), workspace_read=workspace_read)
        except CliError as exc:
            status, body = 400, {'error': {'code': exc.code, 'message': exc.message}}
        result = {'isError': not 200 <= status < 300,
                  'content': [{'type': 'text', 'text': json.dumps(body, ensure_ascii=False)}]}
    else:
        return {**response, 'error': {'code': -32601, 'message': 'Method not found'}}
    return {**response, 'result': result}


def serve(*, workspace_read=False):
    while line := sys.stdin.buffer.readline(MAX_MESSAGE + 1):
        if len(line) > MAX_MESSAGE:
            return
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(message, dict) and (response := reply(message, workspace_read=workspace_read)) is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    serve(workspace_read=sys.argv[1:] == [WORKSPACE_READ_ARG])
