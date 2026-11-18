"""Codex exec adapter; no authentication or ~/.codex configuration access."""
from core.connectors._environment import child_environment
from core.connectors.claude import ConnectorError, LeaseGate, Session, Turn
import errno
import json
import os
from pathlib import Path
import selectors
import signal
import subprocess
import threading
import time


EFFORTS = ("low", "medium", "high", "xhigh", "max")
# Item types that are tool activity. Reasoning is not user-visible text.
TOOLS = {
    "command_execution": "command",
    "file_change": "file_change",
    "mcp_tool_call": "mcp",
    "web_search": "web_search",
    "collab_tool_call": "collab",
    "todo_list": "todo",
}
# Flags that skip confirmation. Never passed, even if a caller asks for them.
BYPASS = ("--dangerously-bypass-approvals-and-sandbox", "--dangerously-bypass-hook-trust",
          "--approve-for-me", "--full-auto", "--yolo")


class CodexConnector:
    external_isolation = 'none'
    """One `codex exec --json` process per turn. The service owns leases and the ledger.

    The CLI assigns the thread id (`thread.started`); this adapter cannot pre-bind one.
    Later turns use `codex exec resume <thread_id> -`. The prompt is stdin, never an argument.
    """
    capabilities = dict(resume=True, stream_json=True, interrupt=True,
                        json_schema=None, sandbox="unknown",
                        native_resume_exclusive=False, plan_mode_read_only=None,
                        service_lease_required=True)

    def __init__(self, gate, *, command=("codex",), model=None, effort=None,
                 turn_timeout=300, cancel_timeout=10):
        if turn_timeout <= 0 or cancel_timeout <= 0 or not command:
            raise ValueError("positive timeouts and command required")
        if effort is not None and effort not in EFFORTS:
            raise ValueError("explicit reasoning effort required")
        self.gate, self.command = gate, tuple(command)
        self.model, self.effort = model, effort
        self.turn_timeout, self.cancel_timeout = turn_timeout, cancel_timeout
        self._usage = {}  # native thread id -> cumulative (input, output)

    def start(self, session_id, workdir, *, lease_id, generation, principal):
        with self.gate.hold(session_id, lease_id, generation, principal) as resource:
            if not session_id or not Path(workdir).is_dir():
                raise ValueError("session id and existing workdir required")
            return Session(session_id, str(Path(workdir).resolve()), resource)

    def _bind(self, native_id, resource):
        key = ("codex", native_id)
        if self.gate.native_resources.setdefault(key, resource) != resource:
            raise ConnectorError("CONFLICT")

    def _check(self, session, resource):
        if session.resource_id != resource:
            raise ConnectorError("CONFLICT")
        if session.native_id:
            self._bind(session.native_id, resource)

    def _explicit(self, session):
        model = session.model or self.model
        effort = session.effort or self.effort
        if (not isinstance(model, str) or not model or model[:1] == "-"
                or any(ch.isspace() for ch in model) or effort not in EFFORTS):
            raise ValueError("explicit model and reasoning effort required")
        return model, effort

    def _argv(self, session):
        model, effort = self._explicit(session)
        # `--config` overrides this process only; it does not write ~/.codex.
        # `exec resume` has no -C/--color (codex-cli 0.165); the child cwd is the workspace.
        shared = ["--json", "--skip-git-repo-check", "-m", model,
                  "--config", f'model_reasoning_effort="{effort}"']
        if session.native_id and not session.fresh:
            argv = [*self.command, "exec", "resume", *shared, session.native_id, "-"]
        else:
            argv = [*self.command, "exec", "--color", "never", *shared, "-C", session.workdir, "-"]
        if any(flag in argv for flag in BYPASS):
            raise ValueError("confirmation bypass is not allowed")
        return argv

    def send(self, session, turn_id, text, *, lease_id, generation, principal):
        if not turn_id or not isinstance(text, str) or not text:
            raise ValueError("turn id and nonempty text required")
        prompt = text.encode("utf-8")
        if not prompt.endswith(b"\n"):
            prompt += b"\n"
        with self.gate.hold(session.id, lease_id, generation, principal, session.resource_id) as resource:
            self._check(session, resource)
            argv = self._argv(session)  # Refuse before a turn exists, so config is not consulted.
            old = self.gate.turns.get(resource)
            if (session.state != "idle" or
                    (old and (not old.drained.is_set() or old.state == "unknown"))):
                raise ConnectorError("TURN_STOP_UNCONFIRMED")
            if old and old.id == turn_id:
                raise ConnectorError("CONFLICT")
            turn = Turn(turn_id, session, lease_id=lease_id, generation=generation, principal=principal)
            self.gate.turns[resource] = session.turn = turn
            session.state = "busy"
            env = child_environment("codex", session.env)
            try:
                turn.process = subprocess.Popen(argv, cwd=session.workdir, env=env,
                                                stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                                stderr=subprocess.PIPE, start_new_session=True)
            except OSError:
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
            if turn.cancel_at is None:
                try:
                    self.gate.signal(turn, (lease_id, generation, principal), signal.SIGINT)
                except ProcessLookupError:
                    raise ConnectorError("CONFLICT") from None
                except OSError:
                    raise ConnectorError("SIGNAL_FAILED") from None
                turn.cancel_at = time.monotonic()
                turn.state = "cancel_pending"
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
        if turn.state != "unknown":
            self._emit(turn, "error", dict(code=reason, state="unknown"))
            turn.state = turn.session.state = "unknown"

    def _native(self, turn, native):
        if not isinstance(native, str) or not native:
            raise ValueError("invalid native id")
        if turn.session.native_id and native != turn.session.native_id:
            raise ValueError("native id changed")
        self._bind(native, turn.session.resource_id)
        turn.session.native_id, turn.session.fresh = native, False

    @staticmethod
    def _count(raw, name):
        if name not in raw or raw[name] is None:
            return None
        value = raw[name]
        if type(value) is not int or value < 0:
            raise ValueError("invalid usage")
        return value

    def _canonical(self, raw):
        """Cumulative non-cache input and output. None if this payload reports nothing.

        Codex `input_tokens` includes `cached_input_tokens` (OpenAI usage). A bare
        integer or only `total_tokens` is booked entirely to input. Reasoning tokens
        are a subset of output and are not added again.
        """
        if raw is None:
            return None
        if type(raw) is int:
            if raw < 0:
                raise ValueError("invalid usage")
            return (raw, 0)
        if not isinstance(raw, dict):
            raise ValueError("invalid usage")
        inp, out = self._count(raw, "input_tokens"), self._count(raw, "output_tokens")
        cached, total = self._count(raw, "cached_input_tokens"), self._count(raw, "total_tokens")
        self._count(raw, "reasoning_output_tokens")
        self._count(raw, "cache_write_input_tokens")
        if inp is None and out is None:
            return None if total is None else (total, 0)
        if inp is not None and cached is not None:
            if cached > inp:
                raise ValueError("invalid usage")
            inp -= cached
        return (inp, out)

    def _delta(self, native, current):
        prev = self._usage.get(native)
        if prev is None:
            self._usage[native] = current
            return current
        delta, nxt = [], []
        for new, old in zip(current, prev):
            if new is None:
                delta.append(None)
                nxt.append(old)
            elif old is None or new >= old:
                delta.append(new if old is None else new - old)
                nxt.append(new)
            else:
                raise ValueError("invalid usage")
        self._usage[native] = tuple(nxt)
        return tuple(delta)

    def _usage_event(self, turn, raw):
        if not turn.session.native_id:
            raise ValueError("result without native session id")
        current = self._canonical(raw)
        if current is None:
            reported = (None, None)
        else:
            reported = self._delta(turn.session.native_id, current)
        self._emit(turn, "usage", dict(input_tokens=reported[0], output_tokens=reported[1],
                                       context_used=None, context_size=None))

    def _text(self, turn, item, seen):
        text, item_id = item.get("text"), item.get("id")
        if not isinstance(text, str) or not isinstance(item_id, str) or not item_id:
            raise ValueError("invalid agent message")
        prev = seen["text"].get(item_id, "")
        if not text.startswith(prev):
            raise ValueError("agent message replaced")
        seen["text"][item_id] = text
        self._emit(turn, "text", text[len(prev):])

    def _tool(self, turn, phase, item, seen):
        item_id = item.get("id")
        if not isinstance(item_id, str) or not item_id:
            raise ValueError("invalid item")
        payload = dict(item)
        status = item.get("status")
        if status in ("failed", "declined") or item.get("error"):
            payload["is_error"] = True
        if item_id not in seen["tools"]:
            self._emit(turn, "tool_call", payload)
            seen["tools"].add(item_id)
        if phase == "item.completed":
            self._emit(turn, "tool_result", payload)
            if item.get("type") == "command_execution" and status == "declined":
                seen["denials"].append(dict(tool_name="command", command=item.get("command")))

    def _finish(self, turn, failed, seen, message=None):
        # A successful turn.completed after cancel is not a cancel receipt.
        state = ("interrupted" if failed else "unknown") if turn.cancel_at else (
            "failed" if failed else "succeeded")
        if turn.result_seen or turn.state == "unknown":
            state = turn.state
        payload = dict(state=state, permission_denials=list(seen["denials"]))
        if message:
            payload["message"] = message
        self._emit(turn, "done" if state == "succeeded" else "error", payload)
        if not turn.result_seen and turn.state != "unknown":
            turn.state = state
        turn.result_seen = True

    def _map(self, turn, raw, seen):
        if not isinstance(raw, dict):
            raise ValueError("invalid event")
        native = raw.get("thread_id")
        if native:
            self._native(turn, native)
        kind = raw.get("type")
        if kind in ("item.started", "item.updated", "item.completed"):
            item = raw.get("item")
            if not isinstance(item, dict):
                raise ValueError("invalid item")
            item_type = item.get("type")
            if item_type == "agent_message":
                self._text(turn, item, seen)
            elif item_type == "reasoning":
                return  # Thinking stays out of the transcript.
            elif item_type in TOOLS:
                self._tool(turn, kind, item, seen)
        elif kind == "error":
            message = raw.get("message")
            if isinstance(message, str):
                seen["error"] = message
        elif kind in ("turn.completed", "turn.failed"):
            self._usage_event(turn, raw.get("usage"))
            if kind == "turn.completed":
                self._finish(turn, False, seen)
            else:
                err = raw.get("error") if isinstance(raw.get("error"), dict) else {}
                self._finish(turn, True, seen, err.get("message") or seen.get("error"))
        elif kind not in ("thread.started", "turn.started", None):
            return

    @staticmethod
    def _kill(turn):
        try:
            os.killpg(turn.process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass

    @staticmethod
    def _stopped(turn):
        try:
            os.killpg(turn.process.pid, 0)
        except OSError as error:
            return error.errno == errno.ESRCH
        return False

    def _run(self, turn, prompt):
        proc, pending, seen = turn.process, bytearray(), {"text": {}, "tools": set(), "denials": []}
        started, failure = time.monotonic(), None
        try:
            with selectors.DefaultSelector() as selector:
                for stream in (proc.stdin, proc.stdout, proc.stderr):
                    os.set_blocking(stream.fileno(), False)
                    selector.register(stream, selectors.EVENT_WRITE if stream is proc.stdin else selectors.EVENT_READ)
                sent = 0
                while selector.get_map() or proc.poll() is None:
                    now = time.monotonic()
                    if now - started > self.turn_timeout or (
                            turn.cancel_at is not None and now - turn.cancel_at > self.cancel_timeout):
                        failure = "receipt_timeout" if not turn.result_seen else "drain_timeout"
                        break
                    for key, _ in selector.select(.05):
                        stream = key.fileobj
                        if stream is proc.stdin:
                            try:
                                sent += self.gate.write(turn, stream.fileno(), prompt[sent:sent + 65536],
                                                        check_running=True)
                            except BrokenPipeError:
                                sent = len(prompt)
                            if sent == len(prompt):
                                selector.unregister(stream)
                                stream.close()
                            continue
                        chunk = os.read(stream.fileno(), 65536)
                        if not chunk:
                            selector.unregister(stream)
                            continue
                        if stream is proc.stderr:
                            continue
                        pending.extend(chunk)
                        while b"\n" in pending:
                            line, _, rest = pending.partition(b"\n")
                            pending = bytearray(rest)
                            if len(line) > 1024 * 1024:
                                raise ValueError("oversize record")
                            if line.strip():
                                with self.gate.lock:
                                    self._map(turn, json.loads(line), seen)
                        if len(pending) > 1024 * 1024:
                            raise ValueError("oversize record")
                if pending.strip() and not failure:
                    with self.gate.lock:
                        self._map(turn, json.loads(pending), seen)
        except ConnectorError as error:
            failure = error.code
        except (OSError, ValueError, TypeError, KeyError, AttributeError, json.JSONDecodeError):
            failure = "invalid_stream"
        finally:
            self._kill(turn)
            proc.wait()
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                stream.close()
            with self.gate.lock:
                turn.stopped = self._stopped(turn)
                # A failure receipt can explain a normal nonzero exit. Signals
                # and nonzero exits after success leave the execution unknown.
                reported_failure = (proc.returncode > 0 and turn.cancel_at is None and
                                    turn.state == "failed")
                abnormal_exit = proc.returncode != 0 and not reported_failure
                if failure or abnormal_exit or not turn.result_seen or not turn.stopped:
                    self._unknown(turn, failure or ("abnormal_exit" if abnormal_exit else "missing_result"))
                elif turn.state == "unknown":
                    turn.session.state = "unknown"
                else:
                    turn.session.state = "idle"
                turn.drained.set()
                turn.events.put(None)
