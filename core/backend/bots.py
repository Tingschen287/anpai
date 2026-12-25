"""Bots: POST creates version 1; PUT with If-Match adds a version, history is never rewritten.
A successful write publishes the whole Bot as bot.created / bot.updated in the same transaction."""
import uuid

from core.api import APIError
from core.connectors.mcp_catalog import is_valid_mcp_name

from .briefs import pin_if_readable, valid_path

from .events import rows
from .registry import caller, if_match, listing, validate
from .sessions import require_executor


def view(row):
    return {**row['definition'], 'id': row['id'], 'version': row['version']}


def load(store, bot_id):
    return view(store.get_bot(bot_id))


def _validate_mcp_policy(body):
    allowed_mcps = body.get('allowed_mcps') or []
    allow_slash = body.get('allow_slash_commands') is True
    if 'anpai' in allowed_mcps:
        raise APIError(400, 'INVALID_REQUEST', 'anpai 为系统保留 MCP 名称')
    for name in allowed_mcps:
        if not is_valid_mcp_name(name):
            raise APIError(400, 'INVALID_REQUEST', 'allowed_mcps 包含非法 MCP 名称')
    if body.get('trust') != 'owner' and (bool(allowed_mcps) or allow_slash):
        raise APIError(400, 'INVALID_REQUEST', '仅本机 owner 角色可开启本机 MCP 白名单或斜杠指令')


def create(backend, params, query, body, headers):
    validate('BotInput', body)
    caller(headers)
    _validate_mcp_policy(body)
    if not all(valid_path(body[key]) for key in ('studio', 'brief')):
        raise APIError(400, 'INVALID_REQUEST', '工作目录和岗位说明须使用工作区内的相对路径。')

    def run():
        for executor in body['executors']:
            require_executor(backend, executor)
        bot = backend.store.create_bot(uuid.uuid4().hex, body['name'], body)
        pin_if_readable(backend, bot)
        bot = view(bot)
        backend.store.append_stream_event('bot.created', bot)
        return 201, bot

    return backend.once('post_bots', params, headers, body, run)[:2]


def replace(backend, params, query, body, headers):
    validate('BotInput', body)
    caller(headers)
    _validate_mcp_policy(body)
    if not all(valid_path(body[key]) for key in ('studio', 'brief')):
        raise APIError(400, 'INVALID_REQUEST', '工作目录和岗位说明须使用工作区内的相对路径。')
    version = if_match(headers)

    def run():
        for executor in body['executors']:
            require_executor(backend, executor)
        bot = backend.store.update_bot(params['id'], body, version, name=body['name'])
        pin_if_readable(backend, bot)
        bot = view(bot)
        backend.store.append_stream_event('bot.updated', bot)
        return 200, bot

    return backend.once('put_bots_id', params, headers, {'body': body, 'if_match': version}, run)[:2]


def read(backend, params, query, body, headers):
    caller(headers)
    return 200, load(backend.store, params['id'])


def index(backend, params, query, body, headers):
    caller(headers)
    return listing(backend.store, 'bots', query, load)


OPERATIONS = {'post_bots': create, 'put_bots_id': replace, 'get_bots_id': read, 'get_bots': index}
SNAPSHOT = {'bots': lambda store: [load(store, row['id'])
                                   for row in rows(store, 'SELECT id FROM bots ORDER BY rowid')]}
