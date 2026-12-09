import hashlib
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from core.store import Store, StoreError


class StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = Path(self.tmp.name) / "ledger.db"
        self.store = Store(self.db, epoch="test-epoch")
        self.store.create_bot("lead", "Lead", {"model": "claude"}, created_at="2026-11-10T00:00:00Z")
        self.store.create_session("s", "lead", "claude", "human", "/work", started_at="2026-11-10T00:00:00Z")
        self.store.register_input_resource("r", "claude", "native-1")
        self.store.link_session_resource("s", "r")
        self.store.register_principal("owner", "human", "mac_signed")
        self.store.register_owner("owner")
        self.ref = {"path": "content/body.txt", "sha256": hashlib.sha256(b"body").hexdigest()}
        self.store.put_content(self.ref["sha256"], self.ref["path"], "owner", principals=["owner"])

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def reopen(self):
        self.store.close()
        self.store = Store(self.db, epoch="test-epoch")

    def message(self, mid):
        return {"mid": mid, "thread": "s", "from": "owner", "to": "lead", "kind": "notice", "trust": "owner", "hop": 0, "body_ref": self.ref}

    def decision(self, decision_id="d"):
        return self.store.create_decision(decision_id, "choose", ["yes", "no"], "yes")

    def assert_code(self, code, function, *args, **kwargs):
        with self.assertRaises(StoreError) as caught:
            function(*args, **kwargs)
        self.assertEqual(caught.exception.code, code)

    def test_transaction_state_tracks_commit_and_rollback(self):
        self.assertFalse(self.store.in_transaction())
        with self.store._write():
            self.assertTrue(self.store.in_transaction())
            with self.store._write():
                self.assertTrue(self.store.in_transaction())
        self.assertFalse(self.store.in_transaction())
        with self.assertRaisesRegex(RuntimeError, "synthetic rollback"):
            with self.store._write():
                self.assertTrue(self.store.in_transaction())
                raise RuntimeError("synthetic rollback")
        self.assertFalse(self.store.in_transaction())

    def test_message_turn_links_and_shadow_gate_entry(self):
        self.store.append_message("s", self.message("m1"), turn_id="t1")
        self.store.append_message("s", self.message("m2"))
        self.reopen()
        self.assertEqual([m["turn_id"] for m in self.store.list_messages("s")["items"]], ["t1", None])
        action = {"target": {"kind": "core"}, "action": "notify", "arguments": {"text": "中文"}}
        self.store.create_decision("d", "act?", ["yes", "no"], "yes", action=action, action_approve_option="yes")
        self.store.answer_decision("d", "no", "owner", "mac_signed")
        self.store.create_action_invocation("a", "owner", action["target"], "notify", action["arguments"], effect="external",
                                            outcome="decision", status="awaiting_decision", shadow=True, decision_id="d")
        gate = dict(decision_id="d", status="denied")
        self.assert_code("HUMAN_PROOF_REQUIRED", self.store.record_gate_check, "a", "allow", shadow=True,
                         decision_proof="approval", **gate)
        self.assert_code("CONFLICT", self.store.record_gate_check, "a", "deny", shadow=False, decision_proof="denial", **gate)
        done = self.store.record_gate_check("a", "deny", shadow=True, decision_proof="denial", **gate)
        self.assertEqual((done["status"], done["executed"], [c["outcome"] for c in done["checks"]]),
                         ("denied", 0, ["decision", "deny"]))
        self.assertEqual(self.store.get_action_invocation(decision_id="d")["id"], "a")

    def test_schema_wal_foreign_keys_and_reopen(self):
        self.assertEqual(self.store._conn.execute("PRAGMA user_version").fetchone()[0], 3)
        self.assertEqual(self.store._conn.execute("PRAGMA journal_mode").fetchone()[0], "wal")
        self.assertEqual(self.store._conn.execute("PRAGMA foreign_keys").fetchone()[0], 1)
        self.assertEqual(self.store._conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.reopen()
        self.assertEqual(self.store.get_bot("lead")["definition"], {"model": "claude"})

    def test_newer_schema_is_refused(self):
        self.store._conn.execute("PRAGMA user_version=4")
        self.store.close()
        self.assert_code("UNSUPPORTED_VERSION", Store, self.db)

    def test_bot_versions_are_retained_and_stale_update_loses(self):
        original = self.store.get_bot("lead")
        updated = self.store.update_bot("lead", {"model": "kimi"}, 1, created_at="2026-11-10T00:01:00Z")
        self.assertEqual(updated["version"], 2)
        self.assertEqual(self.store.get_bot("lead", 1)["content_hash"], original["content_hash"])
        self.assertEqual(self.store.get_bot("lead", 2)["definition"], {"model": "kimi"})
        self.assert_code("CONFLICT", self.store.update_bot, "lead", {"model": "other"}, 1)
        self.store.create_session("old", "lead", "claude", "human", "/work", bot_version=1)
        self.store.create_session("new", "lead", "kimi", "human", "/work")
        self.assertEqual((self.store.get_session("old")["bot_version"], self.store.get_session("new")["bot_version"]), (1, 2))

    def test_session_transition_positive_and_negative(self):
        for state in ("idle", "busy", "idle", "ended"):
            self.assertEqual(self.store.transition_session("s", state)["state"], state)
        self.assert_code("CONFLICT", self.store.transition_session, "s", "busy")
        self.store.create_session("other", "lead", "claude", "human", "/work")
        self.assert_code("CONFLICT", self.store.transition_session, "other", "busy")
        self.assertEqual(self.store.transition_session("other", "unknown")["state"], "unknown")

    def test_turn_success_late_events_and_terminal_guard(self):
        self.store.create_turn("t", "s")
        self.assertFalse(self.store.append_turn_event("t", "text", {"text": "中文"})["late"])
        self.store.transition_turn("t", "succeeded")
        self.assertTrue(self.store.append_turn_event("t", "done", {})["late"])
        self.assert_code("CONFLICT", self.store.transition_turn, "t", "failed")
        self.store.create_turn("t2", "s")

    def test_cancel_requires_stop_evidence_and_blocks_resource(self):
        self.store.create_session("resumed", "lead", "claude", "human", "/work")
        self.store.link_session_resource("resumed", "r")
        self.store.create_turn("t", "s")
        self.store.transition_turn("t", "cancel_pending")
        self.assert_code("CONFLICT", self.store.transition_turn, "t", "interrupted")
        self.assert_code("TURN_STOP_UNCONFIRMED", self.store.create_turn, "next", "resumed")
        evidence = {"path": "proof/stop.json", "sha256": "b" * 64}
        self.store.add_turn_stop_evidence("t", "cancel_receipt", evidence)
        self.assertEqual(self.store.transition_turn("t", "interrupted")["state"], "interrupted")
        self.store.create_turn("next", "resumed")
        self.assertTrue(self.store.append_turn_event("t", "usage", {"tokens": None})["late"])

    def test_unknown_needs_evidence_and_owner_resolution_on_new_session(self):
        self.store.create_turn("t", "s")
        self.store.transition_turn("t", "unknown")
        evidence = {"path": "proof/stop.json", "sha256": "c" * 64}
        self.store.add_turn_stop_evidence("t", "execution_stopped", evidence)
        self.store.create_session("resumed", "lead", "claude", "human", "/work")
        self.store.link_session_resource("resumed", "r")
        self.assert_code("TURN_STOP_UNCONFIRMED", self.store.create_turn, "next", "resumed")
        self.store.register_principal("other", "human", "mac_signed")
        self.assert_code("HUMAN_PROOF_REQUIRED", self.store.resolve_unknown_turn, "t", "other")
        self.store.resolve_unknown_turn("t", "owner")
        self.assert_code("TURN_STOP_UNCONFIRMED", self.store.create_turn, "bad", "s")
        self.store.create_turn("next", "resumed")
        self.assertEqual(self.store.get_turn("t")["state"], "unknown")

    def test_decision_human_answer_and_audit_expiry(self):
        self.decision()
        self.store.register_principal("bot", "bot", "session")
        self.assert_code("HUMAN_PROOF_REQUIRED", self.store.answer_decision, "d", "yes", "bot", "mac_signed")
        self.assertEqual(self.store.get_decision("d")["state"], "open")
        answered = self.store.answer_decision("d", "yes", "owner", "mac_signed")
        self.assertEqual((answered["answer"], answered["answered_by"], answered["answered_via"]), ("yes", "owner", "mac_signed"))
        expired = self.store.expire_decision("d")
        self.assertEqual((expired["state"], expired["answer"], expired["answered_by"]), ("expired", "yes", "owner"))
        self.assert_code("CONFLICT", self.store.answer_decision, "d", "no", "owner", "mac_signed")

    def test_decision_open_expiry_execution_and_option_guards(self):
        self.decision("open")
        self.decision("execute")
        self.assert_code("CONFLICT", self.store.answer_decision, "open", "maybe", "owner", "mac_signed")
        self.assert_code("CONFLICT", self.store.mark_decision_executed, "open")
        expired = self.store.expire_decision("open")
        self.assertIsNone(expired["answer"])
        self.store.answer_decision("execute", "no", "owner", "mac_signed")
        self.assertEqual(self.store.mark_decision_executed("execute")["state"], "executed")
        self.assert_code("CONFLICT", self.store.expire_decision, "execute")

    def test_action_approval_option_must_be_in_options(self):
        action = {"target": {"kind": "core"}, "action": "workspace.init", "arguments": {}}
        self.assert_code("CONFLICT", self.store.create_decision, "bad", "choose", ["no"], "no", action=action, action_approve_option="yes")
        self.store.create_decision("good", "choose", ["yes", "no"], "yes", action=action, action_approve_option="yes")

    def test_message_content_reference_and_cursor_history(self):
        first = self.store.append_message("s", self.message("m1"), created_at="2026-11-10T00:00:00Z")
        second = self.store.append_message("s", self.message("m2"), created_at="2026-11-10T00:01:00Z")
        page = self.store.list_messages("s", limit=1)
        self.assertEqual(page["items"][0]["mid"], "m1")
        self.assertEqual(page["next_after"], first["seq"])
        last = self.store.list_messages("s", after=page["next_after"], limit=1)
        self.assertEqual((last["items"][0]["mid"], last["next_after"]), ("m2", None))
        self.assertGreater(second["seq"], first["seq"])
        forged = self.message("forged")
        forged["body_ref"] = dict(self.ref, path="escape.txt")
        self.assert_code("INVALID_REQUEST", self.store.append_message, "s", forged)

    def test_content_grant_requires_known_principal_and_object(self):
        self.store.register_principal("reader", "bot", "session")
        self.store.grant_content(self.ref["sha256"], "reader")
        self.assert_code("CONFLICT", self.store.grant_content, self.ref["sha256"], "missing")
        self.assert_code("CONFLICT", self.store.grant_content, "f" * 64, "reader")
        self.assert_code("INVALID_REQUEST", self.store.put_content, "not-a-hash", "x", "owner")

    def test_event_dedupe_same_content_and_conflict(self):
        first = self.store.record_event("e1", "ding", "sender", self.ref, "unique", "external", received_at="2026-11-10T00:00:00Z")
        replay = self.store.record_event("e2", "ding", "sender", self.ref, "unique", "external", received_at="2026-11-10T00:02:00Z")
        self.assertEqual(replay["id"], first["id"])
        self.assert_code("CONFLICT", self.store.record_event, "e3", "ding", "other", self.ref, "unique", "external")

    def test_stream_cursor_paging_epoch_and_future_guards(self):
        for number in range(3):
            self.store.append_stream_event("session.output", {"number": number})
        page = self.store.stream_events(limit=2)
        self.assertEqual([item["data"]["number"] for item in page["items"]], [0, 1])
        self.assertEqual(page["next_after"], 2)
        rest = self.store.stream_events(after=page["next_after"], limit=2)
        self.assertEqual(([item["data"]["number"] for item in rest["items"]], rest["next_after"]), ([2], None))
        self.assert_code("CURSOR_EXPIRED", self.store.stream_events, epoch="old")
        self.assert_code("INVALID_REQUEST", self.store.stream_events, after=4)

    def test_lease_acquire_renew_release_and_stale_fence(self):
        first = self.store.acquire_lease("r", "owner", "terminal", "2099-01-01T00:00:00Z")
        self.assertEqual(first["generation"], 1)
        self.assertTrue(self.store.lease_status("s", lease_id=first["lease_id"], generation=1, now="2026-11-10T00:00:00Z")["can_write"])
        self.assertFalse(self.store.lease_status("s", now="2026-11-10T00:00:00Z")["can_write"])
        renewed = self.store.renew_lease("r", first["lease_id"], 1, "2099-01-02T00:00:00Z", now="2026-11-10T00:00:00Z")
        self.assertEqual(renewed["expires_at"], "2099-01-02T00:00:00Z")
        self.store.release_lease("r", first["lease_id"], 1)
        second = self.store.acquire_lease("r", "owner", "window", "2099-01-01T00:00:00Z")
        self.assertEqual(second["generation"], 2)
        self.assert_code("CONFLICT", self.store.renew_lease, "r", first["lease_id"], 1, "2099-01-03T00:00:00Z")

    def test_expired_lease_cannot_write_or_silently_transfer(self):
        lease = self.store.acquire_lease("r", "owner", "terminal", "2026-11-10T00:00:01Z")
        status = self.store.lease_status("s", lease_id=lease["lease_id"], generation=1, now="2026-11-10T00:00:02Z")
        self.assertFalse(status["can_write"])
        self.assert_code("CONFLICT", self.store.acquire_lease, "r", "owner", "window", "2099-01-01T00:00:00Z")

    def test_lease_expiry_survives_rejected_renewal_and_outer_rollback(self):
        before, expiry, after = ("2030-01-01T00:00:00Z", "2030-01-01T00:00:01Z", "2030-01-01T00:00:02Z")
        with patch("core.store.sqlite._now", return_value=before):
            lease = self.store.acquire_lease("r", "owner", "window", expiry)
        handle = lease["lease_id"], lease["generation"]
        with self.assertRaisesRegex(StoreError, "expired lease"):
            with self.store._write():
                self.store.register_input_resource("rolled-back", "fake")
                self.store.renew_lease("r", *handle, "2030-01-01T00:01:00Z", now=after)

        with Store(self.db) as reopened:
            self.assertFalse(reopened.lease_status("s", lease_id=handle[0], generation=handle[1],
                                                   now=before)["can_write"])
            self.assert_code("NOT_FOUND", reopened.check_lease_available, "rolled-back", "window")
            self.assert_code("CONFLICT", reopened.renew_lease, "r", *handle, expiry, now=before)

    def test_lease_expiry_survives_refused_terminal_takeover(self):
        before, expiry, after = ("2030-01-01T00:00:00Z", "2030-01-01T00:00:01Z", "2030-01-01T00:00:02Z")
        with patch("core.store.sqlite._now", return_value=before):
            lease = self.store.acquire_lease("r", "owner", "terminal", expiry)
        for at in (after, before):
            with self.subTest(at=at), patch("core.store.sqlite._now", return_value=at):
                with self.assertRaisesRegex(StoreError, "cannot confirm"):
                    self.store.acquire_lease("r", "owner", "window", "2030-01-01T00:01:00Z")
        self.assertFalse(self.store.lease_status("s", lease_id=lease["lease_id"],
                                                 generation=lease["generation"], now=before)["can_write"])

    def test_concurrent_lease_acquisition_has_one_winner(self):
        barrier = threading.Barrier(2)
        results = []
        def acquire(holder):
            barrier.wait()
            try:
                self.store.acquire_lease("r", "owner", holder, "2099-01-01T00:00:00Z")
                results.append("won")
            except StoreError as error:
                results.append(error.code)
        threads = [threading.Thread(target=acquire, args=(holder,)) for holder in ("window", "terminal")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(sorted(results), ["CONFLICT", "won"])

    def test_expired_window_reclaim_is_atomic_across_connections(self):
        other = Store(self.db, epoch="test-epoch")
        self.addCleanup(other.close)
        clock = ["2030-01-01T00:00:00Z"]
        with patch('core.store.sqlite._now', side_effect=lambda: clock[0]):
            first = self.store.acquire_lease("r", "owner", "window", "2030-01-01T00:00:30Z")
            self.assert_code("CONFLICT", other.acquire_lease, "r", "owner", "window", "2030-01-01T00:01:00Z")
            clock[0] = "2030-01-01T00:00:30Z"
            barrier, results = threading.Barrier(2), []

            def acquire(store):
                barrier.wait()
                try:
                    results.append(store.acquire_lease("r", "owner", "window", "2030-01-01T00:01:00Z"))
                except StoreError as error:
                    results.append(error.code)

            threads = [threading.Thread(target=acquire, args=(store,)) for store in (self.store, other)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(5)
                self.assertFalse(thread.is_alive())
            winners = [result for result in results if isinstance(result, dict)]
            self.assertEqual((len(winners), results.count("CONFLICT")), (1, 1))
            self.assertEqual(winners[0]["generation"], first["generation"] + 1)
            self.assertNotEqual(winners[0]["lease_id"], first["lease_id"])
            self.assertFalse(self.store.lease_status("s", lease_id=first["lease_id"], generation=1,
                                                     principal="owner")["can_write"])

    def test_expired_window_can_be_reclaimed_by_same_or_different_principal(self):
        self.store.register_principal('second-owner', 'human', 'mac_signed')
        clock = ['2030-01-01T00:00:00Z']
        with patch('core.store.sqlite._now', side_effect=lambda: clock[0]):
            first = self.store.acquire_lease('r', 'owner', 'window', '2030-01-01T00:00:30Z')
            clock[0] = '2030-01-01T00:00:30Z'
            second = self.store.acquire_lease('r', 'owner', 'window', '2030-01-01T00:01:00Z')
            clock[0] = '2030-01-01T00:01:00Z'
            third = self.store.acquire_lease('r', 'second-owner', 'window', '2030-01-01T00:01:30Z')
            self.assertEqual([first['generation'], second['generation'], third['generation']], [1, 2, 3])
            self.assertFalse(self.store.lease_status('s', lease_id=second['lease_id'], generation=2,
                                                     principal='owner')['can_write'])
            self.assertTrue(self.store.lease_status('s', lease_id=third['lease_id'], generation=3,
                                                    principal='second-owner')['can_write'])

    def test_idempotency_replay_after_restart_and_changed_body(self):
        calls = []
        request = {"context": "choose", "options": ["yes", "no"]}
        def operation():
            calls.append(1)
            return 201, self.decision("idem")
        args = ("owner", "POST", "/v1/decisions", "key-1", request, operation)
        first = self.store.execute_idempotent(*args, created_at="2026-11-10T00:00:00Z")
        self.assertEqual(self.store.execute_idempotent(*args), first)
        self.reopen()
        self.assertEqual(self.store.execute_idempotent(*args), first)
        self.assertEqual(len(calls), 1)
        self.assert_code("IDEMPOTENCY_CONFLICT", self.store.execute_idempotent, "owner", "POST", "/v1/decisions", "key-1", {"changed": True}, operation)
        self.assertEqual(len(self.store.list_decisions()), 1)

    def test_concurrent_answer_requests_have_one_winner(self):
        self.decision()
        barrier = threading.Barrier(2)
        results = []
        def answer(key):
            barrier.wait()
            try:
                status, response = self.store.execute_idempotent(
                    "owner", "POST", "/v1/decisions/d/answer", key, {"answer": "yes"},
                    lambda: (200, self.store.answer_decision("d", "yes", "owner", "mac_signed")),
                )
                results.append((status, response["state"]))
            except StoreError as error:
                results.append(error.code)
        threads = [threading.Thread(target=answer, args=(key,)) for key in ("one", "two")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=5)
        self.assertEqual(sorted(results, key=str), [(200, "answered"), "CONFLICT"])
        self.assertEqual(self.store.get_decision("d")["answer"], "yes")

    def test_restart_retains_ledger_and_marks_active_unknown(self):
        self.store.transition_session("s", "idle")
        self.store.transition_session("s", "busy")
        self.store.append_message("s", self.message("m1"))
        self.decision("open")
        self.decision("answered")
        self.store.answer_decision("answered", "yes", "owner", "mac_signed")
        self.store.create_turn("active", "s")
        lease = self.store.acquire_lease("r", "owner", "terminal", "2099-01-01T00:00:00Z")
        self.reopen()
        recovered = self.store.recover_interrupted()
        self.assertEqual((recovered["sessions"], recovered["turns"], recovered["leases"]), (1, 1, 1))
        self.assertEqual(self.store.get_session("s")["state"], "unknown")
        self.assertEqual(self.store.get_turn("active")["state"], "unknown")
        self.assertEqual(self.store.list_messages("s")["items"][0]["body_ref"], self.ref)
        self.assertEqual(self.store.get_decision("open")["state"], "open")
        self.assertEqual(self.store.get_decision("answered")["answered_by"], "owner")
        status = self.store.lease_status("s", lease_id=lease["lease_id"], generation=lease["generation"])
        self.assertEqual((status["can_write"], status["generation"]), (False, 2))
        self.assertEqual(self.store._conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.reopen()
        self.assertEqual(self.store.get_turn("active")["state"], "unknown")

    def test_restart_marks_cancel_pending_unknown_without_replay(self):
        self.store.create_turn("active", "s")
        self.store.transition_turn("active", "cancel_pending")
        self.reopen()
        self.store.recover_interrupted()
        self.assertEqual(self.store.get_turn("active")["state"], "unknown")
        self.assert_code("TURN_STOP_UNCONFIRMED", self.store.create_turn, "next", "s")
        self.assertEqual(len(self.store.list_messages("s")["items"]), 0)


if __name__ == "__main__":
    unittest.main()
