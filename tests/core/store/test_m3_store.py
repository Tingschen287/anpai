import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core.store import Store, StoreError


SCHEMA = Path(__file__).resolve().parents[3] / "contracts" / "store.sql"


class M3StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ledger.sqlite"
        self.store = Store(self.path, epoch="test")
        self.ref = {"path": "content/1", "sha256": hashlib.sha256(b"body").hexdigest()}
        self.store.create_bot("lead", "Lead", {})
        self.store.create_session("s", "lead", "claude", "event", "/work")
        self.store.register_principal("owner", "human", "mac_signed")
        self.store.put_content(self.ref["sha256"], self.ref["path"], "owner", principals=["owner"])
        self.store.append_message("s", {"mid": "m", "thread": "s", "from": "owner", "to": "lead",
                                        "kind": "notice", "trust": "external", "hop": 0, "body_ref": self.ref})

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def reopen(self):
        self.store.close()
        self.store = Store(self.path, epoch="test")

    def event(self, event_id="e", key="key"):
        return self.store.record_event(event_id, "ding", "sender", self.ref, key, "external")

    def parallel(self, worker, count=8):
        barrier = threading.Barrier(count)

        def run(index):
            with Store(self.path, epoch="test") as other:
                barrier.wait(timeout=10)
                return worker(other, index)

        with ThreadPoolExecutor(max_workers=count) as pool:
            return list(pool.map(run, range(count)))

    def test_upgrade_populated_m2_database_in_place(self):
        old_path = Path(self.tmp.name) / "m2.sqlite"
        with sqlite3.connect(old_path) as db:
            db.executescript(SCHEMA.read_text(encoding="utf-8"))
            db.execute("INSERT INTO bots VALUES('old','Before',1,'{}')")
            db.execute("INSERT INTO bot_versions VALUES('old',1,?,?)", ("a" * 64, "2026-11-09T00:00:00Z"))
            db.execute("INSERT INTO plugins VALUES('old-plugin',?,1)", ("b" * 64,))
            db.execute("INSERT INTO grants VALUES('old-plugin','event.emit')")
            db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)", (
                "old-event", "old-source", "sender", json.dumps(self.ref), "old-key", "external",
                None, None, "2026-11-09T00:00:00Z"))
        with Store(old_path, epoch="test") as upgraded:
            self.assertEqual(upgraded.get_bot("old")["name"], "Before")
            self.assertEqual(upgraded.get_event("old-event")["raw_ref"], self.ref)
            access = upgraded.get_plugin_access("old-plugin")
            self.assertEqual(access["grants"], ["event.emit"])
            self.assertIsNone(access["declared_permissions"])
            with self.assertRaises(StoreError):
                upgraded.register_plugin("old-plugin", "b" * 64, declared_permissions=["tasks.project"])
            self.assertEqual(upgraded.get_plugin_access("old-plugin"), access)
            upgraded.register_plugin("old-plugin", "b" * 64, declared_permissions=["event.emit"])
            self.assertEqual(upgraded._conn.execute("PRAGMA user_version").fetchone()[0], 3)
            self.assertEqual(upgraded._conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        with Store(old_path, epoch="test") as upgraded_again:
            self.assertEqual(upgraded_again.get_event("old-event")["source"], "old-source")

    def test_rejects_bad_old_migration_metadata_without_modification(self):
        old_path = Path(self.tmp.name) / "bad-m2.sqlite"
        with sqlite3.connect(old_path) as db:
            db.executescript(SCHEMA.read_text(encoding="utf-8"))
            db.execute("UPDATE schema_migrations SET checksum='unexpected' WHERE version=1")
        with self.assertRaises(StoreError):
            Store(old_path)
        with sqlite3.connect(old_path) as db:
            self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual(db.execute("SELECT checksum FROM schema_migrations WHERE version=1").fetchone()[0], "unexpected")

    def test_event_dedupe_concurrent_replay_and_different_content(self):
        results = self.parallel(lambda s, i: s.record_event(f"e{i}", "ding", "sender", self.ref, "same", "external"))
        self.assertEqual(len({item["id"] for item in results}), 1)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM events").fetchone()[0], 1)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM stream_events WHERE type='event.received'").fetchone()[0], 1)
        changed = dict(self.ref, sha256=hashlib.sha256(b"other").hexdigest())
        with self.assertRaises(StoreError) as caught:
            self.store.record_event("other", "ding", "sender", changed, "same", "external")
        self.assertEqual(caught.exception.code, "CONFLICT")
        self.reopen()
        self.assertEqual(self.store.get_event(results[0]["id"])["raw_ref"], self.ref)

    def test_source_context_is_opaque_durable_and_part_of_dedupe(self):
        def event(e, group="g", source="ding", **extra):
            return self.store.record_event(e, source, "sender", self.ref, e, "external",
                                           group_id=group, thread_id="t", **extra)
        first = event("first", received_at="2026-11-10T23:59:00Z")
        later = event("later", received_at="2026-11-11T00:01:00Z")
        thread = self.store.event_thread("first")
        self.assertEqual(self.store.event_thread("later"), thread)
        self.assertEqual(thread[1], first["received_at"])
        self.assertEqual(later["group_id"], "g")
        self.assertNotEqual(self.store.event_thread(event("group", group="other")["id"])[0], thread[0])
        self.assertNotEqual(self.store.event_thread(event("source", source="other")["id"])[0], thread[0])
        with self.assertRaises(StoreError):
            event("first", group="changed")
        with self.assertRaises(StoreError):
            event("long", group="x" * 257)
        self.event("plain", "plain")
        self.assertNotIn("thread_id", self.store.get_event("plain"))
        self.assertEqual(self.store.event_thread("plain")[0], "event-plain")
        self.reopen()
        self.assertEqual(self.store.event_thread("later"), thread)

    def test_reset_is_durable_audited_and_blocks_unknown_usage(self):
        self.event()
        charge = {"scope": "global", "key": "*", "metric": "wakeups", "period": "day", "timezone": "UTC",
                  "window_start": "2026-11-10T00:00:00Z", "maximum": 0, "amount": 1}
        self.assertFalse(self.store.commit_event_quota("e", "trip", [charge])["accepted"])
        self.store.configure_limits({("global", "wakeups"): 2})
        self.assertTrue(self.store.list_limits()[0]["tripped"])
        audit = self.store.reset_limits("global", "*", {"wakeups": 2}, "owner")
        self.assertEqual(audit["principal"], "owner")
        self.assertTrue(audit["before"][0]["tripped"])
        self.assertEqual(audit["limits"][0]["maximum"], 2)
        self.reopen()
        saved = self.store._conn.execute("SELECT response FROM idempotency WHERE principal='@anpai-limits'").fetchone()
        self.assertEqual(json.loads(saved["response"]), audit)
        with self.assertRaises(StoreError):
            self.store.reset_limits("global", "*", {"wakeups": 2}, "owner")
        self.store.record_event_usage("e", "unknown", [{**charge, "amount": None}])
        self.store.commit_event_quota("e", "trip-again", [{**charge, "maximum": 2, "amount": 3}])
        with self.assertRaises(StoreError) as caught:
            self.store.reset_limits("global", "*", {"wakeups": 2}, "owner")
        self.assertEqual(caught.exception.code, "CONFLICT")
        self.assertTrue(self.store.list_limits()[0]["tripped"])

    def test_event_and_stream_are_rolled_back_together(self):
        self.store._conn.execute("CREATE TRIGGER fail_stream BEFORE INSERT ON stream_events BEGIN SELECT RAISE(ABORT,'CONFLICT'); END")
        with self.assertRaises(StoreError):
            self.event()
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM events").fetchone()[0], 0)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM stream_events").fetchone()[0], 0)
        self.store._conn.execute("DROP TRIGGER fail_stream")
        self.event()
        self.reopen()
        self.assertEqual(self.store.get_event("e")["id"], "e")

    def test_route_and_draft_with_stream_and_restart(self):
        self.event()
        self.store.set_event_processing("e", {"stage": "triaged", "status": "pending"},
                                        triage={"category": "notice", "urgency": "low", "summary": "hello"})
        links = [{"bot_id": "lead", "session_id": "s", "message_id": "m"}]
        self.store.route_event("e", "wake", links=links)
        self.store.route_event("e", "wake", links=links)
        args = ("e", "a", "owner", {"kind": "core"}, "reply", {"text": "draft"})
        kwargs = dict(effect="external", outcome="allow", status="shadowed", shadow=True, output_ref=self.ref)
        self.store.save_event_draft(*args, **kwargs)
        self.store.save_event_draft(*args, **kwargs)
        self.reopen()
        event = self.store.get_event("e")
        self.assertEqual(event["route"], "wake")
        self.assertEqual(event["triage"]["summary"], "hello")
        self.assertTrue(any(link.get("action_id") == "a" for link in event["links"]))
        self.assertTrue(any(link.get("message_id") == "m" for link in event["links"]))
        invocation = self.store.get_action_invocation("a")
        self.assertEqual(invocation["status"], "shadowed")
        self.assertEqual(invocation["output_ref"], self.ref)
        self.assertEqual(len(invocation["checks"]), 1)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM action_invocations").fetchone()[0], 1)
        updates = [x for x in self.store.stream_events(limit=100)["items"] if x["type"] == "event.received"]
        self.assertEqual(updates[-1]["data"], event)

    def test_route_and_draft_failure_roll_back_everything(self):
        self.event()
        before = self.store.get_event("e")
        self.store._conn.execute("CREATE TRIGGER fail_stream BEFORE INSERT ON stream_events BEGIN SELECT RAISE(ABORT,'CONFLICT'); END")
        with self.assertRaises(StoreError):
            self.store.route_event("e", "wake", links=[{"bot_id": "lead"}])
        with self.assertRaises(StoreError):
            self.store.save_event_draft("e", "a", "owner", {"kind": "core"}, "reply", {}, effect="external",
                                        outcome="allow", status="shadowed", shadow=True, output_ref=self.ref)
        self.assertEqual(self.store.get_event("e"), before)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM action_invocations").fetchone()[0], 0)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM action_gate_checks").fetchone()[0], 0)

    def test_concurrent_route_and_draft_only_create_once(self):
        self.event()
        links = [{"bot_id": "lead"}]
        self.parallel(lambda s, _: s.route_event("e", "wake", links=links))
        def draft(s, _):
            return s.save_event_draft("e", "a", "owner", {"kind": "core"}, "reply", {}, effect="external",
                                      outcome="allow", status="shadowed", shadow=True, output_ref=self.ref)
        self.parallel(draft)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM action_invocations").fetchone()[0], 1)
        self.assertEqual(self.store._conn.execute("SELECT count(*) FROM action_gate_checks").fetchone()[0], 1)

    def test_concurrent_quota_and_replay_are_atomic(self):
        for i in range(8):
            self.event(f"e{i}", f"key{i}")
        charges = [{"scope": "global", "key": "*", "metric": "wakeups", "period": "day", "timezone": "UTC",
                    "window_start": "2026-11-10T00:00:00Z", "maximum": 1, "amount": 1}]
        results = self.parallel(lambda s, i: s.commit_event_quota(f"e{i}", "wake", charges))
        self.assertEqual(sum(item["accepted"] for item in results), 1)
        winner = next(i for i, item in enumerate(results) if item["accepted"])
        self.reopen()
        self.assertEqual(self.store.commit_event_quota(f"e{winner}", "wake", charges), results[winner])
        self.assertEqual(self.store._conn.execute("SELECT used FROM limits WHERE scope='global'").fetchone()[0], 1)
        with self.assertRaises(StoreError):
            self.store.commit_event_quota(f"e{winner}", "wake", [dict(charges[0], amount=2)])

    def test_quota_rejection_and_failed_publish_never_partially_charge(self):
        self.event()
        charges = [
            {"scope": "bot", "key": "lead", "metric": "runs", "period": "day", "timezone": "UTC",
             "window_start": "2026-11-10T00:00:00Z", "maximum": 2, "amount": 1},
            {"scope": "global", "key": "*", "metric": "runs", "period": "day", "timezone": "UTC",
             "window_start": "2026-11-10T00:00:00Z", "maximum": 0, "amount": 1},
        ]
        before = self.store.get_event("e")
        self.store._conn.execute("CREATE TRIGGER fail_stream BEFORE INSERT ON stream_events BEGIN SELECT RAISE(ABORT,'CONFLICT'); END")
        with self.assertRaises(StoreError):
            self.store.commit_event_quota("e", "wake", charges)
        self.assertEqual(self.store.get_event("e"), before)
        self.assertEqual(self.store.list_limits(), [])
        self.store._conn.execute("DROP TRIGGER fail_stream")
        result = self.store.commit_event_quota("e", "wake", charges)
        self.assertFalse(result["accepted"])
        self.assertEqual([row["used"] for row in result["limits"]], [0, 0])
        self.assertEqual(self.store.get_event("e")["processing"]["status"], "limited")
        self.assertIn("limit.tripped", [item["type"] for item in self.store.stream_events(limit=100)["items"]])
        self.reopen()
        self.assertEqual(self.store.commit_event_quota("e", "wake", charges), result)

    def test_route_admission_is_single_and_rolls_back_quota_on_failure(self):
        self.event()
        charges = [{"scope": "global", "key": "*", "metric": "wakeups", "period": "day", "timezone": "UTC",
                    "window_start": "2026-11-10T00:00:00Z", "maximum": 8, "amount": 1}]
        with self.assertRaises(StoreError):
            self.store.admit_event_route("e", "bad", charges, "wake", links=[{"bot_id": "missing"}])
        self.assertEqual(self.store.list_limits(), [])
        self.assertIsNone(self.store.get_event("e")["route"])

        def admit(s, i):
            try:
                return s.admit_event_route("e", f"attempt-{i}", charges, "wake", links=[{"bot_id": "lead"}])
            except StoreError as error:
                return error.code

        outcomes = self.parallel(admit)
        self.assertTrue(any(isinstance(item, dict) and item["quota"]["accepted"] for item in outcomes))
        self.assertEqual(self.store.list_limits()[0]["used"], 1)
        self.assertEqual(self.store.get_event("e")["route"], "wake")
        self.reopen()
        self.assertEqual(self.store.list_limits()[0]["used"], 1)

    def test_event_processing_cannot_erase_triage_or_go_back(self):
        self.event()
        triage = {"category": "notice", "urgency": "low", "summary": "hello"}
        self.store.set_event_processing("e", {"stage": "triaged", "status": "processing"}, triage=triage)
        with self.assertRaises(StoreError):
            self.store.set_event_processing("e", {"stage": "received", "status": "failed"})
        with self.assertRaises(StoreError):
            self.store.set_event_processing("e", {"stage": "triaged", "status": "failed"}, triage=None)
        self.assertEqual(self.store.get_event("e")["triage"], triage)

    def test_denied_admission_replays_and_can_recover_in_new_window(self):
        self.event()
        charge = {"scope": "source", "key": "ding", "metric": "wakeups", "period": "day", "timezone": "UTC",
                  "window_start": "2026-11-10T00:00:00Z", "maximum": 0, "amount": 1}
        denied = self.store.admit_event_route("e", "first", [charge], "wake")
        self.assertFalse(denied["quota"]["accepted"])
        self.reopen()
        self.assertEqual(self.store.admit_event_route("e", "first", [charge], "wake"), denied)
        next_day = dict(charge, window_start="2026-11-11T00:00:00Z", maximum=1)
        accepted = self.store.admit_event_route("e", "second", [next_day], "wake",
                                                processing={"stage": "routed", "status": "recovered"})
        self.assertTrue(accepted["quota"]["accepted"])
        self.assertEqual(accepted["event"]["processing"]["status"], "recovered")

    def test_snapshot_history_and_plugin_runtime_survive_restart(self):
        self.event()
        self.store.save_event_draft("e", "a", "owner", {"kind": "core"}, "reply", {}, effect="external",
                                    outcome="allow", status="shadowed", shadow=True, output_ref=self.ref)
        self.event("e2", "key2")
        self.store.save_event_draft("e2", "a2", "owner", {"kind": "core"}, "reply", {}, effect="external",
                                    outcome="allow", status="shadowed", shadow=True, output_ref=self.ref)
        self.store.register_plugin("plugin", "f" * 64)
        self.store.set_plugin_runtime("plugin", "crashed", reason="exit")
        snapshot = self.store.event_snapshot()
        self.assertEqual(snapshot["events"][0], self.store.get_event("e"))
        self.store.set_event_processing("e", {"stage": "received", "status": "processing"})
        updates = self.store.stream_events(after=snapshot["high_watermark"])["items"]
        self.assertEqual(updates[-1]["data"]["processing"]["status"], "processing")
        self.reopen()
        history = self.store.list_action_invocations(event_id="e", limit=1)
        self.assertEqual([item["id"] for item in history["items"]], ["a"])
        self.assertIsNone(history["next_after"])
        first = self.store.list_action_invocations(limit=1)
        second = self.store.list_action_invocations(after=first["next_after"], limit=1)
        self.assertEqual([first["items"][0]["id"], second["items"][0]["id"]], ["a", "a2"])
        self.assertIsNone(second["next_after"])
        self.assertEqual(self.store.get_plugin_runtime("plugin"), {"state": "crashed", "reason": "exit"})

    def test_plugin_grants_and_enabled_are_atomic_and_revision_guarded(self):
        self.store.register_plugin("plugin", "f" * 64, declared_permissions=["event.emit", "tasks.project"])
        initial = self.store.get_plugin_access("plugin")
        self.assertEqual(initial["grants"], [])
        with self.assertRaises(StoreError):
            self.store.update_plugin_access("plugin", expected_revision=initial["revision"], grants=["undeclared"])
        self.assertEqual(self.store.get_plugin_access("plugin"), initial)

        def update(s, _):
            try:
                return s.update_plugin_access("plugin", expected_revision=initial["revision"],
                                              enabled=False, grants=["event.emit"])
            except StoreError as error:
                return error.code

        outcomes = self.parallel(update)
        self.assertEqual(sum(isinstance(item, dict) for item in outcomes), 1)
        self.assertTrue(all(isinstance(item, dict) or item == "CONFLICT" for item in outcomes))
        self.reopen()
        access = self.store.get_plugin_access("plugin")
        self.assertFalse(access["enabled"])
        self.assertEqual(access["grants"], ["event.emit"])
        self.assertEqual(access["revision"], initial["revision"] + 1)


if __name__ == "__main__":
    unittest.main()
