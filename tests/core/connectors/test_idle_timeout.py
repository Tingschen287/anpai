"""Idle (activity-reset) timeout beside the wall-clock turn cap, for all four connectors.

A long turn that keeps streaming text, tool calls, tool results, usage or heartbeat
frames must never be reaped by the wall clock alone. Only a child that stays silent
for idle_timeout seconds, or a turn that outlives turn_timeout, is reaped.
Synthetic children only: no model, no authentication, no user configuration.
"""
import os
from pathlib import Path
import signal
import sys
import tempfile
import time
import unittest

from core.connectors import LeaseGate
from core.connectors.acp import ACPConnector
from core.connectors.claude import ClaudeConnector
from core.connectors.codex import CodexConnector
from core.connectors.grok import GrokConnector, GrokLeaseGate


# Shared preamble: a stderr heartbeat keeps a working child observably alive.
_PREAMBLE = """
import os, threading, time

def _beat():
    while True:
        try:
            os.write(2, b"heartbeat")
        except OSError:
            return
        time.sleep(.05)

def _start_beat():
    threading.Thread(target=_beat, daemon=True).start()

def emit(value):
    os.write(1, (json.dumps(value, ensure_ascii=False) + chr(10)).encode())
"""

CLAUDE_FAKE = _PREAMBLE + """
import json, sys

mode = sys.argv[1]
native = "synthetic-native"

if mode == "silent":
    while True:
        time.sleep(.05)

if mode != "active_nostderr":
    _start_beat()
emit({"type": "system", "subtype": "init", "session_id": native})

def progress(index):
    emit({"type": "stream_event", "event": {"type": "content_block_delta", "index": 0,
          "delta": {"type": "text_delta", "text": "progress %d " % index}}})
    emit({"type": "assistant", "message": {"content": [{"type": "tool_use", "id": "tool-%d" % index,
          "name": "Bash", "input": {"command": "synthetic"}}]}})

if mode == "busy":
    index = 0
    while True:
        progress(index)
        index += 1
        time.sleep(.1)

for index in range(6):
    progress(index)
    time.sleep(.1)
emit({"type": "result", "session_id": native, "is_error": False, "subtype": "success",
      "usage": {"input_tokens": 7, "output_tokens": 3}, "permission_denials": []})
sys.exit(0)
"""

CODEX_FAKE = _PREAMBLE + """
import json, sys

mode = sys.argv[1]
native = "synthetic-native"

if mode == "silent":
    while True:
        time.sleep(.05)

if mode != "active_nostderr":
    _start_beat()
emit({"type": "thread.started", "thread_id": native})
emit({"type": "turn.started"})

def progress(index):
    emit({"type": "item.started", "item": {"id": "cmd-%d" % index, "type": "command_execution",
          "command": "synthetic", "status": "in_progress"}})
    emit({"type": "item.updated", "item": {"id": "cmd-%d" % index, "type": "command_execution",
          "command": "synthetic", "status": "in_progress", "aggregated_output": "working"}})

if mode == "busy":
    index = 0
    while True:
        progress(index)
        index += 1
        time.sleep(.1)

for index in range(6):
    progress(index)
    time.sleep(.1)
emit({"type": "turn.completed",
      "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 10}})
sys.exit(0)
"""

GROK_FAKE = _PREAMBLE + """
import json, sys, threading

mode = sys.argv[1]
args = sys.argv[2:]
prompt_path = args[args.index("--prompt-file") + 1]
sid = None
for flag in ("--session-id", "--resume"):
    if flag in args:
        sid = args[args.index(flag) + 1]

def _drain_prompt():
    try:
        with open(prompt_path, "rb") as stream:
            stream.read()
    except OSError:
        pass

threading.Thread(target=_drain_prompt, daemon=True).start()

if mode == "silent":
    while True:
        time.sleep(.05)

if mode != "active_nostderr":
    _start_beat()

def progress(index):
    emit({"type": "text", "data": "progress %d " % index})
    emit({"type": "tool_call", "toolCallId": "call-%d" % index, "toolName": "read_file",
          "kind": "read", "status": "in_progress", "rawInput": {"path": "synthetic"},
          "content": [], "locations": []})

if mode == "busy":
    index = 0
    while True:
        progress(index)
        index += 1
        time.sleep(.1)

for index in range(6):
    progress(index)
    time.sleep(.1)
emit({"type": "end", "stopReason": "end_turn", "sessionId": sid, "requestId": "req-1",
      "cwd": os.getcwd(), "num_turns": 1,
      "usage": {"input_tokens": 7, "output_tokens": 3,
                "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}})
sys.exit(0)
"""

ACP_FAKE = _PREAMBLE + """
import json, sys

mode = sys.argv[1]
args = sys.argv[2:]
model = args[args.index("--model") + 1]
native = "synthetic-native"

def frame(obj):
    emit(dict(jsonrpc="2.0", **obj))

def update(kind, **data):
    frame({"method": "session/update",
           "params": {"sessionId": native, "update": dict(sessionUpdate=kind, **data)}})

def progress(index):
    update("agent_message_chunk", content={"type": "text", "text": "progress %d " % index})
    update("tool_call", toolCallId="tool-%d" % index, title="synthetic", status="pending")

if mode == "silent":
    for _line in sys.stdin:
        pass
    while True:
        time.sleep(.05)

if mode != "active_nostderr":
    _start_beat()
prompt_request = None
for line in sys.stdin:
    request = json.loads(line)
    method = request.get("method")
    if method == "initialize":
        frame({"id": request["id"], "result": {"protocolVersion": 1,
              "agentInfo": {"name": "fake", "version": "1"},
              "agentCapabilities": {"loadSession": True}}})
    elif method in ("session/new", "session/load"):
        frame({"id": request["id"], "result": {"sessionId": native, "configOptions": [
            {"id": "model", "category": "model", "currentValue": model},
            {"id": "thinking", "category": "thought_level", "currentValue": "high"}]}})
    elif method == "session/set_mode":
        frame({"id": request["id"], "result": {}})
    elif method == "session/prompt":
        prompt_request = request
        break

if mode == "busy":
    index = 0
    while True:
        progress(index)
        index += 1
        time.sleep(.1)

for index in range(6):
    progress(index)
    time.sleep(.1)
frame({"id": prompt_request["id"], "result": {"stopReason": "end_turn"}})
sys.exit(0)
"""


FAMILIES = ("claude", "codex", "grok", "acp")
_SOURCES = {"claude": CLAUDE_FAKE, "codex": CODEX_FAKE, "grok": GROK_FAKE, "acp": ACP_FAKE}


class _Lease:
    """Always-valid service lease double."""

    def __call__(self, session_id, *, lease_id, generation, principal):
        return dict(resource_id="resource", can_write=True)


class IdleTimeoutTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.fakes = Path(self.tmp.name)
        self.turns = []
        self.addCleanup(self.stop)

    def stop(self):
        # Only the exact PIDs this fixture started; never a name-based kill.
        for turn in self.turns:
            process = getattr(turn, "process", None)
            if process is not None and process.poll() is None:
                try:
                    os.kill(process.pid, signal.SIGKILL)
                except (ProcessLookupError, PermissionError):
                    pass

    def connector(self, family, mode, **timeouts):
        source = self.fakes / ("fake_" + family + ".py")
        source.write_text(_SOURCES[family], encoding="utf-8")
        command = (sys.executable, "-u", str(source), mode)
        gate = GrokLeaseGate(_Lease()) if family == "grok" else LeaseGate(_Lease())
        if family == "claude":
            return ClaudeConnector(gate, command=command, **timeouts)
        if family == "codex":
            return CodexConnector(gate, command=command, model="synthetic-model", effort="low",
                                  **timeouts)
        if family == "grok":
            return GrokConnector(gate, command=command, model="synthetic-model", **timeouts)
        return ACPConnector(gate, command=command, model="synthetic-model", **timeouts)

    def run_turn(self, family, mode, **timeouts):
        cli = self.connector(family, mode, **timeouts)
        lease = dict(lease_id="window", generation=1, principal="owner")
        session = cli.start("s-" + family + "-" + mode, self.tmp.name, **lease)
        turn = cli.send(session, "t-" + family + "-" + mode, "synthetic prompt", **lease)
        self.turns.append(turn)
        began = time.monotonic()
        state = turn.wait(20)
        elapsed = time.monotonic() - began
        events = list(turn.read(timeout=2))
        codes = [event["data"]["payload"].get("code") for event in events
                 if event["type"] == "session.turn_event" and event["data"].get("kind") == "error"]
        return turn, state, elapsed, codes

    def assert_process_gone(self, turn, timeout=5):
        pid = turn.process.pid
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(.02)
        self.fail("fixture process %d is still present" % pid)

    def test_01_active_long_task_survives_idle_timeout(self):
        for family in FAMILIES:
            with self.subTest(family=family):
                turn, state, elapsed, codes = self.run_turn(
                    family, "active", idle_timeout=.25, turn_timeout=1.5)
                self.assertEqual(state, "succeeded")
                self.assertEqual(turn.state, "succeeded")
                self.assertNotIn("receipt_timeout", codes)
                self.assertLess(elapsed, 1.5)

    def test_02_silent_child_hits_idle_timeout(self):
        for family in FAMILIES:
            with self.subTest(family=family):
                turn, state, elapsed, codes = self.run_turn(
                    family, "silent", idle_timeout=.2, turn_timeout=5.0)
                self.assertEqual(state, "unknown")
                self.assertIn("receipt_timeout", codes)
                self.assertGreaterEqual(elapsed, .15)
                self.assertLess(elapsed, 3.0)
                self.assert_process_gone(turn)

    def test_03_wall_clock_cap_reaps_busy_child(self):
        for family in FAMILIES:
            with self.subTest(family=family):
                turn, state, elapsed, codes = self.run_turn(
                    family, "busy", idle_timeout=5.0, turn_timeout=.3)
                self.assertEqual(state, "unknown")
                self.assertIn("receipt_timeout", codes)
                self.assertGreaterEqual(elapsed, .2)
                self.assertLess(elapsed, 3.0)
                self.assert_process_gone(turn)

    def test_06_stdout_only_activity_also_keeps_the_turn_alive(self):
        # No stderr heartbeat: only decoded stdout stream events reset the idle clock.
        for family in FAMILIES:
            with self.subTest(family=family):
                turn, state, elapsed, codes = self.run_turn(
                    family, "active_nostderr", idle_timeout=.25, turn_timeout=1.5)
                self.assertEqual(state, "succeeded")
                self.assertNotIn("receipt_timeout", codes)
                self.assertLess(elapsed, 1.5)

    def test_04_production_defaults(self):
        for family in FAMILIES:
            with self.subTest(family=family):
                cli = self.connector(family, "active")
                self.assertEqual(cli.turn_timeout, 3600)
                self.assertEqual(cli.idle_timeout, 900)

    def test_05_explicit_turn_timeout_keeps_legacy_single_timeout(self):
        for family in FAMILIES:
            with self.subTest(family=family):
                cli = self.connector(family, "active", turn_timeout=.5)
                self.assertEqual(cli.turn_timeout, .5)
                self.assertEqual(cli.idle_timeout, .5)
                cli.turn_timeout = 2
                self.assertEqual(cli.idle_timeout, 2)
                explicit = self.connector(family, "active", turn_timeout=3600, idle_timeout=42)
                self.assertEqual(explicit.idle_timeout, 42)
                with self.assertRaises(ValueError):
                    self.connector(family, "active", idle_timeout=0)


if __name__ == "__main__":
    unittest.main()
