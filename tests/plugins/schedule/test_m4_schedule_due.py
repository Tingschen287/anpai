import asyncio
import io
import json
import shutil
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path

from core.backend import Backend, ledger
from core.testing import activate


PLUGIN = Path(__file__).resolve().parents[3] / "plugins" / "schedule"
# unittest discover -s tests uses the tests/plugins package as top-level plugins.
SPEC = spec_from_file_location("_schedule_under_test", PLUGIN / "plugin.py",
                               submodule_search_locations=[str(PLUGIN)])
MODULE = module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

RULES = {"daily": "5 0 * * *", "weekly": "10 0 * * 1",
         "health": "15 0 * * *", "pull": "20 0 * * *"}
START = datetime(2026, 11, 22, 15, 59, tzinfo=UTC)


def plan(kind="daily", **overrides):
    return {"id": kind, "kind": kind, "schedule": RULES[kind], "timezone": "Asia/Taipei", **overrides}


class DueTests(unittest.TestCase):
    def setUp(self):
        self.now = START
        self.scheduler = MODULE.Scheduler(lambda: self.now)

    def test_four_kinds_at_taipei_midnight_rollover_and_not_one_second_early(self):
        for kind in RULES:
            self.scheduler.register(plan(kind))
        for kind, minute in zip(RULES, (5, 10, 15, 20), strict=True):
            due = START.replace(hour=16, minute=minute)
            self.now = due - timedelta(seconds=1)
            self.assertEqual(self.scheduler.tick(), [])
            self.now = due
            occurrence, = self.scheduler.tick()
            nominal = f"2026-11-22T16:{minute:02}:00Z"
            self.assertEqual(occurrence.nominal, due)
            self.assertEqual(occurrence.event()["dedupe_key"], f"{kind}:{nominal}")
            self.assertEqual(json.loads(occurrence.event()["raw_text"]),
                             {"kind": kind, "plan_id": kind, "nominal_utc": nominal})
            self.assertEqual(self.scheduler.tick(), [])
            self.assertIsNone(self.scheduler.last_confirmed(kind))
            self.scheduler.confirm(occurrence)
            self.assertEqual(self.scheduler.last_confirmed(kind), due)

    def test_invalid_plan_leaves_id_available(self):
        missing = {k: v for k, v in plan().items() if k != "timezone"}
        invalid = [missing, plan(timezone="Not/AZone"), plan(timezone="localtime"), plan(timezone=""),
                   plan(timezone=None), plan(timezone="/etc/localtime"), plan(timezone="../UTC"),
                   plan(schedule="5 0 * *"), plan(schedule="@daily"), plan(schedule="60 0 * * *"),
                   plan(schedule="*/0 0 * * *"), plan(schedule="10-5 0 * * *"),
                   plan(schedule="5 0 0 * 1"), plan(schedule="5 0 * 13 *"), plan(schedule="5 0 * * 8"),
                   plan(id="bad:id"), {**plan(), "kind": "unknown"}, {**plan(), "extra": True}]
        for candidate in invalid:
            with self.subTest(candidate=candidate), self.assertRaises(ValueError):
                self.scheduler.register(candidate)
        self.assertFalse(self.scheduler)
        self.assertEqual(self.scheduler.register(plan()).timezone.key, "Asia/Taipei")
        with self.assertRaises(ValueError):
            self.scheduler.register(plan(schedule="* * * * *"))
        self.now = self.now.replace(hour=16, minute=5)
        occurrence, = self.scheduler.tick()
        self.assertEqual(occurrence.nominal, self.now)

    def test_jump_selects_only_latest_per_plan_and_rollback_does_not_rewind(self):
        self.scheduler.register(plan(id="A", schedule="5 * * * *"))
        self.scheduler.register(plan(id="B", schedule="15 * * * *"))
        self.now = START.replace(hour=19, minute=10)
        self.assertEqual([(x.plan.id, x.nominal.strftime("%H:%M")) for x in self.scheduler.tick()],
                         [("B", "18:15"), ("A", "19:05")])
        self.now = START.replace(hour=18)
        self.assertEqual(self.scheduler.tick(), [])
        self.now = START.replace(hour=19, minute=15)
        occurrence, = self.scheduler.tick()
        self.assertEqual((occurrence.plan.id, occurrence.nominal), ("B", self.now))

    def test_no_backfill_before_registration(self):
        self.now = START.replace(hour=16, minute=5)
        self.scheduler.register(plan())
        self.now += timedelta(minutes=2)
        self.assertEqual(self.scheduler.tick(), [])

    def test_dst_gap_is_skipped_and_fold_has_distinct_utc_slots(self):
        self.now = datetime(2026, 3, 8, 6, tzinfo=UTC)
        self.scheduler.register(plan(id="gap", timezone="America/New_York", schedule="30 2 * * *"))
        self.now = self.now.replace(hour=8)
        self.assertEqual(self.scheduler.tick(), [])

        self.now = datetime(2026, 11, 1, 5, tzinfo=UTC)
        self.scheduler.register(plan(id="fold", timezone="America/New_York", schedule="30 1 * * *"))
        self.scheduler.tick()
        for hour in (5, 6):
            self.now = self.now.replace(hour=hour, minute=30)
            occurrence, = self.scheduler.tick()
            self.assertEqual((occurrence.plan.id, occurrence.nominal), ("fold", self.now))

    def test_numeric_list_range_and_step_with_sunday_alias_and_day_or(self):
        self.now = datetime(2026, 11, 22, 8, tzinfo=UTC)  # Sunday, not the 1st.
        self.scheduler.register(plan(timezone="UTC", schedule="1,5-9/2 8 1 11 7"))
        self.now += timedelta(minutes=8)
        occurrence, = self.scheduler.tick()
        self.assertEqual(occurrence.nominal.minute, 7)

    def test_only_positive_ack_confirms_and_same_tick_does_not_retry(self):
        due = self.now.replace(hour=16, minute=5)
        replies = [
            ({"error": {"code": -32003, "message": "unauthorized"}}, None),
            ({"result": {"accepted": False}}, None),
            ({"result": {"accepted": True}}, due),
        ]
        for reply, confirmed in replies:
            with self.subTest(reply=reply):
                self.now = START
                scheduler = MODULE.Scheduler(lambda: self.now)
                scheduler.register(plan())
                self.now = due
                packets = [
                    {"id": 1, "method": "initialize", "params": {"protocol_version": 1, "plugin_id": "schedule"}},
                    {"id": 3, **reply},
                    {"id": 4, "method": "shutdown", "params": {}},
                ]
                reader = io.BytesIO(b"".join(json.dumps({"jsonrpc": "2.0", **packet}).encode() + b"\n"
                                             for packet in packets))
                writer = io.BytesIO()
                MODULE.serve(scheduler, reader, writer, lambda _: True)
                sent = [json.loads(line) for line in writer.getvalue().splitlines()]
                self.assertEqual([packet["id"] for packet in sent], [1, 3, 4])
                self.assertEqual(sent[1]["method"], "event.emit")
                self.assertEqual(scheduler.last_confirmed("daily"), confirmed)
                self.assertEqual(scheduler.tick(), [])


class HostTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.data = Path(directory.name)
        self.store = ledger(self.data)
        self.addCleanup(self.store.close)

    def start(self, config=None):
        self.backend = Backend(self.store, self.data, m3_config=config)
        self.addCleanup(self.backend.close)
        self.backend.m3.start()
        return self.backend.m3

    def test_builtin_discovered_without_automatic_grants_or_events(self):
        runtime = self.start()
        status, listing = self.backend.handle("get_plugins", {}, {}, None, {})
        self.assertEqual(status, 200)
        entry, = [entry for entry in listing["items"] if entry["id"] == "schedule"]
        self.assertEqual((entry["events"], entry["permissions"], entry["grants"], entry["enabled"]),
                         (["schedule"], ["events.emit"], [], False))
        self.assertTrue((runtime.host.connections["schedule"].cwd / "cron.py").is_file())
        self.assertEqual(self.store.list_events()["items"], [])
        self.store.update_plugin_access("schedule", expected_revision=1, enabled=True, grants=[])
        runtime.sync_plugin("schedule")
        self.assertEqual(runtime.host.status("schedule")["state"], "running")
        self.assertEqual(self.store.list_events()["items"], [])

    def test_private_m4_setup_uses_discovered_plugin_and_rejects_unwired_clock(self):
        self.start()
        config = self.data / "test-config.json"
        config.write_text("{}")
        mode = activate(config, {"ANPAI_TEST_MODE": "1"}, self.data)
        mode.backend = self.backend
        setup = {"op": "m4", "cmd": "setup", "point": "12", "process_timezone": "UTC"}
        with self.assertRaisesRegex(ValueError, "unsupported M4 test point"):
            mode.handle({**setup, "point": "99"})
        with self.assertRaisesRegex(ValueError, "requires the UTC fixture"):
            mode.handle({**setup, "process_timezone": "Asia/Taipei"})
        self.assertEqual(mode.handle(setup), {"fixture": {"plugin_id": "schedule"}})
        with self.assertRaisesRegex(ValueError, "unsupported M4 test command"):
            mode.handle({"op": "m4", "cmd": "clock", "utc": "2026-11-22T15:59:00Z", "wake": False})
        self.assertEqual(self.store.list_events()["items"], [])

    def test_stdio_uses_the_real_m3_host_and_writes_the_event_once(self):
        root = self.data / "plugins"
        installed = root / "schedule"
        shutil.copytree(PLUGIN, installed)
        # Inject an in-process clock and registration in the isolated plugin process.
        # The JSON-RPC peer and M3 intake are the production implementations.
        (installed / "fixture.py").write_text(
            "from datetime import datetime\n"
            "import plugin\n"
            "now = datetime.fromisoformat('2026-11-22T15:59:00+00:00')\n"
            "scheduler = plugin.Scheduler(lambda: now)\n"
            "scheduler.register({'id':'daily','kind':'daily','schedule':'5 0 * * *','timezone':'Asia/Taipei'})\n"
            "now = datetime.fromisoformat('2026-11-22T16:05:00+00:00')\n"
            "plugin.serve(scheduler, plugin.sys.stdin.buffer, plugin.sys.stdout.buffer, lambda _: True)\n",
            encoding="utf-8",
        )
        manifest = installed / "manifest.json"
        declaration = json.loads(manifest.read_text())
        declaration["run"] = [sys.executable, "-B", "fixture.py"]
        manifest.write_text(json.dumps(declaration))
        runtime = self.start({"plugin_dir": root, "plugin_sources": {"schedule": ["schedule"]}})
        self.store.update_plugin_access("schedule", expected_revision=1, enabled=True, grants=["events.emit"])

        async def deliver():
            done = asyncio.Event()
            emit = runtime.host.handlers["event.emit"]

            async def observe(plugin_id, params, auth):
                result = await emit(plugin_id, params, auth)
                done.set()
                return result

            runtime.host.handlers["event.emit"] = observe
            await runtime.host.start("schedule")
            await asyncio.wait_for(done.wait(), 5)
            await runtime.host.stop("schedule")
            self.assertEqual(runtime.host.status("schedule")["state"], "stopped")

        runtime._ensure_loop()
        asyncio.run_coroutine_threadsafe(deliver(), runtime.loop).result(timeout=10)
        event, = self.store.list_events()["items"]
        self.assertTrue(event["id"])
        self.assertEqual((event["source"], event["dedupe_key"]), ("schedule", "daily:2026-11-22T16:05:00Z"))
        self.assertEqual(json.loads(self.backend.intake.event_text(event)),
                         {"kind": "daily", "plan_id": "daily", "nominal_utc": "2026-11-22T16:05:00Z"})
