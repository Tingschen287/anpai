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

    def test_sync_handoff_allows_revocation_after_final_check(self):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from core.backend import ledger

        self._timeout_after_start('revocation-after-final-check')
        other = ledger(self.fixture.root / 'data')
        self.addCleanup(other.close)
        revision = other.get_plugin_access('graph')['revision']
        entered, release, revoked = (threading.Event() for _ in range(3))
        delivered = []

        def send(turn, text):
            entered.set()
            if not release.wait(15):
                raise RuntimeError('synthetic send barrier timed out')
            delivered.append(turn.id)

        def revoke():
            other.update_plugin_access('graph', expected_revision=revision,
                                       enabled=True, grants=['events.emit'])
            revoked.set()

        driver = self.backend.connectors['fake']
        with patch.object(driver, 'send', side_effect=send), ThreadPoolExecutor(max_workers=2) as pool:
            running = pool.submit(self.action, 'legal', 'revocation-after-final-check')
            try:
                self.assertTrue(entered.wait(20), 'final authorization check was not reached')
                updating = pool.submit(revoke)
                completed_before_send = revoked.wait(3)
            finally:
                release.set()
            status, action = running.result(timeout=20)
            updating.result(timeout=20)
            self.assertTrue(completed_before_send, 'synchronous send held the ledger writer')
            self.assertEqual((status, action['status']), (201, 'succeeded'))
            self.assertEqual(len(delivered), 1)
            self.assertEqual(len(self.fixture._runs()), 1)
            from core.backend import m3_routes
            run = self.fixture._runs()[0]
            self.assertEqual(m3_routes._rerun_receipt(self.backend, action['id'], 'sending'),
                             {'action_id': action['id'], 'run_id': run['id'], 'attempt': run['graph']['attempt']})
            with self.assertRaises(APIError) as error:
                self.action('legal', 'another-rerun-after-revocation')
            self.assertEqual(error.exception.status, 403)
            self.assertEqual(len(delivered), 1)

    def _released_lease_during_connector_probe(self, *, native):
        from core.backend import ledger, m3_routes, sessions

        key = 'released-before-native-send' if native else 'released-before-sync-send'
        _, original = self._timeout_after_start(key)
        other = ledger(self.fixture.root / 'data')
        self.addCleanup(other.close)
        activate = dispatching._activate
        available = sessions.connector_unavailable
        released = []
        driver = self.backend.connectors['fake']

        def at_activate(backend, pending):
            turn = pending['turn']
            def at_probe(connector, cli):
                result = available(connector, cli)
                resource = other.lease_status(turn.session['id'])['resource_id']
                other.release_lease(resource, *turn.handle)
                released.append(not turn.writable())
                return result
            with patch.object(sessions, 'connector_unavailable', side_effect=at_probe):
                return activate(backend, pending)

        implementation = driver.send if native else lambda turn, text: None
        with patch.object(dispatching, '_activate', side_effect=at_activate), \
                patch.object(driver, 'send', wraps=implementation) as send:
            status, action = self.action('legal', key)
        self.assertEqual(released, [True])
        self.assertEqual((status, action['id'], action['status']), (201, original['id'], 'failed'))
        self.assertEqual(send.call_count, 0)
        self.assertEqual(self.fixture._launches(), [])
        run = self.fixture._runs()[0]
        self.assertEqual(m3_routes._rerun_receipt(self.backend, action['id'], 'not-sent'),
                         {'action_id': action['id'], 'run_id': run['id']})
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action['id'], 'sending'))
        self.assertEqual(self.store.get_turn(run['id'])['state'], 'failed')

    def test_final_handoff_rejects_released_lease_for_sync_connector(self):
        self._released_lease_during_connector_probe(native=False)

    def test_final_handoff_rejects_released_lease_for_native_connector(self):
        self._released_lease_during_connector_probe(native=True)

    def test_final_handoff_rejects_a_turn_no_longer_running(self):
        from core.backend import ledger, m3_routes, sessions

        key = 'turn-closed-before-final-handoff'
        _, original = self._timeout_after_start(key)
        other = ledger(self.fixture.root / 'data')
        self.addCleanup(other.close)
        activate = dispatching._activate
        available = sessions.connector_unavailable
        closed = []

        def at_activate(backend, pending):
            turn = pending['turn']
            def at_probe(connector, cli):
                result = available(connector, cli)
                other.transition_turn(turn.id, 'unknown')
                closed.append(not turn.writable())
                return result
            with patch.object(sessions, 'connector_unavailable', side_effect=at_probe):
                return activate(backend, pending)

        driver = self.backend.connectors['fake']
        with patch.object(dispatching, '_activate', side_effect=at_activate), \
                patch.object(driver, 'send', wraps=driver.send) as send:
            status, action = self.action('legal', key)
        self.assertEqual(closed, [True])
        self.assertEqual((status, action['id'], action['status']), (201, original['id'], 'failed'))
        self.assertEqual(send.call_count, 0)
        self.assertEqual(self.fixture._launches(), [])
        run = self.fixture._runs()[0]
        self.assertEqual(m3_routes._rerun_receipt(self.backend, action['id'], 'not-sent'),
                         {'action_id': action['id'], 'run_id': run['id']})
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action['id'], 'sending'))
        self.assertEqual(self.store.get_turn(run['id'])['state'], 'unknown')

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

    def test_unverified_process_identity_denies_input_without_claiming_unsent(self):
        import os
        from core.backend import m3_routes
        from core.connectors import ConnectorError

        action, outer, gate, native, read_fd, write_fd = self._guarded_pipe('identity-unverified')
        native._rerun_input_guard.identity_unverified = True
        with self.assertRaises(ConnectorError) as error:
            gate.write(native, write_fd, b'synthetic prompt', check_running=True)
        self.assertEqual(error.exception.code, 'GRAPH_RERUN_UNCONFIRMED')
        with self.assertRaises(BlockingIOError):
            os.read(read_fd, 100)
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action['id'], 'not-sent'))
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action['id'], 'confirmed'))
        self.assertEqual(self.store.get_turn(outer.id)['state'], 'running')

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

    def _complete_late_prompt(self, key):
        import os

        action, outer, gate, native, reader, writer = self._guarded_pipe(key)
        prompt = b'synthetic complete prompt'
        native._rerun_input_guard.expect(len(prompt))
        self.assertEqual(gate.write(native, writer, prompt, check_running=True), len(prompt))
        self.assertEqual(os.read(reader, 128), prompt)
        self.assertTrue(native._rerun_input_guard.done.is_set())
        self.assertEqual(outer._rerun_send_outcome, 'sent')
        self.assertEqual(self.store.get_turn(outer.id)['state'], 'running')
        return action

    def _restart_backend(self):
        from core.backend import Backend, ledger
        from core.testing import TestMode, load

        root = self.fixture.root
        self.backend.close()
        self.store.close()
        self.store = ledger(root / 'data')
        self.addCleanup(self.store.close)
        mode = TestMode(load(root / 'test.json'))
        self.backend = Backend(self.store, root / 'data', mode.connectors(self.store, root / 'workspace', root / 'data'))
        self.addCleanup(self.backend.close)
        mode.attach(self.backend)
        mode.prepare()
        self.backend.start()
        self.fixture.backend, self.fixture.store, self.fixture.testmode = self.backend, self.store, mode
        self.fixture.wait(lambda: self.backend.m3.graph_builtin is not None
                          and self.backend.m3.graph_builtin.state == 'running')

    def test_late_complete_prompt_is_confirmed_on_read_and_same_key_retry(self):
        from core.backend import m3_routes

        key = 'late-complete-input'
        action = self._complete_late_prompt(key)
        run_id = self.fixture._runs()[0]['id']
        status, view = self.backend.handle('get_action_invocation', {'id': action['id']}, {}, None, {})
        self.assertEqual((status, view['id'], view['status']), (200, action['id'], 'succeeded'))
        self.assertEqual(m3_routes._rerun_receipt(self.backend, action['id'], 'confirmed'),
                         {'action_id': action['id'], 'run_id': run_id})
        status, replay = self.action('legal', key)
        self.assertEqual((status, replay['id'], replay['status']), (201, action['id'], 'succeeded'))
        self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (1, 0))

    def test_late_complete_prompt_confirmation_survives_service_restart(self):
        from core.backend import m3_routes

        key = 'late-complete-before-restart'
        action = self._complete_late_prompt(key)
        run_id = self.fixture._runs()[0]['id']
        self._restart_backend()
        self.assertEqual(m3_routes._rerun_receipt(self.backend, action['id'], 'confirmed'),
                         {'action_id': action['id'], 'run_id': run_id})
        status, view = self.backend.handle('get_action_invocation', {'id': action['id']}, {}, None, {})
        self.assertEqual((status, view['id'], view['status']), (200, action['id'], 'succeeded'))
        status, replay = self.action('legal', key)
        self.assertEqual((status, replay['id'], replay['status']), (201, action['id'], 'succeeded'))
        self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (1, 0))

    def test_pending_native_input_after_activate_failure_is_confirmed(self):
        import threading
        from core.backend import m3_routes

        key = 'writer-queued-activate-failed'
        entered, release, written = (threading.Event() for _ in range(3))
        driver = self.backend.connectors['fake']
        gate = driver.claude.gate
        write = gate.write
        activate = dispatching._activate

        def delayed_write(turn, fd, data, **kwargs):
            if kwargs.get('check_running'):
                entered.set()
                if not release.wait(15):
                    raise RuntimeError('synthetic writer barrier expired')
            sent = write(turn, fd, data, **kwargs)
            if kwargs.get('check_running') and turn._rerun_input_guard.done.is_set():
                written.set()
            return sent

        def fail_after_queue(backend, pending):
            activate(backend, pending)
            self.assertTrue(entered.wait(5), 'native writer was not queued')
            raise TimeoutError('synthetic activation result lost before input')

        try:
            with patch.object(gate, 'write', side_effect=delayed_write), \
                    patch.object(dispatching, '_activate', side_effect=fail_after_queue):
                with self.assertRaises(APIError) as error:
                    self.action('legal', key)
                self.assertEqual((error.exception.status, error.exception.code), (409, 'GRAPH_RERUN_UNCONFIRMED'))
                action_id = self.store.list_action_invocations()['items'][0]['id']
                run_id = self.fixture._runs()[0]['id']
                self.assertEqual(self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})[1]['status'],
                                 'unknown')
                self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
                self.assertEqual(self.fixture._launches(), [])
                release.set()
                self.assertTrue(written.wait(10), 'queued native input was not completely written')
                self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
                status, view = self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})
                self.assertEqual((status, view['id'], view['status']), (200, action_id, 'succeeded'))
                self.assertEqual(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'),
                                 {'action_id': action_id, 'run_id': run_id})
                status, replay = self.action('legal', key)
                self.assertEqual((status, replay['id'], replay['status']), (201, action_id, 'succeeded'))
                self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (1, 1))
        finally:
            release.set()
            self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
            self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})

    def test_timeout_and_completed_writer_race_still_persists_confirmation(self):
        import threading
        from core.backend import m3_routes
        from core.connectors import service as cli_service

        key = 'timeout-and-complete-race'
        completed = threading.Event()
        driver = self.backend.connectors['fake']
        gate = driver.claude.gate
        write = gate.write
        make_guard = cli_service.rerun_input_guard
        activate = dispatching._activate

        def completed_write(turn, fd, data, **kwargs):
            sent = write(turn, fd, data, **kwargs)
            if kwargs.get('check_running') and turn._rerun_input_guard.done.is_set():
                completed.set()
            return sent

        def racing_guard(turn):
            guard = make_guard(turn)
            if guard is not None:
                def timeout_at_completion(_timeout):
                    if not completed.wait(10):
                        raise RuntimeError('synthetic writer did not complete')
                    # Simulate wait timing out just before the writer signalled.
                    return False
                guard.done.wait = timeout_at_completion
            return guard

        def lose_reply(backend, pending):
            activate(backend, pending)
            self.assertTrue(completed.is_set())
            raise TimeoutError('synthetic activation reply lost')

        try:
            with patch.object(cli_service, 'rerun_input_guard', side_effect=racing_guard), \
                    patch.object(gate, 'write', side_effect=completed_write), \
                    patch.object(dispatching, '_activate', side_effect=lose_reply):
                with self.assertRaises(APIError) as error:
                    self.action('legal', key)
                self.assertEqual((error.exception.status, error.exception.code), (409, 'GRAPH_RERUN_UNCONFIRMED'))
                action_id = self.store.list_action_invocations()['items'][0]['id']
                run_id = self.fixture._runs()[0]['id']
                self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
                self.assertEqual(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'),
                                 {'action_id': action_id, 'run_id': run_id})
                status, view = self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})
                self.assertEqual((status, view['id'], view['status']), (200, action_id, 'succeeded'))
                status, replay = self.action('legal', key)
                self.assertEqual((status, replay['id'], replay['status']), (201, action_id, 'succeeded'))
                self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (1, 1))
        finally:
            self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
            self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})

    def test_timed_out_input_confirmation_survives_run_settling_first(self):
        import threading
        from core.backend import m3_routes
        from core.connectors import service as cli_service

        key = 'timeout-after-run-settled'
        completed, settled = threading.Event(), threading.Event()
        driver = self.backend.connectors['fake']
        gate = driver.claude.gate
        write = gate.write
        make_guard = cli_service.rerun_input_guard
        activate = dispatching._activate
        transition = self.store.transition_run

        def completed_write(turn, fd, data, **kwargs):
            sent = write(turn, fd, data, **kwargs)
            if kwargs.get('check_running') and turn._rerun_input_guard.done.is_set():
                completed.set()
            return sent

        def observed_transition(run_id, status, **kwargs):
            result = transition(run_id, status, **kwargs)
            if status == 'done':
                settled.set()
            return result

        def racing_guard(turn):
            guard = make_guard(turn)
            if guard is not None:
                def timeout_after_settlement(_timeout):
                    if not completed.wait(10):
                        raise RuntimeError('synthetic writer did not complete')
                    self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
                    self.fixture.testmode.inject(turn.session['id'], {'steps': []})
                    if not settled.wait(10):
                        raise RuntimeError('synthetic run did not settle')
                    self.assertEqual(self.store.get_turn(turn.id)['state'], 'succeeded')
                    self.assertEqual(self.store.get_run(turn.id)['status'], 'done')
                    # Reproduce the waiter losing the race to completion and settlement.
                    return False
                guard.done.wait = timeout_after_settlement
            return guard

        def lose_reply(backend, pending):
            activate(backend, pending)
            self.assertTrue(settled.is_set())
            raise TimeoutError('synthetic activation reply lost')

        with patch.object(cli_service, 'rerun_input_guard', side_effect=racing_guard), \
                patch.object(gate, 'write', side_effect=completed_write), \
                patch.object(self.store, 'transition_run', side_effect=observed_transition), \
                patch.object(dispatching, '_activate', side_effect=lose_reply):
            with self.assertRaises(APIError) as error:
                self.action('legal', key)
            self.assertEqual((error.exception.status, error.exception.code), (409, 'GRAPH_RERUN_UNCONFIRMED'))
            action_id = self.store.list_action_invocations()['items'][0]['id']
            run_id = self.fixture._runs()[0]['id']
            self.assertEqual(self.store.get_turn(run_id)['state'], 'succeeded')
            self.assertEqual(self.store.get_run(run_id)['status'], 'done')
            self.assertIsNone(self.backend.dispatch_ledger.graph_submission(run_id))
            self.assertEqual(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'),
                             {'action_id': action_id, 'run_id': run_id})
            status, view = self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})
            self.assertEqual((status, view['id'], view['status']), (200, action_id, 'succeeded'))
            status, replay = self.action('legal', key)
            self.assertEqual((status, replay['id'], replay['status']), (201, action_id, 'succeeded'))
            self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (1, 1))

    def test_late_input_does_not_confirm_a_changed_graph_binding(self):
        import os
        from core.backend import m3_routes

        action, outer, gate, native, reader, writer = self._guarded_pipe('late-changed-start')
        graph = self.backend.dispatch_ledger.graph_run(outer.id)
        prompt = b'synthetic input'
        native._rerun_input_guard.expect(len(prompt))
        with patch.object(self.backend.dispatch_ledger, 'graph_run',
                          return_value={**graph, 'event_id': 'different-start'}):
            with self.assertRaises(ValueError):
                gate.write(native, writer, prompt, check_running=True)
        self.assertEqual(os.read(reader, 128), prompt)
        self.assertIsNone(m3_routes._rerun_receipt(self.backend, action['id'], 'confirmed'))
        _, view = self.backend.handle('get_action_invocation', {'id': action['id']}, {}, None, {})
        self.assertEqual(view['status'], 'unknown')

    def test_timed_out_input_confirmation_survives_failed_run_settling_first(self):
        import threading
        from core.backend import m3_routes
        from core.connectors import service as cli_service

        key = 'timeout-after-failed-run'
        completed, settled = threading.Event(), threading.Event()
        driver = self.backend.connectors['fake']
        gate = driver.claude.gate
        write = gate.write
        make_guard = cli_service.rerun_input_guard
        activate = dispatching._activate
        transition = self.store.transition_run

        def completed_write(turn, fd, data, **kwargs):
            sent = write(turn, fd, data, **kwargs)
            if kwargs.get('check_running') and turn._rerun_input_guard.done.is_set():
                completed.set()
            return sent

        def observed_transition(run_id, status, **kwargs):
            result = transition(run_id, status, **kwargs)
            if status == 'failed':
                settled.set()
            return result

        def racing_guard(turn):
            guard = make_guard(turn)
            if guard is not None:
                def timeout_after_failure(_timeout):
                    if not completed.wait(10):
                        raise RuntimeError('synthetic writer did not complete')
                    self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
                    self.fixture.testmode.inject(turn.session['id'],
                                                 {'steps': [{'result': 'error'}, {'exit': 1}]})
                    if not settled.wait(10):
                        raise RuntimeError('synthetic run did not fail')
                    self.assertEqual(self.store.get_turn(turn.id)['state'], 'failed')
                    self.assertEqual(self.store.get_run(turn.id)['status'], 'failed')
                    return False
                guard.done.wait = timeout_after_failure
            return guard

        def lose_reply(backend, pending):
            activate(backend, pending)
            self.assertTrue(settled.is_set())
            raise TimeoutError('synthetic activation reply lost')

        with patch.object(cli_service, 'rerun_input_guard', side_effect=racing_guard), \
                patch.object(gate, 'write', side_effect=completed_write), \
                patch.object(self.store, 'transition_run', side_effect=observed_transition), \
                patch.object(dispatching, '_activate', side_effect=lose_reply):
            with self.assertRaises(APIError) as error:
                self.action('legal', key)
            self.assertEqual((error.exception.status, error.exception.code), (409, 'GRAPH_RERUN_UNCONFIRMED'))
            action_id = self.store.list_action_invocations()['items'][0]['id']
            run_id = self.fixture._runs()[0]['id']
            self.assertEqual(self.store.get_turn(run_id)['state'], 'failed')
            self.assertEqual(self.store.get_run(run_id)['status'], 'failed')
            self.assertIsNone(self.backend.dispatch_ledger.graph_submission(run_id))
            self.assertEqual(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'),
                             {'action_id': action_id, 'run_id': run_id})
            status, view = self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})
            self.assertEqual((status, view['id'], view['status']), (200, action_id, 'succeeded'))
            status, replay = self.action('legal', key)
            self.assertEqual((status, replay['id'], replay['status']), (201, action_id, 'succeeded'))
            self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (1, 1))

    def test_timeout_writer_race_rejects_changed_graph_binding(self):
        import threading
        from core.backend import m3_routes
        from core.connectors import service as cli_service

        key = 'timeout-with-changed-graph-binding'
        completed, changed = threading.Event(), threading.Event()
        driver = self.backend.connectors['fake']
        gate = driver.claude.gate
        write = gate.write
        make_guard = cli_service.rerun_input_guard
        graph_run = self.backend.dispatch_ledger.graph_run

        def completed_write(turn, fd, data, **kwargs):
            sent = write(turn, fd, data, **kwargs)
            if kwargs.get('check_running') and turn._rerun_input_guard.done.is_set():
                completed.set()
            return sent

        def racing_guard(turn):
            guard = make_guard(turn)
            if guard is not None:
                def timeout_at_completion(_timeout):
                    if not completed.wait(10):
                        raise RuntimeError('synthetic writer did not complete')
                    changed.set()
                    return False
                guard.done.wait = timeout_at_completion
            return guard

        def changed_graph(run_id):
            value = graph_run(run_id)
            if changed.is_set() and value is not None:
                return {**value, 'event_id': 'unrelated-start'}
            return value

        try:
            with patch.object(cli_service, 'rerun_input_guard', side_effect=racing_guard), \
                    patch.object(gate, 'write', side_effect=completed_write), \
                    patch.object(self.backend.dispatch_ledger, 'graph_run', side_effect=changed_graph):
                try:
                    response = self.action('legal', key)
                except APIError as error:
                    self.assertEqual((error.status, error.code), (409, 'GRAPH_RERUN_UNCONFIRMED'))
                    response = None
                action_id = self.store.list_action_invocations()['items'][0]['id']
                self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
                status, view = self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})
                self.assertEqual(status, 200)
                status, replay = self.action('legal', key)
                self.assertEqual((status, replay['id']), (201, action_id))
                self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
                if response is not None:
                    self.assertEqual(response[1]['status'], 'unknown')
                self.assertEqual((view['status'], replay['status']), ('unknown', 'unknown'))
                self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (1, 1))
        finally:
            changed.clear()
            self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
            run = self.fixture._runs()[0]
            if self.store.get_turn(run['id'])['state'] == 'running':
                self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})
            else:
                session = driver.sessions.get(self.store.get_run(run['id'])['session_id'])
                handle = session.turn if session is not None else None
                if handle is not None and handle.process is not None and handle.process.poll() is None:
                    handle.process.terminate()
                    handle.drained.wait(10)

    def test_deferred_interrupt_does_not_confirm_previously_sent_unknown_action(self):
        from core.backend import m3_routes, sessions

        key = 'deferred-interrupt-does-not-confirm'
        activate = dispatching._activate
        captured = []

        def lose_reply(backend, pending):
            activate(backend, pending)
            captured.append(pending['turn'])
            self.assertEqual(pending['turn']._rerun_send_outcome, 'sent')
            raise TimeoutError('synthetic activation reply lost after input')

        try:
            with patch.object(dispatching, '_activate', side_effect=lose_reply):
                with self.assertRaises(APIError) as error:
                    self.action('legal', key)
            self.assertEqual((error.exception.status, error.exception.code), (409, 'GRAPH_RERUN_UNCONFIRMED'))
            self.assertEqual(len(captured), 1)
            turn = captured[0]
            action_id = self.store.list_action_invocations()['items'][0]['id']
            self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
            self.assertEqual(self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})[1]['status'],
                             'unknown')
            self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))

            deferred = []
            def defer(function, backend, actual_turn, method, *args):
                if method == 'interrupt':
                    deferred.append((function, backend, actual_turn, args))
                    return True
                return False

            with patch.object(self.backend.probe, 'defer', side_effect=defer), \
                    patch.object(turn, '_rerun_confirm_candidate', wraps=turn._rerun_confirm_candidate) as confirm:
                sessions.dispatch(self.backend, turn, 'interrupt')
            self.assertEqual(len(deferred), 1)
            self.assertEqual(confirm.call_count, 0, 'deferring interrupt must not confirm sent input')
            self.assertIsNone(m3_routes._rerun_receipt(self.backend, action_id, 'confirmed'))
            status, view = self.backend.handle('get_action_invocation', {'id': action_id}, {}, None, {})
            self.assertEqual((status, view['id'], view['status']), (200, action_id, 'unknown'))
            status, replay = self.action('legal', key)
            self.assertEqual((status, replay['id'], replay['status']), (201, action_id, 'unknown'))
            self.assertEqual((len(self.fixture._runs()), len(self.fixture._launches())), (1, 1))
        finally:
            self.fixture.wait(lambda: len(self.fixture._launches()) == 1)
            self.fixture.step({'op': 'm4', 'cmd': 'step', 'name': 'handoff'})
