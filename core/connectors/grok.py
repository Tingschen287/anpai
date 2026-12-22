"""Grok headless adapter; no authentication/configuration file access.

Grok's non-interactive mode is a single prompt per process. It does not read a prompt
from piped stdin, so ``--prompt-file`` names the inherited read end of an anonymous
pipe. The service supplies the prompt only while the lease remains valid. The CLI version determines the output format.

The service still owns leases, persistence and human identity. This adapter only
translates Grok's NDJSON events into the same events as ClaudeConnector.
"""
from dataclasses import dataclass, field
import json
import os
import select
import selectors
import shutil
import signal
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote

from ._environment import child_environment
from .claude import ConnectorError, IdleTimeout, LeaseGate, Session, Turn
from .claude import DEFAULT_TURN_TIMEOUT
from ._process import ProcessLifecycle
from ._native import confirm_native
from ._timing import _native, _valid_number


_LEGACY_FORMAT = "streaming-json"
_MESSAGES_FORMAT = "streaming-messages-json"
# Exact version banners for the release with the verified Messages wire format.
_FORMAT_BY_VERSION = {
    b"grok 2.0.13": _MESSAGES_FORMAT,
    b"grok 2.0.13 (c886b8920efa, public 1.0.104) [unified]": _MESSAGES_FORMAT,
}
_FAILED_STOPS = frozenset({
    "refusal", "max_tokens", "max_turn_requests", "hook_blocked", "hook_stopped",
})
_ERROR_SUBTYPES = frozenset({
    "error_during_execution", "error_max_turns", "error_max_structured_output_retries",
})
_USAGE_BUCKETS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


class _RepeatedDuration(dict):
    """A decoded object containing more than one duration_ms field."""


def _messages_object(pairs):
    record = dict(pairs)
    if len(pairs) != len(record) and sum(key == "duration_ms" for key, _ in pairs) > 1:
        return _RepeatedDuration(record)
    return record


class GrokLeaseGate(LeaseGate):
    """Same fencing as Claude's gate, with its own native-resource namespace."""

    def bind(self, native_id, resource):
        key = ("grok", native_id)
        if self.native_resources.setdefault(key, resource) != resource:
            raise ConnectorError("CONFLICT")


@dataclass
class _Prompt:
    path: str
    data: bytes
    read_fd: int | None
    fd: int | None = None
    sent: int = 0


@dataclass
class _GrokTurn(Turn):
    output_format: str = _LEGACY_FORMAT
    tools: dict[str, bool] = field(default_factory=dict)
    assistant_ids: set[str] = field(default_factory=set)
    assistant_text: list[str] = field(default_factory=list)
    init_count: int = 0


class GrokConnector(ProcessLifecycle, IdleTimeout):
    image_input = True
    interrupt_exit_codes = (130, -signal.SIGINT)
    external_isolation = 'none'
    capabilities = dict(resume=True, stream_json=True, interrupt=True,
                        json_schema=None, sandbox="unknown",
                        native_resume_exclusive=None, plan_mode_read_only=None,
                        service_lease_required=True)

    # --permission-mode default is deliberately explicit: it stops a user config from
    # silently turning on bypassPermissions. --always-approve/--yolo are never passed.
    def __init__(self, gate, *, model=None, command=("grok",), effort=None,
                 trust_folder=False, turn_timeout=DEFAULT_TURN_TIMEOUT, cancel_timeout=10,
                 idle_timeout=None):
        if not command or not isinstance(model, str) or not model or turn_timeout <= 0 \
                or cancel_timeout <= 0:
            raise ValueError("command, explicit model and positive timeouts required")
        self.gate, self.command, self.model = gate, tuple(command), model
        self.effort = effort
        # ``--trust`` records the folder in ~/.grok/trusted_folders.toml. Only the owner
        # may grant it; the service must not flip this for an unknown checkout.
        self.trust_folder = bool(trust_folder)
        self.turn_timeout, self.cancel_timeout = turn_timeout, cancel_timeout
        self.idle_timeout = idle_timeout
        self._pending_prompts = []
        self._version_probe = None

    def _output_format(self, env):
        # The registry uses a single executable. Custom command wrappers stay
        # on the legacy protocol unless their executable itself is probed.
        if len(self.command) != 1:
            return _LEGACY_FORMAT
        executable = shutil.which(self.command[0], path=env.get("PATH", os.defpath))
        if not executable or not os.path.isabs(executable):
            return _LEGACY_FORMAT
        try:
            info = os.stat(executable)
            fingerprint = (executable, info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns)
            cached = self._version_probe
            if cached is not None and cached[0] == fingerprint and time.monotonic() < cached[1]:
                return cached[2]
            version = subprocess.run([executable, "--version"], env=child_environment("grok"),
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, timeout=2)
        except (OSError, ValueError, subprocess.TimeoutExpired):
            return _LEGACY_FORMAT
        output_format = _LEGACY_FORMAT
        if version.returncode == 0:
            output_format = _FORMAT_BY_VERSION.get(version.stdout.strip(), _LEGACY_FORMAT)
        self._version_probe = (fingerprint, time.monotonic() + 60, output_format)
        return output_format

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
        """Create an anonymous pipe; only its read descriptor is inherited."""
        data = text.encode("utf-8")
        read_fd, write_fd = os.pipe()
        try:
            os.set_blocking(write_fd, False)
        except BaseException:
            os.close(read_fd)
            os.close(write_fd)
            raise
        return _Prompt(f"/dev/fd/{read_fd}", data, read_fd, write_fd)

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

    def send(self, session, turn_id, text, *, lease_id, generation, principal, images=None):
        if images is not None and session.external:
            raise ConnectorError("EXTERNAL_ISOLATION_UNAVAILABLE")
        if not turn_id or not isinstance(text, str) or (not text and images is None):
            raise ValueError("turn id and text or images required")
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
                confirm_native(session, session.native_id)
            env = child_environment("grok", session.env)
            turn = _GrokTurn(turn_id, session, lease_id=lease_id, generation=generation, principal=principal,
                             output_format=self._output_format(env), images=images)
            turn._rerun_input_guard = getattr(session, '_rerun_input_guard', None)
            paths = images.paths() if images is not None else ()
            try:
                prompt = self._write_prompt(text)
            except (OSError, UnicodeError):
                self.gate.turns[resource] = session.turn = turn
                self._unknown(turn, "prompt_failed")
                turn.stopped = True
                turn.drained.set()
                turn.events.put(None)
                return turn
            try:
                if turn._rerun_input_guard is not None:
                    turn._rerun_input_guard.expect(len(prompt.data))
                if images is not None:
                    images.check_size(prompt.data)
                    images.check()  # Paths are readable before the first prompt write.
            except BaseException:
                self._discard(prompt)
                raise
            self.gate.turns[resource] = session.turn = turn
            session.state = "busy"
            # Choose the native id before launch so an interrupted first turn
            # can be resumed even if its terminal record never arrives.
            if session.native_id is None:
                session.native_id, session.fresh = str(uuid.uuid4()), True
                self.gate.bind(session.native_id, resource)
            # ``--prompt-file`` triggers headless mode just like -p, but keeps the prompt
            # out of argv (visible in ps) and out of shell interpolation.
            argv = [*self.command, "--output-format", turn.output_format,
                    "--prompt-file", prompt.path,
                    "--model", session.model or self.model,
                    "--permission-mode", "default"]
            for path in paths:
                argv.extend(("--image", path))
            effort = session.effort or self.effort
            if effort:
                argv += ["--reasoning-effort", effort]
            if self.trust_folder:
                argv.append("--trust")
            if session.native_id:
                argv += ["--session-id" if session.fresh else "--resume", session.native_id]
            try:
                # Prompt bytes stay out of argv. Stderr is drained only.
                turn.process = subprocess.Popen(argv, cwd=session.workdir, env=env,
                                                stdin=subprocess.DEVNULL,
                                                stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE,
                                                pass_fds=(prompt.read_fd,),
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
            try:
                threading.Thread(target=self._run, args=(turn, prompt), daemon=True).start()
            except Exception:
                proc = turn.process
                self._finish_lifecycle(
                    turn, (proc.stdout, proc.stderr), "thread_start_failed",
                    cleaned=False, detached=(), pending=None, map_record=None,
                    after_exit=lambda: self._discard(prompt),
                )
                if images is None:
                    raise
            return turn

    def interrupt(self, session, *, lease_id, generation, principal):
        with self.gate.hold(session.id, lease_id, generation, principal, session.resource_id) as resource:
            self._check(session, resource)
            turn = session.turn
            if not turn or turn.state not in ("running", "cancel_pending"):
                raise ConnectorError("CONFLICT")
            self._interrupt_process(turn, (lease_id, generation, principal))
            turn.native_timing = None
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
        turn.native_timing = None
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
        for name in _USAGE_BUCKETS:
            value = usage.get(name)
            if value is not None and (type(value) is not int or value < 0):
                raise ValueError("invalid usage")
            values[name] = value
        return values

    def _map(self, turn, raw):
        if not isinstance(raw, dict):
            raise ValueError("invalid record")
        kind = raw.get("type")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("invalid record type")
        messages = getattr(turn, "output_format", _LEGACY_FORMAT) == _MESSAGES_FORMAT
        if messages and raw.get("parent_tool_use_id") is not None:
            return  # A child frame cannot contribute text, tools, spend or a main result.
        for key in ("sessionId", "session_id"):
            if key in raw and turn.session.native_id and raw[key] != turn.session.native_id:
                raise ValueError("native id changed")
        if messages:
            self._map_messages(turn, raw, kind)
        else:
            self._map_legacy(turn, raw, kind)

    def _tool(self, turn, kind, payload):
        call_id = payload.get("toolCallId")
        if not isinstance(call_id, str) or not call_id:
            return
        if kind == "tool_call" and call_id not in turn.tools:
            turn.tools[call_id] = False
            self._emit(turn, kind, payload)
        elif kind == "tool_result" and turn.tools.get(call_id) is False:
            turn.tools[call_id] = True
            self._emit(turn, kind, payload)

    def _emit_usage(self, turn, usage):
        self._emit(turn, "usage", dict(input_tokens=usage["input_tokens"],
                                       output_tokens=usage["output_tokens"],
                                       context_used=None, context_size=None))

    def _receipt(self, turn, raw, state, stop, usage, *, report_usage=True):
        if report_usage:
            self._emit_usage(turn, usage)
        terminal = (not turn.result_seen or turn.state == "unknown" or
                    (turn.cancel_at is not None and turn.result_state == "unknown"))
        if terminal:
            payload = dict(state=state, stop_reason=stop, num_turns=raw.get("num_turns"),
                           cache_read_input_tokens=usage["cache_read_input_tokens"],
                           cache_creation_input_tokens=usage["cache_creation_input_tokens"],
                           usage_is_incomplete=raw.get("usage_is_incomplete"))
            self._emit(turn, "done" if state == "succeeded" else "error", payload)
        if not turn.result_seen and turn.state != "unknown":
            turn.result_state = state
        turn.result_seen = True

    def _map_legacy(self, turn, raw, kind):
        if kind == "text" and not isinstance(raw.get("data"), str):
            raise ValueError("invalid text")
        # A model/tool event proves the explicitly named session accepted this
        # prompt, even if SIGINT prevents Grok from emitting its final end line.
        # The next turn must resume that session instead of creating it again.
        if (turn.session.native_id and turn.session.fresh and
                kind in ("text", "thought", "tool_call", "usage")):
            confirm_native(turn.session, turn.session.native_id)
        if kind == "text":
            self._emit(turn, "text", raw["data"])
        elif kind == "tool_call":
            self._tool(turn, "tool_call", raw)
        elif kind == "tool_call_update":
            if raw.get("status") in ("completed", "failed", "cancelled"):
                self._tool(turn, "tool_result", raw)
        elif kind == "end":
            native = raw.get("sessionId")
            if not isinstance(native, str) or not native:
                raise ValueError("end without native session id")
            if turn.session.native_id and native != turn.session.native_id:
                raise ValueError("native id changed")
            self.gate.bind(native, turn.session.resource_id)
            confirm_native(turn.session, native)
            stop = raw.get("stopReason")
            if not isinstance(stop, str) or not stop:
                raise ValueError("end without stop reason")
            usage = self._usage(raw)
            if stop not in ("end_turn", "cancelled") and stop not in _FAILED_STOPS:
                self._emit_usage(turn, usage)
                raise ConnectorError("unknown_stop_reason")
            if turn.cancel_at is not None:
                state = "interrupted" if stop == "cancelled" else "unknown"
            else:
                state = "succeeded" if stop == "end_turn" else "failed"
            self._receipt(turn, raw, state, stop, usage)
        elif kind == "error":
            if (turn.images is not None and not turn.result_seen
                    and turn.cancel_at is None and raw.get("code") == "unsupported_image"):
                turn.images.reject()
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

    def _map_messages(self, turn, raw, kind):
        # We ask for completed messages. Optional partial frames describe the
        # same blocks and would replay their text and tools.
        if kind == "system" and raw.get("subtype") == "init":
            self._bind_message_session(turn, raw)
            turn.init_count += 1
            turn.native_timing = None  # A second init compromises timing attribution.
        elif kind == "result":
            self._messages_result(turn, raw)
        elif kind in ("assistant", "user") and turn.result_key is None:
            self._bind_message_session(turn, raw)
            self._messages_content(turn, raw.get("message"), kind)

    def _bind_message_session(self, turn, raw):
        native = raw.get("session_id")
        if not native or native != turn.session.native_id:
            raise ValueError("missing or mismatched Messages session")
        self.gate.bind(native, turn.session.resource_id)
        confirm_native(turn.session, native)

    def _messages_content(self, turn, message, role):
        if not isinstance(message, dict) or message.get("role") != role:
            raise ValueError("invalid message")
        content = message.get("content")
        if not isinstance(content, list):
            raise ValueError("invalid message content")
        if role == "assistant":
            # The envelope UUID is freshly generated for each emitted line.
            # The assistant message id identifies a repeated complete frame.
            message_id = message.get("id")
            if not isinstance(message_id, str) or not message_id:
                raise ValueError("missing assistant message id")
            if message_id in turn.assistant_ids:
                return
            turn.assistant_ids.add(message_id)
        response_text = []
        for block in content:
            if not isinstance(block, dict):
                raise ValueError("invalid message block")
            kind = block.get("type")
            if role == "assistant" and kind == "text":
                text = block.get("text")
                if not isinstance(text, str):
                    raise ValueError("invalid text")
                response_text.append(text)
                self._emit(turn, "text", text)
            elif role == "assistant" and kind in ("tool_use", "server_tool_use"):
                name, inputs = block.get("name"), block.get("input")
                if not isinstance(name, str) or not isinstance(inputs, dict):
                    raise ValueError("invalid tool call")
                self._tool(turn, "tool_call", dict(toolCallId=block.get("id"), toolName=name,
                                                  status="in_progress", rawInput=inputs))
            elif (role, kind) in (("user", "tool_result"), ("assistant", "web_search_tool_result")):
                output = block.get("content")
                failed = block.get("is_error") is True
                if isinstance(output, dict):
                    failed = failed or output.get("type") == "web_search_tool_result_error"
                    output = output.get("error_code")
                elif isinstance(output, list):
                    # Only presentation fields go to history. Image blocks are
                    # model input and can contain base64-encoded local files.
                    output = [{k: item[k] for k in ("type", "text", "title", "url") if k in item}
                              for item in output if isinstance(item, dict)
                              and item.get("type") in ("text", "web_search_result")]
                self._tool(turn, "tool_result", dict(toolCallId=block.get("tool_use_id"),
                          status="failed" if failed else "completed", rawOutput=output))
        if text := "".join(response_text):
            turn.assistant_text.append(text)

    def _messages_result(self, turn, raw):
        self._bind_message_session(turn, raw)
        subtype, stop, is_error = raw.get("subtype"), raw.get("stop_reason"), raw.get("is_error")
        if stop is not None and not isinstance(stop, str):
            raise ValueError("invalid Messages stop reason")
        if is_error is False and subtype == "success" and (stop == "end_turn" or stop in _FAILED_STOPS):
            state = "succeeded" if stop == "end_turn" else "failed"
        elif (is_error is True and isinstance(subtype, str) and subtype in _ERROR_SUBTYPES
              and (stop in (None, "end_turn", "cancelled") or stop in _FAILED_STOPS)):
            state = "failed"
        else:
            raise ConnectorError("unknown_stop_reason")
        if turn.cancel_at is not None:
            state = "interrupted" if stop == "cancelled" else "unknown"

        key = (subtype, stop, is_error)
        prior = turn.result_key
        if prior is not None:
            # Even matching receipts cannot establish a unique timing sample.
            turn.native_timing = None
            if turn.cancel_at is None and prior != key:
                raise ConnectorError("conflicting_result")
            if state != "interrupted" or turn.result_state == "interrupted":
                return
        error = raw.get("error")
        if (turn.images is not None and state == "failed" and is_error
                and isinstance(error, dict) and error.get("code") == "unsupported_image"):
            turn.images.reject()
        usage = self._usage(raw)
        incomplete = raw.get("usage_is_incomplete")
        if not any(usage.values()):
            # Messages uses zero placeholders when its aggregate ledger is absent.
            usage = dict.fromkeys(_USAGE_BUCKETS)
            incomplete = True
        if stop == "cancelled":
            incomplete = True
        summary = {}
        num_turns = raw.get("num_turns")
        if type(num_turns) is int and num_turns >= 0:
            summary["num_turns"] = num_turns
        if type(incomplete) is bool:
            summary["usage_is_incomplete"] = incomplete
        final_text = raw.get("result")
        if state == "succeeded" and isinstance(final_text, str) and final_text:
            # The result may repeat the full transcript or its last response.
            # Preserve a final answer sent only on the result, even after tools.
            streamed = "".join(turn.assistant_text)
            if final_text.startswith(streamed):
                final_text = final_text[len(streamed):]
            elif turn.assistant_text:
                final_text = final_text.removeprefix(turn.assistant_text[-1])
            self._emit(turn, "text", final_text)
        self._receipt(turn, summary, state, stop, usage, report_usage=prior is None)
        turn.result_key = key
        if state == "interrupted":
            turn.result_state = state
        duration = raw.get("duration_ms")
        if (prior is None and turn.init_count == 1 and state in ("succeeded", "failed")
                and not isinstance(raw, _RepeatedDuration) and _valid_number(duration)):
            turn.native_timing = _native(turn, duration)

    @staticmethod
    def _discard(prompt):
        for name in ("fd", "read_fd"):
            fd = getattr(prompt, name)
            if fd is not None:
                setattr(prompt, name, None)
                os.close(fd)

    def _retire_pending_prompts(self):
        # Called under the gate lock. Uncertain readers keep their descriptor.
        pending = []
        for turn, prompt in self._pending_prompts:
            try:
                if self._no_prompt_readers(prompt):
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
    def _no_prompt_readers(prompt):
        if prompt.fd is None:
            return False
        try:
            poller = select.poll()
            poller.register(prompt.fd, select.POLLOUT)
            events = poller.poll(0)
        except OSError:
            return False
        # Linux reports POLLERR and Darwin reports POLLHUP on the write end
        # of an anonymous pipe after its last reader closes.
        return bool(events and events[0][1] & (select.POLLERR | select.POLLHUP))

    def _discard_after_exit(self, turn, prompt):
        # The root can exit while a descendant still holds the read end. EOF
        # would make the prefix look like a complete prompt to that reader.
        if (prompt.fd is None or (turn.cancel_at is not None and turn.stopped)
                or self._no_prompt_readers(prompt)):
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
        turn.last_activity = started
        failure = None
        drain_deadline = None
        next_sample, detached = started + 1.0, set()
        delivery_cancelled = False
        object_hook = _messages_object if turn.output_format == _MESSAGES_FORMAT else None

        def map_record(line):
            self._map(turn, json.loads(line, object_pairs_hook=object_hook))
            turn.last_activity = time.monotonic()  # A decoded stream event is activity too.

        try:
            if prompt.read_fd is not None:
                os.close(prompt.read_fd)
                prompt.read_fd = None
            with selectors.DefaultSelector() as selector:
                for stream in (proc.stdout, proc.stderr):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_READ)
                while selector.get_map() or self._poll(turn) is None:
                    finished, drain_deadline, next_sample = self._advance_lifecycle(
                        turn, selector, drain_deadline, next_sample, detached)
                    if finished:
                        break
                    now = time.monotonic()
                    failure = self._cancel_failure(turn, now, drain_deadline)
                    if failure:
                        break
                    if (now - started > self.turn_timeout or
                            now - turn.last_activity > self.idle_timeout):
                        failure = "receipt_timeout" if not turn.result_seen else "drain_timeout"
                        break
                    if turn.cancel_at is not None:
                        delivery_cancelled = True
                    # Even an images-only turn must clear the input fence before EOF.
                    if not delivery_cancelled and prompt.fd is not None:
                        try:
                            prompt.sent += self.gate.write(turn, prompt.fd,
                                prompt.data[prompt.sent:prompt.sent + 65536], check_running=True)
                        except ConnectorError as error:
                            if error.code != "INPUT_CANCELLED" or turn.cancel_at is None:
                                raise
                            delivery_cancelled = True
                        except BlockingIOError:
                            pass
                        else:
                            if prompt.sent == len(prompt.data):
                                os.close(prompt.fd)
                                prompt.fd = None  # EOF lets the CLI finish reading
                    if not selector.get_map():
                        time.sleep(.05)
                        continue
                    for key, _ in selector.select(.05):
                        self._read_output(turn, selector, key.fileobj, pending, map_record)
                if pending.strip() and not failure:
                    with self.gate.lock:
                        map_record(pending)
        except ConnectorError as error:
            failure = error.code
        except Exception:
            failure = "invalid_stream"
        finally:
            self._finish_lifecycle(turn, (proc.stdout, proc.stderr), failure,
                                   drain_deadline is not None, detached, pending, map_record,
                                   after_exit=lambda: self._discard_after_exit(turn, prompt))
