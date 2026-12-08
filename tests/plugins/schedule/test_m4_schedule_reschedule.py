"""Rescheduling a persisted plan: the old slot stops, the new slot fires once."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger
from core.identity.bridge import runtime_directory
from core.store import StoreError
from core.store.schedule_rules import parse_utc
from core.testing import activate


SETUP = {"op": "m4", "cmd": "setup", "point": "19", "process_timezone": "UTC"}
OLD = "2026-11-22T16:05:00Z"      # 00:05 in Asia/Taipei, the slot before the change
NEW = "2026-11-22T16:20:00Z"      # 00:20 in Asia/Taipei, the slot after the change
UPDATE = {"kind": "daily", "schedule": "20 0 * * *", "timezone": "Asia/Taipei"}


class RescheduleTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / "data"
        self.config = Path(directory.name) / "test-config.json"
        self.config.write_text("{}")
        self.backend = self.store = None
        self.addCleanup(self.stop)
        self.start()

    def start(self):
        self.store = ledger(self.data)
        self.backend = Backend(self.store, self.data)
        self.mode = activate(self.config, {"ANPAI_TEST_MODE": "1"}, self.data)
        self.mode.backend = self.backend
        # The live service creates this with its fake connector; the clock file lives here.
        runtime_directory(self.data / "run" / "test")
        self.mode.m4.restore()
        self.backend.m3.start()

    def stop(self):
        if self.backend is not None:
            self.backend.close()
            self.backend = None
        if self.store is not None:
            self.store.close()
            self.store = None

    def restart(self):
        self.stop()
        self.start()

    def setup(self):
        self.assertEqual(self.mode.m4.handle(SETUP), {"fixture": {"plugin_id": "schedule"}})
        self.tick("2026-11-22T15:00:00Z")

    def tick(self, utc):
        self.assertEqual(self.mode.m4.handle({"op": "m4", "cmd": "clock", "utc": utc, "wake": False}),
                         {"process_timezone": "UTC"})
        self.assertEqual(self.mode.m4.handle({"op": "m4", "cmd": "settle"}), {"idle": True})

    def create(self, plan_id, schedule="5 0 * * *"):
        status, plan = self.backend.handle("post_schedule_plans", {}, {},
            {"id": plan_id, "kind": "daily", "schedule": schedule, "timezone": "Asia/Taipei"},
            {"Idempotency-Key": "create-" + plan_id})
        self.assertEqual(status, 201)
        return plan

    def update(self, plan_id, revision, body=UPDATE, *, headers=None, key=None):
        base = {"If-Match": '"%d"' % revision, "Idempotency-Key": key or "update-" + plan_id}
        base.update(headers or {})
        return self.backend.handle("patch_schedule_plan", {"id": plan_id}, {}, body, base)

    def read(self, plan_id):
        return self.backend.m3.plans.get(plan_id)

    def slots(self, plan_id):
        """Nominal UTC slots of this plan's schedule events, oldest first."""
        found = []
        for event in self.store.list_events()["items"]:
            if event["source"] != "schedule":
                continue
            body = json.loads(self.backend.intake.event_text(event))
            self.assertEqual(event["dedupe_key"], f"{body['plan_id']}:{body['nominal_utc']}")
            if body["plan_id"] == plan_id:
                found.append((body["nominal_utc"], body["kind"]))
        return sorted(found)

    def attempts(self, plan_id):
        return [(item["nominal_utc"], item["number"], item["result"])
                for item in self.backend.m3.plans.attempts_page(plan_id, None, 0, 50)["items"]]

    def test_update_is_window_only_validated_and_revision_checked(self):
        self.setup()
        self.create("probe")
        original = self.read("probe")
        changes = self.store._conn.total_changes
        invalid = (400, "INVALID_REQUEST")
        rejected = [
            ({"X-Anpai-Session": "fixture"}, UPDATE, (403, "FORBIDDEN")),
            ({"Idempotency-Key": ""}, UPDATE, invalid),
            ({"If-Match": ""}, UPDATE, invalid),
            ({"If-Match": "1"}, UPDATE, invalid),
            ({"If-Match": '"0"'}, UPDATE, invalid),
            ({}, UPDATE | {"id": "probe"}, invalid),
            ({}, UPDATE | {"revision": 1}, invalid),
            ({}, {key: value for key, value in UPDATE.items() if key != "timezone"}, invalid),
            ({}, UPDATE | {"schedule": "5 0 * *"}, invalid),
            ({}, UPDATE | {"schedule": "@daily"}, invalid),
            ({}, UPDATE | {"schedule": "60 0 * * *"}, invalid),
            ({}, UPDATE | {"timezone": "Not/AZone"}, invalid),
            ({}, UPDATE | {"timezone": "localtime"}, invalid),
            ({}, UPDATE | {"timezone": "utc"}, invalid),
            ({}, UPDATE | {"kind": "other"}, invalid),
        ]
        for headers, body, expected in rejected:
            with self.subTest(headers=headers, body=body), self.assertRaises(APIError) as error:
                self.update("probe", 1, body, headers=headers)
            self.assertEqual((error.exception.status, error.exception.code), expected)
        with self.assertRaises(APIError) as error:
            self.backend.handle("patch_schedule_plan", {"id": "bad:id"}, {}, UPDATE,
                                {"If-Match": '"1"', "Idempotency-Key": "bad"})
        self.assertEqual(error.exception.status, 400)
        self.assertEqual(self.store._conn.total_changes, changes)
        self.assertEqual(self.read("probe"), original)

        with self.assertRaises(APIError) as error:
            self.update("missing", 1)
        self.assertEqual(error.exception.status, 404)
        for stale in (2, 3):
            with self.subTest(revision=stale), self.assertRaises(APIError) as error:
                self.update("probe", stale)
            self.assertEqual((error.exception.status, error.exception.code), (409, "CONFLICT"))
        self.assertEqual(self.read("probe"), original)

        status, updated = self.update("probe", 1)
        self.assertEqual(status, 200)
        self.assertEqual(updated, original | {"schedule": "20 0 * * *", "revision": 2})
        self.assertEqual(self.backend.handle("get_schedule_plan", {"id": "probe"}, {}, None, {}),
                         (200, updated))
        self.assertEqual(self.backend.handle("get_schedule_plans", {}, {}, None, {})[1]["items"], [updated])
        # The same key, body and revision replay the first receipt; nothing moves twice.
        self.assertEqual(self.update("probe", 1), (200, updated))
        with self.assertRaises(APIError) as error:
            self.update("probe", 1, UPDATE | {"schedule": "25 0 * * *"})
        self.assertEqual((error.exception.status, error.exception.code), (409, "IDEMPOTENCY_CONFLICT"))
        with self.assertRaises(APIError) as error:
            self.update("probe", 1, key="another")
        self.assertEqual((error.exception.status, error.exception.code), (409, "CONFLICT"))
        self.assertEqual(self.read("probe"), updated)
        self.assertEqual(self.slots("probe"), [])

    def test_rescheduled_plan_fires_only_at_the_new_slot_after_restart(self):
        self.setup()
        self.create("probe")
        self.tick("2026-11-22T15:30:00Z")
        status, updated = self.update("probe", 1)
        self.assertEqual((status, updated["schedule"], updated["revision"]), (200, "20 0 * * *", 2))

        self.restart()
        self.assertEqual(self.backend.m3.schedule_override, parse_utc("2026-11-22T15:30:00Z"))
        self.assertEqual(self.read("probe"), updated)
        self.tick(OLD)
        self.assertEqual(self.slots("probe"), [])
        self.assertEqual(self.attempts("probe"), [])
        self.tick(NEW)
        self.assertEqual(self.slots("probe"), [(NEW, "daily")])
        self.assertEqual(self.attempts("probe"), [(NEW, 1, "confirmed")])
        self.tick(NEW)
        self.assertEqual(self.slots("probe"), [(NEW, "daily")])
        self.restart()
        self.tick(NEW)
        self.assertEqual(self.slots("probe"), [(NEW, "daily")])
        self.assertEqual(self.read("probe"), updated | {"last_confirmed_nominal_utc": NEW})

    def test_update_after_the_old_slot_fired_keeps_one_delivery_per_slot(self):
        self.setup()
        self.create("probe")
        self.tick(OLD)
        self.assertEqual(self.slots("probe"), [(OLD, "daily")])
        self.tick("2026-11-22T16:10:00Z")
        self.assertEqual(self.update("probe", 1)[1]["revision"], 2)
        self.tick(NEW)
        self.assertEqual(self.slots("probe"), [(OLD, "daily"), (NEW, "daily")])
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "confirmed"), (NEW, 1, "confirmed")])
        self.tick(OLD)
        self.assertEqual(self.slots("probe"), [(OLD, "daily"), (NEW, "daily")])
        self.restart()
        self.tick(NEW)
        self.assertEqual(self.slots("probe"), [(OLD, "daily"), (NEW, "daily")])
        self.assertEqual(self.read("probe")["last_confirmed_nominal_utc"], NEW)

    def test_update_during_the_old_slot_delivery_keeps_both_deliveries(self):
        self.setup()
        self.create("probe")
        emit = self.backend.m3.host.handlers["event.emit"]

        async def reschedule_mid_delivery(plugin_id, params, auth):
            # The old slot's RPC is in flight when the operator saves the change.
            self.assertEqual(self.update("probe", 1)[1]["revision"], 2)
            return await emit(plugin_id, params, auth)

        with patch.dict(self.backend.m3.host.handlers, {"event.emit": reschedule_mid_delivery}):
            self.tick(OLD)
        self.assertEqual(self.read("probe")["schedule"], "20 0 * * *")
        self.assertEqual(self.slots("probe"), [(OLD, "daily")])
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "confirmed")])
        self.tick(NEW)
        self.assertEqual(self.slots("probe"), [(OLD, "daily"), (NEW, "daily")])
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "confirmed"), (NEW, 1, "confirmed")])
        self.tick(OLD)
        self.assertEqual(self.slots("probe"), [(OLD, "daily"), (NEW, "daily")])

    def test_update_cancels_pending_retries_and_never_backfills_before_itself(self):
        self.setup()
        self.create("probe")
        self.create("late", "20 0 * * *")
        emit = self.backend.m3.host.handlers["event.emit"]

        async def refuse(plugin_id, params, auth):
            raise StoreError('FORBIDDEN')

        with patch.dict(self.backend.m3.host.handlers, {"event.emit": refuse}):
            self.assertEqual(self.mode.m4.handle({"op": "m4", "cmd": "clock", "utc": OLD, "wake": False}),
                             {"process_timezone": "UTC"})
            self.assertEqual(self.mode.m4.handle({"op": "m4", "cmd": "settle"}), {"idle": False})
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "failed")])
        self.assertEqual(self.slots("probe"), [])

        # Both plans change between the failed 00:05 and its 00:06 retry. That retry
        # is dropped with the definition it belonged to, and 00:05 under "late"'s
        # new rule is before the change itself, so neither plan backfills it.
        self.tick("2026-11-22T16:05:30Z")
        self.assertEqual(self.update("probe", 1)[1]["revision"], 2)
        self.assertEqual(self.update("late", 1, UPDATE | {"schedule": "5 0 * * *"})[1]["revision"], 2)
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "failed")])
        self.tick("2026-11-22T16:07:00Z")
        self.assertEqual(self.slots("probe"), [])
        self.assertEqual(self.slots("late"), [])
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "failed")])
        self.tick("2026-11-22T16:08:00Z")
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "failed")])

        self.tick(NEW)
        self.assertEqual(self.slots("probe"), [(NEW, "daily")])
        self.assertEqual(self.slots("late"), [])
        next_day = "2026-11-23T16:05:00Z"
        self.tick(next_day)
        self.assertEqual(self.slots("late"), [(next_day, "daily")])
        self.assertEqual(self.slots("probe"), [(NEW, "daily")])
        self.tick("2026-11-23T16:20:00Z")
        self.assertEqual(self.slots("probe"), [(NEW, "daily"), ("2026-11-23T16:20:00Z", "daily")])

    def attempts_page(self, plan_id):
        return self.backend.handle("get_schedule_attempts", {"id": plan_id}, {}, None, {})[1]["items"]

    def test_failed_old_delivery_settles_under_its_own_revision_and_is_never_retried(self):
        self.setup()
        self.create("probe")
        emit = self.backend.m3.host.handlers["event.emit"]

        async def change_then_fail(plugin_id, params, auth):
            # 00:05 was claimed under revision 1. At 00:05:30 the plan changes to a
            # rule that also contains 00:05, then the claimed delivery fails.
            self.backend.m3.schedule_override = parse_utc("2026-11-22T16:05:30Z")
            self.assertEqual(self.update("probe", 1, UPDATE | {"kind": "weekly", "schedule": "5 0 * * *"})[1]
                             ["revision"], 2)
            raise StoreError('FORBIDDEN')

        with patch.dict(self.backend.m3.host.handlers, {"event.emit": change_then_fail}):
            self.assertEqual(self.mode.m4.handle({"op": "m4", "cmd": "clock", "utc": OLD, "wake": False}),
                             {"process_timezone": "UTC"})
            self.assertEqual(self.mode.m4.handle({"op": "m4", "cmd": "settle"}), {"idle": False})
        self.assertEqual(self.slots("probe"), [])
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "failed")])

        # The retry time of the discarded definition passes: nothing is rebuilt
        # from the newer definition for the old slot.
        self.restart()
        self.tick("2026-11-22T16:06:30Z")
        self.assertEqual(self.slots("probe"), [])
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "failed")])
        self.assertIsNone(self.read("probe")["last_confirmed_nominal_utc"])
        self.tick(NEW)
        self.assertEqual(self.slots("probe"), [])

        # The record keeps the attempt and says why no retry followed.
        record, = self.attempts_page("probe")
        self.assertEqual({key: record[key] for key in ("plan_id", "nominal_utc", "number", "result", "event_id")},
                         {"plan_id": "probe", "nominal_utc": OLD, "number": 1, "result": "failed",
                          "event_id": None})
        self.assertEqual(record.get("retry_dropped"), "PLAN_CHANGED")

        # The changed definition fires on its own next 00:05, once.
        next_day = "2026-11-23T16:05:00Z"
        self.tick(next_day)
        self.assertEqual(self.slots("probe"), [(next_day, "weekly")])
        self.assertEqual(self.read("probe")["last_confirmed_nominal_utc"], next_day)
        self.tick(next_day)
        self.assertEqual(self.slots("probe"), [(next_day, "weekly")])
        later, = [item for item in self.attempts_page("probe") if item["nominal_utc"] == next_day]
        self.assertNotIn("retry_dropped", later)

    def rewind_case(self, restart):
        """00:20 scanned through 00:10, clock back to 00:02, change to 00:05, on to 00:10."""
        self.setup()
        self.create("probe", "20 0 * * *")
        self.tick("2026-11-22T16:10:00Z")
        self.assertEqual((self.slots("probe"), self.attempts("probe")), ([], []))
        self.tick("2026-11-22T16:02:00Z")
        self.assertEqual(self.update("probe", 1, UPDATE | {"schedule": "5 0 * * *"})[1]["revision"], 2)
        if restart:
            self.restart()
            self.assertEqual(self.backend.m3.schedule_override, parse_utc("2026-11-22T16:02:00Z"))
        self.tick("2026-11-22T16:04:00Z")
        self.assertEqual(self.slots("probe"), [])
        self.tick("2026-11-22T16:10:00Z")
        self.assertEqual(self.slots("probe"), [(OLD, "daily")])
        self.assertEqual(self.attempts("probe"), [(OLD, 1, "confirmed")])
        # The new definition's own scan progress still holds under another rewind.
        self.tick("2026-11-22T16:02:00Z")
        self.tick("2026-11-22T16:10:00Z")
        self.assertEqual(self.slots("probe"), [(OLD, "daily")])
        self.tick(NEW)
        self.assertEqual(self.slots("probe"), [(OLD, "daily")])

    def test_change_during_a_clock_rewind_fires_the_new_slot(self):
        self.rewind_case(restart=False)

    def test_change_during_a_clock_rewind_fires_the_new_slot_after_a_restart(self):
        self.rewind_case(restart=True)


if __name__ == "__main__":
    unittest.main()
