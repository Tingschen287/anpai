"""Graph rerun must not send input after its grant is revoked."""
import json
import unittest
from unittest.mock import patch

from core.api import APIError
from core.backend import dispatching
from core.backend.events import rows
import test_m4_graph_rerun_recovery as recovery


class RerunRevocationTests(unittest.TestCase):
    setUp = recovery.PanelRerunRecoveryTests.setUp
    action = recovery.PanelRerunRecoveryTests.action
    _timeout_after_start = recovery.PanelRerunRecoveryTests._timeout_after_start

    def test_revocation_after_run_commit_prevents_input(self):
        _, original_action = self._timeout_after_start('revocation-before-send')
        activate = dispatching._activate
        driver = self.backend.connectors['fake']
        reached = []

        def revoke_before_activation(backend, pending):
            # The committed Run exists, but dispatch has not yet sent input.
            self.assertEqual(len(self.fixture._runs()), 1)
            self.fixture.settles += 1
            self.fixture.settings(True, ['events.emit'])
            self.assertNotIn('actions.invoke', self.store.get_plugin_access('graph')['grants'])
            reached.append(True)
            return activate(backend, pending)

        with patch.object(dispatching, '_activate', side_effect=revoke_before_activation), \
                patch.object(driver, 'send', wraps=driver.send) as send:
            try:
                response = self.action('legal', 'revocation-before-send')
            except APIError:
                response = None
        self.assertTrue(reached)
        self.assertEqual(send.call_count, 0, 'input was sent after revocation')
        self.assertEqual(self.fixture._launches(), [])
        if response is not None:
            self.assertNotEqual(response[1]['status'], 'succeeded')
        _, action = self.backend.handle('get_action_invocation', {'id': original_action['id']}, {}, None, {})
        self.assertNotEqual(action['status'], 'succeeded')
        self.assertEqual(action['status'], 'failed')
        run_id = self.fixture._runs()[0]['id']
        self.assertEqual(self.store.get_turn(run_id)['state'], 'failed')
        errors = rows(self.store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='error'", run_id)
        self.assertTrue(any(json.loads(item['payload']).get('started') is False for item in errors),
                        'the ledger must record that input was not sent')

    def test_separate_service_cannot_complete_revocation_during_input_handoff(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from contextlib import contextmanager
        from core.backend import ledger
        from core.backend.sessions import _RerunInputGuard

        self._timeout_after_start('revocation-races-send')
        other = ledger(self.fixture.root / 'data')
        self.addCleanup(other.close)
        revision = other.get_plugin_access('graph')['revision']
        entered, release, revoking, revoked = (threading.Event() for _ in range(4))
        hold = _RerunInputGuard.hold

        @contextmanager
        def held_write(guard):
            # Pause inside the actual SQLite authorization transaction.
            with hold(guard):
                entered.set()
                if not release.wait(12):
                    raise RuntimeError('synthetic handoff gate timed out')
                yield

        def revoke():
            revoking.set()
            other.update_plugin_access('graph', expected_revision=revision,
                                       enabled=True, grants=['events.emit'])
            revoked.set()

        with patch.object(_RerunInputGuard, 'hold', held_write), ThreadPoolExecutor(max_workers=2) as pool:
            running = pool.submit(self.action, 'legal', 'revocation-races-send')
            try:
                self.assertTrue(entered.wait(20), 'send boundary was not reached')
                updating = pool.submit(revoke)
                self.assertTrue(revoking.wait(5), 'revocation was not attempted')
                completed_before_send = revoked.wait(1)
            finally:
                release.set()
            status, action = running.result(timeout=20)
            updating.result(timeout=20)
        self.assertFalse(completed_before_send, 'a second store committed revocation before input handoff')
        self.assertEqual((status, action['status']), (201, 'succeeded'))
        self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
        self.assertNotIn('actions.invoke', other.get_plugin_access('graph')['grants'])

    def test_deferred_input_rechecks_revocation_when_it_actually_sends(self):
        self._timeout_after_start('deferred-revocation')
        captured = []
        driver = self.backend.connectors['fake']

        def defer(function, *args):
            captured.append((function, args))
            return True

        with patch.object(self.backend.probe, 'defer', side_effect=defer):
            status, action = self.action('legal', 'deferred-revocation')
        self.assertEqual((status, action['status']), (201, 'unknown'))
        self.assertEqual(len(captured), 1)
        self.assertEqual(self.fixture._launches(), [])
        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit'])
        function, args = captured[0]
        with patch.object(driver, 'send', wraps=driver.send) as send:
            function(*args)
        self.assertEqual(send.call_count, 0)
        self.assertEqual(self.fixture._launches(), [])
        run_id = self.fixture._runs()[0]['id']
        self.assertEqual(self.store.get_turn(run_id)['state'], 'failed')
        errors = rows(self.store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='error'", run_id)
        self.assertTrue(any(json.loads(item['payload']).get('started') is False for item in errors))
        _, view = self.backend.handle('get_action_invocation', {'id': action['id']}, {}, None, {})
        self.assertEqual(view['status'], 'failed')

    def _deferred_rerun(self, key):
        self._timeout_after_start(key)
        captured = []

        def defer(function, *args):
            captured.append((function, args))
            return True

        with patch.object(self.backend.probe, 'defer', side_effect=defer):
            status, action = self.action('legal', key)
        self.assertEqual((status, action['status']), (201, 'unknown'))
        self.assertEqual(len(captured), 1)
        return action, captured[0]

    def _assert_deferred_not_sent(self, action, send):
        self.assertEqual(send.call_count, 0)
        self.assertEqual(self.fixture._launches(), [])
        _, view = self.backend.handle('get_action_invocation', {'id': action['id']}, {}, None, {})
        self.assertEqual(view['status'], 'failed')
        run_id = self.fixture._runs()[0]['id']
        self.assertEqual(self.store.get_turn(run_id)['state'], 'failed')
        errors = rows(self.store, "SELECT payload FROM turn_events WHERE turn_id=? AND kind='error'", run_id)
        self.assertTrue(any(json.loads(item['payload']).get('started') is False for item in errors))

    def test_deferred_connector_unavailable_records_not_sent(self):
        action, (function, args) = self._deferred_rerun('deferred-connector-unavailable')
        driver = self.backend.connectors['fake']
        with patch.object(driver, 'unavailable_reason', return_value='synthetic unavailability'), \
                patch.object(driver, 'send', wraps=driver.send) as send:
            function(*args)
        self._assert_deferred_not_sent(action, send)

    def test_deferred_expired_lease_records_not_sent(self):
        action, (function, args) = self._deferred_rerun('deferred-lease-expired')
        turn = args[1]
        driver = self.backend.connectors['fake']
        with patch.object(turn, 'writable', return_value=False), \
                patch.object(driver, 'send', wraps=driver.send) as send:
            function(*args)
        self._assert_deferred_not_sent(action, send)

    def test_deferred_supervisor_gate_refusal_records_not_sent(self):
        from core.store.sqlite import StoreError

        action, (function, args) = self._deferred_rerun('deferred-gate-refusal')
        driver = self.backend.connectors['fake']
        gate = self.backend.supervisor_gate
        with patch.object(gate, 'applies', return_value=True), \
                patch.object(gate, 'require_session', side_effect=StoreError('FORBIDDEN', 'synthetic refusal')), \
                patch.object(driver, 'send', wraps=driver.send) as send:
            function(*args)
        self._assert_deferred_not_sent(action, send)

    def _guarded_pipe(self, key):
        import os
        from types import SimpleNamespace
        from core.backend.sessions import rerun_input_guard
        from core.connectors import LeaseGate

        action, (_, args) = self._deferred_rerun(key)
        outer = args[1]
        resource = self.store.lease_status(outer.session['id'])['resource_id']
        native = SimpleNamespace(session=SimpleNamespace(id=outer.session['id'], resource_id=resource),
                                 lease_id=outer.handle[0], generation=outer.handle[1],
                                 principal=outer.principal, state='running',
                                 _rerun_input_guard=rerun_input_guard(outer))
        read_fd, write_fd = os.pipe()
        self.addCleanup(os.close, read_fd)
        self.addCleanup(os.close, write_fd)
        os.set_blocking(read_fd, False)
        return action, outer, LeaseGate(self.store.lease_status), native, read_fd, write_fd

    def test_actual_write_refusal_commits_not_sent_receipt(self):
        import os
        from core.connectors import ConnectorError

        action, outer, gate, native, read_fd, write_fd = self._guarded_pipe('native-refusal')
        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit'])
        with self.assertRaises(ConnectorError):
            gate.write(native, write_fd, b'synthetic prompt', check_running=True)
        with self.assertRaises(BlockingIOError):
            os.read(read_fd, 100)
        # A spawned process must be drained before its Turn is finalized.
        self.assertEqual(self.store.get_turn(outer.id)['state'], 'running')
        _, view = self.backend.handle('get_action_invocation', {'id': action['id']}, {}, None, {})
        self.assertEqual(view['status'], 'failed')

    def test_revocation_after_partial_prompt_remains_unknown(self):
        import os
        from core.connectors import ConnectorError

        action, outer, gate, native, read_fd, write_fd = self._guarded_pipe('native-partial')
        self.assertEqual(gate.write(native, write_fd, b'partial', check_running=True), 7)
        self.fixture.settles += 1
        self.fixture.settings(True, ['events.emit'])
        with self.assertRaises(ConnectorError) as error:
            gate.write(native, write_fd, b'remainder', check_running=True)
        self.assertEqual(error.exception.code, 'GRAPH_RERUN_UNCONFIRMED')
        self.assertEqual(os.read(read_fd, 100), b'partial')
        self.assertNotEqual(self.store.get_turn(outer.id)['state'], 'failed')
        _, view = self.backend.handle('get_action_invocation', {'id': action['id']}, {}, None, {})
        self.assertEqual(view['status'], 'unknown')
