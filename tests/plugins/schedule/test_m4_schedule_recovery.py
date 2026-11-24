import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from core.backend import Backend, ledger
from core.store.schedule_rules import Plan, parse_utc
from core.testing import activate


SETUP = {
    "op": "m4", "cmd": "setup", "point": "13", "process_timezone": "UTC",
    "schedules": {"A": "5 * * * *", "B": "15 * * * *"}, "timezone": "Asia/Taipei",
}
BEFORE_SLEEP = {"A:2026-11-22T15:05:00Z", "B:2026-11-22T15:15:00Z"}
LATEST = {"A:2026-11-22T19:05:00Z", "B:2026-11-22T18:15:00Z"}
LATE_A = "A:2026-11-22T19:05:00Z"
NEXT_B = "B:2026-11-22T19:15:00Z"


def deliveries(slots, phase):
    return [[*slot.split(":", 1), phase] for slot in slots]


class RecoveryTests(unittest.TestCase):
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

    def tick(self, utc, *, wake=False):
        self.assertEqual(self.mode.m4.handle({"op": "m4", "cmd": "clock", "utc": utc, "wake": wake}),
                         {"process_timezone": "UTC"})
        self.assertEqual(self.mode.m4.handle({"op": "m4", "cmd": "settle"}), {"idle": True})

    def events(self):
        events = self.store.list_events()["items"]
        result = {}
        for event in events:
            body = json.loads(self.backend.intake.event_text(event))
            key = f"{body['plan_id']}:{body['nominal_utc']}"
            self.assertEqual((body["kind"], event["source"], event["dedupe_key"]),
                             ("daily", "schedule", key))
            result[key] = event["id"]
        self.assertEqual(len(result), len(events))
        return result

    def attempts(self):
        result = self.mode.m4.handle({"op": "m4", "cmd": "observe", "name": "recovery"})
        return result["observation"]

    def watermark(self, plan_id):
        return self.backend.m3.plans.get(plan_id)["last_confirmed_nominal_utc"]

    def test_sleep_then_replay_and_rollback(self):
        self.mode.m4.handle(SETUP | {"latest_already_confirmed": False})
        self.tick("2026-11-22T15:50:00Z")
        before = self.events()
        self.assertEqual(before.keys(), BEFORE_SLEEP)
        seeds = self.attempts()["attempts"]
        self.assertCountEqual(seeds, deliveries(BEFORE_SLEEP, "seed"))
        self.tick("2026-11-22T19:10:00Z", wake=True)
        recovered = self.events()
        self.assertEqual(recovered.keys(), BEFORE_SLEEP | LATEST)
        self.assertEqual({slot: recovered[slot] for slot in before}, before)
        observation = self.attempts()
        self.assertEqual(observation["attempt_counts"], {"A": 1, "B": 1})
        self.assertEqual(observation["attempts"][:len(seeds)], seeds)
        self.assertCountEqual(observation["attempts"][len(seeds):], deliveries(LATEST, "recovery"))
        self.tick("2026-11-22T19:10:00Z", wake=True)
        self.tick("2026-11-22T17:50:00Z")
        self.tick("2026-11-22T19:10:00Z", wake=True)
        self.assertEqual(self.events(), recovered)
        self.assertEqual(self.attempts(), observation)
        self.tick("2026-11-22T19:15:00Z")
        self.assertEqual(self.events().keys(), recovered.keys() | {NEXT_B})
        self.assertEqual(self.attempts()["attempts"], observation["attempts"] + deliveries([NEXT_B], "normal"))
        self.assertEqual(self.attempts()["attempt_counts"], {"A": 1, "B": 1})

    def test_service_starts_at_frozen_clock_and_recovers_unconfirmed_plan(self):
        self.mode.m4.handle(SETUP | {"latest_already_confirmed": False})
        sleep = "2026-11-22T15:50:00Z"
        self.tick(sleep)
        seeds = self.attempts()["attempts"]
        self.restart()
        self.assertEqual(self.backend.m3.schedule_override, parse_utc(sleep))
        self.assertEqual(self.events().keys(), BEFORE_SLEEP)
        self.assertEqual(self.attempts()["attempts"], seeds)
        self.tick("2026-11-22T19:10:00Z", wake=True)
        recovered = self.events()
        self.assertEqual(recovered.keys(), BEFORE_SLEEP | LATEST)
        observation = self.attempts()
        self.assertEqual(observation["attempt_counts"], {"A": 1, "B": 1})
        self.restart()
        self.tick("2026-11-22T17:50:00Z")
        self.assertEqual(self.events(), recovered)
        self.tick("2026-11-22T19:10:00Z", wake=True)
        self.assertEqual(self.events(), recovered)
        self.assertEqual(self.attempts(), observation)

    def test_confirmation_ahead_of_scan_cursor_blocks_every_older_slot(self):
        self.mode.m4.handle(SETUP | {"latest_already_confirmed": True})
        self.tick("2026-11-22T15:50:00Z")
        before = self.events()
        self.assertEqual(before.keys(), BEFORE_SLEEP | {LATE_A})
        seeds = self.attempts()["attempts"]
        self.assertCountEqual(seeds, deliveries(BEFORE_SLEEP | {LATE_A}, "seed"))
        self.assertEqual(self.watermark("A"), "2026-11-22T19:05:00Z")
        self.assertLess(self.backend.m3._schedule_through["A"], self.watermark("A"))
        self.tick("2026-11-22T19:10:00Z", wake=True)
        self.assertEqual(self.events().keys(), BEFORE_SLEEP | LATEST)
        observation = self.attempts()
        self.assertEqual(observation, {"attempt_counts": {"A": 0, "B": 1},
                                       "attempts": seeds + deliveries(LATEST - {LATE_A}, "recovery")})
        self.restart()
        self.tick("2026-11-22T19:10:00Z", wake=True)
        self.assertEqual({slot: self.events()[slot] for slot in before}, before)
        self.assertEqual(self.attempts(), observation)

    def test_dst_gap_and_fold_through_production_scanner(self):
        self.mode.m4.handle({"op": "m4", "cmd": "setup", "point": "12", "process_timezone": "UTC"})
        for plan_id, rule, start, ticks, expected in (
            ("gap", "30 2 * * *", "2026-03-07T07:00:00Z",
             ("2026-03-07T07:30:00Z", "2026-03-08T08:00:00Z", "2026-03-09T06:30:00Z"),
             ("2026-03-07T07:30:00Z", "2026-03-09T06:30:00Z")),
            ("fold", "30 1 * * *", "2026-10-31T05:00:00Z",
             ("2026-10-31T05:30:00Z", "2026-11-01T06:45:00Z", "2026-11-01T05:20:00Z",
              "2026-11-01T06:45:00Z", "2026-11-02T06:30:00Z"),
             ("2026-10-31T05:30:00Z", "2026-11-01T06:30:00Z", "2026-11-02T06:30:00Z")),
        ):
            self.tick(start)
            self.backend.handle("post_schedule_plans", {}, {},
                                {"id": plan_id, "kind": "daily", "schedule": rule,
                                 "timezone": "America/New_York"}, {"Idempotency-Key": plan_id})
            # Use the real stdio plugin for both an ordinary clock tick and a
            # multi-slot jump, including a wall-clock rollback after the fold.
            for utc in ticks:
                self.tick(utc)
            self.assertEqual({key for key in self.events() if key.startswith(plan_id + ":")},
                             {f"{plan_id}:{when}" for when in expected})
            self.assertEqual(self.watermark(plan_id), expected[-1])


class LocalClockTests(unittest.TestCase):
    def test_local_fold_inputs_compare_as_utc_instants(self):
        zone = ZoneInfo("America/New_York")
        plan = Plan.parse({"id": "fold", "kind": "daily", "schedule": "30 1 * * *",
                           "timezone": zone.key})
        after = datetime(2026, 11, 1, 1, 45, tzinfo=zone, fold=0)
        through = datetime(2026, 11, 1, 1, 30, tzinfo=zone, fold=1)
        self.assertEqual(plan.latest(after, through), parse_utc("2026-11-01T06:30:00Z"))
        self.assertIsNone(plan.latest(through, after))
