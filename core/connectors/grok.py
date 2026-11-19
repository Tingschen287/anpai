"""Grok headless adapter; no authentication/configuration file access.

Grok's non-interactive mode is a single prompt per process. It does not read a prompt
from piped stdin, so ``--prompt-file`` names a private FIFO. The service supplies
the prompt only while the lease remains valid. Output is streaming-json.

The service still owns leases, persistence and human identity. This adapter only
translates Grok's NDJSON events into the same events as ClaudeConnector.
"""
from dataclasses import dataclass
import errno
import json
import os
import selectors
import signal
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from ._environment import child_environment
from .claude import ConnectorError, LeaseGate, Session, Turn
from ._process import ProcessLifecycle


class GrokLeaseGate(LeaseGate):
    """Same fencing as Claude's gate, with its own native-resource namespace."""

    def bind(self, native_id, resource):
        key = ("grok", native_id)
        if self.native_resources.setdefault(key, resource) != resource:
            raise ConnectorError("CONFLICT")


@dataclass
class _Prompt:
    path: str
    directory: str
    data: bytes
    fd: int | None = None
    sent: int = 0


class GrokConnector(ProcessLifecycle):
    interrupt_exit_codes = (130, -signal.SIGINT)
    external_isolation = 'none'
    capabilities = dict(resume=True, stream_json=True, interrupt=True,
                        json_schema=None, sandbox="unknown",
                        native_resume_exclusive=None, plan_mode_read_only=None,
                        service_lease_required=True)

    # --permission-mode default is deliberately explicit: it stops a user config from
    # silently turning on bypassPermissions. --always-approve/--yolo are never passed.
    def __init__(self, gate, *, model=None, command=("grok",), effort=None,
                 trust_folder=False, turn_timeout=300, cancel_timeout=10):
        if not command or not isinstance(model, str) or not model or turn_timeout <= 0 \
                or cancel_timeout <= 0:
            raise ValueError("command, explicit model and positive timeouts required")
        self.gate, self.command, self.model = gate, tuple(command), model
        self.effort = effort
        # ``--trust`` records the folder in ~/.grok/trusted_folders.toml. Only the owner
        # may grant it; the service must not flip this for an unknown checkout.
        self.trust_folder = bool(trust_folder)
        self.turn_timeout, self.cancel_timeout = turn_timeout, cancel_timeout
        self._pending_prompts = []

    def start(self, session_id, workdir, *, lease_id, generation, principal):
        with self.gate.hold(session_id, lease_id, generation, principal) as resource:
            if not session_id or not os.path.isdir(workdir):
                raise ValueError("session id and existing workdir required")
            return Session(session_id, str(Path(workdir).resolve()), resource)

    def _check(self, session, resource):
        if session.resource_id != resource:
            raise ConnectorError("CONFLICT")
        if session.native_id:
            self.gate.bind(session.native_id, resource)

    def _write_prompt(self, text):
        """Create an empty 0600 FIFO inside a private directory, never a prefilled file."""
        data = text.encode("utf-8")
        directory = tempfile.mkdtemp(prefix="anpai-grok-")
        path = os.path.join(directory, "prompt")
        try:
            os.mkfifo(path, 0o600)
        except BaseException:
            os.rmdir(directory)
            raise
        return _Prompt(path, directory, data)

    @staticmethod
    def _session_created(session):
        """Grok's native per-workdir journal proves this UUID exists."""
        try:
            if str(uuid.UUID(session.native_id)) != session.native_id:
                return False
            home = session.env.get("GROK_HOME", os.environ.get("GROK_HOME"))
            if not home:
                user_home = session.env.get("HOME", os.environ.get("HOME", str(Path.home())))
                home = str(Path(user_home) / ".grok")
            workspace = Path(home) / "sessions" / quote(session.workdir, safe="")
            directory = workspace / session.native_id
            if workspace.is_symlink() or directory.is_symlink():
                return False
            for name in ("events.jsonl", "updates.jsonl", "chat_history.jsonl"):
                journal = directory / name
                if not journal.is_symlink() and journal.is_file():
                    info = journal.stat()
                    if info.st_nlink == 1 and info.st_size > 0:
                        return True
            return False
        except (OSError, TypeError, ValueError):
            return False

    def send(self, session, turn_id, text, *, lease_id, generation, principal):
        if not turn_id or not isinstance(text, str) or not text:
            raise ValueError("turn id and nonempty text required")
        prompt = None
        with self.gate.hold(session.id, lease_id, generation, principal, session.resource_id) as resource:
            self._retire_pending_prompts()
            self._check(session, resource)
            old = self.gate.turns.get(resource)
            if (session.state != "idle" or
                    (old and (not old.drained.is_set() or old.state == "unknown"))):
                raise ConnectorError("TURN_STOP_UNCONFIRMED")
            if old and old.id == turn_id:
                raise ConnectorError("CONFLICT")
            if old and session.fresh:
                if not self._session_created(session):
                    # The UUID may exist even if its confirmation is unavailable.
                    raise ConnectorError("SESSION_START_UNCONFIRMED")
                session.fresh = False
            turn = Turn(turn_id, session, lease_id=lease_id, generation=generation, principal=principal)
            self.gate.turns[resource] = session.turn = turn
            session.state = "busy"
            try:
                prompt = self._write_prompt(text)
            except (OSError, UnicodeError):
                self._unknown(turn, "prompt_failed")
                turn.stopped = True
                turn.drained.set()
                turn.events.put(None)
                return turn
            # Grok emits its native id only in the final end record, which may
            # never arrive after an interrupt. Choose it before the first launch.
            if session.native_id is None:
                session.native_id, session.fresh = str(uuid.uuid4()), True
                self.gate.bind(session.native_id, resource)
            # ``--prompt-file`` triggers headless mode just like -p, but keeps the prompt
            # out of argv (visible in ps) and out of shell interpolation.
            argv = [*self.command, "--output-format", "streaming-json",
                    "--prompt-file", prompt.path,
                    "--model", session.model or self.model,
                    "--permission-mode", "default"]
            effort = session.effort or self.effort
            if effort:
                argv += ["--reasoning-effort", effort]
            if self.trust_folder:
                argv.append("--trust")
            if session.native_id:
                argv += ["--session-id" if session.fresh else "--resume", session.native_id]
            env = child_environment("grok", session.env)
            try:
                # Prompt is a file, never stdin or an argument. Stderr is drained only.
                turn.process = subprocess.Popen(argv, cwd=session.workdir, env=env,
                                                stdin=subprocess.DEVNULL,
                                                stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE,
                                                start_new_session=True)
                try:
                    turn.root_identity = self._process_info(turn.process.pid)
                except Exception:
                    turn.root_identity = None
            except (OSError, ValueError):
                self._discard(prompt)
                self._unknown(turn, "spawn_failed")
                turn.stopped = True
                turn.drained.set()
                turn.events.put(None)
                return turn
            threading.Thread(target=self._run, args=(turn, prompt), daemon=True).start()
            return turn

    def interrupt(self, session, *, lease_id, generation, principal):
        with self.gate.hold(session.id, lease_id, generation, principal, session.resource_id) as resource:
            self._check(session, resource)
            turn = session.turn
            if not turn or turn.state not in ("running", "cancel_pending"):
                raise ConnectorError("CONFLICT")
            self._interrupt_process(turn, (lease_id, generation, principal))
            return turn

    def resume(self, previous, session_id, *, lease_id, generation, principal,
               confirmed=False, stop_verified=False):
        # confirmed is a trusted service decision AFTER consuming human proof.
        with self.gate.hold(session_id, lease_id, generation, principal, previous.resource_id) as resource:
            self._check(previous, resource)
            if (not confirmed or session_id == previous.id or not previous.native_id):
                raise ConnectorError("CONFLICT")
            old = self.gate.turns.get(resource)
            if old:
                if not old.drained.is_set() or not old.stopped:
                    raise ConnectorError("TURN_STOP_UNCONFIRMED")
            elif not stop_verified:
                # Recovery after service restart requires external stop evidence.
                raise ConnectorError("TURN_STOP_UNCONFIRMED")
            self.gate.turns.pop(resource, None)
            if previous.state != "unknown":
                previous.state = "ended"
            return Session(session_id, previous.workdir, resource, previous.native_id)

    def _emit(self, turn, kind, payload):
        late = turn.cancel_at is not None or turn.state not in ("running", "cancel_pending")
        data = dict(session_id=turn.session.id, turn_id=turn.id, late=late)
        if kind == "text":
            if not payload:
                return
            data.update(chunk=payload, offset=turn.offset)
            turn.offset += len(payload.encode("utf-8"))
            event_type = "session.output"
        else:
            data.update(kind=kind, payload=payload)
            event_type = "session.turn_event"
        turn.events.put(dict(type=event_type, data=data))

    def _unknown(self, turn, reason):
        if not turn.unknown_reported:
            self._emit(turn, "error", dict(code=reason, state="unknown"))
            turn.unknown_reported = True
        turn.state = turn.session.state = "unknown"

    @staticmethod
    def _usage(raw):
        usage = raw.get("usage") or {}
        if not isinstance(usage, dict):
            raise ValueError("invalid usage")
        values = {}
        for name in ("input_tokens", "output_tokens", "cache_read_input_tokens",
                     "cache_creation_input_tokens"):
            value = usage.get(name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("invalid usage")
            values[name] = value
        return values

    def _map(self, turn, raw):
        if not isinstance(raw, dict):
            raise ValueError("invalid record")
        kind = raw.get("type")
        for key in ("sessionId", "session_id"):
            if key in raw and turn.session.native_id and raw[key] != turn.session.native_id:
                raise ValueError("native id changed")
        # A model/tool event proves the explicitly named session accepted this
        # prompt, even if SIGINT prevents Grok from emitting its final end line.
        # The next turn must resume that session instead of creating it again.
        if (turn.session.native_id and turn.session.fresh and
                kind in ("text", "thought", "tool_call", "usage")):
            turn.session.fresh = False
        if kind == "text":
            data = raw.get("data")
            if not isinstance(data, str):
                raise ValueError("invalid text")
            self._emit(turn, "text", data)
        elif kind == "tool_call":
            self._emit(turn, "tool_call", raw)
        elif kind == "tool_call_update":
            if raw.get("status") in ("completed", "failed", "cancelled"):
                self._emit(turn, "tool_result", raw)
        elif kind == "end":
            native = raw.get("sessionId")
            if not isinstance(native, str) or not native:
                raise ValueError("end without native session id")
            if turn.session.native_id and native != turn.session.native_id:
                raise ValueError("native id changed")
            self.gate.bind(native, turn.session.resource_id)
            turn.session.native_id, turn.session.fresh = native, False
            stop = raw.get("stopReason")
            if not isinstance(stop, str) or not stop:
                raise ValueError("end without stop reason")
            usage = self._usage(raw)
            # The receipt's input_tokens is uncached only. Cache buckets are reported
            # separately in the terminal payload, never folded into input_tokens.
            self._emit(turn, "usage", dict(input_tokens=usage["input_tokens"],
                                           output_tokens=usage["output_tokens"],
                                           context_used=None, context_size=None))
            if turn.cancel_at:
                state = "interrupted" if stop == "cancelled" else "unknown"
            else:
                state = "failed" if stop == "cancelled" else "succeeded"
            terminal = not turn.result_seen or turn.state == "unknown"
            payload = dict(state=state, stop_reason=stop,
                           num_turns=raw.get("num_turns"),
                           cache_read_input_tokens=usage["cache_read_input_tokens"],
                           cache_creation_input_tokens=usage["cache_creation_input_tokens"],
                           usage_is_incomplete=raw.get("usage_is_incomplete"))
            if terminal:
                self._emit(turn, "done" if state == "succeeded" else "error", payload)
            if not turn.result_seen and turn.state != "unknown":
                if turn.cancel_at is None:
                    turn.result_state = state
                else:
                    turn.state = state
            turn.result_seen = True
        elif kind == "error":
            if turn.cancel_at:
                # Not a cancel receipt: keep waiting for the end line. Without one the
                # turn still ends unknown, and a late end.cancelled can still be the receipt.
                self._emit(turn, "error", dict(state="unknown", code="grok_error"))
            else:
                state = "failed"
                terminal = not turn.result_seen or turn.state == "unknown"
                if not turn.result_seen and turn.state != "unknown":
                    turn.result_state = state
                if terminal:
                    self._emit(turn, "error", dict(state=state, code="grok_error"))
                turn.result_seen = True
        # thought/plan/available_commands/usage/auto_compact_* are not body or receipt.

    @staticmethod
    def _discard(prompt):
        if prompt.fd is not None:
            os.close(prompt.fd)
        try:
            os.unlink(prompt.path)
            os.rmdir(prompt.directory)
        except OSError:
            pass

    def _retire_pending_prompts(self):
        # Called under the gate lock. Uncertain readers keep their descriptor.
        pending = []
        for turn, prompt in self._pending_prompts:
            try:
                if self._no_fifo_readers(prompt):
                    self._discard(prompt)
                    continue
                if turn.cancel_at is not None and turn.process.poll() is not None:
                    alive, issue = self._inspect_stop(turn)
                    if not alive and issue is None:
                        self._discard(prompt)
                        continue
            except Exception:
                pass
            pending.append((turn, prompt))
        self._pending_prompts = pending

    @staticmethod
    def _no_fifo_readers(prompt):
        try:
            # An empty write cannot deliver another byte. EPIPE proves that
            # all FIFO readers have closed; a successful write proves nothing.
            os.write(prompt.fd, b"")
        except BrokenPipeError:
            return True
        except OSError:
            pass
        return False

    def _discard_after_exit(self, turn, prompt):
        # The root can exit while a descendant still holds the read end. EOF
        # would make the prefix look like a complete prompt to that reader.
        if (prompt.fd is None or (turn.cancel_at is not None and turn.stopped)
                or self._no_fifo_readers(prompt)):
            self._discard(prompt)
            return
        with self.gate.lock:
            self._pending_prompts.append((turn, prompt))
            # Even a successful root exit is insufficient when a partial
            # prompt may still be held by an inherited reader.
            turn.stopped = False
            self._unknown(turn, "prompt_delivery_unconfirmed")

        def retire_briefly():
            for _ in range(40):
                time.sleep(.05)
                with self.gate.lock:
                    self._retire_pending_prompts()
                    if not any(item[1] is prompt for item in self._pending_prompts):
                        return

        threading.Thread(target=retire_briefly, daemon=True).start()

    def _run(self, turn, prompt):
        proc, pending = turn.process, bytearray()
        started = time.monotonic()
        failure = None
        cleaned, cleanup_time = False, 0.0
        next_sample, detached = started + 1.0, set()
        delivery_cancelled = False
        try:
            with selectors.DefaultSelector() as selector:
                for stream in (proc.stdout, proc.stderr):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ)
                while selector.get_map() or self._poll(turn) is None:
                    finished, cleaned, cleanup_time, next_sample = self._advance_lifecycle(
                        turn, selector, cleaned, cleanup_time, next_sample, detached)
                    if finished:
                        break
                    now = time.monotonic()
                    if turn.cancel_at is not None and now - turn.cancel_at - cleanup_time > self.cancel_timeout:
                        failure = "interrupt_timeout"
                        break
                    if now - started > self.turn_timeout:
                        failure = "receipt_timeout" if not turn.result_seen else "drain_timeout"
                        break
                    if turn.cancel_at is not None:
                        delivery_cancelled = True
                    if not delivery_cancelled and prompt.sent < len(prompt.data):
                        if prompt.fd is None:
                            try:
                                prompt.fd = os.open(prompt.path, os.O_WRONLY | os.O_NONBLOCK)
                            except OSError as error:
                                if error.errno != errno.ENXIO:  # CLI has not opened the FIFO yet
                                    raise
                        if prompt.fd is not None:
                            try:
                                prompt.sent += self.gate.write(turn, prompt.fd,
                                    prompt.data[prompt.sent:prompt.sent + 65536], check_running=True)
                            except ConnectorError as error:
                                if error.code != "INPUT_CANCELLED" or turn.cancel_at is None:
                                    raise
                                delivery_cancelled = True
                            except BlockingIOError:
                                pass
                            if prompt.sent == len(prompt.data):
                                os.close(prompt.fd)
                                prompt.fd = None  # EOF lets the CLI finish reading
                    if not selector.get_map():
                        time.sleep(.05)
                        continue
                    for key, _ in selector.select(.05):
                        stream = key.fileobj
                        chunk = os.read(stream.fileno(), 65536)
                        if not chunk:
                            selector.unregister(stream)
                            continue
                        if stream is proc.stderr:
                            continue  # Drain but never log raw diagnostics/credentials.
                        pending.extend(chunk)
                        while b"\n" in pending:
                            line, _, rest = pending.partition(b"\n")
                            pending = bytearray(rest)
                            if len(line) > 1024 * 1024:
                                raise ValueError("oversize record")
                            if line.strip():
                                with self.gate.lock:
                                    self._map(turn, json.loads(line))
                        if len(pending) > 1024 * 1024:
                            raise ValueError("oversize record")
                if pending.strip() and not failure:
                    with self.gate.lock:
                        self._map(turn, json.loads(pending))
        except ConnectorError as error:
            failure = error.code
        except Exception:
            failure = "invalid_stream"
        finally:
            self._finish_lifecycle(turn, (proc.stdout, proc.stderr), failure, cleaned, detached,
                                   after_exit=lambda: self._discard_after_exit(turn, prompt))
