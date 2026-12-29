"""Operation registry, dispatch and helpers shared by the backend's domain modules."""
import importlib
import json
import logging
import pkgutil
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from unicodedata import category

from core.api.events import APIError
from core.api.service import SPEC, operation_paths
from core.connectors.supervisor import WORKSPACE_READ_ENV, WORKSPACE_READ_TOOLS
from core.identity import ProofError, SessionIdentities
from core.gate.supervisor import SupervisorGate, SupervisorRoleChanged
from core.store import StoreError
from core.store.dispatch import DispatchLedger
from core.store.owner_reviews import OwnerReviewLedger
from core.store.run_resolution import RunResolutionLedger
from core.store.run_stop import RunStopLedger

from . import gate
from .events import StoreEvents, atomic, rows
from .redact import redact

API = json.loads(Path(SPEC).read_text(encoding='utf-8'))
SCHEMAS = API['components']['schemas']
ROUTES = {op['operationId']: (method.upper(), path)
          for path, methods in operation_paths(API).items()
          for method, op in methods.items()}
STATUS = {'INVALID_REQUEST': 400, 'UNSUPPORTED_VERSION': 400, 'FORBIDDEN': 403,
          'HUMAN_PROOF_REQUIRED': 403, 'NOT_FOUND': 404, 'CONFLICT': 409,
          'IDEMPOTENCY_CONFLICT': 409, 'GRAPH_OWNED': 409, 'TURN_STOP_UNCONFIRMED': 409,
          'CURSOR_EXPIRED': 410, 'REVIEW_REQUIRED': 422, 'RATE_LIMITED': 429}
HUMAN_ONLY = ('post_decisions_id_answer', 'post_session_resume', 'post_inbox_resume', 'post_run_interrupt',
              'get_run_resolution', 'post_run_resolution', 'post_task_owner_review')
# The loopback bearer holder (window). The bearer alone never proves a human: answers and
# resumes also need a signed proof bound to this principal, the registered owner.
LOCAL = 'local'
_TIMESTAMP = re.compile(r'^(\d{4}-\d{2}-\d{2})[Tt ](\d{2}:\d{2}:\d{2})(?:[.,](\d+))?(Z|[+-]\d{2}:\d{2})$')
TYPES = {'object': dict, 'array': list, 'string': str, 'integer': int, 'number': (int, float),
         'boolean': bool, 'null': type(None)}


def discover():
    """Import every public module of this package except the skeleton itself."""
    package = importlib.import_module(__package__)
    for info in sorted(pkgutil.iter_modules(package.__path__), key=lambda item: item.name):
        if not info.name.startswith('_') and info.name not in ('registry', 'events', 'gate'):
            yield importlib.import_module(f'{__package__}.{info.name}')


def _unexpired(value, now):
    """Compare all fractional digits; malformed or ambiguous timestamps retain access."""
    try:
        match = _TIMESTAMP.fullmatch(value)
        if not match:
            return True
        date, clock, fraction, zone = match.groups()
        instant = datetime.fromisoformat(date + 'T' + clock + zone.replace('Z', '+00:00'))
        instant = instant.astimezone(timezone.utc)
        current = now.astimezone(timezone.utc).replace(microsecond=0)
        if instant != current:
            return instant > current
        digits = fraction or ''
        width = max(len(digits), 6)
        return digits.ljust(width, '0') > f'{now.microsecond:06d}'.ljust(width, '0')
    except (AttributeError, TypeError, ValueError, OverflowError):
        return True


class Backend:
    """Business backend injected into core.api.LocalService.

    Each domain module in core/backend exports OPERATIONS = {operationId: handler}, where
    handler(backend, path_params, query, body, headers) returns (status, JSON) and raises
    APIError/StoreError. Optional exports: SNAPSHOT = {kind: loader(store) -> list} for
    /v1/snapshot, and startup(backend), run by start() once the service holds its lock.
    connectors maps an executor cli to a sessions.Connector. proofs is the ProofAuthority:
    consume(...) for answers and consume_resume(proof, principal, session_id, lease_id,
    generation) -> owner id for resume, both inside the ledger transaction; without it
    human-only operations stay closed. identities issues ANPAI_SESSION per started session;
    callback holds the common variables a CLI child needs to reach this service.
    model_catalog caches the read-only model catalogs of GET /v1/connectors?catalog=1.
    """
    local_principal = LOCAL  # decisions.py: the bearer holder answers only with a signed proof
    probe = None  # fault hooks at commit boundaries; set only by core.testing in test mode

    def __init__(self, store, data_dir, connectors=None, proofs=None, *, identities=None, decision_ttl=None,
                 m3_config=None):
        self.store, self.data_dir = store, Path(data_dir)
        self.connectors, self.proofs = dict(connectors or {}), proofs
        self.supervisor_gate = SupervisorGate(store, self.connectors)
        self.identities = identities or SessionIdentities(self.data_dir / 'run' / 'session-identities.json')
        self.decision_ttl, self.callback, self.closing = decision_ttl, {}, threading.Event()
        self._identity_reaper = None
        self._window_redaction_value = None
        self._ledger_threads, self._ledger_threads_lock = [], threading.Lock()
        self._close_lock = threading.Lock()
        from ._m3_runtime import M3Runtime
        from .inbox import Inbox
        self.inbox = Inbox(self)
        self.dispatch_ledger = DispatchLedger(store)
        self.run_stops = RunStopLedger(store)
        self.run_resolution = RunResolutionLedger(store)
        self.owner_reviews = OwnerReviewLedger(store)
        self.m3 = M3Runtime(self, m3_config or {})
        self.intake, self.quota, self.action_gate = self.m3.intake, self.m3.quota, self.m3.action_gate
        from core.connectors.catalog import ModelCatalog
        self.model_catalog = ModelCatalog()
        self.operations, self._startup = {}, []
        loaders = {'decisions': lambda s: s.list_decisions()}
        for module in discover():
            for op, handler in getattr(module, 'OPERATIONS', {}).items():
                if op in self.operations or op not in ROUTES:
                    raise RuntimeError(f'operation {op} is unknown or registered twice')
                self.operations[op] = handler
            loaders.update(getattr(module, 'SNAPSHOT', {}))
            if hasattr(module, 'startup'):
                self._startup.append(module.startup)
        self.events = StoreEvents(store, loaders, self.redaction_values)

    def _prune_identities(self):
        """Discard ended identities after their existing idempotency windows, or orphans.

        Hold the ledger lock through removal so an uncommitted session is never mistaken
        for an orphan. Unknown sessions stay available for explicit recovery.
        """
        if (not hasattr(self.identities, 'entries') or not hasattr(self.identities, 'discard')
                or not getattr(self.identities, 'reclamation_ready', False)):
            return
        for sid, digest in self.identities.entries():
            if self.closing.is_set():
                break
            with self.store._lock:
                try:
                    ended = self.store.get_session(sid)['state'] == 'ended'
                    unstopped = ended and rows(self.store,
                        "SELECT 1 FROM session_turns t WHERE t.session_id=? AND "
                        "(t.state IN ('running','cancel_pending') OR (t.state='unknown' AND "
                        "NOT EXISTS (SELECT 1 FROM turn_stop_evidence e WHERE e.turn_id=t.id))) LIMIT 1", sid)
                    receipts = rows(self.store, "SELECT expires_at FROM idempotency WHERE principal=?",
                                    'session:' + sid) if ended and not unstopped else []
                    now = datetime.now(timezone.utc)
                    retained = any(_unexpired(row['expires_at'], now) for row in receipts)
                    expired = ended and not unstopped and not retained
                except StoreError as exc:
                    expired = exc.code == 'NOT_FOUND'
                except Exception:  # A failed read must leave identities intact and not prevent startup.
                    logging.getLogger(__name__).warning('Session identity cleanup could not finish')
                    return
                if expired:
                    self.identities.discard(sid, digest)

    def _reap_identities(self):
        while not self.closing.wait(1):
            try:
                self._prune_identities()
            except (OSError, ValueError):
                logging.getLogger(__name__).warning('Session identity cleanup could not finish')

    def start(self):
        for hook in self._startup:
            hook(self)
        try:
            self._prune_identities()
        except (OSError, ValueError):
            logging.getLogger(__name__).warning('Session identity cleanup could not finish')
        if self._identity_reaper is None:
            self._identity_reaper = threading.Thread(target=self._reap_identities,
                                                      name='anpai-identity-gc', daemon=True)
            self._identity_reaper.start()
        self.inbox.start()
        self.m3.start()
        return self

    def spawn(self, target, args=(), *, name, wake=None):
        """Start a daemon thread that reports through this backend's ledger.

        Returns None once close() began: close() waits for the threads registered before
        it, and no other thread may start a report nobody would wait for.
        """
        thread = threading.Thread(target=target, args=args, name=name, daemon=True)
        with self._ledger_threads_lock:
            if self.closing.is_set():
                return None
            self._ledger_threads = [entry for entry in self._ledger_threads if entry[0].is_alive()]
            thread.start()
            self._ledger_threads.append((thread, wake))
        return thread

    def close(self):
        """Stop background work started by startup hooks.

        Threads reporting through the ledger are woken and waited for first: the caller
        closes the ledger only after this returns, so no report lands on a closed
        database. wake ends a wait on a CLI that may never finish; a thread that is
        already writing its last report is given the time to finish it.
        """
        with self._close_lock:
            with self._ledger_threads_lock:
                self.closing.set()
                threads = self._ledger_threads
            for thread, wake in threads:
                if wake is not None and thread.is_alive():
                    wake()
            self.inbox.close()
            for thread, _ in threads:
                thread.join()
            self._ledger_threads = []
            if self._identity_reaper is not None:
                self._identity_reaper.join()
            self.m3.close()

    # Context used by decisions.py: who the bearer is, how answers are proven and gated.
    @property
    def proof_authority(self):
        return self.proofs

    record_decision_gate = staticmethod(gate.record_decision_gate)

    def set_window_redaction_value(self, value):
        self._window_redaction_value = value

    def issued_redaction_values(self):
        window = (self._window_redaction_value,) if self._window_redaction_value else ()
        return (*self.identities.redaction_values(), *window)

    def redaction_values(self):
        return self.intake.files.secrets

    def authenticate_session(self, token):
        """An issued identity whose session still exists in this ledger, else None."""
        identity = self.identities.authenticate(token)
        try:
            return identity if identity and self.store.get_session(identity['session_id']) else None
        except StoreError:
            return None

    def environment(self, session_id):
        """Variables for a CLI child to authenticate as its own session."""
        from . import workspace_read

        session = self.store.get_session(session_id)
        if session['origin'] == 'event':
            return {}
        token = self.identities.token(session_id)
        if not token:
            return {}
        callback = dict(self.callback, ANPAI_SESSION=token, ANPAI_SESSION_AUTH='1')
        callback.pop('ANPAI_TOKEN_FILE', None)
        callback.pop(WORKSPACE_READ_ENV, None)
        if workspace_read.available(self, session):
            callback[WORKSPACE_READ_ENV] = '1'
        return callback

    def handle(self, operation_id, params, query, body, headers, *, session_callback=False):
        try:
            from .tasks import header
            token = header(headers, 'X-Anpai-Session')
            identity = self.authenticate_session(token) if token else None
            session = self.store.get_session(identity['session_id']) if identity else None
            if session_callback and (session is None or session['origin'] == 'event'
                                     or session['state'] in ('ended', 'unknown')):
                raise APIError(403, 'FORBIDDEN')
            key = header(headers, 'Idempotency-Key')
            if isinstance(key, str) and key and any(credential in key for credential in self.redaction_values()):
                raise APIError(400, 'INVALID_REQUEST')
            typed_status = False
            if operation_id == 'post_supervisor_tool':
                from . import workspace_read

                name = body.get('tool') if isinstance(body, dict) else None
                if isinstance(name, str) and name in WORKSPACE_READ_TOOLS:
                    with workspace_read.authorized_root(self, session) as jail:
                        operation, _, tool_input, _ = self._supervisor_tool(body, headers)
                        if operation != WORKSPACE_READ_TOOLS[name]:
                            raise APIError(403, 'FORBIDDEN')
                        self.supervisor_gate.authorize_request(session, operation, headers,
                                                               session_callback=session_callback)
                        return workspace_read.invoke(self, session, operation, tool_input, jail)
                if session is None or not self.supervisor_gate.applies(session, require_matching_role=True):
                    raise APIError(403, 'FORBIDDEN')
                operation_id, params, body, headers = self._supervisor_tool(body, headers)
                typed_status = operation_id == 'get_status'
                query = {}
            if session:
                try:
                    supervisor = self.supervisor_gate.authorize_request(
                        session, operation_id, headers, session_callback=session_callback, request_body=body)
                except StoreError as exc:
                    if operation_id == 'post_limits_reset':
                        self.m3.audit_limit_denial(identity)
                    elif operation_id == 'post_runs' and isinstance(exc, SupervisorRoleChanged):
                        self._audit_dispatch_role_denial(identity, body, headers)
                    raise
                if session_callback and operation_id == 'get_status' and not supervisor:
                    return 200, {'service': 'anpai', 'contract_version': API['info']['version'],
                                 'session_id': session['id'], 'state': session['state']}
            handler = self.operations.get(operation_id)
            if handler is None:
                if operation_id in HUMAN_ONLY:
                    raise APIError(403, 'HUMAN_PROOF_REQUIRED')
                raise APIError(501, 'NOT_IMPLEMENTED')
            status, result = handler(self, params, query, body, headers)
            if typed_status:
                # Only the typed status tool reports the caller to itself; GET /v1/status is unchanged.
                result = self._supervisor_status(session, result)
            return status, result
        except StoreError as exc:
            code = exc.code if exc.code in STATUS else 'CONFLICT'
            reason = str(exc) if code in ('FORBIDDEN', 'REVIEW_REQUIRED') else None
            raise APIError(STATUS[code], code, reason) from None
        except ProofError:
            raise APIError(403, 'HUMAN_PROOF_REQUIRED') from None

    def _audit_dispatch_role_denial(self, identity, body, headers):
        from .dispatching import REASONS, _audit_denial

        try:
            validate('RunInput', body)
        except APIError:
            return
        if any(reason in body for reason in REASONS):
            safe = redact(body, secrets=self.identities.redaction_values(), exact_only=True)
            _audit_denial(self, identity, safe, headers)

    def _supervisor_tool(self, request, headers):
        """Translate typed tools to existing handlers without command execution."""
        if not isinstance(request, dict):
            raise APIError(400, 'INVALID_REQUEST', '请求体必须是 JSON 对象。')
        operation = self.supervisor_gate.tool_operation(request.get('tool'))
        fields = {'tool'} if operation == 'get_status' else {'tool', 'input'}
        params = {}
        if operation in ('post_task_dispatch', 'patch_tasks_id'):
            fields.add('task_id')
            task_id = request.get('task_id')
            if not isinstance(task_id, str) or not task_id or '/' in task_id or '\x00' in task_id:
                raise APIError(400, 'INVALID_REQUEST', '顶层 task_id 必须是不含斜杠的非空字符串。')
            params['id'] = task_id
        if request.keys() != fields:
            raise APIError(400, 'INVALID_REQUEST', _tool_shape(request, fields))
        body = request.get('input')
        if operation == 'patch_tasks_id':
            problem = _task_close_problem(body)
            if problem:
                raise APIError(400, 'INVALID_REQUEST', problem)
            headers = {**headers, 'If-Match': f'"{body["task_revision"]}"'}
            body = {'state': body['state']}
        return operation, params, body, headers

    def _supervisor_status(self, session, status):
        bot_id = session['bot_id']
        return {**status, 'supervisor_bot_id': bot_id, 'session_id': session['id'],
                'dispatch_roles': self.dispatch_roles(), 'active_runs': self._supervisor_runs(bot_id)}

    def _supervisor_runs(self, bot_id):
        # Runs have no creation timestamp. As in Run history, rowid gives insertion order.
        runs = rows(self.store, '''
            SELECT t.id AS task_id, t.title AS task_title, t.state AS task_state,
                   r.id AS run_id, r.executor AS executor_bot_id,
                   COALESCE(b.name, r.executor) AS executor_name,
                   CASE WHEN r.status = 'done' THEN 'succeeded'
                        WHEN r.status = 'failed' AND s.state = 'interrupted' THEN 'interrupted'
                        ELSE r.status END AS status,
                   r.verdict, r.session_id
            FROM runs r JOIN tasks t ON t.id = r.task_id
            LEFT JOIN bots b ON b.id = r.executor
            LEFT JOIN session_turns s ON s.id = r.id AND s.session_id = r.session_id
            WHERE t.owner_bot = ?
            ORDER BY CASE WHEN r.status IN ('running', 'unknown') THEN 0
                          WHEN r.status = 'queued' THEN 2 ELSE 1 END, r.rowid DESC
            LIMIT 20
        ''', bot_id)
        secrets = self.redaction_values()
        for run in runs:
            title = ''.join(' ' if char.isspace() else char for char in run['task_title']
                            if char.isspace() or category(char) not in ('Cc', 'Cf'))
            # Mask the whole title so truncation cannot expose a credential prefix.
            run['task_title'] = redact(title, secrets=secrets, historical=True)[:120]
        return runs

    def dispatch_roles(self):
        """Role names role dispatch accepts now: the saved table's, or the defaults by Bot type.

        Mirrors _role_policy: without a saved table a Bot's type is a role, a worker also takes
        code and lookup, a reviewer takes review.
        """
        from .dispatch_rules import ROLE
        from .dispatching import _candidates
        with atomic(self.store):
            config = self.dispatch_ledger.rules()
            if config['revision']:
                return sorted(config['roles'])
            bots, _ = _candidates(self, {}, None, role=True)
        types = {bot['definition']['type'] for bot in bots.values()}
        roles = {kind for kind in types if isinstance(kind, str) and ROLE.fullmatch(kind)}
        roles |= {'code', 'lookup'} if 'worker' in types else set()
        roles |= {'review'} if 'reviewer' in types else set()
        return sorted(roles)

    def once(self, operation_id, params, headers, request, operation):
        """Run operation() in one ledger transaction keyed by principal, method, canonical path
        and Idempotency-Key. Returns (status, body, fresh); replays return the stored response
        with fresh=False, so side effects after commit happen exactly once."""
        method, template = ROUTES[operation_id]
        path = re.sub(r'\{([^}]+)\}', lambda m: params[m.group(1)], template)
        ran = []

        def run():
            ran.append(True)
            return operation()
        status, body = self.store.execute_idempotent(
            caller(headers), method, path, headers.get('Idempotency-Key'), request, run)
        return status, body, bool(ran)


def caller(headers):
    """Window-only operations. A bot session (X-Anpai-Session) never inherits the window's
    rights; decisions.py is the one module that accepts registered sessions."""
    if headers.get('X-Anpai-Session'):
        raise APIError(403, 'FORBIDDEN')
    return LOCAL


def if_match(headers):
    match = re.fullmatch(r'"([1-9][0-9]{0,17})"', headers.get('If-Match') or '')
    if not match:
        raise APIError(400, 'INVALID_REQUEST')
    return int(match.group(1))


def page_args(query):
    after, limit = int(query.get('after', 0)), int(query.get('limit', 50))
    if after < 0 or not 1 <= limit <= 100:
        raise APIError(400, 'INVALID_REQUEST')
    return after, limit


def listing(store, table, query, load, column='id'):
    """Cursor page over a table's rowid; `bot` filters on column."""
    after, limit = page_args(query)
    where, args = (f' AND {column}=?', [query['bot']]) if query.get('bot') else ('', [])
    found = rows(store, f'SELECT rowid AS n, id FROM {table} WHERE rowid>?{where} ORDER BY rowid LIMIT ?',
                 after, *args, limit + 1)
    return 200, {'items': [load(store, row['id']) for row in found[:limit]],
                 'next_after': found[limit - 1]['n'] if len(found) > limit else None}


def validate(name, value):
    """Reject anything outside the OpenAPI component, unknown fields included.

    The reason names the first failing field and its constraint. It never echoes a submitted
    value or key: only names and limits owned by the schema appear in the message.
    """
    if not _valid(SCHEMAS[name], value):
        raise APIError(400, 'INVALID_REQUEST', _problem(SCHEMAS[name], value) or 'INVALID_REQUEST')


def _tool_shape(request, fields):
    """Why a typed tool request has the wrong keys. Sent key names are caller text, so only the
    accepted field names are listed."""
    missing = sorted(fields - request.keys())
    if missing:
        return f'{"status 工具" if fields == {"tool"} else "此工具"}缺少字段：{"、".join(missing)}。'
    return f'含未定义的字段，只允许：{"、".join(sorted(fields))}。'


def _task_close_problem(body):
    """Name the first invalid task_close field; never echo a submitted value or key."""
    if not isinstance(body, dict):
        return '请求体必须是 JSON 对象。'
    if body.keys() - {'task_revision', 'state'}:
        return '含未定义的字段，只允许：task_revision、state。'
    if 'task_revision' not in body:
        return '缺少必填字段：task_revision。'
    revision = body['task_revision']
    if type(revision) is not int or not 0 < revision <= 2**63 - 1:
        return 'task_revision 应为不小于 1 的整数。'
    if 'state' not in body:
        return '缺少必填字段：state。'
    if not isinstance(body['state'], str) or body['state'] not in ('done', 'dropped'):
        return 'state 取值无效，应为以下之一："done"、"dropped"。'
    return None


_KIND = {dict: 'object', list: 'array', str: 'string', int: 'integer', float: 'number', bool: 'boolean',
         type(None): 'null'}
_CN = {'object': '对象', 'array': '数组', 'string': '字符串', 'integer': '整数', 'number': '数字',
       'boolean': '布尔值（true 或 false）', 'null': 'null'}


def _expected(schema):
    """What a schema accepts, in words: types, constraints and field names owned by the schema."""
    if '$ref' in schema:
        return _expected(SCHEMAS[schema['$ref'].rsplit('/', 1)[1]])
    if 'const' in schema:
        return json.dumps(schema['const'], ensure_ascii=False)
    kind = schema.get('type')
    if isinstance(kind, list):
        return ' 或 '.join(_CN.get(item, item) for item in kind)
    if kind == 'string':
        return '非空字符串' if schema.get('minLength') == 1 else '字符串'
    if kind in ('integer', 'number'):
        low, high = schema.get('minimum'), schema.get('maximum')
        if low is not None and high is not None:
            return f'{low} 到 {high} 之间的{_CN[kind]}'
        if low is not None:
            return f'不小于 {low} 的{_CN[kind]}'
        return f'不大于 {high} 的{_CN[kind]}' if high is not None else _CN[kind]
    if kind == 'array':
        return f'数组（每项为{_expected(schema["items"])}）' if 'items' in schema else '数组'
    if 'properties' in schema:
        return '对象（字段：' + '、'.join(schema['properties']) + '）'
    if kind:
        return _CN.get(kind, kind)
    for key in ('anyOf', 'oneOf'):
        if key in schema:
            return ' 或 '.join(_expected(part) for part in schema[key])
    return '含 ' + '、'.join(schema['required']) + ' 的对象' if 'required' in schema else '有效值'


def _problem(schema, value, path=''):
    """Why `_valid(schema, value)` is false: the first failing field and its constraint.

    Check for check it follows `_valid`. Unknown property names are caller text too, so the
    reason lists the accepted fields instead of the key that was sent.
    """
    if '$ref' in schema:
        return _problem(SCHEMAS[schema['$ref'].rsplit('/', 1)[1]], value, path)
    say = ('字段 ' + path + ' ') if path else '请求体'
    kind = _KIND.get(type(value), type(value).__name__)
    if 'type' in schema and not _valid({'type': schema['type']}, value):
        return f'{say}应为{_expected(schema)}，现在是{_CN.get(kind, kind)}。'
    if 'const' in schema and not _valid({'const': schema['const']}, value):
        return f'{say}必须是 {json.dumps(schema["const"], ensure_ascii=False)}。'
    if 'enum' in schema and not _valid({'enum': schema['enum']}, value):
        return f'{say}取值无效，应为以下之一：{"、".join(json.dumps(e, ensure_ascii=False) for e in schema["enum"])}。'
    if isinstance(value, str):
        if len(value) < schema.get('minLength', 0):
            return f'{say}不能为空。' if schema.get('minLength') == 1 else f'{say}长度不能少于 {schema["minLength"]} 个字符。'
        if len(value) > schema.get('maxLength', len(value)):
            return f'{say}不能超过 {schema["maxLength"]} 个字符。'
        if 'pattern' in schema and not re.search(schema['pattern'], value):
            return f'{say}格式无效' + (f'，须匹配 {schema["pattern"]}' if len(schema['pattern']) <= 40 else '') + '。'
    if isinstance(value, (int, float)) and not isinstance(value, bool) and not (
            schema.get('minimum', value) <= value <= schema.get('maximum', value)):
        if 'minimum' in schema and value < schema['minimum']:
            return f'{say}不能小于 {schema["minimum"]}。'
        return f'{say}不能大于 {schema["maximum"]}。'
    if isinstance(value, list):
        if len(value) < schema.get('minItems', 0):
            return f'{say}至少需要 {schema["minItems"]} 项。'
        if len(value) > schema.get('maxItems', len(value)):
            return f'{say}最多 {schema["maxItems"]} 项。'
        for index, item in enumerate(value):
            if not _valid(schema.get('items', {}), item):
                return _problem(schema.get('items', {}), item, f'{path}[{index}]')
        if schema.get('uniqueItems') and len({json.dumps(v, sort_keys=True, ensure_ascii=False) for v in value}) != len(value):
            return f'{say}不能包含重复项。'
    if isinstance(value, dict):
        props = schema.get('properties', {})
        missing = [key for key in schema.get('required', []) if key not in value]
        if missing:
            return f'{say}缺少必填字段：{"、".join(missing)}。'
        if len(value) < schema.get('minProperties', 0):
            return f'{say}至少需要 {schema["minProperties"]} 个字段。'
        if schema.get('additionalProperties') is False and value.keys() - props.keys():
            return f'{say}含未定义的字段，只允许：{"、".join(props) or "空对象"}。'
        for key, item in value.items():
            if not _valid(props.get(key, {}), item):
                return _problem(props.get(key, {}), item, f'{path}.{key}' if path else key)
    for part in schema.get('allOf', []):
        if not _valid(part, value):
            return _problem(part, value, path) or f'{say}不符合约束。'
    for key in ('anyOf', 'oneOf'):
        if key in schema and not (any(_valid(s, value) for s in schema[key]) if key == 'anyOf'
                                  else sum(_valid(s, value) for s in schema[key]) == 1):
            return f'{say}格式无效，应为{_expected(schema)}。'
    return None


def _valid(schema, value):
    if '$ref' in schema:
        return _valid(SCHEMAS[schema['$ref'].rsplit('/', 1)[1]], value)
    if 'type' in schema:
        kinds = schema['type'] if isinstance(schema['type'], list) else [schema['type']]
        if not any(isinstance(value, TYPES[k]) and not (k in ('integer', 'number') and isinstance(value, bool))
                   for k in kinds):
            return False
    if 'const' in schema and (type(value) is not type(schema['const']) or value != schema['const']):
        return False
    if 'enum' in schema and not any(type(value) is type(e) and value == e for e in schema['enum']):
        return False
    if isinstance(value, str) and (not schema.get('minLength', 0) <= len(value) <= schema.get('maxLength', len(value))
                                   or not re.search(schema.get('pattern', ''), value)):
        return False
    if isinstance(value, (int, float)) and not isinstance(value, bool) and not (
            schema.get('minimum', value) <= value <= schema.get('maximum', value)):
        return False
    if isinstance(value, list):
        if (len(value) < schema.get('minItems', 0) or len(value) > schema.get('maxItems', len(value))
                or not all(_valid(schema.get('items', {}), v) for v in value)):
            return False
        if schema.get('uniqueItems') and len({json.dumps(v, sort_keys=True, ensure_ascii=False) for v in value}) != len(value):
            return False
    if isinstance(value, dict):
        props = schema.get('properties', {})
        if (not set(schema.get('required', [])) <= value.keys() or len(value) < schema.get('minProperties', 0)
                or schema.get('additionalProperties') is False and not value.keys() <= props.keys()
                or not all(_valid(props.get(k, {}), v) for k, v in value.items())):
            return False
    return (all(_valid(s, value) for s in schema.get('allOf', []))
            and ('anyOf' not in schema or any(_valid(s, value) for s in schema['anyOf']))
            and ('oneOf' not in schema or sum(_valid(s, value) for s in schema['oneOf']) == 1))
