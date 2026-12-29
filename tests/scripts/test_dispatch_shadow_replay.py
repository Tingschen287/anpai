"""Offline round trips with the checked-in stdio plugin and disposable SQLite files."""
from contextlib import closing
from datetime import datetime, timezone
import importlib.util
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts/checks/dispatch_shadow_replay.py"
SPEC = importlib.util.spec_from_file_location("dispatch_shadow_replay", SCRIPT)
replay = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(replay)


class ReplayImportTests(unittest.TestCase):
    def test_import_with_shadowed_plugins_package(self):
        module = importlib.util.module_from_spec(SPEC)
        path, no_bytecode = sys.path[:], sys.dont_write_bytecode
        with patch.dict(sys.modules, {"plugins": None}):
            SPEC.loader.exec_module(module)
        self.assertFalse(module.valid_advise_params({}))
        self.assertEqual(sys.path, path)
        self.assertEqual(sys.dont_write_bytecode, no_bytecode)


class DispatchShadowReplayTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.db = self.root / "dispatch ? fixture.db"
        self.policy = self.root / "policy"
        self.policy.mkdir()
        self.json_out = self.root / "report.json"
        self.md_out = self.root / "report.md"
        self.routing = {
            "roles": {"lookup": {"primary": ["alpha", "beta"]}},
            "executors": {
                "alpha": {"model": "gemini-3.8-flash", "argv": ["agy", "{prompt}"]},
                "beta": {"model": "jwipc/k3.2-flash", "argv": ["opencode"]},
            },
            "executor_aliases": {"old-beta": "beta"},
        }
        self.write_routing()
        (self.policy / "owner-rules.json").write_text('{"rules":[]}')
        with closing(sqlite3.connect(self.db)) as conn, conn:
            conn.executescript("""
                CREATE TABLE runs(run_id TEXT PRIMARY KEY, role TEXT, started_at TEXT,
                                  executor TEXT, model TEXT, summary TEXT, dispatcher_session TEXT,
                                  cwd TEXT);
                CREATE TABLE host_metrics(ts REAL, host TEXT, res_s INTEGER, cpu_pct REAL,
                                          mem_pct REAL, active_runs INTEGER, net_ok INTEGER);
            """)

    def write_routing(self):
        (self.policy / "routing.json").write_text(json.dumps(self.routing))

    def insert_run(self, conn, run_id, at, executor, role="lookup", model="gemini-3.8-flash"):
        conn.execute("INSERT INTO runs VALUES(?,?,?,?,?,?,?,?)",
                     (run_id, role, at, executor, model, "synthetic private task body",
                      "synthetic-session-id", str(self.root / "private-task-dir")))

    def run_cli(self, json_out=None):
        return subprocess.run(
            [sys.executable, "-B", str(SCRIPT), "--dispatch-db", str(self.db),
             "--policy-dir", str(self.policy), "--role", "lookup", "--since", "2026-12-24",
             "--json-out", str(json_out or self.json_out), "--md-out", str(self.md_out)],
            capture_output=True, text=True, timeout=30,
        )

    def test_real_stdio_rates_metrics_and_redaction(self):
        at = datetime(2026, 12, 24, tzinfo=timezone.utc).timestamp()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.insert_run(conn, "r-first", "2026-12-24T08:00:00+08:00", "alpha")
            self.insert_run(conn, "r-second", "2026-12-24T00:01:00Z", "old-beta", model="jwipc/k3.2-flash")
            self.insert_run(conn, "r-third", "2026-12-24T00:02:00Z", str(self.root / "private-executor"))
            self.insert_run(conn, "r-too-early", "2026-12-24T07:59:59.999999+08:00", "alpha")
            self.insert_run(conn, "r-other-role", "2026-12-24T00:00:00Z", "alpha", role="code")
            conn.executemany("INSERT INTO host_metrics VALUES(?,?,?,?,?,?,?)", [
                (at-30, "mac", 5, 70, 30, 0, 1),
                (at-3, "mac", 5, 99, None, 0, 0),
                (at, "mac", 5, 90, 30, 0, 1),
                (at, "laptop", 5, 20, 30, 0, 1),
                (at, "mac", 60, 0, 0, 0, 1),
                (at+1, "mac", 5, 0, 0, 0, 1),
                (at+60, "mac", 5, 20, 30, 0, 1),
                (at+60, "laptop", 5, 95, 30, 0, 1),
            ])
        before = {path: path.read_bytes() for path in self.root.rglob("*") if path.is_file()}

        result = self.run_cli()
        self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "", ""))
        for path, data in before.items():
            self.assertEqual(path.read_bytes(), data)
        self.assertEqual({path for path in self.root.rglob("*") if path.is_file()} - before.keys(),
                         {self.json_out, self.md_out})
        report_text = self.json_out.read_text()
        markdown = self.md_out.read_text()
        report = json.loads(report_text)
        for text in (report_text, markdown):
            for marker in (str(self.root), "synthetic private task body", "synthetic-session-id",
                           "private-executor", "r-first"):
                self.assertNotIn(marker, text)
        self.assertEqual(report["total_samples"], 3)
        self.assertEqual(report["valid_samples"], 3)
        self.assertEqual(report["rpc_errors"], 0)
        self.assertEqual(report["host_metrics_samples"], 2)
        self.assertEqual(report["top1_agree_rate"], 1/3)
        self.assertEqual(report["top3_agree_rate"], 2/3)
        self.assertEqual(report["in_ranked_rate"], 2/3)
        self.assertEqual(report["unmapped_executor_samples"], 1)
        self.assertEqual(report["executor_not_in_candidates_samples"], 1)
        self.assertEqual(report["recommended_hosts"], {"mac": 1, "laptop": 1, "pause": 1})
        self.assertEqual(report["by_actual_executor"]["beta"]["top3"], 1)
        self.assertEqual(report["trial_check"], {"allow": 1, "MAC_UNAVAILABLE": 1, "POLICY_PAUSE": 1})
        self.assertEqual(report["pause_reason"], {"缺少双机有效样本": 1})
        self.assertEqual(report["warnings"], {"笔记本负载或槽位超线": 1, "资源采样整体不可用": 1})
        self.assertEqual(report["unregistered_models"], {})
        self.assertIn("Top 1 33.3%", markdown)
        self.assertIn("| beta | 1 | 1 | 0 | 1 | 1 | 1 | 0 | 0 |", markdown)
        self.assertIn("cooldowns / last_used", markdown)

        with replay.database_snapshot(self.db) as (snapshot_db, path):
            self.assertEqual(snapshot_db.execute("PRAGMA query_only").fetchone(), (1,))
            since = datetime(2026, 12, 24, tzinfo=timezone.utc)
            inputs = list(replay.replay_inputs(snapshot_db, path, replay.routing_candidates(self.routing),
                                              "lookup", since))
        params, = [row[-1] for row in inputs if row[-1]["request_id"] == "replay:r-first"]
        self.assertEqual(params["at_utc"], "2026-12-24T00:00:00Z")
        self.assertEqual(params["host_metrics"]["mac"]["cpu_pct"], 80)
        self.assertEqual(params["host_metrics"]["mac"]["samples"], 2)
        self.assertEqual(params["candidates"][0]["effort"], "default")
        self.assertNotIn("synthetic", json.dumps(params))

    def test_wal_backed_input_keeps_source_and_companions_intact(self):
        with closing(sqlite3.connect(self.db)) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA wal_autocheckpoint=0")
            with conn:
                self.insert_run(conn, "r-in-wal", "2026-12-24T00:00:00Z", "alpha")
            before = {path: path.read_bytes() for path in self.root.glob(self.db.name + "*")}
            self.assertTrue(any(path.name.endswith("-wal") for path in before))
            result = self.run_cli()
            self.assertEqual((result.returncode, result.stderr), (0, ""))
            self.assertEqual({path: path.read_bytes() for path in self.root.glob(self.db.name + "*")}, before)
            self.assertEqual(json.loads(self.json_out.read_text())["total_samples"], 1)

    def test_output_cannot_target_source_or_a_sidecar(self):
        original = self.db.read_bytes()
        for path in (self.db, Path(str(self.db) + "-wal")):
            with self.subTest(target=path.name):
                result = self.run_cli(path)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn(str(self.root), result.stderr)
                self.assertEqual(self.db.read_bytes(), original)
                self.assertFalse(Path(str(self.db) + "-wal").exists())
                self.assertFalse(self.md_out.exists())

    def test_policy_diagnostics_are_counted_without_echoing_raw_values(self):
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.insert_run(conn, "r-diagnostics", "2026-12-24T00:00:00Z", "alpha")
        (self.policy / "dispatch-config.json").write_text(
            json.dumps({"routing": {"mac_cpu_pct": str(self.root / "private-policy-value")}}))
        result = self.run_cli()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        report_text = self.json_out.read_text()
        self.assertEqual(json.loads(report_text)["warnings"], {"策略自检失败": 1})
        for text in (report_text, self.md_out.read_text()):
            self.assertNotIn(str(self.root), text)
            self.assertNotIn("private-policy-value", text)

    def test_truncation_reports_gap_and_distinguishes_mapped_executor(self):
        for i in range(126):
            self.routing["executors"][f"extra-{i:03d}"] = {"model": f"fixture-{i}"}
        self.routing["executors"]["zzz"] = {"model": "fixture-gap"}
        self.routing["roles"]["lookup"]["primary"].insert(0, "zzz")
        self.write_routing()
        with closing(sqlite3.connect(self.db)) as conn, conn:
            self.insert_run(conn, "r-gap", "2026-12-24T00:00:00Z", "zzz", model="fixture-gap")
        result = self.run_cli()
        self.assertEqual((result.returncode, result.stderr), (0, ""))
        report = json.loads(self.json_out.read_text())
        self.assertEqual(report["candidates"], 128)
        self.assertTrue(report["candidates_truncated"])
        self.assertEqual(report["valid_samples"], 1)
        self.assertEqual(report["unregistered_models"], {"fixture-gap": 1})
        self.assertEqual(report["unmapped_executor_samples"], 0)
        self.assertEqual(report["executor_not_in_candidates_samples"], 1)
        self.assertEqual(report["by_actual_executor"]["zzz"]["top1"], 0)


if __name__ == "__main__":
    unittest.main()
