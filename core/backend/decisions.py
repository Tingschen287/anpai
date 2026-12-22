"""Decision handlers. The HTTP server authenticates bearer before dispatch.

ctx is the registry.Backend: store, local_principal, authenticate_session(token),
proof_authority and record_decision_gate(store, decision, kind); decision_ttl and closing
drive expiry."""
import secrets
from datetime import datetime, timedelta, timezone
from functools import wraps

from core.api import APIError
from core.identity import ProofError
from core.store import StoreError

from .events import atomic, rows
from .m5_routes import answer_handler
from .redact import decision_history, redact
from .registry import STATUS
from .tasks import active, require_owner_trust


_INTERNAL = '@anpai-decisions'
_FOREVER = '9999-12-31T23:59:59Z'


def _error(code, message=None):
    if code == 'NOT_IMPLEMENTED':
        return APIError(501, code)
    code = code if code in STATUS else 'CONFLICT'  # same fallback as Backend.handle
    return APIError(STATUS[code], code, message)


def _handler(function):
    @wraps(function)
    def call(*args, **kwargs):
        try:
            return function(*args, **kwargs)
        except ProofError as exc:
            raise _error('HUMAN_PROOF_REQUIRED' if exc.code == 'FORBIDDEN' else exc.code) from None
        except StoreError as exc:
            raise _error(exc.code) from None
    return call


def _header(headers, name):
    if hasattr(headers, 'get_all'):
        values = headers.get_all(name, [])
        if len(values) > 1:
            raise _error('INVALID_REQUEST')
        return values[0] if values else None
    return next((value for key, value in headers.items() if key.lower() == name.lower()), None)


def _caller(ctx, headers):
    token = _header(headers, 'X-Anpai-Session')
    if token is None:
        if not getattr(ctx, 'local_principal', None):
            raise _error('FORBIDDEN')
        return {'principal': ctx.local_principal, 'session_id': None, 'bot_id': None}
    resolver = getattr(ctx, 'authenticate_session', None)
    identity = resolver(token) if resolver and token else None
    if not isinstance(identity, dict) or identity.get('role') != 'owner' or not all(identity.get(k) for k in ('principal', 'session_id', 'bot_id')):
        raise _error('FORBIDDEN')
    session = ctx.store.get_session(identity['session_id'])
    if session['bot_id'] != identity['bot_id']:
        raise _error('FORBIDDEN')
    if session['state'] in ('ended', 'unknown'):
        raise _error('CONFLICT')
    return identity


def _reject_supervisor_wait(ctx, caller, headers):
    if _header(headers, 'X-Anpai-Wait') is None or not caller.get('session_id'):
        return
    bot = ctx.store.get_bot(caller['bot_id'])
    if bot['definition'].get('type') in ('supervisor', 'lead'):
        raise APIError(403, 'FORBIDDEN', '结束本轮，答复会作为新消息送来')


def _internal(ctx, kind, key, request, operation):
    return ctx.store.execute_idempotent(_INTERNAL, 'INTERNAL', '/decisions/' + kind,
                                        key, request, operation, expires_at=_FOREVER)


class _Missing(Exception):
    pass


def _read_internal(ctx, kind, key):
    def absent():
        raise _Missing()
    try:
        return _internal(ctx, kind, key, {}, absent)[1]
    except _Missing:
        return None


def _decision_problem(body):
    """Name the first invalid field of a Decision; never echo a submitted value or key."""
    if not isinstance(body, dict):
        return '请求体必须是 JSON 对象。'
    if body.keys() - {'context', 'options', 'recommend', 'action', 'action_approve_option'}:
        return '含未定义的字段，只允许：context、options、recommend、action、action_approve_option。'
    missing = {'context', 'options', 'recommend'} - body.keys()
    if missing:
        return '缺少必填字段：' + '、'.join(sorted(missing)) + '。'
    options = body['options']
    if not isinstance(body['context'], str) or not body['context']:
        return 'context 应为非空字符串。'
    if not isinstance(options, list) or not options:
        return 'options 应为至少一项的数组。'
    if any(not isinstance(value, str) or not value for value in options):
        return 'options 的每一项应为非空字符串。'
    if not isinstance(body['recommend'], str) or body['recommend'] not in options:
        return 'recommend 应为非空字符串，且必须是 options 中的一项。'
    action, approve = body.get('action'), body.get('action_approve_option')
    if action is None:
        if approve is not None:
            return '没有 action 时 action_approve_option 必须为 null。'
    else:
        if not isinstance(action, dict) or set(action) != {'target', 'action', 'arguments'}:
            return 'action 应为只含 target、action、arguments 三个字段的对象。'
        target = action['target']
        if not isinstance(target, dict) or not (
                target == {'kind': 'core'} or (set(target) == {'kind', 'plugin_id'} and target['kind'] == 'plugin'
                                               and isinstance(target['plugin_id'], str) and target['plugin_id'])):
            return 'action.target 应为 {"kind":"core"} 或 {"kind":"plugin","plugin_id":…}。'
        if not isinstance(action['action'], str) or not action['action']:
            return 'action.action 应为非空字符串。'
        if not isinstance(action['arguments'], dict) or approve not in options:
            return 'action.arguments 应为对象；带 action 时 action_approve_option 必须是 options 中的一项。'
    return None


def _input(body):
    problem = _decision_problem(body)
    if problem:
        raise _error('INVALID_REQUEST', problem)


def _redaction_values(ctx):
    provide = getattr(ctx, 'redaction_values', None)
    if provide is None:
        provide = getattr(getattr(ctx, 'identities', None), 'redaction_values', tuple)
    return provide()


def create_decision(ctx, context, options, recommend, *, action=None, action_approve_option=None,
                    caller=None, project=None):
    """`project` is the default project of a workspace-level Decision, which has no action to carry one."""
    origin = {'principal': ctx.local_principal, 'session_id': None, 'bot_id': None}
    if caller is not None:
        origin.update({key: caller[key] for key in origin if key in caller})
    with atomic(ctx.store):
        decision_id = 'd-' + secrets.token_hex(16)
        decision = ctx.store.create_decision(decision_id, context, options, recommend,
                                             action=action, action_approve_option=action_approve_option)
        if project is not None:
            ctx.store.m5.assign_decision_project(decision_id, project)
        _internal(ctx, 'origin', decision_id, {}, lambda: (201, origin))
        if getattr(ctx, 'inbox', None):
            ctx.inbox.ledger.link_origin('decision_answer', decision_id, origin['session_id'])
        ctx.store.append_stream_event('decision.created', decision)
        return decision


@_handler
def post_decisions(ctx, path_params, query, body, headers):
    caller = _caller(ctx, headers)
    _input(body)
    key = _header(headers, 'Idempotency-Key')
    if not isinstance(key, str) or not key:
        raise _error('INVALID_REQUEST')

    created = []

    def create():
        try:
            safe = redact(body, secrets=_redaction_values(ctx), preserve_keys=True)
        except ValueError:
            raise _error('INVALID_REQUEST') from None
        protected = ('options', 'recommend', 'action_approve_option')
        action = body.get('action')
        if (any(safe.get(key) != body.get(key) for key in protected)
                or (action is not None and any(safe['action'][key] != action[key]
                                               for key in ('target', 'action')))):
            raise _error('INVALID_REQUEST')
        decision = create_decision(ctx, safe['context'], safe['options'], safe['recommend'],
                                   action=safe.get('action'), action_approve_option=safe.get('action_approve_option'),
                                   caller=caller)
        created.append(decision['id'])
        return 201, decision

    with atomic(ctx.store):
        active(ctx, caller)
        require_owner_trust(ctx.store, caller)
        result = ctx.store.execute_idempotent(caller['principal'], 'POST', '/v1/decisions', key, body, create)
    probe = getattr(ctx, 'probe', None)
    if created and probe is not None:  # test mode only (core.testing)
        probe.reached('decision_saved')
    return result[0], decision_history(result[1], _redaction_values(ctx))


def _param(query, name, default):
    value = query.get(name, default)
    if isinstance(value, list):
        if len(value) != 1:
            raise _error('INVALID_REQUEST')
        value = value[0]
    return value


@_handler
def get_decisions(ctx, path_params, query, body, headers):
    caller = _caller(ctx, headers)
    _reject_supervisor_wait(ctx, caller, headers)
    try:
        limit, after = int(_param(query, 'limit', 50)), int(_param(query, 'after', 0))
    except (ValueError, TypeError):
        raise _error('INVALID_REQUEST') from None
    bot = _param(query, 'bot', None)
    if not 1 <= limit <= 100 or after < 0 or (bot is not None and (not isinstance(bot, str) or not bot)):
        raise _error('INVALID_REQUEST')
    if caller['session_id'] and bot not in (None, caller['bot_id']):
        raise _error('FORBIDDEN')
    bot = caller['bot_id'] or bot
    decisions = ctx.store.list_decisions()
    selected = []
    for index, item in enumerate(decisions, 1):
        if index <= after:
            continue
        if bot:
            origin = _read_internal(ctx, 'origin', item['id'])
            if not origin or origin['bot_id'] != bot or (caller['session_id'] and origin['session_id'] != caller['session_id']):
                continue
        selected.append((index, item))
        if len(selected) > limit:
            break
    secrets = _redaction_values(ctx)
    return 200, {'items': [decision_history(item, secrets) for _, item in selected[:limit]],
                 'next_after': selected[limit - 1][0] if len(selected) > limit else None}


@_handler
def post_decisions_id_answer(ctx, path_params, query, body, headers):
    if _header(headers, 'X-Anpai-Session') is not None or _header(headers, 'Origin') is not None:
        raise _error('HUMAN_PROOF_REQUIRED')
    caller = _caller(ctx, headers)
    if not isinstance(body, dict) or set(body) != {'answer', 'proof'} or any(not isinstance(body[k], str) or not body[k] for k in body):
        raise _error('INVALID_REQUEST')
    key, decision_id = _header(headers, 'Idempotency-Key'), path_params.get('id')
    if not isinstance(key, str) or not key or not isinstance(decision_id, str) or not decision_id:
        raise _error('INVALID_REQUEST')
    authority = getattr(ctx, 'proof_authority', None)
    if authority is None or caller['principal'] != authority.principal:
        raise _error('HUMAN_PROOF_REQUIRED')

    def answer():
        decision = ctx.store.get_decision(decision_id)
        if decision['state'] == 'expired':  # the window signed in time; the service moved on
            raise _error('CONFLICT', '决定已过期')
        if decision['state'] != 'open':
            raise _error('CONFLICT')
        if body['answer'] not in decision['options']:
            raise _error('INVALID_REQUEST')

        def apply():
            action = decision['action']
            domain = answer_handler(action) if action is not None else None
            updated = ctx.store.answer_decision(decision_id, body['answer'], authority.principal, 'mac_signed')
            if action is not None:
                hook = getattr(ctx, 'record_decision_gate', None)
                if not hook:
                    raise _error('NOT_IMPLEMENTED')
                kind = 'approval' if body['answer'] == decision['action_approve_option'] else 'denial'
                checked = hook(ctx.store, updated, kind)
                if domain is not None:
                    if kind == 'approval' and (checked is None or checked['outcome'] != 'allow'):
                        raise _error('FORBIDDEN')
                    domain(ctx, updated, kind, checked)
            origin = _read_internal(ctx, 'origin', decision_id)
            if origin and origin['session_id']:
                delivery = {'decision_id': decision_id, 'session_id': origin['session_id'], 'answer': body['answer']}
                _internal(ctx, 'delivery', decision_id, {}, lambda: (201, delivery))
                if getattr(ctx, 'inbox', None):
                    ledger = ctx.inbox.ledger
                    target = ledger.origin('decision_answer', decision_id)
                    if not target:  # Decisions created before the inbox still have their original session.
                        target = ledger.locate(origin['session_id'], capture_turn=False)
                    ledger.enqueue('decision_answer', decision_id, target)
            ctx.store.append_stream_event('decision.answered', updated)
            from .gate import notify_decision_events
            notify_decision_events(ctx.store, decision_id)
            return 201, updated

        return authority.consume(body['proof'], caller['principal'], decision_id, body['answer'], apply)

    result = ctx.store.execute_idempotent(caller['principal'], 'POST', '/v1/decisions/' + decision_id + '/answer', key, body, answer)
    if getattr(ctx, 'inbox', None):
        ctx.inbox.ready.set()
    return result[0], decision_history(result[1], _redaction_values(ctx))


@_handler
def expire_decision(ctx, decision_id):
    def expire():
        before = ctx.store.get_decision(decision_id)['state']
        result = ctx.store.expire_decision(decision_id)
        if before in ('open', 'answered'):  # the record keeps the answer as audit
            ctx.store.append_stream_event('decision.expired', result)
        from .gate import notify_decision_events
        notify_decision_events(ctx.store, decision_id)
        return 200, result
    return _internal(ctx, 'expire', decision_id, {}, expire)[1]


def expire_due(ctx, ttl, now=None):
    """Expire open or answered decisions created more than ttl seconds ago. An answer stays
    as audit; expiry never revokes or replays it."""
    cutoff = (now or datetime.now(timezone.utc)) - timedelta(seconds=ttl)
    # Older M3 decisions did not register an origin, but their creation
    # transactions left a dated decision or action receipt.
    due = rows(ctx.store, """
        SELECT d.id, MIN(receipt.created_at) AS created_at
        FROM decisions d JOIN (
            SELECT key AS decision_id, created_at FROM idempotency
              WHERE principal=? AND method='INTERNAL' AND path='/decisions/origin'
            UNION ALL
            SELECT json_extract(response, '$.decision_id'), created_at FROM idempotency
              WHERE principal='@anpai-intake' AND method='INTERNAL' AND path='/intake/escalate'
            UNION ALL
            SELECT json_extract(response, '$.id'), created_at FROM idempotency
              WHERE principal='@anpai-external' AND method='INTERNAL' AND path='/event/draft-decision'
            UNION ALL
            SELECT decision_id, created_at FROM action_invocations WHERE decision_id IS NOT NULL
        ) receipt ON receipt.decision_id=d.id
        WHERE d.state IN ('open','answered') GROUP BY d.id ORDER BY d.rowid
    """, _INTERNAL)
    return [expire_decision(ctx, row['id']) for row in due
            if datetime.fromisoformat(row['created_at'].replace('Z', '+00:00')) <= cutoff]


def startup(backend):
    """Expiry runs in the service, at most every 30 s, until backend.close()."""
    ttl = backend.decision_ttl
    if not ttl:
        return

    def sweep():
        while not backend.closing.wait(min(ttl / 2, 30)):
            try:
                expire_due(backend, ttl)
            except Exception:  # noqa: BLE001 - a failed sweep is retried next cycle
                pass
    backend.spawn(sweep, name='decision-expiry')


def delivery_for_session(ctx, decision_id, session_id):
    """Connector-facing lookup; no external side effects occur in the transaction."""
    delivery = _read_internal(ctx, 'delivery', decision_id)
    return delivery if delivery and delivery['session_id'] == session_id else None


OPERATIONS = {'get_decisions': get_decisions, 'post_decisions': post_decisions,
              'post_decisions_id_answer': post_decisions_id_answer}
