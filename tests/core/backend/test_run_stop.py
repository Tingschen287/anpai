"""Run interrupt authorization, fencing and settlement against the real ledger."""
import concurrent.futures
import time
import uuid

from core.api import APIError
from core.backend import Backend, ledger
from core.backend.sessions import InterruptNotDispatched, live
from core.backend.events import rows
from core.identity.proofs import ProofAuthority
from test_tasks import TaskFixture


class RunStopTests(TaskFixture):
    def setUp(self):
        super().setUp()
        self.addCleanup(self.backend.close)
        self.authority = self.backend.proofs = ProofAuthority(self.store, 'local', b'a' * 32)
        self.supervisor = self.bot('Supervisor')
        self.session_row, self.worker_headers = self.session(self.bot('Worker'))
        self.run = self.make_run(self.task(self.supervisor), self.session_row)
        self.run_id = self.run['id']
        self.turn = live(self.backend)[self.run_id]
        self.signals = []
        self.driver = self.backend.connectors['fake']
        self.driver.interrupt = self.stop

    def stop(self, turn):
        self.signals.append(turn.id)
        self.assertFalse(self.turn.writable())
        self.assertTrue(self.store.lease_status(turn.session['id'], lease_id=turn.handle[0],
                                               generation=turn.handle[1], principal=turn.principal)['can_write'])

    def issue(self):
        return self.authority.issue_run_interrupt(b'signed-peer', uuid.uuid4().hex, self.run_id, self.run_id)['proof']

    def interrupt(self, proof, **kw):
        return self.call('post_run_interrupt', {'turn_id': self.run_id, 'proof': proof}, id=self.run_id, **kw)

    def assert_denied(self, code, proof, turn=None, **kw):
        self.error(code, 'post_run_interrupt', {'turn_id': turn or self.run_id, 'proof': proof},
                   id=self.run_id, **kw)
        self.assertEqual(self.store.get_turn(self.run_id)['state'], 'running')
        self.assertEqual(self.signals, [])

    def test_requires_window_and_single_use_proof_for_exact_run_and_turn(self):
        proof = self.issue()
        self.assert_denied('FORBIDDEN', proof, headers=self.worker_headers)
        self.error('HUMAN_PROOF_REQUIRED', 'post_run_interrupt', {'turn_id': self.run_id}, id=self.run_id)
        self.assert_denied('HUMAN_PROOF_REQUIRED', '0' * 64)
        self.assert_denied('CONFLICT', proof, turn='another-turn')
        key = uuid.uuid4().hex
        receipt = self.interrupt(proof, key=key)
        self.assertEqual(receipt, (201, {'run_id': self.run_id, 'turn_id': self.run_id, 'state': 'cancel_pending'}))
        self.assertEqual(self.interrupt(proof, key=key), receipt)
        self.assertEqual(self.store.get_turn(self.run_id)['state'], 'cancel_pending')
        self.assertEqual(self.signals, [self.run_id])
        self.assertTrue(self.turn.stopped('execution_stopped', {'process_group_stopped': True}))
        self.assertEqual(self.store.get_turn(self.run_id)['state'], 'interrupted')

    def test_two_concurrent_requests_only_signal_once(self):
        proofs = [self.issue(), self.issue()]

        def stop(proof):
            try:
                return self.interrupt(proof)[0]
            except APIError as exc:
                return exc.status

        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(stop, proofs)), [201, 409])
        self.assertEqual(self.signals, [self.run_id])

    def test_missing_live_turn_preserves_running_and_leaves_audit(self):
        proof = self.issue()
        live(self.backend).pop(self.run_id)
        self.assert_denied('TURN_STOP_UNCONFIRMED', proof)
        audit = rows(self.store, 'SELECT actor_principal,requested_at,reason FROM run_stop_attempts WHERE run_id=?',
                     self.run_id)
        self.assertEqual(len(audit), 1)
        self.assertEqual((audit[0]['actor_principal'], audit[0]['reason']), ('local', 'LIVE_TURN_UNAVAILABLE'))
        self.assertTrue(audit[0]['requested_at'])
        self.assertTrue(self.turn.writable())

    def test_connector_refusal_preserves_running_and_same_key_cannot_signal(self):
        calls = []

        def refuse(turn):
            calls.append(turn.id)
            raise InterruptNotDispatched('SIGNAL_FAILED')

        self.driver.interrupt = refuse
        proof, key = self.issue(), uuid.uuid4().hex
        self.assert_denied('CONFLICT', proof, key=key)
        self.assert_denied('CONFLICT', proof, key=key)
        self.assertEqual(calls, [self.run_id])
        self.assertEqual(rows(self.store, 'SELECT reason FROM run_stop_attempts WHERE run_id=?', self.run_id),
                         [{'reason': 'SIGNAL_FAILED'}])
        self.assertFalse(self.turn.writable())
        self.assert_denied('HUMAN_PROOF_REQUIRED', proof)
        self.driver.interrupt = self.stop
        self.assertEqual(self.interrupt(self.issue())[0], 201)
        self.assertEqual(self.signals, [self.run_id])

    def test_unconfirmed_stop_keeps_session_blocked(self):
        def uncertain(turn):
            self.stop(turn)
            turn.finish('unknown', {'code': 'TURN_STOP_UNCONFIRMED', 'reason': 'missing_receipt'})

        self.driver.interrupt = uncertain
        self.assertEqual(self.interrupt(self.issue())[0], 201)
        for _ in range(100):
            if self.store.get_run(self.run_id)['status'] == 'unknown':
                break
            time.sleep(.02)
        self.assertEqual(self.store.get_run(self.run_id)['status'], 'unknown')
        self.assertEqual(self.store.get_turn(self.run_id)['state'], 'unknown')
        self.assertEqual(rows(self.store, 'SELECT kind FROM turn_stop_evidence'), [])
        self.assertEqual(rows(self.store, 'SELECT outcome,reason FROM run_stop_attempts'),
                         [{'outcome': 'unconfirmed', 'reason': 'TURN_STOP_UNCONFIRMED'}])
        self.error('CONFLICT', 'post_runs', self.run_input(self.task(self.supervisor), self.session_row))
        self.assertEqual(self.signals, [self.run_id])

    def test_legacy_lease_is_rejected_without_revoking_its_fence(self):
        with self.store._write():
            self.store._conn.execute('DELETE FROM run_input_leases WHERE run_id=?', (self.run_id,))
        self.assert_denied('TURN_STOP_UNCONFIRMED', self.issue())
        self.assertEqual(rows(self.store, 'SELECT reason FROM run_stop_attempts'),
                         [{'reason': 'LEASE_ORIGIN_UNKNOWN'}])
        self.assertTrue(self.turn.writable())

    def test_committed_claim_is_never_replayed_after_restart(self):
        proof, key = self.issue(), uuid.uuid4().hex
        receipt = self.interrupt(proof, key=key)
        self.backend.close()
        store = ledger(self.directory)
        self.addCleanup(store.close)
        self.backend = Backend(store, self.directory, {'fake': self.driver},
                               ProofAuthority(store, 'local', b'a' * 32)).start()
        self.addCleanup(self.backend.close)
        self.assertEqual(self.interrupt(proof, key=key), receipt)
        self.assertEqual(store.get_turn(self.run_id)['state'], 'unknown')
        self.assertEqual(self.signals, [self.run_id])
        self.assertTrue(self.backend.run_stops.provenance(self.run_id))
        self.assertEqual(rows(store, 'SELECT outcome FROM run_stop_attempts'), [{'outcome': 'unconfirmed'}])
