from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import unittest
import uuid
from unittest import mock
from urllib.parse import quote

from core.connectors import ConnectorError, Session
from core.connectors.grok import GrokConnector, GrokLeaseGate


# Synthetic Grok streaming-json. No model, authentication or user configuration access.
FAKE = r'''import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time

def emit(value, split=False):
    data = (json.dumps(value, ensure_ascii=False) + "\n").encode()
    if split:
        for byte in data:
            os.write(1, bytes([byte]))
    else:
        os.write(1, data)

args = sys.argv[1:]
assert "--output-format" in args
assert args[args.index("--output-format") + 1] == "streaming-json"
assert "--permission-mode" in args
assert args[args.index("--permission-mode") + 1] == "default"
assert "--always-approve" not in args and "--yolo" not in args
assert "--model" in args and args[args.index("--model") + 1]
assert "--prompt-file" in args
prompt_path = args[args.index("--prompt-file") + 1]
prompt = json.loads(Path(prompt_path).read_text(encoding="utf-8"))
mode = prompt.get("mode", "basic")
flag = next((f for f in ("--resume", "--session-id") if f in args), None)
native = args[args.index(flag) + 1] if flag else "synthetic-native"
with open("fake-calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(dict(args=args, prompt_path=prompt_path,
                              session=os.environ.get("ANPAI_SESSION"),
                              env={k: v for k, v in os.environ.items()
                                   if k.startswith("ANPAI_") or k == "PATH"})) + "\n")

def text(value, split=False):
    emit(dict(type="text", data=value), split)

def per_response_usage():
    # Not the receipt: must never be counted as this turn's spend.
    emit(dict(type="usage", messageId="resp-1", stopReason="tool_use",
              usage=dict(input_tokens=999999, output_tokens=999999,
                         cache_read_input_tokens=999999,
                         cache_creation_input_tokens=0)))

DEFAULT_USAGE = dict(input_tokens=7, output_tokens=3,
                     cache_read_input_tokens=11, cache_creation_input_tokens=2)

def end(stop="end_turn", sid=native, usage=DEFAULT_USAGE):
    record = dict(type="end", stopReason=stop, sessionId=sid, requestId="req-1",
                  cwd=os.getcwd(), num_turns=2)
    if usage is not None:
        record["usage"] = usage
    emit(record)

def cancel(signum, frame):
    if mode == "no_receipt":
        return  # Exercise escalation when the CLI ignores SIGINT.
    if mode == "real_command":
        text("late")
        sys.exit(130)  # Observed Grok: no end.cancelled.
    text("回执前🙂")
    if mode == "cancel_success":
        end("end_turn")
        end("cancelled")
    elif mode == "cancel_error":
        emit(dict(type="error", message="synthetic transient"))
        end("cancelled")
    elif mode != "no_receipt":
        end("cancelled")
        if mode in ("cancel_hold", "cancel_partial", "cancel_unread"):
            if mode == "cancel_partial":
                os.write(1, b"{broken")
            if mode == "cancel_unread":
                while not Path("write-tail").exists():
                    time.sleep(.01)
                emit({"type": 7})
                Path("tail-written").touch()
            while not Path("release-receipt").exists():
                time.sleep(.01)
            sys.exit(0)
        text("回执后")
    sys.exit(0)

signal.signal(signal.SIGINT, cancel)
emit(dict(type="plan", entries=[]))
emit(dict(type="available_commands", tools=["read_file"], commands=[]))
if mode == "die":
    os.kill(os.getpid(), signal.SIGKILL)
if mode == "invalid":
    os.write(1, b"{broken}\n")
    sys.exit(0)
if mode == "oversize":
    os.write(1, b"x" * (1024 * 1024 + 1))
    sys.exit(0)
if mode == "missing_end":
    text("就绪")
    sys.exit(0)
if mode == "mismatch":
    end("end_turn", sid="different-native")
    sys.exit(0)
if mode == "no_usage":
    text("就绪")
    end(usage=None)
    sys.exit(0)
if mode == "stderr":
    os.write(2, b"synthetic-private-diagnostic" * 10000)
text("就绪")
if mode == "native_only":
    Path("native-ready").touch()
    while not Path("finish").exists():
        time.sleep(.01)
    end()
    sys.exit(0)
if mode in ("crash_child", "crash_detached_group", "clean_terminal_with_child", "malformed_after_terminal"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL,
                             process_group=0 if mode == "crash_detached_group" else None)
    Path(prompt.get("tag", "child") + ".pid").write_text(str(child.pid))
    if mode in ("clean_terminal_with_child", "malformed_after_terminal"):
        end()
        if mode == "malformed_after_terminal":
            os.write(1, b"{broken}\n")
        sys.exit(0)
    sys.exit(42)
if mode in ("real_command", "natural_child"):
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, start_new_session=True)
    Path(prompt.get("tag", "child") + ".pid").write_text(str(child.pid))
    if mode == "natural_child":
        end()
        sys.exit(0)
    emit(dict(type="tool_call", toolCallId="cmd", toolName="bash", status="in_progress"))
    while True:
        time.sleep(.05)
if mode.startswith("cancel") or mode in ("no_receipt", "stall"):
    while True:
        time.sleep(.05)
if mode == "error":
    emit(dict(type="error", message="synthetic failure"))
    sys.exit(1)
path = Path("fake-context.json")
if prompt.get("remember"):
    path.write_text(json.dumps(prompt["remember"]), encoding="utf-8")
answer = json.loads(path.read_text()) if prompt.get("recall") else "中文\n第二行🙂"
emit(dict(type="tool_call", toolCallId="call-1", toolName="read_file",
          kind="read", status="in_progress", rawInput={"path": "synthetic"},
          content=[], locations=[]))
per_response_usage()
text(answer, True)
emit(dict(type="tool_call_update", toolCallId="call-1", status="completed",
          rawOutput={"lines": 42}, content=[], locations=[]))
end(stop=prompt.get("stop", "end_turn"))
for record in prompt.get("after_terminal", []):
    emit(record)
if mode == "receipt_kill":
    os.kill(os.getpid(), signal.SIGKILL)
if mode == "receipt_exit1":
    sys.exit(1)
'''


# Synthetic 2.0.13 Messages stream. The parent supplies complete wire records.
MESSAGES_FAKE = r"""import json
from pathlib import Path
import signal
import sys

args = sys.argv[1:]
if args == ["--version"]:
    print(VERSION)
    sys.exit(VERSION_EXIT)
assert args[args.index("--permission-mode") + 1] == "default"
assert "--yolo" not in args and "--always-approve" not in args
prompt = json.loads(Path(args[args.index("--prompt-file") + 1]).read_text())
flag = "--session-id" if "--session-id" in args else "--resume"
sid = args[args.index(flag) + 1]
with Path("messages-calls.jsonl").open("a") as log:
    print(json.dumps(dict(format=args[args.index("--output-format") + 1], flag=flag, sid=sid)), file=log)

def emit(records):
    for record in records:
        print(json.dumps(record).replace("SYNTHETIC_SESSION", sid), flush=True)

def cancel(*_):
    emit(prompt.get("cancel", []))
    sys.exit(130)

signal.signal(signal.SIGINT, cancel)
emit(prompt["records"])
if "cancel" in prompt:
    while True:
        signal.pause()
sys.exit(prompt.get("exit_code", 0))
"""


class LeaseStatus:
    """Service lease double: window/terminal share one fenced input resource."""
    def __init__(self):
        self.handle, self.generation, self.valid = "window", 1, True

    def __call__(self, session_id, *, lease_id, generation, principal):
        return dict(resource_id="resource", can_write=self.valid and
                    lease_id == self.handle and generation == self.generation and principal == "owner")


from interrupt_checks import InterruptChecks


class GrokTests(InterruptChecks, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.bin = tempfile.TemporaryDirectory()
        self.addCleanup(self.bin.cleanup)
        fake = Path(self.bin.name, "fake_grok.py")
        fake.write_text(FAKE, encoding="utf-8")
        self.authority = LeaseStatus()
        self.gate = GrokLeaseGate(self.authority)
        self.cli = GrokConnector(self.gate, model="grok-test",
                                command=(sys.executable, str(fake)),
                                turn_timeout=5, cancel_timeout=.5)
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

    def send(self, **request):
        turn = self.cli.send(self.session, "t" + str(len(self.turns)),
                             json.dumps(request), **self.lease())
        self.turns.append(turn)
        return turn

    def output(self, turn):
        turn.wait(5)
        events = list(turn.read(timeout=1))
        return events, [e["data"] for e in events if e["type"] == "session.output"]

    def ready(self, turn):
        event = turn.events.get(timeout=3)
        self.assertEqual(event["type"], "session.output")
        self.assertEqual(event["data"]["chunk"], "就绪")

    def calls(self):
        path = Path(self.tmp.name, "fake-calls.jsonl")
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def install_messages(self, version="grok 2.0.13 (c886b8920efa, public 1.0.104) [unified]",
                         version_exit=0):
        executable = Path(self.bin.name, "grok")
        executable.write_text(f"#!{sys.executable}\nVERSION = {version!r}\n"
                              f"VERSION_EXIT = {version_exit}\n" + MESSAGES_FAKE)
        executable.chmod(0o700)
        self.cli.command = (str(executable),)
        return executable

    def messages_calls(self):
        return [json.loads(line) for line in Path(self.tmp.name, "messages-calls.jsonl").read_text().splitlines()]

    @staticmethod
    def frame(kind, **fields):
        return dict(type=kind, session_id="SYNTHETIC_SESSION", **fields)

    def init_frame(self):
        return self.frame("system", subtype="init", permissionMode="default")

    def result_frame(self, **fields):
        values = dict(subtype="success", is_error=False, stop_reason="end_turn",
                      duration_ms=7123, duration_api_ms=51, result="",
                      usage=dict(input_tokens=7, output_tokens=3, cache_read_input_tokens=11,
                                 cache_creation_input_tokens=2), num_turns=2)
        return self.frame("result", **(values | fields))

    def message_frame(self, role, content, **fields):
        return self.frame(role, message=dict(role=role, content=content, **fields),
                          parent_tool_use_id=None)

    @staticmethod
    def payloads(events, kind):
        return [e["data"]["payload"] for e in events if e["data"].get("kind") == kind]

    def test_image_preflight_failure_closes_pipe_before_spawn(self):
        images = mock.Mock()
        images.paths.return_value = ["/one.png"]
        self.session._rerun_input_guard = guard = mock.Mock()
        prompt = self.cli._write_prompt("图")
        self.addCleanup(self.cli._discard, prompt)
        with (mock.patch.object(self.cli, "_write_prompt", return_value=prompt),
              mock.patch("core.connectors.grok.subprocess.Popen") as launch):
            self.session.external = True
            with self.assertRaisesRegex(ConnectorError, "EXTERNAL_ISOLATION_UNAVAILABLE"):
                self.cli.send(self.session, "external", "图", images=images, **self.lease())
            self.session.external = False
            self.authority.valid = False
            with self.assertRaises(ConnectorError):
                self.cli.send(self.session, "stale", "图", images=images, **self.lease())
            images.paths.assert_not_called()
            self.authority.valid = True
            images.check.side_effect = ConnectorError("IMAGES_NOT_DELIVERED")
            with self.assertRaisesRegex(ConnectorError, "IMAGES_NOT_DELIVERED"):
                self.cli.send(self.session, "changed", "图", images=images, **self.lease())
            launch.assert_not_called()
        guard.expect.assert_called_once_with(len("图".encode()))
        self.assertEqual(images.method_calls, [mock.call.paths(), mock.call.check_size("图".encode()),
                                              mock.call.check()])
        self.assertEqual((prompt.read_fd, prompt.fd), (None, None))
        self.assertEqual(self.session.state, "idle")
        self.assertIsNone(self.session.turn)

    def test_image_only_prompt_passes_write_gate_before_pipe_eof(self):
        fake = """
import json, sys
from pathlib import Path
args = sys.argv
assert Path(args[args.index("--prompt-file") + 1]).read_bytes() == b""
print(json.dumps(dict(type="end", sessionId=args[args.index("--session-id")+1], stopReason="end_turn")))
"""
        self.cli.command = (sys.executable, "-c", fake)
        images = mock.Mock()
        images.paths.return_value = ["/one.png"]
        with mock.patch.object(self.gate, "write", wraps=self.gate.write) as write:
            turn = self.cli.send(self.session, "only", "", images=images, **self.lease())
            self.turns.append(turn)
            self.assertEqual(turn.wait(5), "succeeded")
            write.assert_called_once_with(turn, mock.ANY, b"", check_running=True)
        images.check_size.assert_called_once_with(b"")
        self.assertEqual(images.check.call_count, 2)  # Pre-spawn and first write.

    def test_image_rejection_requires_explicit_error_in_either_protocol(self):
        from core.connectors.grok import _GrokTurn
        self.session.native_id = "synthetic-native"
        for code in ("unsupported_image", "other"):
            for output, record in (
                ("streaming-json", dict(type="error", code=code, message="unsupported_image")),
                ("streaming-messages-json", dict(type="result", session_id=self.session.native_id,
                     is_error=True, subtype="error_during_execution", error=dict(code=code))),
            ):
                with self.subTest(code=code, output=output):
                    turn = _GrokTurn("images", self.session, output_format=output)
                    turn.images = mock.Mock()
                    self.cli._map(turn, record)
                    self.assertEqual(turn.images.reject.called, code == "unsupported_image")

    def test_messages_version_selection_refreshes_after_binary_replacement(self):
        for version, exit_code, expected in (
            ("grok 2.0.13 (c886b8920efa, public 1.0.104) [unified]", 0, "streaming-messages-json"),
            ("grok 2.0.13", 0, "streaming-messages-json"),
            ("grok 2.0.12", 0, "streaming-json"),
            ("grok 2.0.14", 0, "streaming-json"),
            ("grok 2.0.13-dev", 0, "streaming-json"),
            ("grok 2.0.13 (unverified, public 1.0.104) [unified]", 0, "streaming-json"),
            ("grok 2.0.13\nmore output", 0, "streaming-json"),
            ("", 0, "streaming-json"),
            ("grok 2.0.13", 1, "streaming-json"),
        ):
            with self.subTest(version=version, exit_code=exit_code):
                self.install_messages(version, exit_code)
                records = (
                    [self.init_frame(), self.result_frame()]
                    if expected == "streaming-messages-json" else
                    [dict(type="end", sessionId="SYNTHETIC_SESSION", stopReason="end_turn",
                          duration_ms=9999)]
                )
                turn = self.send(records=records)
                self.output(turn)
                self.assertEqual(turn.state, "succeeded")
                self.assertEqual(self.messages_calls()[-1]["format"], expected)
                self.assertEqual(turn.native_timing is not None, expected == "streaming-messages-json")
        self.assertEqual(len(self.messages_calls()), len(self.turns))

    def test_messages_first_resume_text_tools_and_usage(self):
        self.install_messages()
        start = self.message_frame("assistant", [
            dict(type="text", text="中文🙂"),
            dict(type="thinking", thinking="private-thought", duration_ms=600),
            dict(type="tool_use", id="a", name="read_file", input={"path": "synthetic"}),
            dict(type="tool_use", id="b", name="read_file", input={}),
            dict(type="tool_use", id="unpaired", name="read_file", input={}),
        ], id="response-1", usage={"input_tokens": 900})
        results = self.message_frame("user", [
            dict(type="tool_result", tool_use_id="orphan", content="orphan"),
            dict(type="tool_result", tool_use_id="b", content="Permission denied", is_error=True),
            dict(type="tool_result", tool_use_id="a", content="Synthetic file", is_error=False),
        ])
        end = self.message_frame("assistant", [dict(type="text", text="\n第二行")],
                                 id="response-2", usage={"input_tokens": 800})
        partial = self.frame("stream_event", parent_tool_use_id=None,
                             event=dict(type="content_block_delta", index=0,
                                        delta=dict(type="text_delta", text="中文🙂")))
        child = dict(start, parent_tool_use_id="a", message=dict(start["message"],
                     content=[dict(type="text", text="child-output")]))
        child_result = dict(self.result_frame(duration_ms=123), parent_tool_use_id="a",
                            session_id="child-session")
        turn = self.send(records=[self.init_frame(), partial, child, child_result, start, start,
                                  results, results, end, self.result_frame(result="\n第二行")])
        events, body = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertEqual([c["chunk"] for c in body], ["中文🙂", "\n第二行"])
        self.assertEqual([c["offset"] for c in body], [0, len("中文🙂".encode())])
        self.assertEqual([p["toolCallId"] for p in self.payloads(events, "tool_call")], ["a", "b", "unpaired"])
        tools = self.payloads(events, "tool_result")
        self.assertEqual([(p["toolCallId"], p["status"]) for p in tools],
                         [("b", "failed"), ("a", "completed")])
        self.assertEqual(tools[0]["rawOutput"], "Permission denied")
        self.assertEqual(self.payloads(events, "usage"), [dict(input_tokens=7, output_tokens=3,
                                                              context_used=None, context_size=None)])
        done, = self.payloads(events, "done")
        self.assertEqual((done["cache_read_input_tokens"], done["cache_creation_input_tokens"]), (11, 2))
        self.assertEqual(done["num_turns"], 2)
        self.assertEqual(turn.native_timing.milliseconds({"session_id": turn.session.id, "id": turn.id}), 7123)
        self.assertNotIn("duration", str(events))
        self.assertNotIn("private-thought", str(events))
        self.assertNotIn("child-output", str(events))

        cached_miss = dict(input_tokens=20, output_tokens=6, cache_read_input_tokens=0,
                           cache_creation_input_tokens=0)
        thinking = self.message_frame("assistant", [dict(type="thinking", thinking="transient")], id="thought")
        second = self.send(records=[self.init_frame(), thinking,
                                    self.result_frame(result="续接", duration_ms=82, usage=cached_miss)])
        events, body = self.output(second)
        self.assertEqual(second.state, "succeeded")
        self.assertEqual([c["chunk"] for c in body], ["续接"])
        self.assertEqual(self.payloads(events, "usage")[0]["input_tokens"], 20)
        self.assertEqual(self.payloads(events, "done")[0]["cache_read_input_tokens"], 0)
        self.assertEqual(second.native_timing.duration_ms, 82)
        first_call, second_call = self.messages_calls()
        self.assertEqual((first_call["flag"], second_call["flag"]), ("--session-id", "--resume"))
        self.assertEqual(first_call["sid"], second_call["sid"])

    def test_messages_keeps_final_text_after_tool_result(self):
        self.install_messages()
        opening, checking, final = "准备。", "核对🙂", "\n最终正文"
        intro = self.message_frame("assistant", [dict(type="text", text=opening)], id="intro")
        call = self.message_frame("assistant", [
            dict(type="text", text=checking),
            dict(type="tool_use", id="read-1", name="read_file", input={}),
        ], id="tool")
        tool_result = self.message_frame("user", [
            dict(type="tool_result", tool_use_id="read-1", content="synthetic", is_error=False)
        ])
        for terminal_text, remaining in (
            (final, final),
            (checking + final, final),
            (opening + checking + final, final),
            (checking, ""),
            (opening + checking, ""),
        ):
            with self.subTest(terminal_text=terminal_text):
                turn = self.send(records=[self.init_frame(), intro, call, tool_result,
                                          self.result_frame(result=terminal_text)])
                events, body = self.output(turn)
                self.assertEqual(turn.state, "succeeded")
                expected = [opening, checking] + ([remaining] if remaining else [])
                self.assertEqual([chunk["chunk"] for chunk in body], expected)
                if remaining:
                    self.assertEqual(body[-1]["offset"], len((opening + checking).encode()))
                    self.assertGreater(
                        next(i for i, event in enumerate(events) if event["data"] == body[-1]),
                        next(i for i, event in enumerate(events) if event["data"].get("kind") == "tool_result"),
                    )
                self.assertEqual(len(self.payloads(events, "done")), 1)

    def test_messages_duration_fallback_and_missing_usage(self):
        self.install_messages()
        reasons = (None, True, -1, 1.5, "7123", 1 << 63)
        for duration in reasons:
            with self.subTest(duration=duration):
                result = self.result_frame(duration_ms=duration, usage=dict(input_tokens=0, output_tokens=0,
                    cache_read_input_tokens=0, cache_creation_input_tokens=0))
                if duration is None:
                    del result["duration_ms"]
                turn = self.send(records=[self.init_frame(), result])
                events, _ = self.output(turn)
                self.assertEqual(turn.state, "succeeded")
                self.assertIsNone(turn.native_timing)
                self.assertIsNone(self.payloads(events, "usage")[0]["input_tokens"])
                self.assertIsNone(self.payloads(events, "done")[0]["cache_read_input_tokens"])
        for records in ([self.result_frame()], [self.init_frame(), self.init_frame(), self.result_frame()],
                        [self.init_frame(), self.result_frame(), self.result_frame(duration_ms=45)]):
            turn = self.send(records=records)
            events, _ = self.output(turn)
            self.assertEqual(turn.state, "succeeded")
            self.assertEqual(len(self.payloads(events, "usage")), 1)
            self.assertEqual(len(self.payloads(events, "done")), 1)
            self.assertIsNone(turn.native_timing)

    def test_messages_failure_refusal_and_unconfirmed_stop(self):
        self.install_messages()
        refusal = self.result_frame(is_error=True, subtype="error_during_execution", stop_reason="refusal")
        refused = self.send(records=[self.init_frame(), refusal])
        events, _ = self.output(refused)
        self.assertEqual(refused.state, "failed")
        self.assertTrue(refused.stopped)
        self.assertEqual(self.payloads(events, "error")[0]["stop_reason"], "refusal")
        self.assertEqual(refused.native_timing.duration_ms, 7123)

        failed = self.send(records=[self.init_frame(), dict(refusal, stop_reason="hook_stopped")], exit_code=1)
        self.output(failed)
        self.assertEqual(failed.state, "unknown")
        self.assertFalse(failed.stopped)
        self.assertIsNone(failed.native_timing)
        with self.assertRaises(ConnectorError):
            self.send(records=[])
        self.assertEqual(len(self.messages_calls()), 2)

    def test_legacy_refusal_is_a_failed_turn_with_service_timing(self):
        turn = self.send(stop="refusal")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "failed")
        self.assertTrue(turn.stopped)
        self.assertIsNone(turn.native_timing)
        self.assertEqual(self.payloads(events, "error")[0]["stop_reason"], "refusal")

    def test_legacy_tool_denial_and_duplicates_keep_original_usage_buckets(self):
        self.install_messages(version="grok 2.0.12")
        call = dict(type="tool_call", toolCallId="one", toolName="read_file", status="in_progress")
        denied = dict(type="tool_call_update", toolCallId="one", status="failed", rawOutput="Permission denied")
        records = [denied, call, call, denied, denied,
                   dict(type="usage", usage=dict(input_tokens=999, output_tokens=888)),
                   dict(type="end", sessionId="SYNTHETIC_SESSION", stopReason="end_turn",
                        usage=dict(input_tokens=0, output_tokens=3, cache_read_input_tokens=22,
                                   cache_creation_input_tokens=1))]
        turn = self.send(records=records)
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertEqual(self.payloads(events, "tool_call"), [call])
        self.assertEqual(self.payloads(events, "tool_result"), [denied])
        self.assertEqual(self.payloads(events, "usage")[0]["input_tokens"], 0)
        self.assertEqual(self.payloads(events, "done")[0]["cache_read_input_tokens"], 22)
        self.assertIsNone(turn.native_timing)

    def test_messages_unconfirmed_outcomes_never_succeed(self):
        self.install_messages()
        result = self.result_frame()
        for records in ([], [dict(result, session_id="other-session")],
                        [dict(result, stop_reason="unknown")], [result, dict(result, stop_reason="refusal")],
                        [result, dict(type=7)]):
            with self.subTest(records=records):
                self.gate = GrokLeaseGate(self.authority)
                self.cli.gate = self.gate
                self.session = self.cli.start("s1", self.tmp.name, **self.lease())
                turn = self.send(records=[self.init_frame(), *records])
                self.output(turn)
                self.assertEqual(turn.state, "unknown")
                self.assertFalse(turn.stopped)
                self.assertIsNone(turn.native_timing)
                self.assert_resume_blocked("after-unconfirmed-messages")
        self.assertEqual(len(self.messages_calls()), len(self.turns))

    def test_messages_interrupt_uses_receipt_or_verified_stop(self):
        self.install_messages()
        for cancel in ([self.result_frame(is_error=True, subtype="error_during_execution",
                                          stop_reason="cancelled")], [], [self.result_frame()]):
            with self.subTest(cancel=cancel):
                ready = self.message_frame("assistant", [dict(type="text", text="就绪")], id="ready")
                turn = self.send(records=[self.init_frame(), ready], cancel=cancel)
                self.ready(turn)
                self.cli.interrupt(self.session, **self.lease())
                events, _ = self.output(turn)
                self.assertEqual(turn.state, "interrupted", self.stop_diagnostics(turn, events))
                self.assertTrue(turn.stopped)
                self.assertEqual(turn.stop_kind, "cancel_receipt" if cancel and cancel[0]["is_error"]
                                 else "execution_stopped")
                self.assertTrue(all(e["data"]["late"] for e in events))
                self.assertIsNone(turn.native_timing)
        self.assertEqual(len(self.messages_calls()), 3)

    def test_a20_unrecognized_stop_reason_blocks_resume(self):
        turn = self.send(stop="unrecognized-stop-reason")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "unknown", self.stop_diagnostics(turn, events))
        self.assertFalse(turn.stopped)
        self.assert_resume_blocked("after-unrecognized-stop-reason")

    def test_03_stream_events_utf8_offsets_and_contract_events(self):
        turn = self.send()
        events, outputs = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertEqual(str(uuid.UUID(self.session.native_id)), self.session.native_id)
        self.assertEqual("".join(o["chunk"] for o in outputs), "就绪中文\n第二行🙂")
        offset = 0
        for out in outputs:
            self.assertEqual(out["offset"], offset)
            self.assertFalse(out["late"])
            offset += len(out["chunk"].encode())
        kinds = [e["data"]["kind"] for e in events if e["type"] == "session.turn_event"]
        self.assertEqual(kinds, ["tool_call", "tool_result", "usage", "done"])
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual(usage, dict(input_tokens=7, output_tokens=3,
                                     context_used=None, context_size=None))
        done = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "done")
        self.assertEqual(done["cache_read_input_tokens"], 11)
        self.assertEqual(done["cache_creation_input_tokens"], 2)
        self.assertEqual(done["stop_reason"], "end_turn")
        self.assertFalse(events[-1]["data"]["late"])
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            return  # Full schema check also runs with the contract-test PYTHONPATH.
        schema = json.loads(Path("contracts/ws.schema.json").read_text())
        for seq, event in enumerate(events, 1):
            Draft202012Validator(schema).validate(dict(version=1, epoch="test", seq=seq, **event))

    def test_03_prompt_is_a_private_pipe_not_an_argument(self):
        marker = "secret-prompt-marker-🙂"
        turn = self.send(mode="basic", remember=marker)
        self.output(turn)
        calls = self.calls()
        self.assertNotIn(marker, str(calls))
        self.assertTrue(calls[0]["prompt_path"].startswith("/dev/fd/"))
        self.assertEqual(calls[0]["args"][calls[0]["args"].index("--model") + 1], "grok-test")
        self.assertNotIn("--always-approve", calls[0]["args"])
        self.assertNotIn("--yolo", calls[0]["args"])
        self.assertNotIn("bypassPermissions", calls[0]["args"])

    def test_03_prompt_uses_anonymous_pipe_and_only_inherits_reader(self):
        prompts, launches = [], []
        write_prompt, popen = self.cli._write_prompt, subprocess.Popen

        def capture_prompt(text):
            prompt = write_prompt(text)
            prompts.append((prompt, prompt.fd, getattr(prompt, "read_fd", None)))
            return prompt

        def capture_launch(*args, **kwargs):
            launches.append(kwargs)
            return popen(*args, **kwargs)

        with (mock.patch.object(self.cli, "_write_prompt", side_effect=capture_prompt),
              mock.patch("core.connectors.grok.subprocess.Popen", side_effect=capture_launch)):
            self.output(self.send(mode="basic"))

        prompt, write_fd, read_fd = prompts[0]
        self.assertEqual(prompt.path, f"/dev/fd/{read_fd}")
        self.assertEqual(launches[0].get("pass_fds"), (read_fd,))
        self.assertTrue(launches[0].get("close_fds", True))
        self.assertNotIn(write_fd, launches[0]["pass_fds"])
        self.assertIsNone(prompt.fd)
        self.assertIsNone(prompt.read_fd)
        for fd in (read_fd, write_fd):
            with self.assertRaises(OSError):
                os.fstat(fd)

    def test_03_two_turns_use_native_resume_and_service_env(self):
        native = str(uuid.uuid4())
        self.session.native_id, self.session.fresh = native, True
        self.session.env = {"ANPAI_SESSION": "service-issued"}
        self.session.effort = "high"
        self.output(self.send(remember="marker-🙂"))
        _, output = self.output(self.send(recall=True))
        self.assertIn("marker-🙂", "".join(e["chunk"] for e in output))
        calls = self.calls()
        self.assertIn("--session-id", calls[0]["args"])
        self.assertEqual(calls[0]["args"][calls[0]["args"].index("--session-id") + 1], native)
        self.assertIn("--resume", calls[1]["args"])
        self.assertNotIn("--session-id", calls[1]["args"])
        self.assertEqual(calls[1]["args"][calls[1]["args"].index("--resume") + 1], native)
        self.assertTrue(all(c["session"] == "service-issued" for c in calls))
        self.assertTrue(all(c["args"][c["args"].index("--reasoning-effort") + 1] == "high"
                            for c in calls))

    def test_03_first_turn_names_native_id_then_resumes(self):
        self.output(self.send(remember="cli-native"))
        native = self.session.native_id
        self.assertEqual(str(uuid.UUID(native)), native)
        self.output(self.send(recall=True))
        self.assertIn("--resume", self.calls()[1]["args"])
        self.assertIn(native, self.calls()[1]["args"])

    def test_early_interrupted_session_uses_own_journal_or_blocks(self):
        from core.connectors.claude import Turn

        native = str(uuid.uuid4())
        self.session.native_id, self.session.fresh = native, True
        self.session.env["GROK_HOME"] = self.tmp.name
        previous = Turn("early", self.session, state="interrupted", stopped=True)
        previous.drained.set()
        self.gate.turns[self.session.resource_id] = self.session.turn = previous
        self.cli._map(previous, dict(type="available_commands", commands=[]))
        self.assertTrue(self.session.fresh)
        with self.assertRaises(ConnectorError) as denied:
            self.send()
        self.assertEqual(denied.exception.code, "SESSION_START_UNCONFIRMED")
        self.assertFalse(Path(self.tmp.name, "fake-calls.jsonl").exists())

        journal = Path(self.tmp.name, "sessions", quote(self.session.workdir, safe=""), native, "events.jsonl")
        journal.parent.mkdir(parents=True)
        journal.write_text('{"type":"session_created"}\n')
        turn = self.send()
        self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        args = self.calls()[-1]["args"]
        self.assertEqual(args[args.index("--resume") + 1], native)
        self.assertNotIn("--session-id", args)

    def test_session_journal_rejects_links_to_another_session(self):
        native, other = str(uuid.uuid4()), str(uuid.uuid4())
        self.session.native_id, self.session.fresh = native, True
        self.session.env["GROK_HOME"] = self.tmp.name
        base = Path(self.tmp.name, "sessions", quote(self.session.workdir, safe=""))
        foreign = base / other
        foreign.mkdir(parents=True)
        (foreign / "events.jsonl").write_text('{"type":"session_created"}\n')
        own = base / native
        own.symlink_to(foreign, target_is_directory=True)
        self.assertFalse(self.cli._session_created(self.session))
        own.unlink()
        own.mkdir()
        (own / "events.jsonl").symlink_to(foreign / "events.jsonl")
        self.assertFalse(self.cli._session_created(self.session))
        (own / "events.jsonl").unlink()
        os.link(foreign / "events.jsonl", own / "events.jsonl")
        self.assertFalse(self.cli._session_created(self.session))
        (own / "events.jsonl").unlink()
        (own / "events.jsonl").write_text('{"type":"session_created"}\n')
        self.assertTrue(self.cli._session_created(self.session))

    def test_event_with_other_session_id_cannot_confirm_resume(self):
        from core.connectors.claude import Turn

        native, other = str(uuid.uuid4()), str(uuid.uuid4())
        self.session.native_id, self.session.fresh = native, True
        turn = Turn("early", self.session)
        for kind in ("text", "thought", "tool_call", "usage"):
            for key in ("sessionId", "session_id"):
                with self.subTest(kind=kind, key=key):
                    with self.assertRaises(ValueError):
                        self.cli._map(turn, {"type": kind, "data": "x", key: other})
                    self.assertTrue(self.session.fresh)
        self.cli._map(turn, {"type": "text", "data": "ok", "sessionId": native})
        self.assertFalse(self.session.fresh)

    def test_08_interrupt_receipt_late_events_and_next_write_blocked(self):
        turn = self.send(mode="cancel")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        with self.assertRaises(ConnectorError):
            self.send()
        events, output = self.output(turn)
        self.assertEqual(turn.state, "interrupted")
        self.assertEqual(turn.process.returncode, 0)
        self.assertEqual([e["chunk"] for e in output], ["回执前🙂", "回执后"])
        self.assertTrue(all(e["data"]["late"] for e in events))
        self.assertTrue(all(e["data"]["turn_id"] == turn.id for e in events))
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (7, 3))
        _, next_output = self.output(self.send())
        self.assertNotIn("回执", "".join(e["chunk"] for e in next_output))

    def test_08_success_end_uses_stop_evidence_not_cancel_receipt(self):
        turn = self.send(mode="cancel_success")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "interrupted", self.stop_diagnostics(turn, events))
        self.assertEqual(turn.stop_kind, "execution_stopped")
        self.assertEqual([e["data"]["payload"]["stop_reason"] for e in events
                          if e["data"].get("kind") == "error"], ["end_turn", "cancelled"])
        self.assertEqual(self.output(self.send())[0][-1]["data"]["kind"], "done")

    def test_sigkill_after_success_receipt_is_unknown(self):
        self._abnormal_after_success_receipt("receipt_kill", -9)

    def test_exit_one_after_success_receipt_is_unknown(self):
        self._abnormal_after_success_receipt("receipt_exit1", 1)

    def _abnormal_after_success_receipt(self, mode, returncode):
        turn = self.send(mode=mode)
        events, _ = self.output(turn)
        self.assertTrue(turn.result_seen)
        self.assertFalse(turn.stopped)
        self.assertEqual(turn.process.returncode, returncode)
        self.assertEqual((turn.state, self.session.state), ("unknown", "unknown"))
        self.assertEqual(events[-1]["data"]["payload"]["state"], "unknown")
        with self.assertRaises(ConnectorError):
            self.send()

    def test_08_error_before_cancel_receipt_still_uses_receipt(self):
        turn = self.send(mode="cancel_error")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "interrupted")
        self.assertTrue(all(e["data"]["late"] for e in events))

    def test_08_ignored_interrupt_force_killed_and_confirmed_stopped(self):
        turn = self.send(mode="no_receipt")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "interrupted", self.stop_diagnostics(turn, events))
        self.assertEqual(turn.process.returncode, -signal.SIGKILL)
        self.assertTrue(turn.stopped)
        self.assertEqual(turn.stop_kind, "execution_stopped")
        self.output(self.send())
        self.assertEqual(self.session.turn.state, "succeeded")

    def test_09_exit_zero_without_end_is_unknown_and_blocks_next_write(self):
        self.assert_missing_end_blocks_resume("missing_end")

    def test_09_self_kill_blocks_resume(self):
        self.assert_missing_end_blocks_resume("die")

    def assert_missing_end_blocks_resume(self, mode):
        turn = self.send(mode=mode)
        self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("unknown", "unknown"))
        self.assertFalse(turn.stopped)
        with self.assertRaises(ConnectorError):
            self.send()
        self.assert_resume_blocked("next-" + mode)

    def test_09_timeout_is_unknown_and_resume_blocked(self):
        self.cli.turn_timeout = .3
        turn = self.send(mode="stall")
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertIsNotNone(turn.process.returncode)
        self.assertFalse(turn.stopped)
        self.assert_resume_blocked("after-timeout")

    def test_10_resume_preserves_unknown_and_uses_native_resume(self):
        self.output(self.send(remember="secret-marker"))
        old = self.send(mode="die")
        self.output(old)
        with self.assertRaises(ConnectorError):
            self.cli.resume(self.session, "s2", **self.lease())
        previous = self.session
        self.assertFalse(old.stopped)
        self.assert_resume_blocked("s2")
        restarted = GrokConnector(GrokLeaseGate(self.authority), command=self.cli.command,
                                  model=self.cli.model)
        self.session = restarted.resume(previous, "s2", confirmed=True,
                                        stop_verified=True, **self.lease())
        self.cli = restarted
        self.assertEqual(previous.state, "unknown")
        _, output = self.output(self.send(recall=True))
        self.assertIn("secret-marker", "".join(e["chunk"] for e in output))
        self.assertIn("--resume", self.calls()[-1]["args"])

    def test_10_restart_requires_external_stop_evidence(self):
        previous = Session("prior", self.tmp.name, "resource", "synthetic-native", "unknown")
        with self.assertRaises(ConnectorError):
            self.cli.resume(previous, "new", confirmed=True, **self.lease())
        new = self.cli.resume(previous, "new", confirmed=True, stop_verified=True, **self.lease())
        self.assertIsNone(new.turn)  # Resume never replays a prompt or spawns a process.
        self.assertEqual(previous.state, "unknown")

    def test_11_terminal_lease_stale_fence_expiry_and_concurrent_send(self):
        stale = self.lease()
        self.authority.handle, self.authority.generation = "terminal", 2
        with self.assertRaises(ConnectorError):
            self.cli.send(self.session, "stale", "{}", **stale)
        self.authority.valid = False
        with self.assertRaises(ConnectorError):
            self.send()
        self.authority.valid = True

        def send(_):
            try:
                return self.cli.send(self.session, "race", '{"mode":"stall"}', **self.lease())
            except ConnectorError:
                return None

        with ThreadPoolExecutor(2) as pool:
            turns = [t for t in pool.map(send, range(2)) if t]
        self.turns.extend(turns)
        self.assertEqual(len(turns), 1)
        # Lease turnover cannot remove the active turn's exclusion.
        self.authority.generation += 1
        with self.assertRaises(ConnectorError):
            self.send()

    def test_11_other_connector_instance_cannot_bypass_resource_lock(self):
        other = GrokConnector(self.gate, model="grok-test", command=self.cli.command)
        session = other.start("s2", self.tmp.name, **self.lease())
        self.send(mode="stall")
        with self.assertRaises(ConnectorError):
            other.send(session, "other", "{}", **self.lease())
        with self.assertRaises(ConnectorError):
            other.resume(self.session, "s3", confirmed=True, **self.lease())

    def test_error_event_exit_nonzero_is_unknown(self):
        turn = self.send(mode="error")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertEqual(turn.process.returncode, 1)
        self.assertEqual(events[-1]["data"]["kind"], "error")
        self.assertEqual(events[-1]["data"]["payload"]["state"], "unknown")
        self.assertFalse(turn.stopped)
        self.assert_resume_blocked("after-error")

    def test_stderr_is_drained_without_exposing_diagnostics(self):
        turn = self.send(mode="stderr")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertNotIn("synthetic-private-diagnostic", str(events))

    def test_malformed_stream_fails_closed(self):
        self.assert_invalid_stream_blocks_resume("invalid")

    def test_oversize_stream_fails_closed(self):
        self.assert_invalid_stream_blocks_resume("oversize")

    def test_native_id_mismatch_fails_closed(self):
        self.assert_invalid_stream_blocks_resume("mismatch")

    def assert_invalid_stream_blocks_resume(self, mode):
        turn = self.send(mode=mode)
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertFalse(turn.stopped)
        self.assert_resume_blocked("next-" + mode)

    def test_no_usage_receipt_reports_null_not_zero(self):
        turn = self.send(mode="no_usage")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual(usage, dict(input_tokens=None, output_tokens=None,
                                     context_used=None, context_size=None))
        done = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "done")
        self.assertIsNone(done["cache_read_input_tokens"])
        self.assertIsNone(done["cache_creation_input_tokens"])

    def test_trust_folder_is_explicit_opt_in(self):
        self.output(self.send())
        self.assertNotIn("--trust", self.calls()[0]["args"])
        cli = GrokConnector(self.gate, model="grok-test", command=self.cli.command,
                            trust_folder=True)
        session = cli.start("trusted", self.tmp.name, **self.lease())
        turn = cli.send(session, "trusted-1", json.dumps({}), **self.lease())
        self.turns.append(turn)
        self.output(turn)
        self.assertIn("--trust", self.calls()[-1]["args"])

    def test_explicit_model_required_and_session_override(self):
        with self.assertRaises(ValueError):
            GrokConnector(self.gate)
        with self.assertRaises(ValueError):
            GrokConnector(self.gate, model="")
        self.session.model = "grok-override"
        self.output(self.send())
        self.assertEqual(self.calls()[0]["args"][self.calls()[0]["args"].index("--model") + 1],
                         "grok-override")

    def test_20_missing_cli_is_unknown_without_retry(self):
        self.cli.command = (str(Path(self.tmp.name, "does-not-exist")),)
        turn = self.send()
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertTrue(turn.stopped)
        with self.assertRaises(ConnectorError):
            self.send()

    def test_thread_start_failure_reaps_process_and_closes_prompt(self):
        prompt = self.cli._write_prompt('{}')
        fds = (prompt.read_fd, prompt.fd)
        self.addCleanup(self.cli._discard, prompt)
        failure = RuntimeError("synthetic thread start failure")
        with (mock.patch.object(self.cli, "_write_prompt", return_value=prompt),
              mock.patch("threading.Thread.start", side_effect=failure),
              self.assertRaises(RuntimeError) as raised):
            self.send()

        turn = self.session.turn
        process = turn.process

        def reap_on_failure():
            with process:
                if process.poll() is None:
                    process.kill()

        self.addCleanup(reap_on_failure)
        self.assertIs(raised.exception, failure)
        self.assertEqual(process.returncode, -signal.SIGKILL)
        self.assertTrue(process.stdout.closed)
        self.assertTrue(process.stderr.closed)
        self.assertIsNone(prompt.fd)
        self.assertIsNone(prompt.read_fd)
        for fd in fds:
            with self.assertRaises(OSError):
                os.fstat(fd)
        self.assertEqual(self.session.state, "unknown")
        self.assertEqual(turn.wait(0), "unknown")
        events = list(turn.read(timeout=0))
        self.assertEqual([e["data"]["payload"] for e in events],
                         [dict(code="thread_start_failed", state="unknown")])


@unittest.skipUnless(os.environ.get("ANPAI_REAL_GROK") == "1",
                     "opt in: ANPAI_REAL_GROK=1 (2 calls)")
class RealGrokTests(unittest.TestCase):
    def test_20_real_stream_and_resume(self):
        # Uses only the owner's existing login and HOME; never reads auth/config.
        # Grok waits for folder trust in an untrusted checkout, so the real run uses the
        # already-trusted home directory instead of a temp dir (and never passes --trust).
        workdir = os.environ.get("ANPAI_REAL_GROK_WORKDIR") or str(Path.home())
        gate = GrokLeaseGate(LeaseStatus())
        cli = GrokConnector(gate, model=os.environ.get("ANPAI_REAL_GROK_MODEL", "grok-4.7"),
                            turn_timeout=90, cancel_timeout=15)
        lease = dict(lease_id="window", generation=1, principal="owner")
        session = cli.start("real-test", workdir, **lease)
        native = str(uuid.uuid4())
        session.native_id, session.fresh = native, True
        marker = "anpai-" + os.urandom(8).hex()
        prompts = [f"Remember {marker}. Reply exactly: 中文🙂 {marker}. Do not use tools.",
                   "What marker did I ask you to remember? Reply only the marker. Do not use tools."]
        for index, prompt in enumerate(prompts):
            turn = cli.send(session, f"real-{index}", prompt, **lease)
            self.assertEqual(turn.wait(100), "succeeded")
            events = list(turn.read(timeout=1))
            text = "".join(e["data"]["chunk"] for e in events if e["type"] == "session.output")
            self.assertIn(marker, text)
            self.assertEqual(session.native_id, native)
            usage = [e["data"]["payload"] for e in events
                     if e["data"].get("kind") == "usage"]
            self.assertEqual(len(usage), 1)
            self.assertIsInstance(usage[0]["input_tokens"], int)
            self.assertIsInstance(usage[0]["output_tokens"], int)
