"""Sessions, turns, messages, content and input leases; CLI drivers plug in via Connector."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import uuid
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from core.api.events import APIError
from core.store import StoreError, TerminalLeaseUnconfirmed

from .briefs import supervisor_input
from .events import atomic, rows
from .processes import observe as observe_process, running as process_running
from .redact import redact, split_stream
from .registry import API, SCHEMAS, caller, listing, page_args, validate

LEASE_SECONDS = 30
MAX_HANDOFF_BYTES = 4 * 1024 * 1024
FIELDS = ('mid', 'thread', 'from', 'to', 'kind', 'trust', 'hop', 'body_ref')
USAGE = ('input_tokens', 'output_tokens', 'context_used', 'context_size')
CAPABILITIES = {'resume': None, 'stream_json': None, 'interrupt': None, 'json_schema': None,
                'sandbox': 'unknown', 'native_resume_exclusive': None, 'plan_mode_read_only': None}
BLOCKING = """SELECT t.id, t.state,
  EXISTS(SELECT 1 FROM turn_stop_evidence e WHERE e.turn_id=t.id) AS stopped,
  EXISTS(SELECT 1 FROM turn_unknown_resolutions r WHERE r.turn_id=t.id) AS resolved
FROM session_turns t JOIN session_input_resources l ON l.session_id=t.session_id
WHERE l.resource_id=? AND t.state IN ('running','cancel_pending','unknown')"""
PROCESS_AUDIT = ('@anpai-process', 'INTERNAL', '/turns/process')
NATIVE_STOP_PROOF = frozenset({'acp', 'codex', 'grok', 'opencode'})
FOREVER = '9999-12-31T23:59:59Z'
INTERRUPT_AUDIT = '@anpai-interrupt'
TIMING_FIELDS = ('ended_at', 'duration_ms', 'duration_source')
MAX_DURATION_MS = (1 << 63) - 1  # SQLite INTEGER and Swift Int
_NATIVE_TIMING = ContextVar('native_turn_timing', default=None)


class ConnectorError(Exception):
    """A connector refuses to start or resume; the request fails with 409."""


class HandoffWriteError(OSError):
    """Writing the turn's handoff body failed."""


class InterruptNotDispatched(Exception):
    """The connector can prove that no interrupt reached the CLI."""

    def __init__(self, reason):
        super().__init__(reason)
        self.reason = reason


class Connector:
    """Driver for one CLI, registered by executor cli: Backend(connectors={'claude-code': c}).

    start/resume run inside the ledger transaction: return promptly, never call Turn there.
    send/interrupt run after commit, must not block, and report through the Turn from any
    thread; an exception they raise makes the turn unknown. A CLI child gets
    turn.environment(): service address and the session's callback credential.
    """
    version = None
    capabilities = {}
    external_isolation = 'none'

    def unavailable_reason(self):
        """A local prerequisite is missing; never probe login or spend quota here."""

    def executor_error(self, executor):
        """Refuse unsupported settings before saving or dispatching."""

    def start(self, session, executor):
        """Prepare a new native session; return its native id, or None while unknown."""

    def resume(self, old, new, executor):
        """Prepare `new` to continue old['cli_session_id']; raise ConnectorError to refuse."""

    def send(self, turn, text):
        """Write only while turn.writable(); stream turn.output/event; end with turn.finish(...),
        or turn.stopped(...) once an interrupt is confirmed."""
        raise NotImplementedError

    def interrupt(self, turn):
        """Request cancellation; turn.stopped(...) on the receipt, finish('unknown') without one."""
        raise NotImplementedError


class UnconfiguredConnector(Connector):
    """Any cli without a connector: nothing is ever started, so every turn fails visibly."""

    def send(self, turn, text):
        cli = turn.session['cli']
        turn.finish('failed', {'code': 'CONNECTOR_NOT_CONFIGURED', 'cli': cli,
                               'reason': connector_unavailable(self, cli)})

    def interrupt(self, turn):
        turn.stopped('execution_stopped', {'code': 'CONNECTOR_NOT_CONFIGURED', 'started': False})


UNCONFIGURED = UnconfiguredConnector()


def isolation_tier(driver):
    """Only an explicit class declaration counts; instance/config values are ignored."""
    tier = type(driver).__dict__.get('external_isolation', 'none')
    return tier if tier in ('none', 'tool_policy', 'verified') else 'none'


def connector(backend, cli):
    return backend.connectors.get(cli) or UNCONFIGURED


def connector_unavailable(driver, cli):
    if driver is UNCONFIGURED:
        return f'{cli}: no connector is registered'
    check = getattr(driver, 'unavailable_reason', None)
    return check() if check else None


def executor_error(backend, executor):
    cli = executor['cli']
    driver = connector(backend, cli)
    check = getattr(driver, 'executor_error', None)
    return connector_unavailable(driver, cli) or (check(executor) if check else None)


def require_executor(backend, executor):
    reason = executor_error(backend, executor)
    if reason:
        raise APIError(409, 'CONFLICT', reason)


def live(backend):
    """Turn handles held by connectors of this process, by turn id."""
    return backend.__dict__.setdefault('_turns', {})


scrub = redact


def now(seconds=0):
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat().replace('+00:00', 'Z')


def save_text(backend, text, owner, *, max_bytes=None):
    """Write filtered text to a temp file, fsync, rename into place, fsync the
    directory so the new name survives a crash too, then record the ref."""
    intake = getattr(backend, 'intake', None)
    configured = intake.files.secrets if intake is not None else ()
    data = redact(text, secrets=configured).encode('utf-8')
    if max_bytes is not None and len(data) > max_bytes:
        raise ValueError('HANDOFF_TOO_LARGE')
    digest = hashlib.sha256(data).hexdigest()
    rel = f'content/{digest[:2]}/{digest}.txt'
    path = backend.data_dir / rel
    if not (path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == digest):
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=path.parent)
        with os.fdopen(fd, 'wb') as out:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        os.replace(tmp, path)
    sync_dir(path.parent.parent.parent)
    sync_dir(path.parent.parent)
    sync_dir(path.parent)
    backend.store.put_content(digest, rel, owner)
    return {'path': rel, 'sha256': digest}


def sync_dir(directory):
    """Make the directory entry itself durable; a file's fsync does not cover its name."""
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def save_handoff(*args, **kwargs):
    try:
        return save_text(*args, **kwargs)
    except OSError as exc:
        raise HandoffWriteError from exc


def load_text(backend, ref):
    """Read a stored body inside data_dir/content, re-verifying its digest first."""
    from core.intake.content import ContentFiles
    from core.store import StoreError
    try:
        return ContentFiles(backend.data_dir).read(ref)
    except StoreError:
        raise APIError(409, 'CONFLICT') from None


def content_ref(backend, sha256, principal):
    """The stored ref if principal created it or it is in a session principal reads (the
    window reads every session); a path or hash alone grants nothing."""
    found = rows(backend.store, 'SELECT path, created_by FROM content_objects WHERE sha256=?', sha256)
    if not found:
        raise APIError(404, 'NOT_FOUND')
    granted = rows(backend.store, 'SELECT 1 FROM content_grants WHERE sha256=? AND principal=?', sha256, principal)
    visible = principal == 'local' and (rows(backend.store,
        "SELECT 1 FROM messages m JOIN session_messages s ON s.mid=m.mid WHERE json_extract(m.body_ref,'$.sha256')=? LIMIT 1", sha256)
        or rows(backend.store, "SELECT 1 FROM events WHERE json_extract(raw_ref,'$.sha256')=? LIMIT 1", sha256))
    if found[0]['created_by'] != principal and not granted and not visible:
        raise APIError(403, 'FORBIDDEN')
    return {'path': found[0]['path'], 'sha256': sha256}


def session_view(store, session):
    """The recorded launch tier is immutable, including after connector upgrades/restarts."""
    if session.get('origin') == 'event':
        found = rows(store, "SELECT response FROM idempotency WHERE principal='@anpai-external' "
                     "AND method='INTERNAL' AND path='/session/isolation' AND key=?", session['id'])
        if found:
            tier = json.loads(found[0]['response']).get('external_isolation')
            if tier in ('none', 'tool_policy', 'verified'):
                return {**session, 'external_isolation': tier}
    return session


def set_state(store, sid, state, *, interrupted_turn=None):
    session = session_view(store, store.transition_session(sid, state))
    data = session if interrupted_turn is None else {**session, 'interrupted_turn': interrupted_turn}
    store.append_stream_event('session.state', data)
    return session


def lease_handle(headers):
    try:
        return headers['X-Anpai-Lease'] or None, int(headers['X-Anpai-Fence'])
    except (KeyError, TypeError, ValueError):
        raise APIError(400, 'INVALID_REQUEST') from None


def require_lease(store, sid, handle, principal):
    status = store.lease_status(sid, lease_id=handle[0], generation=handle[1], principal=principal)
    if not status['can_write']:
        raise APIError(409, 'CONFLICT')
    return status


def reached(backend, boundary):
    """Test mode only (core.testing): a fault may end or pause the service right after a commit."""
    if getattr(backend, 'probe', None) is not None:
        backend.probe.reached(boundary)


def hold(backend):
    """Test mode only: a connector report waits while a fault pauses turn activity."""
    if getattr(backend, 'probe', None) is not None:
        backend.probe.hold()


@dataclass(frozen=True)
class NativeTurnTiming:
    """Whole-turn metadata supplied by a managed driver after binding its native outcome."""

    session_id: str
    turn_id: str
    duration_ms: int | None = None
    started_at_ms: int | None = None
    ended_at_ms: int | None = None

    def milliseconds(self, turn):
        if (self.session_id, self.turn_id) != (turn['session_id'], turn['id']):
            return None

        def valid(value):
            return type(value) is int and 0 <= value <= MAX_DURATION_MS

        if valid(self.duration_ms):
            return self.duration_ms
        if valid(self.started_at_ms) and valid(self.ended_at_ms) and self.started_at_ms <= self.ended_at_ms:
            return self.ended_at_ms - self.started_at_ms
        return None


@contextmanager
def native_completion(timing):
    """Scope a driver's typed metadata to its accepted outcome callback."""
    token = _NATIVE_TIMING.set(timing if type(timing) is NativeTurnTiming else None)
    try:
        yield
    finally:
        _NATIVE_TIMING.reset(token)


class Turn:
    """Connector-facing handle for one turn. Each report commits in one ledger transaction with
    its stream event; late reports stay on this turn and can never make it succeed."""

    def __init__(self, backend, session, turn_id, handle, message=None, *, principal=None, include_tool_results=False,
                 artifact_callback=None, handoff_to=None, images=()):
        self.backend, self.session, self.id, self.handle, self.message = backend, session, turn_id, handle, message
        # Ordered [{id,sha256,media_type}] of a message with images; empty for text-only turns.
        self.images = list(images or ())
        if principal is None and message and message.get('kind') == 'dispatch':
            # Internal dispatch acquired this handle in the same ledger transaction.
            # Capture its holder now; never infer identity later from a replacement lease.
            held = rows(backend.store, 'SELECT l.principal FROM session_input_resources s '
                        'JOIN input_leases l ON l.resource_id=s.resource_id '
                        'WHERE s.session_id=? AND l.lease_id=? AND l.generation=?',
                        session['id'], handle[0], handle[1])
            principal = held[0]['principal'] if held else None
        self.principal = principal
        self.trust = backend.store.get_bot(session['bot_id'])['definition'].get('trust', 'external')
        self.include_tool_results, self.artifact_callback = include_tool_results, artifact_callback
        self.handoff_to = handoff_to
        self.inbox_item_id = self.inbox_lease_resource = None
        self.input_confirmed = self.inbox_handoff = False
        self.offset, self.pending, self.reply, self.closed = 0, '', [], False
        self.lock = threading.RLock()
        self._settling_timing = None
        self._send_guard = None
        self.scorecard_snapshot = None
        if message and message.get('kind') == 'dispatch':
            from .scorecard import snapshot
            self.scorecard_snapshot = snapshot(backend, session)

    def environment(self):
        if self.session.get('origin') == 'event':
            return {}
        return self.backend.environment(self.session['id'])

    def confirm_input(self):
        if self.inbox_item_id and not self.input_confirmed:
            self.input_confirmed = self.backend.inbox.receipt(self)

    def writable(self):
        """Check whether this running turn may be handed to its connector."""
        store = self.backend.store
        return bool(self.principal) and store.get_turn(self.id)['state'] == 'running' and store.lease_status(
            self.session['id'], lease_id=self.handle[0], generation=self.handle[1], principal=self.principal)['can_write']

    def output(self, chunk):
        """CLI text. Publish only a prefix that cannot still grow a secret.

        The unfinished line stays buffered, so a value split across chunks is
        masked whole. An open private-key block stays buffered across lines
        until its END line, or until the turn flushes.
        """
        hold(self.backend)
        text = ''
        with self.lock:
            self.pending += chunk
            if self.closed:
                text, self.pending = self.pending, ''
            else:
                text, self.pending = split_stream(self.pending)
            if text:
                self._text(text)
        if text:
            reached(self.backend, 'output_published')

    def event(self, kind, payload):
        """tool_call, tool_result or usage; unreported token counts stay null, never 0."""
        if kind not in ('tool_call', 'tool_result', 'usage'):
            raise ValueError(kind)
        hold(self.backend)
        with self.lock:
            self._flush()
            extra = None
            if kind == 'usage' and payload.get('basis') in ('delta', 'cumulative'):
                sample = {k: payload.get(k) for k in ('basis', 'input_tokens', 'output_tokens',
                                                        'cached_input_tokens', 'event_id')}
                extra = {'_a19_usage': sample}
            self._event(kind, {k: payload.get(k) for k in USAGE} if kind == 'usage' else payload, extra=extra)

    def _measure(self, record):
        timing = _NATIVE_TIMING.get()
        return self.backend.store.turn_timing(record, timing.milliseconds(record) if timing is not None else None)

    def _settle(self, state, timing, collected=None):
        # Subclasses keep their existing _close hooks, all joining this same transaction.
        self._settling_timing = timing
        try:
            if collected is None:
                self._close(state)
            else:
                self._close(state, collected)
        finally:
            self._settling_timing = None

    def finish(self, state, payload=None, *, precollect_unknown_artifacts=False):
        """succeeded only for a final non-error result; failed; unknown if it cannot be known."""
        if state not in ('succeeded', 'failed', 'unknown'):
            raise ValueError(state)
        hold(self.backend)
        finished = False
        with self.lock:
            # A synchronous connector can finish inside dispatch(). Input delivery
            # is over, so end its lease guard before doing any filesystem work.
            if self._send_guard is not None:
                self._send_guard.close()
            # A synchronous interrupt may still own its caller's transaction.
            # In that case omit optional evidence instead of scanning under it.
            evidence, artifacts = None, ''
            if not self.closed and not self.backend.store.in_transaction():
                if self.scorecard_snapshot is not None:
                    from .scorecard import capture
                    evidence = capture(self.backend, self.scorecard_snapshot)
                if self.artifact_callback is not None:
                    try:
                        artifacts = self.artifact_callback()
                    except Exception:
                        pass
            with self.backend.store._lock, atomic(self.backend.store):
                self._flush()
                record = self.backend.store.get_turn(self.id)
                current = record['state']
                timing = self._measure(record) if current == 'running' and state != 'unknown' else None
                artifact_evidence = evidence if current == 'running' and state != 'unknown' else None
                self._event('done' if state == 'succeeded' else 'error', payload or {}, timing=timing,
                            extra={'_a19_artifacts': artifact_evidence} if artifact_evidence else None)
                if current == 'running' or (current == 'cancel_pending' and state == 'unknown'):
                    collected = None
                    if self.artifact_callback is not None or state == 'unknown' and evidence:
                        collected = (evidence if state == 'unknown' and current == 'running' else None, artifacts)
                    self._settle(state, timing, collected)
                    finished = True
            if finished:
                self._inbox_committed()
        if finished and state != 'unknown' and self.session['origin'] != 'event':
            self.backend.m3.turn_finished(self.session['bot_id'])
        return finished

    def image_delivery(self, state, reason=''):
        """Record how this turn's images reached the executor. `rejected` ends the turn as failed
        without ever sending text alone; `unconfirmed` keeps the turn for reconciliation."""
        safe = {
            'rejected': ('这个执行器现在不能接收图片', '模型拒绝看图', '发送前看图能力已变化'),
            'unconfirmed': ('图片送达未确认', '连接器断线'),
        }.get(state, ('',))
        reason = reason if reason in safe else safe[0]
        store = self.backend.store
        with self.lock, atomic(store):
            store.images.set_delivery(self.id, state, reason, now=now())
            if state == 'unconfirmed':
                self._event('error', {'code': 'IMAGES_DELIVERY_UNCONFIRMED', 'reason': reason})
            if state == 'rejected':
                self.finish('failed', {'code': 'IMAGES_NOT_DELIVERED', 'reason': reason})

    def stopped(self, kind, evidence):
        """Cancel receipt or verified stop ('cancel_receipt'/'execution_stopped'): the only way
        from cancel_pending to interrupted, and what makes an unknown turn resolvable."""
        hold(self.backend)
        finished = False
        store = self.backend.store
        with self.lock, store._lock:
            with atomic(store):
                self._flush()
                record = store.get_turn(self.id)
                current = record['state']
                if current not in ('cancel_pending', 'unknown') or rows(
                        store, 'SELECT 1 FROM turn_stop_evidence WHERE turn_id=?', self.id):
                    return False
                text = json.dumps(scrub(evidence, secrets=self.backend.intake.files.secrets), ensure_ascii=False, sort_keys=True)
                store.add_turn_stop_evidence(self.id, kind, save_text(self.backend, text, 'connector'))
                if current == 'cancel_pending':
                    self._settle('interrupted', self._measure(record))
                    finished = True
            if finished:
                self._inbox_committed()
        if finished and self.session['origin'] != 'event':
            self.backend.m3.turn_finished(self.session['bot_id'])
        return True

    def _inbox_committed(self):
        if self.inbox_handoff:
            reached(self.backend, 'handoff_inbox_committed')
        self.backend.inbox.ready.set()

    def _flush(self):
        if self.pending:
            text, self.pending = self.pending, ''
            self._text(text)

    def _text(self, raw):
        self._append_text(redact(raw, secrets=self.backend.intake.files.secrets))

    def _append_text(self, text):
        """Append text already filtered in its original representation."""
        store = self.backend.store
        with atomic(store):
            late = store.append_turn_event(self.id, 'text', {'chunk': text, 'offset': self.offset})['late']
            store.append_stream_event('session.output', {'session_id': self.session['id'], 'chunk': text,
                                                         'offset': self.offset, 'turn_id': self.id, 'late': late})
        if not late:
            self.reply.append(text)
        self.offset += len(text.encode('utf-8'))

    def _event(self, kind, payload, *, extra=None, timing=None):
        if kind in ('done', 'error'):
            payload = {key: value for key, value in payload.items() if key not in TIMING_FIELDS}
        payload = scrub(payload, secrets=self.backend.intake.files.secrets)
        stored = dict(payload)
        stored.pop('_a19_usage', None)
        stored.pop('_a19_artifacts', None)
        if extra:
            stored.update(scrub(extra, secrets=self.backend.intake.files.secrets))
        store = self.backend.store
        with atomic(store):
            late = store.append_turn_event(self.id, kind, stored)['late']
            store.append_stream_event('session.turn_event', {
                'session_id': self.session['id'], 'turn_id': self.id, 'kind': kind,
                'late': late, 'payload': payload, **(timing or {}),
            })
        if not late and self.include_tool_results and kind == 'tool_result' and isinstance(payload.get('content'), str):
            self.reply.append(payload['content'])

    def _close(self, state, collected=None):
        store, sid = self.backend.store, self.session['id']
        if collected is None:
            if self.artifact_callback is not None:
                try:
                    artifacts = self.artifact_callback()
                except Exception:
                    artifacts = ''
                if artifacts:
                    self.reply.append(artifacts)
        else:
            evidence, artifacts = collected
            if evidence:
                self.backend.run_resolution.observe(
                    self.id, 'artifacts', scrub(evidence, secrets=self.backend.intake.files.secrets))
            if artifacts:
                self.reply.append(artifacts)
        ref = None
        if self.reply and self.message:
            try:
                ref = save_handoff(self.backend, ''.join(self.reply), self.session['bot_id'],
                                   max_bytes=MAX_HANDOFF_BYTES)
            except ValueError as exc:
                if str(exc) != 'HANDOFF_TOO_LARGE':
                    raise
                reason = '交回正文过大未保存（超过 4 MiB）；请检查原始输出与工作目录中的产物'
                self._event('error', {'code': 'HANDOFF_TOO_LARGE', 'reason': reason})
                ref = save_handoff(self.backend, reason, self.session['bot_id'])
        if self.images:
            delivery = store.images.delivery(self.id)
            if delivery['state'] == 'pending':
                store.images.set_delivery(self.id, 'unconfirmed', '图片送达未确认', now=now())
        terminal = store.transition_turn(self.id, state, timing=self._settling_timing)
        if ref:
            handoff = {'mid': uuid.uuid4().hex, 'thread': self.message['thread'], 'from': self.session['bot_id'],
                       'to': self.handoff_to or self.message['from'], 'kind': 'handoff', 'trust': self.trust,
                       'hop': 0, 'body_ref': ref}
            store.append_message(sid, handoff, turn_id=self.id)
            if self.handoff_to:
                self.inbox_handoff = self.backend.inbox.ledger.handoff(self.id, handoff, state)
        if self.inbox_item_id:
            self.backend.inbox.finish(self)
        if store.get_session(sid)['state'] == 'busy':
            interrupted = terminal if state == 'interrupted' and self._settling_timing else None
            set_state(store, sid, 'unknown' if state == 'unknown' else 'idle', interrupted_turn=interrupted)
        self.closed, self.reply = True, []
        live(self.backend).pop(self.id, None)


class InterruptContext:
    """Use the new holder's handle while preserving the running turn's reports and buffer."""

    def __init__(self, turn, handle, principal):
        self.turn, self.handle, self.principal = turn, handle, principal

    def __getattr__(self, name):
        return getattr(self.turn, name)


def _rerun_not_sent(turn, payload, *, stop=False):
    """Record a proven unsent rerun together with its action receipt."""
    turn._rerun_send_outcome = 'not_sent'
    if not stop or not turn.stopped('execution_stopped', {'code': 'NOT_STARTED', 'started': False}):
        turn.finish('failed', {**payload, 'started': False})
    if (record := getattr(turn, '_rerun_not_sent', None)) is not None:
        record()


class _RerunInputGuard:
    """Fence every asynchronous prompt write against grant revocation."""
    def __init__(self, turn):
        self.turn = turn
        self.written = 0
        self.expected = None
        self.identity_unverified = False
        self.done = threading.Event()

    def expect(self, count):
        self.expected = count

    @contextmanager
    def hold(self):
        # This is the same lock order as dispatch and Turn.finish.
        turn, store = self.turn, self.turn.backend.store
        denied = False
        uncertain = False
        with turn.lock, store._lock:
            with atomic(store):
                try:
                    if self.identity_unverified or store.get_turn(turn.id)['state'] != 'running':
                        uncertain = True
                        raise ValueError('process identity unavailable')
                    turn._rerun_authorize()
                except Exception:
                    denied = True
                    if not self.written and not uncertain:
                        # A native process already exists. Record the action
                        # evidence now, but let its pump finish the Turn only
                        # after the process has been drained and inspected.
                        turn._rerun_send_outcome = 'not_sent'
                        if (record := getattr(turn, '_rerun_not_sent', None)) is not None:
                            record()
                if not denied:
                    yield
                    if self.expected is not None and self.written == self.expected:
                        if (record := getattr(turn, '_rerun_confirm_sent', None)) is not None:
                            record()
            # Notify only after the authorizing transaction commits. A partial
            # write is never proof that the complete input was delivered.
            if denied or (self.expected is not None and self.written == self.expected):
                if not denied:
                    turn._rerun_send_outcome = 'sent'
                self.done.set()
        if denied:
            # Raise only after any not-sent receipt commits.
            from core.connectors.claude import ConnectorError as DriverError
            raise DriverError('GRAPH_RERUN_UNCONFIRMED' if self.written or uncertain else 'GRAPH_RERUN_NOT_SENT')

    def wrote(self, count):
        self.written += count


def rerun_input_guard(turn):
    if getattr(turn, '_rerun_authorize', None) is None:
        return None
    turn._rerun_input_guard = _RerunInputGuard(turn)
    return turn._rerun_input_guard


def _enable_late_rerun_confirmation(turn):
    candidate = getattr(turn, '_rerun_confirm_candidate', None)
    if candidate is None:
        return
    with turn.lock:
        sent = getattr(turn, '_rerun_send_outcome', None)
        if sent == 'sent':
            try:
                with atomic(turn.backend.store):
                    candidate()
            except Exception:
                turn._rerun_send_outcome = 'pending'
                raise
        elif sent in ('pending', 'attempting'):
            turn._rerun_confirm_sent = candidate


def dispatch(backend, turn, method, *args):
    """Hand a committed turn to its connector; a crashing connector leaves the turn unknown."""
    if method == 'send' and turn.session.get('origin') == 'event':
        from ._external import ExternalTurn
        if type(turn) is not ExternalTurn:
            turn.finish('failed', {'code': 'EXTERNAL_ISOLATION_UNAVAILABLE'})
            return
    probe = getattr(backend, 'probe', None)
    if probe is not None and probe.defer(dispatch, backend, turn, method, *args):
        if method == 'send':
            _enable_late_rerun_confirmation(turn)
        return  # test mode: held until the pausing fault is cleared; the request still answers
    try:
        if method == 'send':
            # Preserve the process-local lease locks, but never hold a SQLite
            # writer transaction across connector probing, spawn or send.
            rerun_authorize = getattr(turn, '_rerun_authorize', None)
            with turn.lock, ExitStack() as send_guard:
                send_guard.enter_context(backend.store._lock)
                turn._send_guard = send_guard
                send_guard.callback(setattr, turn, '_send_guard', None)
                # After close() began nothing would observe the CLI: the turn ends like one
                # whose connector never started.
                starting = not backend.closing.is_set() and (
                    turn.writable() or (getattr(turn, 'inbox_item_id', None)
                                        and backend.inbox.renew_released_window_lease(turn)))
                if starting:
                    cli = turn.session['cli']
                    driver = connector(backend, cli)
                    if backend.supervisor_gate.applies(turn.session):
                        bot = backend.store.get_bot(turn.session['bot_id'])
                        locked = backend.store._session_bot_definition(turn.session, bot)
                        try:
                            if not locked:
                                raise StoreError('FORBIDDEN', '无法验证会话原岗位。')
                            backend.supervisor_gate.require_session(bot, {'cli': cli}, locked_definition=locked)
                        except StoreError as exc:
                            payload = {'code': exc.code, 'reason': str(exc)}
                            if rerun_authorize is not None:
                                _rerun_not_sent(turn, payload)
                            else:
                                turn.finish('failed', payload)
                            return
                    if turn.images:
                        from .images import require_capability
                        if not getattr(type(driver), 'image_input', False):
                            turn.image_delivery('rejected', '这个执行器现在不能接收图片')
                            return
                        try:
                            require_capability(backend, turn.session, turn.images, before_turn=turn.id)
                        except APIError:
                            turn.image_delivery('rejected', '发送前看图能力已变化')
                            return
                    reason = connector_unavailable(driver, cli)
                    if reason and (driver is not UNCONFIGURED or rerun_authorize is not None):
                        payload = {'code': 'CONNECTOR_NOT_CONFIGURED', 'cli': cli, 'reason': reason}
                        if rerun_authorize is not None:
                            _rerun_not_sent(turn, payload)
                        else:
                            turn.finish('failed', payload)
                        return
                    if rerun_authorize is not None:
                        # The durable handoff and final grant check are atomic.
                        # A subsequent revocation cannot recall a synchronous send.
                        denied = False
                        with atomic(backend.store):
                            try:
                                rerun_authorize()
                                if not turn.writable():
                                    raise ValueError('rerun turn or input lease is no longer writable')
                            except Exception:
                                turn._rerun_send_outcome = 'not_sent'
                                if (record := getattr(turn, '_rerun_not_sent', None)) is not None:
                                    record()
                                denied = True
                            if not denied:
                                turn._rerun_handoff()
                                turn._rerun_send_outcome = 'attempting'
                        if denied:
                            _rerun_not_sent(turn, {'code': 'GRAPH_RERUN_NOT_SENT'})
                            return
                    driver.send(turn, *args)
                    if rerun_authorize is not None:
                        turn._rerun_send_outcome = (
                            'pending' if getattr(turn, '_rerun_async_input', False) else 'sent')
                    if not getattr(turn, '_rerun_async_input', False):
                        return
                elif rerun_authorize is not None:
                    _rerun_not_sent(turn, {'code': 'NOT_STARTED'}, stop=True)
                    return
            if starting:
                # The writer needs these locks to finish; never wait while holding them.
                if not turn._rerun_input_guard.done.wait(2):
                    _enable_late_rerun_confirmation(turn)
                return
            if not turn.stopped('execution_stopped', {'code': 'NOT_STARTED', 'started': False}):
                turn.finish('failed', {'code': 'NOT_STARTED'})
            return
        if method == 'interrupt':
            # The schema deliberately cannot change cancel_pending back to running.
            # Commit that transition only if the connector actually accepts the signal.
            # The turn lock also keeps natural completion from racing this decision.
            with turn.lock:
                try:
                    with atomic(backend.store):
                        if backend.store.get_turn(turn.id)['state'] != 'running':
                            return
                        status = backend.store.lease_status(turn.session['id'], lease_id=turn.handle[0],
                                                            generation=turn.handle[1], principal=turn.principal)
                        if not status['can_write']:
                            raise InterruptNotDispatched('CONFLICT')
                        backend.store.transition_turn(turn.id, 'cancel_pending')
                        connector(backend, turn.session['cli']).interrupt(turn)
                except InterruptNotDispatched as exc:
                    # Roll back the uncommitted transition, then record the failure on
                    # the still-running turn without closing it or discarding output.
                    with atomic(backend.store):
                        if args:
                            path, attempt = args
                            interrupt_audit(backend.store, path, f'refused-{attempt}', {})
                        if (refused := getattr(turn, 'interrupt_refused', None)) is not None:
                            refused(scrub(exc.reason, secrets=backend.intake.files.secrets))
                        turn._event('error', {'code': 'INTERRUPT_NOT_DISPATCHED', 'reason': exc.reason})
            return
        getattr(connector(backend, turn.session['cli']), method)(turn, *args)
    except Exception as exc:  # noqa: BLE001 - the outcome is unknowable, so it is never success
        if getattr(turn, 'inbox_item_id', None) and not turn.input_confirmed:
            backend.inbox.log_launch_error('dispatch', type(exc))
        turn.finish('unknown', {'code': 'CONNECTOR_ERROR'})


def post_content(backend, params, query, body, headers):
    validate('ContentInput', body)
    try:
        if len(body['text'].encode('utf-8')) > 1024 * 1024:
            raise ValueError('larger than 1 MiB')
    except (UnicodeError, ValueError):
        raise APIError(400, 'INVALID_REQUEST') from None
    principal = caller(headers)
    request = {**body, 'text': backend.intake.files.filter(body['text'])}

    def run():
        ref = backend.intake.files.save(body['text'])
        backend.store.put_content(ref['sha256'], ref['path'], principal)
        return 201, ref
    return backend.once('post_v1_content', params, headers, request, run)[:2]


def get_content(backend, params, query, body, headers):
    from .tasks import header
    if header(headers, 'X-Anpai-Session') is not None:
        from .memory_read_routes import session_content
        return session_content(backend, params['sha256'], headers)
    try:
        ref = content_ref(backend, params['sha256'], caller(headers))
    except APIError as error:
        if error.status != 403:
            raise
        from .memory_read_routes import window_shared_content
        return window_shared_content(backend, params['sha256'])
    return 200, {'body_ref': ref, 'text': load_text(backend, ref), 'media_type': 'text/plain'}


def create_session(backend, params, query, body, headers):
    validate('SessionInput', body)
    if not re.search(SCHEMAS['Ref']['properties']['path']['pattern'], body['workdir']):
        raise APIError(400, 'INVALID_REQUEST')
    caller(headers)
    store = backend.store

    def run():
        bot = store.get_bot(body['bot_id'])
        executor, sid, resource = bot['definition']['executors'][0], uuid.uuid4().hex, uuid.uuid4().hex
        backend.supervisor_gate.require_session(bot, executor)
        spec = {'id': sid, 'bot_id': bot['id'], 'bot_version': bot['version'], 'cli': executor['cli'],
                'workdir': body['workdir']}
        require_executor(backend, executor)
        try:
            native = connector(backend, executor['cli']).start(spec, executor)
        except ConnectorError as exc:
            raise APIError(409, 'CONFLICT', str(exc)) from None
        store.create_session(sid, bot['id'], executor['cli'], 'human', body['workdir'],
                             bot_version=bot['version'], cli_session_id=native)
        issue_identity(backend, sid, bot)
        store.register_input_resource(resource, executor['cli'], native)
        store.link_session_resource(sid, resource)
        return 201, set_state(store, sid, 'idle')
    return backend.once('post_sessions', params, headers, body, run)[:2]


def issue_identity(backend, sid, bot, *, locked_definition=None):
    """The session's ANPAI_SESSION; its rights follow the bot version's trust. A rolled-back
    session never authenticates: the value resolves only to sessions in the ledger."""
    current = bot['definition']
    locked = current if locked_definition is None else locked_definition
    is_owner = (backend.store.get_session(sid)['origin'] != 'event'
                and locked.get('trust') == current.get('trust') == 'owner')
    backend.identities.issue(sid, bot['id'], 'owner' if is_owner else 'external')


def send(backend, params, query, body, headers):
    """Message, turn and busy state commit together behind the lease and the stop gate.
    A message with images also binds its ordered references and opens the delivery record in
    that transaction; a refused batch writes nothing."""
    from .images import MAX_IMAGES, clock as image_clock, require_capability, verify_batch
    image_input = body.get('images') if isinstance(body, dict) else None
    if isinstance(image_input, list) and len(image_input) > MAX_IMAGES:
        raise APIError(400, 'INVALID_REQUEST', f'一条消息最多放 {MAX_IMAGES} 张图片')
    validate('MessageInput', body)
    store, sid, handle, principal = backend.store, params['id'], lease_handle(headers), caller(headers)
    accepted = {}
    images = image_input or []

    def run():
        session = store.get_session(sid)
        if session['origin'] == 'event':
            raise APIError(403, 'FORBIDDEN')
        if body['to'] != session['bot_id']:
            raise APIError(403, 'FORBIDDEN', '消息收件 bot 与路径中的会话不一致')
        require_lease(store, sid, handle, principal)
        if session['state'] in ('unknown', 'ended'):
            cli = session['cli']
            reason = connector_unavailable(connector(backend, cli), cli)
            if reason:
                raise APIError(409, 'CONFLICT', reason)
        verified = []
        if images:
            view = require_capability(backend, session, images)
            verified = verify_batch(backend, sid, principal, images, view['formats'])
        ref = body.get('body_ref')
        if ref is not None:
            if content_ref(backend, ref['sha256'], principal)['path'] != ref['path']:
                raise APIError(400, 'INVALID_REQUEST')
            text = load_text(backend, ref)
        else:
            ref, text = save_text(backend, '', principal), ''
        if not images and not text.strip():
            raise APIError(400, 'INVALID_REQUEST', '请先输入文字或添加图片')
        message = {**body, 'body_ref': ref, 'from': principal, 'trust': 'owner', 'hop': 0}
        accepted['text'] = supervisor_input(backend, session, text)
        turn_id = uuid.uuid4().hex
        store.append_message(sid, message, turn_id=turn_id)
        turn = store.create_turn(turn_id, sid)
        if verified:
            try:
                store.images.bind(message['mid'], sid, principal, [image['id'] for image in verified],
                                  now=image_clock(backend)())
            except StoreError:
                raise APIError(400, 'IMAGE_REJECTED', '图片引用已失效，请重新添加') from None
            store.images.set_delivery(turn_id, 'pending', now=now())
        accepted['turn'] = live(backend)[turn['id']] = Turn(backend, set_state(store, sid, 'busy'), turn['id'],
                                                            handle, message, principal=principal,
                                                            images=verified)
        delivery = store.images.delivery(turn_id) if images else None  # the sender of images understands the field
        return 201, {'message': message, 'turn': {**turn, 'delivery': delivery} if delivery else turn}
    # An explicit retry can upload the same bytes again under new upload IDs.
    # Hash ordered normalized digests alongside the original message fields.
    request = {**body, 'images': [image['sha256'] for image in images]} if images else body
    status, result, fresh = backend.once('post_sessions_id_messages', params, headers, request, run)
    if fresh:
        reached(backend, 'message_saved')
        dispatch(backend, accepted['turn'], 'send', accepted['text'])
    return status, result


def history(backend, params, query, body, headers):
    caller(headers)
    backend.store.get_session(params['id'])
    after, limit = page_args(query)
    from .images import message_images, wants_images
    page = backend.store.list_messages(params['id'], after=after, limit=limit)
    items = []
    include_images = wants_images(headers)
    for r in page['items']:
        message = {key: r[key] for key in FIELDS}
        found = message_images(backend, r['mid']) if include_images else []
        if found:
            message['images'] = found  # only a client that declared the feature meets this field
        items.append({'seq': r['seq'], 'session_id': r['session_id'], 'created_at': r['created_at'], 'message': message,
                      **({'turn_id': r['turn_id']} if r['turn_id'] else {})})
    return 200, {'items': items, 'next_after': page['next_after']}


def get_turn(backend, params, query, body, headers):
    caller(headers)
    turn = backend.store.get_turn(params['turn_id'])
    if turn['session_id'] != params['id']:
        raise APIError(404, 'NOT_FOUND')
    from .images import turn_delivery
    delivery = turn_delivery(backend, turn['id'], headers)
    return 200, {**turn, 'delivery': delivery} if delivery else turn


def interrupt_audit(store, path, key, value):
    """Immutable internal facts, committed via the existing idempotency ledger."""
    return store.execute_idempotent(INTERRUPT_AUDIT, 'INTERNAL', path, key, value,
                                    lambda: (200, value))


def interrupt(backend, params, query, body, headers):
    """A dispatched interrupt marks cancel_pending; only a receipt makes it interrupted."""
    store, sid, handle = backend.store, params['id'], lease_handle(headers)
    principal = caller(headers)
    target = {}
    identity = json.dumps([principal, sid, headers.get('Idempotency-Key')], separators=(',', ':'))
    audit_path = '/interrupt/' + hashlib.sha256(identity.encode()).hexdigest()

    # Commit the first target separately: a rejected lease must not roll this
    # binding back with the public request, or a retry could select a later turn.
    with atomic(store):
        store.get_session(sid)
        saved = rows(store, "SELECT response FROM idempotency WHERE principal=? AND method='INTERNAL' "
                            "AND path=? AND key='target'", INTERRUPT_AUDIT, audit_path)
        cached = rows(store, "SELECT 1 FROM idempotency WHERE principal=? AND method='POST' AND path=? AND key=?",
                      principal, f'/v1/sessions/{sid}/interrupt', headers.get('Idempotency-Key'))
        if not saved and not cached:
            active = rows(store, "SELECT id FROM session_turns WHERE session_id=? AND state='running'", sid)
            bound = {'turn_id': active[0]['id'] if active else None}
            interrupt_audit(store, audit_path, 'target', bound)
        else:
            bound = json.loads(saved[0]['response']) if saved else {'turn_id': None}

    def run():
        session = store.get_session(sid)
        require_lease(store, sid, handle, principal)
        turn_id = bound['turn_id']
        if turn_id is None or store.get_turn(turn_id)['state'] != 'running':
            raise APIError(409, 'CONFLICT')
        target['turn'] = live(backend).get(turn_id)
        if target['turn'] is None:
            target['turn'] = Turn(backend, session, turn_id, handle, principal=principal)
        elif target['turn'].handle != handle:
            target['turn'] = InterruptContext(target['turn'], handle, principal)
        return 201, session
    status, result, fresh = backend.once('post_sessions_id_interrupt', params, headers, {}, run)
    if not fresh:
        saved = rows(store, "SELECT response FROM idempotency WHERE principal=? AND method='INTERNAL' "
                            "AND path=? AND key='target'", INTERRUPT_AUDIT, audit_path)
        # Old cached responses and turns no longer held by this process are not safe to replay.
        turn_id = json.loads(saved[0]['response'])['turn_id'] if saved else None
        turn = live(backend).get(turn_id)
        if turn is None:
            return status, result
        target['turn'] = turn if turn.handle == handle else InterruptContext(turn, handle, principal)
    turn = target['turn']
    # Serialize claims with completion and other replays. A claim without a matching
    # refusal is uncertain (including process loss) and must never be dispatched again.
    with turn.lock:
        if store.get_turn(turn.id)['state'] != 'running':
            return status, result
        facts = rows(store, "SELECT key FROM idempotency WHERE principal=? AND method='INTERNAL' AND path=?",
                     INTERRUPT_AUDIT, audit_path)
        keys = {fact['key'] for fact in facts}
        attempts = [int(key[8:]) for key in keys if key.startswith('attempt-')]
        last = max(attempts, default=0)
        if last and f'refused-{last}' not in keys:
            return status, result
        attempt = last + 1
        interrupt_audit(store, audit_path, f'attempt-{attempt}', {})
        dispatch(backend, turn, 'interrupt', audit_path, attempt)
    return status, result


def _native_stop_verified(backend, turn_id, cli):
    evidence = rows(backend.store, 'SELECT evidence_ref FROM turn_stop_evidence WHERE turn_id=?', turn_id)
    if not evidence:
        return False
    try:
        payload = json.loads(load_text(backend, json.loads(evidence[0]['evidence_ref'])))
    except (APIError, ValueError, TypeError):
        return False
    if not isinstance(payload, dict):
        return False
    if payload.get('started') is False:
        return True
    if payload.get('process_group_stopped') is not True or payload.get('cleanup_error') is not None:
        return False
    if cli not in ('acp', 'opencode'):
        return True
    # Older ACP records only checked the process group. Require the original
    # private session identity recorded by the stricter stop verifier.
    pid, snapshot = payload.get('pid'), payload.get('process_snapshot')
    return type(pid) is int and pid > 1 and isinstance(snapshot, list) and any(
        isinstance(item, dict) and item.get('pid') == item.get('pgid') == item.get('session') == pid
        and isinstance(item.get('started'), list) and item['started'] for item in snapshot
    )


def resume(backend, params, query, body, headers):
    """Explicit owner resume: a new Session on the same native resource; old records stay."""
    validate('ResumeInput', body)
    if backend.proofs is None:
        raise APIError(403, 'HUMAN_PROOF_REQUIRED')
    store, old_id, principal = backend.store, params['id'], caller(headers)
    handle = (body['lease_id'], body['generation'])

    def run():
        old = store.get_session(old_id)
        if old['origin'] == 'event':
            raise APIError(409, 'CONFLICT')
        if old['state'] not in ('unknown', 'ended') or not old['cli_session_id']:
            raise APIError(409, 'CONFLICT')
        resource = require_lease(store, old_id, handle, principal)['resource_id']
        turns = rows(store, BLOCKING, resource)
        if any(t['state'] != 'unknown' or not t['stopped'] for t in turns):
            raise APIError(409, 'TURN_STOP_UNCONFIRMED')
        if old['cli'] in NATIVE_STOP_PROOF and any(
                not t['resolved'] and not _native_stop_verified(backend, t['id'], old['cli']) for t in turns):
            raise APIError(409, 'TURN_STOP_UNCONFIRMED')
        owner = backend.proofs.consume_resume(body['proof'], principal, old_id, *handle)
        settled = False
        for t in turns:
            if not t['resolved']:
                store.resolve_unknown_turn(t['id'], owner)
            for run in rows(store, "SELECT id FROM runs WHERE id=? AND status IN ('queued','running','unknown')", t['id']):
                backend.inbox.ledger.outcome(store.transition_run(run['id'], 'failed'))
                settled = True
        driver = connector(backend, old['cli'])
        reason = connector_unavailable(driver, old['cli'])
        if reason:
            raise APIError(409, 'CONFLICT', reason)
        bot = store.get_bot(old['bot_id'])
        definition = store._session_bot_definition(old, bot)
        if not definition:
            raise APIError(409, 'CONFLICT', '找不到会话原版本的配置，请新建会话')
        executor = next((item for item in definition['executors'] if item['cli'] == old['cli']), None)
        if executor is None:
            raise APIError(409, 'CONFLICT', '原版本没有对应的执行配置，请新建会话')
        try:
            store.require_resume_executor(old, executor)
        except StoreError as exc:
            if not settled:
                raise APIError(409, exc.code, str(exc)) from None
            return 409, {'code': exc.code, 'message': str(exc)}
        backend.supervisor_gate.require_session(bot, executor, locked_definition=definition)
        sid = uuid.uuid4().hex
        try:
            driver.resume(old, {**old, 'id': sid, 'state': 'starting'}, executor)
        except ConnectorError as exc:
            raise APIError(409, 'CONFLICT', str(exc)) from None
        store.create_session(sid, old['bot_id'], old['cli'], 'human', old['workdir'],
                             bot_version=old['bot_version'], cli_session_id=old['cli_session_id'])
        issue_identity(backend, sid, bot, locked_definition=definition)
        store.link_session_resource(sid, resource)
        backend.inbox.ledger.link_session(old_id, sid)
        return 201, set_state(store, sid, 'idle')
    status, result, _ = backend.once('post_session_resume', params, headers, body, run)
    backend.inbox.ready.set()
    if status == 409:
        raise APIError(status, result['code'], result['message'])
    return status, result


def lease_view(store, sid, handle=(None, None), principal=None):
    """Never leaks another holder's lease id; only the presented handle can read can_write."""
    status = store.lease_status(sid, lease_id=handle[0], generation=handle[1], principal=principal)
    held = rows(store, 'SELECT holder, expires_at FROM input_leases WHERE resource_id=?', status['resource_id'])
    return {'session_id': sid, 'held': bool(held), 'holder': held[0]['holder'] if held else None,
            'lease_id': status['lease_id'], 'generation': status['generation'],
            'expires_at': held[0]['expires_at'] if held else None, 'can_write': status['can_write']}


def get_lease(backend, params, query, body, headers):
    principal = caller(headers)
    handle = lease_handle(headers) if headers.get('X-Anpai-Lease') else (None, None)
    return 200, lease_view(backend.store, params['id'], handle, principal)


def lease_operation(op):
    request = 'LeaseRequest' if op.endswith('acquire') else 'LeaseHandle'

    def handler(backend, params, query, body, headers):
        validate(request, body)
        store, sid, principal = backend.store, params['id'], caller(headers)

        def run():
            resource = store.lease_status(sid)['resource_id']
            if op.endswith('acquire'):
                lease = store.acquire_lease(resource, principal, body['holder'], now(LEASE_SECONDS))
                return 201, lease_view(store, sid, (lease['lease_id'], lease['generation']), principal)
            if op.endswith('release'):
                store.release_lease(resource, body['lease_id'], body['generation'])
                return 201, lease_view(store, sid)
            store.renew_lease(resource, body['lease_id'], body['generation'], now(LEASE_SECONDS))
            return 201, lease_view(store, sid, (body['lease_id'], body['generation']), principal)
        try:
            return backend.once(op, params, headers, body, run)[:2]
        except TerminalLeaseUnconfirmed as exc:
            return 409, {'error': {'code': exc.code, 'message': str(exc), 'request_id': uuid.uuid4().hex}}
    return handler


def connectors_view(backend, *, include_reason=False):
    items = []
    for cli, driver in sorted(backend.connectors.items()):
        reason = connector_unavailable(driver, cli)
        capabilities = {} if reason else driver.capabilities
        public = {key: capabilities.get(key, default) for key, default in CAPABILITIES.items()}
        item = {'id': cli, 'version': getattr(driver, 'version', None),
                'capabilities': {**public, 'service_lease_required': True}}
        if reason and include_reason:
            item['unavailable_reason'] = reason
        items.append(item)
    return items


def get_connectors(backend, params, query, body, headers):
    """The legacy listing is unchanged; catalog=1 or refresh=1 adds the read-only model catalog.

    Discovery runs outside the ledger transaction. Independent CLIs are read side by side, each
    cold read bounded by its own timeout, so the listing never waits the sum of them.
    """
    if any(query.get(name) not in (None, '0', '1') for name in ('catalog', 'refresh')):
        raise APIError(400, 'INVALID_REQUEST')  # the transport already refused it; the contract holds here too
    items = connectors_view(backend, include_reason=True)
    refresh = query.get('refresh') == '1'
    if not refresh and query.get('catalog') != '1':
        return 200, {'items': items}
    catalog, connectors = backend.model_catalog, backend.connectors
    with ThreadPoolExecutor(max_workers=min(4, max(1, len(items)))) as pool:
        fields = list(pool.map(lambda item: catalog.public(item['id'], connectors[item['id']], refresh=refresh),
                               items))
    return 200, {'items': [{**item, **extra} for item, extra in zip(items, fields)]}


def sessions_index(backend, params, query, body, headers):
    caller(headers)
    return listing(backend.store, 'sessions', query,
                   lambda store, sid: session_view(store, store.get_session(sid)), 'bot_id')


def supervisor_capability(backend, params, query, body, headers):
    caller(headers)
    cli = params['id']
    if cli not in backend.connectors:
        raise APIError(404, 'NOT_FOUND')
    return 200, backend.supervisor_gate.capability(cli)


def record_process(backend, turn_id, process):
    """Persist the child identity before its outcome can be lost with this service process."""
    try:
        identity = observe_process(getattr(process, 'pid', None))
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return False
    if identity is None:
        return False
    backend.store.execute_idempotent(
        *PROCESS_AUDIT, turn_id, identity, lambda: (200, identity), expires_at=FOREVER,
    )
    return True


def startup(backend):
    """Recover unknown work without replay, preserving existing native CLI stop evidence."""
    from .dispatching import TERMINAL, _usage
    store = backend.store
    with atomic(store):
        active = rows(store, "SELECT id FROM sessions WHERE state IN ('starting','idle','busy') ORDER BY rowid")
        finished = rows(store, "SELECT r.id,t.state FROM runs r JOIN session_turns t ON t.id=r.id "
                        "WHERE r.status IN ('running','unknown') AND t.state IN ('succeeded','failed','interrupted')")
        for run in finished:
            try:
                tokens_in, tokens_out = _usage(store, run['id'])
            except ValueError:
                tokens_in, tokens_out = None, None
            settled = store.transition_run(run['id'], TERMINAL[run['state']], tokens_in=tokens_in,
                                           tokens_out=tokens_out, model=store.reported_run_model(run['id']))
            backend.inbox.ledger.outcome(settled)
            backend.run_stops.settled(run['id'], run['state'])
        interrupted = rows(store, "SELECT id FROM runs WHERE status='running'")
        store.recover_interrupted()
        for run in interrupted:
            backend.run_stops.settled(run['id'], 'unknown')
            backend.inbox.ledger.outcome(store.get_run(run['id']))
        for row in active:
            store.append_stream_event('session.state', session_view(store, store.get_session(row['id'])))
    audited = rows(store, """SELECT t.id,t.session_id,s.cli,i.response AS identity
        FROM session_turns t JOIN idempotency i ON i.principal=? AND i.method=? AND i.path=? AND i.key=t.id
        JOIN sessions s ON s.id=t.session_id
        WHERE t.state='unknown' ORDER BY t.rowid""", *PROCESS_AUDIT)
    for row in audited:
        identity = json.loads(row['identity'])
        running = process_running(identity)
        if running is None:
            continue
        with atomic(store):
            if store.get_turn(row['id'])['state'] != 'unknown' or rows(
                    store, 'SELECT 1 FROM turn_stop_evidence WHERE turn_id=?', row['id']):
                continue
            if running:
                payload = {'code': 'PROCESS_STILL_RUNNING', **identity}
                store.append_turn_event(row['id'], 'error', payload)
                store.append_stream_event('session.turn_event', {
                    'session_id': row['session_id'], 'turn_id': row['id'], 'kind': 'error',
                    'late': True, 'payload': payload,
                })
                continue
            if row['cli'] in NATIVE_STOP_PROOF:
                continue  # A root PID cannot certify that the native CLI session stopped.
            evidence = {'source': 'process_exited', **identity}
            ref = save_text(backend, json.dumps(evidence, sort_keys=True), 'connector')
            store.add_turn_stop_evidence(row['id'], 'execution_stopped', ref)


OPERATIONS = {
    'get_status': lambda backend, *_: (200, {'service': 'anpai', 'contract_version': API['info']['version'],
                                             'connectors': connectors_view(backend),
                                             'plugins': [pid for pid in backend.m3.host.connections
                                                         if backend.m3.host.status(pid)['state'] == 'running'],
                                             'tripped': backend.quota.global_tripped()}),
    'get_connectors': get_connectors,
    'get_supervisor_capability': supervisor_capability,
    'post_v1_content': post_content,
    'get_v1_content_sha256': get_content,
    'post_sessions': create_session,
    'get_sessions': sessions_index,
    'post_sessions_id_messages': send,
    'get_v1_sessions_id_messages': history,
    'get_session_turn': get_turn,
    'post_sessions_id_interrupt': interrupt,
    'post_session_resume': resume,
    'get_session_lease': get_lease,
    **{op: lease_operation(op) for op in ('post_session_lease_acquire', 'post_session_lease_renew',
                                           'post_session_lease_release')},
}
SNAPSHOT = {'sessions': lambda store: [session_view(store, item) for item in rows(
    store, 'SELECT id,bot_id,bot_version,cli,cli_session_id,state,origin,workdir,started_at FROM sessions ORDER BY rowid')]}
