"""Antigravity CLI (`agy`) print-mode stream-json adapter.

One `agy -p "" --input-format stream-json --output-format stream-json` process per turn.
The service owns leases, persistence and human identity. Prompts are written as a single
NDJSON line on stdin and closed (EOF), never passed in argv.
"""
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import threading
import time

from ._environment import child_environment
from ._native import confirm_native
from ._process import ProcessLifecycle
from .claude import ConnectorError, DEFAULT_TURN_TIMEOUT, IdleTimeout, LeaseGate, Session, Turn


EFFORTS = ("default", "low", "medium", "high", "xhigh", "max")
# Flags that skip confirmation. Never passed, even if a caller asks for them.
BYPASS = ("--dangerously-skip-permissions", "--yolo", "--full-auto")

_SUCCESS_STATUSES = frozenset({"SUCCESS", "OK", "COMPLETED"})
_FAILURE_STATUSES = frozenset({"ERROR", "FAILED", "CANCELLED", "INTERRUPTED", "TIMEOUT", "DENIED"})
_IGNORED_TEXT_DELTAS = frozenset({"thinking", "thinking_delta", "reasoning", "thought"})
_TOOL_DONE_STATES = frozenset({"DONE", "COMPLETED", "ERROR", "FAILED", "DENIED", "DECLINED", "CANCELLED"})
_TOOL_FAILURE_STATUSES = frozenset({"failed", "error", "declined", "denied", "permission_denied", "rejected", "cancelled"})
_TOOL_DENIED_STATUSES = frozenset({"declined", "denied", "permission_denied", "rejected"})


class AgyConnector(ProcessLifecycle, IdleTimeout):
    external_isolation = "none"
    interrupt_exit_codes = (1, 130, -signal.SIGINT)
    capabilities = dict(resume=True, stream_json=True, interrupt=True,
                        json_schema=None, sandbox="unknown",
                        native_resume_exclusive=False, plan_mode_read_only=None,
                        service_lease_required=True)

    def __init__(self, gate, *, command=("agy",), model=None, effort=None,
                 turn_timeout=DEFAULT_TURN_TIMEOUT, cancel_timeout=10, idle_timeout=None):
        if turn_timeout <= 0 or cancel_timeout <= 0 or not command:
            raise ValueError("positive timeouts and command required")
        if effort is not None and effort not in EFFORTS:
            raise ValueError("supported reasoning effort required")
        self.gate, self.command = gate, tuple(command)
        self.model, self.effort = model, effort
        self.turn_timeout, self.cancel_timeout = turn_timeout, cancel_timeout
        self.idle_timeout = idle_timeout

    def start(self, session_id, workdir, *, lease_id, generation, principal):
        with self.gate.hold(session_id, lease_id, generation, principal) as resource:
            if not session_id or not Path(workdir).is_dir():
                raise ValueError("session id and existing workdir required")
            return Session(session_id, str(Path(workdir).resolve()), resource)

    def _bind(self, native_id, resource):
        key = ("antigravity", native_id)
        if self.gate.native_resources.setdefault(key, resource) != resource:
            raise ConnectorError("CONFLICT")

    def _check(self, session, resource):
        if session.resource_id != resource:
            raise ConnectorError("CONFLICT")
        if session.native_id:
            self._bind(session.native_id, resource)

    @staticmethod
    def _valid_token(value):
        return (isinstance(value, str) and bool(value)
                and not value.startswith("-") and not any(ch.isspace() for ch in value))

    def _explicit(self, session):
        model = session.model or self.model
        effort = session.effort if session.effort is not None else self.effort
        if not self._valid_token(model):
            raise ValueError("explicit model required")
        if effort is not None and effort not in EFFORTS:
            raise ValueError("supported reasoning effort required")
        return model, effort

    def _argv(self, session):
        model, effort = self._explicit(session)
        argv = [*self.command, "-p", "", "--input-format", "stream-json",
                "--output-format", "stream-json", "--model", model]
        if effort and effort != "default":
            argv.extend(("--effort", effort))
        if session.native_id and not session.fresh:
            if not self._valid_token(session.native_id):
                raise ValueError("invalid conversation id")
            argv.extend(("--conversation", session.native_id))
        if any(arg == flag or arg.startswith(flag + "=") for arg in argv for flag in BYPASS):
            raise ValueError("confirmation bypass is not allowed")
        return argv

    def send(self, session, turn_id, text, *, lease_id, generation, principal, images=None):
        if session.external:
            raise ConnectorError("EXTERNAL_ISOLATION_UNAVAILABLE")
        if images is not None:
            raise ConnectorError("UNSUPPORTED_IMAGE", "antigravity connector does not support image input")
        if not turn_id or not isinstance(text, str) or not text:
            raise ValueError("turn id and nonempty text required")
        prompt = (json.dumps({"event": "user", "message": {"content": [{"type": "text", "text": text}]}},
                             ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with self.gate.hold(session.id, lease_id, generation, principal, session.resource_id) as resource:
            self._check(session, resource)
            old = self.gate.turns.get(resource)
            if (session.state != "idle" or
                    (old and (not old.drained.is_set() or old.state == "unknown"))):
                raise ConnectorError("TURN_STOP_UNCONFIRMED")
            if old and old.id == turn_id:
                raise ConnectorError("CONFLICT")
            argv = self._argv(session)
            turn = Turn(turn_id, session, lease_id=lease_id, generation=generation, principal=principal)
            turn._rerun_input_guard = getattr(session, "_rerun_input_guard", None)
            if turn._rerun_input_guard is not None:
                turn._rerun_input_guard.expect(len(prompt))
            env = child_environment("antigravity", session.env)
            self.gate.turns[resource] = session.turn = turn
            session.state = "busy"
            try:
                turn.process = subprocess.Popen(argv, cwd=session.workdir, env=env,
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE, start_new_session=True)
                try:
                    turn.root_identity = self._process_info(turn.process.pid)
                except Exception:
                    turn.root_identity = None
            except (OSError, ValueError):
                self._unknown(turn, "spawn_failed")
                turn.stopped = True
                turn.drained.set()
                turn.events.put(None)
                return turn
            try:
                threading.Thread(target=self._run, args=(turn, prompt), daemon=True).start()
            except Exception:
                proc = turn.process
                self._finish_lifecycle(turn, (proc.stdin, proc.stdout, proc.stderr), "thread_start_failed",
                                       cleaned=False, detached=(), pending=None, map_record=None)
                raise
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
        with self.gate.hold(session_id, lease_id, generation, principal, previous.resource_id) as resource:
            self._check(previous, resource)
            if not confirmed or session_id == previous.id or not previous.native_id:
                raise ConnectorError("CONFLICT")
            old = self.gate.turns.get(resource)
            if old:
                if not old.drained.is_set() or not old.stopped:
                    raise ConnectorError("TURN_STOP_UNCONFIRMED")
            elif not stop_verified:
                raise ConnectorError("TURN_STOP_UNCONFIRMED")
            self.gate.turns.pop(resource, None)
            if previous.state != "unknown":
                previous.state = "ended"
            return Session(session_id, previous.workdir, resource, previous.native_id,
                           model=previous.model, effort=previous.effort, env=dict(previous.env))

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

    def _native(self, turn, native):
        if not self._valid_token(native):
            raise ValueError("invalid native id")
        if turn.session.native_id and native != turn.session.native_id:
            raise ValueError("native id changed")
        self._bind(native, turn.session.resource_id)
        confirm_native(turn.session, native)

    @staticmethod
    def _count(raw, name):
        if name not in raw or raw[name] is None:
            return None
        value = raw[name]
        if type(value) is not int or value < 0:
            raise ValueError("invalid usage")
        return value

    def _emit_usage(self, turn, raw, seen):
        if raw is None:
            payload = dict(input_tokens=None, output_tokens=None, context_used=None, context_size=None)
        elif isinstance(raw, dict):
            # Validate auxiliary counters if present while publishing the four contract fields.
            for extra in ("thinking_tokens", "cache_read_tokens", "cache_creation_tokens", "total_tokens"):
                self._count(raw, extra)
            payload = dict(
                input_tokens=self._count(raw, "input_tokens"),
                output_tokens=self._count(raw, "output_tokens"),
                context_used=self._count(raw, "context_used"),
                context_size=self._count(raw, "context_size"),
            )
        else:
            raise ValueError("invalid usage")
        self._emit(turn, "usage", payload)
        seen["usage_emitted"] = True

    def _emit_text(self, turn, chunk, seen, *, streamed=True):
        if not isinstance(chunk, str):
            raise ValueError("invalid text chunk")
        if not chunk:
            return
        self._emit(turn, "text", chunk)
        seen["any_text"] = True
        if streamed:
            seen["streamed"] = True

    @staticmethod
    def _tool_step_id(step, tool_info):
        for candidate in (
            tool_info.get("id"),
            tool_info.get("call_id"),
            tool_info.get("tool_use_id"),
            step.get("id"),
            step.get("call_id"),
        ):
            if isinstance(candidate, str) and candidate:
                return candidate
        idx = step.get("step_index")
        if idx is not None and type(idx) is not bool:
            return f"step-{idx}"
        return None

    def _emit_tool_call(self, turn, payload, seen):
        if not isinstance(payload, dict):
            raise ValueError("invalid tool call")
        tool_id = payload.get("id") or payload.get("call_id")
        if isinstance(tool_id, str) and tool_id:
            if tool_id in seen["tools"]:
                return
            seen["tools"].add(tool_id)
        self._emit(turn, "tool_call", dict(payload))

    def _emit_tool_result(self, turn, payload, seen):
        if not isinstance(payload, dict):
            raise ValueError("invalid tool result")
        data = dict(payload)
        tool_id = data.get("id") or data.get("call_id") or data.get("tool_use_id")
        if isinstance(tool_id, str) and tool_id:
            if tool_id in seen["tool_results"]:
                return
            seen["tool_results"].add(tool_id)
        if "content" not in data and "output" in data and data["output"] is not None:
            data["content"] = data["output"]
        status = data.get("status")
        status_lower = status.lower() if isinstance(status, str) else ""
        err = data.get("error")
        err_code = err.get("code").lower() if isinstance(err, dict) and isinstance(err.get("code"), str) else ""
        denied = (
            status_lower in _TOOL_DENIED_STATUSES
            or err_code in _TOOL_DENIED_STATUSES
            or data.get("permission_denied") is True
            or data.get("denied") is True
        )
        if status_lower in _TOOL_FAILURE_STATUSES or bool(err) or denied:
            data["is_error"] = True
        self._emit(turn, "tool_result", data)
        if denied:
            seen["denials"].append(dict(tool_name=data.get("name") or data.get("tool_name") or "tool"))

    def _handle_tool_step(self, turn, step, seen):
        tool_info = step.get("tool_info") if isinstance(step.get("tool_info"), dict) else {}
        tool_id = self._tool_step_id(step, tool_info)
        state = step.get("state")
        state_upper = state.upper() if isinstance(state, str) else ""
        if state_upper in _TOOL_DONE_STATES:
            if tool_id is not None and tool_id not in seen["tools"]:
                call_payload = {k: v for k, v in tool_info.items() if k != "output"}
                call_payload.setdefault("id", tool_id)
                self._emit_tool_call(turn, call_payload, seen)
            result_payload = dict(tool_info)
            if tool_id is not None:
                result_payload.setdefault("id", tool_id)
                result_payload.setdefault("tool_use_id", tool_id)
            if state_upper in ("ERROR", "FAILED", "DENIED", "DECLINED", "CANCELLED") and not result_payload.get("status"):
                result_payload["status"] = state_upper.lower()
            self._emit_tool_result(turn, result_payload, seen)
        else:
            call_payload = dict(tool_info)
            if tool_id is not None:
                call_payload.setdefault("id", tool_id)
            self._emit_tool_call(turn, call_payload, seen)

    def _finish(self, turn, failed, seen, message=None):
        state = ("interrupted" if failed else "unknown") if turn.cancel_at else (
            "failed" if failed else "succeeded")
        if turn.result_seen or turn.state == "unknown":
            state = turn.result_state or turn.state
        payload = dict(state=state, permission_denials=list(seen["denials"]))
        if message:
            payload["message"] = message
        self._emit(turn, "done" if state == "succeeded" else "error", payload)
        if not turn.result_seen and turn.state != "unknown":
            turn.result_state = state
        turn.result_seen = True

    @staticmethod
    def _error_message(raw):
        err = raw.get("error")
        if isinstance(err, dict) and isinstance(err.get("message"), str) and err["message"]:
            return err["message"]
        if isinstance(err, str) and err:
            return err
        msg = raw.get("message")
        if isinstance(msg, str) and msg:
            return msg
        return None

    def _map(self, turn, raw, seen):
        if not isinstance(raw, dict):
            raise ValueError("invalid event")
        if "event" in raw and isinstance(raw["event"], str):
            kind = raw["event"]
        elif "type" in raw:
            kind = raw["type"]
        else:
            kind = raw.get("event")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("invalid event type")

        native = None
        if "conversation_id" in raw and raw["conversation_id"] is not None:
            native = raw["conversation_id"]
        elif isinstance(raw.get("result"), dict) and raw["result"].get("conversation_id") is not None:
            native = raw["result"]["conversation_id"]
        elif isinstance(raw.get("init"), dict) and raw["init"].get("conversation_id") is not None:
            native = raw["init"]["conversation_id"]
        if native is not None:
            if native == "" and kind in ("command_result", "result"):
                pass
            else:
                self._native(turn, native)

        if kind in ("init", "system", "session", "turn_started", "turn.started"):
            return
        if kind == "message_start":
            seen["streamed"] = False
            return

        if kind == "command_result":
            seen["local_command"] = True
            body = raw["command_result"] if isinstance(raw.get("command_result"), dict) else raw
            for key in ("output", "response", "text", "message"):
                val = body.get(key)
                if isinstance(val, str) and val:
                    self._emit_text(turn, val, seen, streamed=False)
                    break
            return

        if kind == "step_update":
            step = raw.get("step_update") if isinstance(raw.get("step_update"), dict) else raw
            if "text_delta" in step and step["text_delta"] is not None:
                self._emit_text(turn, step["text_delta"], seen)
            elif "delta" in step and step["delta"] is not None:
                delta = step["delta"]
                if isinstance(delta, str):
                    self._emit_text(turn, delta, seen)
                elif isinstance(delta, dict):
                    dtype = delta.get("type")
                    if dtype not in _IGNORED_TEXT_DELTAS and delta.get("text") is not None:
                        self._emit_text(turn, delta["text"], seen)
            if step.get("step_type") == "tool" or isinstance(step.get("tool_info"), dict):
                self._handle_tool_step(turn, step, seen)
            for key in ("tool_call", "tool_use"):
                if isinstance(step.get(key), dict):
                    self._emit_tool_call(turn, step[key], seen)
            if isinstance(step.get("tool_result"), dict):
                self._emit_tool_result(turn, step["tool_result"], seen)
            return

        if kind in ("text", "text_delta", "delta", "content_block_delta", "stream_event"):
            obj = raw.get("event") if kind == "stream_event" and isinstance(raw.get("event"), dict) else raw
            if obj.get("type") == "message_start":
                seen["streamed"] = False
                return
            delta = obj.get("delta")
            if isinstance(delta, str):
                self._emit_text(turn, delta, seen)
            elif isinstance(delta, dict):
                if delta.get("type") not in _IGNORED_TEXT_DELTAS and delta.get("text") is not None:
                    self._emit_text(turn, delta["text"], seen)
            elif obj.get("text") is not None:
                self._emit_text(turn, obj["text"], seen)
            return

        if kind in ("assistant", "message"):
            message = raw.get("message") if isinstance(raw.get("message"), dict) else raw
            role = message.get("role") or raw.get("role") or ("assistant" if kind == "assistant" else None)
            content = message.get("content")
            if isinstance(content, list):
                for block in content:
                    if not isinstance(block, dict):
                        raise ValueError("invalid content block")
                    btype = block.get("type")
                    if btype == "text" and role != "user":
                        if not seen["streamed"] and block.get("text") is not None:
                            self._emit_text(turn, block["text"], seen, streamed=False)
                    elif btype in _IGNORED_TEXT_DELTAS:
                        continue
                    elif btype in ("tool_use", "tool_call"):
                        self._emit_tool_call(turn, block, seen)
                    elif btype == "tool_result":
                        self._emit_tool_result(turn, block, seen)
            elif role != "user" and isinstance(message.get("text"), str) and not seen["streamed"]:
                self._emit_text(turn, message["text"], seen, streamed=False)
            if role != "user":
                seen["streamed"] = False
            return

        if kind in ("tool_call", "tool_use"):
            payload = raw.get("tool_call") or raw.get("tool_use") or raw.get("tool_info") or raw
            self._emit_tool_call(turn, payload, seen)
            return

        if kind == "tool_result":
            payload = raw.get("tool_result") or raw
            self._emit_tool_result(turn, payload, seen)
            return

        if kind == "usage":
            usage = raw.get("usage") if "usage" in raw else raw
            self._emit_usage(turn, usage, seen)
            return

        if kind == "error":
            message = self._error_message(raw)
            if message:
                seen["error"] = message
            if not raw.get("retryable"):
                self._finish(turn, True, seen, message)
            return

        if kind == "result":
            body = raw["result"] if isinstance(raw.get("result"), dict) else raw
            status = body.get("status") if "status" in body else raw.get("status")
            is_error = body.get("is_error") if "is_error" in body else raw.get("is_error")
            if is_error is not None and type(is_error) is not bool:
                raise ValueError("invalid is_error")
            if status is not None:
                if not isinstance(status, str):
                    raise ValueError("invalid result status")
                upper = status.upper()
                if upper in _FAILURE_STATUSES:
                    failed = True
                elif upper in _SUCCESS_STATUSES:
                    failed = bool(is_error)
                else:
                    raise ValueError("invalid result status")
            else:
                failed = bool(is_error or body.get("error"))
            raw_conv_id = body.get("conversation_id") if "conversation_id" in body else raw.get("conversation_id")
            local_command_result = (
                (raw_conv_id == "" and not failed and isinstance(status, str) and status.upper() == "SUCCESS")
                or (seen["local_command"] and raw_conv_id in ("", None))
            )
            if not turn.session.native_id and not local_command_result:
                raise ValueError("result without native session id")
            if not failed and isinstance(body.get("response"), str) and body["response"] and not seen["any_text"]:
                self._emit_text(turn, body["response"], seen, streamed=False)
            usage = body["usage"] if "usage" in body else raw.get("usage")
            if usage is not None or not seen["usage_emitted"]:
                self._emit_usage(turn, usage, seen)
            message = (self._error_message(body) or self._error_message(raw) or seen.get("error")) if failed else None
            self._finish(turn, failed, seen, message)
            return

    def _run(self, turn, prompt):
        proc, pending = turn.process, bytearray()
        seen = {"streamed": False, "any_text": False, "tools": set(), "tool_results": set(),
                "denials": [], "usage_emitted": False, "error": None, "local_command": False}
        started, failure = time.monotonic(), None
        turn.last_activity = started
        drain_deadline = None
        next_sample, detached = started + 1.0, set()

        def map_record(line):
            self._map(turn, json.loads(line), seen)
            turn.last_activity = time.monotonic()

        try:
            with selectors.DefaultSelector() as selector:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_WRITE if stream is proc.stdin else selectors.EVENT_READ)
                sent = 0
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
                    for key, _ in selector.select(.05):
                        stream = key.fileobj
                        if stream is proc.stdin:
                            try:
                                sent += self.gate.write(turn, stream.fileno(), prompt[sent:sent + 65536],
                                                        check_running=True)
                            except ConnectorError as error:
                                if error.code != "INPUT_CANCELLED" or turn.cancel_at is None:
                                    raise
                                selector.unregister(stream)
                                continue
                            except BlockingIOError:
                                continue
                            except BrokenPipeError:
                                sent = len(prompt)
                            if sent == len(prompt):
                                selector.unregister(stream)
                                stream.close()
                            continue
                        self._read_output(turn, selector, stream, pending, map_record)
                if pending.strip() and not failure:
                    with self.gate.lock:
                        map_record(pending)
        except ConnectorError as error:
            failure = error.code
        except Exception:
            failure = "invalid_stream"
        finally:
            self._finish_lifecycle(turn, (proc.stdin, proc.stdout, proc.stderr),
                                   failure, drain_deadline is not None, detached, pending, map_record)
