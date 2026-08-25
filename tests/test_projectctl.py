from __future__ import annotations

import hashlib
import json
import fcntl
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml


PROJECTCTL = Path(__file__).resolve().parents[1] / "projectctl.py"


class ProjectCtlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "demo-project"
        self.root.mkdir()
        self._write_fixture()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _write(self, relative: str, content: str = "complete\n") -> None:
        path = self.root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    def _node(
        self,
        node_id: str,
        *,
        depends_on: list[str],
        kind: str,
        risk: str,
        route_class: str,
        reviewer_route: str,
        deliverable: str,
        goal: str,
        command: str | None,
    ) -> dict:
        loop_log = f"4.eval/loops/{node_id}.md"
        return {
            "id": node_id,
            "title": node_id.replace("_", " ").title(),
            "kind": kind,
            "objective": f"Produce and verify {deliverable}",
            "depends_on": depends_on,
            "risk": risk,
            "route_class": route_class,
            "owner_role": "human_owner" if kind == "human_gate" else "executor",
            "read_scope": ["README.md"],
            "write_scope": [str(Path(deliverable).parent), loop_log],
            "resources": [goal],
            "deliverables": [deliverable],
            "verification": {
                "commands": [command] if command else [],
                "acceptance_criteria": [f"{deliverable} exists and is independently reviewed"],
                "evidence_paths": [deliverable, loop_log],
            },
            "budget": {
                "max_worker_rounds": 2,
                "max_frontier_calls": 1 if route_class == "frontier" else 0,
                "soft_token_budget": 1000,
                "max_cost_cny": None,
                "max_elapsed_minutes": 2,
            },
            "review_policy": {
                "required": True,
                "reviewer_role": "reviewer",
                "route_class": reviewer_route,
                "independent_from_executor": True,
            },
            "stop_conditions": {
                "success": "checks pass and reviewer accepts",
                "blocked": "a required dependency is unavailable",
                "failed": "objective cannot be met in scope",
                "budget": "declared budget is exhausted",
                "safety": "next action crosses an approval boundary",
            },
        }

    def _write_fixture(self) -> None:
        self._write(
            "README.md",
            """---
project-id: demo-project
domain: demo
scenario: project
stage: design
execution-mode: graph
risk-tier: medium
owner: tester
started: 2026-07-30
last-updated: 2026-07-30
key-links:
  repo: ""
  prd: ""
  eval-report: ""
  dingtalk-project: ""
---

# Demo Project
""",
        )
        for relative in (
            "AGENTS.md",
            "0.context/README.md",
            "1.design/decision-log.md",
            "1.design/model-routing.md",
            "4.eval/baseline.md",
        ):
            self._write(relative)
        self._write(
            "4.eval/control/dingtalk-sync.yaml",
            """enabled: false
external_project_key: ""
record_id: ""
record_url: ""
status: not_requested
last_sync_at: null
last_error: ""
""",
        )
        self._write("3.prompts/goals/build.md")
        self._write("3.prompts/goals/final_gate.md")
        self._write("4.eval/loops/build.md", "build loop evidence\n")
        self._write("4.eval/loops/final_gate.md", "final gate loop evidence\n")
        graph = {
            "schema_version": "1.0",
            "project_id": "demo-project",
            "graph_revision": 1,
            "state_control": {
                "event_log": "4.eval/control/events.jsonl",
                "status_projection": "PROJECT-STATUS.md",
                "loop_log_directory": "4.eval/loops",
            },
            "policies": {
                "max_parallel_nodes": 2,
                "independent_review_required": True,
                "evidence_required_before_submission": True,
                "project_budget": {
                    "max_worker_rounds": 5,
                    "max_frontier_calls": 2,
                    "soft_token_budget": 10000,
                    "max_cost_cny": None,
                    "max_elapsed_hours": 8,
                },
            },
            "nodes": [
                self._node(
                    "build",
                    depends_on=[],
                    kind="task",
                    risk="low",
                    route_class="economy",
                    reviewer_route="balanced",
                    deliverable="2.code/out.txt",
                    goal="3.prompts/goals/build.md",
                    command=(
                        f"{sys.executable} -c \"from pathlib import Path; "
                        "assert Path('2.code/out.txt').read_text() == 'ok'\""
                    ),
                ),
                self._node(
                    "final_gate",
                    depends_on=["build"],
                    kind="human_gate",
                    risk="critical",
                    route_class="human",
                    reviewer_route="human",
                    deliverable="4.eval/reports/final.md",
                    goal="3.prompts/goals/final_gate.md",
                    command=None,
                ),
            ],
        }
        self._write("work-graph.yaml", yaml.safe_dump(graph, sort_keys=False, allow_unicode=True))

    def run_cli(self, *arguments: str, expected: int = 0) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [
                sys.executable,
                str(PROJECTCTL),
                "--project",
                str(self.root),
                "--format",
                "json",
                *arguments,
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        if result.returncode != expected:
            self.fail(
                f"command {arguments} returned {result.returncode}\n"
                f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
            )
        return result

    def result_json(self, *arguments: str) -> object:
        result = self.run_cli(*arguments)
        return json.loads(result.stdout)["result"]

    def _load_graph(self) -> dict:
        return yaml.safe_load((self.root / "work-graph.yaml").read_text(encoding="utf-8"))

    def _save_graph(self, graph: dict) -> None:
        (self.root / "work-graph.yaml").write_text(
            yaml.safe_dump(graph, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )

    def _events(self) -> list[dict]:
        event_path = self.root / "4.eval/control/events.jsonl"
        return [
            json.loads(line)
            for line in event_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    def _latest_event(self, event_type: str, node_id: str | None = None) -> dict:
        return next(
            event
            for event in reversed(self._events())
            if event["event_type"] == event_type
            and (node_id is None or event.get("node_id") == node_id)
        )

    def _init(self) -> None:
        self.result_json("init", "--project-id", "demo-project", "--actor", "planner")

    def _start_build(self, actor: str = "worker-a") -> None:
        self.result_json("start", "build", "--actor", actor, "--model", "glm")

    def _record_build_loop(self, note: str = "iteration completed") -> None:
        path = self.root / "4.eval/loops/build.md"
        previous = path.read_text(encoding="utf-8") if path.exists() else ""
        path.write_text(previous + f"\n- {note}\n", encoding="utf-8")

    def _submit_build(self, actor: str = "worker-a") -> dict:
        self._write("2.code/out.txt", "ok")
        self._record_build_loop()
        return self.result_json(
            "submit",
            "build",
            "--actor",
            actor,
            "--summary",
            "implemented and verified",
        )

    def _review_build(self, decision: str = "accept") -> dict:
        self._write("4.eval/reports/build-review.md", f"independent {decision}\n")
        arguments = [
            "review",
            "build",
            "--decision",
            decision,
            "--reviewer",
            "reviewer-b",
            "--route-class",
            "balanced",
            "--model",
            "kimi",
            "--report",
            "4.eval/reports/build-review.md",
            "--reason",
            f"independent review decision: {decision}",
        ]
        if decision == "rework":
            arguments.extend(["--blocker", "acceptance evidence needs revision"])
        return self.result_json(*arguments)

    def test_full_node_lifecycle_and_dependency_unlock(self) -> None:
        initialized = self.result_json("init", "--project-id", "demo-project", "--actor", "planner")
        self.assertTrue(initialized["initialized"])
        self.assertFalse(
            self.result_json("init", "--project-id", "demo-project", "--actor", "planner")[
                "initialized"
            ]
        )

        ready = self.result_json("next")
        self.assertEqual([node["id"] for node in ready], ["build"])

        self.result_json("start", "build", "--actor", "worker-a", "--model", "glm")
        self._write("2.code/out.txt", "ok")
        self._record_build_loop()
        submitted = self.result_json(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "implemented and verified",
            "--input-tokens",
            "100",
            "--output-tokens",
            "50",
        )
        self.assertEqual(submitted["state"], "submitted")
        self.assertTrue((self.root / submitted["manifest"]).is_file())

        self._write("4.eval/reports/build-review.md", "independent review pass\n")
        reviewed = self.result_json(
            "review",
            "build",
            "--decision",
            "accept",
            "--reviewer",
            "reviewer-b",
            "--route-class",
            "balanced",
            "--model",
            "kimi",
            "--report",
            "4.eval/reports/build-review.md",
            "--reason",
            "all checks and acceptance criteria pass",
        )
        self.assertEqual(reviewed["state"], "accepted")
        self.assertEqual([node["id"] for node in self.result_json("next")], ["final_gate"])
        self.assertTrue((self.root / "PROJECT-STATUS.md").is_file())
        self.assertTrue(self.result_json("validate")["valid"])

        # Working files are mutable after acceptance; durable validation is
        # against the immutable snapshots captured by submit/review.
        manifest = json.loads((self.root / submitted["manifest"]).read_text(encoding="utf-8"))
        self._write("2.code/out.txt", "changed by a downstream node")
        self._write("4.eval/reports/build-review.md", "working copy amended later\n")
        self.assertTrue(self.result_json("validate")["valid"])

        review_event = self._latest_event("node_accepted", "build")
        review = json.loads(
            (self.root / review_event["metadata"]["review_path"]).read_text(encoding="utf-8")
        )
        immutable_paths = (
            manifest["artifacts"][0]["snapshot_path"],
            manifest["checks"][0]["log_path"],
            review["report"]["snapshot_path"],
        )
        expected_errors = (
            "immutable snapshot drift",
            "verification log drift",
            "immutable snapshot drift",
        )
        for relative, expected_error in zip(immutable_paths, expected_errors, strict=True):
            path = self.root / relative
            original = path.read_bytes()
            with self.subTest(immutable_evidence=relative):
                path.write_bytes(original + b"\ntampered\n")
                drift = self.run_cli("validate", expected=1)
                self.assertIn(expected_error, json.loads(drift.stdout)["error"])
                path.write_bytes(original)
                self.assertTrue(self.result_json("validate")["valid"])

    def test_executor_cannot_review_own_submission(self) -> None:
        self.result_json("init", "--actor", "planner")
        self.result_json("start", "build", "--actor", "same-agent", "--model", "glm")
        self._write("2.code/out.txt", "ok")
        self._record_build_loop()
        self.result_json(
            "submit",
            "build",
            "--actor",
            "same-agent",
            "--summary",
            "ready",
        )
        self._write("4.eval/reports/review.md", "looks good\n")
        result = self.run_cli(
            "review",
            "build",
            "--decision",
            "accept",
            "--reviewer",
            "same-agent",
            "--route-class",
            "balanced",
            "--model",
            "kimi",
            "--report",
            "4.eval/reports/review.md",
            "--reason",
            "self review",
            expected=1,
        )
        self.assertIn("independent", json.loads(result.stdout)["error"])

    def test_cycle_is_rejected(self) -> None:
        graph_path = self.root / "work-graph.yaml"
        graph = yaml.safe_load(graph_path.read_text(encoding="utf-8"))
        graph["nodes"][0]["depends_on"] = ["final_gate"]
        graph_path.write_text(
            yaml.safe_dump(graph, sort_keys=False, allow_unicode=True),
            encoding="utf-8",
        )
        result = self.run_cli("validate", "--static-only", expected=1)
        self.assertIn("cycle", json.loads(result.stdout)["error"])

    def test_placeholder_is_rejected(self) -> None:
        self._write("0.context/README.md", "owner: <owner>\n")
        result = self.run_cli("validate", "--static-only", expected=1)
        self.assertIn("placeholder", json.loads(result.stdout)["error"])

    def test_block_and_resume_ready_node(self) -> None:
        self.result_json("init", "--actor", "planner")
        self._write("4.eval/reports/blocker.md", "missing approved input\n")
        self.result_json(
            "block",
            "build",
            "--actor",
            "planner",
            "--reason",
            "dependency outside graph is unavailable",
            "--required-action",
            "owner supplies approved input",
            "--evidence",
            "4.eval/reports/blocker.md",
        )
        self.assertEqual(self.result_json("next"), [])
        block_event = self._latest_event("node_blocked", "build")
        block_snapshot = self.root / block_event["metadata"]["evidence_snapshots"][0][
            "snapshot_path"
        ]
        self._write("4.eval/reports/blocker.md", "live note was updated\n")
        self.assertTrue(self.result_json("validate")["valid"])
        original = block_snapshot.read_bytes()
        block_snapshot.write_bytes(original + b"\ntampered\n")
        self.assertIn(
            "immutable snapshot drift",
            json.loads(self.run_cli("validate", expected=1).stdout)["error"],
        )
        block_snapshot.write_bytes(original)
        resumed = self.result_json(
            "resume",
            "build",
            "--actor",
            "planner",
            "--reason",
            "approved input is now available",
        )
        self.assertEqual(resumed["state"], "ready")
        self.assertEqual([node["id"] for node in self.result_json("next")], ["build"])

    def test_start_requires_initialized_event_ledger(self) -> None:
        result = self.run_cli(
            "start",
            "build",
            "--actor",
            "worker-a",
            "--model",
            "glm",
            expected=1,
        )
        self.assertIn("event ledger is not initialized", json.loads(result.stdout)["error"])

    def test_event_hash_chain_tampering_is_rejected(self) -> None:
        self._init()
        event_path = self.root / "4.eval/control/events.jsonl"
        events = self._events()
        events[0]["reason"] = "history was rewritten"
        unhashed = dict(events[0])
        unhashed.pop("event_sha256")
        events[0]["event_sha256"] = hashlib.sha256(
            json.dumps(
                unhashed,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()
        event_path.write_text(
            "\n".join(json.dumps(event, sort_keys=True) for event in events) + "\n",
            encoding="utf-8",
        )
        result = self.run_cli("validate", expected=1)
        error = json.loads(result.stdout)["error"]
        self.assertIn("prev_event_sha256 chain mismatch", error)

    def test_ledger_head_detects_tail_truncation(self) -> None:
        self._init()
        self._start_build()
        event_path = self.root / "4.eval/control/events.jsonl"
        lines = event_path.read_text(encoding="utf-8").splitlines()
        event_path.write_text("\n".join(lines[:-1]) + "\n", encoding="utf-8")
        result = self.run_cli("validate", expected=1)
        self.assertIn("event ledger may be truncated", json.loads(result.stdout)["error"])

    def test_node_contract_change_after_submit_requires_revision_and_cannot_accept_stale_work(
        self,
    ) -> None:
        self._init()
        self._start_build()
        self._submit_build()

        graph = self._load_graph()
        graph["nodes"][0]["verification"]["acceptance_criteria"].append(
            "new criterion added after submission"
        )
        self._save_graph(graph)
        unchanged_revision = self.run_cli("init", "--actor", "planner", expected=1)
        self.assertIn(
            "changed without incrementing graph_revision",
            json.loads(unchanged_revision.stdout)["error"],
        )

        graph["graph_revision"] = 2
        self._save_graph(graph)
        amendment = self.result_json("init", "--actor", "planner")
        self.assertTrue(amendment["graph_validation_created"])
        self._write("4.eval/reports/build-review.md", "stale work must not pass\n")
        rejected = self.run_cli(
            "review",
            "build",
            "--decision",
            "accept",
            "--reviewer",
            "reviewer-b",
            "--route-class",
            "balanced",
            "--model",
            "kimi",
            "--report",
            "4.eval/reports/build-review.md",
            "--reason",
            "attempt to accept a stale submission",
            expected=1,
        )
        self.assertIn("node contract changed after submission", json.loads(rejected.stdout)["error"])

    def test_max_parallel_nodes_is_enforced(self) -> None:
        graph = self._load_graph()
        graph["policies"]["max_parallel_nodes"] = 1
        self._write("3.prompts/goals/parallel.md")
        self._write("4.eval/loops/parallel.md", "parallel loop evidence\n")
        graph["nodes"].insert(
            1,
            self._node(
                "parallel",
                depends_on=[],
                kind="task",
                risk="low",
                route_class="economy",
                reviewer_route="balanced",
                deliverable="5.deploy/parallel.txt",
                goal="3.prompts/goals/parallel.md",
                command=f"{sys.executable} -c \"print('ok')\"",
            ),
        )
        self._save_graph(graph)
        self._init()
        self._start_build()
        result = self.run_cli(
            "start",
            "parallel",
            "--actor",
            "worker-b",
            "--model",
            "glm",
            expected=1,
        )
        self.assertIn("max_parallel_nodes reached: 1/1", json.loads(result.stdout)["error"])

    def test_submit_requires_all_declared_evidence_paths(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["verification"]["evidence_paths"] = [
            "4.eval/reports/missing-proof.md",
            "4.eval/loops/build.md",
        ]
        self._save_graph(graph)
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop()
        result = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "deliverable exists but declared evidence does not",
            expected=1,
        )
        self.assertIn("artifact does not exist", json.loads(result.stdout)["error"])
        self.assertIn("missing-proof.md", json.loads(result.stdout)["error"])

    def test_verification_failed_manifest_and_snapshots_are_validated(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["verification"]["commands"] = [
            f"{sys.executable} -c \"raise SystemExit(7)\""
        ]
        self._save_graph(graph)
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "failed output")
        self._record_build_loop("verification failed")
        failed = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "verification is expected to fail",
            expected=1,
        )
        self.assertIn("verification failed", json.loads(failed.stdout)["error"])
        self.assertTrue(self.result_json("validate")["valid"])
        failure_event = self._latest_event("verification_failed", "build")
        manifest = json.loads(
            (self.root / failure_event["metadata"]["manifest_path"]).read_text(encoding="utf-8")
        )
        snapshot = self.root / manifest["evidence"][0]["snapshot_path"]
        snapshot.write_bytes(snapshot.read_bytes() + b"\ntampered\n")
        result = self.run_cli("validate", expected=1)
        self.assertIn("immutable snapshot drift", json.loads(result.stdout)["error"])

    def test_rework_review_snapshot_is_validated(self) -> None:
        self._init()
        self._start_build()
        self._submit_build()
        reviewed = self._review_build("rework")
        self.assertEqual(reviewed["state"], "rework")
        self.assertTrue(self.result_json("validate")["valid"])
        review_event = self._latest_event("node_rework", "build")
        review = json.loads(
            (self.root / review_event["metadata"]["review_path"]).read_text(encoding="utf-8")
        )
        snapshot = self.root / review["report"]["snapshot_path"]
        snapshot.write_bytes(snapshot.read_bytes() + b"\ntampered\n")
        result = self.run_cli("validate", expected=1)
        self.assertIn("immutable snapshot drift", json.loads(result.stdout)["error"])

    def test_fail_moves_running_node_to_terminal_failed_state(self) -> None:
        self._init()
        self._start_build()
        self._write("4.eval/reports/failure.md", "cannot proceed in declared scope\n")
        result = self.result_json(
            "fail",
            "build",
            "--actor",
            "worker-a",
            "--reason",
            "objective cannot be met in scope",
            "--evidence",
            "4.eval/reports/failure.md",
        )
        self.assertEqual(result["state"], "failed")
        status = self.result_json("status")
        self.assertEqual(status["states"]["failed"], 1)
        self.assertTrue(self.result_json("validate")["valid"])
        failure_event = self._latest_event("node_failed", "build")
        snapshot = self.root / failure_event["metadata"]["evidence_snapshots"][0][
            "snapshot_path"
        ]
        snapshot.write_bytes(snapshot.read_bytes() + b"\ntampered\n")
        result = self.run_cli("validate", expected=1)
        self.assertIn("immutable snapshot drift", json.loads(result.stdout)["error"])

    def test_declared_executor_and_reviewer_roles_are_enforced(self) -> None:
        self._init()
        wrong_start = self.run_cli(
            "start",
            "build",
            "--actor",
            "worker-a",
            "--role",
            "reviewer",
            "--model",
            "glm",
            expected=1,
        )
        self.assertIn("does not match node owner_role", json.loads(wrong_start.stdout)["error"])
        self._start_build()
        self._submit_build()
        self._write("4.eval/reports/build-review.md", "review\n")
        wrong_review = self.run_cli(
            "review",
            "build",
            "--decision",
            "accept",
            "--reviewer",
            "reviewer-b",
            "--role",
            "executor",
            "--route-class",
            "balanced",
            "--model",
            "kimi",
            "--report",
            "4.eval/reports/build-review.md",
            "--reason",
            "wrong role",
            expected=1,
        )
        self.assertIn("does not match required", json.loads(wrong_review.stdout)["error"])

    def test_accept_rejects_blockers_and_unresolved_items(self) -> None:
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop("unresolved item discovered")
        self.result_json(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "contains a known unresolved item",
            "--unresolved",
            "edge case still fails",
        )
        self._write("4.eval/reports/build-review.md", "review\n")
        blocked_accept = self.run_cli(
            "review",
            "build",
            "--decision",
            "accept",
            "--reviewer",
            "reviewer-b",
            "--route-class",
            "balanced",
            "--model",
            "kimi",
            "--report",
            "4.eval/reports/build-review.md",
            "--reason",
            "cannot accept",
            "--blocker",
            "blocking defect",
            expected=1,
        )
        self.assertIn("cannot contain blockers", json.loads(blocked_accept.stdout)["error"])
        unresolved_accept = self.run_cli(
            "review",
            "build",
            "--decision",
            "accept",
            "--reviewer",
            "reviewer-b",
            "--route-class",
            "balanced",
            "--model",
            "kimi",
            "--report",
            "4.eval/reports/build-review.md",
            "--reason",
            "cannot accept unresolved work",
            expected=1,
        )
        self.assertIn("unresolved_items", json.loads(unresolved_accept.stdout)["error"])

    def test_nan_usage_argument_is_rejected_by_cli(self) -> None:
        result = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "bad accounting input",
            "--cost-cny",
            "NaN",
            expected=2,
        )
        self.assertEqual(result.stdout, "")
        self.assertIn("must be finite and >= 0", result.stderr)

    def test_state_control_paths_and_control_directory_deliverables_are_rejected(
        self,
    ) -> None:
        graph = self._load_graph()
        graph["state_control"]["status_projection"] = "README.md"
        self._save_graph(graph)
        result = self.run_cli("validate", "--static-only", expected=1)
        self.assertIn(
            "state_control.status_projection must be 'PROJECT-STATUS.md'",
            json.loads(result.stdout)["error"],
        )

        graph["state_control"]["status_projection"] = "PROJECT-STATUS.md"
        graph["nodes"][0]["write_scope"] = [
            "4.eval/control/rogue",
            "4.eval/loops/build.md",
        ]
        graph["nodes"][0]["deliverables"] = ["4.eval/control/rogue/out.txt"]
        graph["nodes"][0]["verification"]["evidence_paths"] = [
            "4.eval/control/rogue/out.txt",
            "4.eval/loops/build.md",
        ]
        self._save_graph(graph)
        result = self.run_cli("validate", "--static-only", expected=1)
        error = json.loads(result.stdout)["error"]
        self.assertIn("overlaps protected control state", error)
        self.assertIn("4.eval/control/rogue/out.txt", error)

    def test_loop_log_contract_and_positive_elapsed_budget_are_required(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["verification"]["evidence_paths"] = ["2.code/out.txt"]
        graph["nodes"][0]["budget"]["max_elapsed_minutes"] = 0
        graph["policies"]["project_budget"]["max_elapsed_hours"] = 0
        self._save_graph(graph)
        result = self.run_cli("validate", "--static-only", expected=1)
        error = json.loads(result.stdout)["error"]
        self.assertIn("durable loop log", error)
        self.assertIn("must be a finite number > 0", error)

    def test_submit_requires_loop_log_update_for_current_attempt(self) -> None:
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        result = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "executor forgot the current attempt log",
            expected=1,
        )
        self.assertIn("updated after start", json.loads(result.stdout)["error"])

    def test_additional_loop_usage_is_budgeted(self) -> None:
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop("multiple additional rounds")
        worker_result = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "over-reported rounds must stop",
            "--additional-worker-rounds",
            "2",
            expected=1,
        )
        self.assertIn("worker rounds budget exceeded", json.loads(worker_result.stdout)["error"])
        frontier_result = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "unbudgeted frontier call",
            "--additional-frontier-calls",
            "1",
            expected=1,
        )
        self.assertIn("frontier calls budget exceeded", json.loads(frontier_result.stdout)["error"])

    def test_verification_commands_share_one_remaining_time_budget(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["budget"]["max_elapsed_minutes"] = 0.005
        graph["nodes"][0]["verification"]["commands"] = [
            f"{sys.executable} -c \"import time; time.sleep(0.2)\"",
            f"{sys.executable} -c \"import time; time.sleep(0.2)\"",
        ]
        self._save_graph(graph)
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop("time-boxed verification")
        started = time.monotonic()
        result = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "shared deadline should stop later checks",
            expected=1,
        )
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.8)
        self.assertIn("verification failed", json.loads(result.stdout)["error"])
        event = self._latest_event("verification_failed", "build")
        manifest = json.loads(
            (self.root / event["metadata"]["manifest_path"]).read_text(encoding="utf-8")
        )
        self.assertTrue(any(check["timed_out"] for check in manifest["checks"]))

    def test_mutation_reloads_graph_after_waiting_for_project_lock(self) -> None:
        self._init()
        lock_path = self.root / "4.eval/control/.projectctl.lock"
        with lock_path.open("a+", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            process = subprocess.Popen(
                [
                    sys.executable,
                    str(PROJECTCTL),
                    "--project",
                    str(self.root),
                    "--format",
                    "json",
                    "start",
                    "build",
                    "--actor",
                    "worker-a",
                    "--model",
                    "glm",
                ],
                text=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
            time.sleep(0.1)
            graph = self._load_graph()
            graph["graph_revision"] = 2
            graph["nodes"][0]["objective"] = "changed while start waits for lock"
            self._save_graph(graph)
            fcntl.flock(lock.fileno(), fcntl.LOCK_UN)
        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 1, f"stdout:\n{stdout}\nstderr:\n{stderr}")
        self.assertIn("current graph revision/hash is not validated", json.loads(stdout)["error"])
        self.assertFalse(
            any(event["event_type"] == "node_started" for event in self._events())
        )

    def test_status_does_not_wait_for_long_verification(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["verification"]["commands"] = [
            (
                f"{sys.executable} -c \"import time; from pathlib import Path; "
                "time.sleep(1.5); assert Path('2.code/out.txt').read_text() == 'ok'\""
            )
        ]
        self._save_graph(graph)
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop("slow verification prepared")
        process = subprocess.Popen(
            [
                sys.executable,
                str(PROJECTCTL),
                "--project",
                str(self.root),
                "--format",
                "json",
                "submit",
                "build",
                "--actor",
                "worker-a",
                "--summary",
                "slow deterministic verification",
            ],
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        evidence_root = self.root / "4.eval/control/evidence/build/attempt-001"
        deadline = time.monotonic() + 2
        while not evidence_root.exists() and time.monotonic() < deadline:
            time.sleep(0.01)
        self.assertTrue(evidence_root.exists(), "submit never entered verification phase")

        started = time.monotonic()
        status = self.result_json("status")
        status_elapsed = time.monotonic() - started
        self.assertLess(status_elapsed, 0.75)
        self.assertEqual(status["states"]["running"], 1)

        stdout, stderr = process.communicate(timeout=5)
        self.assertEqual(process.returncode, 0, f"stdout:\n{stdout}\nstderr:\n{stderr}")
        self.assertEqual(json.loads(stdout)["result"]["state"], "submitted")


if __name__ == "__main__":
    unittest.main()
