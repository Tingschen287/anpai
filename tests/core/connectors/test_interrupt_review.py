"""Regressions for the shared interrupt lifecycle, including Claude parity."""
import os
import errno
from pathlib import Path
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from core.connectors.claude import ClaudeConnector, ConnectorError, LeaseGate
from core.connectors.codex import CodexConnector
from core.connectors.grok import GrokConnector, GrokLeaseGate


FAKE = r'''import os, signal, sys, time
from pathlib import Path
family = sys.argv[1]
signal.signal(signal.SIGINT, lambda *_: sys.exit(130 if family == "grok" else 1))
if family == "grok":
    args = sys.argv[2:]
    with open(args[args.index("--prompt-file") + 1], "rb") as stream:
        stream.read()
else:
    sys.stdin.buffer.read()
Path("ready").touch()
while True:
    time.sleep(.02)
'''

DELIVERY_FAKE = r'''import json, os, signal, sys
from pathlib import Path
family, args = sys.argv[1], sys.argv[2:]
signal.signal(signal.SIGINT, lambda *_: sys.exit(130 if family == "grok" else 1))
def emit(event):
    os.write(1, (json.dumps(event) + "\n").encode())
if family == "grok":
    sid = args[args.index("--resume") + 1] if "--resume" in args else args[args.index("--session-id") + 1]
    stream = open(args[args.index("--prompt-file") + 1], "rb")
    emit(dict(type="text", data="ready"))
else:
    stream = sys.stdin.buffer
    emit(dict(type="thread.started", thread_id="synthetic-native"))
Path("delivery-ready").touch()
stream.read()
if family == "grok":
    emit(dict(type="end", sessionId=sid, stopReason="end_turn"))
else:
    emit(dict(type="turn.completed"))
'''


class SharedExceptionParityTests(unittest.TestCase):
    lease = dict(lease_id="window", generation=1, principal="owner")

    def setUp(self):
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("CI", None)

    def families(self):
        if os.environ.get("ANPAI_ONLY_BASELINE_CLAUDE") == "1":
            return (("claude", ClaudeConnector, LeaseGate),)
        return (("claude", ClaudeConnector, LeaseGate),
                ("codex", CodexConnector, LeaseGate),
                ("grok", GrokConnector, GrokLeaseGate))

    def start_turn(self, family, cls, gate_cls):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        fake = Path(tmp.name, "fake_cli.py")
        fake.write_text(FAKE)
        gate = gate_cls(lambda *_args, **_kwargs: dict(resource_id="r", can_write=True))
        kwargs = dict(command=(sys.executable, str(fake), family), model="test-model",
                      turn_timeout=8, cancel_timeout=2)
        if family == "codex":
            kwargs["effort"] = "low"
        cli = cls(gate, **kwargs)
        session = cli.start("s", tmp.name, **self.lease)
        turn = cli.send(session, "t", "synthetic input", **self.lease)
        self.addCleanup(self.stop_turn, cli, turn)
        deadline = time.monotonic() + 4
        while not Path(tmp.name, "ready").exists() and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertTrue(Path(tmp.name, "ready").exists(), family)
        return cli, session, turn

    @staticmethod
    def stop_turn(cli, turn):
        if not turn.drained.is_set():
            cli._kill(turn)
            turn.wait(5)

    def test_snapshot_runtime_error_propagates_before_signal(self):
        for family, cls, gate_cls in self.families():
            with self.subTest(family=family):
                cli, session, turn = self.start_turn(family, cls, gate_cls)
                with patch.object(cli, "_descendant_groups", side_effect=RuntimeError("snapshot")), \
                     patch.object(cli.gate, "signal") as send_signal:
                    with self.assertRaisesRegex(RuntimeError, "snapshot"):
                        cli.interrupt(session, **self.lease)
                    send_signal.assert_not_called()
                    self.assertEqual((turn.state, session.state), ("running", "busy"))
                    self.assertIsNone(turn.cancel_at)
                cli.interrupt(session, **self.lease)
                turn.wait(5)

    def test_unknown_raising_preserves_claude_state_and_blocks_codex_grok(self):
        for family, cls, gate_cls in self.families():
            with self.subTest(family=family):
                cli, session, turn = self.start_turn(family, cls, gate_cls)
                with patch.object(cli, "_cleanup_descendants", side_effect=RuntimeError("cleanup")), \
                     patch.object(cli, "_unknown", side_effect=RuntimeError("unknown")), \
                     patch("threading.excepthook"):
                    cli.interrupt(session, **self.lease)
                    self.assertEqual(turn.wait(5), "cancel_pending" if family == "claude" else "unknown")
                    self.assertEqual(session.state, "busy" if family == "claude" else "unknown")
                    self.assertTrue(turn.drained.is_set())
                    self.assertFalse(turn.stopped)
                    with self.assertRaises(ConnectorError):
                        cli.send(session, "next", "synthetic", **self.lease)

    def test_claude_unreadable_foreign_direct_child_refuses_to_signal(self):
        cli, session, turn = self.start_turn("claude", ClaudeConnector, LeaseGate)
        root = turn.root_identity
        child_pid = root.pid + 1
        table = {root.pid: (root.parent, root.group, root.uid, "S"),
                 child_pid: (root.pid, root.group, root.uid + 1, "S")}

        def inspect(pid):
            if pid == root.pid:
                return root
            raise PermissionError(errno.EPERM, "synthetic foreign child")

        service_sid = os.getsid(0)
        with patch.object(cli, "_process_table", return_value=table), \
             patch.object(cli, "_process_info", side_effect=inspect), \
             patch("os.getsid", side_effect=lambda pid: root.session if pid else service_sid), \
             patch.object(cli.gate, "signal") as send_signal:
            with self.assertRaises(ConnectorError) as denied:
                cli.interrupt(session, **self.lease)
            self.assertEqual(denied.exception.code, "SIGNAL_FAILED")
            send_signal.assert_not_called()
            self.assertEqual((turn.state, session.state), ("running", "busy"))
        cli.interrupt(session, **self.lease)
        turn.wait(5)


class PrivateSessionIdentityTests(unittest.TestCase):
    def test_linux_snapshot_captures_session_ids(self):
        from core.connectors import _process

        output = ("720001 100 720001 501 S 720001\n"
                  "720002 1 720002 502 S 720001\n"
                  "730001 1 730001 503 S 730001\n"
                  "730002 100 100 501 R 100\n")
        process = unittest.mock.MagicMock(pid=730002, returncode=0)
        process.__enter__.return_value = process
        process.communicate.return_value = (output, None)
        with patch.object(_process.sys, "platform", "linux"), \
             patch.object(_process, "Popen", return_value=process):
            table = CodexConnector._process_table()
        self.assertEqual(table.sessions, {720001: 720001, 720002: 720001, 730001: 730001})
        self.assertEqual(CodexConnector._session_processes({720001}, table), {720001, 720002})

    def test_session_snapshot_ignores_unrelated_unreadable_identity(self):
        class Snapshot(dict):
            sessions = {720001: 720001, 720002: 720001, 730001: 730001}

        table = Snapshot({720001: (100, 720001, 501, "S"),
                          720002: (1, 720002, 502, "S"),
                          730001: (1, 730001, 503, "S")})
        for cls, gate_cls in ((CodexConnector, LeaseGate), (GrokConnector, GrokLeaseGate)):
            gate = gate_cls(lambda *_args, **_kwargs: dict(resource_id="r", can_write=True))
            options = dict(model="test-model")
            if cls is CodexConnector:
                options["effort"] = "low"
            cli = cls(gate, **options)
            with self.subTest(family=cls.__name__), \
                 patch("os.getsid", side_effect=PermissionError(errno.EPERM, "synthetic")):
                self.assertEqual(cli._session_processes({720001}, table), {720001, 720002})

    def test_unrelated_unreadable_process_does_not_block_interrupt_or_settlement(self):
        from core.connectors._process import _Process
        from core.connectors.claude import Session, Turn

        class Snapshot(dict):
            sessions = {720001: 720001, 730001: 730001}

        root = _Process(720001, 100, 720001, 720001, 501, (100,))
        table = Snapshot({root.pid: (root.parent, root.group, root.uid, "S"),
                          730001: (1, 730001, 502, "S")})
        for cls, gate_cls in ((CodexConnector, LeaseGate), (GrokConnector, GrokLeaseGate)):
            gate = gate_cls(lambda *_args, **_kwargs: dict(resource_id="r", can_write=True))
            opts = dict(model="test-model")
            if cls is CodexConnector:
                opts["effort"] = "low"
            cli = cls(gate, **opts)
            turn = Turn("t", Session("s", "/private/tmp", "r", state="busy"))
            turn.root_identity = root
            turn.process = unittest.mock.Mock(pid=root.pid, returncode=130)
            with self.subTest(family=cls.__name__), \
                 patch.object(cli, "_sample_descendants", return_value=(table, {root.pid: root})), \
                 patch("os.getsid", side_effect=PermissionError(errno.EPERM, "unrelated")):
                self.assertIsNotNone(cli._descendant_groups(turn))
                turn.cancel_at = 1
                remaining = Snapshot({730001: table[730001]})
                remaining.sessions = {730001: 730001}
                with patch.object(cli, "_process_table", return_value=remaining), \
                     patch.object(cli, "_process_info", side_effect=ProcessLookupError(errno.ESRCH, "exited")):
                    self.assertEqual(cli._inspect_stop(turn), (set(), None))

    def test_natural_crash_requires_observed_detached_child_to_stop(self):
        from core.connectors._process import _Process, _process_key
        from core.connectors.claude import Session, Turn

        cli = CodexConnector(LeaseGate(lambda *_args, **_kwargs:
            dict(resource_id="r", can_write=True)), model="test-model", effort="low")
        turn = Turn("t", Session("s", "/private/tmp", "r"))
        turn.process = unittest.mock.Mock(pid=720001, returncode=42)
        turn.root_identity = _Process(720001, 100, 720001, 720001, 501, (100,))
        child = _Process(720002, 1, 720002, 720002, 501, (101,))
        turn.observed_descendants[_process_key(child)] = child
        table = {child.pid: (child.parent, child.group, child.uid, "S")}
        with patch.object(cli, "_process_table", return_value=table), \
             patch("os.getsid", return_value=child.session), \
             patch.object(cli, "_process_info", return_value=child):
            self.assertEqual(cli._inspect_stop(turn), ({_process_key(child)}, None))

    def test_unobserved_live_process_in_original_session_or_group_blocks_stop(self):
        from core.connectors._process import _Process
        from core.connectors.claude import Session, Turn

        cli = CodexConnector(LeaseGate(lambda *_a, **_k: {}), model="test-model", effort="low")
        turn = Turn("t", Session("s", "/private/tmp", "r"))
        turn.process = unittest.mock.Mock(pid=720001, returncode=0)
        turn.root_identity = _Process(720001, 100, 720001, 720001, 501, (100,))
        for group, sid in ((720001, 720002), (720002, 720001)):
            with self.subTest(group=group, sid=sid), \
                 patch.object(cli, "_process_table", return_value={720002: (1, group, 501, "S")}), \
                 patch("os.getsid", return_value=sid):
                self.assertEqual(cli._inspect_stop(turn), (set(), "background_live_process"))

    def test_child_seen_during_cleanup_blocks_stop_even_in_new_session(self):
        from core.connectors._process import _Process, _process_key
        from core.connectors.claude import Session, Turn

        cli = CodexConnector(LeaseGate(lambda *_a, **_k: {}), model="test-model", effort="low")
        turn = Turn("t", Session("s", "/private/tmp", "r"), cancel_at=1)
        turn.process = unittest.mock.Mock(pid=720001, returncode=0)
        root = _Process(720001, 100, 720001, 720001, 501, (100,))
        parent = _Process(720002, 1, 720002, 720002, 501, (101,))
        late = _Process(720003, parent.pid, 720003, 720003, 501, (102,))
        turn.root_identity = root
        turn.cancel_snapshot = {_process_key(info): info for info in (root, parent)}
        table = {info.pid: (info.parent, info.group, info.uid, "S") for info in (parent, late)}
        with patch.object(cli, "_process_table", return_value=table), \
             patch("os.getsid", side_effect=lambda pid: pid), \
             patch.object(cli, "_process_info", return_value=parent) as identity:
            self.assertEqual(cli._inspect_stop(turn), ({_process_key(parent)}, "background_live_process"))
        identity.assert_called_once_with(parent.pid)

    def test_other_uid_unreadable_child_does_not_disappear_from_snapshot(self):
        from core.connectors._process import ProcessLifecycle, _Process
        from core.connectors.claude import Session, Turn

        root = _Process(720001, 100, 720001, 720001, 501, (100,))
        child = _Process(720002, root.pid, 720002, root.session, 502, (101,))
        table = {root.pid: (root.parent, root.group, root.uid, "S"),
                 child.pid: (child.parent, child.group, child.uid, "S")}
        turn = Turn("t", Session("s", "/private/tmp", "r", state="busy"))
        turn.root_identity = root
        turn.process = unittest.mock.Mock(pid=root.pid)
        lifecycle = ProcessLifecycle()

        def inspect(pid):
            if pid == root.pid:
                return root
            raise PermissionError()

        with patch.object(lifecycle, "_process_table", return_value=table), \
             patch.object(lifecycle, "_verify_root"), \
             patch.object(lifecycle, "_process_info", side_effect=inspect), \
             patch("os.getsid", return_value=root.session):
            self.assertIsNotNone(lifecycle._descendant_groups(turn))
        self.assertNotIn(child.pid, turn.cancel_processes or ())
        self.assertNotIn(child.pid, {key[0] for key in turn.cancel_snapshot})
        self.assertEqual(turn.observation_error, "background_permission_denied")

    def test_other_uid_unreadable_at_snapshot_blocks_codex_and_grok(self):
        from core.connectors._process import _Process
        from core.connectors.claude import Session, Turn

        root = _Process(720001, 100, 720001, 720001, 501, (100,))
        orphan = _Process(720002, 1, 720002, 720001, 502, (101,))
        table = {root.pid: (root.parent, root.group, root.uid, "S"),
                 orphan.pid: (orphan.parent, orphan.group, orphan.uid, "S")}
        for family, cls, gate_cls in (("codex", CodexConnector, LeaseGate),
                                      ("grok", GrokConnector, GrokLeaseGate)):
            with self.subTest(family=family), tempfile.TemporaryDirectory() as tmp:
                gate = gate_cls(lambda *_args, **_kwargs: dict(resource_id="r", can_write=True))
                options = dict(model="test-model")
                if family == "codex":
                    options["effort"] = "low"
                cli = cls(gate, **options)
                session = Session("s", tmp, "r", state="busy")
                turn = Turn("t", session, state="cancel_pending")
                turn.root_identity = root
                turn.process = unittest.mock.Mock(pid=root.pid, returncode=130)
                session.turn = turn
                gate.turns["r"] = turn
                with patch.object(cli, "_process_table", return_value=table), \
                     patch.object(cli, "_verify_root"), \
                     patch.object(cli, "_process_info", side_effect=PermissionError()), \
                     patch("os.getsid", return_value=root.session):
                    self.assertIsNotNone(cli._descendant_groups(turn))
                self.assertNotIn(orphan.pid, {key[0] for key in turn.cancel_snapshot})
                self.assertEqual(turn.observation_error, "background_permission_denied")
                turn.cancel_at, turn.exited_before_cleanup = 1, True
                cli._settle_lifecycle(turn, None)
                self.assertEqual((turn.state, session.state), ("unknown", "unknown"))
                with self.assertRaises(ConnectorError):
                    cli.send(session, "next", "synthetic", lease_id="w", generation=1,
                             principal="owner")

    def test_other_uid_orphan_is_included_and_permission_denial_is_unknown(self):
        from core.connectors._process import ProcessLifecycle, _Process, _process_key
        from core.connectors.claude import Session, Turn

        lifecycle = ProcessLifecycle()
        session = Session("s", "/private/tmp", "r", state="busy")
        turn = Turn("t", session)
        root = _Process(720001, 100, 720001, 720001, 501, (100,))
        orphan = _Process(720002, 1, 720002, 720001, 502, (101,))
        turn.root_identity = root
        turn.process = unittest.mock.Mock(pid=root.pid, returncode=130)
        table = {root.pid: (root.parent, root.group, root.uid, "S"),
                 orphan.pid: (orphan.parent, orphan.group, orphan.uid, "S")}
        with patch.object(lifecycle, "_process_table", return_value=table), \
             patch.object(lifecycle, "_verify_root"), \
             patch.object(lifecycle, "_process_info", return_value=orphan), \
             patch("os.getsid", return_value=root.session):
            self.assertIsNotNone(lifecycle._descendant_groups(turn))
        self.assertIn(_process_key(orphan), turn.cancel_snapshot)

        def inspect(pid):
            if pid == root.pid:
                raise ProcessLookupError(errno.ESRCH, "exited")
            raise PermissionError()

        turn.cancel_at = 1
        with patch.object(lifecycle, "_process_table", return_value={orphan.pid: table[orphan.pid]}), \
             patch.object(lifecycle, "_process_info", side_effect=inspect), \
             patch("os.getsid", return_value=root.session):
            _alive, issue = lifecycle._inspect_stop(turn)
        self.assertEqual(issue, "background_permission_denied")

    def test_session_id_unreadable_is_not_treated_as_stopped(self):
        table = {720002: (1, 720002, 502, "S")}
        with patch("os.getsid", side_effect=PermissionError()):
            self.assertIsNone(CodexConnector._session_processes({720001}, table))

    def test_stop_rechecks_full_snapshot_when_detached_parent_exits(self):
        from core.connectors._process import ProcessLifecycle, _Process
        from core.connectors.claude import Session, Turn

        lifecycle = ProcessLifecycle()
        root = _Process(720001, 100, 720001, 720001, 501, (100,))
        turn = Turn("t", Session("s", "/private/tmp", "r"), root_identity=root,
                    process=unittest.mock.Mock(pid=root.pid, returncode=0))
        old_table = {720002: (1, 720002, 501, "S")}
        new_table = {720003: (1, 720002, 501, "S")}
        for parent_still_exiting in (True, False):
            with self.subTest(parent_still_exiting=parent_still_exiting), \
                 patch.object(lifecycle, "_process_table", side_effect=[old_table, new_table]), \
                 patch.object(lifecycle, "_pid_absent", return_value=not parent_still_exiting), \
                 patch("os.getsid", side_effect=[ProcessLookupError(), root.session]):
                self.assertEqual(lifecycle._inspect_stop(turn), (set(), "background_live_process"))

    def test_refreshed_snapshot_tolerates_exits_in_a_group_older_than_the_cli(self):
        from core.connectors._process import ProcessLifecycle, _Process

        lifecycle = ProcessLifecycle()
        root = _Process(720001, 100, 720001, 720001, 501, (100,))
        member = _Process(420002, 1, 420001, 420001, 501, (50,))
        old = {420010: (member.pid, member.group, 501, "R")}
        fresh = {member.pid: (1, member.group, 501, "S"), 420011: (member.pid, member.group, 501, "R")}
        with patch.object(lifecycle, "_process_table", return_value=fresh), \
             patch.object(lifecycle, "_process_info", return_value=member), \
             patch("os.getsid", side_effect=[ProcessLookupError(), member.session, ProcessLookupError()]):
            self.assertEqual(lifecycle._session_snapshot({root.session}, old, root), (fresh, set()))

    def test_session_lookup_rechecks_a_process_that_is_exiting(self):
        from core.connectors._process import ProcessLifecycle

        lifecycle = ProcessLifecycle()
        table = {720002: (1, 720002, 501, "R")}
        exiting = {720002: (1, 720002, 501, "?E")}
        for gone, expected in ((True, ({}, set())), (False, (exiting, None))):
            with self.subTest(gone=gone), patch("os.getsid", side_effect=ProcessLookupError()), \
                 patch.object(lifecycle, "_process_table", return_value={} if gone else exiting):
                self.assertEqual(lifecycle._session_snapshot({720001}, table), expected)

    def test_claude_keeps_main_session_filter(self):
        uid = os.getuid()
        table = {720001: (1, 720001, uid, "S"),
                 730001: (1, 730001, uid + 1, "S")}
        with patch("os.getsid", return_value=720001) as getsid:
            self.assertEqual(ClaudeConnector._session_processes({720001}, table), {720001})
        getsid.assert_called_once_with(720001)


class DeliveryRaceTests(unittest.TestCase):
    lease = dict(lease_id="window", generation=1, principal="owner")

    def test_partial_fifo_with_live_reader_cannot_settle_success(self):
        from core.connectors.claude import Session, Turn

        with tempfile.TemporaryDirectory() as tmp:
            cli = GrokConnector(GrokLeaseGate(lambda *_args, **_kwargs:
                dict(resource_id="r", can_write=True)), model="test-model")
            session = Session("s", tmp, "r", state="idle")
            turn = Turn("t", session, state="succeeded", stopped=True)
            turn.process = unittest.mock.Mock(returncode=0)
            # Use the production pipe: Darwin does not report the same poll
            # events on a named FIFO when its last reader closes.
            prompt = cli._write_prompt("incomplete input")
            reader, prompt.read_fd = prompt.read_fd, None
            try:
                os.set_blocking(reader, False)
                prompt.sent = os.write(prompt.fd, b"incom")
                cli._discard_after_exit(turn, prompt)
                self.assertEqual((turn.state, session.state, turn.stopped),
                                 ("unknown", "unknown", False))
                self.assertEqual(os.read(reader, 5), b"incom")
                with self.assertRaises(BlockingIOError):
                    os.read(reader, 1)
                os.close(reader)
                reader = None
                with cli.gate.lock:
                    cli._retire_pending_prompts()
                self.assertEqual(cli._pending_prompts, [])
            finally:
                if reader is not None:
                    os.close(reader)
                with cli.gate.lock:
                    cli._discard(prompt)

    def test_interrupt_during_second_write_drains_and_allows_next_turn(self):
        for family, cls, gate_cls in (("codex", CodexConnector, LeaseGate),
                                      ("grok", GrokConnector, GrokLeaseGate)):
            with self.subTest(family=family), tempfile.TemporaryDirectory() as tmp:
                fake = Path(tmp, "delivery.py")
                fake.write_text(DELIVERY_FAKE)
                gate = gate_cls(lambda *_args, **_kwargs: dict(resource_id="r", can_write=True))
                kwargs = dict(command=(sys.executable, str(fake), family), model="test-model",
                              turn_timeout=8, cancel_timeout=3)
                if family == "codex":
                    kwargs["effort"] = "low"
                cli = cls(gate, **kwargs)
                session = cli.start("s", tmp, **self.lease)
                blocked, release = threading.Event(), threading.Event()
                writes = []
                original = gate.write

                def paused_write(turn, fd, data, **options):
                    writes.append(len(data))
                    if len(writes) == 1:
                        return original(turn, fd, data[:5], **options)
                    if len(writes) == 2:
                        blocked.set()
                        if not release.wait(5):
                            raise RuntimeError("test did not release write")
                    return original(turn, fd, data, **options)

                try:
                    with patch.object(gate, "write", side_effect=paused_write), \
                         patch.object(cli, "_inspect_stop", return_value=(set(), None)), \
                         patch.object(cli, "_cleanup_descendants", return_value=None):
                        turn = cli.send(session, "first", "x" * 1000, **self.lease)
                        self.assertTrue(blocked.wait(4))
                        deadline = time.monotonic() + 4
                        while not Path(tmp, "delivery-ready").exists() and time.monotonic() < deadline:
                            time.sleep(.01)
                        self.assertTrue(Path(tmp, "delivery-ready").exists())
                        cli.interrupt(session, **self.lease)
                        deadline = time.monotonic() + 4
                        while cli._poll(turn) is None and time.monotonic() < deadline:
                            time.sleep(.01)
                        self.assertIsNotNone(turn.process.returncode)
                        release.set()
                        self.assertEqual(turn.wait(5), "interrupted")
                        self.assertTrue(turn.stopped)
                        self.assertEqual(len(writes), 2)
                    next_turn = cli.send(session, "second", "next", **self.lease)
                    self.assertEqual(next_turn.wait(8), "succeeded")
                finally:
                    release.set()
                    if session.turn and not session.turn.drained.is_set():
                        cli._kill(session.turn)
                        session.turn.wait(5)

    def test_partial_fifo_stays_open_for_live_reader_after_root_exit(self):
        from core.connectors.claude import Session, Turn
        from core.connectors.grok import _Prompt

        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp, "input"))
            os.mkfifo(path, 0o600)
            reader_fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
            writer_fd = os.open(path, os.O_WRONLY | os.O_NONBLOCK)
            marker = str(Path(tmp, "delivered"))
            code = ("import os,sys,time\n"
                    "fd=int(sys.argv[1]); data=b''\n"
                    "while True:\n"
                    " try: part=os.read(fd, 4096)\n"
                    " except BlockingIOError: time.sleep(.01); continue\n"
                    " if not part: open(sys.argv[2], 'wb').write(data); break\n"
                    " data+=part\n")
            reader = subprocess.Popen([sys.executable, "-c", code, str(reader_fd), marker],
                                      pass_fds=(reader_fd,), stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL)
            os.close(reader_fd)
            gate = GrokLeaseGate(lambda *_args, **_kwargs: dict(resource_id="r", can_write=True))
            cli = GrokConnector(gate, model="test-model")
            session = Session("s", tmp, "r", state="unknown")
            turn = Turn("t", session, state="unknown", cancel_at=1, stopped=False)
            turn.process = unittest.mock.Mock(returncode=130)
            turn.process.poll.return_value = 130
            prompt = _Prompt(path, b"incomplete input", None, fd=writer_fd, sent=5)
            try:
                os.write(writer_fd, b"incom")
                cli._discard_after_exit(turn, prompt)
                time.sleep(.2)
                self.assertIsNone(reader.poll())
                self.assertFalse(Path(marker).exists())
                self.assertEqual(len(cli._pending_prompts), 1)
                reader.terminate()
                reader.wait(timeout=3)
                with gate.lock, patch.object(cli, "_inspect_stop", return_value=(set(), None)):
                    cli._retire_pending_prompts()
                self.assertEqual(cli._pending_prompts, [])
                with self.assertRaises(OSError):
                    os.fstat(writer_fd)
                self.assertFalse(Path(marker).exists())
            finally:
                if reader.poll() is None:
                    reader.kill()
                    reader.wait(timeout=3)
                try:
                    os.close(writer_fd)
                except OSError:
                    pass


if __name__ == "__main__":
    unittest.main()
