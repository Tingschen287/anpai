import hashlib
import json
import sqlite3
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from core.store import Store, StoreError


class EventUsageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "ledger.sqlite"
        self.store = Store(self.path, epoch="usage")
        self.addCleanup(lambda: self.store.close())
        self.ref = {"path": "content/body", "sha256": hashlib.sha256(b"body").hexdigest()}
        self.store.register_principal("owner", "human", "mac_signed")
        self.store.put_content(self.ref["sha256"], self.ref["path"], "owner", principals=["owner"])
        self.event("e")

    def event(self, event_id):
        return self.store.record_event(event_id, "ding", "sender", self.ref, event_id, "external")

    def charges(self, amount, maximum=5):
        common = {"metric": "tokens", "period": "day", "timezone": "UTC",
                  "window_start": "2026-11-10T00:00:00Z", "maximum": maximum, "amount": amount}
        return [{**common, "scope": "bot", "key": "lead"},
                {**common, "scope": "global", "key": "*"}]

    def report(self, execution_id, amount, maximum=5):
        return self.store.record_event_usage("e", execution_id, self.charges(amount, maximum))

    def trips(self):
        return [item["data"] for item in self.store.stream_events(limit=100)["items"]
                if item["type"] == "limit.tripped"]

    def reopen(self):
        self.store.close()
        self.store = Store(self.path, epoch="usage")

    def parallel(self, worker, count=8):
        barrier = threading.Barrier(count)

        def run(index):
            with Store(self.path, epoch="usage") as store:
                barrier.wait(timeout=10)
                return worker(store, index)

        with ThreadPoolExecutor(max_workers=count) as pool:
            return list(pool.map(run, range(count)))

    def test_overage_is_recorded_and_both_admission_paths_still_deny(self):
        before = self.store.get_event("e")
        self.report("first", 3)
        result = self.report("overage", 4)
        self.assertNotIn("accepted", result)
        self.assertEqual([row["used"] for row in result["limits"]], [7, 7])
        self.assertTrue(all(row["tripped"] for row in result["limits"]))
        self.assertEqual([row["used"] for row in self.trips()], [7, 7])
        self.assertEqual(self.store.get_event("e"), before)
        self.event("next")
        denied = self.store.admit_event_route("next", "wake", self.charges(1), "wake")
        self.assertFalse(denied["quota"]["accepted"])
        self.assertIsNone(denied["event"]["route"])
        self.assertFalse(self.store.commit_event_quota("next", "quota", self.charges(1))["accepted"])
        self.assertEqual([row["used"] for row in self.store.list_limits()], [7, 7])

    def test_already_tripped_buckets_accept_actual_usage_and_remain_tripped(self):
        self.assertFalse(self.store.commit_event_quota("e", "deny", self.charges(6))["accepted"])
        self.assertEqual(len(self.trips()), 2)
        result = self.report("spent", 2)
        self.assertEqual([row["used"] for row in result["limits"]], [2, 2])
        self.assertTrue(all(row["tripped"] for row in result["limits"]))
        self.report("more-spent", 8)
        self.assertEqual([row["used"] for row in self.store.list_limits()], [10, 10])
        self.assertEqual(len(self.trips()), 2)

    def test_replay_is_stable_after_later_reports_and_restart(self):
        first = self.report("exec", 7)
        self.report("later", 2)
        reports = self.store.list_event_usage("e")
        self.reopen()
        self.assertEqual(self.store.list_event_usage("e"), reports)
        self.assertEqual(self.report("exec", 7), first)
        self.assertEqual([row["used"] for row in self.store.list_limits()], [9, 9])
        self.assertEqual(len(self.trips()), 2)
        with self.assertRaises(StoreError) as caught:
            self.report("exec", 8)
        self.assertEqual(caught.exception.code, "CONFLICT")
        self.event("other")
        with self.assertRaises(StoreError):
            self.store.record_event_usage("other", "exec", self.charges(7))
        self.assertEqual(self.store.list_event_usage("other"), [])

    def test_concurrent_distinct_reports_add_every_execution_once(self):
        results = self.parallel(lambda store, i: store.record_event_usage("e", f"exec-{i}", self.charges(i + 1)))
        self.assertEqual(len(results), 8)
        self.assertEqual([row["used"] for row in self.store.list_limits()], [36, 36])
        self.assertTrue(all(row["tripped"] for row in self.store.list_limits()))
        self.assertEqual(len(self.store.list_event_usage("e")), 8)
        self.assertEqual(len(self.trips()), 2)

    def test_concurrent_replay_does_not_double_count(self):
        results = self.parallel(lambda store, i: store.record_event_usage("e", "same-exec", self.charges(9)))
        self.assertTrue(all(result == results[0] for result in results))
        self.assertEqual([row["used"] for row in self.store.list_limits()], [9, 9])
        self.assertEqual(len(self.store.list_event_usage("e")), 1)
        self.assertEqual(len(self.trips()), 2)

    def test_unknown_is_null_queryable_and_never_added_to_totals(self):
        unknown = self.report("unknown", None)
        self.assertTrue(all(row["amount"] is None and row["unknown"] for row in unknown["charges"]))
        self.assertEqual([row["used"] for row in unknown["limits"]], [0, 0])
        self.assertFalse(any(row["tripped"] for row in unknown["limits"]))
        mixed = self.charges(None)
        mixed[0]["amount"] = 3
        result = self.store.record_event_usage("e", "partial", mixed)
        self.assertFalse(result["charges"][0]["unknown"])
        self.assertTrue(result["charges"][1]["unknown"])
        self.assertEqual([row["used"] for row in result["limits"]], [3, 0])
        self.reopen()
        reports = self.store.list_event_usage("e")
        self.assertEqual(len(reports), 2)
        self.assertEqual(reports[0], unknown)
        with self.assertRaises(StoreError):
            self.report("unknown", 0)
        self.assertEqual(self.report("unknown", None), unknown)

    def test_unknown_report_against_tripped_bucket_preserves_latch(self):
        self.report("known", 7)
        self.report("unknown", None)
        self.assertEqual([row["used"] for row in self.store.list_limits()], [7, 7])
        self.assertTrue(all(row["tripped"] for row in self.store.list_limits()))
        self.assertEqual(len(self.trips()), 2)

    def test_known_zero_and_exact_maximum_are_distinct_from_unknown(self):
        zero = self.report("zero", 0)
        self.assertTrue(all(row["amount"] == 0 and not row["unknown"] for row in zero["charges"]))
        self.assertFalse(any(row["tripped"] for row in zero["limits"]))
        self.report("at-maximum", 5)
        self.assertTrue(all(row["tripped"] for row in self.store.list_limits()))
        self.assertEqual(len(self.trips()), 2)

    def test_stream_failure_rolls_back_usage_all_buckets_and_trip(self):
        self.report("before", 2)
        self.store._conn.execute("CREATE TRIGGER fail_stream BEFORE INSERT ON stream_events BEGIN SELECT RAISE(ABORT,'CONFLICT'); END")
        with self.assertRaises(StoreError):
            self.report("retry", 6)
        self.assertEqual([row["used"] for row in self.store.list_limits()], [2, 2])
        self.assertFalse(any(row["tripped"] for row in self.store.list_limits()))
        self.assertEqual(len(self.store.list_event_usage("e")), 1)
        self.store._conn.execute("DROP TRIGGER fail_stream")
        self.report("retry", 6)
        self.assertEqual([row["used"] for row in self.store.list_limits()], [8, 8])

    def test_report_persistence_failure_rolls_back_increments_and_stream(self):
        self.store._conn.execute("CREATE TRIGGER fail_report BEFORE INSERT ON event_operations WHEN NEW.kind='usage' BEGIN SELECT RAISE(ABORT,'CONFLICT'); END")
        with self.assertRaises(StoreError):
            self.report("retry", 6)
        self.assertEqual(self.store.list_limits(), [])
        self.assertEqual(self.trips(), [])
        self.assertEqual(self.store.list_event_usage("e"), [])

    def test_changed_maximum_still_records_usage_without_changing_admission(self):
        self.report("before", 2)
        charges = self.charges(6)
        charges[1]["maximum"] = 10
        report = self.store.record_event_usage("e", "changed-maximum", charges)
        self.assertEqual([row["maximum"] for row in report["limits"]], [5, 5])
        self.assertEqual([row["used"] for row in report["limits"]], [8, 8])
        self.assertTrue(all(row["tripped"] for row in report["limits"]))
        self.assertEqual(report["charges"][1]["maximum"], 10)
        self.reopen()
        self.assertEqual(self.store.record_event_usage("e", "changed-maximum", charges), report)
        self.event("next")
        self.assertFalse(self.store.admit_event_route("next", "wake", self.charges(1), "wake")["quota"]["accepted"])
        with self.assertRaises(StoreError):
            self.store.admit_event_route("next", "new-config", self.charges(1, 10), "wake")

    def test_invalid_reports_do_not_write(self):
        bad = [[], self.charges(-1), self.charges(True), self.charges(1.5), self.charges("unknown"),
               self.charges(2**63), self.charges(1, -1), self.charges(1, True),
               [self.charges(1)[0]] * 2, [{**self.charges(1)[0], "extra": 1}]]
        for charges in bad:
            with self.subTest(charges=charges), self.assertRaises(StoreError):
                self.store.record_event_usage("e", "invalid", charges)
        with self.assertRaises(StoreError):
            self.store.record_event_usage("missing", "exec", self.charges(1))
        with self.assertRaises(StoreError):
            self.store.record_event_usage("e", "", self.charges(1))
        self.assertEqual(self.store.list_event_usage("e"), [])
        self.assertEqual(self.store.list_limits(), [])

    def test_m2_upgrade_supports_usage_and_preserves_existing_totals(self):
        path = Path(self.tmp.name) / "m2.sqlite"
        schema = Path(__file__).resolve().parents[3] / "contracts" / "store.sql"
        with sqlite3.connect(path) as db:
            db.executescript(schema.read_text(encoding="utf-8"))
            db.execute("INSERT INTO events VALUES(?,?,?,?,?,?,?,?,?)", (
                "old", "ding", "sender", json.dumps(self.ref), "old", "external", None, None, "2026-11-09T00:00:00Z"))
            for charge in self.charges(1):
                db.execute("INSERT INTO limits VALUES(?,?,?,?,?,?,?,?,?)", (
                    *(charge[key] for key in ("scope", "key", "metric", "period", "timezone", "window_start")), 5, 4, 0))
        with Store(path, epoch="usage") as upgraded:
            upgraded.record_event_usage("old", "m2-exec", self.charges(3))
            self.assertEqual([row["used"] for row in upgraded.list_limits()], [7, 7])
            self.assertTrue(all(row["tripped"] for row in upgraded.list_limits()))
            self.assertEqual(upgraded._conn.execute("PRAGMA foreign_key_check").fetchall(), [])
        with Store(path, epoch="usage") as restarted:
            self.assertEqual(len(restarted.list_event_usage("old")), 1)
            self.assertIsNone(restarted.get_event("old")["route"])
            self.assertEqual(restarted.record_event_usage("old", "m2-exec", self.charges(3))["limits"], restarted.list_limits())
        backups = list(path.parent.glob("m2.sqlite.v1-*.backup"))
        self.assertEqual(len(backups), 1)
        with sqlite3.connect(backups[0]) as backup:
            self.assertEqual(backup.execute("PRAGMA user_version").fetchone()[0], 1)
            self.assertEqual([row[0] for row in backup.execute("SELECT used FROM limits")], [4, 4])


if __name__ == "__main__":
    unittest.main()
