"""Task and run HTTP handlers; all writes join the ledger's idempotency transaction."""
import uuid

from core.api import APIError
from core.store import StoreError

from .events import atomic, rows
from .registry import if_match, validate


def header(headers, name):
    if hasattr(headers, 'get_all'):
        values = headers.get_all(name, [])
    else:
        values = [v for k, v in headers.items() if k.lower() == name.lower()]
    if len(values) > 1:
        raise APIError(400, 'INVALID_REQUEST')
    return values[0] if values else None


def identity(backend, headers, *, write=False, review=False):
    token = header(headers, 'X-Anpai-Session')
    if token is None:
        if review:  # The window bearer is not a reviewer bot identity.
            raise APIError(403, 'FORBIDDEN')
        return {'principal': backend.local_principal, 'bot_id': None, 'session_id': None, 'role': 'window'}
    who = backend.authenticate_session(token) if token else None
    if not isinstance(who, dict) or who.get('role') not in ('owner', 'external') or not all(
            who.get(k) for k in ('principal', 'bot_id', 'session_id')):
        raise APIError(403, 'FORBIDDEN')
    session = backend.store.get_session(who['session_id'])
    if session['bot_id'] != who['bot_id'] or who['principal'] != 'session:' + session['id']:
        raise APIError(403, 'FORBIDDEN', '调用身份与已登记的会话不一致')
    if not write and session['state'] in ('ended', 'unknown'):
        raise APIError(409, 'CONFLICT')
    if write and who['role'] != 'owner':
        raise APIError(403, 'FORBIDDEN', '外部会话没有这项写入权限')
    return who


def active(backend, who):
    if who['session_id'] is not None and backend.store.get_session(
            who['session_id'])['state'] in ('ended', 'unknown'):
        raise APIError(409, 'CONFLICT')


def _owner_trusted(store, session_id):
    session = store.get_session(session_id)
    bot = store.get_bot(session['bot_id'])
    locked = store._session_bot_definition(session, bot)
    return locked.get('trust') == bot['definition'].get('trust') == 'owner'


def require_owner_trust(store, who):
    """Check trust while holding the same ledger transaction as the write or replay."""
    if who['session_id'] is not None and not _owner_trusted(store, who['session_id']):
        raise APIError(403, 'FORBIDDEN')


def read_identity(backend, headers):
    """Resolve effective trust in the transaction that reads task resources."""
    who = identity(backend, headers)
    if who['role'] == 'owner' and not _owner_trusted(backend.store, who['session_id']):
        return {**who, 'role': 'external'}
    return who


def once(backend, who, operation, path, headers, request, callback):
    key = header(headers, 'Idempotency-Key')
    if not isinstance(key, str) or not key:
        raise APIError(400, 'INVALID_REQUEST')
    return backend.store.execute_idempotent(who['principal'], operation, path, key, request, callback)


def authorized(store, task, who):
    if who['role'] != 'external':
        return
    if task['owner_bot'] == who['bot_id'] or rows(
            store, 'SELECT 1 FROM runs WHERE task_id=? AND session_id=? AND executor=? LIMIT 1',
            task['id'], who['session_id'], who['bot_id']):
        return
    raise APIError(403, 'FORBIDDEN')


def pagination(query, who):
    try:
        after, limit = (int(query.get(k, default)) for k, default in (('after', 0), ('limit', 50)))
    except (TypeError, ValueError):
        raise APIError(400, 'INVALID_REQUEST') from None
    bot = query.get('bot')
    if after < 0 or not 1 <= limit <= 100 or (bot is not None and (not isinstance(bot, str) or not bot)):
        raise APIError(400, 'INVALID_REQUEST')
    if who['role'] == 'external' and bot not in (None, who['bot_id']):
        raise APIError(403, 'FORBIDDEN')
    return after, limit, bot


def create(backend, params, query, body, headers):
    validate('TaskInput', body)
    who = identity(backend, headers, write=True)

    def commit():
        active(backend, who)
        try:
            backend.store.get_bot(body['owner_bot'])
        except StoreError as exc:
            # Name the field without echoing the value: a name or alias was sent where a bot_id belongs.
            if exc.code == 'NOT_FOUND':
                raise APIError(404, 'NOT_FOUND', '未找到对应的 owner_bot，请传入有效的 bot_id（32 位十六进制，不是名字）。') from None
            raise
        return 201, backend.store.create_task(uuid.uuid4().hex, body, who['principal'])

    return once(backend, who, 'POST', '/v1/tasks', headers, body, commit)


def patch(backend, params, query, body, headers):
    validate('TaskPatch', body)
    who, revision = identity(backend, headers, write=True), if_match(headers)
    task_id = params['id']
    rerouted = []

    def commit():
        active(backend, who)
        task = backend.store.update_task(task_id, body, revision, principal=who['principal'])
        if task['state'] in ('done', 'dropped'):
            rerouted.extend(backend.m3.bindings.reconcile(task_id=task_id))
        return 200, task

    result = once(backend, who, 'PATCH', '/v1/tasks/' + task_id, headers,
                  {'body': body, 'if_match': revision}, commit)
    for event_id in rerouted:
        backend.m3.schedule(event_id)
    return result


def index(backend, params, query, body, headers):
    with atomic(backend.store):
        who = read_identity(backend, headers)
        after, limit, bot = pagination(query, who)
        where, args = '', [after]
        if bot:
            where += ' AND t.owner_bot=?'
            args.append(bot)
        if who['role'] == 'external':
            where += (' AND (t.owner_bot=? OR EXISTS(SELECT 1 FROM runs r WHERE r.task_id=t.id'
                      ' AND r.executor=? AND r.session_id=?))')
            args.extend([who['bot_id'], who['bot_id'], who['session_id']])
        found = rows(backend.store, 'SELECT t.rowid AS n,t.id FROM tasks t WHERE t.rowid>?' + where +
                     ' ORDER BY t.rowid LIMIT ?', *args, limit + 1)
        items = [backend.store.get_task(row['id']) for row in found[:limit]]
    return 200, {'items': items, 'next_after': found[limit - 1]['n'] if len(found) > limit else None}


def create_run(backend, params, query, body, headers):
    from .dispatching import create
    return create(backend, params, query, body, headers)


def read(backend, params, query, body, headers):
    with atomic(backend.store):
        who = read_identity(backend, headers)
        task = backend.store.get_task(params['id'])
        authorized(backend.store, task, who)
    return 200, task


def read_run(backend, params, query, body, headers):
    with atomic(backend.store):
        who = read_identity(backend, headers)
        run = backend.store.get_run(params['id'])
        authorized(backend.store, backend.store.get_task(run['task_id']), who)
    return 200, run


def history(backend, params, query, headers, table, bot_column, loader):
    with atomic(backend.store):
        who = read_identity(backend, headers)
        after, limit, bot = pagination(query, who)
        authorized(backend.store, backend.store.get_task(params['id']), who)
        extra = ' AND ' + bot_column + '=?' if bot else ''
        args = [params['id'], after] + ([bot] if bot else []) + [limit + 1]
        found = rows(backend.store, 'SELECT rowid AS n,id FROM ' + table +
                     ' WHERE task_id=? AND rowid>?' + extra + ' ORDER BY rowid LIMIT ?', *args)
        items = [loader(row['id']) for row in found[:limit]]
    return 200, {'items': items, 'next_after': found[limit - 1]['n'] if len(found) > limit else None}


def run_history(backend, params, query, body, headers):
    return history(backend, params, query, headers, 'runs', 'executor', backend.store.get_run)


def projection(backend, params, query, body, headers):
    with atomic(backend.store):
        who = read_identity(backend, headers)
        authorized(backend.store, backend.store.get_task(params['id']), who)
        result = backend.store.get_task_projection(params['id'])
    return 200, result


OPERATIONS = {'post_tasks': create, 'get_tasks': index, 'get_tasks_id': read,
              'patch_tasks_id': patch, 'post_runs': create_run, 'get_runs_id': read_run,
              'get_v1_tasks_id_runs': run_history, 'get_task_projection': projection}
SNAPSHOT = {'tasks': lambda store: [store.get_task(row['id'])
                                    for row in rows(store, 'SELECT id FROM tasks ORDER BY rowid')]}
