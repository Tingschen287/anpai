import asyncio
import http.client
import json
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from threading import Event
from unittest.mock import patch

from core.api import APIError, LocalService
from core.backend import Backend, ledger
from core.store import StoreError
from core.store.schedule_rules import parse_utc, utc_stamp
from core.testing import activate


T0 = parse_utc("2026-11-22T16:05:00Z")
NOMINAL = utc_stamp(T0)


def stamp(offset):
    return utc_stamp(T0 + timedelta(seconds=offset))


class RetryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name) / "data"
        self.config = Path(directory.name) / "test-config.json"
        self.config.write_text("{}")
        self.addCleanup(self.stop)
        self.start()

    def start(self):
        self.store = ledger(self.data)
        self.backend = Backend(self.store, self.data)
        mode = activate(self.config, {"ANPAI_TEST_MODE": "1"}, self.data)
        mode.backend = self.backend
        self.m4 = mode.m4
        self.m4.restore()
        self.backend.m3.start()

    def stop(self):
        self.backend.close()
        self.store.close()

    def restart(self):
        self.stop()
        self.start()

    def setup_fixture(self, scenario, *, arm=True):
        self.assertEqual(self.m4.handle({"op": "m4", "cmd": "setup", "point": "14",
                                        "process_timezone": "UTC", "scenario": scenario}),
                         {"fixture": {"plan": "daily"}})
        if arm:
            self.assertEqual(self.m4.handle({"op": "m4", "cmd": "fault", "action": "arm",
                                            "boundary": scenario}), {"armed": scenario})

    def tick(self, offset):
        self.m4.handle({"op": "m4", "cmd": "clock", "utc": stamp(offset), "wake": False})
        self.assertEqual(self.m4.handle({"op": "m4", "cmd": "settle"}), {"idle": True})

    def page(self, *, plan_id="daily", query=None, headers=None):
        status, response = self.backend.handle("get_schedule_attempts", {"id": plan_id},
                                               query or {}, None, headers or {})
        self.assertEqual(status, 200)
        return response

    def watermark(self):
        row = self.backend.m3.plans.get("daily")
        self.assertEqual(row["revision"], 1)
        return row["last_confirmed_nominal_utc"]

    def exercise(self, scenario, offsets, results, counts):
        self.setup_fixture(scenario)
        records = []
        event_ids = set()
        for number, (offset, result, count) in enumerate(zip(offsets, results, counts, strict=True), 1):
            self.tick(offset - 1)
            self.assertEqual(self.page()["items"], records)
            self.tick(offset)
            events = self.store.list_events()["items"]
            self.assertEqual(len(events), count)
            event_id = None
            if events:
                event, = events
                self.assertEqual(event["dedupe_key"], f"daily:{NOMINAL}")
                event_ids.add(event["id"])
                event_id = event["id"]
            records.append({"plan_id": "daily", "nominal_utc": NOMINAL, "number": number,
                            "at_utc": stamp(offset), "result": result, "event_id": event_id})
            self.assertEqual(self.page()["items"], records)
            self.assertEqual(self.watermark(), NOMINAL if result == "confirmed" else None)
            if number == 1:
                self.assertEqual(self.m4.handle({"op": "m4", "cmd": "observe", "name": "after-first"}),
                                 {"observation": {"fault_hits": [scenario]}})
                self.tick(30)
                self.restart()
                self.assertEqual(self.page()["items"], records)
        self.assertEqual(len(event_ids), counts[-1])
        self.tick(240)
        self.restart()
        self.tick(300)
        self.assertEqual(self.page()["items"], records)
        return records

    def test_failure_before_event_retries_after_restart(self):
        self.exercise("fail-before", [0, 60], ["failed", "confirmed"], [0, 1])

    def test_lost_ack_retries_the_same_event_after_restart(self):
        records = self.exercise("lose-ack", [0, 60], ["ack_lost", "confirmed"], [1, 1])
        page = self.page(query={"nominal_utc": NOMINAL, "limit": "1"})
        self.assertEqual(page["items"], records[:1])
        self.assertIsNotNone(page["next_after"])
        self.assertEqual(self.page(query={"nominal_utc": NOMINAL, "after": page["next_after"]}),
                         {"items": records[1:], "next_after": None})
        self.assertEqual(self.page(query={"nominal_utc": stamp(60)}), {"items": [], "next_after": None})

    def test_four_failures_exhaust_the_slot_across_restart(self):
        self.exercise("always-fail", [0, 60, 120, 180], ["failed"] * 3 + ["exhausted"], [0] * 4)
        self.tick(24 * 60 * 60)
        attempts = self.page()["items"]
        self.assertEqual(len(attempts), 5)
        self.assertEqual((attempts[-1]["nominal_utc"], attempts[-1]["number"], attempts[-1]["result"]),
                         (stamp(24 * 60 * 60), 1, "failed"))

    def test_final_attempt_waits_for_a_commit_after_rpc_timeout(self):
        self.setup_fixture("always-fail")
        for offset in (0, 60, 120):
            self.tick(offset)
        previous = self.page()["items"]
        self.assertEqual([row["result"] for row in previous], ["failed"] * 3)
        runtime = self.backend.m3
        receive = runtime._receive_schedule
        started, cancelled, release = Event(), Event(), Event()

        def delayed_receive(params, expected):
            started.set()
            if not release.wait(5):
                raise TimeoutError("test did not release the schedule receipt")
            return receive(params, expected)

        async def emit(plugin_id, params, auth):
            try:
                return await runtime.emit(plugin_id, params, auth)
            except asyncio.CancelledError:
                cancelled.set()
                raise

        with (patch.dict(runtime.host.handlers, {"event.emit": emit}),
              patch.object(runtime.host, "timeout", 1),
              patch.object(runtime, "_receive_schedule", delayed_receive),
              patch.object(runtime, "schedule") as route):
            attempt = asyncio.run_coroutine_threadsafe(
                runtime.scan_schedules(T0 + timedelta(seconds=180), manual=True), runtime.loop)
            try:
                self.assertTrue(started.wait(5))
                self.assertTrue(cancelled.wait(5))
                self.assertEqual(runtime.schedule_builtin.reason, "RPC deadline exceeded")
                self.assertFalse(attempt.done())
                self.assertEqual(self.page()["items"], previous)
                self.assertEqual(self.store.list_events()["items"], [])
            finally:
                release.set()
                accepted = attempt.result(timeout=5)
            self.assertFalse(accepted)
            event, = self.store.list_events()["items"]
            self.tick(240)
            route.assert_called_once_with(event["id"])
        self.assertEqual(self.page()["items"], previous + [
            {"plan_id": "daily", "nominal_utc": NOMINAL, "number": 4,
             "at_utc": stamp(180), "result": "exhausted", "event_id": event["id"]},
        ])
        self.assertIsNone(self.watermark())

    def test_interrupted_attempt_with_an_event_is_settled_before_retry(self):
        self.setup_fixture("lose-ack", arm=False)
        with patch.object(self.backend.m3.plans, "finish_attempt", side_effect=StoreError("CONFLICT")):
            with self.assertRaises(StoreError):
                self.tick(0)
        self.assertEqual(self.page()["items"], [])
        original, = self.store.list_events()["items"]
        self.assertIsNone(self.watermark())
        self.restart()
        self.tick(59)
        recovered, = self.page()["items"]
        self.assertEqual((recovered["number"], recovered["at_utc"], recovered["result"], recovered["event_id"]),
                         (1, NOMINAL, "ack_lost", original["id"]))
        self.tick(60)
        confirmed = self.page()["items"][-1]
        self.assertEqual((confirmed["number"], confirmed["result"], confirmed["event_id"]),
                         (2, "confirmed", original["id"]))

    def test_clock_jump_runs_one_due_retry_then_waits_from_its_actual_start(self):
        self.setup_fixture("always-fail")
        self.tick(0)
        self.tick(137)
        self.tick(196)
        self.assertEqual([row["at_utc"] for row in self.page()["items"]], [NOMINAL, stamp(137)])
        self.tick(197)
        self.assertEqual([row["at_utc"] for row in self.page()["items"]], [NOMINAL, stamp(137), stamp(197)])

    def test_retry_deadline_preserves_fractional_start_across_restart(self):
        self.setup_fixture("fail-before")
        self.tick(-1)
        runtime = self.backend.m3
        first = T0 + timedelta(milliseconds=500)
        asyncio.run_coroutine_threadsafe(
            runtime.scan_schedules(first, manual=True), runtime.loop).result(timeout=5)
        self.restart()
        self.tick(60)
        self.assertEqual(len(self.page()["items"]), 1)
        runtime = self.backend.m3
        self.assertEqual(runtime.plans.next_retry(T0 + timedelta(seconds=60)), first + timedelta(seconds=60))
        self.tick(61)
        self.assertEqual([row["at_utc"] for row in self.page()["items"]], [NOMINAL, stamp(61)])

    def test_late_retry_does_not_replace_a_newer_confirmation(self):
        self.setup_fixture("fail-before", arm=False)
        self.tick(-1)
        self.backend.handle("post_schedule_plans", {}, {},
                            {"id": "minute", "kind": "daily", "schedule": "* * * * *", "timezone": "UTC"},
                            {"Idempotency-Key": "minute"})
        runtime = self.backend.m3
        emit = runtime.host.handlers["event.emit"]

        async def miss_first(plugin_id, params, auth):
            if params["dedupe_key"] == f"minute:{NOMINAL}":
                raise StoreError("CONFLICT")
            return await emit(plugin_id, params, auth)

        with patch.dict(runtime.host.handlers, {"event.emit": miss_first}):
            self.tick(1)
        self.tick(60)
        self.assertEqual(runtime.plans.get("minute")["last_confirmed_nominal_utc"], stamp(60))
        self.tick(61)
        rows = self.page(plan_id="minute")["items"]
        self.assertEqual([(row["nominal_utc"], row["number"], row["result"]) for row in rows],
                         [(NOMINAL, 1, "failed"), (stamp(60), 1, "confirmed"), (NOMINAL, 2, "confirmed")])
        self.assertEqual(runtime.plans.get("minute")["last_confirmed_nominal_utc"], stamp(60))

    def test_attempt_read_validates_access_plan_and_parameters(self):
        self.setup_fixture("fail-before", arm=False)
        self.assertEqual(self.page(), {"items": [], "next_after": None})
        for options, status in (({"plan_id": "missing"}, 404), ({"plan_id": "bad:id"}, 400),
                                ({"query": {"nominal_utc": "2026-11-22T16:05:00+00:00"}}, 400),
                                ({"query": {"limit": "101"}}, 400),
                                ({"query": {"unknown": "value"}}, 400),
                                ({"headers": {"X-Anpai-Session": "fixture"}}, 403)):
            with self.subTest(options=options), self.assertRaises(APIError) as error:
                self.page(**options)
            self.assertEqual(error.exception.status, status)

    def test_attempt_http_query_rejects_unknown_and_duplicate_parameters(self):
        self.setup_fixture("fail-before", arm=False)
        service = LocalService(self.data, backend=self.backend, events=self.backend.events).start()
        self.addCleanup(service.close)
        connection = http.client.HTTPConnection(*service.address, timeout=5)
        self.addCleanup(connection.close)
        path = "/v1/plugins/schedule/plans/daily/attempts"
        headers = {"Authorization": f"Bearer {service.token}"}
        for query in ("unknown=1", "unknown=1&unknown=2", "limit=1&limit=2"):
            with self.subTest(query=query):
                connection.request("GET", f"{path}?{query}", headers=headers)
                response = connection.getresponse()
                payload = json.loads(response.read())
                self.assertEqual(response.status, 400)
                self.assertEqual(payload["error"]["code"], "INVALID_REQUEST")
