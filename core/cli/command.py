"""主管会话里的 anpai。只经本机 HTTP 契约访问服务，不写库、不读账本。"""
import argparse
import http.client
import json
import math
import os
import secrets
import stat
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

ALLOWED_DECISION_FIELDS = {'context', 'options', 'recommend', 'action', 'action_approve_option'}
ENV_HELP = """
环境变量（令牌和会话不放进命令参数）：
  ANPAI_SESSION          服务注入的会话值。ask、wait 和写命令必须有。
                         命令把它放进请求头 X-Anpai-Session。
  ANPAI_SESSION_AUTH     服务给允许回调的会话设为 1，使用会话值认证。
  ANPAI_BASE_URL         本机服务，默认读数据目录 run/port，缺失时 http://127.0.0.1:18761。
                         只接受 http://127.0.0.1 或 http://localhost，主机必须等于服务监听地址。
  ANPAI_TOKEN_FILE       令牌文件路径。未设置时用 ANPAI_DATA_DIR/run/token、
                         ANPAI_RUNTIME_DIR/token 或默认数据目录的 run/token。
                         必须是当前用户的普通文件，权限正好 0600，不能是符号链接。
  ANPAI_DATA_DIR         数据目录。令牌在其中的 run/token。
  ANPAI_RUNTIME_DIR      运行目录。令牌在其中的 token。
  ANPAI_IDEMPOTENCY_KEY  写命令的幂等键，优先级低于 --idempotency-key。
  ANPAI_HTTP_TIMEOUT     单次 HTTP 超时秒数，默认 10，最大 120。失败不自动重试。

成功：退出码 0，标准输出是服务返回的 JSON。
失败：退出码非 0，标准输出是 {"error":{"code","message","request_id"}}，没有决定 id。
服务没给 id、连不上或拒绝时，不会编造 id，也不会自动再请求一次。
""".strip()
MAIN_HELP = """
主管会话调用的本机命令。只通过 HTTP 契约访问 127.0.0.1 上的安排服务：
使用服务签发的会话值或 0600 令牌认证，有会话时带 X-Anpai-Session。不写数据库，不读账本文件。
""".strip()
ASK_HELP = """
创建一条要你定。问题、选项、推荐对应契约 DecisionInput 的 context、options、recommend。

  anpai ask --context 问题 --option 甲 --option 乙 --recommend 甲 --idempotency-key 键

也可以不传这些参数，改为从标准输入读一个 DecisionInput JSON
（context、options、recommend，可选 action、action_approve_option）。
同键同内容重试返回原来的决定；同键换内容由服务报冲突。
省略幂等键时这一次生成新键。失败后不会自动换键再试。
""".strip()
WAIT_HELP = """
其他角色等待一条要你定出现人的答复。位置参数是 anpai ask 成功输出里的决定 id。

  anpai wait <决定id> --timeout 300

--timeout 单位是秒，默认 300。到点还没有答复，退出码非 0。
已答复时输出服务返回的决定 JSON。
超时、过期且没有答复、或请求失败时只输出 JSON 错误，不输出决定 id。

主管身份调用时（包括任何 --timeout），服务立即返回 FORBIDDEN，命令非零退出：
结束本轮，答复会作为新消息送来。不要在主管本轮轮询或在后台等待。
其他角色的旧用法不变。
""".strip()
STATUS_HELP = """
读取本机服务状态，对应 GET /v1/status。设置了 ANPAI_SESSION 时一并送上。
""".strip()


class CliError(Exception):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


class Parser(argparse.ArgumentParser):
    def error(self, message):
        emit(error_body('INVALID_REQUEST', message))
        raise SystemExit(2)


def error_body(code, message):
    return {'error': {'code': code, 'message': message, 'request_id': secrets.token_hex(16)}}


def emit(payload):
    sys.stdout.write(json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(',', ':')) + '\n')
    sys.stdout.flush()


def real_id(payload):
    value = payload.get('id') if isinstance(payload, dict) else None
    return isinstance(value, str) and bool(value) and '\r' not in value and '\n' not in value


def outcome(status, payload, require_id):
    """把 HTTP 结果收成成功对象或错误对象。失败结果里不保留 id。"""
    if isinstance(status, int) and 200 <= status < 300 and isinstance(payload, dict) and 'error' not in payload:
        if require_id and not real_id(payload):
            return error_body('INVALID_REQUEST', '服务成功响应里没有决定 id'), None
        return None, payload
    if isinstance(payload, dict):
        err = payload.get('error')
        if isinstance(err, dict) and isinstance(err.get('code'), str) and err.get('code') and isinstance(err.get('message'), str) and err.get('message'):
            request_id = err.get('request_id')
            if not isinstance(request_id, str) or not request_id or '\n' in request_id or '\r' in request_id:
                request_id = secrets.token_hex(16)
            return {'error': {'code': err['code'], 'message': err['message'], 'request_id': request_id}}, None
    return error_body('UNAVAILABLE', '服务请求失败'), None


def finish(status, payload, require_id):
    err, ok = outcome(status, payload, require_id)
    emit(err or ok)
    return 1 if err else 0


def classify_decision(found):
    """ready：可以交给调用方。expired：没有答复且已过期。pending：继续等。"""
    if not isinstance(found, dict) or (found.get('state') in ('answered', 'executed') and not real_id(found)):
        return 'bad'
    if found.get('answer') is not None or found.get('state') in ('answered', 'executed'):
        return 'ready' if real_id(found) else 'bad'
    if found.get('state') == 'expired':
        return 'expired'
    return 'pending'


def find_decision(fetch, decision_id):
    """按 after 排他游标翻页。fetch(after) 返回 (status, payload)。"""
    seen = set()
    after = None
    for _ in range(100):
        status, payload = fetch(after)
        err, _ok = outcome(status, payload, False)
        if err:
            return err, None
        items = payload.get('items') if isinstance(payload, dict) else None
        if not isinstance(items, list) or not isinstance(payload, dict) or 'next_after' not in payload:
            return error_body('INVALID_REQUEST', '决定列表格式不对'), None
        for item in items:
            if isinstance(item, dict) and item.get('id') == decision_id:
                return None, item
        nxt = payload.get('next_after')
        if nxt is None:
            return None, None
        if isinstance(nxt, bool) or not isinstance(nxt, int) or nxt in seen:
            return error_body('INVALID_REQUEST', '决定列表游标无效'), None
        seen.add(nxt)
        after = nxt
    return error_body('INVALID_REQUEST', '决定列表分页没有结束'), None


def validate_decision(body):
    if not isinstance(body, dict) or set(body) - ALLOWED_DECISION_FIELDS:
        raise CliError('INVALID_REQUEST', 'DecisionInput 只接受 context、options、recommend，以及可选的 action、action_approve_option')
    context, options, recommend = body.get('context'), body.get('options'), body.get('recommend')
    if not isinstance(context, str) or not context:
        raise CliError('INVALID_REQUEST', 'context 必须是非空字符串，表示要问的问题')
    if not isinstance(options, list) or not options or not all(isinstance(item, str) and item for item in options):
        raise CliError('INVALID_REQUEST', 'options 必须是至少一个非空字符串')
    if not isinstance(recommend, str) or recommend not in options:
        raise CliError('INVALID_REQUEST', 'recommend 必须是 options 里的一项')
    action = body.get('action')
    approve = body.get('action_approve_option')
    if 'action' in body and action is not None and not isinstance(action, dict):
        raise CliError('INVALID_REQUEST', 'action 必须是对象或 null')
    if action:
        if not isinstance(approve, str) or not approve:
            raise CliError('INVALID_REQUEST', '带 action 时 action_approve_option 必须是非空字符串')
    elif approve is not None:
        raise CliError('INVALID_REQUEST', '没有 action 时 action_approve_option 必须是 null')
    return body


def decision_from_args(args):
    flagged = args.context is not None or args.option is not None or args.recommend is not None
    if flagged:
        if args.context is None or not args.option or args.recommend is None:
            raise CliError('INVALID_REQUEST', 'ask 需要 --context、至少一个 --option 和 --recommend；也可以从标准输入读 DecisionInput JSON')
        body = {'context': args.context, 'options': list(args.option), 'recommend': args.recommend}
    else:
        if sys.stdin.isatty():
            raise CliError('INVALID_REQUEST', 'ask 需要 --context、--option、--recommend，或从标准输入读 DecisionInput JSON')
        try:
            raw = sys.stdin.read(1024 * 1024 + 1)
        except UnicodeError as exc:
            raise CliError('INVALID_REQUEST', '标准输入不是 UTF-8') from exc
        if len(raw.encode('utf-8')) > 1024 * 1024:
            raise CliError('INVALID_REQUEST', '标准输入超过 1MiB')
        try:
            body = json.loads(raw)
        except json.JSONDecodeError as exc:
            raise CliError('INVALID_REQUEST', '标准输入不是 JSON') from exc
    return validate_decision(body)


def default_data_dir(explicit=None):
    chosen = explicit or os.environ.get('ANPAI_DATA_DIR')
    if chosen:
        return Path(chosen)
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Application Support' / 'Anpai'
    return Path.home() / '.anpai'


def runtime_dir(explicit_data_dir=None):
    if explicit_data_dir or os.environ.get('ANPAI_DATA_DIR'):
        return default_data_dir(explicit_data_dir) / 'run'
    runtime = os.environ.get('ANPAI_RUNTIME_DIR')
    if runtime:
        return Path(runtime)
    return default_data_dir() / 'run'


def token_path(explicit, data_dir=None):
    chosen = explicit or os.environ.get('ANPAI_TOKEN_FILE')
    if chosen:
        return Path(chosen)
    return runtime_dir(data_dir) / 'token'


def load_token(path):
    flags = os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError as exc:
        raise CliError('UNAUTHENTICATED', '找不到令牌文件') from exc
    except OSError as exc:
        raise CliError('UNAUTHENTICATED', '令牌文件必须是当前用户的 0600 普通文件，不能是符号链接') from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o600 or info.st_uid != os.geteuid():
            raise CliError('UNAUTHENTICATED', '令牌文件必须是当前用户的 0600 普通文件，不能是符号链接')
        data = os.read(fd, 4097)
    finally:
        os.close(fd)
    if len(data) > 4096:
        raise CliError('UNAUTHENTICATED', '令牌文件内容无效')
    try:
        text = data.decode('ascii')
    except UnicodeError as exc:
        raise CliError('UNAUTHENTICATED', '令牌文件内容无效') from exc
    if text.endswith('\n'):
        text = text[:-1]
    if text.endswith('\r'):
        text = text[:-1]
    if not text or any(char.isspace() for char in text):
        raise CliError('UNAUTHENTICATED', '令牌文件内容无效')
    return text


def runtime_port(data_dir=None):
    path = runtime_dir(data_dir) / 'port'
    flags = (os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
             | getattr(os, 'O_NONBLOCK', 0))
    try:
        fd = os.open(path, flags)
    except OSError:
        return None
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid()
                or stat.S_IMODE(info.st_mode) != 0o600 or not 1 <= info.st_size <= 16):
            return None
        data = os.read(fd, 17)
    except OSError:
        return None
    finally:
        os.close(fd)
    try:
        text = data.decode('ascii')
    except UnicodeError:
        return None
    if text.endswith('\n'):
        text = text[:-1]
    if text.isascii() and text.isdigit() and len(text) <= 5:
        port = int(text)
        if 1 <= port <= 65535:
            return port
    return None


def base_endpoint(explicit):
    value = explicit or os.environ.get('ANPAI_BASE_URL')
    if not value:
        return '127.0.0.1', runtime_port() or 18761
    parts = urlsplit(value)
    try:
        port = parts.port
    except ValueError as exc:
        raise CliError('INVALID_REQUEST', 'ANPAI_BASE_URL 端口无效') from exc
    host = parts.hostname
    if (parts.scheme != 'http' or host not in ('127.0.0.1', 'localhost') or parts.username
            or parts.password or parts.query or parts.fragment or parts.path not in ('', '/')):
        raise CliError('INVALID_REQUEST', 'ANPAI_BASE_URL 只能是本机 http://127.0.0.1:端口 或 http://localhost:端口')
    return host, port or 80


def session_value(required):
    value = os.environ.get('ANPAI_SESSION', '')
    if any(char in value for char in '\r\n\x00'):
        raise CliError('INVALID_REQUEST', 'ANPAI_SESSION 含非法字符')
    if required and not value:
        raise CliError('INVALID_REQUEST', '这个命令需要环境变量 ANPAI_SESSION，命令会把它放进 X-Anpai-Session')
    return value


def idempotency_key(explicit):
    value = explicit or os.environ.get('ANPAI_IDEMPOTENCY_KEY') or secrets.token_hex(16)
    if not isinstance(value, str) or not value or any(char in value for char in '\r\n\x00'):
        raise CliError('INVALID_REQUEST', '幂等键不能为空或含换行')
    return value


def http_timeout(explicit, *, default='10'):
    raw = explicit if explicit is not None else os.environ.get('ANPAI_HTTP_TIMEOUT', default)
    try:
        value = float(raw)
    except (TypeError, ValueError) as exc:
        raise CliError('INVALID_REQUEST', 'HTTP 超时必须是数字') from exc
    if not math.isfinite(value) or value <= 0 or value > 120:
        raise CliError('INVALID_REQUEST', 'HTTP 超时必须大于 0 且不超过 120 秒')
    return value


def exchange(host, port, method, path, token, session, timeout, body=None, key=None, wait=None):
    headers = {'Authorization': 'Bearer ' + token, 'Accept': 'application/json'}
    if session:
        headers['X-Anpai-Session'] = session
    if wait is not None:
        headers['X-Anpai-Wait'] = wait
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')
        headers['Content-Type'] = 'application/json; charset=utf-8'
        headers['Idempotency-Key'] = key
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        try:
            conn.request(method, path, data, headers)
            response = conn.getresponse()
            raw = response.read(1024 * 1024 + 1)
            status = response.status
        except TimeoutError as exc:
            raise CliError('UNAVAILABLE', '本机服务响应超时') from exc
        except (OSError, http.client.HTTPException) as exc:
            raise CliError('UNAVAILABLE', '连不上本机服务') from exc
    finally:
        conn.close()
    if len(raw) > 1024 * 1024:
        raise CliError('UNAVAILABLE', '服务响应过大')
    try:
        payload = json.loads(raw.decode('utf-8'))
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise CliError('UNAVAILABLE', '服务返回的不是 JSON') from exc
    if not isinstance(payload, dict):
        raise CliError('UNAVAILABLE', '服务返回的不是 JSON 对象')
    return status, payload


def common_parser():
    parser = Parser(add_help=False)
    parser.add_argument('--base-url', default=None, help='覆盖 ANPAI_BASE_URL')
    parser.add_argument('--token-file', default=None, help='令牌文件路径，不是令牌本身')
    parser.add_argument('--http-timeout', default=None, type=float, help='单次 HTTP 超时秒数，覆盖 ANPAI_HTTP_TIMEOUT')
    return parser


def build_parser():
    parser = Parser(prog='anpai', parents=[common_parser()], description=MAIN_HELP, epilog=ENV_HELP,
                    formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest='command', required=True)
    ask = commands.add_parser('ask', parents=[common_parser()], help='创建要你定', description=ASK_HELP,
                              epilog=ENV_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    ask.add_argument('--context', default=None, help='问题正文，对应 DecisionInput.context')
    ask.add_argument('--option', action='append', default=None, help='选项，可重复，对应 DecisionInput.options')
    ask.add_argument('--recommend', default=None, help='推荐项，必须是某个 --option，对应 DecisionInput.recommend')
    ask.add_argument('--idempotency-key', default=None, help='写操作幂等键。同键同内容返回原决定，同键换内容由服务报冲突')
    wait = commands.add_parser('wait', parents=[common_parser()], help='等待要你定的答复', description=WAIT_HELP,
                               epilog=ENV_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    wait.add_argument('decision_id', help='决定 id，取 anpai ask 成功输出里的 id')
    wait.add_argument('--timeout', default=None, type=float, help='等待秒数，默认 300。超时退出码非 0，不输出决定 id')
    commands.add_parser('status', parents=[common_parser()], help='本机服务状态', description=STATUS_HELP,
                        epilog=ENV_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    memory = commands.add_parser('memory', parents=[common_parser()], help='读取可访问的共享记忆',
                                 epilog=ENV_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
    memory.add_argument('--json', action='store_true', help='输出 JSON（默认格式）')
    for name, help_text in (('task', '从标准输入建 Task'), ('run', '从标准输入派 Run'),
                            ('dispatch', '从标准输入派工，提交 role 时由服务选人'), ('review', '从标准输入提交 Review')):
        command = commands.add_parser(name, parents=[common_parser()], help=help_text,
                                      epilog=ENV_HELP, formatter_class=argparse.RawDescriptionHelpFormatter)
        command.add_argument('--idempotency-key', default=None, help='写操作幂等键；原样重试返回原结果')
        if name == 'task':
            command.add_argument('action', nargs='?', choices=['create'], help='可省略的 create')
        elif name in ('dispatch', 'review'):
            command.add_argument('task_id', help='Task id，会填入标准输入 JSON')
    return parser


def endpoint(args):
    host, port = base_endpoint(args.base_url)
    token = (session_value(True) if os.environ.get('ANPAI_SESSION_AUTH') == '1'
             else load_token(token_path(args.token_file)))
    return host, port, token, http_timeout(args.http_timeout)


def cmd_status(args):
    host, port, token, timeout = endpoint(args)
    status, payload = exchange(host, port, 'GET', '/v1/status', token, session_value(False), timeout)
    return finish(status, payload, False)


def cmd_memory(args):
    host, port, token, timeout = endpoint(args)
    session = session_value(False)
    after = None
    items = []
    while True:
        path = '/v1/memory?limit=100' if after is None else f'/v1/memory?limit=100&after={after}'
        status, payload = exchange(host, port, 'GET', path, token, session, timeout)
        err, page = outcome(status, payload, False)
        if err:
            emit(err)
            return 1
        if not isinstance(page.get('items'), list) or 'next_after' not in page:
            raise CliError('INVALID_REQUEST', '服务返回的记忆列表格式不对')
        items.extend(page['items'])
        cursor = page['next_after']
        if cursor is None:
            emit({'items': items, 'next_after': None})
            return 0
        if type(cursor) is not int or cursor <= (-1 if after is None else after):
            raise CliError('INVALID_REQUEST', '服务返回的记忆列表游标无效')
        after = cursor


def cmd_ask(args):
    body = decision_from_args(args)
    session = session_value(True)
    host, port, token, timeout = endpoint(args)
    status, payload = exchange(host, port, 'POST', '/v1/decisions', token, session, timeout,
                               body, idempotency_key(args.idempotency_key))
    return finish(status, payload, True)


def cmd_wait(args):
    decision_id = args.decision_id
    if not isinstance(decision_id, str) or not decision_id or '/' in decision_id or any(char.isspace() for char in decision_id):
        raise CliError('INVALID_REQUEST', '决定 id 必须是不含空白和斜杠的非空字符串')
    limit = 300 if args.timeout is None else args.timeout
    if isinstance(limit, bool) or not isinstance(limit, (int, float)) or limit < 0 or limit > 86400:
        raise CliError('INVALID_REQUEST', '--timeout 必须是 0 到 86400 秒')
    session = session_value(True)
    host, port, token, timeout = endpoint(args)
    deadline = time.monotonic() + limit

    def fetch(after):
        path = '/v1/decisions?limit=100' if after is None else '/v1/decisions?limit=100&after=%d' % after
        return exchange(host, port, 'GET', path, token, session, timeout, wait=decision_id)

    while True:
        err, found = find_decision(fetch, decision_id)
        if err:
            emit(err)
            return 1
        kind = classify_decision(found) if found else 'pending'
        if kind == 'bad':
            emit(error_body('INVALID_REQUEST', '服务返回的决定没有可用 id'))
            return 1
        if kind == 'ready':
            emit(found)
            return 0
        if kind == 'expired':
            emit(error_body('CONFLICT', '决定已过期，没有答复'))
            return 1
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            emit(error_body('TIMEOUT', '等待答复超时'))
            return 1
        time.sleep(min(0.2, remaining))


def stdin_object(name):
    if sys.stdin.isatty():
        raise CliError('INVALID_REQUEST', name + ' 需要从标准输入读 JSON 对象')
    try:
        raw = sys.stdin.read(1024 * 1024 + 1)
        if len(raw.encode('utf-8')) > 1024 * 1024:
            raise ValueError('too large')
        body = json.loads(raw)
    except (UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise CliError('INVALID_REQUEST', name + ' 标准输入必须是大小不超过 1MiB 的 JSON 对象') from exc
    if not isinstance(body, dict):
        raise CliError('INVALID_REQUEST', name + ' 标准输入必须是 JSON 对象')
    return body


def cmd_write(args):
    body = stdin_object(args.command)
    role_dispatch = args.command == 'dispatch' and 'role' in body
    if args.command in ('dispatch', 'review'):
        if body.setdefault('task_id', args.task_id) != args.task_id:
            raise CliError('INVALID_REQUEST', '位置参数和标准输入里的 task_id 不一致')
    paths = {'task': '/v1/tasks', 'run': '/v1/runs', 'dispatch': '/v1/runs', 'review': '/v1/reviews'}
    path = paths[args.command]
    if role_dispatch:
        task = body.pop('task_id')
        if not task or '/' in task or any(char.isspace() for char in task):
            raise CliError('INVALID_REQUEST', 'Task id 必须是不含空白和斜杠的非空字符串')
        path = '/v1/tasks/' + quote(task, safe='') + '/dispatch'
    session = session_value(True)
    host, port, token, timeout = endpoint(args)
    status, payload = exchange(host, port, 'POST', path, token, session, timeout,
                               body, idempotency_key(args.idempotency_key))
    if role_dispatch and status == 201:
        payload = payload.get('run')
    return finish(status, payload, True)


def run(argv=None):
    args = build_parser().parse_args(argv)
    if args.command == 'status':
        return cmd_status(args)
    if args.command == 'memory':
        return cmd_memory(args)
    if args.command == 'ask':
        return cmd_ask(args)
    if args.command == 'wait':
        return cmd_wait(args)
    if args.command in ('task', 'run', 'dispatch', 'review'):
        return cmd_write(args)
    raise CliError('INVALID_REQUEST', '未知命令')


def main(argv=None):
    try:
        return run(argv)
    except CliError as exc:
        emit(error_body(exc.code, exc.message))
        return 1
    except Exception:
        emit(error_body('UNAVAILABLE', '命令失败'))
        return 1
