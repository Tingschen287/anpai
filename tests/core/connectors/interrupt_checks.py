"""Shared interruption regressions for Codex and Grok's real-CLI event shapes."""
from dataclasses import replace
import errno
import json
import os
from pathlib import Path
import signal
import subprocess
import time
from unittest.mock import patch

from core.connectors import ConnectorError
from core.connectors._process import _process_key
from core.connectors.codex import CodexConnector


class InterruptChecks:
    def test_missing_type_after_terminal_blocks_resume(self):
        self.assert_invalid_type_after_terminal({})

    def test_non_string_type_after_terminal_blocks_resume(self):
        self.assert_invalid_type_after_terminal({"type": 7})

    def assert_invalid_type_after_terminal(self, record):
        original = self.cli._map

        def map_after_exit(turn, raw, *args):
            turn.process.wait(timeout=2)
            return original(turn, raw, *args)

        with patch.object(self.cli, "_map", side_effect=map_after_exit):
            turn = self.send(after_terminal=[record])
            events, _ = self.output(turn)
        self.assertTrue(turn.result_seen)
        self.assertEqual(turn.process.returncode, 0)
        self.assertEqual(turn.state, "unknown", self.stop_diagnostics(turn, events))
        self.assertEqual(events[-1]["data"]["payload"]["code"], "invalid_stream")
        self.assert_resume_blocked("after-invalid-type")

    def test_force_kill_with_partial_record_after_receipt_blocks_resume(self):
        turn = self.send(mode="cancel_partial")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        events, _ = self.output(turn)
        self.assertEqual(turn.process.returncode, -signal.SIGKILL)
        self.assertTrue(turn.result_seen)
        self.assertEqual(turn.state, "unknown", self.stop_diagnostics(turn, events))
        self.assert_resume_blocked("after-truncated-cancel")

    def test_force_kill_drains_and_validates_unread_records(self):
        turn = self.send(mode="cancel_unread")
        self.ready(turn)
        kill = self.cli._kill
        written = Path(self.tmp.name, "tail-written")

        def kill_with_unread_record(turn):
            Path(self.tmp.name, "write-tail").touch()
            deadline = time.monotonic() + 2
            while not written.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            return kill(turn)

        with patch.object(self.cli, "_kill", side_effect=kill_with_unread_record):
            self.cli.interrupt(self.session, **self.lease())
            events, _ = self.output(turn)
        self.assertTrue(written.exists())
        self.assertEqual(turn.process.returncode, -signal.SIGKILL)
        self.assertEqual(turn.state, "unknown", self.stop_diagnostics(turn, events))
        self.assert_resume_blocked("after-unread-record")

    def test_cancel_receipt_stays_pending_while_root_is_live(self):
        self.cli.cancel_timeout = 3
        turn = self.send(mode="cancel_hold")
        self.ready(turn)
        self.cli.interrupt(self.session, **self.lease())
        until = time.monotonic() + 2
        try:
            while time.monotonic() < until:
                event = turn.events.get(timeout=max(.01, until - time.monotonic()))
                if event["data"].get("payload", {}).get("state") == "interrupted":
                    break
            else:
                self.fail("did not receive cancellation receipt")
            with self.gate.lock:
                self.assertIsNone(turn.process.poll())
                self.assertFalse(turn.stopped or turn.drained.is_set())
                self.assertEqual(turn.state, "cancel_pending")
                with self.assertRaises(ConnectorError):
                    self.send()
        finally:
            Path(self.tmp.name, "release-receipt").touch()
            events, _ = self.output(turn)
        self.assertEqual((turn.state, turn.stop_kind), ("interrupted", "cancel_receipt"),
                         self.stop_diagnostics(turn, events))

    @staticmethod
    def stop_diagnostics(turn, events):
        return {
            'returncode': turn.process.returncode,
            'observation_error': turn.observation_error,
            'cleanup_error': turn.cleanup_error,
            'stopped': turn.stopped,
            'errors': [event['data'].get('payload') for event in events
                       if event['data'].get('kind') == 'error'],
        }

    def child_identity(self, tag):
        marker = Path(self.tmp.name, tag + '.pid')
        deadline = time.monotonic() + 4
        value = ''
        while time.monotonic() < deadline:
            try:
                value = marker.read_text().strip()
            except FileNotFoundError:
                pass
            if value.isdigit():
                break
            time.sleep(.01)
        self.assertTrue(value.isdigit(), tag)
        pid = int(value)
        identity = _process_key(self.cli._process_info(pid))

        def clean():
            try:
                if _process_key(self.cli._process_info(pid)) == identity:
                    os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        self.addCleanup(clean)
        return identity

    def alive(self, identity):
        pid = identity[0]
        try:
            current = self.cli._process_info(pid)
            entry = self.cli._process_table().get(pid)
            return _process_key(current) == identity and entry is not None and not entry[3].startswith('Z')
        except OSError:
            return False

    def assert_stopped(self, identity):
        deadline = time.monotonic() + 3
        while self.alive(identity) and time.monotonic() < deadline:
            time.sleep(.01)
        self.assertFalse(self.alive(identity))

    def assert_resume_blocked(self, session_id):
        self.assertIsNotNone(self.session.native_id)
        with self.assertRaises(ConnectorError) as denied:
            self.cli.resume(self.session, session_id, confirmed=True, **self.lease())
        self.assertEqual(denied.exception.code, 'TURN_STOP_UNCONFIRMED')

    def test_real_cli_exit_without_receipt_stops_descendants_and_allows_next_turn(self):
        turn = self.send(mode='real_command', tag='real')
        self.ready(turn)
        child = self.child_identity('real')
        self.cli.interrupt(self.session, **self.lease())
        self.output(turn)
        self.assertEqual(turn.process.returncode, 1 if isinstance(self.cli, CodexConnector) else 130)
        self.assertEqual((turn.state, self.session.state), ('interrupted', 'idle'))
        self.assertEqual(turn.stop_kind, 'execution_stopped')
        self.assertTrue(turn.stopped and turn.drained.is_set())
        self.assertIn(child[0], turn.cancel_processes)
        self.assert_stopped(child)
        native = self.session.native_id
        nxt = self.send()
        self.output(nxt)
        self.assertEqual(nxt.state, 'succeeded')
        self.assertEqual(self.session.native_id, native)
        if not isinstance(self.cli, CodexConnector):
            self.assertIn('--resume', self.calls()[-1]['args'])

    def test_natural_success_does_not_cleanup_live_descendant(self):
        with patch.object(self.cli, '_cleanup_descendants', wraps=self.cli._cleanup_descendants) as cleanup, \
             patch.object(self.cli, '_kill', wraps=self.cli._kill) as kill:
            turn = self.send(mode='natural_child', tag='natural')
            self.output(turn)
        child = self.child_identity('natural')
        self.assertEqual(turn.state, 'succeeded')
        self.assertTrue(self.alive(child))
        cleanup.assert_not_called()
        kill.assert_not_called()

    def test_root_pid_reuse_refuses_all_signals_and_keeps_running(self):
        turn = self.send(mode='real_command', tag='reuse')
        self.ready(turn)
        self.child_identity('reuse')
        anchor = turn.root_identity
        self.assertIsNotNone(anchor)
        # Scope the synthetic identity to the signal attempts. The background
        # verifier must keep seeing the real identity for this live child.
        with self.gate.lock:
            try:
                turn.root_identity = replace(anchor, started=(*anchor.started, 1))
                with patch('os.kill') as kill, patch('os.killpg') as killpg:
                    with self.assertRaises(ConnectorError):
                        self.cli.interrupt(self.session, **self.lease())
                    self.cli._kill(turn)
                    kill.assert_not_called()
                    killpg.assert_not_called()
                    self.assertEqual(turn.state, 'running')
                    self.assertIsNone(turn.cancel_at)
            finally:
                turn.root_identity = anchor
        self.cli.interrupt(self.session, **self.lease())
        events, _ = self.output(turn)
        self.assertEqual(turn.state, 'interrupted', self.stop_diagnostics(turn, events))

    def test_identity_read_error_before_signal_keeps_running(self):
        turn = self.send(mode='real_command', tag='read-before')
        self.ready(turn)
        self.child_identity('read-before')
        # Keep the injected read error out of the background sampler, which
        # must still be able to verify the child on the next interrupt.
        with (self.gate.lock,
              patch.object(self.cli, '_process_info', side_effect=OSError(errno.EIO, 'synthetic')),
              patch('os.killpg') as killpg):
            with self.assertRaises(ConnectorError):
                self.cli.interrupt(self.session, **self.lease())
            killpg.assert_not_called()
            self.assertEqual(turn.state, 'running')
            self.assertIsNone(turn.cancel_at)
        self.cli.interrupt(self.session, **self.lease())
        events, _ = self.output(turn)
        self.assertEqual(turn.state, 'interrupted', {
            'returncode': turn.process.returncode,
            'cancel_at': turn.cancel_at,
            'exited_before_cleanup': turn.exited_before_cleanup,
            'observation_error': turn.observation_error,
            'snapshot_error': turn.snapshot_error,
            'cleanup_error': turn.cleanup_error,
            'stopped': turn.stopped,
            'unverified_processes': turn.unverified_processes,
            'observed_count': len(turn.observed_descendants),
            'snapshot_count': len(turn.cancel_snapshot or {}),
            'errors': [event['data'].get('payload') for event in events
                       if event['data'].get('kind') == 'error'],
        })

    def test_identity_read_error_after_signal_drains_unknown(self):
        turn = self.send(mode='real_command', tag='read-after')
        self.ready(turn)
        child = self.child_identity('read-after')
        process_info = self.cli._process_info

        def read(pid):
            # The connector publishes cancel_at under the gate after sending
            # SIGINT. Inject the failure only after that signal was delivered.
            if turn.cancel_at is not None:
                raise OSError(errno.EIO, 'synthetic')
            return process_info(pid)

        with patch.object(self.cli, '_process_info', side_effect=read):
            self.cli.interrupt(self.session, **self.lease())
            self.output(turn)
        self.assertEqual((turn.state, self.session.state), ('unknown', 'unknown'))
        self.assertTrue(turn.drained.is_set())
        self.assertFalse(turn.stopped)
        self.assertTrue(self.alive(child))
        with self.assertRaises(ConnectorError):
            self.send()

    def test_crashed_cli_with_live_group_child_blocks_explicit_resume(self):
        turn = self.send(mode='crash_child', tag='crash-child')
        child = self.child_identity('crash-child')
        self.output(turn)
        self.assertEqual(turn.process.returncode, 42)
        self.assertEqual((turn.state, self.session.state), ('unknown', 'unknown'))
        self.assertTrue(self.alive(child))
        self.assertFalse(turn.stopped)
        with self.assertRaises(ConnectorError) as denied:
            self.cli.resume(self.session, 'after-crash', confirmed=True, **self.lease())
        self.assertEqual(denied.exception.code, 'TURN_STOP_UNCONFIRMED')

    def test_crashed_cli_with_unsampled_same_session_orphan_blocks_resume(self):
        with patch.object(self.cli, '_sample_descendants', return_value=True):
            turn = self.send(mode='crash_detached_group', tag='crash-detached-group')
            child = self.child_identity('crash-detached-group')
            self.output(turn)
        identity = self.cli._process_info(child[0])
        self.assertEqual(identity.session, turn.process.pid)
        self.assertNotEqual(identity.group, turn.process.pid)
        self.assertEqual(turn.observed_descendants, {})
        self.assertEqual(turn.process.returncode, 42)
        self.assertEqual(turn.state, 'unknown')
        self.assertFalse(turn.stopped, turn.cleanup_error)
        with self.assertRaises(ConnectorError) as denied:
            self.cli.resume(self.session, 'after-crash', confirmed=True, **self.lease())
        self.assertEqual(denied.exception.code, 'TURN_STOP_UNCONFIRMED')

    def test_clean_terminal_with_live_group_child_blocks_resume(self):
        turn = self.send(mode='clean_terminal_with_child', tag='clean-terminal')
        child = self.child_identity('clean-terminal')
        self.output(turn)
        self.assertTrue(self.alive(child))
        self.assertEqual(turn.process.returncode, 0)
        self.assertTrue(turn.result_seen)
        self.assertEqual(turn.state, 'unknown')
        self.assertFalse(turn.stopped, turn.cleanup_error)
        self.assert_resume_blocked('after-clean-terminal')

    def test_malformed_record_after_terminal_with_live_group_child_blocks_resume(self):
        original = self.cli._map

        def map_after_exit(turn, raw, *args):
            turn.process.wait(timeout=2)
            return original(turn, raw, *args)

        with patch.object(self.cli, '_map', side_effect=map_after_exit):
            turn = self.send(mode='malformed_after_terminal', tag='malformed-after-terminal')
            child = self.child_identity('malformed-after-terminal')
            events, _ = self.output(turn)
        self.assertEqual(self.cli._process_info(child[0]).group, turn.process.pid)
        self.assertEqual(turn.process.returncode, 0)
        self.assertTrue(turn.result_seen)
        self.assertEqual(turn.state, 'unknown')
        self.assertEqual(events[-1]['data']['payload']['code'], 'invalid_stream')
        self.assertFalse(turn.stopped, self.stop_diagnostics(turn, events))
        with self.assertRaises(ConnectorError) as denied:
            self.cli.resume(self.session, 'after-malformed', confirmed=True, **self.lease())
        self.assertEqual(denied.exception.code, 'TURN_STOP_UNCONFIRMED')

    def test_cleanup_exception_drains_unknown_and_blocks_next_write(self):
        turn = self.send(mode='real_command', tag='exception')
        self.ready(turn)
        self.child_identity('exception')
        with patch.object(self.cli, '_cleanup_descendants', side_effect=RuntimeError('synthetic')):
            self.cli.interrupt(self.session, **self.lease())
            self.output(turn)
        self.assertEqual((turn.state, self.session.state), ('unknown', 'unknown'))
        self.assertTrue(turn.drained.is_set())
        self.assertFalse(turn.stopped)
        with self.assertRaises(ConnectorError):
            self.send()

    def test_terminal_exception_blocks_write_if_unknown_event_also_raises(self):
        with patch.object(self.cli, '_settle_lifecycle', side_effect=RuntimeError('synthetic')), \
             patch.object(self.cli, '_unknown', side_effect=RuntimeError('synthetic')), \
             patch('threading.excepthook'):
            turn = self.send()
            self.output(turn)
        self.assertEqual((turn.state, self.session.state), ('unknown', 'unknown'))
        self.assertTrue(turn.drained.is_set())
        self.assertFalse(turn.stopped)
        with self.assertRaises(ConnectorError):
            self.send()

    def test_interrupt_does_not_touch_other_turns_bots_or_unrelated_process(self):
        # Distinct resources share the same service gate, just as separate bots do.
        def status(sid, **_):
            return dict(resource_id=sid, can_write=True)
        gate = type(self.gate)(status)
        clients, turns, children = [], [], []
        outside = subprocess.Popen(['/bin/sleep', '60'], start_new_session=True,
                                   stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                   stderr=subprocess.DEVNULL)
        self.addCleanup(lambda: (outside.terminate(), outside.wait(timeout=3)) if outside.poll() is None else None)

        process_table = self.cli._process_table

        def fixture_process_table():
            table = process_table()
            if table is not None:
                # Use kernel observations for the entire synthetic inventory.
                # Host processes that come and go do not belong to this case.
                fixture_pids = {outside.pid, *(turn.process.pid for turn in turns),
                                *(child[0] for child in children)}
                for pid in table.keys() - fixture_pids:
                    del table[pid]
            return table

        self.enterContext(patch.object(type(self.cli), '_process_table',
                                       staticmethod(fixture_process_table)))
        def stop(cli, turn):
            if not turn.drained.is_set():
                cli._kill(turn)
                turn.wait(8)

        tags = ('target', 'other-turn', 'other-bot')
        for tag in tags:
            # The earlier turns must stay live while the other fake CLIs start.
            # Use the normal connector lifetime and bound each test wait below.
            kwargs = dict(command=self.cli.command, model=self.cli.model, cancel_timeout=1)
            if isinstance(self.cli, CodexConnector):
                kwargs['effort'] = 'low'
            cli = type(self.cli)(gate, **kwargs)
            session = cli.start(tag, self.tmp.name, **self.lease())
            if isinstance(cli, CodexConnector):
                session.env['ANPAI_CODEX_FAKE'] = '1'
            turn = cli.send(session, tag, json.dumps(dict(mode='real_command', tag=tag, native=tag)), **self.lease())
            clients.append((cli, session))
            turns.append(turn)
            self.addCleanup(stop, cli, turn)
        for tag, turn in zip(tags, turns):
            self.ready(turn)
            children.append(self.child_identity(tag))

        with (patch('os.kill', wraps=os.kill) as kill,
              patch('os.killpg', wraps=os.killpg) as killpg):
            clients[0][0].interrupt(clients[0][1], **self.lease())
            turns[0].wait(8)
        self.assertLessEqual({call.args[0] for call in kill.call_args_list if call.args[1]}, {children[0][0]})
        self.assertLessEqual({call.args[0] for call in killpg.call_args_list if call.args[1]}, {turns[0].process.pid})
        self.assertEqual(turns[0].state, 'interrupted',
                         self.stop_diagnostics(turns[0], turns[0].read(timeout=1)))
        self.assert_stopped(children[0])
        self.assertIsNone(outside.poll())
        for turn, child in zip(turns[1:], children[1:]):
            self.assertEqual(turn.state, 'running')
            self.assertTrue(self.alive(child))
        for (cli, session), turn, child in zip(clients[1:], turns[1:], children[1:]):
            cli.interrupt(session, **self.lease())
            turn.wait(8)
            self.assertEqual(turn.state, 'interrupted', self.stop_diagnostics(turn, turn.read(timeout=1)))
            self.assert_stopped(child)
