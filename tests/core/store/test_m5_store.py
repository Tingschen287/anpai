import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from core.store import Store, StoreError
from core.views import read_view

ROOT = Path(__file__).resolve().parents[3]


class M5StoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "ledger.sqlite"
        self.store = Store(self.path, epoch="test")
        self.store.create_bot("lead", "Lead", {})
        self.ref = {"path": "content/one", "sha256": hashlib.sha256(b"one").hexdigest()}
        self.store.put_content(self.ref["sha256"], self.ref["path"], "lead")

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def reopen(self):
        self.store.close()
        self.store = Store(self.path, epoch="test")

    def event(self, event_id="event"):
        return self.store.record_event(event_id, "fixture", "sender", self.ref, event_id, "external")

    def line(self):
        return {"id": "line-a", "name": "daily", "lead_bot": "lead", "handbook_dir": "handbook",
                "schedule": "0 1 * * *", "inputs": {"version": 1, "rules": []}, "trust": "owner"}

    def candidate(self):
        return {"id": "candidate-one", "task_id": "task", "line_id": None, "target": "memory",
                "content_ref": self.ref, "dedupe_key": "business-key", "origin_trust": "external"}

    def task(self, task_id, line_id=None):
        return {"title": task_id, "owner_bot": "lead", "change": False, "line_id": line_id}

    def test_v3_ledger_from_before_m5_reopens_with_additive_tables(self):
        # Rows only a pre-M5 build wrote, with the M5 objects it never had removed.
        ref = json.dumps(self.ref)
        self.store._conn.executescript(f"""
            PRAGMA foreign_keys=OFF;
            INSERT INTO lines VALUES('line-a','daily','lead','handbook','0 1 * * *','{{"version":1,"rules":[]}}','owner');
            INSERT INTO tasks(id,title,owner_bot,change,line_id,created_by) VALUES('task','source','lead',0,'line-a','lead');
            INSERT INTO knowledge_candidates VALUES('candidate-one','task','line-a','memory','{ref}','business-key','external','proposed');
            INSERT INTO distributions VALUES('dist','rule','{ref}','["claude"]',1,NULL);
            DROP TABLE m5_event_consumptions;
            DROP TABLE m5_workspace_check_details;
            DROP TABLE m5_candidate_proposals;
            DROP INDEX m5_candidates_state;
            DROP INDEX m5_tasks_line;
            DROP TABLE m5_workspace_projects;
            DROP INDEX m5_decision_projects_project;
            DROP TABLE m5_decision_projects;
            PRAGMA foreign_keys=ON;
        """)
        def objects(db):
            return {row["name"]: row["sql"] for row in db.execute(
                "SELECT name,sql FROM sqlite_master WHERE name NOT LIKE 'sqlite_%'")}
        before = objects(self.store._conn)
        self.reopen()
        db = self.store._conn
        after = objects(db)
        # Additive only: nothing outside m5_* is added or redefined.
        self.assertEqual({name: sql for name, sql in after.items() if not name.startswith("m5_")}, before)
        self.assertEqual(sorted(name for name in after if name.startswith("m5_")),
                         ["m5_candidate_proposals", "m5_candidates_state", "m5_decision_projects",
                          "m5_decision_projects_project", "m5_event_consumptions", "m5_tasks_line",
                          "m5_workspace_check_details", "m5_workspace_check_event", "m5_workspace_projects"])
        self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 4)
        self.assertEqual([tuple(row) for row in db.execute("SELECT version,checksum FROM schema_migrations ORDER BY version")],
                         [(1, "draft-1"), (2, "m3-1"), (3, "stream-retention-1"), (4, "turn-timing-1")])
        self.assertEqual(db.execute("PRAGMA foreign_key_check").fetchall(), [])
        self.assertEqual(self.store.m5.get_line("line-a"), self.line())
        self.assertEqual(self.store.m5.get_candidate("candidate-one")["state"], "proposed")
        self.assertEqual(self.store.m5.list_distributions()[0]["targets"], ["claude"])
        self.assertEqual(self.store.get_task("task")["line_id"], "line-a")
        self.reopen()
        self.assertEqual(self.store.m5.list_lines(), [self.line()])

    def test_v1_ledger_upgrades_to_v3_and_gets_m5_tables(self):
        self.store.close()
        for suffix in ("", "-wal", "-shm"):
            Path(str(self.path) + suffix).unlink(missing_ok=True)
        old = sqlite3.connect(self.path)
        old.executescript((ROOT / "contracts" / "store.sql").read_text(encoding="utf-8"))
        old.execute("INSERT INTO bots VALUES('bot','Bot',1,'{}')")
        old.execute("INSERT INTO lines VALUES('line-old','daily','bot','handbook','0 1 * * *','{}','owner')")
        old.commit()
        old.close()
        self.store = Store(self.path, epoch="test")
        self.assertEqual(self.store._conn.execute("PRAGMA user_version").fetchone()[0], 4)
        self.assertEqual(self.store.m5.get_line("line-old")["name"], "daily")
        self.assertEqual(self.store.m5.consumption("any", "line-old"), None)

    def test_candidate_dedupe_bundle_and_human_approved_state_survive_restart(self):
        self.store.create_task("task", self.task("source"), "lead")
        first = self.store.m5.create_candidate(self.candidate())
        self.assertEqual(first["state"], "proposed")
        self.assertEqual(self.store.m5.create_candidate({**self.candidate(), "id": "different-id"}), first)
        with self.assertRaises(StoreError) as caught:
            self.store.m5.create_candidate({**self.candidate(), "target": "rule"})
        self.assertEqual(caught.exception.code, "CONFLICT")
        action = {"target": {"kind": "core"}, "action": "memory.write", "arguments": {"candidate_id": "candidate-one"}}
        self.store.create_decision("decision", "write?", ["approve", "reject"], "approve",
                                   action=action, action_approve_option="approve")
        diff = "--- /dev/null\n+++ b/memory.md\n@@ -0,0 +1 @@\n+one\n"
        proposal = self.store.m5.bundle_candidate(first["id"], "decision", "memory.md", diff)
        self.assertEqual((proposal["state"], proposal["decision_id"], proposal["diff"]), ("bundled", "decision", diff))
        self.assertEqual(proposal["diff_sha256"], hashlib.sha256(diff.encode()).hexdigest())
        self.assertEqual(self.store.m5.bundle_candidate(first["id"], "decision", "memory.md", diff), proposal)
        with self.assertRaises(StoreError) as caught:
            self.store.m5.transition_candidate(first["id"], "accepted")
        self.assertEqual(caught.exception.code, "HUMAN_PROOF_REQUIRED")
        self.reopen()
        self.store.register_principal("owner", "human", "mac_signed")
        self.store.answer_decision("decision", "approve", "owner", "mac_signed")
        self.assertEqual(self.store.m5.transition_candidate(first["id"], "accepted")["state"], "accepted")
        self.reopen()
        self.assertEqual(self.store.m5.list_candidates("accepted"), [first | {"state": "accepted"}])
        self.assertEqual(self.store.m5.proposal(first["id"])["source"], self.ref)
        with self.assertRaises(StoreError):
            self.store.m5.transition_candidate(first["id"], "rejected")

    def test_workspace_check_dedupes_same_path_and_event(self):
        self.store.create_decision("health-decision", "fix?", ["yes", "no"], "yes")
        issues = [{"code": "root_extra", "path": "extra"}]
        first = self.store.m5.record_workspace_check("check-one", "/workspace", False, issues,
                                                     event_key="daily", decision_id="health-decision")
        replay = self.store.m5.record_workspace_check("check-two", "/workspace", False, issues,
                                                      event_key="daily", decision_id="health-decision")
        self.assertEqual((replay["id"], replay["decision_id"], replay["passed"]), ("check-one", "health-decision", False))
        with self.assertRaises(StoreError) as caught:
            self.store.m5.record_workspace_check("check-three", "/workspace", True, [], event_key="daily")
        self.assertEqual(caught.exception.code, "CONFLICT")
        self.store.m5.record_workspace_check("check-four", "/workspace", False, issues, event_key="manual")
        self.reopen()
        checks = self.store.m5.list_workspace_checks(path="/workspace", event_key="daily")
        self.assertEqual([(check["id"], check["issues"]) for check in checks], [("check-one", issues)])
        self.assertEqual(len(self.store.m5.list_workspace_checks(path="/workspace")), 2)
        self.assertEqual(len(self.store.list_decisions()), 1)

    def test_workspace_project_is_assigned_once_and_moves_only_that_workspaces_projectless_decisions(self):
        def decision(identifier, **options):
            return self.store.create_decision(identifier, "fix?", ["yes", "no"], "yes", **options)
        decision("old-check")
        decision("elsewhere-check")
        owned = {"target": {"kind": "core"}, "action": "fixture",
                 "arguments": {"project": "owned", "ref": "evidence.md"}}
        decision("old-owned", action=owned, action_approve_option="yes")
        decision("unrelated")
        for check, path, key, linked in (("check-old", "/workspace", "old", "old-check"),
                                         ("check-elsewhere", "/elsewhere", "elsewhere", "elsewhere-check"),
                                         ("check-owned", "/workspace", "owned", "old-owned")):
            self.store.m5.record_workspace_check(check, path, False, [], event_key=key, decision_id=linked)
        inbox = lambda project: [row["id"] for row in read_view(self.store, "inbox", project=project)]

        self.assertIsNone(self.store.m5.workspace_project("/workspace"))
        self.assertEqual(self.store.m5.ensure_workspace_project("/workspace", "ws"), "ws")
        self.assertEqual(self.store.m5.ensure_workspace_project("/workspace", "changed"), "ws")
        self.reopen()
        self.assertEqual(self.store.m5.workspace_project("/workspace"), "ws")
        stored, = self.store.m5.list_workspace_projects(path="/workspace")
        self.assertEqual((stored["path"], stored["project"], stored["assigned_at"][-1]), ("/workspace", "ws", "Z"))
        # Only this workspace's projectless check Decisions moved; an action's own project and
        # Decisions of other workspaces or without a check record stay where they were.
        self.assertEqual((inbox("ws"), inbox("owned"), inbox("elsewhere")),
                         (["old-check"], ["old-owned"], []))
        self.assertEqual(self.store.m5.ensure_workspace_project("/elsewhere", "elsewhere"), "elsewhere")
        self.assertEqual((inbox("elsewhere"), inbox("ws")), (["elsewhere-check"], ["old-check"]))

        self.store.m5.assign_decision_project("unrelated", "ws")
        self.assertEqual(inbox("ws"), ["old-check", "unrelated"])
        with self.assertRaises(StoreError) as caught:
            self.store.m5.assign_decision_project("unrelated", "other")
        self.assertEqual(caught.exception.code, "CONFLICT")
        with self.assertRaises(StoreError) as caught:
            self.store.m5.assign_decision_project("missing", "ws")
        self.assertEqual(caught.exception.code, "NOT_FOUND")
        for path, project in (("/workspace", "Changed"), ("/workspace", "a" * 65), ("/workspace", "-a"),
                              ("/workspace", "a_b"), (None, "ws"), ("/work\0space", "ws"), ("", "ws")):
            with self.subTest(path=path, project=project), self.assertRaises(StoreError) as caught:
                self.store.m5.ensure_workspace_project(path, project)
            self.assertEqual(caught.exception.code, "INVALID_REQUEST")
        self.assertEqual([row["path"] for row in self.store.m5.list_workspace_projects()], ["/workspace", "/elsewhere"])

    def test_distribution_persists_hash_and_disabled_items_never_carry_one(self):
        item = {"id": "dist", "kind": "rule", "source": self.ref, "targets": ["claude"], "enabled": True}
        self.store.m5.create_distribution(item)
        self.store.m5.create_distribution({**item, "id": "disabled", "enabled": False})
        with self.assertRaises(StoreError) as caught:
            self.store.m5.set_distribution_hash("disabled", "a" * 64)
        self.assertEqual(caught.exception.code, "CONFLICT")
        updated = self.store.m5.set_distribution_hash("dist", "b" * 64)
        self.reopen()
        rows = {row["id"]: row for row in self.store.m5.list_distributions()}
        self.assertEqual((rows["dist"], rows["disabled"]["last_hash"]), (updated, None))
        self.assertEqual(self.store.m5.set_distribution_enabled("dist", False)["last_hash"], None)

    def test_event_consumption_is_atomic_and_unknown_needs_explicit_recovery(self):
        lines = [self.store.m5.create_line(self.line()),
                 self.store.m5.create_line({**self.line(), "id": "line-b", "name": "weekly", "trust": "external"})]
        self.event()
        calls = []

        def operation():
            calls.append(1)
            return self.store.create_task("daily-task", self.task("daily", line_id=lines[1]["id"]), "lead")

        request = {"line": lines[1]["id"]}
        first = self.store.m5.consume_event("line:b", "event", request, operation)
        self.reopen()
        self.assertEqual(self.store.m5.consume_event("line:b", "event", request, operation), first)
        self.assertEqual((len(calls), self.store.get_task("daily-task")["line_id"]), (1, "line-b"))
        self.assertEqual(self.store.m5.list_lines(), lines)
        with self.assertRaises(StoreError):
            self.store.m5.consume_event("line:b", "event", {"line": "other"}, operation)

        def failing():
            raise RuntimeError("interrupted")

        self.event("interrupted")
        with self.assertRaises(RuntimeError):
            self.store.m5.consume_event("line:b", "interrupted", request, failing)
        self.assertEqual(self.store.m5.consumption("line:b", "interrupted")["state"], "unknown")
        with self.assertRaises(StoreError):
            self.store.m5.consume_event("line:b", "interrupted", request, operation)
        self.assertEqual(len(calls), 1)
        self.store.m5.consume_event("line:b", "interrupted", request, lambda: {"task": "daily-task"}, recover=True)
        consumption = self.store.m5.consumption("line:b", "interrupted")
        self.assertEqual((consumption["state"], consumption["response"]), ("done", {"task": "daily-task"}))

    def test_process_crash_after_effect_stays_unknown_and_never_replays(self):
        self.event()
        marker = Path(self.tmp.name) / "effect.txt"
        program = """\
import os, sys
from pathlib import Path
from core.store import Store
store = Store(sys.argv[1], epoch="test")
def effect():
    Path(sys.argv[2]).write_text("effect", encoding="utf-8")
    os._exit(86)
store.m5.consume_event("index", "event", {"kind": "index"}, effect)
"""
        child = subprocess.run([sys.executable, "-B", "-c", program, str(self.path), str(marker)],
                               cwd=ROOT, timeout=15)
        self.assertEqual((child.returncode, marker.read_text(encoding="utf-8")), (86, "effect"))
        self.reopen()
        self.store.recover_interrupted()
        consumption = self.store.m5.consumption("index", "event")
        self.assertEqual((consumption["state"], consumption["response"]), ("unknown", None))
        self.assertEqual([(row["consumer"], row["event_id"], row["state"])
                          for row in self.store.m5.list_consumptions(state="unknown")], [("index", "event", "unknown")])
        self.assertEqual(self.store.m5.list_consumptions(consumer="index", state="done"), [])
        calls = []
        with self.assertRaises(StoreError):
            self.store.m5.consume_event("index", "event", {"kind": "index"}, lambda: calls.append(1))
        self.assertEqual(calls, [])

    def test_other_requests_proceed_while_an_effect_runs(self):
        self.event()
        started, release = threading.Event(), threading.Event()
        results = {}

        def slow():
            started.set()
            release.wait(30)
            return self.store.create_task("slow-task", self.task("slow"), "lead")

        def run(name, consumer, operation):
            try:
                results[name] = self.store.m5.consume_event(consumer, "event", {}, operation)
            except StoreError as error:
                results[name] = error

        worker = threading.Thread(target=run, args=("slow", "index", slow))
        worker.start()
        try:
            self.assertTrue(started.wait(30))
            other = threading.Thread(target=run, args=("other", "views", lambda: {"rebuilt": True}))
            other.start()
            other.join(30)
            self.assertFalse(other.is_alive(), "store lock held while an event effect runs")
            self.assertEqual((results["other"], results.get("slow")), ({"rebuilt": True}, None))
            # The first claim is still processing, so the same key is refused, not replayed.
            with self.assertRaises(StoreError) as caught:
                self.store.m5.consume_event("index", "event", {}, lambda: self.fail("replayed"))
            self.assertEqual((caught.exception.code, self.store.m5.consumption("index", "event")["state"]),
                             ("CONFLICT", "processing"))
        finally:
            release.set()
            worker.join(30)
        self.assertFalse(worker.is_alive())
        self.assertEqual((results["slow"]["id"], self.store.m5.consumption("index", "event")["state"]), ("slow-task", "done"))

    def test_event_consumption_cannot_run_inside_an_outer_transaction(self):
        self.event()
        calls = []
        with self.store._write():
            with self.assertRaises(StoreError):
                self.store.m5.consume_event("index", "event", {}, lambda: calls.append(1))
        self.assertEqual((calls, self.store.m5.consumption("index", "event")), ([], None))


if __name__ == "__main__":
    unittest.main()
