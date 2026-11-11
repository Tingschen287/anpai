"""ClaudeConnector behind core.backend's Connector interface (registered as 'claude-code').

The backend owns turn ids, leases, history and every state. This adapter only translates:
ClaudeConnector events -> Turn.output/event, its final state -> Turn.finish/stopped."""
import threading
import uuid
from pathlib import Path

from core.backend import Connector, ConnectorError as Refused
from core.backend.sessions import InterruptNotDispatched, record_process

from .claude import ClaudeConnector, ConnectorError, LeaseGate, Session

EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')


class ClaudeCode(Connector):
    """Session workdirs are relative to workspace and must already exist inside it."""

    external_isolation_verified = False

    def __init__(self, store, workspace, **options):
        gate = LeaseGate(store.lease_status)
        # Lease writes hold the store lock, so the check before a spawn cannot race a takeover.
        gate.lock = store._lock
        self.claude = ClaudeConnector(gate, **options)
        self.capabilities = dict(ClaudeConnector.capabilities)
        self.workspace = Path(workspace).resolve()
        self.sessions = {}  # backend session id -> ClaudeConnector Session

    def _session(self, spec, executor, native, fresh, resource=None):
        # The regular CLI inherits the user's home, environment and tool settings.  It
        # does not provide a verified sandbox for an external-event session.
        if spec.get('origin') == 'event' and not type(self).external_isolation_verified:
            raise Refused('external event isolation unavailable')
        path = (self.workspace / spec['workdir']).resolve()
        if not path.is_relative_to(self.workspace) or not path.is_dir():
            raise Refused('workdir must be an existing directory inside the workspace')
        effort = executor.get('effort')
        self.sessions[spec['id']] = Session(spec['id'], str(path), resource, native, fresh=fresh,
                                            model=executor.get('model'),
                                            effort=effort if effort in EFFORTS else None)
        return native

    def start(self, session, executor):
        # Known before the first turn: Claude creates the native session under it (--session-id).
        return self._session(session, executor, str(uuid.uuid4()), True)

    def resume(self, old, new, executor):
        """Refuse unsafe event origins and sessions with a potentially active process."""
        if (old.get('origin') == 'event' or new.get('origin') == 'event') and not type(self).external_isolation_verified:
            raise Refused('external event isolation unavailable')
        prev = self.sessions.get(old['id'])
        with self.claude.gate.lock:
            if prev and prev.turn and not (prev.turn.drained.is_set() and prev.turn.stopped):
                raise Refused('the previous process may still write')
            if prev:
                self.claude.gate.turns.pop(prev.resource_id, None)
        self._session(new, executor, old['cli_session_id'], bool(prev and prev.fresh), prev and prev.resource_id)

    def send(self, turn, text):
        # Check the durable origin again at the actual spawn boundary.  This also
        # rejects sessions prepared without an origin or restored from the ledger.
        if turn.session.get('origin') == 'event' and not type(self).external_isolation_verified:
            return turn.finish('failed', {'code': 'EXTERNAL_ISOLATION_UNAVAILABLE'})
        session = self.sessions.get(turn.session['id'])
        if session is None:  # neither started nor resumed by this process
            return turn.finish('failed', {'code': 'SESSION_NOT_STARTED'})
        session.env = turn.environment()
        gate = self.claude.gate
        with gate.lock:
            if not turn.writable():
                return self._never_started(turn)
            if session.resource_id is None:
                session.resource_id = gate.status(session.id)['resource_id']
            try:
                handle = self.claude.send(session, turn.id, text, lease_id=turn.handle[0],
                                          generation=turn.handle[1], principal=turn.principal)
            except (ConnectorError, ValueError) as exc:
                return turn.finish('failed', {'code': getattr(exc, 'code', 'INVALID_REQUEST')})
        record_process(turn.backend, turn.id, handle.process)
        threading.Thread(target=self._pump, args=(turn, handle), daemon=True).start()

    def interrupt(self, turn):
        session = self.sessions.get(turn.session['id'])
        with self.claude.gate.lock:
            current = session.turn if session else None
            # A turn not yet spawned can be stopped without touching a CLI.
            if current is None or current.id != turn.id:
                turn.stopped('execution_stopped', {'code': 'NOT_STARTED', 'started': False})
                return
            # A drained process has already finished; let the pump report its result.
            if current.drained.is_set():
                raise InterruptNotDispatched('CONFLICT')
            try:
                self.claude.interrupt(session, lease_id=turn.handle[0], generation=turn.handle[1],
                                      principal=turn.principal)
            except ConnectorError as exc:
                raise InterruptNotDispatched(exc.code) from exc

    @staticmethod
    def _never_started(turn):
        """Nothing reached the CLI: an accepted interrupt is a verified stop, else a failure."""
        if not turn.stopped('execution_stopped', {'code': 'NOT_STARTED', 'started': False}):
            turn.finish('failed', {'code': 'NOT_STARTED'})

    @staticmethod
    def _pump(turn, handle):
        final = {}
        try:
            for event in handle.read():
                data = event['data']
                if event['type'] == 'session.output':
                    turn.output(data['chunk'])
                elif data['kind'] in ('done', 'error'):
                    final = data['payload']  # Turn.finish/stopped publish the outcome once
                else:
                    turn.event(data['kind'], data['payload'])
            state = handle.wait()
        except Exception:  # noqa: BLE001 - an unreadable outcome is never success
            state, final = 'unknown', {'code': 'CONNECTOR_ERROR'}
        process = handle.process
        evidence = {'pid': getattr(process, 'pid', None), 'returncode': getattr(process, 'returncode', None),
                    'state': state, 'interrupt_dispatched': handle.cancel_at is not None,
                    'exited_before_cleanup': handle.exited_before_cleanup,
                    'process_group_stopped': handle.stopped,
                    'observed_pids': sorted(handle.cancel_processes or ()),
                    'observed_groups': sorted(handle.cancel_groups or ())}
        if (state == 'interrupted' and handle.stopped and
                turn.stopped(handle.stop_kind, {**final, **evidence})):
            return
        turn.finish(state if state in ('succeeded', 'failed') else 'unknown', final)
        if handle.stopped:  # the process group is gone: the turn can be resolved by the owner
            turn.stopped('execution_stopped', evidence)
