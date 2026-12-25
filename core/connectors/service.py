"""ClaudeConnector behind core.backend's Connector interface (registered as 'claude-code').

The backend owns turn ids, leases, history and every state. This adapter only translates:
ClaudeConnector events -> Turn.output/event, its final state -> Turn.finish/stopped."""
import os
import re
import shutil
import stat
import subprocess
import threading
import time
import uuid
from functools import partial
from pathlib import Path

from core.backend import Connector, ConnectorError as Refused
from core.backend.events import atomic
from core.backend.sessions import (
    HandoffWriteError, InterruptNotDispatched, NativeTurnTiming, native_completion, record_process,
    rerun_input_guard, session_view,
)
from core.store import StoreError
from core.store.sqlite import SUPERVISOR_TYPES

from ._environment import child_environment
from ._supervisor_launch import SUPERVISOR_CAPABILITIES, SwitchProbe, supervisor_managed_policy_reason
from .claude import ClaudeConnector, ConnectorError, LeaseGate, Session
from .image_input import ImageInput, safe_output
from .policy import account_home, verified_external_directory

EFFORTS = ('low', 'medium', 'high', 'xhigh', 'max')

_CLOSING = object()  # queued by Backend.close() to wake a pump that waits on its CLI


def start_pump(turn, handle, pump, *, bind_native=False):
    """Read the CLI's events into the ledger from a thread of its own, until the turn drains.

    Backend.close() queues _CLOSING and waits for the pump, so the ledger never closes
    under a report. A pump close() refuses leaves its CLI to the next start's recovery.
    """
    turn.backend.spawn(partial(pump, bind_native=True) if bind_native else pump, (turn, handle),
                       name='anpai-pump-' + turn.id[:8], wake=partial(handle.events.put, _CLOSING))


def missing_executable(command, executable):
    if not command or not shutil.which(command[0]):
        return f'{executable} CLI executable not found or not executable'


class CLIProbe:
    """Check whether a native CLI can start without making a model call."""

    def __init__(self, cli, executable, search_directories):
        self.cli, self.executable = cli, executable
        # Keep entries separate: the startup directory itself may contain a PATH separator.
        startup_directory = os.getcwd()
        self.search_directories = tuple(os.path.normpath(os.path.join(startup_directory, path))
                                        for path in search_directories)
        self.resolved = None
        self.lock = threading.RLock()
        self.cached = None
        self.timeout = 2
        self.codex_task_timing = False
        self._version = None

    def image_launch(self):
        """Read the executable and parsed version from the same probe result."""
        with self.lock:
            command, reason = self.check()
            return (None, None) if reason else (command, self._version)

    @property
    def version(self):
        return self.image_launch()[1]

    @staticmethod
    def _executable_stat(path):
        try:
            info = os.stat(path)
        except OSError:
            return None
        if stat.S_ISREG(info.st_mode) and os.access(path, os.X_OK):
            return info

    def _find(self):
        for directory in self.search_directories:
            path = os.path.join(directory, self.executable)
            info = self._executable_stat(path)
            if info is not None:
                return path, info
        return None, None

    def launch_info(self):
        """Snapshot the version capability under the same lock as the command."""
        with self.lock:
            command, reason = self.check()
            return command, reason, self.codex_task_timing

    def check(self):
        """Return the command and its probe result for discovery and for launching."""
        with self.lock:
            if self.cached is not None:
                previous, expires, reason = self.cached
                if previous is None and time.monotonic() < expires:
                    return None, reason
            found = self.resolved
            info = self._executable_stat(found) if found else None
            if info is None:
                found, info = self._find()
                self.resolved = found
            if info is None:
                reason = f'{self.executable} CLI executable not found or not executable'
                self.cached = (None, time.monotonic() + 60, reason)
                return None, reason
            command = (found,)
            fingerprint = (found, info.st_dev, info.st_ino, info.st_mtime_ns, info.st_ctime_ns)
            if self.cached is not None:
                previous, expires, reason = self.cached
                if previous == fingerprint and time.monotonic() < expires:
                    return command, reason
            self.codex_task_timing = False
            self._version = None
            reason = self._probe([*command, '--version'])
            self.cached = (fingerprint, time.monotonic() + 60, reason)
            return command, reason

    def _probe(self, argv):
        prefix = f'{self.executable} CLI --version'
        try:
            result = subprocess.run(argv, env=child_environment(self.cli), timeout=self.timeout,
                                    stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.DEVNULL)
        except subprocess.TimeoutExpired:
            return f'{prefix} timed out'
        except (OSError, ValueError):
            return f'{prefix} could not start'
        if result.returncode:
            return f'{prefix} exited with status {result.returncode}'
        if not result.stdout.strip():
            return f'{prefix} produced no version output'
        # Never use arbitrary banner text (or a guessed version) as a capability key.
        banners = {
            'claude': rb'([0-9]+\.[0-9]+\.[0-9]+) \(Claude Code\)',
            'codex': rb'codex-cli ([0-9]+\.[0-9]+\.[0-9]+)',
            'acp': rb'(?:kimi(?:, version)? |Kimi Code (?:CLI )?v?)?([0-9]+\.[0-9]+\.[0-9]+)',
            'opencode': rb'opencode v?([0-9]+\.[0-9]+\.[0-9]+)',
            'grok': rb'grok ([0-9]+\.[0-9]+\.[0-9]+)(?: \([a-f0-9]+, public [0-9.]+\) \[unified\])?',
            'antigravity': rb'([0-9]+\.[0-9]+\.[0-9]+)',
        }
        match = re.fullmatch(banners[self.cli], result.stdout.strip()) if self.cli in banners else None
        self._version = match[1].decode('ascii') if match else None
        self.codex_task_timing = self.cli == 'codex' and result.stdout.strip() == b'codex-cli 0.177.4'


def workspace_directory(workspace, workdir):
    path = (workspace / workdir).resolve()
    if not path.is_relative_to(workspace) or not path.is_dir():
        raise Refused('workdir must be an existing directory inside the workspace')
    return path


class ClaudeCode(Connector):
    """Human workdirs are in the workspace; event workdirs are under the data directory."""

    external_isolation = 'tool_policy'
    image_input = True

    def __init__(self, store, workspace, *, check_executable=False, default_triage=False, **options):
        gate = LeaseGate(store.lease_status)
        # Lease writes hold the store lock, so the check before a spawn cannot race a takeover.
        gate.lock = store._lock
        from .evidence import EvidenceClaudeConnector
        self.claude = EvidenceClaudeConnector(gate, **options)
        self.capabilities = dict(ClaudeConnector.capabilities)
        self.workspace = Path(workspace).resolve()
        self.data_dir = Path(store.path).parent.resolve()
        self.check_executable = check_executable
        self.default_triage = default_triage
        self.store = store
        self.sessions = {}  # backend session id -> ClaudeConnector Session
        self.switch_probe = SwitchProbe()
        self.probe = None
        self._configured_version = None
        if check_executable and len(self.claude.command) == 1:
            executable = self.claude.command[0]
            if os.path.isabs(executable):
                self.probe = CLIProbe('claude', executable, ('/',))

    @property
    def version(self):
        return self.probe.version if self.probe is not None else self._configured_version

    @version.setter
    def version(self, version):
        # Custom adapters may publish a display version. Never override a native probe.
        self._configured_version = version

    def unavailable_reason(self):
        if self.check_executable:
            return missing_executable(self.claude.command, 'claude')

    def _supervisor_launch(self):
        executable, reason = self.switch_probe.check(self.claude.command)
        if reason is None:
            reason = supervisor_managed_policy_reason()
        return (executable,) if reason is None else None, reason

    @property
    def supervisor_capabilities(self):
        """Proven only while the installed CLI and its managed policy support the restriction."""
        return SUPERVISOR_CAPABILITIES if self._supervisor_launch()[0] else None

    @property
    def supervisor_capability_reason(self):
        return self._supervisor_launch()[1]

    async def triage(self, data):
        from .claude import claude_executable
        from .triage import classify
        executable = Path(claude_executable()).resolve()
        command = self.claude.command
        # An explicit override must resolve to the fixed classifier without extra arguments.
        if not self.default_triage and (len(command) != 1 or Path(command[0]).resolve() != executable):
            raise Refused('default Claude classifier is unavailable for the configured command')
        return await classify(self.data_dir, data['text'], executable=str(executable))

    def _session(self, spec, executor, native, fresh, resource=None):
        external = spec.get('origin') == 'event'
        if external:
            root = self.data_dir / 'external'
            path = root / spec['id']
            if (not re.fullmatch(r'[0-9a-f]{32}', spec['id']) or
                    spec['workdir'] != 'external/' + spec['id'] or root.is_symlink() or path.is_symlink()
                    or path.is_relative_to(account_home() / 'ai') or path == self.workspace
                    or not path.is_dir() or path.resolve() != path or any(path.iterdir())):
                raise Refused('external workdir must be a new empty data directory')
            try:
                verified_external_directory(path, spec.get('_external_dir_identity'))
            except (OSError, ValueError):
                raise Refused('external workdir identity or permissions changed') from None
        else:
            path = workspace_directory(self.workspace, spec['workdir'])
        effort = executor.get('effort')
        restricted = self._restricted(spec, external)
        allowed_mcps, allow_slash_commands = self._supervisor_policy(spec, restricted, external)
        self.sessions[spec['id']] = Session(
            spec['id'], str(path), resource, native, fresh=fresh,
            model=executor.get('model'),
            effort=effort if effort in EFFORTS else None, external=external,
            external_dir_identity=spec.get('_external_dir_identity') if external else None,
            restricted=restricted,
            allowed_mcps=allowed_mcps,
            allow_slash_commands=allow_slash_commands,
        )
        return native

    def _supervisor_policy(self, spec, restricted, external):
        """Only an owner human supervisor session may opt into local MCPs or slash commands."""
        if not restricted or external or spec.get('origin') == 'event' or not spec.get('bot_id'):
            return (), False
        try:
            bot = self.store.get_bot(spec['bot_id'], spec.get('bot_version'))
            definition = bot['definition']
            if spec.get('bot_version') is not None and hasattr(self.store, '_session_bot_definition'):
                current = self.store.get_bot(spec['bot_id'])
                definition = self.store._session_bot_definition(spec, current)
        except (StoreError, KeyError, TypeError, ValueError):
            return (), False
        if not isinstance(definition, dict) or definition.get('trust') != 'owner':
            return (), False
        raw_mcps = definition.get('allowed_mcps') or ()
        if not isinstance(raw_mcps, (list, tuple)):
            raw_mcps = ()
        return tuple(raw_mcps), bool(definition.get('allow_slash_commands', False))

    def _restricted(self, spec, external):
        """A human session of a supervisor Bot launches under the verified tool policy, decided by
        the Bot version the session locks. An unknown owner gets the stricter launch. External
        sessions have their own stricter policy."""
        if external:
            return False
        if not spec.get('bot_id'):
            return True
        try:
            bot = self.store.get_bot(spec['bot_id'], spec.get('bot_version'))
        except (StoreError, KeyError, TypeError):  # an unknown owner is never launched unrestricted
            return True
        return bot['definition'].get('type') in SUPERVISOR_TYPES

    def start(self, session, executor):
        # Known before the first turn: Claude creates the native session under it (--session-id).
        return self._session(session, executor, str(uuid.uuid4()), True)

    def resume(self, old, new, executor):
        """Refuse unsafe event origins and sessions with a potentially active process."""
        if old.get('origin') == 'event' or new.get('origin') == 'event':
            raise Refused('external event sessions cannot be resumed')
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
        session = self.sessions.get(turn.session['id'])
        if session is None:  # neither started nor resumed by this process
            return turn.finish('failed', {'code': 'SESSION_NOT_STARTED'})
        if session.external != (turn.session.get('origin') == 'event'):
            return turn.finish('failed', {'code': 'EXTERNAL_ORIGIN_MISMATCH'})
        options = {}
        if session.restricted:
            command, reason = self._supervisor_launch()
            if reason:
                return turn.finish('failed', {'code': 'CONNECTOR_NOT_CONFIGURED', 'cli': 'claude-code',
                                              'reason': reason})
            options['restricted_command'] = command
        session.env = turn.environment()
        gate = self.claude.gate
        with gate.lock:
            path = Path(session.workdir)
            if session.external and (path.parent.is_symlink() or path.is_symlink() or not path.is_dir()
                                     or path.resolve() != path or any(path.iterdir())):
                return turn.finish('failed', {'code': 'EXTERNAL_WORKDIR_CHANGED',
                                              'reason': '隔离目录已改变或不为空，外部会话不启动'})
            if not turn.writable():
                return self._never_started(turn)
            gate.closing = turn.backend.closing
            if session.resource_id is None:
                session.resource_id = gate.status(session.id)['resource_id']
            if getattr(turn, 'inbox_item_id', None):
                def refresh_input_lease():
                    with gate.lock:
                        if not gate.closing.is_set():
                            return turn.backend.inbox.renew_released_window_lease(turn)

                options['refresh_input_lease'] = refresh_input_lease
            guard = rerun_input_guard(turn)
            if guard is not None:
                session._rerun_input_guard = guard
                turn._rerun_async_input = True
            try:
                if vars(turn).get('images'):
                    command = options.get('restricted_command', self.claude.command)
                    options['images'] = ImageInput(turn, session, command)
                handle = self.claude.send(session, turn.id, text, lease_id=turn.handle[0],
                                          generation=turn.handle[1], principal=turn.principal, **options)
            except (ConnectorError, ValueError) as exc:
                if vars(turn).get('images'):
                    return turn.image_delivery('rejected', getattr(exc, 'reason', None))
                if 'refresh_input_lease' in options and not turn.input_confirmed:
                    turn.backend.inbox.log_launch_error('connector_send', type(exc))
                payload = {'code': getattr(exc, 'code', 'INVALID_REQUEST')}
                reason = getattr(exc, 'reason', None)
                if reason:
                    payload['reason'] = reason
                return turn.finish('failed', payload)
            finally:
                if guard is not None:
                    del session._rerun_input_guard
        recorded = record_process(turn.backend, turn.id, handle.process)
        if guard is not None and not recorded:
            # The process may already exist; never mistake missing identity for
            # proof of either delivery or a safe retry.
            guard.identity_unverified = True
            turn.finish('unknown', {'code': 'PROCESS_IDENTITY_UNAVAILABLE'}, precollect_unknown_artifacts=True)
        start_pump(turn, handle, self._pump)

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
    def _pump(turn, handle, *, bind_native=False):
        final = {}
        images = vars(handle).get('images')

        def abandoned():
            """Backend.close() is waiting for this thread: a CLI that may still run is left
            to the next start's recovery, which settles the turn from the ledger."""
            return turn.backend.closing.is_set() and not handle.drained.is_set()

        try:
            if abandoned():
                return
            events = handle.read()
            if images is not None:
                events = safe_output(events, _CLOSING, images.encodings)
            for event in events:
                if abandoned():
                    return
                if event is _CLOSING:
                    continue  # the CLI drained after close() queued it: its outcome is still written
                data = event['data']
                if (getattr(turn, 'inbox_item_id', None) or getattr(turn, 'direct_delivery', False)) and (
                        getattr(handle, 'prompt_sent', True) and
                        (event['type'] == 'session.output' or data.get('kind') in ('tool_call', 'tool_result', 'usage', 'done'))):
                    # ACP can emit final usage even when its handshake failed before writing input.
                    turn.confirm_input()
                if event['type'] == 'session.output':
                    turn.output(data['chunk'])
                elif data['kind'] in ('done', 'error'):
                    final = data['payload']  # Turn.finish/stopped publish the outcome once
                else:
                    turn.event(data['kind'], data['payload'])
            if abandoned():
                return
            state = handle.wait()
            if bind_native and handle.session.native_id and not handle.session.fresh:
                store = turn.backend.store
                with atomic(store):
                    session = store.bind_native_session(handle.session.id, handle.session.native_id)
                    if session is None and turn.session['cli_session_id'] is None:
                        # The native adapter persisted it while reading the first
                        # response. Keep the state event at turn completion.
                        session = store.get_session(handle.session.id)
                    if session is not None:
                        store.append_stream_event('session.state', session_view(store, session))
            if (bind_native and turn.session['cli'] in ('acp', 'opencode') and state in ('succeeded', 'failed')
                    and handle.cancel_at is None and turn.backend.store.get_turn(turn.id)['state'] == 'cancel_pending'):
                # The ACP writer refused the queued cancel. The ledger cannot
                # return a cancel_pending turn to running or settle it naturally.
                state, final = 'unknown', {'code': 'INTERRUPT_NOT_DISPATCHED', 'receipt_state': state}
        except Exception as exc:  # noqa: BLE001 - an unreadable outcome is never success
            if getattr(turn, 'inbox_item_id', None) and not turn.input_confirmed:
                turn.backend.inbox.log_launch_error('connector_read', type(exc))
            state, final = 'unknown', {'code': 'CONNECTOR_ERROR'}
        if getattr(turn, 'inbox_item_id', None) and not turn.input_confirmed:
            if diagnostic := getattr(handle, 'launch_error', None):
                turn.backend.inbox.log_launch_error(*diagnostic)
        if images is not None and handle.stopped and handle.drained.is_set():
            images.cleanup()
            handle.images = None
            if handle.cancel_at is None and (images.rejection or handle.process is None):
                if handle.process is None:
                    # Spawn never happened. Do not strand the driver in unknown.
                    with turn.backend.store._lock:
                        handle.state, handle.session.state = 'failed', 'idle'
                return turn.image_delivery('rejected', images.rejection)
        if state == 'unknown':
            from ._run_stop import record_unknown_stop
            record_unknown_stop(turn, handle)
        process = handle.process
        evidence = {'pid': getattr(process, 'pid', None), 'returncode': getattr(process, 'returncode', None),
                    'state': state, 'interrupt_dispatched': handle.cancel_at is not None,
                    'exited_before_cleanup': handle.exited_before_cleanup,
                    'process_group_stopped': handle.stopped,
                    'observed_pids': sorted(handle.cancel_processes or ()),
                    'observed_groups': sorted(handle.cancel_groups or ()),
                    'process_snapshot': [
                        {'pid': info.pid, 'ppid': info.parent, 'pgid': info.group,
                         'session': info.session, 'started': list(info.started)}
                        for info in sorted((handle.cancel_snapshot or {}).values(), key=lambda item: item.pid)
                    ],
                    'cleanup_error': handle.cleanup_error}
        if bind_native and process is None and handle.stopped:
            evidence['started'] = False
        attempting_stop = state == 'interrupted' and handle.stopped
        try:
            # The managed driver attaches typed metadata to the drained handle.
            # Report and tool payloads are separate from this trusted channel.
            native_timing = getattr(handle, 'native_timing', None)
            codex_timing = getattr(handle, 'codex_timing', None)
            if type(native_timing) is NativeTurnTiming or codex_timing is not None:
                if (handle.session.id, handle.id) != (turn.session['id'], turn.id):
                    native_timing = None
                elif state in ('succeeded', 'failed') and codex_timing is not None:
                    native_timing = codex_timing.resolve(handle)
            with native_completion(native_timing):
                if attempting_stop and turn.stopped(handle.stop_kind, {**final, **evidence}):
                    return
                attempting_stop = False
                model = getattr(handle, '_a19_actual_model', None)
                if images is not None and model != handle.session.model:
                    model = None
                if isinstance(model, str) and model and not final.get('model'):
                    final = {**final, 'model': model}
                turn.finish(state if state in ('succeeded', 'failed') else 'unknown', final)
        except OSError as exc:
            evidence_failed = not isinstance(exc, HandoffWriteError)
            if evidence_failed and not attempting_stop:
                raise
            with turn.lock, atomic(turn.backend.store):
                turn.message = None  # Do not retry the failed handoff write while settling.
                reason = '交回正文和停稳证据均未保存，请人工确认' if evidence_failed else '交回正文写入失败，请人工确认'
                turn.finish('unknown', {'code': 'STOP_EVIDENCE_WRITE_FAILED' if evidence_failed else 'HANDOFF_WRITE_FAILED',
                                        'reason': reason})
                if handle.stopped and not evidence_failed:
                    kind = handle.stop_kind if state == 'interrupted' else 'execution_stopped'
                    try:
                        turn.stopped(kind, {**final, **evidence} if state == 'interrupted' else evidence)
                    except OSError:
                        turn._event('error', {'code': 'STOP_EVIDENCE_WRITE_FAILED',
                                              'reason': '交回正文和停稳证据均未保存，请人工确认'})
            return
        if handle.stopped:  # the process group is gone: the turn can be resolved by the owner
            turn.stopped('execution_stopped', evidence)
