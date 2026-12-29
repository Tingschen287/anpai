from concurrent.futures import ThreadPoolExecutor
import errno
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from core.connectors import ConnectorError, LeaseGate, Session
from core.connectors.acp import ACPConnector


# A separate, dependency-free ACP server process. Never touches provider state.
FAKE = r'''
import fcntl
import json
import os
from pathlib import Path
import signal
import sys
import time

args = sys.argv[1:]
assert args[-1] == "acp" and args[-3] == "--model"
assert not any(a in args for a in ("--yolo", "--auto", "--plan", "--login"))
model = args[-2]
native, current, lock = "synthetic-native", None, None

def emit(obj, split=False):
    data = (json.dumps(dict(jsonrpc="2.0", **obj), ensure_ascii=False) + "\n").encode()
    if split:
        for b in data:
            os.write(1, bytes([b]))
    else:
        os.write(1, data)

def reply(req, result):
    emit(dict(id=req["id"], result=result))

def update(kind, **data):
    emit(dict(method="session/update", params=dict(sessionId=native,
              update=dict(sessionUpdate=kind, **data))))

def text(value, split=False, sid=native):
    emit(dict(method="session/update", params=dict(sessionId=sid, update=dict(
        sessionUpdate="agent_message_chunk", content=dict(type="text", text=value)))), split)

def finish(stop="end_turn"):
    result = dict(stopReason=stop)
    if "usage" in current:
        result["usage"] = current["usage"]
    reply(prompt_request, result)

for line in sys.stdin:
    req = json.loads(line)
    method = req.get("method")
    # Log protocol methods and public metadata only, never prompt bodies.
    with open("calls.jsonl", "a") as log:
        log.write(json.dumps(dict(method=method, args=args,
                  session=os.environ.get("ANPAI_SESSION"),
                  params=req.get("params") if method != "session/prompt" else None,
                  response=req.get("result"))) + "\n")
    if method == "initialize":
        if Path("fake-wait").exists():
            Path("handshake-ready").touch()
            while not Path("handshake-go").exists():
                time.sleep(.01)
        reply(req, dict(protocolVersion=1, agentInfo=dict(name="Fake Kimi", version="test"),
                        agentCapabilities=dict(loadSession=not bool(Path("fake-no-load").exists()))))
    elif method in ("session/new", "session/load"):
        lock = open("native.lock", "a")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            emit(dict(id=req["id"], error=dict(code=-32603, message="session in use")))
            continue
        if method == "session/load":
            assert req["params"]["sessionId"] == native
            text("OLD REPLAY MUST NOT APPEAR")
        actual = "wrong-model" if Path("fake-wrong-model").exists() else model
        reply(req, dict(sessionId=native, configOptions=[
            dict(id="model", category="model", currentValue=actual),
            dict(id="thinking", category="thought_level", currentValue="high")]))
    elif method == "session/set_mode":
        assert req["params"]["modeId"] == "default"
        if Path("hold-mode").exists():
            Path("native-ready").touch()
            while not Path("finish").exists():
                time.sleep(.01)
        reply(req, {})
    elif method == "session/prompt":
        prompt_request = req
        current = json.loads(req["params"]["prompt"][0]["text"])
        mode = current.get("mode", "basic")
        if current.get("remember"):
            Path("memory").write_text(current["remember"])
        if mode == "stderr":
            os.write(2, b"synthetic-secret-diagnostic" * 90000)
        text("就绪")
        if mode in ("cancel", "cancel_success", "no_cancel", "stall"):
            continue
        if mode == "die":
            os.kill(os.getpid(), signal.SIGKILL)
        if mode == "missing":
            sys.exit(0)
        if mode == "invalid":
            os.write(1, b"not JSON\n")
            continue
        if mode == "oversize":
            os.write(1, b"x" * (1024 * 1024 + 1) + b"\n")
            continue
        if mode == "foreign":
            text("foreign body", sid="foreign-native")
            continue
        if mode == "wrong_id":
            emit(dict(id=999, result=dict(stopReason="end_turn")))
            continue
        if mode == "rpc_error":
            emit(dict(id=req["id"], error=dict(code=-32000, message="synthetic-secret-diagnostic")))
            continue
        if mode == "recall":
            text(Path("memory").read_text())
        text("中文\n🙂", split=True)
        update("agent_thought_chunk", content=dict(type="text", text="PRIVATE THOUGHT"))
        update("tool_call", toolCallId="tool-1", title="synthetic touch", status="pending")
        if mode == "permission":
            emit(dict(id="permission-1", method="session/request_permission", params=dict(
                sessionId=native, toolCall=dict(toolCallId="tool-1"), options=[
                    dict(kind="allow_once", optionId="allow"),
                    dict(kind="reject_once", optionId="reject") ])))
            continue
        if mode == "client_request":
            emit(dict(id="client-1", method="fs/read_text_file", params=dict(path="forbidden")))
            continue
        if mode == "late_tool_failure":
            finish()
            update("tool_call_update", toolCallId="tool-1", status="failed", rawOutput="denied")
            continue
        if mode == "recovered_tool_failure":
            update("tool_call_update", toolCallId="tool-1", status="failed")
            text("Recovered answer")
            finish()
            continue
        update("tool_call_update", toolCallId="tool-1", status="completed", rawOutput="ok")
        update("usage_update", used=161, size=1048576)
        finish(current.get("stop", "end_turn"))
        if mode == "receipt_kill":
            os.kill(os.getpid(), signal.SIGKILL)
        if mode == "receipt_exit1":
            sys.exit(1)
        if mode == "receipt_term":
            os.kill(os.getpid(), signal.SIGTERM)
        if mode == "receipt_wait":
            while True:
                time.sleep(.05)
        if mode == "duplicate":
            reply(req, dict(stopReason="cancelled", usage=dict(inputTokens=999, outputTokens=999)))
        if mode == "receipt_hang":
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
    elif method == "session/cancel":
        assert "id" not in req and req["params"]["sessionId"] == native
        text("回执前🙂")
        if mode == "no_cancel":
            continue
        finish("end_turn" if mode == "cancel_success" else "cancelled")
        text("回执后")
        update("usage_update", used=170, size=1048576)
    elif req.get("id") == "permission-1":
        assert req["result"]["outcome"] == dict(outcome="selected", optionId="reject")
        update("tool_call_update", toolCallId="tool-1", status="failed", rawOutput="denied")
        finish()
    elif req.get("id") == "client-1":
        assert req["error"]["code"] == -32601
        finish()
if current and current.get("mode") == "receipt_hang":
    while True:
        time.sleep(1)
'''


# Independent image handshake peer. Record method names and byte counts only.
IMAGE_FAKE = r"""
import json, sys
mode, model = sys.argv[1], sys.argv[-2]
for line in sys.stdin.buffer:
    request = json.loads(line)
    method = request["method"]
    with open("requests", "a") as log:
        print(method, len(line), file=log)
    if method == "initialize":
        caps = {"loadSession": mode != "no-load"}
        if mode != "missing":
            caps["promptCapabilities"] = {"image": {"false": False, "truthy": 1}.get(mode, True)}
        result = {"protocolVersion": 1, "agentCapabilities": caps}
    elif method in ("session/new", "session/load"):
        result = {"sessionId": "other" if mode == "foreign" else "native",
                  "configOptions": [{"id": "model", "currentValue": "other" if mode == "wrong" else model}]}
        if mode == "no-model":
            result.pop("configOptions")
    elif method == "session/set_mode":
        result = {}
        if mode == "switched":
            update = {"sessionUpdate": "config_option_update",
                      "configOptions": [{"id": "model", "currentValue": "other"}]}
            print(json.dumps({"jsonrpc": "2.0", "method": "session/update",
                              "params": {"sessionId": "native", "update": update}}), flush=True)
    elif method == "session/prompt":
        result = {"stopReason": "refusal"}
    else:
        raise AssertionError(method)
    print(json.dumps({"jsonrpc": "2.0", "id": request["id"], "result": result}), flush=True)
"""


class LeaseStatus:
    def __init__(self):
        self.handle, self.generation, self.valid = "window", 1, True

    def __call__(self, session_id, *, lease_id, generation, principal):
        return dict(resource_id="resource", can_write=self.valid and
                    lease_id == self.handle and generation == self.generation and principal == "owner")


class ACPTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.authority = LeaseStatus()
        self.gate = LeaseGate(self.authority)
        self.cli = ACPConnector(self.gate, command=(sys.executable, "-u", "-c", FAKE),
                                model="synthetic-model", turn_timeout=4, cancel_timeout=.25)
        self.session = self.cli.start("s1", self.tmp.name, **self.lease())
        self.turns = []
        self.addCleanup(self.stop)

    def lease(self):
        return dict(lease_id=self.authority.handle, generation=self.authority.generation, principal="owner")

    def stop(self):
        for turn in self.turns:
            if turn.process and not turn.drained.is_set():
                self.cli._kill(turn)
                turn.wait(5)

    def send(self, **request):
        turn = self.cli.send(self.session, "t" + str(len(self.turns)),
                             json.dumps(request, ensure_ascii=False), **self.lease())
        self.turns.append(turn)
        return turn

    def output(self, turn):
        turn.wait(6)
        events = list(turn.read(timeout=1))
        return events, [e["data"] for e in events if e["type"] == "session.output"]

    def ready(self, turn):
        event = turn.events.get(timeout=3)
        self.assertEqual(event["data"]["chunk"], "就绪")

    def calls(self):
        path = Path(self.tmp.name, "calls.jsonl")
        return [json.loads(s) for s in path.read_text().splitlines()] if path.exists() else []

    def usage(self, events):
        return [e["data"]["payload"] for e in events if e["data"].get("kind") == "usage"]

    def test_18_stream_contract_offsets_model_and_capabilities(self):
        turn = self.send()
        events, out = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertTrue(turn.stopped)
        self.assertEqual(self.session.native_id, "synthetic-native")
        self.assertEqual("".join(o["chunk"] for o in out), "就绪中文\n🙂")
        offset = 0
        for row in out:
            self.assertEqual(row["offset"], offset)
            offset += len(row["chunk"].encode())
        self.assertNotIn("PRIVATE THOUGHT", str(events))
        self.assertEqual([e["data"]["kind"] for e in events if e["type"] == "session.turn_event"],
                         ["tool_call", "tool_result", "usage", "done"])
        done = events[-1]["data"]["payload"]
        self.assertEqual((done["model"], done["effort"]), ("synthetic-model", "high"))
        self.assertEqual(done["agent"], dict(name="Fake Kimi", version="test"))
        self.assertFalse(self.cli.capabilities["plan_mode_read_only"])
        self.assertEqual(self.cli.capabilities["sandbox"], "unknown")
        from jsonschema import Draft202012Validator
        schema = json.loads(Path("contracts/ws.schema.json").read_text())
        for seq, event in enumerate(events, 1):
            Draft202012Validator(schema).validate(dict(version=1, epoch="test", seq=seq, **event))

    def test_18_two_turn_load_replay_isolation_and_environment(self):
        self.session.env["ANPAI_SESSION"] = "service-issued"
        self.output(self.send(remember="marker-🙂"))
        native = self.session.native_id
        _, out = self.output(self.send(mode="recall"))
        self.assertIn("marker-🙂", "".join(o["chunk"] for o in out))
        self.assertNotIn("OLD REPLAY", str(out))
        methods = [c["method"] for c in self.calls()]
        self.assertEqual(methods.count("session/new"), 1)
        self.assertEqual(methods.count("session/load"), 1)
        self.assertEqual(methods.count("session/prompt"), 2)
        self.assertEqual(native, self.session.native_id)
        self.assertTrue(all(c["session"] == "service-issued" for c in self.calls()))
        self.assertNotIn("marker-🙂", str(self.calls()))

    def test_11_receipt_usage_and_context_are_separate(self):
        for usage in (None, {}, dict(inputTokens=7, outputTokens=3)):
            events, _ = self.output(self.send(usage=usage))
            self.assertEqual(self.usage(events), [dict(
                input_tokens=(usage or {}).get("inputTokens"),
                output_tokens=(usage or {}).get("outputTokens"),
                context_used=161, context_size=1048576)])

    def test_13_cancel_receipt_late_output_stays_on_old_turn(self):
        turn = self.send(mode="cancel", usage=dict(inputTokens=7, outputTokens=3))
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        self.cli.interrupt(self.session, **self.lease())
        with self.assertRaises(ConnectorError):
            self.send()
        events, out = self.output(turn)
        self.assertEqual(turn.state, "interrupted")
        self.assertEqual([o["chunk"] for o in out], ["回执前🙂", "回执后"])
        self.assertTrue(all(e["data"]["late"] for e in events))
        self.assertTrue(all(e["data"]["turn_id"] == turn.id for e in events))
        self.assertEqual(self.usage(events), [dict(input_tokens=7, output_tokens=3,
                         context_used=170, context_size=1048576)])
        self.assertEqual(sum(c["method"] == "session/cancel" for c in self.calls()), 1)
        _, out = self.output(self.send())
        self.assertNotIn("回执", str(out))

    def test_run_stop_requires_cancel_frame_delivery_before_acceptance(self):
        turn = self.send(mode="cancel")
        self.ready(turn)
        with patch.object(self.cli.gate, "write", side_effect=BlockingIOError):
            with self.assertRaises(ConnectorError):
                self.cli.interrupt(self.session, require_delivery=True, **self.lease())
        self.assertEqual(turn.state, "running")
        self.assertIsNone(turn.cancel_at)
        self.assertEqual(turn.cancel_bytes, 0)
        self.cli.interrupt(self.session, require_delivery=True, **self.lease())
        self.assertGreater(turn.cancel_bytes, 0)
        self.output(turn)
        self.assertEqual(turn.state, "interrupted")
        self.assertTrue(turn.stopped)
        self.assertEqual(sum(c["method"] == "session/cancel" for c in self.calls()), 1)

    def test_06_13_no_cancel_receipt_or_late_success_is_unknown(self):
        for mode in ("cancel_success", "no_cancel"):
            turn = self.send(mode=mode)
            self.ready(turn)
            self.cli.interrupt(self.session, **self.lease())
            self.output(turn)
            self.assertEqual(turn.state, "unknown")
            with self.assertRaises(ConnectorError):
                self.send()
            old = self.session
            self.session = self.cli.resume(old, "after-" + mode, confirmed=True, **self.lease())
            self.assertEqual(old.state, "unknown")

    def test_sigkill_after_success_receipt_is_unknown(self):
        self._abnormal_after_success_receipt("receipt_kill", -signal.SIGKILL)

    def test_exit_one_after_success_receipt_is_unknown(self):
        self._abnormal_after_success_receipt("receipt_exit1", 1)

    def test_peer_sigterm_after_success_receipt_is_unknown(self):
        self._abnormal_after_success_receipt("receipt_term", -signal.SIGTERM)

    def _abnormal_after_success_receipt(self, mode, returncode):
        turn = self.send(mode=mode)
        events, _ = self.output(turn)
        self.assertTrue(turn.result_seen)
        self.assertTrue(turn.stopped)
        self.assertEqual(turn.process.returncode, returncode)
        self.assertEqual((turn.state, self.session.state), ("unknown", "unknown"))
        self.assertFalse(any(e["data"].get("kind") == "done" for e in events))
        with self.assertRaises(ConnectorError):
            self.send()

    def test_adapter_sigterm_after_success_receipt_preserves_success(self):
        turn = self.send(mode="receipt_wait")
        events, _ = self.output(turn)
        self.assertEqual(turn.process.returncode, -signal.SIGTERM)
        self.assertEqual((turn.state, self.session.state), ("succeeded", "idle"))
        self.assertTrue(turn.stopped)
        self.assertEqual(events[-1]["data"]["kind"], "done")

    def test_06_missing_receipt_kill_timeout_and_drain_hang_no_retry(self):
        self.cli.turn_timeout = 1.5
        for mode in ("missing", "die", "stall", "receipt_hang", "receipt_kill"):
            with self.subTest(mode=mode):
                turn = self.send(mode=mode)
                events, _ = self.output(turn)
                self.assertEqual(turn.state, "unknown")
                self.assertTrue(turn.stopped)
                self.assertFalse(any(e["data"].get("kind") == "done" for e in events))
                before = len(self.calls())
                for _ in range(2):
                    with self.assertRaises(ConnectorError):
                        self.send()
                self.assertEqual(len(self.calls()), before)
                self.session = self.cli.resume(self.session, "after-" + mode, confirmed=True, **self.lease())

    def test_cleanup_identity_eio_and_permission_denied_drains_unknown(self):
        for err in (errno.EIO, errno.EPERM):
            with self.subTest(errno=err):
                # Each case gets a fresh lease gate: unknown deliberately fences reuse.
                self.gate = LeaseGate(self.authority)
                self.cli.gate = self.gate
                self.session = self.cli.start('s-' + str(err), self.tmp.name, **self.lease())
                self.cli.turn_timeout = 1
                turn = self.send(mode='stall')
                self.ready(turn)
                try:
                    with patch.object(self.cli, '_process_info', side_effect=OSError(err, 'synthetic')):
                        events, _ = self.output(turn)
                    self.assertTrue(turn.drained.is_set())
                    self.assertFalse(turn.stopped)
                    self.assertEqual((turn.state, self.session.state), ('unknown', 'unknown'))
                    self.assertTrue(all(stream.closed for stream in
                                        (turn.process.stdin, turn.process.stdout, turn.process.stderr)))
                    self.assertTrue(any(e['data'].get('kind') == 'error' for e in events))
                    with self.assertRaises(ConnectorError):
                        self.send()
                finally:
                    if turn.process.poll() is None:
                        turn.process.kill()
                    turn.process.wait(timeout=3)

    def test_unexpected_stop_verification_exception_drains_unknown(self):
        with patch.object(self.cli, '_stopped', side_effect=RuntimeError('synthetic')):
            turn = self.send()
            events, _ = self.output(turn)
        self.assertEqual((turn.state, self.session.state), ('unknown', 'unknown'))
        self.assertFalse(turn.stopped)
        self.assertTrue(any(e['data'].get('kind') == 'error' for e in events))

    def test_06_protocol_failures_and_missing_usage_validation(self):
        for mode in ("invalid", "oversize", "foreign", "wrong_id", "basic"):
            turn = self.send(mode=mode, usage=dict(inputTokens=-1))
            self.output(turn)
            self.assertEqual(turn.state, "unknown")
            self.session = self.cli.resume(self.session, "after-" + mode, confirmed=True, **self.lease())

    def test_18_permission_denied_tool_failure_and_unknown_client_method(self):
        events, _ = self.output(self.send(mode="permission"))
        terminal = events[-1]["data"]["payload"]
        self.assertEqual(terminal["permission_denials"], [dict(toolCallId="tool-1")])
        self.assertEqual(terminal["failed_tool_calls"], ["tool-1"])
        self.assertTrue(any(e["data"].get("kind") == "tool_result" and
                            e["data"]["payload"]["status"] == "failed" for e in events))
        self.assertEqual((events[-1]["data"]["kind"], terminal["code"]), ("error", "tool_execution_failed"))
        self.assertEqual(self.session.turn.state, "failed")
        turn = self.send(mode="client_request")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "failed")
        self.assertEqual(events[-1]["data"]["payload"]["permission_denials"],
                         [dict(method="fs/read_text_file")])

    def test_a20_end_turn_with_late_failed_tool_is_failure(self):
        turn = self.send(mode="late_tool_failure")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "failed")
        self.assertEqual(events[-1]["data"]["payload"]["failed_tool_calls"], ["tool-1"])

    def test_end_turn_after_recovered_tool_failure_succeeds(self):
        turn = self.send(mode="recovered_tool_failure")
        events, _ = self.output(turn)
        terminal = events[-1]["data"]
        self.assertEqual(turn.state, "succeeded")
        self.assertEqual(terminal["kind"], "done")
        self.assertNotIn("code", terminal["payload"])
        self.assertEqual(terminal["payload"]["permission_denials"], [])
        self.assertEqual(terminal["payload"]["failed_tool_calls"], ["tool-1"])
        self.assertTrue(any(e["data"].get("kind") == "tool_result" and
                            e["data"]["payload"]["status"] == "failed" for e in events))

    def test_a21_cancel_receipt_has_stop_evidence_after_draining(self):
        turn = self.send(mode="cancel")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertEqual(turn.state, "interrupted")
        self.assertTrue(turn.drained.is_set() and turn.stopped)
        self.assertEqual(turn.stop_kind, "cancel_receipt")

    def test_rpc_error_exit_zero_is_failure_without_diagnostic_leak(self):
        turn = self.send(mode="rpc_error")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "failed")
        self.assertEqual(turn.process.returncode, 0)
        self.assertNotIn("synthetic-secret-diagnostic", str(events))

    def test_native_session_in_use_stops_without_prompt_or_retry(self):
        self.output(self.send())
        with open(Path(self.tmp.name, "native.lock"), "a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            before = sum(c["method"] == "session/prompt" for c in self.calls())
            turn = self.send()
            self.output(turn)
            self.assertEqual(turn.state, "failed")
            self.assertEqual(sum(c["method"] == "session/prompt" for c in self.calls()), before)

    def test_12_fence_and_concurrent_cross_connector_writers(self):
        stale = self.lease()
        self.authority.generation += 1
        with self.assertRaises(ConnectorError):
            self.cli.send(self.session, "stale", "{}", **stale)
        def once(_):
            try:
                return self.send(mode="stall")
            except ConnectorError:
                return None
        with ThreadPoolExecutor(2) as pool:
            turns = [t for t in pool.map(once, range(2)) if t]
        self.assertEqual(len(turns), 1)
        other = self.cli.start("other", self.tmp.name, **self.lease())
        with self.assertRaises(ConnectorError):
            self.cli.send(other, "other", "{}", **self.lease())
        with self.assertRaises(ConnectorError):
            self.cli.resume(self.session, "resumed", confirmed=True, **self.lease())
        self.authority.valid = False
        with self.assertRaises(ConnectorError):
            self.cli.interrupt(self.session, **self.lease())

    def test_12_fence_rechecked_after_handshake(self):
        Path(self.tmp.name, "fake-wait").touch()
        turn = self.send()
        deadline = time.monotonic() + 3
        while not Path(self.tmp.name, "handshake-ready").exists():
            self.assertLess(time.monotonic(), deadline)
            time.sleep(.01)
        self.authority.valid = False
        Path(self.tmp.name, "handshake-go").touch()
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertNotIn("session/prompt", [c["method"] for c in self.calls()])

    def test_06_recovery_requires_proof_and_never_changes_old_unknown(self):
        previous = Session("prior", self.tmp.name, "resource", "synthetic-native", "unknown")
        for options in ({}, dict(confirmed=True)):
            with self.assertRaises(ConnectorError):
                self.cli.resume(previous, "new", **options, **self.lease())
        new = self.cli.resume(previous, "new", confirmed=True, stop_verified=True, **self.lease())
        self.assertEqual(previous.state, "unknown")
        self.assertIsNone(new.turn)
        self.assertEqual(self.calls(), [])
        self.cli._bind("synthetic-native", "resource")
        with self.assertRaises(ConnectorError):
            self.cli._bind("synthetic-native", "another-resource")
        self.gate.bind("synthetic-native", "claude-resource")  # Distinct namespace.

    def test_explicit_model_and_unsupported_effort(self):
        for model in (None, "", "--auto", "space model"):
            with self.assertRaises(ValueError):
                ACPConnector(self.gate, model=model)
        self.session.effort = "low"
        with self.assertRaises(ValueError):
            self.send()
        self.session.effort = None
        self.session.model = "override-model"
        self.output(self.send())
        self.assertIn("override-model", self.calls()[0]["args"])

    def test_model_mismatch_and_unavailable_load_do_not_prompt(self):
        Path(self.tmp.name, "fake-wrong-model").touch()
        turn = self.send()
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertNotIn("session/prompt", [c["method"] for c in self.calls()])
        self.session = self.cli.resume(self.session, "next", confirmed=True, **self.lease())
        Path(self.tmp.name, "fake-wrong-model").unlink()
        Path(self.tmp.name, "fake-no-load").touch()
        turn = self.send()
        self.output(turn)
        self.assertEqual(turn.state, "failed")
        self.assertNotIn("session/prompt", [c["method"] for c in self.calls()])

    def test_duplicate_receipt_does_not_revise_usage_or_outcome(self):
        turn = self.send(mode="duplicate", usage=dict(inputTokens=7, outputTokens=3))
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertEqual(len(self.usage(events)), 1)
        self.assertEqual(self.usage(events)[0]["input_tokens"], 7)

    def test_stderr_and_spawn_failure(self):
        events, _ = self.output(self.send(mode="stderr"))
        self.assertEqual(self.session.turn.state, "succeeded")
        self.assertNotIn("synthetic-secret-diagnostic", str(events))
        self.cli.command = (str(Path(self.tmp.name, "missing-cli")),)
        turn = self.send()
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertTrue(turn.stopped)


class ACPImageTests(unittest.TestCase):
    def run_peer(self, mode, images, *, resume=True):
        with tempfile.TemporaryDirectory() as tmp:
            cli = ACPConnector(LeaseGate(LeaseStatus()), model="fixture",
                               command=(sys.executable, "-u", "-c", IMAGE_FAKE, mode), turn_timeout=4)
            session = Session("s", tmp, "resource", "native" if resume else None)
            turn = cli.send(session, "t", "比较", lease_id="window", generation=1,
                            principal="owner", images=images)
            turn.wait(6)
            self.assertTrue(turn.stopped)
            calls = [line.split() for line in Path(tmp, "requests").read_text().splitlines()]
            return turn, {name: int(size) for name, size in calls}

    def test_no_prompt_without_image_capability_and_locked_model(self):
        for mode in ("missing", "false", "truthy", "no-load", "foreign", "wrong", "no-model", "switched"):
            with self.subTest(mode=mode):
                images = Mock()
                turn, calls = self.run_peer(mode, images)
                self.assertNotIn("session/prompt", calls)
                self.assertFalse(turn.prompt_sent)
                self.assertEqual(turn.state, "failed")
                images.reject.assert_called_once()
                images.blocks.assert_not_called()

    def image_input(self):
        import base64
        from tests.core.backend.test_images import png

        images = Mock()
        images.blocks.return_value = [dict(type="text", text="比较"),
                                      dict(type="image", mimeType="image/png",
                                           data=base64.b64encode(png(1, 1)).decode("ascii"))]
        return images

    def test_changed_before_first_write_fails_without_fencing_explicit_retry(self):
        images = self.image_input()
        images.check.side_effect = [None, None, ConnectorError("IMAGES_NOT_DELIVERED")]
        turn, calls = self.run_peer("changed", images)
        self.assertNotIn("session/prompt", calls)
        self.assertFalse(turn.prompt_sent)
        self.assertEqual((turn.state, turn.session.state), ("failed", "idle"))

    def test_prompt_byte_guard_and_explicit_refusal(self):
        images = self.image_input()
        turn, calls = self.run_peer("refusal", images, resume=False)
        self.assertIn("session/new", calls)
        self.assertEqual(turn.state, "failed")
        images.reject.assert_called_once()
        images.blocks.assert_called_once_with("acp", "比较")
        frame = images.check_size.call_args.args[0]
        self.assertEqual(len(frame), calls["session/prompt"])
        self.assertEqual(json.loads(frame)["params"]["prompt"], images.blocks.return_value)
        self.assertNotIn(images.blocks.return_value[1]["data"], repr(list(turn.read())))


@unittest.skipUnless(os.environ.get("ANPAI_REAL_KIMI") == "1", "opt in: ANPAI_REAL_KIMI=1 (at most 2 prompts)")
class RealKimiTests(unittest.TestCase):
    def test_18_real_stream_and_native_load(self):
        # Exactly two sends, no retry. Existing login only, no auth/config reads.
        with tempfile.TemporaryDirectory() as workdir:
            cli = ACPConnector(LeaseGate(LeaseStatus()),
                               model=os.environ.get("ANPAI_KIMI_MODEL", "kimi-code/kimi-for-coding"),
                               turn_timeout=120)
            lease = dict(lease_id="window", generation=1, principal="owner")
            session = cli.start("real-kimi", workdir, **lease)
            marker = "anpai-" + os.urandom(8).hex()
            prompts = [f"Remember {marker}. Reply exactly: 中文🙂 {marker}. Do not use tools.",
                       "Reply only with the marker I asked you to remember. Do not use tools."]
            for index, prompt in enumerate(prompts):
                turn = cli.send(session, f"real-{index}", prompt, **lease)
                try:
                    self.assertEqual(turn.wait(130), "succeeded")
                finally:
                    if not turn.drained.is_set():
                        cli._kill(turn)
                        turn.wait(5)
                events = list(turn.read(timeout=1))
                self.assertIn(marker, "".join(e["data"]["chunk"] for e in events if e["type"] == "session.output"))
                self.assertIsNotNone(session.native_id)


class KimiTimingTests(unittest.TestCase):
    def test_replay_and_prompt_metadata_are_not_turn_timing(self):
        from core.connectors.acp import _Turn
        cli = ACPConnector(LeaseGate(None), model="test-model")
        for fields in ({}, {"usage": {"inputTokens": 5}}, {"_meta": {"durationMs": 430}}):
            turn = _Turn("t", Session("s", ".", "r", "native"), expected=(4,))
            cli._notification(turn, dict(method="session/update", params=dict(
                sessionId="native", update=dict(sessionUpdate="agent_message_chunk",
                                                durationMs=123, content=dict(type="text", text="old")))))
            self.assertTrue(turn.events.empty())
            turn.prompted = True
            cli._map(turn, dict(jsonrpc="2.0", id=4, result=dict(stopReason="end_turn", **fields)),
                     "", "test-model", None, None, None)
            self.assertEqual(turn.state, "succeeded")
            self.assertIsNone(turn.native_timing)
            self.assertNotIn("duration", repr(turn.receipt_payload))
