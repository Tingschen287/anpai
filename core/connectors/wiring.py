"""Register native stdio drivers behind the normal service's connector interface."""
from contextlib import ExitStack
import os
from pathlib import Path
import shutil
import uuid

from core.backend import Connector, ConnectorError as Refused
from core.backend.sessions import InterruptNotDispatched, record_process, rerun_input_guard
from core.store import StoreError, sqlite as store_sqlite
from core.store.sqlite import SUPERVISOR_TYPES

from ._opencode_supervisor import OpenCodeSupervisorProbe, supervisor_mcp_servers
from .acp import ACPConnector
from .agy import AgyConnector, EFFORTS as AGY_EFFORTS
from .claude import ConnectorError, LeaseGate, Session
from .codex import CodexConnector, EFFORTS as CODEX_EFFORTS
from .grok import GrokConnector, GrokLeaseGate
from .image_input import ImageInput, recover_copies
from .policy import account_home
from .service import CLIProbe, ClaudeCode, start_pump, workspace_directory
from .supervisor import WORKSPACE_READ_ENV


OPENCODE_EFFORTS = frozenset({'low', 'medium', 'high', 'default'})
# Long real work must not die on a 5-minute wall clock. Production keeps a one-hour
# ceiling and only reaps a turn after 15 minutes without any child output.
PRODUCTION_TURN_TIMEOUT = 3600
PRODUCTION_IDLE_TIMEOUT = 900


def _search_directories(directory):
    return (*os.environ.get('PATH', os.defpath).split(os.pathsep), str(account_home() / directory),
            '/opt/homebrew/bin', '/usr/local/bin')


def _command(executable, directory):
    found = shutil.which(executable, path=os.pathsep.join(_search_directories(directory)))
    return (os.path.abspath(found),) if found else (executable,)


class NativeCLI(Connector):
    external_isolation = 'none'
    image_input = True

    @property
    def version(self):
        return self.probe.version

    def __init__(self, cli, executable, driver, workspace, *, directory, persist_native,
                 store=None, supervisor_probe=None):
        self.cli, self.driver = cli, driver
        self.store, self.supervisor_probe = store, supervisor_probe
        self.probe = CLIProbe(cli, executable, _search_directories(directory))
        self.workspace = Path(workspace).resolve()
        self.capabilities = dict(driver.capabilities)
        self.sessions = {}
        self._persist_native = persist_native

    def unavailable_reason(self):
        return self.probe.check()[1]

    def _supervisor_launch(self, *, fresh=False, allowed_mcps=(), allow_slash_commands=False, workspace_read=False):
        command, reason, _ = self.probe.launch_info()
        if reason:
            return None, reason
        if allowed_mcps or allow_slash_commands or workspace_read:
            return self.supervisor_probe.check(
                command, fresh=fresh,
                allowed_mcps=allowed_mcps,
                allow_slash_commands=allow_slash_commands,
                workspace_read=workspace_read,
            )
        return self.supervisor_probe.check(command, fresh=fresh)

    @property
    def supervisor_capabilities(self):
        if self.supervisor_probe is not None and self._supervisor_launch()[0] is not None:
            return self.supervisor_probe.capabilities

    @property
    def supervisor_capability_reason(self):
        if self.supervisor_probe is not None:
            return self._supervisor_launch()[1]

    def _restricted(self, spec):
        if self.supervisor_probe is None:
            return False
        if self.store is None or not spec.get('bot_id'):
            return True
        try:
            # get_bot(id, version) returns the historical hash but today's
            # definition. Resolve the locked definition exactly as SupervisorGate does.
            bot = self.store.get_bot(spec['bot_id'])
            role = self.store._session_bot_definition(spec, bot)['type']
            return not role or role in SUPERVISOR_TYPES
        except (StoreError, store_sqlite.sqlite3.Error, ValueError, KeyError, TypeError):
            return True

    def executor_error(self, executor):
        model, effort = executor.get('model', ''), executor.get('effort')
        if not model or model.startswith('-') or any(ch.isspace() for ch in model):
            return f'{self.cli} requires an explicit model name'
        if self.cli == 'acp' and (effort not in ('default', 'low') or executor.get('reasoning')):
            return 'acp does not support reasoning overrides; use effort "default"'
        if self.cli == 'codex' and effort not in CODEX_EFFORTS:
            return 'codex requires a supported reasoning effort'
        if self.cli == 'antigravity':
            if effort not in AGY_EFFORTS:
                return 'antigravity requires a supported reasoning effort'
            if executor.get('reasoning'):
                return 'antigravity does not support reasoning overrides'
        if self.cli == 'opencode':
            if effort not in OPENCODE_EFFORTS:
                return 'opencode requires a supported reasoning effort'
            if executor.get('reasoning'):
                return 'opencode does not support reasoning overrides'
        if self.cli == 'grok' and (not effort or effort.startswith('-') or any(ch.isspace() for ch in effort)):
            return 'grok requires a reasoning effort value'

    def _supervisor_policy(self, spec, restricted):
        if not restricted or spec.get('origin') == 'event' or self.store is None or not spec.get('bot_id'):
            return (), False
        try:
            bot = self.store.get_bot(spec['bot_id'])
            defn = self.store._session_bot_definition(spec, bot)
        except (StoreError, store_sqlite.sqlite3.Error, ValueError, KeyError, TypeError):
            return (), False
        if not isinstance(defn, dict) or defn.get('trust') != 'owner':
            return (), False
        raw_mcps = defn.get('allowed_mcps') or ()
        if not isinstance(raw_mcps, (list, tuple)):
            raw_mcps = ()
        return tuple(raw_mcps), bool(defn.get('allow_slash_commands', False))

    def _session(self, spec, executor, *, native=None, resource=None, fresh=False):
        if spec.get('origin') == 'event':
            raise Refused('external event sessions cannot use this connector')
        reason = self.unavailable_reason() or self.executor_error(executor)
        if reason:
            raise Refused(reason)
        path = workspace_directory(self.workspace, spec['workdir'])
        effort = executor['effort']
        if self.cli == 'acp' or effort == 'default':
            effort = None
        restricted = self._restricted(spec)
        allowed_mcps, allow_slash_commands = self._supervisor_policy(spec, restricted)
        session = Session(
            spec['id'], str(path), resource, native, fresh=fresh,
            model=executor['model'], effort=effort, restricted=restricted,
            allowed_mcps=allowed_mcps, allow_slash_commands=allow_slash_commands,
        )
        return session

    def start(self, spec, executor):
        # Grok accepts an explicit fresh id. Publish it only after the CLI confirms it.
        fresh = self.cli == 'grok'
        self.sessions[spec['id']] = self._session(
            spec, executor, native=str(uuid.uuid4()) if fresh else None, fresh=fresh)

    def resume(self, old, new, executor):
        # The backend consumed human proof and checked the durable stop gate.
        gate = self.driver.gate
        resource = gate.status(old['id'])['resource_id']
        with gate.lock:
            previous = gate.turns.get(resource)
            if previous and not (previous.drained.is_set() and previous.stopped):
                raise Refused('the previous process may still write')
            session = self._session(new, executor, native=old['cli_session_id'], resource=resource)
            gate.turns.pop(resource, None)
            self.sessions.pop(old['id'], None)
            self.sessions[new['id']] = session

    def send(self, turn, text):
        if turn.session['origin'] == 'event':
            return turn.finish('failed', {'code': 'EXTERNAL_ISOLATION_UNAVAILABLE'})
        session = self.sessions.get(turn.session['id'])
        if session is None:
            return turn.finish('failed', {'code': 'SESSION_NOT_STARTED'})
        gate = self.driver.gate
        with gate.lock, ExitStack() as pending:
            options = {}
            if session.restricted:
                callback = turn.environment()
                workspace_read = callback.get(WORKSPACE_READ_ENV) == '1'
                plan, reason = self._supervisor_launch(
                    fresh=True,
                    allowed_mcps=session.allowed_mcps,
                    allow_slash_commands=session.allow_slash_commands,
                    workspace_read=workspace_read,
                )
                if plan is None or reason:
                    return turn.finish('failed', {'code': 'CONNECTOR_NOT_CONFIGURED',
                                                  'cli': self.cli, 'reason': reason})
                pending.callback(plan.env.cleanup)
                # Keep the callback off the long-lived Session and the outer process.
                try:
                    options['mcp_servers'] = supervisor_mcp_servers(callback, workspace_read=workspace_read)
                except ValueError:
                    return turn.finish('failed', {'code': 'CONNECTOR_NOT_CONFIGURED', 'cli': self.cli,
                                                  'reason': 'OpenCode 主管回调凭据不完整。'})
                options['restricted_env'] = plan.env
            else:
                session.env = turn.environment()
            gate.closing = turn.backend.closing
            if not turn.writable():
                return ClaudeCode._never_started(turn)
            if session.resource_id is None:
                session.resource_id = gate.status(session.id)['resource_id']
            if session.restricted:
                command = plan.command
            else:
                command, reason, codex_task_timing = self.probe.launch_info()
                if reason:
                    return turn.finish('failed', {'code': 'CONNECTOR_NOT_CONFIGURED',
                                                  'cli': self.cli, 'reason': reason})
            def persist_native(session_id, native_id):
                # Readers can outlive their pumps. Check shutdown under the
                # same lock that protects the ledger before reading or writing it.
                with gate.lock:
                    if gate.closing.is_set():
                        raise ConnectorError('LEASE_CHECK_FAILED')
                    self._persist_native(session_id, native_id)

            session._persist_native = persist_native
            self.driver.command = command
            if self.cli == "codex":
                session.codex_task_timing = codex_task_timing
            guard = rerun_input_guard(turn)
            if guard is not None:
                session._rerun_input_guard = guard
                turn._rerun_async_input = True
            images = None
            try:
                if vars(turn).get('images'):
                    images = options['images'] = ImageInput(turn, session, command)
                handle = self.driver.send(session, turn.id, text, lease_id=turn.handle[0],
                                          generation=turn.handle[1], principal=turn.principal, **options)
                if session.restricted and handle.process is not None:
                    pending.pop_all()  # The ACP reader owns cleanup until the process drains.
            except (ConnectorError, ValueError) as exc:
                if vars(turn).get('images'):
                    if images is not None:
                        images.cleanup()
                    return turn.image_delivery('rejected', getattr(exc, 'reason', None))
                return turn.finish('failed', {'code': getattr(exc, 'code', 'INVALID_REQUEST')})
            finally:
                if guard is not None:
                    del session._rerun_input_guard
        recorded = record_process(turn.backend, turn.id, handle.process)
        if guard is not None and not recorded:
            # The process may already exist; never mistake missing identity for
            # proof of either delivery or a safe retry.
            guard.identity_unverified = True
            turn.finish('unknown', {'code': 'PROCESS_IDENTITY_UNAVAILABLE'}, precollect_unknown_artifacts=True)
        start_pump(turn, handle, ClaudeCode._pump, bind_native=True)

    def interrupt(self, turn):
        session = self.sessions.get(turn.session['id'])
        with self.driver.gate.lock:
            current = session.turn if session else None
            if current is None or current.id != turn.id:
                turn.stopped('execution_stopped', {'code': 'NOT_STARTED', 'started': False})
                return
            if current.drained.is_set():
                raise InterruptNotDispatched('CONFLICT')
            try:
                require_delivery = self.cli in ('acp', 'opencode') and getattr(turn, 'require_interrupt_delivery', False)
                options = {'require_delivery': True} if require_delivery else {}
                self.driver.interrupt(session, lease_id=turn.handle[0], generation=turn.handle[1],
                                      principal=turn.principal, **options)
            except ConnectorError as exc:
                raise InterruptNotDispatched(exc.code) from exc


def production_connectors(store, workspace, claude_command):
    recover_copies(Path(store.path).parent)
    default_triage = claude_command is None
    if default_triage or list(claude_command) == ['claude']:
        claude_command = _command('claude', '.local/bin')
    return {
        'claude-code': ClaudeCode(store, workspace, command=claude_command,
                                 default_triage=default_triage,
                                 allowed_tools=('Bash(anpai:*)',), check_executable=True,
                                 turn_timeout=PRODUCTION_TURN_TIMEOUT,
                                 idle_timeout=PRODUCTION_IDLE_TIMEOUT),
        'acp': NativeCLI('acp', 'kimi', ACPConnector(LeaseGate(store.lease_status),
                        model='kimi-code/kimi-for-coding',
                        turn_timeout=PRODUCTION_TURN_TIMEOUT,
                        idle_timeout=PRODUCTION_IDLE_TIMEOUT), workspace, directory='.kimi-code/bin',
                         persist_native=store.bind_native_session),
        'codex': NativeCLI('codex', 'codex', CodexConnector(
                          LeaseGate(store.lease_status), turn_timeout=PRODUCTION_TURN_TIMEOUT,
                          idle_timeout=PRODUCTION_IDLE_TIMEOUT),
                          workspace, directory='.local/bin', persist_native=store.bind_native_session),
        'antigravity': NativeCLI('antigravity', 'agy', AgyConnector(
            LeaseGate(store.lease_status), turn_timeout=PRODUCTION_TURN_TIMEOUT,
            idle_timeout=PRODUCTION_IDLE_TIMEOUT),
            workspace, directory='.local/bin', persist_native=store.bind_native_session),
        'grok': NativeCLI('grok', 'grok', GrokConnector(GrokLeaseGate(store.lease_status),
                         model='grok-4.7', turn_timeout=PRODUCTION_TURN_TIMEOUT,
                         idle_timeout=PRODUCTION_IDLE_TIMEOUT), workspace, directory='.grok/bin',
                          persist_native=store.bind_native_session),
        'opencode': NativeCLI('opencode', 'opencode', ACPConnector(
            LeaseGate(store.lease_status), command=('opencode',), model='jwipc/deepseek-v4.1-flash',
            turn_timeout=PRODUCTION_TURN_TIMEOUT, idle_timeout=PRODUCTION_IDLE_TIMEOUT,
            resource_namespace='opencode', env_cli='opencode', model_mode='config_option',
            mode_id='build', supported_efforts=OPENCODE_EFFORTS,
            capabilities=dict(resume=True, stream_json=True, interrupt=True, usage=True,
                              json_schema=None, sandbox='unknown', native_resume_exclusive=None,
                              plan_mode_read_only=None, tool_policy=None, service_lease_required=True)),
            workspace, directory='.opencode/bin', persist_native=store.bind_native_session,
            store=store, supervisor_probe=OpenCodeSupervisorProbe()),
    }
