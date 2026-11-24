import asyncio
import io
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from unittest.mock import patch

from core.api import APIError
from core.backend import Backend, ledger
from core.plugin_host import Authorization, PluginError
from core.store import StoreError, schedule_rules
from core.store.schedule import ScheduleLedger
from core.testing import activate


PLUGIN = Path(__file__).resolve().parents[3] / "plugins" / "schedule"
SPEC = spec_from_file_location("_schedule_under_test", PLUGIN / "plugin.py")
MODULE = module_from_spec(SPEC)
with patch.dict(sys.modules, {"schedule_rules": schedule_rules}):
    SPEC.loader.exec_module(MODULE)

RULES = {"daily": "5 0 * * *", "weekly": "10 0 * * 1",
         "health": "15 0 * * *", "pull": "20 0 * * *"}
START = datetime(2026, 11, 22, 15, 59, tzinfo=UTC)
SETUP = {"op": "m4", "cmd": "setup", "point": "12", "process_timezone": "UTC"}


def plan(kind="daily", **overrides):
    return {"id": kind, "kind": kind, "schedule": RULES[kind], "timezone": "Asia/Taipei", **overrides}


def scan_input(after, through, *plans):
    return {"utc": schedule_rules.utc_stamp(through),
            "plans": [item | {"after_utc": schedule_rules.utc_stamp(after)} for item in plans]}


class DueTests(unittest.TestCase):
    def test_jump_selects_only_latest_per_plan(self):
        inputs = scan_input(START, START.replace(hour=19, minute=10),
                            plan(id="A", schedule="5 * * * *"), plan(id="B", schedule="15 * * * *"))
        self.assertEqual([x["dedupe_key"] for x in MODULE.occurrences(inputs)],
                         ["B:2026-11-22T18:15:00Z", "A:2026-11-22T19:05:00Z"])

    def test_no_backfill_before_registration_or_on_rollback(self):
        registered = START.replace(hour=16, minute=5)
        for through in (registered + timedelta(minutes=2), START):
            self.assertEqual(list(MODULE.occurrences(scan_input(registered, through, plan()))), [])

    def test_dst_gap_is_skipped_and_fold_has_distinct_utc_slots(self):
        gap = datetime(2026, 3, 8, 6, tzinfo=UTC)
        data = plan(id="gap", timezone="America/New_York", schedule="30 2 * * *")
        self.assertEqual(list(MODULE.occurrences(scan_input(gap, gap.replace(hour=8), data))), [])

        after = datetime(2026, 11, 1, 5, tzinfo=UTC)
        data = plan(id="fold", timezone="America/New_York", schedule="30 1 * * *")
        for hour in (5, 6):
            through = after.replace(hour=hour, minute=30)
            occurrence, = MODULE.occurrences(scan_input(after, through, data))
            self.assertEqual(occurrence["dedupe_key"], f"fold:2026-11-01T0{hour}:30:00Z")
            after = through

    def test_numeric_list_range_and_step_with_sunday_alias_and_day_or(self):
        after = START.replace(hour=8, minute=0)
        data = plan(timezone="UTC", schedule="1,5-9/2 8 1 11 7")
        occurrence, = MODULE.occurrences(scan_input(after, after.replace(minute=8), data))
        self.assertEqual(occurrence["dedupe_key"], "daily:2026-11-22T08:07:00Z")

    def test_scan_reports_success_only_when_every_event_is_acked(self):
        due = START.replace(hour=16, minute=10)
        inputs = scan_input(START, due, plan(), plan("weekly"))
        for reply in ({"result": {"accepted": False}}, {"error": {"code": -32003, "message": "unauthorized"}},
                      {"result": {"accepted": True}}):
            with self.subTest(reply=reply):
                packets = [
                    {"id": 1, "method": "initialize", "params": {"protocol_version": 1, "plugin_id": "schedule"}},
                    {"id": 2, "method": "schedule.scan", "params": inputs},
                    {"id": 3, **reply},
                    {"id": 4, "result": {"accepted": True}},
                    {"id": 5, "method": "shutdown", "params": {}},
                ]
                reader = io.BytesIO(b"".join(json.dumps({"jsonrpc": "2.0", **packet}).encode() + b"\n"
                                             for packet in packets))
                writer = io.BytesIO()
                MODULE.serve(reader, writer)
                sent = [json.loads(line) for line in writer.getvalue().splitlines()]
                self.assertEqual([packet["id"] for packet in sent], [1, 3, 4, 2, 5])
                self.assertEqual([packet["method"] for packet in sent[1:3]], ["event.emit", "event.emit"])
                self.assertEqual(sent[3]["result"], {"accepted": reply == {"result": {"accepted": True}}})


class HostTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / "data"
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)
        self.backend = Backend(self.store, self.data)
        self.addCleanup(self.backend.close)
        self.runtime = self.backend.m3
        self.runtime.start()
        config = self.data / "test-config.json"
        config.write_text("{}")
        self.mode = activate(config, {"ANPAI_TEST_MODE": "1"}, self.data)
        self.mode.backend = self.backend

    def call(self, op, body=None, *, params=None, query=None, headers=None):
        return self.backend.handle(op, params or {}, query or {}, body, headers or {})

    def create(self, body, key="setup"):
        return self.call("post_schedule_plans", body, headers={"Idempotency-Key": key})

    def tick(self, when):
        self.assertEqual(self.mode.handle({
            "op": "m4", "cmd": "clock", "utc": schedule_rules.utc_stamp(when), "wake": False,
        }), {"process_timezone": "UTC"})
        return self.mode.handle({"op": "m4", "cmd": "settle"})

    def test_builtin_discovered_without_automatic_grants_or_events(self):
        status, listing = self.call("get_plugins")
        self.assertEqual(status, 200)
        entry, = [entry for entry in listing["items"] if entry["id"] == "schedule"]
        self.assertEqual((entry["events"], entry["permissions"], entry["grants"], entry["enabled"]),
                         (["schedule"], ["events.emit"], [], False))
        self.assertTrue(self.runtime.is_schedule_builtin())
        self.assertTrue((self.runtime.schedule_builtin.cwd / "schedule_rules.py").is_file())
        self.assertEqual(self.create(plan())[0], 201)
        self.assertFalse(self.runtime.authorize("schedule").enabled)
        self.assertEqual(self.store.list_events()["items"], [])
        self.store.update_plugin_access("schedule", expected_revision=1, enabled=True, grants=[])
        self.runtime.sync_plugin("schedule")
        self.assertEqual(self.runtime.host.status("schedule")["state"], "running")
        with self.assertRaisesRegex(PluginError, "permission denied"):
            asyncio.run_coroutine_threadsafe(
                self.runtime.host.scan_schedule(self.runtime.schedule_builtin, {}), self.runtime.loop).result(5)
        self.assertEqual(self.store.list_events()["items"], [])
        self.assertIsNone(self.runtime.plans.get("daily")["last_confirmed_nominal_utc"])

    def test_http_plan_validation_identity_paging_and_idempotency(self):
        created = plan() | {"revision": 1, "last_confirmed_nominal_utc": None}
        missing = {k: v for k, v in plan().items() if k != "timezone"}
        bad_values = [
            missing, plan(timezone="Not/AZone"), plan(timezone="localtime"), plan(timezone=""),
            plan(timezone=None), plan(timezone="/etc/localtime"), plan(timezone="../UTC"),
            plan(schedule="5 0 * *"), plan(schedule="@daily"), plan(schedule="60 0 * * *"),
            plan(schedule="*/0 0 * * *"), plan(schedule="10-5 0 * * *"),
            plan(schedule="5 0 0 * 1"), plan(schedule="5 0 * 13 *"), plan(schedule="5 0 * * 8"),
            plan(id="bad:id"), plan(id="a" * 65), plan() | {"kind": "other"},
            plan(extra=True),
        ]
        for candidate in bad_values:
            with self.subTest(candidate=candidate), self.assertRaises(APIError) as error:
                self.create(candidate)
            self.assertEqual((error.exception.status, error.exception.code), (400, "INVALID_REQUEST"))
        self.assertEqual(self.call("get_schedule_plans")[1], {"items": [], "next_after": None})
        self.assertEqual(self.store.list_events()["items"], [])
        with self.assertRaises(APIError) as error:
            self.call("post_schedule_plans", plan())
        self.assertEqual(error.exception.status, 400)
        for op in ("get_schedule_plans", "get_schedule_plan", "post_schedule_plans"):
            with self.assertRaises(APIError) as error:
                self.call(op, plan(), params={"id": "daily"}, headers={"X-Anpai-Session": "fixture"})
            self.assertEqual(error.exception.status, 403)
        self.assertEqual(self.create(plan()), (201, created))
        self.assertEqual(self.create(plan()), (201, created))
        for key, body, code in (("setup", plan(timezone="UTC"), "IDEMPOTENCY_CONFLICT"),
                                ("other", plan(), "CONFLICT")):
            with self.assertRaises(APIError) as error:
                self.create(body, key)
            self.assertEqual((error.exception.status, error.exception.code), (409, code))
        self.assertEqual(self.create(plan("weekly"), "weekly")[0], 201)
        _, page = self.call("get_schedule_plans", query={"limit": "1"})
        self.assertEqual(page, {"items": [created], "next_after": 1})
        _, page = self.call("get_schedule_plans", query={"after": page["next_after"]})
        self.assertEqual(([item["id"] for item in page["items"]], page["next_after"]), (["weekly"], None))
        self.assertEqual(self.call("get_schedule_plan", params={"id": "daily"}), (200, created))
        with self.assertRaises(APIError) as error:
            self.call("get_schedule_plan", params={"id": "missing"})
        self.assertEqual(error.exception.status, 404)

    def test_wrong_timezone_case_is_rejected_without_writes(self):
        changes = self.store._conn.total_changes
        for zone in ("asia/taipei", "Asia/TAIPEI", "utc"):
            with self.subTest(zone=zone):
                with self.assertRaises(APIError) as error:
                    self.create(plan(timezone=zone))
                self.assertEqual((error.exception.status, error.exception.code), (400, "INVALID_REQUEST"))
                self.assertEqual(self.store._conn.total_changes, changes)
        self.assertEqual(self.call("get_schedule_plans")[1], {"items": [], "next_after": None})
        self.assertEqual(self.store.list_events()["items"], [])

    def test_m4_clock_runs_real_stdio_and_persists_events_and_watermarks(self):
        with self.assertRaisesRegex(ValueError, "unsupported M4 test point"):
            self.mode.handle({**SETUP, "point": "99"})
        with self.assertRaisesRegex(ValueError, "requires the UTC fixture"):
            self.mode.handle({**SETUP, "process_timezone": "Asia/Taipei"})
        self.assertEqual(self.mode.handle(SETUP), {"fixture": {"plugin_id": "schedule"}})
        self.assertEqual(self.tick(START), {"idle": True})
        retained = {}
        for kind in RULES:
            self.assertEqual(self.create(plan(kind), kind)[0], 201)
        for kind, minute in zip(RULES, (5, 10, 15, 20), strict=True):
            due = START.replace(hour=16, minute=minute)
            nominal = schedule_rules.utc_stamp(due)
            self.assertEqual(self.tick(due - timedelta(seconds=1)), {"idle": True})
            self.assertEqual(len(self.store.list_events()["items"]), len(retained))
            self.assertEqual(self.tick(due), {"idle": True})
            self.assertEqual(self.tick(due), {"idle": True})
            events = self.store.list_events()["items"]
            event, = [event for event in events if event["id"] not in retained]
            self.assertEqual((event["source"], event["sender_id"], event["dedupe_key"]),
                             ("schedule", "schedule", f"{kind}:{nominal}"))
            retained[event["id"]] = event["dedupe_key"]
            self.assertEqual(json.loads(self.backend.intake.event_text(event)),
                             {"kind": kind, "plan_id": kind, "nominal_utc": nominal})
            self.assertEqual(self.runtime.plans.get(kind)["last_confirmed_nominal_utc"], nominal)
            self.assertEqual(self.runtime.plans.get(kind)["revision"], 1)
            self.assertIsNone(self.create(plan(kind), kind)[1]["last_confirmed_nominal_utc"])
        self.assertEqual(len(retained), 4)

        # Opening the same ledger after stopping the host sees both halves of each commit.
        self.backend.close()
        with ledger(self.data) as reopened:
            self.assertEqual({e["id"]: e["dedupe_key"] for e in reopened.list_events()["items"]}, retained)
            self.assertEqual(ScheduleLedger(reopened).get("weekly")["last_confirmed_nominal_utc"],
                             "2026-11-22T16:10:00Z")

    def test_real_stdio_replay_after_scan_reuses_confirmed_event(self):
        self.mode.handle(SETUP)
        self.tick(START)
        self.create(plan())
        due = START.replace(hour=16, minute=5)
        self.assertEqual(self.tick(due), {"idle": True})
        original, = self.store.list_events()["items"]
        watermark = self.store.stream_high_watermark()

        def rescan(item):
            connection = self.runtime.schedule_builtin
            return asyncio.run_coroutine_threadsafe(
                self.runtime.host.scan_schedule(connection, scan_input(START, due, item)),
                self.runtime.loop).result(5)

        with patch.object(self.runtime, "schedule", wraps=self.runtime.schedule) as route:
            self.assertEqual(rescan(plan()), {"accepted": True})
            self.assertEqual(rescan(plan() | {"kind": "weekly"}), {"accepted": False})
            route.assert_not_called()
        self.assertEqual(self.store.list_events()["items"], [original])
        self.assertEqual(self.store.stream_high_watermark(), watermark)
        self.assertEqual(self.runtime.plans.get("daily")["last_confirmed_nominal_utc"],
                         schedule_rules.utc_stamp(due))

    def test_noncompact_raw_text_is_preserved_and_replayed_byte_for_byte(self):
        self.mode.handle(SETUP)
        self.tick(START)
        self.create(plan())
        due = START.replace(hour=16, minute=5)
        nominal = schedule_rules.utc_stamp(due)
        raw = '\r\n' + json.dumps({"kind": "daily", "plan_id": "daily", "nominal_utc": nominal}, indent=2) + '\n'
        emit = self.runtime.host.handlers["event.emit"]

        async def noncompact(plugin_id, params, auth):
            self.assertEqual(json.loads(params["raw_text"]), json.loads(raw))
            return await emit(plugin_id, params | {"raw_text": raw}, auth)

        def rescan():
            return asyncio.run_coroutine_threadsafe(
                self.runtime.host.scan_schedule(self.runtime.schedule_builtin, scan_input(START, due, plan())),
                self.runtime.loop).result(5)

        with patch.object(self.runtime, "schedule") as route:
            with patch.dict(self.runtime.host.handlers, {"event.emit": noncompact}):
                self.assertEqual(self.tick(due), {"idle": True})
                original, = self.store.list_events()["items"]
                self.assertEqual(self.backend.intake.event_text(original), raw)
                self.assertEqual(rescan(), {"accepted": True})
            self.assertEqual(rescan(), {"accepted": False})
            route.assert_called_once_with(original["id"])
        self.assertEqual(self.store.list_events()["items"], [original])

    def test_plan_created_during_clock_rollback_fires_at_its_first_slot(self):
        self.mode.handle(SETUP)
        top = START.replace(hour=10, minute=0)
        self.tick(top - timedelta(seconds=1))
        self.create(plan(id="existing", schedule="0 * * * *"))
        self.tick(top)
        self.tick(top - timedelta(minutes=50))
        self.create(plan(id="new", schedule="15 * * * *"), key="new")
        due = top - timedelta(minutes=45)
        self.tick(due - timedelta(seconds=1))
        self.assertEqual([event["dedupe_key"] for event in self.store.list_events()["items"]],
                         ["existing:2026-11-22T10:00:00Z"])
        self.tick(due)
        self.tick(due)
        self.assertCountEqual([event["dedupe_key"] for event in self.store.list_events()["items"]],
                              ["existing:2026-11-22T10:00:00Z", "new:2026-11-22T09:15:00Z"])

    def test_schedule_rejects_forged_and_ungranted_sources(self):
        through = START.replace(hour=16, minute=5)
        event, = MODULE.occurrences(scan_input(START, through, plan()))
        auth = Authorization(True, frozenset({"events.emit"}), frozenset({"schedule"}))
        for plugin_id, access in (("other", auth), ("schedule", auth),
                                  ("schedule", Authorization(True, frozenset(), auth.sources)),
                                  ("schedule", Authorization(False, auth.grants, auth.sources))):
            with self.subTest(plugin=plugin_id, access=access), self.assertRaises(StoreError):
                asyncio.run(self.runtime.emit(plugin_id, event, access))
        with self.assertRaises(APIError) as error:
            self.call("post_events", {k: v for k, v in event.items() if k != "raw_text"}
                      | {"raw_ref": {"path": "fixture/body.txt", "sha256": "0" * 64}})
        self.assertEqual(error.exception.status, 403)
        self.assertEqual(self.store.list_events()["items"], [])

    def test_event_commit_precedes_confirmation(self):
        self.mode.handle(SETUP)
        self.tick(START)
        self.create(plan())
        due = START.replace(hour=16, minute=5)
        emit = self.runtime.host.handlers["event.emit"]

        async def verify_commit(plugin_id, params, auth):
            response = await emit(plugin_id, params, auth)
            self.assertEqual(len(self.store.list_events()["items"]), 1)
            self.assertIsNone(self.runtime.plans.get("daily")["last_confirmed_nominal_utc"])
            self.assertEqual(self.runtime.plans.attempts_page("daily", None, 0, 50)["items"], [])
            return response

        with patch.dict(self.runtime.host.handlers, {"event.emit": verify_commit}):
            self.assertEqual(self.tick(due), {"idle": True})
        self.assertEqual(self.runtime.plans.get("daily")["last_confirmed_nominal_utc"],
                         schedule_rules.utc_stamp(due))

    def test_permission_revoked_between_rpc_authorization_and_commit(self):
        self.mode.handle(SETUP)
        self.tick(START)
        self.create(plan())
        emit = self.runtime.host.handlers["event.emit"]

        async def revoke(plugin_id, params, auth):
            access = self.store.get_plugin_access(plugin_id)
            self.store.update_plugin_access(plugin_id, expected_revision=access["revision"], grants=[])
            return await emit(plugin_id, params, auth)

        with patch.dict(self.runtime.host.handlers, {"event.emit": revoke}):
            self.assertEqual(self.tick(START.replace(hour=16, minute=5)), {"idle": False})
        self.assertEqual(self.store.list_events()["items"], [])
        self.assertIsNone(self.runtime.plans.get("daily")["last_confirmed_nominal_utc"])
