"""Antigravity (`agy`) connector, catalog, probe, wiring and supervisor tests.

Running this file with `-p` launches the synthetic `agy` CLI and exits.
No external model call or real `~/.gemini` file access ever occurs.
"""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def fake_main():
    """Synthetic `agy -p "" --input-format stream-json --output-format stream-json`."""
    args = sys.argv[1:]
    raw_stdin = sys.stdin.read()
    lines = [line for line in raw_stdin.splitlines() if line.strip()]
    assert len(lines) == 1, f"expected single NDJSON stdin line, got {raw_stdin!r}"
    envelope = json.loads(lines[0])
    assert envelope.get("event") == "user", envelope
    blocks = envelope["message"]["content"]
    assert isinstance(blocks, list) and blocks[0]["type"] == "text", envelope
    prompt_text = blocks[0]["text"]
    request = json.loads(prompt_text) if prompt_text.startswith("{") else {"prompt": prompt_text}
    mode = request.get("mode", "basic")

    native = request.get("native", "conv-synth-001")
    if "--conversation" in args:
        native = args[args.index("--conversation") + 1]

    with open("fake-agy-calls.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps({
            "args": args,
            "stdin_raw": raw_stdin,
            "envelope": envelope,
            "env": {k: v for k, v in os.environ.items()
                    if k.startswith(("ANPAI_", "XDG_")) or k in ("PATH", "ANTHROPIC_API_KEY", "OPENAI_API_KEY")},
        }, ensure_ascii=False) + "\n")

    def emit(obj):
        os.write(1, (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def finish(status="SUCCESS", usage=None, extra=None):
        result = {"conversation_id": native, "status": status}
        if usage is not None:
            result["usage"] = usage
        if extra:
            result.update(extra)
        emit({"event": "result", "result": result})

    def cancel(signum, frame):
        if mode == "ignore_sigint":
            return
        if mode == "exit_without_receipt":
            sys.exit(130)
        if mode == "cancel_receipt":
            emit({"event": "step_update", "step_update": {"text_delta": "中断前"}})
            finish(status="CANCELLED", extra={"message": "interrupted"})
            sys.exit(0)
        sys.exit(130)

    signal.signal(signal.SIGINT, cancel)

    if mode == "die":
        os.kill(os.getpid(), signal.SIGKILL)

    if mode == "local_command_result":
        emit({"event": "command_result", "conversation_id": "",
              "command_result": {"output": "本地命令输出"}})
        emit({"event": "result", "result": {
            "conversation_id": "", "status": "SUCCESS", "response": "本地命令输出",
        }})
        sys.exit(0)
    if mode == "local_command_response_only":
        emit({"event": "result", "result": {
            "conversation_id": "", "status": "SUCCESS", "response": "仅回执本地命令",
        }})
        sys.exit(0)
    if mode == "result_missing_native":
        emit({"event": "result", "result": {"status": "SUCCESS", "response": "无会话ID"}})
        sys.exit(0)

    emit({"event": "init", "conversation_id": native, "model": "gemini-4-neon-high"})

    if mode == "invalid_json":
        os.write(1, b"{broken\n")
        sys.exit(0)
    if mode == "mismatch_native":
        emit({"event": "init", "conversation_id": "conv-other-999"})
        sys.exit(0)
    if mode == "missing_result":
        emit({"event": "step_update", "step_update": {"text_delta": "半截输出"}})
        sys.exit(0)
    if mode == "abnormal_exit":
        emit({"event": "step_update", "step_update": {"text_delta": "崩溃前"}})
        sys.exit(42)
    if mode == "stall":
        emit({"event": "step_update", "step_update": {"text_delta": "就绪"}})
        while True:
            time.sleep(0.05)
    if mode in ("exit_without_receipt", "cancel_receipt", "ignore_sigint"):
        child = subprocess.Popen(
            [sys.executable, "-c", "import time; time.sleep(60)"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        Path(request.get("tag", "child") + ".pid").write_text(str(child.pid), encoding="utf-8")
        emit({"event": "step_update", "step_update": {"text_delta": "就绪"}})
        while True:
            time.sleep(0.05)

    if mode == "error_event":
        emit({"event": "error", "message": "quota exceeded"})
        sys.exit(0)
    if mode == "result_failed":
        finish(status="ERROR", usage={"input_tokens": 12, "output_tokens": 0}, extra={"message": "model failed"})
        sys.exit(0)
    if mode == "response_fallback":
        finish(status="SUCCESS", usage={"input_tokens": 20, "output_tokens": 5}, extra={"response": "仅结果文本"})
        sys.exit(0)
    if mode == "tool_step_lifecycle":
        # Two ACTIVE frames + one DONE frame for step_index=3 without id/call_id.
        emit({"event": "step_update", "step_update": {
            "step_index": 3, "step_type": "tool", "state": "ACTIVE",
            "tool_info": {"name": "read_file", "arguments": {"path": "README.md"}},
        }})
        emit({"event": "step_update", "step_update": {
            "step_index": 3, "step_type": "tool", "state": "ACTIVE",
            "tool_info": {"name": "read_file", "arguments": {"path": "README.md"}},
        }})
        emit({"event": "step_update", "step_update": {
            "step_index": 3, "step_type": "tool", "state": "DONE",
            "tool_info": {"name": "read_file", "status": "completed", "output": "readme-body"},
        }})
        # Second tool step denied on DONE.
        emit({"event": "step_update", "step_update": {
            "step_index": 4, "step_type": "tool", "state": "ACTIVE",
            "tool_info": {"name": "write_file", "arguments": {"path": "x.txt"}},
        }})
        emit({"event": "step_update", "step_update": {
            "step_index": 4, "step_type": "tool", "state": "DONE",
            "tool_info": {"name": "write_file", "status": "denied", "output": "permission denied"},
        }})
        finish(status="SUCCESS", usage={"input_tokens": 30, "output_tokens": 10}, extra={"response": "完成"})
        sys.exit(0)
    if mode == "assistant_blocks":
        emit({"event": "step_update", "step_update": {"delta": {"type": "thinking_delta", "text": "内部思考"}}})
        emit({"event": "step_update", "step_update": {"text_delta": "流式"}})
        emit({"event": "assistant", "message": {"role": "assistant", "content": [
            {"type": "thinking", "text": "不应泄露的思考"},
            {"type": "text", "text": "不应重复的快照"},
            {"type": "tool_use", "id": "tool-1", "name": "read_file", "input": {"path": "a.py"}},
        ]}})
        emit({"event": "tool_result", "tool_result": {
            "id": "tool-1", "name": "read_file", "status": "declined", "output": "permission denied",
        }})
        finish(status="SUCCESS", usage={"input_tokens": 50, "output_tokens": 15, "thinking_tokens": 8})
        sys.exit(0)

    # Default "basic" mode: remember/recall across turns + streaming text + tool call/result + usage.
    state_file = Path("fake-agy-state.json")
    if request.get("remember"):
        state_file.write_text(json.dumps(request["remember"]), encoding="utf-8")
    body_text = json.loads(state_file.read_text(encoding="utf-8")) if request.get("recall") else "第二段🙂"
    emit({"event": "step_update", "step_update": {"state": "ACTIVE", "text_delta": "第一段\n"}})
    emit({"event": "step_update", "step_update": {"state": "ACTIVE", "text_delta": body_text}})
    emit({"event": "tool_call", "tool_call": {"id": "call-1", "name": "run_command", "arguments": {"cmd": "ls"}}})
    emit({"event": "tool_result", "tool_result": {"id": "call-1", "name": "run_command", "status": "completed", "output": "ok"}})
    finish(status="SUCCESS", usage={
        "input_tokens": 120, "output_tokens": 35, "thinking_tokens": 10,
        "cache_read_tokens": 40, "total_tokens": 165,
    })
    sys.exit(0)


if __name__ == "__main__" and sys.argv[1:2] == ["-p"]:
    try:
        fake_main()
    except Exception as exc:  # noqa: BLE001
        Path("fake-agy-error.txt").write_text(repr(exc), encoding="utf-8")
        raise
    raise SystemExit(0)


import tempfile
import unittest
from unittest import mock

from core.backend import ConnectorError as Refused, ledger
from core.connectors._environment import child_environment
from core.connectors._process import _process_key
from core.connectors.agy import AgyConnector, BYPASS, EFFORTS
from core.connectors.catalog import Model, ModelCatalog, _DiscoveryError, parse_agy
from core.connectors.claude import ConnectorError, LeaseGate, Session
from core.connectors.service import CLIProbe
from core.connectors.supervisor import configuration
from core.connectors.wiring import AGY_EFFORTS, NativeCLI, production_connectors


class LeaseStatus:
    def __init__(self):
        self.handle, self.generation, self.valid = "window", 1, True

    def __call__(self, session_id, *, lease_id, generation, principal):
        return dict(
            resource_id="resource",
            can_write=self.valid and lease_id == self.handle and generation == self.generation and principal == "owner",
        )


class AgyConnectorTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.authority = LeaseStatus()
        self.gate = LeaseGate(self.authority)
        self.cli = AgyConnector(
            self.gate,
            command=(sys.executable, str(Path(__file__).resolve())),
            model="gemini-4-neon-high",
            effort="default",
            turn_timeout=5,
            cancel_timeout=0.6,
        )
        self.session = self.cli.start("s1", self.tmp.name, **self.lease())
        self.turns = []
        self.addCleanup(self.stop)

    def lease(self):
        return dict(lease_id=self.authority.handle, generation=self.authority.generation, principal="owner")

    def stop(self):
        for turn in self.turns:
            if not turn.drained.is_set() and turn.process:
                self.cli._kill(turn)
                turn.wait(5)

    def send(self, session=None, **request):
        target = session or self.session
        turn = self.cli.send(target, f"t{len(self.turns)}", json.dumps(request, ensure_ascii=False), **self.lease())
        self.turns.append(turn)
        return turn

    def collect(self, turn):
        turn.wait(5)
        events = list(turn.read(timeout=1))
        outputs = [e["data"] for e in events if e["type"] == "session.output"]
        return events, outputs

    def wait_ready(self, turn):
        event = turn.events.get(timeout=3)
        self.assertEqual(event["type"], "session.output")
        self.assertEqual(event["data"]["chunk"], "就绪")

    def calls(self):
        path = Path(self.tmp.name, "fake-agy-calls.jsonl")
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def child_identity(self, tag):
        marker = Path(self.tmp.name, tag + ".pid")
        deadline = time.monotonic() + 4
        value = ""
        while time.monotonic() < deadline:
            if marker.exists():
                value = marker.read_text(encoding="utf-8").strip()
                if value.isdigit():
                    break
            time.sleep(0.01)
        self.assertTrue(value.isdigit(), tag)
        pid = int(value)
        identity = _process_key(self.cli._process_info(pid))

        def cleanup():
            try:
                if _process_key(self.cli._process_info(pid)) == identity:
                    os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

        self.addCleanup(cleanup)
        return identity

    def alive(self, identity):
        pid = identity[0]
        try:
            current = self.cli._process_info(pid)
            entry = self.cli._process_table().get(pid)
            return _process_key(current) == identity and entry is not None and not entry[3].startswith("Z")
        except OSError:
            return False

    def assert_stopped(self, identity):
        deadline = time.monotonic() + 3
        while self.alive(identity) and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertFalse(self.alive(identity))

    def test_first_turn_stream_tools_usage_binding_and_second_turn_resume(self):
        self.session.env["ANPAI_SESSION"] = "service-issued"
        turn1 = self.send(remember="记忆标记-🙂")
        events, outputs = self.collect(turn1)

        self.assertEqual(turn1.state, "succeeded")
        self.assertEqual(self.session.native_id, "conv-synth-001")
        self.assertFalse(self.session.fresh)
        self.assertEqual(self.gate.native_resources[("antigravity", "conv-synth-001")], "resource")
        self.assertEqual("".join(o["chunk"] for o in outputs), "第一段\n第二段🙂")

        offset = 0
        for out in outputs:
            self.assertEqual(out["offset"], offset)
            self.assertFalse(out["late"])
            offset += len(out["chunk"].encode("utf-8"))

        kinds = [e["data"]["kind"] for e in events if e["type"] == "session.turn_event"]
        self.assertEqual(kinds, ["tool_call", "tool_result", "usage", "done"])
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual(usage, dict(input_tokens=120, output_tokens=35, context_used=None, context_size=None))

        call1 = self.calls()[0]
        self.assertEqual(call1["args"], [
            "-p", "", "--input-format", "stream-json", "--output-format", "stream-json",
            "--model", "gemini-4-neon-high",
        ])
        self.assertNotIn("--effort", call1["args"])
        self.assertNotIn("--conversation", call1["args"])
        self.assertNotIn("记忆标记", " ".join(call1["args"]))
        self.assertEqual(call1["envelope"]["event"], "user")
        self.assertIn("记忆标记-🙂", call1["envelope"]["message"]["content"][0]["text"])
        self.assertEqual(call1["env"].get("ANPAI_SESSION"), "service-issued")

        # Validate stream events against contracts/ws.schema.json when jsonschema is installed.
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            Draft202012Validator = None
        if Draft202012Validator is not None:
            schema = json.loads(Path("contracts/ws.schema.json").read_text(encoding="utf-8"))
            validator = Draft202012Validator(schema)
            for seq, event in enumerate(events, 1):
                validator.validate(dict(version=1, epoch="test", seq=seq, **event))

        # Second turn passes --conversation <native_id> and recalls context.
        turn2 = self.send(recall=True)
        _, outputs2 = self.collect(turn2)
        self.assertEqual(turn2.state, "succeeded")
        self.assertIn("记忆标记-🙂", "".join(o["chunk"] for o in outputs2))
        call2 = self.calls()[1]
        idx = call2["args"].index("--conversation")
        self.assertEqual(call2["args"][idx + 1], "conv-synth-001")

    def test_assistant_blocks_thinking_filtered_and_response_fallback(self):
        turn = self.send(mode="assistant_blocks")
        events, outputs = self.collect(turn)
        self.assertEqual(turn.state, "succeeded")
        text = "".join(o["chunk"] for o in outputs)
        self.assertEqual(text, "流式")
        self.assertNotIn("内部思考", text)
        self.assertNotIn("不应泄露的思考", text)
        self.assertNotIn("不应重复的快照", text)
        tool_result = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "tool_result")
        self.assertTrue(tool_result.get("is_error"))
        done = events[-1]["data"]["payload"]
        self.assertEqual(done["permission_denials"], [{"tool_name": "read_file"}])

        turn2 = self.send(mode="response_fallback")
        _, outputs2 = self.collect(turn2)
        self.assertEqual(turn2.state, "succeeded")
        self.assertEqual("".join(o["chunk"] for o in outputs2), "仅结果文本")

    def test_tool_step_update_correlates_active_and_done_by_step_index(self):
        turn = self.send(mode="tool_step_lifecycle")
        events, outputs = self.collect(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertEqual("".join(o["chunk"] for o in outputs), "完成")

        turn_events = [e["data"] for e in events if e["type"] == "session.turn_event"]
        kinds = [e["kind"] for e in turn_events]
        self.assertEqual(kinds, ["tool_call", "tool_result", "tool_call", "tool_result", "usage", "done"])

        call1, res1, call2, res2 = (e["payload"] for e in turn_events[:4])
        self.assertEqual(call1["id"], "step-3")
        self.assertEqual(call1["name"], "read_file")
        self.assertEqual(res1["id"], "step-3")
        self.assertEqual(res1["tool_use_id"], "step-3")
        self.assertEqual(res1["content"], "readme-body")
        self.assertNotIn("is_error", res1)

        self.assertEqual(call2["id"], "step-4")
        self.assertEqual(call2["name"], "write_file")
        self.assertEqual(res2["id"], "step-4")
        self.assertEqual(res2["content"], "permission denied")
        self.assertIs(res2["is_error"], True)

        done = turn_events[-1]["payload"]
        self.assertEqual(done["permission_denials"], [{"tool_name": "write_file"}])

    def test_local_command_result_and_empty_conversation_id_finish_without_binding(self):
        for mode, expected_text in (
            ("local_command_result", "本地命令输出"),
            ("local_command_response_only", "仅回执本地命令"),
        ):
            with self.subTest(mode=mode):
                gate = LeaseGate(self.authority)
                cli = AgyConnector(gate, command=self.cli.command, model="gemini-4-neon-high",
                                   turn_timeout=3, cancel_timeout=0.5)
                session = cli.start("s-" + mode, self.tmp.name, **self.lease())
                turn = cli.send(session, "t-" + mode, json.dumps({"mode": mode}), **self.lease())
                self.turns.append(turn)
                events, outputs = self.collect(turn)
                self.assertEqual((turn.state, session.state), ("succeeded", "idle"))
                self.assertEqual("".join(o["chunk"] for o in outputs), expected_text)
                self.assertIsNone(session.native_id)
                self.assertEqual(gate.native_resources, {})
                self.assertEqual(events[-1]["data"]["kind"], "done")

        # A non-command result missing conversation_id still fails closed.
        gate = LeaseGate(self.authority)
        cli = AgyConnector(gate, command=self.cli.command, model="gemini-4-neon-high",
                           turn_timeout=3, cancel_timeout=0.5)
        session = cli.start("s-missing-native", self.tmp.name, **self.lease())
        turn = cli.send(session, "t-missing-native", json.dumps({"mode": "result_missing_native"}), **self.lease())
        self.turns.append(turn)
        events, _ = self.collect(turn)
        self.assertEqual((turn.state, session.state), ("unknown", "unknown"))
        self.assertEqual(events[-1]["data"]["payload"]["code"], "invalid_stream")

    def test_effort_omits_default_and_passes_explicit_values(self):
        for effort in ("low", "medium", "high", "xhigh", "max"):
            with self.subTest(effort=effort):
                self.session.effort = effort
                argv = self.cli._argv(self.session)
                idx = argv.index("--effort")
                self.assertEqual(argv[idx + 1], effort)
        for effort in ("default", None):
            with self.subTest(effort=effort):
                self.session.effort = effort
                argv = self.cli._argv(self.session)
                self.assertNotIn("--effort", argv)
        self.session.effort = "ultra"
        with self.assertRaises(ValueError):
            self.cli._argv(self.session)
        with self.assertRaises(ValueError):
            AgyConnector(self.gate, effort="none")

    def test_bypass_flags_hard_blocked(self):
        for flag in (*BYPASS, "--dangerously-skip-permissions=true", "--yolo=1", "--full-auto=yes"):
            with self.subTest(flag=flag):
                self.cli.command = ("agy", flag)
                with self.assertRaisesRegex(ValueError, "bypass"):
                    self.cli._argv(self.session)
                with self.assertRaisesRegex(ValueError, "bypass"):
                    self.cli.send(self.session, "bypass-turn", "hello", **self.lease())
        self.assertEqual(self.session.state, "idle")

    def test_conversation_id_cross_session_conflict_and_change_blocked(self):
        # Pre-bind the native id to another resource -> conflict on first turn.
        self.gate.native_resources[("antigravity", "conv-foreign")] = "other-resource"
        turn = self.send(native="conv-foreign")
        events, _ = self.collect(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertEqual(events[-1]["data"]["payload"]["code"], "CONFLICT")
        self.assertIsNone(self.session.native_id)

        # Fresh session: changing conversation_id mid-turn fails closed.
        s2 = self.cli.start("s2", self.tmp.name, **self.lease())
        self.gate.turns.pop("resource", None)
        turn2 = self.send(session=s2, mode="mismatch_native")
        events2, _ = self.collect(turn2)
        self.assertEqual(turn2.state, "unknown")
        self.assertEqual(events2[-1]["data"]["payload"]["code"], "invalid_stream")

    def test_rerun_input_guard_and_lease_write_fencing(self):
        guard = mock.Mock()
        guard.hold.return_value = mock.MagicMock(__enter__=mock.Mock(), __exit__=mock.Mock(return_value=False))
        self.session._rerun_input_guard = guard
        payload = json.dumps({"mode": "basic"})
        expected = (json.dumps({"event": "user", "message": {"content": [{"type": "text", "text": payload}]}},
                               ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        with mock.patch.object(self.gate, "write", wraps=self.gate.write) as write_spy:
            turn = self.cli.send(self.session, "guarded", payload, **self.lease())
            self.turns.append(turn)
            self.assertEqual(turn.wait(5), "succeeded")
        guard.expect.assert_called_once_with(len(expected))
        guard.wrote.assert_called_once_with(len(expected))
        write_spy.assert_called_once_with(turn, mock.ANY, expected, check_running=True)

    def test_interrupt_stops_process_group_and_descendants_and_allows_next_turn(self):
        for mode, expected_stop_kind in (("exit_without_receipt", "execution_stopped"),
                                         ("cancel_receipt", "cancel_receipt"),
                                         ("ignore_sigint", "execution_stopped")):
            with self.subTest(mode=mode):
                turn = self.send(mode=mode, tag=mode)
                self.wait_ready(turn)
                child = self.child_identity(mode)
                self.cli.interrupt(self.session, **self.lease())
                self.collect(turn)
                self.assertEqual((turn.state, self.session.state), ("interrupted", "idle"))
                self.assertEqual(turn.stop_kind, expected_stop_kind)
                self.assertTrue(turn.stopped and turn.drained.is_set())
                self.assertIn(child[0], turn.cancel_processes)
                self.assert_stopped(child)
        # Next turn succeeds and carries --conversation.
        nxt = self.send()
        self.collect(nxt)
        self.assertEqual(nxt.state, "succeeded")
        self.assertIn("--conversation", self.calls()[-1]["args"])

    def test_timeout_abnormal_exit_and_invalid_stream_converge_to_unknown(self):
        for mode, expected_code in (("abnormal_exit", "abnormal_exit"),
                                    ("missing_result", "missing_result"),
                                    ("invalid_json", "invalid_stream"),
                                    ("die", "abnormal_exit")):
            with self.subTest(mode=mode):
                gate = LeaseGate(self.authority)
                cli = AgyConnector(gate, command=self.cli.command, model="gemini-4-neon-high",
                                   turn_timeout=3, cancel_timeout=0.5)
                session = cli.start("s-" + mode, self.tmp.name, **self.lease())
                turn = cli.send(session, "t-" + mode, json.dumps({"mode": mode}), **self.lease())
                self.turns.append(turn)
                events, _ = self.collect(turn)
                self.assertEqual((turn.state, session.state), ("unknown", "unknown"))
                self.assertEqual(events[-1]["data"]["payload"]["code"], expected_code)
                with self.assertRaisesRegex(ConnectorError, "TURN_STOP_UNCONFIRMED"):
                    cli.send(session, "after-" + mode, "next", **self.lease())

        # Turn timeout converges to unknown with receipt_timeout.
        gate = LeaseGate(self.authority)
        cli = AgyConnector(gate, command=self.cli.command, model="gemini-4-neon-high",
                           turn_timeout=0.3, cancel_timeout=0.3)
        session = cli.start("s-timeout", self.tmp.name, **self.lease())
        turn = cli.send(session, "t-timeout", json.dumps({"mode": "stall"}), **self.lease())
        self.turns.append(turn)
        events, _ = self.collect(turn)
        self.assertEqual((turn.state, session.state), ("unknown", "unknown"))
        self.assertEqual(events[-1]["data"]["payload"]["code"], "receipt_timeout")

    def test_error_event_and_failed_result_report_failed_state(self):
        for mode, expected_msg in (("error_event", "quota exceeded"), ("result_failed", "model failed")):
            with self.subTest(mode=mode):
                turn = self.send(mode=mode)
                events, _ = self.collect(turn)
                self.assertEqual((turn.state, self.session.state), ("failed", "idle"))
                self.assertEqual(events[-1]["data"]["kind"], "error")
                self.assertEqual(events[-1]["data"]["payload"]["message"], expected_msg)

    def test_external_session_rejected(self):
        self.assertEqual(AgyConnector.external_isolation, "none")
        self.session.external = True
        with self.assertRaisesRegex(ConnectorError, "EXTERNAL_ISOLATION_UNAVAILABLE"):
            self.cli.send(self.session, "ext-1", "untrusted", **self.lease())
        self.assertEqual(self.session.state, "idle")

    def test_resume_requires_confirmed_and_verified_stop(self):
        turn = self.send()
        self.collect(turn)
        self.assertEqual(turn.state, "succeeded")
        with self.assertRaisesRegex(ConnectorError, "CONFLICT"):
            self.cli.resume(self.session, "s2", confirmed=False, **self.lease())
        resumed = self.cli.resume(self.session, "s2", confirmed=True, **self.lease())
        self.assertEqual(resumed.native_id, "conv-synth-001")
        self.assertEqual(self.session.state, "ended")
        turn2 = self.send(session=resumed)
        self.collect(turn2)
        self.assertEqual(turn2.state, "succeeded")
        self.assertIn("--conversation", self.calls()[-1]["args"])

        # An unconfirmed/crashed turn blocks resume.
        crash = self.send(session=resumed, mode="abnormal_exit")
        self.collect(crash)
        self.assertEqual(crash.state, "unknown")
        with self.assertRaisesRegex(ConnectorError, "TURN_STOP_UNCONFIRMED"):
            self.cli.resume(resumed, "s3", confirmed=True, **self.lease())


class AgyIntegrationTests(unittest.TestCase):
    def test_cli_probe_recognizes_agy_version(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp)
            agy = bin_dir / "agy"
            agy.write_text("#!/bin/sh\n[ \"$1\" = \"--version\" ] && printf '1.6.4\\n'\n", encoding="utf-8")
            agy.chmod(0o700)
            probe = CLIProbe("antigravity", "agy", (str(bin_dir),))
            command, reason = probe.check()
            self.assertEqual(command, (str(agy),))
            self.assertIsNone(reason)
            self.assertEqual(probe.version, "1.6.4")

            # Unexpected banner text is not mistaken for a version.
            agy.write_text("#!/bin/sh\nprintf 'unknown-banner\\n'\n", encoding="utf-8")
            probe2 = CLIProbe("antigravity", "agy", (str(bin_dir),))
            _, reason2 = probe2.check()
            self.assertIsNone(reason2)
            self.assertIsNone(probe2.version)

            # Non-zero exit marks CLI unavailable.
            agy.write_text("#!/bin/sh\nexit 2\n", encoding="utf-8")
            probe3 = CLIProbe("antigravity", "agy", (str(bin_dir),))
            _, reason3 = probe3.check()
            self.assertIn("exited with status 2", reason3)

    def test_parse_agy_real_format_and_defensive_validation(self):
        sample = (
            b"Fetching available models...\n"
            b"\r\xe2\xa0\x8b Fetching available models...\r"
            b"gemini-4-neon-high\tGemini Neon (High)\n"
            b"gemini-4-neon-low\tGemini Neon (Low)\n"
            b"\n"
            b"gemini-4-neon-high\tGemini Neon (High)\n"
            b"claude-sonnet-5-5-medium\tClaude Sonnet 5.5 (Medium)\r\n"
        )
        self.assertEqual(
            parse_agy(sample),
            (
                Model("claude-sonnet-5-5-medium", "bundled", None),
                Model("gemini-4-neon-high", "bundled", None),
                Model("gemini-4-neon-low", "bundled", None),
            ),
        )
        self.assertEqual(parse_agy(b""), ())
        self.assertEqual(parse_agy(b"Fetching available models...\n"), ())

        for bad in (
            b"\xff\xfe\n",
            b"Error: Please sign in to view available models.\n",
            b"-bad-flag\tBad\n",
            b"bad model id\tHas Space\n",
            b"a\x00b\tNull Byte\n",
            ("x" * 161 + "\tToo Long\n").encode("utf-8"),
        ):
            with self.subTest(bad=bad[:32]):
                with self.assertRaises(_DiscoveryError) as ctx:
                    parse_agy(bad)
                self.assertEqual(ctx.exception.code, "invalid_output")

    def test_child_environment_antigravity_whitelist(self):
        with mock.patch.dict(os.environ, {
            "XDG_CONFIG_HOME": "/tmp/cfg",
            "XDG_DATA_HOME": "/tmp/data",
            "XDG_CACHE_HOME": "/tmp/cache",
            "ANTHROPIC_API_KEY": "secret-a",
            "OPENAI_API_KEY": "secret-b",
        }, clear=False):
            env = child_environment("antigravity", {"ANPAI_SESSION": "s-1"})
        self.assertEqual(env["XDG_CONFIG_HOME"], "/tmp/cfg")
        self.assertEqual(env["XDG_DATA_HOME"], "/tmp/data")
        self.assertEqual(env["XDG_CACHE_HOME"], "/tmp/cache")
        self.assertEqual(env["ANPAI_SESSION"], "s-1")
        self.assertNotIn("ANTHROPIC_API_KEY", env)
        self.assertNotIn("OPENAI_API_KEY", env)

    def test_wiring_registration_executor_error_and_supervisor(self):
        self.assertEqual(AGY_EFFORTS, EFFORTS)
        configured = configuration()
        self.assertIsNotNone(configured)
        self.assertIn("antigravity", configured["connectors"])
        self.assertTrue(configured["connectors"]["antigravity"]["reason"])
        self.assertTrue(configured["connectors"]["antigravity"]["mapping"])

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            agy = bin_dir / "agy"
            agy.write_text("#!/bin/sh\n[ \"$1\" = \"--version\" ] && printf '1.6.4\\n'\n", encoding="utf-8")
            agy.chmod(0o700)

            with mock.patch.dict(os.environ, {"PATH": str(bin_dir)}), \
                    mock.patch("core.connectors.wiring.account_home", return_value=root), \
                    ledger(root / "data") as store:
                connectors = production_connectors(store, root, ["missing-claude"])
                self.assertIn("antigravity", connectors)
                driver = connectors["antigravity"]
                self.assertIsInstance(driver, NativeCLI)
                self.assertIsInstance(driver.driver, AgyConnector)
                self.assertEqual(driver.external_isolation, "none")
                self.assertIsNone(driver.supervisor_capabilities)
                self.assertEqual(driver.version, "1.6.4")
                self.assertIn(str(root / ".local/bin"), driver.probe.search_directories)

                # Valid executors.
                for effort in AGY_EFFORTS:
                    self.assertIsNone(driver.executor_error({"model": "gemini-4-neon-high", "effort": effort}))

                # Invalid models.
                for model in ("", None, "-bad", "has space"):
                    err = driver.executor_error({"model": model or "", "effort": "default"})
                    self.assertIsNotNone(err)
                    self.assertIn("model", err)

                # Invalid efforts.
                for effort in (None, "", "none", "ultra", "--high"):
                    err = driver.executor_error({"model": "gemini-4-neon-high", "effort": effort})
                    self.assertIsNotNone(err)
                    self.assertIn("effort", err)

                # Reasoning override rejected.
                err = driver.executor_error({
                    "model": "gemini-4-neon-high", "effort": "high",
                    "reasoning": {"default": "高", "min": "低", "max": "最高"},
                })
                self.assertIsNotNone(err)
                self.assertIn("reasoning", err)

                # External event sessions refused by NativeCLI.
                with self.assertRaises(Refused):
                    driver.start(
                        {"id": "ext-session", "origin": "event", "workdir": "."},
                        {"model": "gemini-4-neon-high", "effort": "default"},
                    )

    def test_catalog_probe_returns_fixed_error_codes_without_leaking_output(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            bin_dir = root / "bin"
            bin_dir.mkdir()
            agy = bin_dir / "agy"
            secret_msg = "private-token-leak-check"

            with mock.patch.dict(os.environ, {"PATH": str(bin_dir), "HOME": str(root)}), \
                    mock.patch("core.connectors.wiring.account_home", return_value=root), \
                    ledger(root / "data") as store:
                driver = production_connectors(store, root, ["missing-claude"])["antigravity"]
                catalog = ModelCatalog(timeout=0.4)

                # Non-zero exit (e.g. not signed in) -> 'failed', no raw text leaked.
                agy.write_text(
                    f"#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then printf '1.6.4\\n'; exit 0; fi\n"
                    f"printf 'Error: {secret_msg}\\n'; exit 1\n",
                    encoding="utf-8",
                )
                agy.chmod(0o700)
                res = catalog.public("antigravity", driver, refresh=True)
                self.assertEqual(res["models"], [])
                self.assertEqual(res["model_discovery_error"], "failed")
                self.assertNotIn(secret_msg, json.dumps(res))

                # Invalid output with RC=0 -> 'invalid_output', no raw text leaked.
                agy.write_text(
                    f"#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then printf '1.6.4\\n'; exit 0; fi\n"
                    f"printf 'not valid {secret_msg}\\n'\n",
                    encoding="utf-8",
                )
                agy.chmod(0o700)
                res2 = catalog.public("antigravity", driver, refresh=True)
                self.assertEqual(res2["models"], [])
                self.assertEqual(res2["model_discovery_error"], "invalid_output")
                self.assertNotIn(secret_msg, json.dumps(res2))

                # Timeout -> 'timeout'.
                agy.write_text(
                    f"#!/bin/sh\nif [ \"$1\" = \"--version\" ]; then printf '1.6.4\\n'; exit 0; fi\n"
                    f"exec \"{sys.executable}\" -c \"import time; time.sleep(10)\"\n",
                    encoding="utf-8",
                )
                agy.chmod(0o700)
                res3 = catalog.public("antigravity", driver, refresh=True)
                self.assertEqual(res3["models"], [])
                self.assertEqual(res3["model_discovery_error"], "timeout")


if __name__ == "__main__":
    unittest.main()
