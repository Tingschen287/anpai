"""Operation registry, dispatch and helpers shared by the backend's domain modules."""
import importlib
import json
import logging
import pkgutil
import re
import threading
from datetime import datetime, timezone
from pathlib import Path

from core.api.events import APIError
from core.api.service import SPEC, operation_paths
from core.identity import ProofError, SessionIdentities
from core.gate.supervisor import SupervisorGate, SupervisorRoleChanged
from core.store import StoreError
from core.store.dispatch import DispatchLedger
from core.store.owner_reviews import OwnerReviewLedger
from core.store.run_resolution import RunResolutionLedger
from core.store.run_stop import RunStopLedger

from . import gate
from .events import StoreEvents, rows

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
        if self.store.get_session(session_id)['origin'] == 'event':
            return {}
        token = self.identities.token(session_id)
        if not token:
            return {}
        callback = dict(self.callback, ANPAI_SESSION=token, ANPAI_SESSION_AUTH='1')
        callback.pop('ANPAI_TOKEN_FILE', None)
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
            if operation_id == 'post_supervisor_tool':
                if session is None or not self.supervisor_gate.applies(session, require_matching_role=True):
                    raise APIError(403, 'FORBIDDEN')
                operation_id, params, body = self._supervisor_tool(body)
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
            return handler(self, params, query, body, headers)
        except StoreError as exc:
            code = exc.code if exc.code in STATUS else 'CONFLICT'
            reason = str(exc) if code in ('FORBIDDEN', 'REVIEW_REQUIRED') else None
            raise APIError(STATUS[code], code, reason) from None
        except ProofError:
            raise APIError(403, 'HUMAN_PROOF_REQUIRED') from None

    def _audit_dispatch_role_denial(self, identity, body, headers):
        from .dispatching import REASONS, _audit_denial
        from .redact import redact

        try:
            validate('RunInput', body)
        except APIError:
            return
        if any(reason in body for reason in REASONS):
            safe = redact(body, secrets=self.identities.redaction_values(), exact_only=True)
            _audit_denial(self, identity, safe, headers)

    def _supervisor_tool(self, request):
        """Translate typed tools to existing handlers without command execution."""
        if not isinstance(request, dict):
            raise APIError(400, 'INVALID_REQUEST')
        operation = self.supervisor_gate.tool_operation(request.get('tool'))
        fields = {'tool'} if operation == 'get_status' else {'tool', 'input'}
        params = {}
        if operation == 'post_task_dispatch':
            fields.add('task_id')
            task_id = request.get('task_id')
            if not isinstance(task_id, str) or not task_id or '/' in task_id or '\x00' in task_id:
                raise APIError(400, 'INVALID_REQUEST')
            params['id'] = task_id
        if request.keys() != fields:
            raise APIError(400, 'INVALID_REQUEST')
        return operation, params, request.get('input')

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
    """Reject anything outside the OpenAPI component, unknown fields included."""
    if not _valid(SCHEMAS[name], value):
        raise APIError(400, 'INVALID_REQUEST')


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
    if isinstance(value, list) and (len(value) < schema.get('minItems', 0) or len(value) > schema.get('maxItems', len(value))
                                    or not all(_valid(schema.get('items', {}), v) for v in value)):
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
