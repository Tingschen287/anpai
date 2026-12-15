"""Codex connector tests. Running this file with an exec argument launches the synthetic CLI and exits."""
import json
import os
from pathlib import Path
import signal
import subprocess
import sys
import time


def fake_main():
    """Synthetic `codex exec --json`. No model, auth, or ~/.codex access."""
    args = sys.argv[1:]
    try:
        request = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError as exc:
        Path("fake-error.txt").write_text(repr(exc), encoding="utf-8")
        raise
    mode = request.get("mode", "basic")
    native = args[-2] if "resume" in args and args[-1] == "-" else request.get("native", "synthetic-native")
    with open("fake-calls.jsonl", "a", encoding="utf-8") as log:
        log.write(json.dumps(dict(args=args, session=os.environ.get("ANPAI_SESSION"),
                                  env={k: v for k, v in os.environ.items()
                                       if k.startswith("ANPAI_") or k == "PATH"})) + "\n")

    def emit(value):
        os.write(1, (json.dumps(value, ensure_ascii=False) + "\n").encode())

    def text(item_id, value, phase="item.completed"):
        emit(dict(type=phase, item=dict(id=item_id, type="agent_message", text=value)))

    def finish(failed=False, usage=request.get("usage", dict(
            input_tokens=100, cached_input_tokens=40, output_tokens=10, reasoning_output_tokens=4))):
        if failed:
            body = dict(type="turn.failed", error=dict(message="interrupted" if mode.startswith("cancel") else "turn failed"))
        else:
            body = dict(type="turn.completed")
        if usage is not None:
            body["usage"] = usage
        emit(body)

    def cancel(signum, frame):
        if mode == "no_receipt":
            return  # Exercise escalation when the CLI ignores SIGINT.
        if mode == "real_command":
            emit(dict(type="item.started", item=dict(id="cmd", type="command_execution",
                                                     command="sleep", status="in_progress")))
            sys.exit(1)  # Observed Codex: no turn.failed or turn.completed.
        text("item_late", "回执前🙂")
        if mode == "cancel_success":
            finish()
        elif mode != "no_receipt":
            finish(True)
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
            text("item_after", "回执后")
            finish()
        sys.exit(0)

    signal.signal(signal.SIGINT, cancel)
    if mode == "die":
        os.kill(os.getpid(), signal.SIGKILL)
    emit(dict(type="thread.started", thread_id=native))
    if mode == "native_only":
        Path("native-ready").touch()
        while not Path("finish").exists():
            time.sleep(.01)
        finish()
        return
    emit(dict(type="turn.started"))
    if mode == "invalid":
        os.write(1, b"{broken}\n")
        sys.exit(0)
    if mode == "oversize":
        os.write(1, b"x" * (1024 * 1024 + 1))
        sys.exit(0)
    if mode == "mismatch":
        emit(dict(type="thread.started", thread_id="different-native"))
        sys.exit(0)
    if mode == "stderr":
        os.write(2, b"synthetic-private-diagnostic" * 1000)
    if mode not in ("snapshot", "blocks"):
        text("item_ready", "就绪")
    if mode in ("crash_child", "crash_detached_group", "clean_terminal_with_child", "malformed_after_terminal"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL,
                                 process_group=0 if mode == "crash_detached_group" else None)
        Path(request.get("tag", "child") + ".pid").write_text(str(child.pid))
        if mode in ("clean_terminal_with_child", "malformed_after_terminal"):
            finish()
            if mode == "malformed_after_terminal":
                os.write(1, b"{broken}\n")
            sys.exit(0)
        sys.exit(42)
    if mode in ("real_command", "natural_child"):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                 stderr=subprocess.DEVNULL, start_new_session=True)
        Path(request.get("tag", "child") + ".pid").write_text(str(child.pid))
        if mode == "natural_child":
            finish()
            sys.exit(0)
        while True:
            time.sleep(.05)
    if mode.startswith("cancel") or mode in ("no_receipt", "stall"):
        while True:
            time.sleep(.05)
    if mode == "missing_result":
        sys.exit(0)
    path = Path("fake-context.json")
    if request.get("remember"):
        path.write_text(json.dumps(request["remember"]), encoding="utf-8")
    answer = json.loads(path.read_text()) if request.get("recall") else "中文\n第二行🙂"
    if mode == "snapshot":
        full = "就绪" + answer
        text("item_snap", "就绪", "item.updated")
        text("item_snap", full, "item.updated")
        text("item_snap", full)
    elif mode == "blocks":
        emit(dict(type="item.completed", item=dict(id="item_think", type="reasoning", text="不应出现的思考")))
        text("item_body", "就绪" + answer)
    else:
        text("item_body", answer)
        emit(dict(type="item.started", item=dict(
            id="item_cmd", type="command_execution", command="synthetic",
            aggregated_output="", exit_code=None, status="in_progress")))
        status = "declined" if mode == "declined" else "completed"
        emit(dict(type="item.completed", item=dict(
            id="item_cmd", type="command_execution", command="synthetic",
            aggregated_output="<script>数据</script>", exit_code=0, status=status)))
    if mode == "error":
        finish(True)
    else:
        finish(False)
    for record in request.get("after_terminal", []):
        emit(record)
    if mode == "receipt_kill":
        os.kill(os.getpid(), signal.SIGKILL)
    if mode == "receipt_exit1":
        sys.exit(1)
    if mode == "hang":
        while True:
            time.sleep(.05)
    sys.exit(0)


if __name__ == "__main__" and sys.argv[1:2] == ["exec"]:
    try:
        fake_main()
    except Exception as exc:  # noqa: BLE001 - leave a trace the parent test can read
        Path("fake-error.txt").write_text(repr(exc), encoding="utf-8")
        raise
    raise SystemExit(0)


from concurrent.futures import ThreadPoolExecutor
import tempfile
import unittest
from unittest import mock

from core.connectors import ConnectorError, LeaseGate, Session
from core.connectors.codex import BYPASS, CodexConnector


class LeaseStatus:
    def __init__(self):
        self.handle, self.generation, self.valid = "window", 1, True

    def __call__(self, session_id, *, lease_id, generation, principal):
        return dict(resource_id="resource", can_write=self.valid and
                    lease_id == self.handle and generation == self.generation and principal == "owner")


from interrupt_checks import InterruptChecks


class CodexTests(InterruptChecks, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.authority = LeaseStatus()
        self.gate = LeaseGate(self.authority)
        self.cli = CodexConnector(self.gate, command=(sys.executable, str(Path(__file__))),
                                  model="gpt-6-luna", effort="low", turn_timeout=5, cancel_timeout=.5)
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
        if not path.exists():
            return []
        return [json.loads(line) for line in path.read_text().splitlines()]

    def test_image_flags_cannot_absorb_resume_id_or_stdin(self):
        images = mock.Mock()
        images.paths.return_value = ["/one image.png", "/two.jpg"]
        for native in (None, "synthetic-native"):
            with self.subTest(native=native):
                self.session.native_id = native
                argv = self.cli._argv(self.session, images)
                start = argv.index("--image")
                self.assertEqual(argv[start:start + 5],
                                 ["--image", "/one image.png", "--image", "/two.jpg", "--json"])
                self.assertEqual("resume" in argv, bool(native))
                self.assertEqual(argv[-2:] if native else argv[-1:], [native, "-"] if native else ["-"])

    def test_image_paths_fenced_and_checked_before_spawn(self):
        images = mock.Mock()
        images.paths.return_value = ["/one.png"]
        self.session._rerun_input_guard = guard = mock.Mock()
        with mock.patch("core.connectors.codex.subprocess.Popen") as launch:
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
        guard.expect.assert_called_once_with(len("图\n".encode()))
        self.assertEqual(images.method_calls, [mock.call.paths(), mock.call.check_size("图\n".encode()),
                                              mock.call.check()])
        self.assertEqual(self.session.state, "idle")
        self.assertIsNone(self.session.turn)

    def test_image_only_stdin_write_is_fenced_and_empty(self):
        fake = """
import json, sys
assert sys.argv[-1] == "-"
assert sys.stdin.buffer.read() == b""
print(json.dumps(dict(type="thread.started", thread_id="synthetic-native")))
print(json.dumps(dict(type="turn.completed")))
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

    def test_image_rejection_requires_explicit_terminal_code(self):
        from core.connectors import Turn
        self.session.native_id = "synthetic-native"
        for code in ("unsupported_image", "other"):
            turn = Turn("images", self.session)
            turn.images = mock.Mock()
            error = dict(code=code, message="unsupported_image")
            self.cli._map(turn, dict(type="turn.failed", error=error), {"denials": []})
            self.assertEqual(turn.images.reject.called, code == "unsupported_image")

    def test_usage_only_has_no_native_clock_on_start_or_resume(self):
        from unittest.mock import patch
        self.session.codex_task_timing = True
        with patch.dict(os.environ, {"CODEX_HOME": self.tmp.name}):
            for _ in range(2):
                turn = self.send()
                self.output(turn)
                self.assertEqual(turn.state, "succeeded")
                self.assertIsNone(turn.codex_timing.resolve(turn))
                self.assertIsNone(turn.native_timing)
        self.assertEqual(["resume" in call["args"] for call in self.calls()], [False, True])

    def test_03_events_offsets_usage_and_no_bypass(self):
        turn = self.send()
        events, outputs = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertEqual(self.session.native_id, "synthetic-native")
        self.assertFalse(self.session.fresh)
        self.assertEqual("".join(o["chunk"] for o in outputs), "就绪中文\n第二行🙂")
        offset = 0
        for out in outputs:
            self.assertEqual(out["offset"], offset)
            self.assertFalse(out["late"])
            offset += len(out["chunk"].encode())
        kinds = [e["data"]["kind"] for e in events if e["type"] == "session.turn_event"]
        self.assertEqual(kinds, ["tool_call", "tool_result", "usage", "done"])
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual(usage, dict(input_tokens=60, output_tokens=10, context_used=None, context_size=None))
        done = events[-1]["data"]["payload"]
        self.assertEqual(done["permission_denials"], [])
        self.assertNotIn("不应出现的思考", "".join(o["chunk"] for o in outputs))
        call = self.calls()[0]
        self.assertEqual(call["args"][-1], "-")
        self.assertIn("exec", call["args"])
        self.assertNotIn("resume", call["args"])
        self.assertIn("gpt-6-luna", call["args"])
        self.assertIn('model_reasoning_effort="low"', call["args"])
        self.assertIn("--skip-git-repo-check", call["args"])
        self.assertTrue(all(flag not in call["args"] for flag in BYPASS))
        self.assertNotIn("中文", " ".join(call["args"]))
        try:
            from jsonschema import Draft202012Validator
        except ImportError:
            return
        schema = json.loads(Path("contracts/ws.schema.json").read_text())
        for seq, event in enumerate(events, 1):
            Draft202012Validator(schema).validate(dict(version=1, epoch="test", seq=seq, **event))

    def test_03_resume_stdin_snapshot_reasoning_and_declined(self):
        self.session.env["ANPAI_SESSION"] = "service-issued"
        self.output(self.send(remember="marker-🙂"))
        turn = self.send(recall=True)
        _, output = self.output(turn)
        self.assertIn("marker-🙂", "".join(e["chunk"] for e in output))
        calls = self.calls()
        self.assertNotIn("resume", calls[0]["args"])
        self.assertIn("resume", calls[1]["args"])
        self.assertIn("synthetic-native", calls[1]["args"])
        self.assertNotIn("-C", calls[1]["args"])
        self.assertTrue(all(c["session"] == "service-issued" for c in calls))
        self.assertNotIn("marker-🙂", str(calls))
        for mode in ("snapshot", "blocks"):
            _, out = self.output(self.send(mode=mode))
            self.assertEqual("".join(e["chunk"] for e in out), "就绪中文\n第二行🙂", mode)
            self.assertNotIn("不应出现的思考", "".join(e["chunk"] for e in out))
        denied = self.send(mode="declined")
        events, _ = self.output(denied)
        self.assertEqual(denied.state, "succeeded")
        self.assertEqual(events[-1]["data"]["payload"]["permission_denials"],
                         [{"tool_name": "command", "command": "synthetic"}])
        self.assertTrue(any(e["data"].get("kind") == "tool_result" and e["data"]["payload"].get("is_error")
                            for e in events))

    def _once(self, sid, **request):
        cli = CodexConnector(self.gate, command=self.cli.command, model="gpt-6-luna", effort="low",
                             turn_timeout=5, cancel_timeout=.5)
        session = cli.start(sid, self.tmp.name, **self.lease())
        turn = cli.send(session, sid, json.dumps(request), **self.lease())
        self.turns.append(turn)
        return cli, session, turn

    def test_a19_resumed_session_without_baseline_reports_unknown_usage(self):
        session = Session('resumed', self.tmp.name, 'resource', native_id='synthetic-native')
        turn = self.cli.send(session, 'resumed-1', json.dumps({'usage': {
            'input_tokens': 180, 'cached_input_tokens': 70, 'output_tokens': 25}}), **self.lease())
        self.turns.append(turn)
        events, _ = self.output(turn)
        usage = next(e['data']['payload'] for e in events if e['data'].get('kind') == 'usage')
        self.assertEqual((usage['input_tokens'], usage['output_tokens']), (None, None))
        turn = self.cli.send(session, 'resumed-2', json.dumps({'usage': {
            'input_tokens': 200, 'cached_input_tokens': 75, 'output_tokens': 30}}), **self.lease())
        self.turns.append(turn)
        events, _ = self.output(turn)
        usage = next(e['data']['payload'] for e in events if e['data'].get('kind') == 'usage')
        self.assertEqual((usage['input_tokens'], usage['output_tokens']), (15, 5))

    def test_a19_missing_round_invalidates_session_usage_baseline(self):
        requests = [dict(input_tokens=10, cached_input_tokens=0, output_tokens=3), None,
                    dict(input_tokens=40, cached_input_tokens=0, output_tokens=10),
                    dict(input_tokens=50, cached_input_tokens=0, output_tokens=12)]
        reported = []
        for raw in requests:
            events, _ = self.output(self.send(usage=raw))
            usage = next(e['data']['payload'] for e in events if e['data'].get('kind') == 'usage')
            reported.append((usage['input_tokens'], usage['output_tokens']))
        self.assertEqual(reported, [(10, 3), (None, None), (None, None), (10, 2)])

    def test_a19_partial_missing_usage_invalidates_only_that_dimension(self):
        for missing in ('input', 'output'):
            with self.subTest(missing=missing):
                cli, session, first = self._once('partial-' + missing,
                    usage=dict(input_tokens=10, cached_input_tokens=0, output_tokens=3))
                self.output(first)
                partial = {'output_tokens': 5} if missing == 'input' else {
                    'input_tokens': 20, 'cached_input_tokens': 0}
                counts = []
                for index, raw in enumerate((partial, dict(input_tokens=40, cached_input_tokens=0, output_tokens=10),
                                             dict(input_tokens=50, cached_input_tokens=0, output_tokens=12))):
                    turn = cli.send(session, f'{missing}-{index}', json.dumps({'usage': raw}), **self.lease())
                    self.turns.append(turn)
                    events, _ = self.output(turn)
                    usage = next(e['data']['payload'] for e in events if e['data'].get('kind') == 'usage')
                    counts.append((usage['input_tokens'], usage['output_tokens']))
                expected = ([(None, 2), (None, 5), (10, 2)] if missing == 'input'
                            else [(10, None), (20, None), (10, 2)])
                self.assertEqual(counts, expected)

    def test_a19_missing_terminal_receipt_invalidates_baseline(self):
        self.output(self.send(usage=dict(input_tokens=10, cached_input_tokens=0, output_tokens=3)))
        turn = self.send(mode='missing_result')
        self.output(turn)
        self.assertEqual(turn.state, 'unknown')
        self.assertEqual(self.cli._usage[self.session.native_id], (None, None))
        self.assertEqual(self.cli._delta(self.session.native_id, (40, 10)), (None, None))

    def test_a19_total_only_usage_does_not_guess_input_and_output(self):
        _, _, turn = self._once('total-only', usage={'total_tokens': 15})
        events, _ = self.output(turn)
        usage = next(e['data']['payload'] for e in events if e['data'].get('kind') == 'usage')
        self.assertEqual((usage['input_tokens'], usage['output_tokens']), (None, None))

    def test_a19_missing_cache_usage_does_not_guess_uncached_input(self):
        _, _, turn = self._once('missing-cache', usage={'input_tokens': 15, 'output_tokens': 4})
        events, _ = self.output(turn)
        usage = next(e['data']['payload'] for e in events if e['data'].get('kind') == 'usage')
        self.assertEqual((usage['input_tokens'], usage['output_tokens']), (None, 4))

    def test_11_bare_total_missing_usage_and_cumulative_delta(self):
        _, _, bare = self._once("bare", usage={"total_tokens": 15})
        events, _ = self.output(bare)
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (None, None))
        _, _, integer = self._once("integer", usage=21)
        events, _ = self.output(integer)
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (None, None))
        _, _, missing = self._once("missing", usage=None)
        events, _ = self.output(missing)
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual(usage, dict(input_tokens=None, output_tokens=None, context_used=None, context_size=None))
        self.assertEqual(missing.state, "succeeded")
        cli, session, first = self._once("cum", usage=dict(
            input_tokens=100, cached_input_tokens=40, output_tokens=10))
        events, _ = self.output(first)
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (60, 10))
        second = cli.send(session, "cum-2", json.dumps(dict(
            usage=dict(input_tokens=180, cached_input_tokens=70, output_tokens=25))), **self.lease())
        self.turns.append(second)
        events, _ = self.output(second)
        usage = next(e["data"]["payload"] for e in events if e["data"].get("kind") == "usage")
        self.assertEqual((usage["input_tokens"], usage["output_tokens"]), (50, 15))

    def test_11_decreased_cumulative_is_unknown(self):
        self.output(self.send(usage=dict(input_tokens=100, cached_input_tokens=40, output_tokens=10)))
        turn = self.send(usage=dict(input_tokens=10, cached_input_tokens=0, output_tokens=1))
        self.output(turn)
        self.assertEqual(turn.state, "unknown")

    def test_explicit_model_and_effort_are_required(self):
        self.session.model, self.session.effort = "gpt-6.1-sol", "high"
        self.output(self.send())
        call = self.calls()[-1]
        self.assertIn("gpt-6.1-sol", call["args"])
        self.assertIn('model_reasoning_effort="high"', call["args"])
        self.session.effort = "minimal"
        with self.assertRaises(ValueError):
            self.send()
        self.session.effort = "low"
        bare = CodexConnector(self.gate, command=self.cli.command, turn_timeout=5, cancel_timeout=.5)
        session = bare.start("s-bare", self.tmp.name, **self.lease())
        with self.assertRaises(ValueError):
            bare.send(session, "no-model", "{}", **self.lease())
        self.assertEqual(len(self.calls()), 1)

    def test_08_interrupt_receipt_exit_zero_and_late_events(self):
        turn = self.send(mode="cancel")
        self.ready(turn)
        with self.gate.lock:
            self.cli.interrupt(self.session, **self.lease())
            with self.assertRaises(ConnectorError):
                self.send()
        events, output = self.output(turn)
        self.assertEqual(turn.state, "interrupted", self.stop_diagnostics(turn, events))
        self.assertEqual(turn.process.returncode, 0)
        self.assertEqual([e["chunk"] for e in output], ["回执前🙂", "回执后"])
        self.assertTrue(all(e["data"]["late"] for e in events))
        self.assertTrue(all(e["data"]["turn_id"] == turn.id for e in events))
        _, nxt = self.output(self.send())
        self.assertNotIn("回执", "".join(e["chunk"] for e in nxt))

    def test_interrupt_drains_buffered_receipt_after_reader_delay(self):
        turn = self.send(mode="cancel")
        self.ready(turn)
        with self.gate.lock:
            self.cli.interrupt(self.session, **self.lease())
            self.assertEqual(turn.process.wait(timeout=2), 0)
            # Leave the exit and all its output pending past the signal deadline.
            time.sleep(self.cli.cancel_timeout + .1)
        events, output = self.output(turn)
        self.assertEqual((turn.state, turn.stop_kind), ("interrupted", "cancel_receipt"),
                         self.stop_diagnostics(turn, events))
        self.assertEqual([e["chunk"] for e in output], ["回执前🙂", "回执后"])

    def test_08_success_result_uses_stop_evidence_not_cancel_receipt(self):
        turn = self.send(mode="cancel_success")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertEqual(turn.state, "interrupted")
        self.assertEqual(turn.stop_kind, "execution_stopped")
        self.assertEqual(self.output(self.send())[0][-1]["data"]["kind"], "done")

    def test_08_ignored_interrupt_force_killed_and_confirmed_stopped(self):
        turn = self.send(mode="no_receipt")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "interrupted", self.stop_diagnostics(turn, events))
        self.assertEqual(turn.process.returncode, -signal.SIGKILL)
        self.assertTrue(turn.stopped)
        self.assertEqual(turn.stop_kind, "execution_stopped")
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

    def test_09_missing_result_blocks_resume(self):
        self.assert_missing_result_blocks_resume("missing_result")

    def test_09_self_kill_blocks_resume(self):
        self.assert_missing_result_blocks_resume("die")

    def assert_missing_result_blocks_resume(self, mode):
        self.output(self.send())
        turn = self.send(mode=mode)
        self.output(turn)
        self.assertEqual((turn.state, self.session.state), ("unknown", "unknown"))
        with self.assertRaises(ConnectorError):
            self.send()
        self.assertEqual(len(self.calls()), len(self.turns))
        self.assert_resume_blocked("next-" + mode)

    def test_09_receipt_timeout_blocks_resume(self):
        self.assert_timed_out_turn_blocks_resume("stall", .4)

    def test_09_drain_timeout_blocks_resume(self):
        self.assert_timed_out_turn_blocks_resume("hang", 1)

    def assert_timed_out_turn_blocks_resume(self, mode, timeout):
        self.cli.turn_timeout = timeout
        turn = self.send(mode=mode)
        self.output(turn)
        self.assertIsNotNone(turn.process.returncode)
        self.assertEqual(turn.state, "unknown")
        self.assertFalse(turn.stopped)
        self.assert_resume_blocked("next-" + mode)

    def test_10_explicit_resume_preserves_unknown(self):
        self.output(self.send(remember="secret-marker"))
        old = self.send(mode="die")
        self.output(old)
        with self.assertRaises(ConnectorError):
            self.cli.resume(self.session, "s2", **self.lease())
        previous = self.session
        self.assertFalse(old.stopped)
        self.assert_resume_blocked("s2")
        restarted = CodexConnector(LeaseGate(self.authority), command=self.cli.command,
                                   model=self.cli.model, effort=self.cli.effort)
        self.session = restarted.resume(previous, "s2", confirmed=True,
                                        stop_verified=True, **self.lease())
        self.cli = restarted
        self.assertEqual(previous.state, "unknown")
        _, output = self.output(self.send(recall=True))
        self.assertIn("secret-marker", "".join(e["chunk"] for e in output))

    def test_10_restart_requires_external_stop_evidence(self):
        previous = Session("prior", self.tmp.name, "resource", "synthetic-native", "unknown")
        with self.assertRaises(ConnectorError):
            self.cli.resume(previous, "new", confirmed=True, **self.lease())
        new = self.cli.resume(previous, "new", confirmed=True, stop_verified=True, **self.lease())
        self.assertIsNone(new.turn)
        self.assertEqual(previous.state, "unknown")

    def test_11_lease_fence_and_other_connector(self):
        stale = self.lease()
        self.authority.handle, self.authority.generation = "terminal", 2
        with self.assertRaises(ConnectorError):
            self.cli.send(self.session, "stale", "{}", **stale)
        self.authority.valid = False
        with self.assertRaises(ConnectorError):
            self.send()
        self.authority.valid = True

        def once(_):
            try:
                return self.cli.send(self.session, "race", json.dumps(dict(mode="stall")), **self.lease())
            except ConnectorError:
                return None

        with ThreadPoolExecutor(2) as pool:
            turns = [t for t in pool.map(once, range(2)) if t]
        self.turns.extend(turns)
        self.assertEqual(len(turns), 1)
        self.authority.generation += 1
        with self.assertRaises(ConnectorError):
            self.send()
        other = CodexConnector(self.gate, command=self.cli.command, model="gpt-6-luna", effort="low")
        session = other.start("s-other", self.tmp.name, **self.lease())
        with self.assertRaises(ConnectorError):
            other.send(session, "other", "{}", **self.lease())
        with self.assertRaises(ConnectorError):
            other.resume(self.session, "s3", confirmed=True, **self.lease())

    def test_error_result_exit_zero_is_failure(self):
        turn = self.send(mode="error")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "failed")
        self.assertEqual(turn.process.returncode, 0)
        self.assertEqual(events[-1]["data"]["kind"], "error")
        self.assertEqual(events[-1]["data"]["payload"]["state"], "failed")

    def test_malformed_stream_fails_closed(self):
        self.assert_invalid_stream_blocks_resume("invalid")

    def test_oversize_stream_fails_closed(self):
        self.assert_invalid_stream_blocks_resume("oversize")

    def test_native_id_mismatch_fails_closed(self):
        self.assert_invalid_stream_blocks_resume("mismatch")

    def assert_invalid_stream_blocks_resume(self, mode):
        self.output(self.send())
        turn = self.send(mode=mode)
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertFalse(turn.stopped)
        self.assert_resume_blocked("next-" + mode)

    def test_stderr_is_drained(self):
        turn = self.send(mode="stderr")
        events, _ = self.output(turn)
        self.assertEqual(turn.state, "succeeded")
        self.assertNotIn("synthetic-private-diagnostic", str(events))

    def test_20_missing_cli_is_unknown_without_retry(self):
        self.cli.command = (str(Path(self.tmp.name, "does-not-exist")),)
        turn = self.send()
        self.output(turn)
        self.assertEqual(turn.state, "unknown")
        self.assertTrue(turn.stopped)
        with self.assertRaises(ConnectorError):
            self.send()

    def test_11_store_lease_adapter(self):
        from core.store import Store
        with Store(Path(self.tmp.name, "ledger.db")) as store:
            store.create_bot("b", "Bot", {})
            store.create_session("dbs", "b", "codex", "human", self.tmp.name)
            store.register_input_resource("r", "codex", None)
            store.link_session_resource("dbs", "r")
            store.register_principal("owner", "human", "mac_signed")
            gate = LeaseGate(store.lease_status)
            cli = CodexConnector(gate, command=self.cli.command, model="gpt-6-luna", effort="low")
            terminal = store.acquire_lease("r", "owner", "terminal", "2099-01-01T00:00:00Z")
            with self.assertRaises(ConnectorError):
                cli.start("dbs", self.tmp.name, lease_id="window", generation=1, principal="owner")
            lease = {k: terminal[k] for k in ("lease_id", "generation", "principal")}
            session = cli.start("dbs", self.tmp.name, **lease)
            with gate.lock:
                store.release_lease("r", lease["lease_id"], lease["generation"])
            with self.assertRaises(ConnectorError):
                cli.send(session, "revoked", "{}", **lease)

    def test_native_id_cannot_move_resource(self):
        self.cli._bind("synthetic-native", "resource")
        with self.assertRaises(ConnectorError):
            self.cli._bind("synthetic-native", "other")


@unittest.skipUnless(os.environ.get("ANPAI_REAL_CODEX") == "1", "opt in: ANPAI_REAL_CODEX=1 (2 calls)")
class RealCodexTests(unittest.TestCase):
    def test_18_real_stream_and_resume(self):
        # Existing login and HOME only. Does not read auth or write ~/.codex.
        with tempfile.TemporaryDirectory() as workdir:
            gate = LeaseGate(LeaseStatus())
            cli = CodexConnector(gate, model=os.environ.get("ANPAI_CODEX_MODEL", "gpt-6-luna"),
                                 effort=os.environ.get("ANPAI_CODEX_EFFORT", "low"), turn_timeout=120)
            lease = dict(lease_id="window", generation=1, principal="owner")
            session = cli.start("real-test", workdir, **lease)
            marker = "anpai-" + os.urandom(8).hex()
            prompts = [f"Remember {marker}. Reply exactly: 中文🙂 {marker}. Do not use tools.",
                       "What marker did I ask you to remember? Reply only the marker. Do not use tools."]
            for index, prompt in enumerate(prompts):
                turn = cli.send(session, f"real-{index}", prompt, **lease)
                self.assertEqual(turn.wait(150), "succeeded")
                events = list(turn.read(timeout=1))
                text = "".join(e["data"]["chunk"] for e in events if e["type"] == "session.output")
                self.assertIn(marker, text)
                self.assertIsNotNone(session.native_id)
                self.assertTrue(all(flag not in (turn.process.args or []) for flag in BYPASS))


class CodexTimingTests(unittest.TestCase):
    def setUp(self):
        from datetime import datetime
        from uuid import UUID
        from core.connectors import Turn
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.thread = "01940000-0000-7000-8000-000000000001"
        day = datetime.fromtimestamp((UUID(self.thread).int >> 80) / 1000)
        folder = self.home / "sessions" / day.strftime("%Y/%m/%d")
        folder.mkdir(parents=True)
        self.path = folder / f"rollout-{day:%Y-%m-%d}T10-00-00-{self.thread}.jsonl"
        self.handle = Turn("t", Session("s", ".", "r", self.thread))

    def resolve(self, start="current", finish="current", duplicate=False):
        from core.connectors._timing import CodexTiming
        source = CodexTiming(str(self.home))
        source.observe(dict(type="thread.started", thread_id=self.thread))
        source.observe(dict(type="turn.started", turn_id=start))
        if duplicate:
            source.observe(dict(type="turn.started", turn_id=start))
        source.observe(dict(type="turn.completed", turn_id=finish, usage=dict(input_tokens=4)))
        return source.resolve(self.handle)

    def record(self, **fields):
        def task(kind, **extra):
            return json.dumps(dict(type="event_msg", payload=dict(
                type=kind, turn_id="current", started_at=1700000000, **extra))) + "\n"
        self.path.write_text(task("task_started") + task("task_complete", **fields))

    def test_same_turn_milliseconds_then_paired_seconds(self):
        self.record(duration_ms=7123, completed_at=1700000008)
        self.assertEqual(self.resolve().duration_ms, 7123)
        self.record(completed_at=1700000008)
        self.assertEqual(self.resolve().duration_ms, 8000)
        for fields in (dict(completed_at=1699999999), dict(duration_ms=True), dict(duration_ms=-1), {}):
            self.record(**fields)
            self.assertIsNone(self.resolve())

    def test_no_search_or_nearest_turn(self):
        self.assertIsNone(self.resolve())
        self.record(duration_ms=123)
        from unittest.mock import patch
        with patch("core.connectors._timing.os.open", side_effect=AssertionError):
            self.assertIsNone(self.resolve(None, None))
            self.assertIsNone(self.resolve("current", "other"))
            self.assertIsNone(self.resolve(duplicate=True))
        self.assertIsNone(self.resolve("other", "other"))
        original = self.path.read_text()
        self.path.write_text(original * 2)
        self.assertIsNone(self.resolve())
        for bad in ("broken", "{broken}", '{"type":"event_msg","payload":{"type":"task_complete"}}'):
            self.path.write_text(original + bad + "\n")
            self.assertIsNone(self.resolve())
        self.path.write_text(original)
        self.path.with_name(self.path.name.replace("10-00", "11-00")).write_text(original)
        self.assertIsNone(self.resolve())

    def test_link_is_not_followed(self):
        self.record(duration_ms=123)
        target = self.path.rename(self.home / "outside")
        self.path.symlink_to(target)
        self.assertIsNone(self.resolve())

    def test_only_decode_task_metadata(self):
        from unittest.mock import patch
        self.record(duration_ms=7000, last_agent_message='discard "nested" text')
        other = json.dumps(dict(type="event_msg", payload=dict(type="user_message", message="discard")))
        self.path.write_text(other + "\n" + self.path.read_text())
        with patch("core.connectors._timing.json.loads", wraps=json.loads) as decode:
            self.assertEqual(self.resolve().duration_ms, 7000)
        self.assertEqual(decode.call_count, 2)
        for call in decode.call_args_list:
            self.assertNotIn(b"discard", call.args[0])
