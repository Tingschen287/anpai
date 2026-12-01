"""Backend.close() stops every thread that reports through the ledger before the ledger may close.

The real adapter, pump, dispatch and ledger are used; only the CLI boundary is synthetic.
No test sleeps: each interleaving is forced by an event or by holding the ledger lock.
"""
import itertools
import json
import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from core.backend import Backend, decisions, ledger
from core.backend.events import rows
from core.backend.sessions import Turn, dispatch
from core.connectors.claude import ConnectorError, Session as CLISession, Turn as CLITurn
from core.connectors.codex import CodexConnector
from core.connectors.wiring import NativeCLI
from core.connectors.service import ClaudeCode
from test_tasks import TaskFixture


class LedgerSpy:
    """Forwards to the sqlite connection and records every attribute read after close()."""

    def __init__(self, connection):
        self.connection, self.closed, self.after_close = connection, False, []

    def close(self):
        self.closed = True
        self.connection.close()

    def __getattr__(self, name):
        if self.closed:
            self.after_close.append(name)
        return getattr(self.connection, name)


class QuietTestCase(unittest.TestCase):
    def watch_threads(self):
        """Uncaught exceptions of any thread, including the daemon threads under test."""
        self.thread_failures = []
        original = threading.excepthook
        threading.excepthook = lambda args: self.thread_failures.append(args.exc_type)
        self.addCleanup(setattr, threading, 'excepthook', original)

    def assert_ledger_quiet(self):
        """Nothing reaches the ledger once it is closed: no live reporter, no access, no exception."""
        self.assertEqual([thread for thread, _ in self.backend._ledger_threads if thread.is_alive()], [])
        self.store.close()
        self.assertEqual(self.spy.after_close, [])
        self.assertEqual(self.thread_failures, [])


class PumpCloseTests(QuietTestCase):
    def setUp(self):
        self.watch_threads()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / 'workspace' / 'fixture').mkdir(parents=True)
        self.store = ledger(root / 'data')
        self.addCleanup(self.store.close)
        self.store._conn = self.spy = LedgerSpy(self.store._conn)
        self.store.create_bot('fixture-bot', 'fixture', {'trust': 'owner'})
        session = self.store.create_session('fixture-session', 'fixture-bot', 'claude-code', 'human', 'fixture')
        self.store.register_input_resource('fixture-resource', 'claude-code', None)
        self.store.link_session_resource(session['id'], 'fixture-resource')
        self.store.create_turn('fixture-turn', session['id'])
        self.driver = ClaudeCode(self.store, root / 'workspace')
        self.backend = Backend(self.store, root / 'data', {'claude-code': self.driver}, decision_ttl=60)
        self.addCleanup(self.backend.close)
        self.cli_session = self.driver.sessions[session['id']] = SimpleNamespace(
            id=session['id'], external=False, env={}, workdir=str(root / 'workspace' / 'fixture'),
            resource_id='fixture-resource', restricted=False)
        self.turn = Turn(self.backend, session, 'fixture-turn', ('fixture-lease', 1), principal='fixture')

    def handle(self):
        """The connector's real event handle; nothing was ever put on its queue."""
        return CLITurn(id='fixture-turn', session=self.cli_session)

    def send(self, handle):
        """Hand the turn to the real adapter; the CLI launch alone is replaced by the handle."""
        with patch.object(self.turn, 'environment', return_value={}), \
             patch.object(self.turn, 'writable', return_value=True), \
             patch.object(self.driver.claude, 'send', return_value=handle):
            self.driver.send(self.turn, 'synthetic')
        pumps = [thread for thread, _ in self.backend._ledger_threads if thread.name == 'anpai-pump-fixture-']
        self.assertEqual(len(pumps), 1)
        return pumps[0]

    def test_close_wakes_a_pump_waiting_on_a_live_cli_and_joins_it(self):
        handle = self.handle()
        pump = self.send(handle)
        self.assertTrue(pump.is_alive())
        self.backend.close()
        self.assertFalse(pump.is_alive())
        self.assertEqual(self.backend._ledger_threads, [])
        # The CLI never drained and was not stopped: the ledger keeps the turn for the
        # next start's recovery instead of inventing an outcome.
        self.assertEqual(self.store.get_turn('fixture-turn')['state'], 'running')
        self.assert_ledger_quiet()

    def test_close_stops_a_pump_amid_a_stream_of_events(self):
        handle = self.handle()
        handle.read = lambda: ({'type': 'session.output', 'data': {'chunk': 'x'}}
                               for _ in itertools.count())  # a CLI that never drains
        writing, output = threading.Event(), self.turn.output

        def first_write(chunk):
            writing.set()
            return output(chunk)
        self.turn.output = first_write
        pump = self.send(handle)
        self.assertTrue(writing.wait(10))
        self.backend.close()
        self.assertFalse(pump.is_alive())
        self.assertEqual(self.store.get_turn('fixture-turn')['state'], 'running')
        self.assert_ledger_quiet()

    def test_a_drained_cli_outcome_is_written_before_the_ledger_closes(self):
        handle = self.handle()
        handle.state = 'succeeded'
        pump = self.send(handle)  # blocked on the empty queue
        # The CLI finishes while the pump cannot write: the ledger lock is held here.
        with self.store._lock:
            handle.events.put({'type': 'session.output', 'data': {'chunk': 'done\n'}})
            handle.drained.set()
            handle.events.put(None)
            closer = threading.Thread(target=self.backend.close, name='closing', daemon=True)
            closer.start()
            self.assertTrue(self.backend.closing.wait(10))
            self.assertTrue(closer.is_alive())  # close waits for the terminal write it must not lose
        closer.join(10)
        self.assertFalse(closer.is_alive())
        self.assertFalse(pump.is_alive())
        self.assertEqual(self.store.get_turn('fixture-turn')['state'], 'succeeded')
        self.assertEqual([json.loads(row['payload'])['chunk'] for row in rows(
            self.store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='text'", 'fixture-turn')],
            ['done\n'])
        self.assert_ledger_quiet()

    def test_close_stops_a_pump_whose_stream_ends_after_close_began(self):
        handle = self.handle()
        entered, ended = threading.Event(), threading.Event()

        def read():
            entered.set()
            if not ended.wait(10):
                raise TimeoutError('the stream was not ended')
            return
            yield  # a stream that ends without the CLI reporting a drain

        handle.read = read
        pump = self.send(handle)
        try:
            self.assertTrue(entered.wait(10))
            closer = threading.Thread(target=self.backend.close, name='closing', daemon=True)
            closer.start()
            self.assertTrue(self.backend.closing.wait(10))
        finally:
            ended.set()  # the stream ends while close() is waiting for the pump
        closer.join(10)
        self.assertFalse(closer.is_alive())
        self.assertFalse(pump.is_alive())
        self.assertEqual(self.store.get_turn('fixture-turn')['state'], 'running')
        self.assert_ledger_quiet()

    def test_native_reader_is_fenced_after_the_pump_and_ledger_close(self):
        gate = self.driver.claude.gate
        driver = CodexConnector(gate)
        adapter = NativeCLI('codex', 'codex', driver, self.driver.workspace, directory='.local/bin',
                            persist_native=self.store.bind_native_session)
        session = CLISession(self.cli_session.id, self.cli_session.workdir, self.cli_session.resource_id)
        adapter.sessions[session.id] = session
        with patch.object(self.turn, 'environment', return_value={}), \
             patch.object(self.turn, 'writable', return_value=True), \
             patch.object(adapter.probe, 'check', return_value=(('synthetic',), None)), \
             patch.object(driver, 'send', return_value=CLITurn(self.turn.id, session)):
            adapter.send(self.turn, 'synthetic')
        self.backend.close()
        self.store.close()
        with self.assertRaises(ConnectorError):
            session._persist_native(session.id, 'synthetic-native-id')
        with self.assertRaises(ConnectorError):
            with gate.hold(session.id, 'fixture-lease', 1, 'fixture'):
                self.fail('reader acquired a lease after shutdown')
        self.assertEqual(self.spy.after_close, [])

    def test_send_after_close_began_starts_no_cli(self):
        self.backend.close()
        with patch.object(self.driver.claude, 'send') as cli:
            dispatch(self.backend, self.turn, 'send', 'synthetic')
        cli.assert_not_called()
        self.assertEqual(self.backend._ledger_threads, [])
        self.assertEqual(self.store.get_turn('fixture-turn')['state'], 'failed')
        errors = rows(self.store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='error'", 'fixture-turn')
        self.assertEqual(json.loads(errors[-1]['payload'])['code'], 'NOT_STARTED')

    def test_interrupt_pending_turn_at_close_is_a_verified_stop(self):
        self.store.transition_turn('fixture-turn', 'cancel_pending')
        self.backend.close()
        dispatch(self.backend, self.turn, 'send', 'synthetic')
        self.assertEqual(self.store.get_turn('fixture-turn')['state'], 'interrupted')
        self.assertEqual([row['kind'] for row in rows(
            self.store, 'SELECT kind FROM turn_stop_evidence WHERE turn_id=?', 'fixture-turn')],
            ['execution_stopped'])

    def test_close_joins_the_decision_expiry_thread(self):
        decisions.startup(self.backend)
        (sweep,) = [thread for thread, _ in self.backend._ledger_threads if thread.name == 'decision-expiry']
        self.assertTrue(sweep.is_alive())
        self.backend.close()
        self.assertFalse(sweep.is_alive())

    def test_no_thread_registers_once_close_began(self):
        self.backend.close()
        self.assertIsNone(self.backend.spawn(lambda: None, name='late'))
        self.assertEqual(self.backend._ledger_threads, [])


class WatcherCloseTests(QuietTestCase, TaskFixture):
    def setUp(self):
        super().setUp()
        self.watch_threads()
        self.store._conn = self.spy = LedgerSpy(self.store._conn)

    def test_close_waits_for_a_watcher_already_settling_a_run(self):
        owner, worker = self.bot('owner'), self.bot('worker')
        session, _ = self.session(worker)
        entered, release = threading.Event(), threading.Event()
        get_run = self.store.get_run

        def settling(run_id):
            if threading.current_thread().name.startswith('anpai-run-'):
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('settlement was not released')
            return get_run(run_id)

        with patch.object(self.store, 'get_run', side_effect=settling):
            run = self.make_run(self.task(owner), session)
            (watcher,) = [thread for thread, _ in self.backend._ledger_threads
                          if thread.name == 'anpai-run-' + run['id'][:8]]
            self.store.transition_turn(run['id'], 'succeeded')
            try:
                self.assertTrue(entered.wait(10))
                closer = threading.Thread(target=self.backend.close, daemon=True)
                closer.start()
                self.assertTrue(self.backend.closing.wait(10))
                self.assertTrue(closer.is_alive())
            finally:
                release.set()
            closer.join(10)
            self.assertFalse(closer.is_alive())
        self.assertFalse(watcher.is_alive())
        self.assertEqual(self.store.get_run(run['id'])['status'], 'done')
        self.assert_ledger_quiet()

    def test_close_stops_run_watchers_before_the_ledger_closes(self):
        owner, worker = self.bot('owner'), self.bot('worker')
        session, _ = self.session(worker)
        run = self.make_run(self.task(owner), session)  # the fixture connector never reports
        (watcher,) = [thread for thread, _ in self.backend._ledger_threads
                      if thread.name == 'anpai-run-' + run['id'][:8]]
        self.assertTrue(watcher.is_alive())
        before = self.store.get_run(run['id'])['status']
        self.backend.close()
        self.assertFalse(watcher.is_alive())
        self.assertEqual(self.backend._ledger_threads, [])
        self.assertEqual(self.store.get_run(run['id'])['status'], before)
        self.assert_ledger_quiet()


if __name__ == '__main__':
    unittest.main()
