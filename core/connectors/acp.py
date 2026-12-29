"""ACP (NDJSON JSON-RPC over stdio), using existing CLI login.

No credential/config file access. One process per turn: initialize, new/load,
configure, prompt, receipt, drain and stop. Later turns load the native id.
The service supplies a shared LeaseGate and owns identity, redaction and storage.
"""
from dataclasses import dataclass, field
from collections import deque
from collections.abc import Callable
import json
import os
import selectors
import signal
import subprocess
import threading
import time

from ._environment import child_environment
from ._native import confirm_native
from ._opencode_supervisor import restricted_launch
from ._process import ProcessLifecycle, _process_key
from .claude import ClaudeConnector, ConnectorError, Session, Turn
from .claude import DEFAULT_TURN_TIMEOUT


LIMIT = 1024 * 1024
_STOP = ProcessLifecycle()
_CONFIG_FIELDS = (("model", "model"), ("effort", "thought_level"), ("mode", "mode"))


@dataclass
class _Turn(Turn):
    session: Session = field(repr=False)  # Session.env may contain callback credentials.
    mcp_servers: tuple = field(default=(), repr=False)
    cleanup_isolation: Callable[[], None] | None = field(default=None, repr=False)
    outgoing: deque = field(default_factory=deque, repr=False)
    expected: tuple | None = None
    prompted: bool = False
    prompt_sent: bool = False
    cancel_queued: bool = False
    cancel_bytes: int = 0
    cancel_handle: tuple | None = None
    agent: dict = field(default_factory=dict)
    actual_model: str | None = None
    actual_effort: str | None = None
    config_target: tuple = ()
    config_current: tuple | None = None
    context: tuple = (None, None)
    tokens: tuple = (None, None)
    receipt_payload: dict = field(default_factory=dict)
    permission_denials: list = field(default_factory=list)
    failed_tools: list = field(default_factory=list)
    late_failed_tools: list = field(default_factory=list)


class ACPConnector(ClaudeConnector):
    """Same Session/Turn interface as Claude, with fail-closed ACP permissions.

    Kimi's A3 capability results apply to the default configuration.
    start/resume/emit and process-group stop checks share the Claude implementation.
    """
    image_input = True
    external_isolation = 'none'
    capabilities = dict(resume=True, stream_json=True, interrupt=True,
                        json_schema=None, sandbox="unknown",
                        native_resume_exclusive=True, plan_mode_read_only=False,
                        service_lease_required=True)

    def __init__(self, gate, *, command=("kimi",), model=None,
                 turn_timeout=DEFAULT_TURN_TIMEOUT, cancel_timeout=10, idle_timeout=None,
                 resource_namespace="kimi",
                 env_cli="acp", model_mode="argv", mode_id="default",
                 supported_efforts=frozenset(), capabilities=None):
        if (not command or not isinstance(model, str) or not model or
                model.startswith("-") or any(c.isspace() for c in model) or
                turn_timeout <= 0 or cancel_timeout <= 0):
            raise ValueError("command, explicit model and positive timeouts required")
        if model_mode not in ("argv", "config_option"):
            raise ValueError("unsupported ACP model configuration")
        self.gate, self.command, self.model = gate, tuple(command), model
        self.turn_timeout, self.cancel_timeout = turn_timeout, cancel_timeout
        self.idle_timeout = idle_timeout
        self.resource_namespace, self.env_cli = resource_namespace, env_cli
        self.model_mode, self.mode_id = model_mode, mode_id
        self.supported_efforts = supported_efforts
        if capabilities is not None:
            self.capabilities = dict(capabilities)

    def _bind(self, native_id, resource):
        if self.gate.native_resources.setdefault((self.resource_namespace, native_id), resource) != resource:
            raise ConnectorError("CONFLICT")

    def _check(self, session, resource):
        if session.resource_id != resource:
            raise ConnectorError("CONFLICT")
        if session.native_id:
            self._bind(session.native_id, resource)

    def send(self, session, turn_id, text, *, lease_id, generation, principal, images=None,
             restricted_env=None, mcp_servers=None):
        servers = ()
        if session.restricted:
            if self.model_mode != "config_option" or self.mode_id != "build":
                raise ConnectorError("CONNECTOR_NOT_CONFIGURED")
        elif restricted_env is not None or mcp_servers is not None:
            raise ValueError("unexpected supervisor launch options")
        else:
            env = child_environment(self.env_cli, session.env)
        if images is not None and session.external:
            raise ConnectorError("EXTERNAL_ISOLATION_UNAVAILABLE")
        if not turn_id or not isinstance(text, str) or (not text and images is None):
            raise ValueError("turn id and text or images required")
        model = session.model or self.model
        if (not isinstance(model, str) or not model or model.startswith("-") or
                any(c.isspace() for c in model)):
            raise ValueError("explicit model required")
        if session.effort is not None:
            # Never silently claim to have applied a reasoning override.
            if self.model_mode == "argv":
                raise ValueError("ACP reasoning override is unavailable")
            if session.effort not in self.supported_efforts:
                raise ValueError("unsupported ACP reasoning effort")
        with self.gate.hold(session.id, lease_id, generation, principal, session.resource_id) as resource:
            self._check(session, resource)
            old = self.gate.turns.get(resource)
            if (session.state != "idle" or
                    (old and (not old.drained.is_set() or old.state == "unknown"))):
                raise ConnectorError("TURN_STOP_UNCONFIRMED")
            if old and old.id == turn_id:
                raise ConnectorError("CONFLICT")
            if images is not None:
                images.check()
            if session.restricted:
                # Recheck the exact proof after lease and input checks, just before spawn.
                env = child_environment(self.env_cli, None)
                try:
                    overrides, servers = restricted_launch(restricted_env, mcp_servers, self.command, env)
                except ValueError:
                    raise ConnectorError("CONNECTOR_NOT_CONFIGURED") from None
                env.update(overrides)
            turn = _Turn(turn_id, session, lease_id=lease_id, generation=generation,
                         principal=principal, images=images, mcp_servers=servers)
            if self.model_mode == "config_option":
                turn.config_target = (model, session.effort or "default", self.mode_id)
            turn._rerun_input_guard = getattr(session, '_rerun_input_guard', None)
            self.gate.turns[resource] = session.turn = turn
            session.state = "busy"
            try:
                args = ("--model", model, "acp") if self.model_mode == "argv" else ("acp",)
                turn.process = subprocess.Popen(
                    [*self.command, *args], cwd=session.workdir,
                    env=env, stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True)
                try:
                    turn.root_identity = self._process_info(turn.process.pid)
                except (OSError, ValueError, IndexError):
                    pass
            except (OSError, ValueError):
                self._usage(turn)
                self._unknown(turn, "spawn_failed")
                turn.stopped = True
                turn.drained.set()
                turn.events.put(None)
                return turn
            if session.restricted:
                turn.cleanup_isolation = restricted_env.cleanup
            threading.Thread(target=self._run, args=(turn, text, model, lease_id, generation, principal),
                             daemon=True).start()
            return turn

    def interrupt(self, session, *, lease_id, generation, principal, require_delivery=False):
        with self.gate.hold(session.id, lease_id, generation, principal, session.resource_id) as resource:
            self._check(session, resource)
            turn = session.turn
            if not turn or not turn.prompt_sent or turn.state not in ("running", "cancel_pending"):
                raise ConnectorError("CONFLICT")
            if turn.cancel_at is None:
                for _ in range(3):
                    groups = _STOP._descendant_groups(turn)
                    if groups is not None:
                        break
                else:
                    raise ConnectorError("SIGNAL_FAILED")
                handle = (lease_id, generation, principal)
                if require_delivery:
                    self._deliver_cancel(turn, handle)
                turn.cancel_groups, turn.cancel_processes = groups
                turn.cancel_at = time.monotonic()
                turn.state = "cancel_pending"
                turn.cancel_handle = handle
            return turn

    def _deliver_cancel(self, turn, handle):
        """Run stop requires delivery before the service commits cancel_pending."""
        if turn.result_seen or turn.outgoing or turn.process.poll() is not None:
            raise ConnectorError("CONFLICT")
        data = self._frame(dict(method="session/cancel", params=dict(sessionId=turn.session.native_id)))
        try:
            fd = turn.process.stdin.fileno()
            # A nonblocking pipe write within PIPE_BUF is all-or-nothing and
            # cannot delay the ledger or interleave with another RPC frame.
            if os.get_blocking(fd) or len(data) > os.fpathconf(fd, "PC_PIPE_BUF"):
                raise ConnectorError("SIGNAL_FAILED")
            sent = self.gate.write(turn, fd, data, handle=handle)
        except (OSError, ValueError) as exc:
            raise ConnectorError("SIGNAL_FAILED") from exc
        if sent != len(data):
            raise RuntimeError("incomplete ACP cancel write")
        turn.cancel_bytes, turn.cancel_queued = sent, True

    @staticmethod
    def _stopped(turn):
        alive, issue = _STOP._inspect_stop(turn)
        turn.cleanup_error = issue or ("background_live_process" if alive else None)
        if turn.cleanup_error:
            return False
        if turn.cancel_snapshot is None:
            root = turn.root_identity
            turn.cancel_snapshot = {_process_key(root): root}
        return True

    @staticmethod
    def _frame(message):
        return (json.dumps(dict(jsonrpc="2.0", **message), ensure_ascii=False) + "\n").encode()

    def _queue(self, turn, message, *, handle=None):
        data = self._frame(message)
        is_prompt = message.get("method") == "session/prompt"
        guard = getattr(turn, '_rerun_input_guard', None)
        if is_prompt:
            if turn.images is not None:
                turn.images.check_size(data)
            if guard is not None:
                guard.expect(len(data))
        turn.outgoing.append([bytearray(data), handle, is_prompt])

    def _request(self, turn, ident, method, params):
        turn.expected = (ident, method)
        self._queue(turn, dict(id=ident, method=method, params=params))

    @staticmethod
    def _number(value):
        if value is not None and (type(value) is not int or value < 0):
            raise ValueError("invalid usage")
        return value

    def _usage(self, turn):
        # One billable event per turn, after draining late context notifications.
        self._emit(turn, "usage", dict(
            input_tokens=turn.tokens[0], output_tokens=turn.tokens[1],
            context_used=turn.context[0], context_size=turn.context[1]))

    @staticmethod
    def _reject_handshake(turn):
        # No complete prompt has been written. Discard a queued frame when the
        # peer cannot confirm the requested configuration or image capability.
        turn.outgoing.clear()
        turn.images.reject("发送前看图能力已变化")
        turn.state, turn.result_seen = "failed", True
        turn.receipt_payload = dict(state="failed", code="IMAGES_NOT_DELIVERED")

    def _receipt(self, turn, result=None, error=None):
        if turn.cancel_at is not None and not turn.cancel_bytes:
            # The process finished before any cancellation byte was written.
            self._cancel_refused(turn, "CONFLICT")
        result = result or {}
        usage = result.get("usage") or {}
        if not isinstance(usage, dict):
            raise ValueError("invalid usage")
        turn.tokens = (self._number(usage.get("inputTokens")),
                       self._number(usage.get("outputTokens")))
        stop = result.get("stopReason")
        if turn.images is not None and turn.cancel_at is None:
            if not turn.prompt_sent:
                turn.images.reject("这个执行器现在不能接收图片")
            elif stop == "refusal" or (error is not None and error.get("code") == -32602):
                turn.images.reject("模型拒绝看图")
        if error is not None:
            state = "unknown" if turn.cancel_at is not None else "failed"
        elif turn.cancel_at is not None:
            state = "interrupted" if stop == "cancelled" else "unknown"
        else:
            state = "succeeded" if stop == "end_turn" else "failed"
            if stop not in ("end_turn", "cancelled", "max_tokens", "max_turn_requests",
                            "refusal"):
                state = "unknown"
        payload = dict(state=state, stop_reason=stop, model=turn.actual_model,
                       effort=turn.actual_effort, agent=turn.agent,
                       permission_denials=turn.permission_denials,
                       failed_tool_calls=turn.failed_tools)
        if error is not None:
            # Never expose arbitrary diagnostics, authMethods, or credential text.
            code = error.get("code")
            payload.update(code="rpc_error", rpc_code=code if type(code) is int else None)
        turn.receipt_payload = payload
        turn.state, turn.result_seen = state, True

    def _cancel_refused(self, turn, reason):
        # No cancellation byte reached the peer: remove its queued frame and
        # leave the original prompt running, so its own receipt can settle it.
        turn.outgoing = deque(item for item in turn.outgoing if item[1] is None)
        turn.cancel_at, turn.cancel_queued, turn.cancel_handle = None, False, None
        turn.state = "running"
        self._emit(turn, "error", dict(code="INTERRUPT_NOT_DISPATCHED", reason=reason))

    def _notification(self, turn, raw):
        method, params = raw["method"], raw.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("invalid params")
        if method in ("session/update", "session/request_permission"):
            if params.get("sessionId") != turn.session.native_id:
                raise ValueError("foreign session update")
        if method == "session/request_permission" and "id" in raw:
            # No permission approval path in this adapter. A future gate-backed
            # path must verify approval before ever selecting an allow option.
            reject = next((o for o in params.get("options", [])
                           if o.get("kind") == "reject_once" and o.get("optionId")), None)
            outcome = dict(outcome="selected", optionId=reject["optionId"]) if reject else dict(
                outcome="cancelled")
            self._queue(turn, dict(id=raw["id"], result=dict(outcome=outcome)))
            if turn.prompted:
                turn.permission_denials.append(dict(toolCallId=params.get("toolCall", {}).get("toolCallId")))
        elif "id" in raw:
            # Client filesystem/terminal/auth requests are not implemented.
            self._queue(turn, dict(id=raw["id"], error=dict(code=-32601, message="Unavailable")))
            if turn.prompted and method.startswith(("fs/", "terminal/")):
                turn.permission_denials.append(dict(method=method))
        elif method == "session/update" and turn.prompted:
            update = params["update"]
            kind = update["sessionUpdate"]
            if kind == "agent_message_chunk":
                content = update["content"]
                if content.get("type") == "text":
                    if not isinstance(content.get("text"), str):
                        raise ValueError("invalid text")
                    self._emit(turn, "text", content["text"])
            elif kind in ("tool_call", "tool_call_update"):
                if kind == "tool_call" or update.get("status") not in ("completed", "failed", "cancelled"):
                    self._emit(turn, "tool_call", update)
                if update.get("status") in ("completed", "failed", "cancelled"):
                    if update["status"] != "completed":
                        turn.failed_tools.append(update.get("toolCallId"))
                        if turn.result_seen:
                            turn.late_failed_tools.append(update.get("toolCallId"))
                    self._emit(turn, "tool_result", update)
            elif kind == "usage_update":
                turn.context = (self._number(update.get("used")), self._number(update.get("size")))
            # Replay before prompt, thoughts, plans and user chunks are not body.

    @staticmethod
    def _models(options):
        return ACPConnector._config_values(options, "model", "model")

    @staticmethod
    def _config_values(options, config_id, category):
        if not isinstance(options, list) or not all(isinstance(o, dict) for o in options):
            return []
        return [o.get("currentValue") for o in options
                if o.get("category") == category or o.get("id") == config_id]

    def _set_config_option(self, turn, ident, config_id, value):
        self._request(turn, ident, "session/set_config_option",
                      dict(sessionId=turn.session.native_id, configId=config_id, value=value))

    def _config_snapshot(self, options):
        values = [self._config_values(options, *field) for field in _CONFIG_FIELDS]
        if all(len(items) == 1 and isinstance(items[0], str) and items[0] for items in values):
            return tuple(items[0] for items in values)
        return None

    def _reject_config(self, turn):
        if turn.images is not None:
            return self._reject_handshake(turn)
        turn.outgoing.clear()
        raise ValueError("requested ACP configuration not confirmed")

    def _check_config_update(self, turn, update):
        kind = update.get("sessionUpdate")
        if kind == "current_mode_update":
            if update.get("currentModeId") != turn.config_target[2]:
                return self._reject_config(turn)
            if turn.config_current is not None:
                turn.config_current = (*turn.config_current[:2], turn.config_target[2])
        elif kind == "config_option_update":
            current = self._config_snapshot(update.get("configOptions"))
            # Each setter locks another field. Fields awaiting their setters may
            # still report the previous value, or transition to the target early.
            locked = min(turn.expected[0] - 2, len(_CONFIG_FIELDS))
            if (current is None or current[:locked] != turn.config_target[:locked]
                    or (turn.config_current is not None and any(
                        value not in (target, previous)
                        for value, target, previous in zip(current, turn.config_target, turn.config_current)))):
                return self._reject_config(turn)
            turn.config_current = current

    def _map(self, turn, raw, text, model, lease_id, generation, principal):
        config_option = self.model_mode == "config_option"
        mode_reply, prompt_reply = (5, 6) if config_option else (3, 4)
        if not isinstance(raw, dict) or raw.get("jsonrpc") != "2.0":
            raise ValueError("invalid JSON-RPC")
        if "method" in raw:
            self._notification(turn, raw)
            if not turn.result_seen and not turn.prompt_sent and raw["method"] == "session/update":
                if config_option and turn.expected and turn.expected[0] >= 3:
                    self._check_config_update(turn, raw["params"]["update"])
                elif not config_option and turn.images is not None:
                    update = raw["params"]["update"]
                    if (update.get("sessionUpdate") == "config_option_update"
                            and self._models(update.get("configOptions", [])) != [model]):
                        self._reject_handshake(turn)
            return
        ident = raw.get("id")
        if turn.result_seen and (ident == prompt_reply or turn.images is not None):
            return  # Duplicate receipts cannot revise the first outcome or usage.
        if not turn.expected or type(ident) is not int or ident != turn.expected[0]:
            raise ValueError("unmatched RPC response")
        if ("result" in raw) == ("error" in raw):
            raise ValueError("invalid RPC response")
        if "error" in raw:
            if not isinstance(raw["error"], dict):
                raise ValueError("invalid RPC error")
            self._receipt(turn, error=raw["error"])
            return
        result = raw["result"]
        if not isinstance(result, dict):
            raise ValueError("invalid RPC result")
        if ident == 1:
            if result.get("protocolVersion") != 1:
                raise ValueError("unsupported ACP version")
            turn.agent = {k: result.get("agentInfo", {}).get(k) for k in ("name", "version")}
            caps = result.get("agentCapabilities", {})
            if turn.images is not None:
                prompt_caps = caps.get("promptCapabilities") if isinstance(caps, dict) else None
                if (not isinstance(prompt_caps, dict) or prompt_caps.get("image") is not True
                        or (turn.session.native_id and caps.get("loadSession") is not True)):
                    return self._reject_handshake(turn)
            if turn.session.native_id:
                load = caps.get("loadSession")
                if not load or (config_option and load is not True):
                    self._receipt(turn, error=dict(code=-32601))
                    return
            params = dict(cwd=turn.session.workdir, mcpServers=list(turn.mcp_servers))
            turn.mcp_servers = ()
            if turn.session.native_id:
                params["sessionId"] = turn.session.native_id
            self._request(turn, 2, "session/load" if turn.session.native_id else "session/new", params)
        elif ident == 2:
            native = result.get("sessionId", turn.session.native_id)
            if not isinstance(native, str) or not native or (
                    turn.session.native_id and native != turn.session.native_id):
                if turn.images is not None:
                    return self._reject_handshake(turn)
                raise ValueError("invalid native session id")
            self._bind(native, turn.session.resource_id)
            confirm_native(turn.session, native)
            if config_option:
                turn.config_current = self._config_snapshot(result.get("configOptions"))
                return self._set_config_option(turn, 3, "model", model)
            options = result.get("configOptions", [])
            # The service verifies model-specific recognition evidence. ACP
            # must independently confirm that exact model on new AND load.
            models = self._models(options)
            if turn.images is not None and models != [model]:
                return self._reject_handshake(turn)
            turn.actual_model = models[0] if models else None
            turn.actual_effort = next((o.get("currentValue") for o in options
                                       if o.get("category") == "thought_level"), None)
            if turn.actual_model != model:
                raise ValueError("requested model not confirmed")
            self._request(turn, 3, "session/set_mode", dict(sessionId=native, modeId=self.mode_id))
        elif config_option and 3 <= ident <= mode_reply:
            current = self._config_snapshot(result.get("configOptions"))
            locked = ident - 2
            if current is None or current[:locked] != turn.config_target[:locked]:
                return self._reject_config(turn)
            turn.config_current = current
            turn.actual_model = current[0]
            if ident == 3:
                return self._set_config_option(turn, 4, "effort", turn.config_target[1])
            turn.actual_effort = current[1]
            if ident == 4:
                return self._set_config_option(turn, mode_reply, "mode", turn.config_target[2])
        elif ident == prompt_reply:
            return self._receipt(turn, result)

        if ident == mode_reply:
            # Recheck the fence after handshake, at actual prompt dispatch.
            with self.gate.hold(turn.session.id, lease_id, generation, principal, turn.session.resource_id) as resource:
                self._check(turn.session, resource)
                if turn.cancel_at is not None:
                    raise ValueError("cancelled before prompt")
                if turn.images is not None:
                    if not config_option and "configOptions" in result and self._models(result["configOptions"]) != [model]:
                        return self._reject_handshake(turn)
                    turn.images.check()
                    prompt = turn.images.blocks("acp", text)
                else:
                    prompt = [dict(type="text", text=text)]
                self._request(turn, prompt_reply, "session/prompt", dict(sessionId=turn.session.native_id, prompt=prompt))
                turn.prompted = True

    def _run(self, turn, text, model, lease_id, generation, principal):
        proc, pending, failure = turn.process, bytearray(), None
        started, receipt_at, terminated = time.monotonic(), None, False
        turn.last_activity = started
        try:
            self._request(turn, 1, "initialize", dict(protocolVersion=1, clientCapabilities={},
                          clientInfo=dict(name="anpai", version="1")))
            with selectors.DefaultSelector() as selector:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    os.set_blocking(stream.fileno(), False)
                for stream in (proc.stdout, proc.stderr):
                    selector.register(stream, selectors.EVENT_READ)

                def read_stdout():
                    nonlocal pending
                    try:
                        chunk = os.read(proc.stdout.fileno(), 65536)
                    except BlockingIOError:
                        return False
                    if not chunk:
                        selector.unregister(proc.stdout)
                        return False
                    turn.last_activity = time.monotonic()  # Any child output resets the idle clock.
                    pending.extend(chunk)
                    while b"\n" in pending:
                        line, _, rest = pending.partition(b"\n")
                        pending = bytearray(rest)
                        if len(line) > LIMIT:
                            raise ValueError("oversize record")
                        if line.strip():
                            with self.gate.lock:
                                self._map(turn, json.loads(line), text, model, lease_id, generation, principal)
                            turn.last_activity = time.monotonic()
                    if len(pending) > LIMIT:
                        raise ValueError("oversize record")
                    return True

                while selector.get_map() or proc.poll() is None:
                    now = time.monotonic()
                    with self.gate.lock:
                        if turn.cancel_at is not None and turn.prompted and not turn.cancel_queued and not turn.result_seen:
                            self._queue(turn, dict(method="session/cancel", params=dict(sessionId=turn.session.native_id)),
                                        handle=turn.cancel_handle)
                            turn.cancel_queued = True
                        if turn.result_seen and receipt_at is None:
                            receipt_at = now
                        if (not turn.result_seen and turn.cancel_at is not None and
                                now - turn.cancel_at > self.cancel_timeout and not turn.cancel_bytes):
                            self._cancel_refused(turn, "CONFLICT")
                        if (now - started > self.turn_timeout or
                                now - turn.last_activity > self.idle_timeout or
                                (not turn.result_seen and turn.cancel_at is not None and
                                 now - turn.cancel_at > self.cancel_timeout)):
                            failure = "receipt_timeout"
                            break
                        if receipt_at is not None and now - receipt_at > 1:
                            failure = "drain_timeout"
                            break
                        if not proc.stdin.closed:
                            registered = proc.stdin in selector.get_map()
                            if turn.outgoing and not registered:
                                selector.register(proc.stdin, selectors.EVENT_WRITE)
                            elif not turn.outgoing:
                                if registered:
                                    selector.unregister(proc.stdin)
                                if receipt_at is not None:
                                    proc.stdin.close()
                    if (receipt_at is not None and now - receipt_at > .2 and
                            not terminated and proc.poll() is None):
                        try:
                            with self.gate.lock, proc._waitpid_lock:
                                self._verify_root(turn)
                                os.killpg(proc.pid, signal.SIGTERM)
                                terminated = True
                        except ProcessLookupError:
                            pass
                    ready = selector.select(.02)
                    if self.model_mode == "config_option":
                        ready.sort(key=lambda event: event[0].fileobj is not proc.stdout)
                    for key, _ in ready:
                        stream = key.fileobj
                        if stream is proc.stdout:
                            read_stdout()
                            continue
                        if stream is proc.stdin:
                            if not turn.outgoing:
                                continue  # Reading stdout can discard a queued frame.
                            frame = turn.outgoing[0]
                            data, handle, check_running = frame

                            def written(sent):
                                if handle is not None:
                                    turn.cancel_bytes += sent
                                if check_running and sent == len(data):
                                    turn.prompt_sent = True

                            if check_running and self.model_mode == "config_option":
                                # Notifications can arrive after select reports stdin writable.
                                while (not turn.result_seen and proc.stdout in selector.get_map()
                                       and read_stdout()):
                                    if (time.monotonic() - started > self.turn_timeout or
                                            time.monotonic() - turn.last_activity > self.idle_timeout):
                                        raise ConnectorError("receipt_timeout")
                                if turn.result_seen:
                                    if turn.outgoing and turn.outgoing[0] is frame:
                                        turn.outgoing.popleft()
                                    continue
                                if proc.stdout not in selector.get_map():
                                    raise ValueError("stdout closed before prompt")
                                if pending:
                                    continue  # A partial notification may invalidate the prompt.

                            try:
                                sent = self.gate.write(turn, stream.fileno(), data[:65536],
                                                       handle=handle, check_running=check_running,
                                                       on_write=written)
                            except ConnectorError as error:
                                if handle is None or turn.cancel_bytes:
                                    raise
                                with self.gate.lock:
                                    self._cancel_refused(turn, "CONFLICT" if error.code == "LEASE_REVOKED" else error.code)
                                continue
                            del data[:sent]
                            if not data:
                                turn.outgoing.popleft()
                            continue
                        # Drain stderr without recording credentials.
                        chunk = os.read(stream.fileno(), 65536)
                        if not chunk:
                            selector.unregister(stream)
                        else:
                            turn.last_activity = time.monotonic()
                if pending.strip():
                    raise ValueError("truncated JSON-RPC record")
        except ConnectorError as error:
            failure = "LEASE_REVOKED" if error.code == "CONFLICT" else error.code
        except Exception:
            failure = "invalid_stream"
        finally:
            try:
                try:
                    self._kill(turn)
                except PermissionError:
                    failure = failure or "process_permission_denied"
                except Exception:
                    failure = failure or "process_cleanup_unconfirmed"
                try:
                    proc.wait(timeout=1)
                except subprocess.TimeoutExpired:
                    failure = failure or "process_exit_unconfirmed"
                except Exception:
                    failure = failure or "process_cleanup_unconfirmed"
                with self.gate.lock:
                    for stream in (proc.stdin, proc.stdout, proc.stderr):
                        if stream is not None:
                            try:
                                stream.close()
                            except Exception:
                                failure = failure or "process_cleanup_unconfirmed"
                try:
                    turn.stopped = proc.returncode is not None and self._stopped(turn)
                except Exception:
                    turn.stopped = False
                    failure = failure or "process_cleanup_unconfirmed"
                with self.gate.lock:
                    turn.outgoing.clear()
                    self._usage(turn)
                    # ACP's own SIGTERM after a receipt is normal cleanup.
                    own_termination = terminated and proc.returncode == -signal.SIGTERM
                    reported_failure = (proc.returncode is not None and proc.returncode > 0 and
                                        turn.cancel_at is None and turn.state == "failed")
                    if proc.returncode != 0 and not own_termination and not reported_failure:
                        failure = failure or "abnormal_exit"
                    if (failure == "IMAGES_NOT_DELIVERED" and turn.images is not None
                            and not turn.prompt_sent and turn.stopped):
                        # The input guard refused a complete frame before delivery.
                        # A verified stop keeps the session usable for explicit retry.
                        turn.state, turn.session.state = "failed", "idle"
                        self._emit(turn, "error", dict(state="failed", code=failure))
                    elif failure or not turn.result_seen or not turn.stopped:
                        self._unknown(turn, failure or turn.cleanup_error or "missing_receipt")
                    else:
                        if turn.state == "interrupted":
                            turn.stop_kind = "cancel_receipt"
                        if turn.state == "succeeded" and (turn.permission_denials or turn.late_failed_tools):
                            turn.state = "failed"
                            turn.receipt_payload.update(state="failed", code="tool_execution_failed")
                        turn.session.state = "unknown" if turn.state == "unknown" else "idle"
                        self._emit(turn, "done" if turn.state == "succeeded" else "error", turn.receipt_payload)
            except Exception:
                turn.stopped = False
                with self.gate.lock:
                    self._unknown(turn, "process_cleanup_unconfirmed")
            finally:
                try:
                    if turn.cleanup_isolation is not None:
                        turn.cleanup_isolation()
                        turn.cleanup_isolation = None
                finally:
                    turn.drained.set()
                    turn.events.put(None)


KimiConnector = ACPConnector
