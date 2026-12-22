"""Codex exec adapter; no authentication or ~/.codex configuration access."""
from core.connectors._environment import child_environment
from core.connectors.claude import ConnectorError, IdleTimeout, LeaseGate, Session, Turn
from core.connectors.claude import DEFAULT_TURN_TIMEOUT
from ._native import confirm_native
from ._timing import CodexTiming
from ._process import ProcessLifecycle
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


class CodexConnector(ProcessLifecycle, IdleTimeout):
    image_input = True
    interrupt_exit_codes = (1, -signal.SIGINT)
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
                 turn_timeout=DEFAULT_TURN_TIMEOUT, cancel_timeout=10, idle_timeout=None):
        if turn_timeout <= 0 or cancel_timeout <= 0 or not command:
            raise ValueError("positive timeouts and command required")
        if effort is not None and effort not in EFFORTS:
            raise ValueError("explicit reasoning effort required")
        self.gate, self.command = gate, tuple(command)
        self.model, self.effort = model, effort
        self.turn_timeout, self.cancel_timeout = turn_timeout, cancel_timeout
        self.idle_timeout = idle_timeout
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

    def _argv(self, session, images=None):
        model, effort = self._explicit(session)
        # `--config` overrides this process only; it does not write ~/.codex.
        # `exec resume` has no -C/--color (codex-cli 0.165); the child cwd is the workspace.
        # Keep a flag immediately after the last --image value. Even a variadic
        # option must not consume the resume thread id or the stdin placeholder.
        shared = []
        if images is not None:
            for path in images.paths():
                shared.extend(("--image", path))
        shared.extend(("--json", "--skip-git-repo-check", "-m", model,
                       "--config", f'model_reasoning_effort="{effort}"'))
        if session.native_id and not session.fresh:
            argv = [*self.command, "exec", "resume", *shared, session.native_id, "-"]
        else:
            argv = [*self.command, "exec", "--color", "never", *shared, "-C", session.workdir, "-"]
        if any(flag in argv for flag in BYPASS):
            raise ValueError("confirmation bypass is not allowed")
        return argv

    def send(self, session, turn_id, text, *, lease_id, generation, principal, images=None):
        if images is not None and session.external:
            raise ConnectorError("EXTERNAL_ISOLATION_UNAVAILABLE")
        if not turn_id or not isinstance(text, str) or (not text and images is None):
            raise ValueError("turn id and text or images required")
        prompt = text.encode("utf-8")
        if prompt and not prompt.endswith(b"\n"):
            prompt += b"\n"
        with self.gate.hold(session.id, lease_id, generation, principal, session.resource_id) as resource:
            self._check(session, resource)
            old = self.gate.turns.get(resource)
            if (session.state != "idle" or
                    (old and (not old.drained.is_set() or old.state == "unknown"))):
                raise ConnectorError("TURN_STOP_UNCONFIRMED")
            if old and old.id == turn_id:
                raise ConnectorError("CONFLICT")
            argv = self._argv(session, images)
            if session.native_id and not session.fresh:
                self._usage.setdefault(session.native_id, (None, None))
            turn = Turn(turn_id, session, lease_id=lease_id, generation=generation,
                        principal=principal, images=images)
            turn._rerun_input_guard = getattr(session, '_rerun_input_guard', None)
            if turn._rerun_input_guard is not None:
                turn._rerun_input_guard.expect(len(prompt))
            env = child_environment("codex", session.env)
            if session.codex_task_timing and env.get("CODEX_HOME"):
                turn.codex_timing = CodexTiming(env["CODEX_HOME"])
            if images is not None:
                images.check_size(prompt)
                images.check()  # The child can read the paths as soon as it starts.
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
                if session.native_id:
                    self._usage[session.native_id] = (None, None)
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
        if not isinstance(native, str) or not native:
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

    def _canonical(self, raw):
        """Cumulative non-cache input and output. None if this payload reports nothing.

        Codex `input_tokens` includes `cached_input_tokens` (OpenAI usage). A bare
        integer or only `total_tokens` cannot be split into input and output.
        Reasoning tokens are a subset of output and are not added again.
        """
        if raw is None:
            return None
        if type(raw) is int:
            if raw < 0:
                raise ValueError("invalid usage")
            return (None, None)
        if not isinstance(raw, dict):
            raise ValueError("invalid usage")
        inp, out = self._count(raw, "input_tokens"), self._count(raw, "output_tokens")
        cached, total = self._count(raw, "cached_input_tokens"), self._count(raw, "total_tokens")
        self._count(raw, "reasoning_output_tokens")
        self._count(raw, "cache_write_input_tokens")
        if inp is None and out is None:
            return None if total is None else (None, None)
        if inp is not None:
            if cached is None:
                inp = None
            elif cached > inp:
                raise ValueError("invalid usage")
            else:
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
                nxt.append(None)
            elif old is None or new >= old:
                delta.append(None if old is None else new - old)
                nxt.append(new)
            else:
                raise ValueError("invalid usage")
        self._usage[native] = tuple(nxt)
        return tuple(delta)

    def _usage_event(self, turn, raw):
        if not turn.session.native_id:
            raise ValueError("result without native session id")
        current = self._canonical(raw) or (None, None)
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
            state = turn.result_state or turn.state
        payload = dict(state=state, permission_denials=list(seen["denials"]))
        if message:
            payload["message"] = message
        self._emit(turn, "done" if state == "succeeded" else "error", payload)
        if not turn.result_seen and turn.state != "unknown":
            turn.result_state = state
        turn.result_seen = True

    def _map(self, turn, raw, seen):
        if not isinstance(raw, dict):
            raise ValueError("invalid event")
        kind = raw.get("type")
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError("invalid event type")
        native = raw.get("thread_id")
        if native:
            self._native(turn, native)
        if turn.codex_timing is not None:
            turn.codex_timing.observe(raw)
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
                if (turn.images is not None and not turn.result_seen
                        and turn.cancel_at is None and err.get("code") == "unsupported_image"):
                    turn.images.reject()
                self._finish(turn, True, seen, err.get("message") or seen.get("error"))
        elif kind not in ("thread.started", "turn.started"):
            return

    def _run(self, turn, prompt):
        proc, pending, seen = turn.process, bytearray(), {"text": {}, "tools": set(), "denials": []}
        started, failure = time.monotonic(), None
        turn.last_activity = started
        drain_deadline = None
        next_sample, detached = started + 1.0, set()

        def map_record(line):
            self._map(turn, json.loads(line), seen)
            turn.last_activity = time.monotonic()  # A decoded stream event is activity too.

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
                                # Stop delivery, but keep draining until stop is verified.
                                selector.unregister(stream)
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
            if not turn.result_seen and turn.session.native_id:
                self._usage[turn.session.native_id] = (None, None)
            self._finish_lifecycle(turn, (proc.stdin, proc.stdout, proc.stderr),
                                   failure, drain_deadline is not None, detached, pending, map_record)
