"""Stdio MCP adapter for the five supported anpai commands. No shell or generic HTTP access."""
import json
from pathlib import Path
import sys

if __name__ == '__main__':
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from core.cli.command import CliError, base_endpoint, exchange, idempotency_key, session_value

COMMANDS = {
    'status': 'anpai status. Query the ledger once this turn.',
    'ask': ('anpai ask. Submit context, options and recommend in input, then end the turn. '
            'The answer arrives in a new turn.'),
    'task': 'anpai task. Create a task with title, owner_bot and change in input.',
    'dispatch': ('anpai dispatch. Select a worker for the given task_id. '
                 'Pass task_revision and role in input.'),
    'run': ('anpai run. Legacy dispatch. Pass task_id, executor, model, effort, session_id, '
            'bot_version and task_revision in input.'),
}
MAX_MESSAGE = 1024 * 1024


def input_schema(name):
    properties = {}
    if name != 'status':
        properties['input'] = {'type': 'object'}
    if name == 'dispatch':
        properties['task_id'] = {'type': 'string'}
    required = list(properties)
    if name != 'status':
        properties['idempotency_key'] = {'type': 'string', 'description': 'Reuse the same key on a retry.'}
    return {'type': 'object', 'properties': properties, 'required': required, 'additionalProperties': False}


def call_tool(name, arguments):
    if not isinstance(name, str) or name not in COMMANDS:
        raise CliError('FORBIDDEN', '此工具超出主管能力白名单。')
    schema = input_schema(name)
    if (not isinstance(arguments, dict) or not set(schema['required']) <= arguments.keys()
            or arguments.keys() - schema['properties'].keys()):
        raise CliError('INVALID_REQUEST', '工具参数不符合约定。')
    values = dict(arguments)
    key = values.pop('idempotency_key', None)
    if key is not None and (not isinstance(key, str) or not key):
        raise CliError('INVALID_REQUEST', '幂等键必须是非空字符串。')
    if name != 'status' and not isinstance(arguments['input'], dict):
        raise CliError('INVALID_REQUEST', 'input 必须是对象。')
    host, port = base_endpoint(None)
    token = session_value(True)
    path = '/v1/runs' if name == 'run' else '/v1/supervisor/tools'
    body = values['input'] if name == 'run' else {'tool': name, **values}
    return exchange(host, port, 'POST', path, token, token, 10, body, idempotency_key(key))


def reply(message):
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
                            for name, description in COMMANDS.items()]}
    elif method == 'tools/call':
        params = message.get('params')
        if not isinstance(params, dict):
            return {**response, 'error': {'code': -32602, 'message': 'Invalid tool parameters'}}
        try:
            status, body = call_tool(params.get('name'), params.get('arguments', {}))
        except CliError as exc:
            status, body = 400, {'error': {'code': exc.code, 'message': exc.message}}
        result = {'isError': not 200 <= status < 300,
                  'content': [{'type': 'text', 'text': json.dumps(body, ensure_ascii=False)}]}
    else:
        return {**response, 'error': {'code': -32601, 'message': 'Method not found'}}
    return {**response, 'result': result}


def serve():
    while line := sys.stdin.buffer.readline(MAX_MESSAGE + 1):
        if len(line) > MAX_MESSAGE:
            return
        try:
            message = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(message, dict) and (response := reply(message)) is not None:
            print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    serve()
