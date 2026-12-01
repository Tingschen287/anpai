from __future__ import annotations

import hashlib
import json
import fcntl
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

import yaml


PROJECTCTL = Path(__file__).resolve().parents[1] / "projectctl.py"
# attempt 7 曾有的调试开关名。attempt 8 起已删除；测试在「设置了它」的环境下也要求零命中。
READ_DEBUG_ENV = "PROJECTCTL_READ_DEBUG"


def cli_env(**extra: str) -> dict[str, str]:
    """子进程环境：去掉旧调试开关后再叠加 extra。"""
    env = {key: value for key, value in os.environ.items() if key != READ_DEBUG_ENV}
    env.update(extra)
    return env


# 读取错误测试在这些环境下各跑一遍：不设置、以及设置旧调试开关的几种取值。
READ_ERROR_ENVS = (
    {},
    {READ_DEBUG_ENV: "1"},
    {READ_DEBUG_ENV: "true"},
)


class ProjectCtlTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name) / "demo-project"
        self.root.mkdir()
        self._write_fixture()

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def _module(self, name: str = "projectctl_test_module"):
        import importlib.util

        spec = importlib.util.spec_from_file_location(name, PROJECTCTL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module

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

    def run_cli(
        self,
        *arguments: str,
        expected: int = 0,
        output_format: str = "json",
        env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        result = subprocess.run(
            [
                sys.executable,
                str(PROJECTCTL),
                "--project",
                str(self.root),
                "--format",
                output_format,
                *arguments,
            ],
            text=True,
            capture_output=True,
            check=False,
            env=env if env is not None else cli_env(),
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

    def test_review_tokens_do_not_consume_executor_token_budget(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["budget"]["soft_token_budget"] = 50
        self._save_graph(graph)
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop()
        self.result_json(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "under executor token budget",
            "--input-tokens",
            "20",
            "--output-tokens",
            "10",
        )
        self._write("4.eval/reports/build-review.md", "independent accept\n")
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
            "review tokens must not deadlock accept",
            "--input-tokens",
            "80",
            "--output-tokens",
            "20",
        )
        self.assertEqual(reviewed["decision"], "accept")
        self.assertEqual(reviewed["state"], "accepted")

    def test_soft_token_budget_warns_instead_of_blocking_submit(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["budget"]["soft_token_budget"] = 10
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
            "soft token overage is advisory",
            "--input-tokens",
            "40",
            "--output-tokens",
            "40",
        )
        payload = json.loads(result.stdout)
        self.assertTrue(payload["ok"])
        self.assertIn("node soft token budget reached", result.stderr)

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

    def test_start_expectations_reject_without_writes_and_keep_legacy_options(self) -> None:
        self._init()
        ledger = self.root / "4.eval/control/events.jsonl"
        status = self.root / "PROJECT-STATUS.md"
        before = (ledger.read_bytes(), status.read_bytes())
        base = ("start", "build", "--actor", "worker-a", "--model", "glm")
        for option, value in (("--expected-status", "rework"), ("--expected-attempt", "1")):
            with self.subTest(option=option):
                self.run_cli(*base, option, value, expected=1)
                self.assertEqual((ledger.read_bytes(), status.read_bytes()), before)
        started = self.result_json("start", "build", "--act", "worker-a", "--mod", "glm",
                                   "--expected-status", "ready", "--expected-attempt", "0")
        self.assertEqual(started["attempt"], 1)

    def test_start_expected_attempt_concurrent_requests_only_start_once(self) -> None:
        from concurrent.futures import ThreadPoolExecutor
        self._init()
        command = [sys.executable, str(PROJECTCTL), "--project", str(self.root), "--format", "json",
                   "start", "build", "--actor", "worker-a", "--model", "glm",
                   "--expected-status", "ready", "--expected-attempt", "0"]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(lambda _: subprocess.run(command, capture_output=True, text=True), range(2)))
        self.assertCountEqual([result.returncode for result in results], [0, 1])
        self.assertEqual(sum(e["event_type"] == "node_started" for e in self._events()), 1)

    def test_start_expected_options_are_not_abbreviated(self) -> None:
        self._init()
        base = ("start", "build", "--actor", "worker-a", "--model", "glm")
        self.run_cli(*base, "--expected-s", "ready", expected=2)
        self.assertFalse(any(e["event_type"] == "node_started" for e in self._events()))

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

    def test_resume_failed_node_returns_ready(self) -> None:
        self._init()
        self._start_build()
        self._write("4.eval/reports/failure.md", "cannot proceed in declared scope\n")
        self.result_json(
            "fail",
            "build",
            "--actor",
            "worker-a",
            "--reason",
            "objective cannot be met in scope",
            "--evidence",
            "4.eval/reports/failure.md",
        )
        resumed = self.result_json(
            "resume",
            "build",
            "--actor",
            "planner",
            "--reason",
            "retry after mistaken fail",
        )
        self.assertEqual(resumed["state"], "ready")
        self.assertEqual([node["id"] for node in self.result_json("next")], ["build"])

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

    def test_empty_unresolved_string_does_not_block_accept(self) -> None:
        """`--unresolved ''` 是「没有未解决项」，不是「有一个空的未解决项」。

        真实事故：执行者传了空串，manifest 得到 [""]，accept 闸门判列表真假
        因而拒绝放行，一次实质通过的评审被迫走 rework 通道。
        """
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop("nothing unresolved")
        submitted = self.result_json(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "no unresolved items",
            "--unresolved",
            "",
            "--unresolved",
            "   ",
        )
        manifest = json.loads(
            (self.root / submitted["manifest"]).read_text(encoding="utf-8")
        )
        self.assertEqual(manifest["unresolved_items"], [])
        self._write("4.eval/reports/build-review.md", "review\n")
        self.result_json(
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
            "empty unresolved strings must not block",
        )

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
            "--confirm-unresolved",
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
        from unittest import mock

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
        module = self._module("projectctl_shared_verification_budget")
        now = [100.0]
        timeouts = []

        def fake_run(command, *, timeout, **kwargs):
            timeouts.append(timeout)
            now[0] += min(0.2, timeout)
            if timeout < 0.2:
                raise subprocess.TimeoutExpired(command, timeout)
            return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

        with (
            mock.patch.object(module.time, "monotonic", side_effect=lambda: now[0]),
            mock.patch.object(module.subprocess, "run", side_effect=fake_run),
        ):
            code, output = self._run_main(
                module,
                "submit",
                "build",
                "--actor",
                "worker-a",
                "--summary",
                "shared deadline should stop later checks",
            )
        self.assertEqual(code, 1, output)
        self.assertIn("verification failed", json.loads(output)["error"])
        event = self._latest_event("verification_failed", "build")
        manifest = json.loads(
            (self.root / event["metadata"]["manifest_path"]).read_text(encoding="utf-8")
        )
        self.assertEqual(len(timeouts), 2)
        self.assertAlmostEqual(timeouts[0], 0.3)
        self.assertAlmostEqual(timeouts[1], 0.1)
        self.assertEqual(
            [check["timed_out"] for check in manifest["checks"]],
            [False, True],
        )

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

    # ---- opt-in policies: node_budget_overrun / contract_amendment ----

    def _set_policies(self, **policies: object) -> None:
        graph = self._load_graph()
        graph["policies"].update(policies)
        self._save_graph(graph)

    def _revise_build_and_init(self, mutate) -> dict:
        graph = self._load_graph()
        mutate(graph["nodes"][0])
        graph["graph_revision"] += 1
        self._save_graph(graph)
        self._init()
        return graph["nodes"][0]

    def _add_build_criterion(self, node: dict) -> None:
        node["verification"]["acceptance_criteria"].append(
            "owner-approved criterion added while running"
        )

    def _amend_build(
        self, quote: str = "可以，按新验收标准继续这一轮", *, expected: int = 0
    ) -> subprocess.CompletedProcess[str]:
        return self.run_cli(
            "amend",
            "build",
            "--actor",
            "planner",
            "--owner-quote",
            quote,
            "--reason",
            "owner approved an acceptance criterion change",
            expected=expected,
        )

    @staticmethod
    def _canonical_sha256(value: dict) -> str:
        return hashlib.sha256(
            json.dumps(
                value,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            ).encode("utf-8")
        ).hexdigest()

    def _rewrite_ledger(self, events: list[dict]) -> None:
        """Re-seal a modified ledger so only semantic checks can catch the change."""
        previous = "0" * 64
        for event in events:
            event["prev_event_sha256"] = previous
            event.pop("event_sha256", None)
            event["event_sha256"] = self._canonical_sha256(event)
            previous = event["event_sha256"]
        control = self.root / "4.eval/control"
        (control / "events.jsonl").write_text(
            "".join(
                json.dumps(event, ensure_ascii=False, sort_keys=True) + "\n"
                for event in events
            ),
            encoding="utf-8",
        )
        last = events[-1]
        head = {
            "schema_version": "1.0",
            "project_id": last["project_id"],
            "seq": last["seq"],
            "event_id": last["event_id"],
            "event_sha256": last["event_sha256"],
        }
        head["head_sha256"] = self._canonical_sha256(head)
        (control / "ledger-head.json").write_text(json.dumps(head), encoding="utf-8")

    def test_opt_in_policies_are_validated_only_when_present(self) -> None:
        self.assertTrue(self.result_json("validate", "--static-only")["valid"])
        cases = (
            ({"node_budget_overrun": [1]}, "policies.node_budget_overrun must be a mapping"),
            (
                {
                    "node_budget_overrun": {
                        "max_extra_worker_rounds": -1,
                        "max_extra_frontier_calls": 0,
                    }
                },
                "policies.node_budget_overrun.max_extra_worker_rounds must be an integer >= 0",
            ),
            (
                {"node_budget_overrun": {"max_extra_worker_rounds": 1}},
                "policies.node_budget_overrun.max_extra_frontier_calls must be an integer >= 0",
            ),
            (
                {
                    "node_budget_overrun": {
                        "max_extra_worker_rounds": 1,
                        "max_extra_frontier_calls": 0,
                        "max_extra_cost": 5,
                    }
                },
                "policies.node_budget_overrun has unknown keys: max_extra_cost",
            ),
            ({"contract_amendment": "yes"}, "policies.contract_amendment must be one of"),
        )
        for policies, expected_error in cases:
            with self.subTest(policies=policies):
                self._write_fixture()
                self._set_policies(**policies)
                result = self.run_cli("validate", "--static-only", expected=1)
                self.assertIn(expected_error, json.loads(result.stdout)["error"])
        self._write_fixture()
        self._set_policies(
            node_budget_overrun={"max_extra_worker_rounds": 0, "max_extra_frontier_calls": 2},
            contract_amendment="in_place",
        )
        self.assertTrue(self.result_json("validate", "--static-only")["valid"])

    def test_node_overrun_stays_hard_and_unrecorded_without_policy(self) -> None:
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
            "over node rounds without the soft policy",
            "--additional-worker-rounds",
            "2",
            expected=1,
        )
        self.assertIn(
            "node worker rounds budget exceeded: 3 > 2", json.loads(result.stdout)["error"]
        )
        self._submit_build()
        self._review_build()
        self.assertFalse(
            any("budget_overrun" in event["metadata"] for event in self._events())
        )
        status = (self.root / "PROJECT-STATUS.md").read_text(encoding="utf-8")
        self.assertNotIn("节点预算软超支", status)

    def test_soft_node_overrun_within_extra_is_allowed_and_recorded(self) -> None:
        self._set_policies(
            node_budget_overrun={"max_extra_worker_rounds": 1, "max_extra_frontier_calls": 1}
        )
        self._init()
        self._start_build()
        self.assertNotIn(
            "节点预算软超支", (self.root / "PROJECT-STATUS.md").read_text(encoding="utf-8")
        )
        self._write("2.code/out.txt", "ok")
        self._record_build_loop("soft overrun requested")
        beyond_rounds = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "beyond the soft allowance",
            "--additional-worker-rounds",
            "3",
            expected=1,
        )
        self.assertIn(
            "node worker rounds budget exceeded: 4 > 2",
            json.loads(beyond_rounds.stdout)["error"],
        )
        beyond_calls = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "beyond the soft frontier allowance",
            "--additional-frontier-calls",
            "2",
            expected=1,
        )
        self.assertIn(
            "node frontier calls budget exceeded: 2 > 0",
            json.loads(beyond_calls.stdout)["error"],
        )
        within = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "within the soft allowance",
            "--additional-worker-rounds",
            "2",
            "--additional-frontier-calls",
            "1",
        )
        self.assertEqual(json.loads(within.stdout)["result"]["state"], "submitted")
        expected_overrun = [
            "node worker rounds 3 > 2 (soft, within +1)",
            "node frontier calls 1 > 0 (soft, within +1)",
        ]
        for warning in expected_overrun:
            self.assertIn(f"warning: {warning}", within.stderr)
        submitted = self._latest_event("node_submitted", "build")
        self.assertEqual(submitted["metadata"]["budget_overrun"], expected_overrun)
        status = (self.root / "PROJECT-STATUS.md").read_text(encoding="utf-8")
        self.assertIn("## 节点预算软超支", status)
        self.assertIn("| build | submitted | 3/2 | 1/0 |", status)

        self._review_build()
        accepted = self._latest_event("node_accepted", "build")
        self.assertEqual(accepted["metadata"]["budget_overrun"], expected_overrun)
        self.assertTrue(self.result_json("validate")["valid"])

    def test_soft_node_overrun_never_softens_project_budget(self) -> None:
        self._set_policies(
            node_budget_overrun={"max_extra_worker_rounds": 10, "max_extra_frontier_calls": 0}
        )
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
            "node allowance cannot exceed the project budget",
            "--additional-worker-rounds",
            "5",
            expected=1,
        )
        error = json.loads(result.stdout)["error"]
        self.assertIn("project worker rounds budget exceeded: 6 > 5", error)
        self.assertNotIn("node worker rounds budget exceeded", error)

    def test_soft_node_overrun_is_recorded_on_start_and_metadata_is_validated(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["budget"]["max_worker_rounds"] = 1
        graph["policies"]["node_budget_overrun"] = {
            "max_extra_worker_rounds": 1,
            "max_extra_frontier_calls": 0,
        }
        self._save_graph(graph)
        self._init()
        self._start_build()
        self._submit_build()
        self._review_build("rework")
        restarted = self.run_cli("start", "build", "--actor", "worker-a", "--model", "glm")
        self.assertIn(
            "warning: node worker rounds 2 > 1 (soft, within +1)", restarted.stderr
        )
        start = self._latest_event("node_started", "build")
        self.assertEqual(start["attempt"], 2)
        self.assertEqual(
            start["metadata"]["budget_overrun"],
            ["node worker rounds 2 > 1 (soft, within +1)"],
        )
        self.assertTrue(self.result_json("validate")["valid"])

        for malformed in ([], None):
            with self.subTest(budget_overrun=malformed):
                events = self._events()
                events[-1]["metadata"]["budget_overrun"] = malformed
                self._rewrite_ledger(events)
                result = self.run_cli("validate", expected=1)
                self.assertIn(
                    "metadata.budget_overrun must be a non-empty list of strings",
                    json.loads(result.stdout)["error"],
                )

    def test_budget_overrun_metadata_is_opaque_without_policy(self) -> None:
        """A ledger the controller accepted before the policy existed stays valid."""
        self._init()
        self._start_build()
        events = self._events()
        events[-1]["metadata"]["budget_overrun"] = None
        events[-2]["metadata"]["budget_overrun"] = []
        self._rewrite_ledger(events)
        self.assertTrue(self.result_json("validate")["valid"])
        chain = self.result_json("verify-chain")
        self.assertTrue(chain["chain_ok"] and chain["spec_ok"], chain)

    def test_amend_rebinds_running_attempt_through_submit_review_and_verify_chain(
        self,
    ) -> None:
        self._set_policies(contract_amendment="in_place")
        self._init()
        self._start_build()
        start_hash = self._latest_event("node_started", "build")["metadata"][
            "node_spec_sha256"
        ]
        node = self._revise_build_and_init(self._add_build_criterion)
        amended_hash = self._canonical_sha256(node)
        self.assertNotEqual(start_hash, amended_hash)

        # Enabling the policy does not let a silent spec change through.
        self._write("2.code/out.txt", "ok")
        self._record_build_loop()
        unamended = self.run_cli(
            "submit", "build", "--actor", "worker-a", "--summary", "stale contract", expected=1
        )
        self.assertIn(
            "node contract changed after start; block/resume and start a new attempt",
            json.loads(unamended.stdout)["error"],
        )

        amended = json.loads(self._amend_build().stdout)["result"]
        self.assertEqual(amended["state"], "running")
        event = self._latest_event("node_contract_amended", "build")
        self.assertEqual((event["from_status"], event["to_status"]), ("running", "running"))
        self.assertEqual(event["attempt"], 1)
        self.assertEqual(event["graph_revision"], 2)
        self.assertEqual(
            event["metadata"],
            {
                "from_node_spec_sha256": start_hash,
                "to_node_spec_sha256": amended_hash,
                "owner_quote": "可以，按新验收标准继续这一轮",
                "graph_revision": 2,
            },
        )
        self.assertTrue(all(value == 0 for value in event["usage"].values()))
        again = self._amend_build(expected=1)
        self.assertIn(
            "unchanged since start or the last amendment", json.loads(again.stdout)["error"]
        )

        submitted = self._submit_build()
        manifest = json.loads((self.root / submitted["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["node_spec_sha256"], amended_hash)
        self.assertEqual(manifest["attempt"], 1)
        self.assertEqual(self._review_build()["state"], "accepted")
        chain = self.result_json("verify-chain")
        self.assertTrue(chain["chain_ok"], chain)
        self.assertTrue(chain["spec_ok"], chain)
        self.assertTrue(self.result_json("validate")["valid"])
        self.assertIn(
            "owner-approved criterion added while running",
            self.result_json("brief", "build"),
        )

        # Turning the switch off later keeps past amendments valid history.
        graph = self._load_graph()
        del graph["policies"]["contract_amendment"]
        graph["graph_revision"] += 1
        self._save_graph(graph)
        self._init()
        self.assertTrue(self.result_json("validate")["valid"])
        self.assertTrue(self.result_json("verify-chain")["spec_ok"])

    def test_amend_is_refused_and_spec_change_rejected_when_policy_is_off(self) -> None:
        self._init()
        self._start_build()
        self._revise_build_and_init(self._add_build_criterion)
        refused = self._amend_build(expected=1)
        self.assertIn(
            "in-place contract amendment is disabled", json.loads(refused.stdout)["error"]
        )
        self.assertFalse(
            any(event["event_type"] == "node_contract_amended" for event in self._events())
        )
        self._write("2.code/out.txt", "ok")
        self._record_build_loop()
        result = self.run_cli(
            "submit", "build", "--actor", "worker-a", "--summary", "stale contract", expected=1
        )
        self.assertIn(
            "node contract changed after start; block/resume and start a new attempt",
            json.loads(result.stdout)["error"],
        )

    def test_amend_preconditions_are_enforced(self) -> None:
        self._set_policies(contract_amendment="in_place")
        self._init()
        not_running = self._amend_build(expected=1)
        self.assertIn("is ready, not running", json.loads(not_running.stdout)["error"])

        self._start_build()
        unchanged = self._amend_build(expected=1)
        self.assertIn("nothing to amend", json.loads(unchanged.stdout)["error"])

        graph = self._load_graph()
        self._add_build_criterion(graph["nodes"][0])
        graph["graph_revision"] = 2
        self._save_graph(graph)
        unvalidated = self._amend_build(expected=1)
        self.assertIn(
            "current graph revision/hash is not validated",
            json.loads(unvalidated.stdout)["error"],
        )
        self._init()

        blank_quote = self._amend_build("   ", expected=1)
        self.assertIn("--owner-quote must record", json.loads(blank_quote.stdout)["error"])
        self_actor = self.run_cli(
            "amend",
            "build",
            "--actor",
            "worker-a",
            "--owner-quote",
            "approved",
            "--reason",
            "executor tries to amend itself",
            expected=1,
        )
        self.assertIn(
            "running executor cannot amend its own contract",
            json.loads(self_actor.stdout)["error"],
        )
        executor_role = self.run_cli(
            "amend",
            "build",
            "--actor",
            "someone-else",
            "--role",
            "executor",
            "--owner-quote",
            "approved",
            "--reason",
            "recorded under the executor role",
            expected=1,
        )
        self.assertIn("is the executor role", json.loads(executor_role.stdout)["error"])
        missing_quote = self.run_cli(
            "amend", "build", "--actor", "planner", "--reason", "no quote", expected=2
        )
        self.assertIn("--owner-quote", missing_quote.stderr)

        def change_owner(node: dict) -> None:
            node["owner_role"] = "lead_executor"

        self._revise_build_and_init(change_owner)
        role_change = self._amend_build(expected=1)
        self.assertIn(
            "does not match running executor role", json.loads(role_change.stdout)["error"]
        )

        def raise_route(node: dict) -> None:
            node["owner_role"] = "executor"
            node["route_class"] = "frontier"
            node["review_policy"]["route_class"] = "frontier"

        self._revise_build_and_init(raise_route)
        route_change = self._amend_build(expected=1)
        self.assertIn(
            "does not satisfy amended route_class", json.loads(route_change.stdout)["error"]
        )
        self.assertFalse(
            any(event["event_type"] == "node_contract_amended" for event in self._events())
        )

    def test_verify_chain_detects_tampered_amendment(self) -> None:
        self._set_policies(contract_amendment="in_place")
        self._init()
        self._start_build()
        self._revise_build_and_init(self._add_build_criterion)
        self._amend_build()
        self._submit_build()
        self.assertTrue(self.result_json("verify-chain")["spec_ok"])

        control = self.root / "4.eval/control"
        original_events = (control / "events.jsonl").read_bytes()
        original_head = (control / "ledger-head.json").read_bytes()
        index = next(
            position
            for position, event in enumerate(self._events())
            if event["event_type"] == "node_contract_amended"
        )

        def set_metadata(field: str, value: object):
            def mutate(event: dict) -> None:
                event["metadata"][field] = value

            return mutate

        def same_as_from(event: dict) -> None:
            event["metadata"]["to_node_spec_sha256"] = event["metadata"][
                "from_node_spec_sha256"
            ]

        def consume_budget(event: dict) -> None:
            event["usage"]["worker_rounds"] = 1

        def executor_as_amender(event: dict) -> None:
            event["actor"]["id"] = "worker-a"

        cases = (
            (executor_as_amender, "amendment actor equals the attempt's executor"),
            (
                set_metadata("to_node_spec_sha256", "f" * 64),
                "manifest node spec differs from amended contract",
            ),
            (
                set_metadata("to_node_spec_sha256", "not-a-hash"),
                "must be a lowercase SHA-256",
            ),
            (same_as_from, "amendment does not change the node contract"),
            (
                set_metadata("from_node_spec_sha256", "0" * 64),
                "from_node_spec_sha256 does not match",
            ),
            (set_metadata("owner_quote", " "), "amendment owner_quote is required"),
            (set_metadata("graph_revision", 1), "amendment graph_revision mismatch"),
            (consume_budget, "amendment must not consume budget"),
        )
        for mutate, expected_error in cases:
            with self.subTest(expected_error=expected_error):
                events = self._events()
                mutate(events[index])
                self._rewrite_ledger(events)
                result = json.loads(self.run_cli("verify-chain", expected=2).stdout)["result"]
                self.assertTrue(result["chain_ok"], result)
                self.assertFalse(result["spec_ok"])
                self.assertTrue(
                    any(expected_error in error for error in result["spec_errors"]),
                    result["spec_errors"],
                )
                (control / "events.jsonl").write_bytes(original_events)
                (control / "ledger-head.json").write_bytes(original_head)
        self.assertTrue(self.result_json("verify-chain")["spec_ok"])

    def test_null_policies_mean_off(self) -> None:
        self._set_policies(node_budget_overrun=None, contract_amendment=None)
        self.assertTrue(self.result_json("validate", "--static-only")["valid"])
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop()
        over = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "null policy stays hard",
            "--additional-worker-rounds",
            "2",
            expected=1,
        )
        self.assertIn(
            "node worker rounds budget exceeded: 3 > 2", json.loads(over.stdout)["error"]
        )
        self._revise_build_and_init(self._add_build_criterion)
        refused = self._amend_build(expected=1)
        self.assertIn(
            "in-place contract amendment is disabled", json.loads(refused.stdout)["error"]
        )

    def test_resume_records_soft_budget_overrun(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["budget"]["max_worker_rounds"] = 1
        graph["policies"]["node_budget_overrun"] = {
            "max_extra_worker_rounds": 1,
            "max_extra_frontier_calls": 0,
        }
        self._save_graph(graph)
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop()
        self.result_json(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "one extra round",
            "--additional-worker-rounds",
            "1",
        )
        self.result_json(
            "block",
            "build",
            "--actor",
            "planner",
            "--reason",
            "waiting for owner input",
            "--required-action",
            "owner answers",
        )
        resumed = self.run_cli(
            "resume", "build", "--actor", "planner", "--reason", "owner answered"
        )
        self.assertIn(
            "warning: node worker rounds 2 > 1 (soft, within +1)", resumed.stderr
        )
        event = self._latest_event("node_resumed", "build")
        self.assertEqual(
            event["metadata"]["budget_overrun"],
            ["node worker rounds 2 > 1 (soft, within +1)"],
        )
        self.assertTrue(self.result_json("validate")["valid"])

    def test_repeated_amendments_do_not_collide_and_latest_wins(self) -> None:
        self._set_policies(contract_amendment="in_place")
        self._init()
        self._start_build()
        hash_a = self._latest_event("node_started", "build")["metadata"]["node_spec_sha256"]

        def drop_criterion(node: dict) -> None:
            node["verification"]["acceptance_criteria"].pop()

        node_b = self._revise_build_and_init(self._add_build_criterion)
        self._amend_build()
        self._revise_build_and_init(drop_criterion)
        self._amend_build()
        self._revise_build_and_init(self._add_build_criterion)
        third = json.loads(self._amend_build().stdout)["result"]
        self.assertTrue(third["created"])
        hash_b = self._canonical_sha256(node_b)
        amendments = [
            event["metadata"]
            for event in self._events()
            if event["event_type"] == "node_contract_amended"
        ]
        self.assertEqual(
            [(item["from_node_spec_sha256"], item["to_node_spec_sha256"]) for item in amendments],
            [(hash_a, hash_b), (hash_b, hash_a), (hash_a, hash_b)],
        )
        submitted = self._submit_build()
        manifest = json.loads((self.root / submitted["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["node_spec_sha256"], hash_b)
        self.assertTrue(self.result_json("validate")["valid"])

        # Each amendment must come from a newer revision than the previous one.
        events = self._events()
        third_index = max(
            index
            for index, event in enumerate(events)
            if event["event_type"] == "node_contract_amended"
        )
        revision_3 = next(
            event
            for event in events
            if event["event_type"] == "graph_validated" and event["graph_revision"] == 3
        )
        events[third_index]["graph_revision"] = 3
        events[third_index]["graph_sha256"] = revision_3["graph_sha256"]
        events[third_index]["metadata"]["graph_revision"] = 3
        self._rewrite_ledger(events)
        result = json.loads(self.run_cli("verify-chain", expected=2).stdout)["result"]
        self.assertTrue(
            any(
                "must be greater than the attempt's start or previous amendment revision"
                in error
                for error in result["spec_errors"]
            ),
            result["spec_errors"],
        )

    def test_validate_rejects_amendment_written_while_policy_off(self) -> None:
        self._init()
        self._start_build()
        start_hash = self._latest_event("node_started", "build")["metadata"][
            "node_spec_sha256"
        ]
        node = self._revise_build_and_init(self._add_build_criterion)
        events = self._events()
        template = events[-1]
        self.assertEqual(template["event_type"], "graph_validated")
        seq = len(events) + 1
        forged = {
            **template,
            "seq": seq,
            "event_id": f"evt_{seq:06d}_deadbeef",
            "idempotency_key": "forged-amendment",
            "event_type": "node_contract_amended",
            "node_id": "build",
            "attempt": 1,
            "from_status": "running",
            "to_status": "running",
            "actor": {"id": "planner", "role": "planner", "route_class": None, "model": None},
            "reason": "written while the policy is off",
            "evidence_refs": [],
            "usage": {key: 0 for key in template["usage"]},
            "metadata": {
                "from_node_spec_sha256": start_hash,
                "to_node_spec_sha256": self._canonical_sha256(node),
                "owner_quote": "ok",
                "graph_revision": template["graph_revision"],
            },
        }
        self._rewrite_ledger([*events, forged])
        result = self.run_cli("validate", expected=1)
        self.assertIn(
            "amendment recorded at the current graph revision while "
            "policies.contract_amendment is off",
            json.loads(result.stdout)["error"],
        )

    def test_validate_rejects_amendment_for_stale_attempt_or_non_running_node(self) -> None:
        self._set_policies(contract_amendment="in_place")
        self._init()
        self._start_build()
        self._submit_build()
        self._review_build("rework")
        self._start_build()
        self._revise_build_and_init(self._add_build_criterion)
        self._amend_build()
        self.assertTrue(self.result_json("validate")["valid"])
        control = self.root / "4.eval/control"
        original_events = (control / "events.jsonl").read_bytes()
        original_head = (control / "ledger-head.json").read_bytes()

        events = self._events()
        events[-1]["attempt"] = 1
        self._rewrite_ledger(events)
        stale = self.run_cli("validate", expected=1)
        self.assertIn(
            "amendment attempt is not the node's latest started attempt",
            json.loads(stale.stdout)["error"],
        )
        (control / "events.jsonl").write_bytes(original_events)
        (control / "ledger-head.json").write_bytes(original_head)

        # Move the amendment before the second start: the node is in rework.
        events = self._events()
        amendment = events.pop()
        restart = next(
            index
            for index, event in enumerate(events)
            if event["event_type"] == "node_started" and event["attempt"] == 2
        )
        events.insert(restart, amendment)
        for seq, event in enumerate(events, start=1):
            event["seq"] = seq
        self._rewrite_ledger(events)
        not_running = self.run_cli("validate", expected=1)
        self.assertIn(
            "node_contract_amended cannot start from rework",
            json.loads(not_running.stdout)["error"],
        )

    def test_amendment_validation_mirrors_command_preconditions(self) -> None:
        self._set_policies(contract_amendment="in_place")
        self._init()
        self._start_build()
        self._revise_build_and_init(self._add_build_criterion)
        self._amend_build()
        self.assertTrue(self.result_json("verify-chain")["spec_ok"])
        control = self.root / "4.eval/control"
        original_events = (control / "events.jsonl").read_bytes()
        original_head = (control / "ledger-head.json").read_bytes()
        start = self._latest_event("node_started", "build")

        def executor_role(event: dict) -> None:
            event["actor"]["role"] = "executor"

        def start_revision(event: dict) -> None:
            event["graph_revision"] = start["graph_revision"]
            event["graph_sha256"] = start["graph_sha256"]
            event["metadata"]["graph_revision"] = start["graph_revision"]

        def unknown_contract(event: dict) -> None:
            event["metadata"]["to_node_spec_sha256"] = "f" * 64

        def unvalidated_graph(event: dict) -> None:
            event["graph_sha256"] = "a" * 64

        cases = (
            (executor_role, "amendment actor role is the executor role"),
            (
                start_revision,
                "must be greater than the attempt's start or previous amendment revision",
            ),
            (
                unknown_contract,
                "does not match the node spec at the current graph revision",
            ),
            (unvalidated_graph, "amendment graph revision/hash has no prior graph_validated"),
        )
        for mutate, expected_error in cases:
            with self.subTest(expected_error=expected_error):
                events = self._events()
                mutate(events[-1])
                self._rewrite_ledger(events)
                result = json.loads(self.run_cli("verify-chain", expected=2).stdout)["result"]
                self.assertTrue(
                    any(expected_error in error for error in result["spec_errors"]),
                    result["spec_errors"],
                )
                (control / "events.jsonl").write_bytes(original_events)
                (control / "ledger-head.json").write_bytes(original_head)
        self.assertTrue(self.result_json("verify-chain")["spec_ok"])

    def test_amend_command_is_invisible_unless_invoked(self) -> None:
        import contextlib
        import importlib.util
        import io
        import os
        import re

        environment = {**os.environ, "COLUMNS": "80"}

        def cli(*arguments: str) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                [sys.executable, str(PROJECTCTL), *arguments],
                text=True,
                capture_output=True,
                check=False,
                env=environment,
            )

        spec = importlib.util.spec_from_file_location("projectctl_under_test", PROJECTCTL)
        assert spec is not None and spec.loader is not None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)

        def without_amend(text: str) -> str:
            # Expectation = the parser with amend registered, minus amend.
            text = text.replace(",amend}", "}")
            text = re.sub(r", '?amend'?\)", ")", text)
            return re.sub(r"\n    amend .*(?:\n {10,}.*)*", "", text)

        previous_columns = os.environ.get("COLUMNS")
        os.environ["COLUMNS"] = "80"
        try:
            with_amend = module.build_parser(["amend"])
            with_amend.prog = PROJECTCTL.name
            expected_help = without_amend(with_amend.format_help())
            captured = io.StringIO()
            with contextlib.redirect_stderr(captured), self.assertRaises(SystemExit):
                with_amend.parse_args(["bogus"])
            expected_invalid = without_amend(captured.getvalue())
        finally:
            if previous_columns is None:
                os.environ.pop("COLUMNS", None)
            else:
                os.environ["COLUMNS"] = previous_columns

        help_result = cli("--help")
        self.assertEqual(help_result.returncode, 0)
        self.assertNotIn("amend", help_result.stdout)
        self.assertEqual(help_result.stdout, expected_help)
        invalid = cli("--project", str(self.root), "--format", "json", "bogus")
        self.assertEqual(invalid.returncode, 2)
        self.assertNotIn("amend", invalid.stderr)
        self.assertEqual(invalid.stderr, expected_invalid)
        usage = cli()
        self.assertEqual(usage.returncode, 2)
        self.assertNotIn("amend", usage.stderr)

        amend_help = cli("--proj", str(self.root), "amend", "--help")
        self.assertEqual(amend_help.returncode, 0, amend_help.stderr)
        self.assertIn("--owner-quote OWNER_QUOTE", amend_help.stdout)

    # --- 工具陷阱 1：带 unresolved_items 的提交不能被 accept ---

    def _prepare_build_for_submit(self, note: str = "iteration completed") -> None:
        self._write("2.code/out.txt", "ok")
        self._record_build_loop(note)

    def test_submit_with_unresolved_requires_explicit_confirmation(self) -> None:
        """2026-10-15 n056 事故：已知问题被填进 --unresolved，评审判 accept 却记不上。"""
        self._init()
        self._start_build()
        self._prepare_build_for_submit("known limitation found")
        events_before = self._events()
        head_before = (self.root / "4.eval/control/ledger-head.json").read_bytes()

        refused = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "known limitation disclosed",
            "--unresolved",
            "edge case still fails",
            expected=1,
        )
        error = json.loads(refused.stdout)["error"]
        self.assertIn("unresolved_items", error)
        self.assertIn("accept", error)
        self.assertIn("rework", error)
        self.assertIn("测试报告", error)
        self.assertIn("--confirm-unresolved", error)
        self.assertIn("edge case still fails", error)
        # 不写任何事件，也不留下证据目录。
        self.assertEqual(self._events(), events_before)
        self.assertEqual(
            (self.root / "4.eval/control/ledger-head.json").read_bytes(), head_before
        )
        self.assertFalse((self.root / "4.eval/control/evidence/build").exists())

        # 文本模式下同样以非零退出，提示写到 stderr。
        text_mode = subprocess.run(
            [
                sys.executable,
                str(PROJECTCTL),
                "--project",
                str(self.root),
                "submit",
                "build",
                "--actor",
                "worker-a",
                "--summary",
                "known limitation disclosed",
                "--unresolved",
                "edge case still fails",
            ],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(text_mode.returncode, 1)
        self.assertIn("--confirm-unresolved", text_mode.stderr)
        self.assertEqual(self._events(), events_before)

        confirmed = self.run_cli(
            "submit",
            "build",
            "--actor",
            "worker-a",
            "--summary",
            "genuinely unfinished, reviewer must send back",
            "--unresolved",
            "edge case still fails",
            "--confirm-unresolved",
        )
        self.assertIn("rework", confirmed.stderr)
        self.assertIn("--confirm-unresolved", confirmed.stderr)
        submitted = json.loads(confirmed.stdout)["result"]
        manifest = json.loads((self.root / submitted["manifest"]).read_text(encoding="utf-8"))
        self.assertEqual(manifest["unresolved_items"], ["edge case still fails"])
        self.assertEqual(self._latest_event("node_submitted", "build")["to_status"], "submitted")

    def test_submit_without_unresolved_is_unchanged(self) -> None:
        self._init()
        self._start_build()
        self._prepare_build_for_submit()
        result = self.run_cli(
            "submit", "build", "--actor", "worker-a", "--summary", "implemented and verified"
        )
        self.assertEqual(result.stderr, "")
        self.assertEqual(
            sorted(json.loads(result.stdout)["result"]),
            ["attempt", "checks_passed", "created", "event_id", "manifest", "node_id", "state"],
        )
        # 新确认参数不出现在 submit --help，帮助输出保持原样。
        help_result = subprocess.run(
            [sys.executable, str(PROJECTCTL), "submit", "--help"],
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(help_result.returncode, 0)
        self.assertNotIn("confirm-unresolved", help_result.stdout)

    # --- 工具陷阱 2：running/submitted 节点的规格被原地修改 ---

    def _drift_error(self) -> str:
        return json.loads(self.run_cli("validate", expected=1).stdout)["error"]

    def test_validate_reports_spec_drift_of_running_node_immediately(self) -> None:
        self._init()
        self._start_build()
        start_event = self._latest_event("node_started", "build")

        # 只改 yaml、还没 init：原有「未验证」错误之外，同时报出漂移。
        graph = self._load_graph()
        self._add_build_criterion(graph["nodes"][0])
        graph["graph_revision"] += 1
        self._save_graph(graph)
        before_init = self._drift_error()
        self.assertIn("current graph revision/hash is not validated", before_init)
        self.assertIn("规格漂移", before_init)

        self._init()
        error = self._drift_error()
        self.assertIn("build", error)
        self.assertIn("running", error)
        self.assertIn(start_event["event_id"], error)
        self.assertIn("node_started", error)
        self.assertIn("block", error)
        self.assertIn("resume", error)
        self.assertIn("contract_amendment", error)
        self.assertNotIn("current graph revision/hash is not validated", error)

        # status 作为只读入口：照常生成状态，但在 stderr 与状态页报出漂移。
        status = self.run_cli("status")
        self.assertIn("build", status.stderr)
        self.assertIn(start_event["event_id"], status.stderr)
        drift = json.loads(status.stdout)["result"]["contract_drift"]
        self.assertEqual([item["node_id"] for item in drift], ["build"])
        self.assertEqual(drift[0]["bound_event_id"], start_event["event_id"])
        self.assertIn("规格漂移", (self.root / "PROJECT-STATUS.md").read_text(encoding="utf-8"))

        # 漂移检查不进入 mutation 的前置校验，恢复路径必须仍然可走。
        self._write("4.eval/reports/blocker.md", "contract changed while running\n")
        self.result_json(
            "block",
            "build",
            "--actor",
            "planner",
            "--reason",
            "node contract changed while running",
            "--required-action",
            "resume and start a new attempt",
            "--evidence",
            "4.eval/reports/blocker.md",
        )
        self.assertTrue(self.result_json("validate")["valid"])
        self.result_json("resume", "build", "--actor", "planner", "--reason", "restart")
        self._start_build()
        self.assertTrue(self.result_json("validate")["valid"])
        status = self.run_cli("status")
        self.assertEqual(status.stderr, "")
        self.assertNotIn("contract_drift", json.loads(status.stdout)["result"])
        self.assertNotIn("规格漂移", (self.root / "PROJECT-STATUS.md").read_text(encoding="utf-8"))
        self._submit_build()
        self.assertEqual(self._review_build()["state"], "accepted")

    def test_validate_reports_spec_drift_of_submitted_node(self) -> None:
        self._init()
        self._start_build()
        self._submit_build()
        submit_event = self._latest_event("node_submitted", "build")
        self._revise_build_and_init(self._add_build_criterion)
        error = self._drift_error()
        self.assertIn("build", error)
        self.assertIn("submitted", error)
        self.assertIn(submit_event["event_id"], error)
        self.assertIn("node_submitted", error)
        self.assertIn("rework", error)
        self.assertIn("procedural", error)

        self._review_build("rework")
        self.assertTrue(self.result_json("validate")["valid"])

    def test_spec_drift_reverted_or_on_other_nodes_is_not_reported(self) -> None:
        self._init()
        self._start_build()
        original = self._load_graph()["nodes"][0]

        # 改的是另一个（planned）节点：不算漂移。
        graph = self._load_graph()
        graph["nodes"][1]["verification"]["acceptance_criteria"].append("extra gate check")
        graph["graph_revision"] += 1
        self._save_graph(graph)
        self._init()
        self.assertTrue(self.result_json("validate")["valid"])

        # 改了运行中节点后再改回绑定版本：哈希一致，不报。
        self._revise_build_and_init(self._add_build_criterion)
        self._drift_error()
        self._revise_build_and_init(lambda node: node.update(original))
        self.assertTrue(self.result_json("validate")["valid"])
        self.assertTrue(self.result_json("validate", "--static-only")["valid"])
        self._submit_build()
        self.assertEqual(self._review_build()["state"], "accepted")

    def test_node_name_is_display_only_and_shown_in_status(self) -> None:
        self._init()
        self._start_build()

        # 运行中的节点补简称：要升 revision，但不算规格漂移，照常提交验收。
        graph = self._load_graph()
        graph["nodes"][0]["name"] = "构建"
        graph["graph_revision"] += 1
        self._save_graph(graph)
        self._init()
        self.assertTrue(self.result_json("validate")["valid"])

        readme = (self.root / "README.md").read_text(encoding="utf-8")
        self._write("README.md", readme.replace("---\n", "---\nname_zh: 演示\n", 1))
        self.run_cli("status")
        status = (self.root / "PROJECT-STATUS.md").read_text(encoding="utf-8")
        self.assertIn("# [演示] demo-project", status)
        self.assertIn("| 构建 build | running |", status)

        self._submit_build()
        self.assertEqual(self._review_build()["state"], "accepted")

    def test_node_name_must_be_non_empty_text(self) -> None:
        graph = self._load_graph()
        graph["nodes"][0]["name"] = "  "
        self._save_graph(graph)
        error = json.loads(self.run_cli("validate", "--static-only", expected=1).stdout)["error"]
        self.assertIn("node build.name", error)

    def test_node_code_is_shortest_unique_prefix(self) -> None:
        import importlib.util

        spec = importlib.util.spec_from_file_location("projectctl_mod", PROJECTCTL)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        ids = [
            "n003_build_auth_server",
            "n005a_probe_cancel",
            "mv2_contract",
            "mv2_contract_gate",
            "s0_08_ticket",
            "s0_09_deploy",
        ]
        codes = [module.node_code(node_id, ids) for node_id in ids]
        self.assertEqual(
            codes, ["n003", "n005a", "mv2_contract", "mv2_contract_gate", "s0_08", "s0_09"]
        )

    def test_spec_drift_message_offers_amend_and_clears_after_it(self) -> None:
        self._set_policies(contract_amendment="in_place")
        self._init()
        self._start_build()
        self._revise_build_and_init(self._add_build_criterion)
        error = self._drift_error()
        self.assertIn("amend build", error)
        self._amend_build()
        self.assertTrue(self.result_json("validate")["valid"])
        amend_event = self._latest_event("node_contract_amended", "build")

        # 修订之后再改：绑定点是最近一次 amend 事件。
        self._revise_build_and_init(
            lambda node: node["verification"]["acceptance_criteria"].append("second change")
        )
        error = self._drift_error()
        self.assertIn(amend_event["event_id"], error)
        self.assertIn("node_contract_amended", error)

    def test_read_project_summary_has_graph_cursor_counts_and_budget(self) -> None:
        self._init()
        result = self.result_json("read-project")
        self.assertEqual(result["graph"]["revision"], 1)
        self.assertEqual(result["event_cursor"], self._events()[-1]["event_id"])
        self.assertEqual(result["content_policy"], "metadata-only")
        self.assertEqual(result["project_root"], str(self.root.resolve()))
        self.assertEqual(result["project"]["id"], "demo-project")
        self.assertEqual(result["project"]["lifecycle"], "design")
        self.assertEqual(result["project"]["health"], "on_track")
        self.assertEqual(result["project"]["node_counts"]["ready"], 1)
        self.assertEqual(result["project"]["budget"]["used"]["worker_rounds"], 0)
        self.assertEqual(result["project"]["budget"]["limits"]["max_worker_rounds"], 5)

    def test_read_node_contains_history_attempts_reviews_and_evidence_hashes(self) -> None:
        self._init()
        self._start_build()
        self._submit_build()
        self._review_build("rework")
        result = self.result_json("read-node", "build")
        node = result["node"]
        self.assertEqual(node["status"], "rework")
        self.assertEqual(len(node["attempts"]), 1)
        attempt = node["attempts"][0]
        self.assertEqual(attempt["executor"]["id"], "worker-a")
        self.assertEqual(attempt["executor"]["model"], "glm")
        self.assertEqual(attempt["reviews"][0]["decision"], "rework")
        self.assertIn("acceptance_criteria_digests", attempt["contract"])
        self.assertTrue(node["status_history"])
        self.assertTrue(node["evidence"])
        self.assertTrue(all(item["sha256"] for item in node["evidence"]))
        self.assertIn("used", node["budget"])
        self.assertIn("limits", node["budget"])

    def test_read_events_tail_pages_and_cursor_increment(self) -> None:
        self._init()
        self._start_build()
        first = self.result_json("read-events", "--limit", "1")
        self.assertEqual(len(first["events"]), 1)
        self.assertEqual(first["events"][0]["event_type"], "node_started")
        self.assertTrue(first["page"]["has_more"])
        older = self.result_json(
            "read-events", "--before", first["page"]["before_cursor"], "--limit", "1"
        )
        self.assertEqual(older["events"][0]["event_type"], "graph_validated")
        increment = self.result_json(
            "read-events", "--cursor", older["page"]["next_cursor"], "--limit", "1"
        )
        self.assertEqual(increment["events"], first["events"])
        empty = self.result_json("read-events", "--cursor", first["page"]["next_cursor"])
        self.assertEqual(empty["events"], [])
        self.assertEqual(empty["event_cursor"], first["event_cursor"])
        error = self.run_cli("read-events", "--cursor", "evt_missing", expected=1)
        self.assertTrue(json.loads(error.stdout)["error"].startswith("cursor_not_found: "))

    def test_event_snapshot_cursor_covers_event_appended_during_read(self) -> None:
        import types

        self._init()
        module = self._module("projectctl_read_race")
        graph = self._load_graph()
        events = self._events()
        appended = module.make_event(
            events=events,
            graph=graph,
            graph_hash=module.graph_sha256(self.root),
            event_type="external_sync",
            idempotency_key="read-race:new-event",
            actor_id="test-writer",
            actor_role="planner",
            route_class=None,
            model=None,
        )
        original_parse = module.parse_read_events
        event_path = self.root / "4.eval/control/events.jsonl"

        def append_after_snapshot(raw):
            captured = original_parse(raw)
            module.append_event_unlocked(event_path, appended)
            return captured

        module.parse_read_events = append_after_snapshot
        arguments = types.SimpleNamespace(cursor=None, before=None, limit=50)
        snapshot = module.command_read_events(arguments, self.root.resolve())
        module.parse_read_events = original_parse
        increment = module.command_read_events(arguments, self.root.resolve())
        self.assertEqual(snapshot["event_cursor"], events[-1]["event_id"])
        self.assertNotIn(appended["event_id"], [event["event_id"] for event in snapshot["events"]])
        after = module.command_read_events(
            types.SimpleNamespace(
                cursor=snapshot["page"]["next_cursor"], before=None, limit=50
            ),
            self.root.resolve(),
        )
        self.assertEqual([event["event_id"] for event in after["events"]], [appended["event_id"]])
        self.assertEqual(increment["event_cursor"], appended["event_id"])

    def test_read_commands_100_times_do_not_change_ledger_or_status(self) -> None:
        self._init()
        watched = [
            self.root / "PROJECT-STATUS.md",
            self.root / "4.eval/control/events.jsonl",
            self.root / "4.eval/control/ledger-head.json",
        ]

        def fingerprints():
            return {
                str(path): (hashlib.sha256(path.read_bytes()).hexdigest(), path.stat().st_mtime_ns)
                for path in watched
            }

        before = fingerprints()
        for _ in range(25):
            self.result_json("read-project")
            self.result_json("read-node", "build")
            self.result_json("read-node-directory")
            self.result_json("read-events", "--limit", "2")
            self.result_json("read-file", "README.md")
        self.assertEqual(fingerprints(), before)

    LEAK_MARKER = "SYNTH_SECRET_9f3a"

    def _seed_secret_fixture(self) -> None:
        """同一个合成标记写进所有文本通道：证据、评审报告、loop、快照、提交说明、评审
        reason 与 blockers、账本 reason / required_action / budget_overrun / 未知字段、
        Graph 节点标题 / 合同目标 / 验收标准 / 预算未知键、README 简称与生命周期。

        之后任何读取接口的返回体里都不应出现它；_files_with_secret() 证明夹具确实带着它。
        """
        marker = self.LEAK_MARKER
        self._init()
        self._start_build()
        self._write("2.code/out.txt", "ok")
        self._record_build_loop(f"loop body api_key={marker} password: {marker}")
        self._write("4.eval/control/evidence/extra.txt", f"evidence body token={marker}\n")
        self.result_json(
            "submit", "build", "--actor", "worker-a", "--summary", f"summary {marker}"
        )
        self._write("4.eval/reports/build-review.md", f"review body {marker}\n")
        self.result_json(
            "review", "build", "--decision", "rework", "--reviewer", "reviewer-b",
            "--route-class", "balanced", "--model", "kimi",
            "--report", "4.eval/reports/build-review.md",
            "--reason", f"password: {marker}",
            "--blocker", f"B1 blocker {marker}",
        )
        events = self._events()
        last = events[-1]
        last["details"] = {"stdout": f"leaked {marker}"}
        last["metadata"]["debug_dump"] = f"leaked {marker}"
        last["metadata"]["owner_quote"] = f"owner said {marker}"
        last["metadata"]["required_action"] = f"rotate {marker}"
        last["metadata"]["budget_overrun"] = [f"overrun {marker}"]
        last["actor"]["session_token"] = marker
        last["usage"]["note"] = marker
        events[1]["metadata"]["graph_sha256"] = marker
        events[1]["reason"] = f"api_key={marker}"
        self._rewrite_ledger(events)
        graph = self._load_graph()
        graph["policies"]["project_budget"][marker] = 1
        graph["policies"]["project_budget"]["max_cost_cny"] = {marker: marker}
        build = graph["nodes"][0]
        build["title"] = f"title {marker}"
        build["name"] = marker
        build["objective"] = f"objective password: {marker}"
        build["verification"]["acceptance_criteria"].append(f"criterion {marker}")
        build["budget"][marker] = 2
        self._save_graph(graph)
        readme = (self.root / "README.md").read_text(encoding="utf-8")
        readme = readme.replace("stage: design\n", f"stage: {marker}\nname_zh: {marker}\n", 1)
        self._write("README.md", readme)

    def _files_with_secret(self) -> list[str]:
        found = []
        for path in sorted(self.root.rglob("*")):
            if path.is_file() and not path.is_symlink():
                if self.LEAK_MARKER.encode() in path.read_bytes():
                    found.append(path.relative_to(self.root).as_posix())
        return found

    def _all_read_outputs(self) -> dict[str, str]:
        outputs: dict[str, str] = {}

        def run(*arguments: str) -> None:
            result = self.run_cli(*arguments)
            self.assertTrue(json.loads(result.stdout)["ok"], result.stdout)
            outputs[" ".join(arguments)] = result.stdout + result.stderr

        run("read-project")
        run("read-node", "build")
        run("read-node", "final_gate")
        run("read-node-directory")
        run("read-events", "--limit", "500")
        first = self._events()[0]["event_id"]
        run("read-events", "--cursor", first, "--limit", "500")
        run("read-events", "--before", self._events()[-1]["event_id"], "--limit", "500")
        for relative in self._files_with_secret():
            run("read-file", relative)
        return outputs

    def _run_main(self, module, *arguments: str) -> tuple[int, str]:
        import contextlib
        import io

        stdout, stderr = io.StringIO(), io.StringIO()
        previous = sys.argv
        sys.argv = ["projectctl.py", "--project", str(self.root), "--format", "json", *arguments]
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = module.main()
        finally:
            sys.argv = previous
        return code, stdout.getvalue()

    def test_read_interfaces_never_return_text_with_positive_control(self) -> None:
        self._seed_secret_fixture()
        carriers = self._files_with_secret()
        for expected in (
            "README.md",
            "work-graph.yaml",
            "4.eval/loops/build.md",
            "4.eval/control/evidence/extra.txt",
            "4.eval/reports/build-review.md",
            "4.eval/control/events.jsonl",
        ):
            self.assertIn(expected, carriers)
        self.assertTrue(any("/snapshots/" in path for path in carriers), carriers)
        self.assertTrue(any(path.endswith("review.json") for path in carriers), carriers)
        outputs = self._all_read_outputs()
        self.assertGreaterEqual(len(outputs), 6 + len(carriers))
        raw_text_keys = {
            "text", "reason", "objective", "acceptance_criteria", "required_action", "blockers",
            "title", "summary", "budget_overrun", "owner_quote", "details",
        }

        def keys(value) -> set:
            if isinstance(value, dict):
                return set(value) | set().union(*(keys(item) for item in value.values()))
            if isinstance(value, list):
                return set().union(*(keys(item) for item in value)) if value else set()
            return set()

        for command, output in outputs.items():
            with self.subTest(command=command):
                self.assertNotIn(self.LEAK_MARKER, output)
                self.assertEqual(keys(json.loads(output)) & raw_text_keys, set())

    def test_text_fields_are_length_and_sha256_digests(self) -> None:
        self._seed_secret_fixture()
        marker = self.LEAK_MARKER

        def digest(text: str) -> str:
            return hashlib.sha256(text.encode("utf-8")).hexdigest()

        node = self.result_json("read-node", "build")["node"]
        self.assertEqual(node["title_digest"]["sha256"], digest(f"title {marker}"))
        self.assertEqual(node["title_digest"]["source"], "work-graph.yaml")
        self.assertEqual(node["title_digest"]["field"], "nodes[build].title")
        contract = node["contract"]
        self.assertEqual(
            contract["objective_digest"],
            {
                "length": len(f"objective password: {marker}"),
                "sha256": digest(f"objective password: {marker}"),
                "source": "work-graph.yaml",
                "field": "nodes[build].objective",
            },
        )
        self.assertEqual(
            contract["acceptance_criteria_digests"][-1]["sha256"], digest(f"criterion {marker}")
        )
        self.assertNotIn("objective", contract)
        self.assertNotIn("acceptance_criteria", contract)
        review = node["attempts"][0]["reviews"][0]
        self.assertEqual(review["reason_digest"]["sha256"], digest(f"password: {marker}"))
        self.assertEqual(
            review["record"]["blocker_digests"][0]["sha256"], digest(f"B1 blocker {marker}")
        )
        self.assertEqual(review["record"]["blocker_digests"][0]["source"], review["review_path"])
        self.assertEqual(
            node["attempts"][0]["submissions"][0]["summary_digest"]["sha256"],
            digest(f"summary {marker}"),
        )
        history = node["status_history"][-1]
        self.assertEqual(
            history["required_action_digest"]["field"], "metadata.required_action"
        )
        self.assertNotIn("reason", history)

        events = self.result_json("read-events", "--limit", "500")["events"]
        last = events[-1]
        self.assertNotIn("reason", last)
        self.assertEqual(last["reason_digest"]["source"], "4.eval/control/events.jsonl")
        self.assertEqual(
            last["metadata"]["required_action_digest"]["sha256"], digest(f"rotate {marker}")
        )
        self.assertEqual(
            last["metadata"]["budget_overrun_digests"][0]["sha256"], digest(f"overrun {marker}")
        )
        self.assertNotIn("required_action", last["metadata"])
        self.assertNotIn("budget_overrun", last["metadata"])

        project = self.result_json("read-project")["project"]
        self.assertIsNone(project["short_name"])
        self.assertIsNone(project["lifecycle"])

    def test_read_events_drop_unknown_fields_and_malformed_values(self) -> None:
        self._seed_secret_fixture()
        events = self.result_json("read-events", "--limit", "500")["events"]
        last = events[-1]
        self.assertEqual(last["event_type"], "node_rework")
        self.assertNotIn("details", last)
        self.assertNotIn("debug_dump", last["metadata"])
        self.assertNotIn("owner_quote", last["metadata"])
        self.assertNotIn("session_token", last["actor"])
        self.assertNotIn("note", last["usage"])
        self.assertIsNone(events[1]["metadata"]["graph_sha256"])
        self.assertRegex(events[0]["event_sha256"], "^[0-9a-f]{64}$")
        module = self._module("projectctl_formats")
        malformed = module.project_event(
            {
                "event_id": "evt_1 password",
                "event_type": "made_up",
                "occurred_at": "yesterday",
                "from_status": "weird",
                "actor": {"id": "has space", "route_class": "ultra", "extra": "x"},
                "evidence_refs": ["../escape", "/abs", "ok/path.md", "a b"],
                "usage": {"input_tokens": "12", "worker_rounds": True},
            },
            "4.eval/control/events.jsonl",
        )
        self.assertEqual(
            malformed,
            {
                "event_id": None,
                "event_type": None,
                "occurred_at": None,
                "from_status": None,
                "actor": {"id": None, "route_class": None},
                "evidence_refs": [None, None, "ok/path.md", None],
                "usage": {"input_tokens": None, "worker_rounds": None},
            },
        )

    def test_budget_limits_are_a_fixed_key_whitelist(self) -> None:
        self._seed_secret_fixture()
        project = self.result_json("read-project")["project"]["budget"]["limits"]
        self.assertEqual(
            list(project),
            ["max_worker_rounds", "max_frontier_calls", "soft_token_budget", "max_cost_cny",
             "max_elapsed_hours"],
        )
        self.assertIsNone(project["max_cost_cny"])  # 嵌套映射值 → null
        node = self.result_json("read-node", "build")["node"]
        for limits in [node["budget"]["limits"]] + [a["budget"]["limits"] for a in node["attempts"]]:
            self.assertEqual(
                list(limits),
                ["max_worker_rounds", "max_frontier_calls", "soft_token_budget", "max_cost_cny",
                 "max_elapsed_minutes"],
            )
        module = self._module("projectctl_budget_whitelist")
        self.assertEqual(
            module.budget_limits_projection(
                {"unknown": 1, "max_worker_rounds": "3", "max_frontier_calls": [1]},
                module.NODE_BUDGET_KEYS,
            ),
            dict.fromkeys(module.NODE_BUDGET_KEYS),
        )
        self.assertEqual(
            module.budget_limits_projection("not a mapping", module.PROJECT_BUDGET_KEYS),
            dict.fromkeys(module.PROJECT_BUDGET_KEYS),
        )

    def test_read_errors_are_fixed_codes_without_input_or_source_text(self) -> None:
        """R15：任何运行模式下 stdout 与 stderr 都只有固定错误码，原始异常与来源值
        在任一通道都不出现。设置旧调试开关 PROJECTCTL_READ_DEBUG=1 后同样零命中。"""
        marker = self.LEAK_MARKER
        self._init()

        def run_all(*arguments: str, expected: int, output_format: str = "json"):
            results = []
            for extra in READ_ERROR_ENVS:
                with self.subTest(arguments=arguments, env=extra, output_format=output_format):
                    result = self.run_cli(
                        *arguments, expected=expected, output_format=output_format,
                        env=cli_env(**extra),
                    )
                    self.assertNotIn(marker, result.stdout)
                    self.assertNotIn(marker, result.stderr)
                    if output_format == "json":
                        self.assertEqual(result.stderr, "")  # json 格式下 stderr 为空
                    results.append(result)
            return results

        cases = [
            (("read-node", marker), "node_not_found"),
            (("read-events", "--cursor", marker), "cursor_not_found"),
            (("read-events", "--before", marker), "cursor_not_found"),
            (("read-file", f"../{marker}"), "path_outside_project"),
            (("read-file", f"4.eval/{marker}.txt"), "file_not_found"),
            (("read-file", "4.eval"), "file_unreadable"),
        ]
        for arguments, code in cases:
            for result in run_all(*arguments, expected=1):
                error = json.loads(result.stdout)["error"]
                self.assertTrue(error.startswith(code + ": "), error)

        # 参数解析错误：argparse 原本会把参数原文回显到 stderr。
        for arguments in (
            ("read-events", "--limit", marker),
            ("read-node", "build", f"--{marker}"),
            ("read-node-directory", marker),
            ("read-node-directory", f"--{marker}"),
            (f"read-{marker}",),
        ):
            for result in run_all(*arguments, expected=2):
                self.assertEqual(
                    json.loads(result.stdout)["error"],
                    "argument_invalid: read arguments are invalid",
                )

        for extra in READ_ERROR_ENVS:
            missing = subprocess.run(
                [sys.executable, str(PROJECTCTL), "--project",
                 str(Path(self.temporary.name) / marker), "--format", "json", "read-project"],
                text=True, capture_output=True, check=False, env=cli_env(**extra),
            )
            self.assertEqual(missing.returncode, 1)
            self.assertTrue(json.loads(missing.stdout)["error"].startswith("project_unresolved: "))
            self.assertNotIn(marker, missing.stdout + missing.stderr)
            self.assertEqual(missing.stderr, "")

        # 事件类型被换成合成标记、哈希链重新封好：重放失败，stdout、stderr 都不带来源值。
        events = self._events()
        events[-1]["event_type"] = marker
        self._rewrite_ledger(events)
        for arguments in (("read-project",), ("read-node", "build"), ("read-node-directory",),
                          ("read-events",), ("read-file", "README.md")):
            for result in run_all(*arguments, expected=1):
                self.assertEqual(
                    json.loads(result.stdout)["error"],
                    "history_invalid: event history failed state replay",
                )
        # text 格式：stderr 只有固定的一行。
        for text in run_all("read-project", expected=1, output_format="text"):
            self.assertEqual(text.stdout, "")
            self.assertEqual(
                text.stderr, "ERROR: history_invalid: event history failed state replay\n"
            )
        self._rewrite_ledger(self._events()[:-1])

        graph_path = self.root / "work-graph.yaml"
        graph_path.write_text(
            graph_path.read_text(encoding="utf-8") + f"\nbroken: [{marker}\n", encoding="utf-8"
        )
        for output_format in ("json", "text"):
            for command in ("read-project", "read-node-directory"):
                for result in run_all(command, expected=1, output_format=output_format):
                    self.assertIn("graph_invalid: ", result.stdout + result.stderr)

    def test_read_failure_writes_no_source_text_in_any_mode(self) -> None:
        """评审 6/7 的复现：纯内存解析坏 YAML，经正式 read_failure，不设置与设置旧调试开关
        PROJECTCTL_READ_DEBUG=1 时 stdout、stderr 都为空，错误文本不带源文本。"""
        import contextlib
        import io

        marker = self.LEAK_MARKER
        module = self._module("projectctl_read_failure_stderr")
        previous = os.environ.pop(READ_DEBUG_ENV, None)
        self.addCleanup(
            lambda: os.environ.__setitem__(READ_DEBUG_ENV, previous)
            if previous is not None else os.environ.pop(READ_DEBUG_ENV, None)
        )
        failures = []
        try:
            module.parse_read_graph(f"broken: [{marker}\n".encode())
        except Exception as exc:  # noqa: BLE001
            failures.append(exc)
        self.assertIn(marker, str(failures[0].__cause__))  # 阳性对照：底层异常确实带源文本
        failures.append(KeyError(marker))
        failures.append(module.ProjectCtlError(f"cannot read {marker}"))
        for extra in READ_ERROR_ENVS:
            os.environ.pop(READ_DEBUG_ENV, None)
            os.environ.update(extra)
            for failure in failures:
                with self.subTest(env=extra, failure=type(failure).__name__):
                    stdout, stderr = io.StringIO(), io.StringIO()
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        error = module.read_failure(failure)
                    self.assertNotIn(marker, str(error))
                    self.assertEqual(stdout.getvalue(), "")
                    self.assertEqual(stderr.getvalue(), "")
        os.environ.pop(READ_DEBUG_ENV, None)
        # 结构检查：读取路径里不再读取任何调试环境变量。
        source = PROJECTCTL.read_text(encoding="utf-8")
        self.assertNotIn(READ_DEBUG_ENV, source)
        self.assertNotIn("read_debug_enabled", source)

    def test_mutation_control_raw_exception_to_stderr_is_caught(self) -> None:
        """变异对照：把 read_failure 换回 attempt 6/7 调试分支的「原始异常写 stderr」，
        经 main 的同一零命中断言立刻抓到源文本。"""
        import contextlib
        import io

        marker = self.LEAK_MARKER
        self._init()
        graph_path = self.root / "work-graph.yaml"
        graph_path.write_text(
            graph_path.read_text(encoding="utf-8") + f"\nbroken: [{marker}\n", encoding="utf-8"
        )

        def run(module) -> str:
            stdout, stderr = io.StringIO(), io.StringIO()
            previous = sys.argv
            sys.argv = ["projectctl.py", "--project", str(self.root), "--format", "json",
                        "read-project"]
            try:
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    self.assertEqual(module.main(), 1)
            finally:
                sys.argv = previous
            return stdout.getvalue() + stderr.getvalue()

        self.assertNotIn(marker, run(self._module("projectctl_raw_stderr_baseline")))
        module = self._module("projectctl_mut_raw_stderr")
        original = module.read_failure

        def leaky(exc):
            cause = exc.__cause__ or exc
            print(f"projectctl read debug: {cause}", file=sys.stderr)
            return original(exc)

        module.read_failure = leaky
        self.assertIn(marker, run(module))

    def _anchor_layout(self) -> tuple[Path, Path, Path, Path]:
        """临时合成夹具：base/anchor/project 是真项目，base/outside 是项目外目录。
        返回 (anchor, project, outside, 已解析的项目根)。"""
        marker = self.LEAK_MARKER
        self._init()
        base = Path(self.temporary.name).resolve() / "layout"
        anchor = base / "anchor"
        project = anchor / "project"
        anchor.mkdir(parents=True)
        shutil.copytree(self.root, project)
        (project / "probe.txt").write_text("inside\n", encoding="utf-8")
        outside = base / "outside"
        shutil.copytree(self.root, outside / "project")
        (outside / "project" / "probe.txt").write_text(marker, encoding="utf-8")
        readme = outside / "project" / "README.md"
        readme.write_text(
            readme.read_text(encoding="utf-8").replace("stage: design", "stage: poc\nname_zh: 外部"),
            encoding="utf-8",
        )
        return anchor, project, outside, project.resolve()

    def _swap_to_symlink(self, path: Path, target: Path) -> None:
        path.rename(path.with_name(path.name + ".real"))
        path.symlink_to(target, target_is_directory=True)

    def test_project_root_ancestor_replaced_by_symlink_after_resolution_is_refused(self) -> None:
        """R17：解析出 anchor/project 后、打开根之前，anchor 被换成指向外部的软链 → 拒绝。"""
        import types

        marker = self.LEAK_MARKER
        anchor, _, outside, root = self._anchor_layout()
        self._swap_to_symlink(anchor, outside)

        module = self._module("projectctl_root_ancestor_swap")
        with self.assertRaises(module.ReadError) as raised:
            module.open_project_file(root, "probe.txt")
        self.assertEqual(raised.exception.code, "project_root_unsafe")
        for command, namespace in (
            (module.command_read_project, types.SimpleNamespace()),
            (module.command_read_node_directory, types.SimpleNamespace()),
            (module.command_read_events, types.SimpleNamespace(cursor=None, before=None, limit=10)),
            (module.command_read_file, types.SimpleNamespace(path="probe.txt")),
        ):
            with self.subTest(command=command.__name__):
                with self.assertRaises(module.ReadError) as raised:
                    command(namespace, root)
                self.assertEqual(raised.exception.code, "project_root_unsafe")

        # 经 main：解析在替换之前完成（模拟竞态），替换后才打开根。
        anchor.unlink()
        anchor.with_name("anchor.real").rename(anchor)
        module = self._module("projectctl_root_ancestor_swap_main")
        original_resolve = module.resolve_project_root

        def resolve_then_swap(candidate):
            resolved = original_resolve(candidate)
            self._swap_to_symlink(anchor, outside)
            return resolved

        module.resolve_project_root = resolve_then_swap
        for arguments in (("read-project",), ("read-node-directory",), ("read-file", "probe.txt")):
            with self.subTest(main=arguments):
                if anchor.is_symlink():
                    anchor.unlink()
                    anchor.with_name("anchor.real").rename(anchor)
                code, output = self._run_main_at(module, root, *arguments)
                self.assertEqual(code, 1)
                self.assertTrue(
                    json.loads(output)["error"].startswith("project_root_unsafe: "), output
                )
                self.assertNotIn(marker, output)
                self.assertNotIn("外部", output)

    def test_project_root_itself_symlink_is_refused(self) -> None:
        """R17：根本身是软链（解析后被替换，或直接以软链路径打开）→ 拒绝。"""
        marker = self.LEAK_MARKER
        anchor, project, outside, root = self._anchor_layout()
        module = self._module("projectctl_root_itself_swap")
        self._swap_to_symlink(project, outside / "project")
        with self.assertRaises(module.ReadError) as raised:
            module.open_project_file(root, "probe.txt")
        self.assertEqual(raised.exception.code, "project_root_unsafe")
        with self.assertRaises(module.ReadError) as raised:
            module.read_snapshot(root)
        self.assertEqual(raised.exception.code, "project_root_unsafe")

        link = anchor / "link-to-project"
        link.symlink_to(outside / "project", target_is_directory=True)
        with self.assertRaises(module.ReadError) as raised:
            module.open_root_directory(link)
        self.assertEqual(raised.exception.code, "project_root_unsafe")
        for unsafe in (Path("relative/project"), Path(str(root) + "/../project")):
            with self.assertRaises(module.ReadError) as raised:
                module.open_root_directory(unsafe)
            self.assertEqual(raised.exception.code, "project_root_unsafe")
        self.assertNotIn(marker, (anchor / "project.real" / "probe.txt").read_text(encoding="utf-8"))

    def test_read_bound_root_fd_disables_parent_search_and_rejects_invalid_descriptor(self) -> None:
        self._init()
        root = self.root.resolve()
        nested = root / "empty-bound-root"
        nested.mkdir()
        module = self._module("projectctl_exact_project_root")
        code, output = self._run_main_at(module, nested, "read-project")
        self.assertEqual(code, 0, output)
        self.assertEqual(json.loads(output)["result"]["project_root"], str(root))
        descriptor = module.open_root_directory(nested)
        try:
            result = subprocess.run(
                [sys.executable, str(PROJECTCTL), "__graph_read_service", "--project", str(nested),
                 "--bound-root-fd", str(descriptor), "--format", "json", "read-project"],
                pass_fds=(descriptor,), capture_output=True, text=True, check=False,
            )
        finally:
            os.close(descriptor)
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertTrue(json.loads(result.stdout)["error"].startswith("graph_unreadable:"), result.stdout)
        with (root / "README.md").open("rb") as file:
            result = subprocess.run(
                [sys.executable, str(PROJECTCTL), "__graph_read_service", "--project", str(root),
                 "--bound-root-fd", str(file.fileno()), "--format", "json", "read-project"],
                pass_fds=(file.fileno(),), capture_output=True, text=True, check=False,
            )
        self.assertEqual(result.returncode, 1, result.stdout)
        self.assertTrue(json.loads(result.stdout)["error"].startswith("project_root_unsafe:"), result.stdout)

    def _traced_root_read(self, roots, arguments, descriptor=None):
        """Count successful regular-file opens in both synthetic project trees."""
        identities = {}
        for label, root in roots.items():
            identities[label] = sorted({
                (path.stat().st_dev, path.stat().st_ino)
                for path in root.rglob("*") if path.is_file()
            })
        tracer = '''
import os, runpy, sys
identities = {label: set(map(tuple, values)) for label, values in %r.items()}
real_open = os.open
def counted(*args, **kwargs):
    fd = real_open(*args, **kwargs)
    info = os.fstat(fd)
    for label, values in identities.items():
        if (info.st_dev, info.st_ino) in values:
            os.write(2, (label + "-body-open\\n").encode())
    return fd
os.open = counted
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")
''' % identities
        result = subprocess.run(
            [sys.executable, "-I", "-B", "-c", tracer, str(PROJECTCTL), *arguments],
            pass_fds=() if descriptor is None else (descriptor,),
            capture_output=True, text=True, check=False,
        )
        counts = {label: result.stderr.splitlines().count(label + "-body-open")
                  for label in roots}
        return result, counts

    def test_public_cli_rejects_inherited_root_descriptors_before_reading(self) -> None:
        self._init()
        declared = self.root.resolve()
        other = declared.parent / "other-project"
        shutil.copytree(declared, other)
        roots = {"declared": declared, "outside": other}
        common = ["--project", str(declared), "--format", "json"]
        control, counts = self._traced_root_read(roots, [*common, "read-project"])
        self.assertEqual(control.returncode, 0, control.stdout + control.stderr)
        self.assertGreater(counts["declared"], 0, "tracer must detect a real body open")
        self.assertEqual(counts["outside"], 0)
        for target in (declared, other):
            with self.subTest(descriptor_target=target.name):
                fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    result, counts = self._traced_root_read(
                        roots, [*common, "--bound-root-fd", str(fd), "read-project"], fd
                    )
                finally:
                    os.close(fd)
                self.assertEqual((result.returncode, counts),
                                 (2, {"declared": 0, "outside": 0}),
                                 result.stdout + result.stderr)

    def test_service_entry_checks_root_identity_before_any_body_open(self) -> None:
        self._init()
        declared = self.root.resolve()
        other = declared.parent / "other-project"
        shutil.copytree(declared, other)
        roots = {"declared": declared, "outside": other}
        for target in (declared, other):
            with self.subTest(descriptor_target=target.name):
                fd = os.open(target, os.O_RDONLY | os.O_DIRECTORY)
                try:
                    result, counts = self._traced_root_read(
                        roots, ["__graph_read_service", "--project", str(declared),
                                "--bound-root-fd", str(fd), "--format", "json", "read-project"], fd
                    )
                finally:
                    os.close(fd)
                if target == declared:
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    self.assertEqual(json.loads(result.stdout)["result"]["project_root"], str(declared))
                    self.assertGreater(counts["declared"], 0, "tracer must detect a real body open")
                    self.assertEqual(counts["outside"], 0)
                else:
                    self.assertEqual((result.returncode, counts),
                                     (1, {"declared": 0, "outside": 0}),
                                     result.stdout + result.stderr)
                    self.assertTrue(json.loads(result.stdout)["error"].startswith("project_root_unsafe:"))

    def test_service_entry_does_not_execute_write_commands(self) -> None:
        self._init()
        root = self.root.resolve()
        before = (root / "4.eval/control/events.jsonl").read_bytes()
        fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            result, counts = self._traced_root_read(
                {"declared": root}, ["__graph_read_service", "--project", str(root),
                                     "--bound-root-fd", str(fd), "--format", "json", "init"], fd
            )
        finally:
            os.close(fd)
        self.assertEqual((result.returncode, counts), (1, {"declared": 0}))
        self.assertTrue(json.loads(result.stdout)["error"].startswith("argument_invalid:"))
        self.assertEqual((root / "4.eval/control/events.jsonl").read_bytes(), before)

    def test_inherited_session_keeps_verified_root_after_path_swap(self) -> None:
        import types

        anchor, _, outside, root = self._anchor_layout()
        module = self._module("projectctl_verified_inherited_session")
        descriptor = module.open_root_directory(root)
        try:
            with module.read_root_session(root, descriptor):
                self._swap_to_symlink(anchor, outside)
                result = module.command_read_file(types.SimpleNamespace(path="probe.txt"), root)
        finally:
            os.close(descriptor)
        self.assertEqual(result["file"]["sha256"], hashlib.sha256(b"inside\n").hexdigest())

    def test_read_session_reuses_one_root_descriptor_for_the_whole_read(self) -> None:
        """R17：一次读取全程复用同一个根描述符。会话打开后再替换祖先，读到的仍是原项目；
        根目录只从 / 逐级打开一次。"""
        import types

        anchor, _, outside, root = self._anchor_layout()
        module = self._module("projectctl_root_session")
        opened_roots = []
        original_open_root = module.open_root_directory

        def counting_open_root(path):
            opened_roots.append(path)
            return original_open_root(path)

        module.open_root_directory = counting_open_root
        with module.read_root_session(root):
            self._swap_to_symlink(anchor, outside)
            project = module.command_read_project(types.SimpleNamespace(), root)
            node = module.command_read_node(types.SimpleNamespace(node_id="build"), root)
            directory = module.command_read_node_directory(types.SimpleNamespace(), root)
            probe = module.command_read_file(types.SimpleNamespace(path="probe.txt"), root)
        self.assertEqual(opened_roots, [root])
        self.assertEqual([entry["id"] for entry in directory["nodes"]], ["build", "final_gate"])
        self.assertNotEqual(project["project"]["short_name"], "外部")
        self.assertEqual(node["node"]["id"], "build")
        self.assertEqual(probe["file"]["sha256"], hashlib.sha256(b"inside\n").hexdigest())
        # 会话结束后不再复用：同一路径现开，祖先是软链 → 拒绝。
        with self.assertRaises(module.ReadError) as raised:
            module.command_read_project(types.SimpleNamespace(), root)
        self.assertEqual(raised.exception.code, "project_root_unsafe")

    def test_mutation_control_root_opened_by_absolute_path(self) -> None:
        """变异对照：根描述符换回 attempt 6 的「按绝对路径 os.open(root, O_NOFOLLOW)」，
        祖先替换后读到外部文件（评审 6 的 outside_file_read: true）。"""
        marker = self.LEAK_MARKER
        anchor, _, outside, root = self._anchor_layout()
        self._swap_to_symlink(anchor, outside)
        module = self._module("projectctl_mut_root_open")
        module.open_root_directory = lambda path: module.os.open(
            path, module.os.O_RDONLY | module.os.O_NOFOLLOW | module.os.O_DIRECTORY
        )
        descriptor = module.open_project_file(root, "probe.txt")
        with os.fdopen(descriptor, "rb") as handle:
            self.assertEqual(handle.read().decode(), marker)

    def _run_main_at(self, module, root: Path, *arguments: str) -> tuple[int, str]:
        import contextlib
        import io

        stdout, stderr = io.StringIO(), io.StringIO()
        previous = sys.argv
        sys.argv = ["projectctl.py", "--project", str(root), "--format", "json", *arguments]
        try:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = module.main()
        finally:
            sys.argv = previous
        self.assertNotIn(self.LEAK_MARKER, stderr.getvalue())
        return code, stdout.getvalue()

    def test_fixed_sources_refuse_symlinks_out_of_project(self) -> None:
        marker = self.LEAK_MARKER
        self._init()
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        readme = (self.root / "README.md").read_text(encoding="utf-8")
        (outside / "README.md").write_text(
            readme.replace("stage: design", "stage: poc\nname_zh: 外部"), encoding="utf-8"
        )
        (outside / "marker.txt").write_text(marker, encoding="utf-8")

        def relink(relative: str, target: Path) -> None:
            path = self.root / relative
            backup = path.with_name(path.name + ".real")
            path.rename(backup)
            path.symlink_to(target, target_is_directory=target.is_dir())
            self.addCleanup(lambda: (path.unlink(), backup.rename(path)))

        # README 链到项目外：拒绝，不读外部 frontmatter。
        relink("README.md", outside / "README.md")
        result = self.run_cli("read-project", expected=1)
        self.assertTrue(json.loads(result.stdout)["error"].startswith("readme_unreadable: "))
        self.doCleanups()

        graph_copy = outside / "work-graph.yaml"
        graph_copy.write_bytes((self.root / "work-graph.yaml").read_bytes())
        relink("work-graph.yaml", graph_copy)
        for arguments in (("read-project",), ("read-events",), ("read-node", "build")):
            result = self.run_cli(*arguments, expected=1)
            self.assertTrue(json.loads(result.stdout)["error"].startswith("graph_unreadable: "))
        self.doCleanups()

        ledger_copy = outside / "events.jsonl"
        ledger_copy.write_bytes((self.root / "4.eval/control/events.jsonl").read_bytes())
        relink("4.eval/control/events.jsonl", ledger_copy)
        result = self.run_cli("read-events", expected=1)
        self.assertTrue(json.loads(result.stdout)["error"].startswith("ledger_unreadable: "))
        self.doCleanups()

        control_copy = outside / "control"
        shutil.copytree(self.root / "4.eval/control", control_copy)
        relink("4.eval/control", control_copy)
        result = self.run_cli("read-events", expected=1)
        self.assertTrue(json.loads(result.stdout)["error"].startswith("ledger_unreadable: "))
        self.doCleanups()
        self.assertTrue(self.result_json("read-project")["project"]["id"])

    def test_ledger_replaced_by_symlink_between_check_and_open_is_refused(self) -> None:
        self._init()
        module = self._module("projectctl_ledger_race")
        ledger = self.root / "4.eval/control/events.jsonl"
        outside = Path(self.temporary.name) / "outside-events.jsonl"
        outside.write_bytes(ledger.read_bytes())
        original_open = module.os.open
        replaced = False

        def replace_before_open(path, flags, **kwargs):
            nonlocal replaced
            if path == "events.jsonl" and "dir_fd" in kwargs and not replaced:
                ledger.unlink()
                ledger.symlink_to(outside)
                replaced = True
            return original_open(path, flags, **kwargs)

        module.os.open = replace_before_open
        try:
            with self.assertRaises(module.ReadError) as raised:
                module.read_snapshot(self.root.resolve())
        finally:
            module.os.open = original_open
        self.assertTrue(replaced)
        self.assertEqual(raised.exception.code, "ledger_unreadable")

    def test_mutation_controls_each_fix_is_load_bearing(self) -> None:
        """撤掉任一修复，同一 0 命中断言立刻变红。"""
        import types

        self._seed_secret_fixture()
        marker = self.LEAK_MARKER
        root = self.root.resolve()

        with self.subTest(fix="event whitelist projection"):
            module = self._module("projectctl_mut_projection")
            module.project_event = lambda event, ledger: event
            leaked = module.command_read_events(
                types.SimpleNamespace(cursor=None, before=None, limit=500), root
            )
            self.assertIn(marker, json.dumps(leaked))

        with self.subTest(fix="text digests"):
            module = self._module("projectctl_mut_digest")
            module.text_digest = lambda value, source, field: value
            leaked = module.command_read_node(types.SimpleNamespace(node_id="build"), root)
            self.assertIn(marker, json.dumps(leaked))

        with self.subTest(fix="budget key whitelist"):
            module = self._module("projectctl_mut_budget")
            module.budget_limits_projection = lambda limits, keys: dict(limits)
            leaked = module.command_read_project(types.SimpleNamespace(), root)
            self.assertIn(marker, json.dumps(leaked))

        with self.subTest(fix="short-name format check"):
            module = self._module("projectctl_mut_short_name")
            module.SHORT_NAME_RE = re.compile(r".*", re.DOTALL)
            leaked = module.command_read_project(types.SimpleNamespace(), root)
            self.assertIn(marker, json.dumps(leaked))

        events = self._events()
        events[-1]["event_type"] = marker
        self._rewrite_ledger(events)
        with self.subTest(fix="fixed error codes"):
            # 修复前的行为：把底层异常文本原样放进响应。账本里 event_type 是合成标记，
            # 重放错误文本带着它。
            baseline = self._module("projectctl_errors_baseline")
            code, safe = self._run_main(baseline, "read-node", "build")
            self.assertEqual(code, 1)
            self.assertNotIn(marker, safe)
            module = self._module("projectctl_mut_errors")
            module.read_failure = lambda exc: module.ProjectCtlError(str(exc.__cause__ or exc))
            code, raw = self._run_main(module, "read-node", "build")
            self.assertEqual(code, 1)
            self.assertIn(marker, raw)

    def test_mutation_control_safe_open_for_fixed_sources(self) -> None:
        import types

        marker = self.LEAK_MARKER
        self._init()
        outside = Path(self.temporary.name) / "outside-readme.md"
        readme = self.root / "README.md"
        outside.write_text(
            readme.read_text(encoding="utf-8").replace("stage: design", "stage: poc\nname_zh: 外部"),
            encoding="utf-8",
        )
        readme.rename(self.root / "README.real.md")
        readme.symlink_to(outside)
        module = self._module("projectctl_mut_safe_open")
        with self.assertRaises(module.ReadError):
            module.command_read_project(types.SimpleNamespace(), self.root.resolve())
        module.read_project_bytes = lambda root, relative, limit, **kwargs: (root / relative).read_bytes()
        leaked = module.command_read_project(types.SimpleNamespace(), self.root.resolve())
        self.assertEqual(leaked["project"]["short_name"], "外部")
        self.assertNotIn(marker, json.dumps(leaked))

    def test_read_node_returns_review_record_and_file_metadata_only(self) -> None:
        self._seed_secret_fixture()
        node = self.result_json("read-node", "build")["node"]
        review = node["attempts"][0]["reviews"][0]
        self.assertEqual(review["decision"], "rework")
        self.assertTrue(review["record"]["verified"])
        self.assertEqual(review["record"]["decision"], "rework")
        self.assertEqual(len(review["record"]["blocker_digests"]), 1)
        self.assertEqual(node["loop_log"]["path"], "4.eval/loops/build.md")
        loop_path = self.root / "4.eval/loops/build.md"
        self.assertEqual(
            node["loop_log"]["sha256"], hashlib.sha256(loop_path.read_bytes()).hexdigest()
        )
        self.assertEqual(node["loop_log"]["mtime_ns"], loop_path.stat().st_mtime_ns)
        self.assertTrue(node["attempts"][0]["loop_log_before"]["exists"])
        for item in node["evidence"]:
            self.assertEqual(
                set(item),
                {"path", "readable", "sha256", "size_bytes", "mtime_ns", "event_id",
                 "event_type", "attempt"},
            )
            self.assertEqual(item["attempt"], 1)

        review_path = self.root / review["review_path"]
        record = json.loads(review_path.read_text(encoding="utf-8"))
        record["blockers"] = ["tampered blocker"]
        review_path.write_text(json.dumps(record), encoding="utf-8")
        tampered = self.result_json("read-node", "build")["node"]["attempts"][0]["reviews"][0]
        self.assertFalse(tampered["record"]["verified"])
        self.assertIsNone(tampered["record"]["blocker_digests"])
        self.assertEqual(tampered["record"]["error_code"], "record_invalid")

    def test_read_file_returns_metadata_and_ledger_references_without_content(self) -> None:
        self._seed_secret_fixture()
        relative = "4.eval/loops/build.md"
        path = self.root / relative
        file = self.result_json("read-file", relative)["file"]
        self.assertEqual(
            set(file),
            {"path", "sha256", "size_bytes", "mtime_ns", "references", "references_truncated"},
        )
        self.assertEqual(file["sha256"], hashlib.sha256(path.read_bytes()).hexdigest())
        self.assertEqual(file["size_bytes"], path.stat().st_size)
        self.assertEqual(file["mtime_ns"], path.stat().st_mtime_ns)
        roles = {(item["role"], item["attempt"]) for item in file["references"]}
        self.assertIn(("loop_log", 1), roles)
        review_event = self._latest_event("node_rework", "build")
        report_snapshot = next(
            path for path in review_event["evidence_refs"]
            if path != review_event["metadata"]["review_path"]
        )
        report = self.result_json("read-file", report_snapshot)["file"]
        self.assertIn(
            ("evidence", "node_rework", 1),
            {(item["role"], item["event_type"], item["attempt"]) for item in report["references"]},
        )
        record = self.result_json("read-file", review_event["metadata"]["review_path"])["file"]
        self.assertIn("review_record", {item["role"] for item in record["references"]})
        unreferenced = self.result_json("read-file", "4.eval/control/evidence/extra.txt")["file"]
        self.assertEqual(unreferenced["references"], [])

    def test_read_file_rejects_paths_outside_project(self) -> None:
        self._init()
        outside = Path(self.temporary.name) / "outside.txt"
        outside.write_text("outside\n", encoding="utf-8")
        (self.root / "4.eval/control/evidence").mkdir(parents=True, exist_ok=True)
        (self.root / "4.eval/control/evidence/escape.txt").symlink_to(outside)
        (self.root / "linked-dir").symlink_to(Path(self.temporary.name), target_is_directory=True)
        for candidate, code in (
            ("../outside.txt", "path_outside_project"),
            ("4.eval/../../outside.txt", "path_outside_project"),
            (str(outside), "path_outside_project"),
            ("4.eval/control/evidence/escape.txt", "path_outside_project"),
            ("linked-dir/outside.txt", "path_outside_project"),
            ("4.eval/control/missing.txt", "file_not_found"),
            ("4.eval/control", "file_unreadable"),
        ):
            with self.subTest(candidate=candidate):
                error = self.run_cli("read-file", candidate, expected=1)
                self.assertTrue(json.loads(error.stdout)["error"].startswith(code + ": "))

    def test_read_commands_100_times_change_no_file_in_project(self) -> None:
        self._seed_secret_fixture()

        def fingerprints():
            entries = {}
            for path in sorted(self.root.rglob("*")):
                status = path.lstat()
                digest = (
                    hashlib.sha256(path.read_bytes()).hexdigest()
                    if path.is_file() and not path.is_symlink()
                    else None
                )
                entries[path.relative_to(self.root).as_posix()] = (digest, status.st_mtime_ns)
            return entries

        before = fingerprints()
        commands = [
            ("read-project",),
            ("read-node", "build"),
            ("read-node-directory",),
            ("read-events", "--limit", "50"),
            ("read-file", "4.eval/loops/build.md"),
        ]
        for _ in range(25):
            for command in commands:
                self.result_json(*command)
        self.assertEqual(fingerprints(), before)

    def test_read_file_enforces_source_processing_limit(self) -> None:
        import types

        self._init()
        module = self._module("projectctl_source_limit")
        relative = "4.eval/control/evidence/note.txt"
        self._write(relative, "12345")
        snapshot = module.read_snapshot(self.root.resolve())
        module.read_snapshot = lambda root: snapshot
        module.READ_SOURCE_MAX_BYTES = 4
        with self.assertRaises(module.ReadError) as raised:
            module.command_read_file(types.SimpleNamespace(path=relative), self.root.resolve())
        self.assertEqual(raised.exception.code, "file_too_large")

    def test_redaction_helpers_are_gone(self) -> None:
        module = self._module("projectctl_no_redaction")
        for name in (
            "sanitize_read_text", "sanitize_read_json", "redact_sensitive_assignments",
            "short_text", "project_limits",
        ):
            self.assertFalse(hasattr(module, name), name)
        help_text = self.run_cli("--help").stdout
        self.assertNotIn("read-text", help_text)

    def test_read_commands_fail_clearly_when_event_log_is_missing(self) -> None:
        (self.root / "4.eval/control").mkdir(parents=True, exist_ok=True)
        for arguments in (
            ("read-project",), ("read-node", "build"), ("read-node-directory",), ("read-events",)
        ):
            result = self.run_cli(*arguments, expected=1)
            self.assertTrue(json.loads(result.stdout)["error"].startswith("ledger_unreadable: "))

    def test_read_file_rejects_final_file_replaced_by_symlink_before_open(self) -> None:
        import types

        self._init()
        module = self._module("projectctl_final_file_race")
        relative = "4.eval/control/evidence/note.txt"
        self._write(relative, "inside\n")
        target = self.root / relative
        outside = Path(self.temporary.name) / "outside.txt"
        outside.write_text("SYNTHETIC-OUTSIDE-CONTENT\n", encoding="utf-8")
        original_open = module.os.open
        replaced = False

        def replace_before_open(path, flags, **kwargs):
            nonlocal replaced
            if path == "note.txt" and "dir_fd" in kwargs and not replaced:
                target.unlink()
                target.symlink_to(outside)
                replaced = True
            return original_open(path, flags, **kwargs)

        module.os.open = replace_before_open
        try:
            with self.assertRaises(module.ProjectCtlError):
                module.command_read_file(
                    types.SimpleNamespace(path=relative), self.root.resolve()
                )
        finally:
            module.os.open = original_open
        self.assertTrue(replaced)
        self.assertEqual(outside.read_text(encoding="utf-8"), "SYNTHETIC-OUTSIDE-CONTENT\n")

    def test_read_file_rejects_parent_replaced_by_symlink_before_open(self) -> None:
        import types

        self._init()
        module = self._module("projectctl_parent_race")
        relative = "4.eval/control/evidence/note.txt"
        self._write(relative, "inside\n")
        parent = self.root / "4.eval/control/evidence"
        outside = Path(self.temporary.name) / "outside"
        outside.mkdir()
        (outside / "note.txt").write_text("SYNTHETIC-OUTSIDE-CONTENT\n", encoding="utf-8")
        original_open = module.os.open
        replaced = False

        def replace_before_open(path, flags, **kwargs):
            nonlocal replaced
            if path == "evidence" and "dir_fd" in kwargs and not replaced:
                parent.rename(self.root / "4.eval/control/evidence-real")
                parent.symlink_to(outside, target_is_directory=True)
                replaced = True
            return original_open(path, flags, **kwargs)

        module.os.open = replace_before_open
        try:
            with self.assertRaises(module.ProjectCtlError):
                module.command_read_file(
                    types.SimpleNamespace(path=relative), self.root.resolve()
                )
        finally:
            module.os.open = original_open
        self.assertTrue(replaced)

    def test_open_project_file_rejects_fifo_without_blocking(self) -> None:
        import signal

        self._init()
        module = self._module("projectctl_fifo")
        relative = "4.eval/control/evidence/pipe"
        (self.root / relative).parent.mkdir(parents=True, exist_ok=True)
        os.mkfifo(self.root / relative)

        def alarm(_signum, _frame):
            raise TimeoutError("FIFO open blocked")

        previous_handler = signal.signal(signal.SIGALRM, alarm)
        signal.setitimer(signal.ITIMER_REAL, 1)
        try:
            with self.assertRaisesRegex(module.ProjectCtlError, "^file_unreadable: "):
                module.open_project_file(self.root.resolve(), relative)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)

    def test_read_snapshot_retries_when_graph_changes_during_read(self) -> None:
        self._init()
        module = self._module("projectctl_graph_retry")
        actual = module.graph_sha256(self.root)
        calls = 0

        def changing_hash(root):
            nonlocal calls
            calls += 1
            return "0" * 64 if calls == 1 else actual

        module.read_graph_digest = changing_hash
        graph, graph_hash, events, ledger = module.read_snapshot(self.root.resolve())
        self.assertEqual(ledger, "4.eval/control/events.jsonl")
        self.assertEqual(calls, 2)
        self.assertEqual(graph["graph_revision"], 1)
        self.assertEqual(graph_hash, actual)
        self.assertTrue(events)

    def test_read_node_marks_historical_contract_and_uses_amended_binding(self) -> None:
        self._set_policies(contract_amendment="in_place")
        self._init()
        self._start_build()
        original = self.result_json("read-node", "build")["node"]["attempts"][0]["contract"]
        self.assertTrue(original["text_available"])

        self._revise_build_and_init(
            lambda node: node.update(objective="synthetic amended objective")
        )
        historical = self.result_json("read-node", "build")["node"]["attempts"][0]["contract"]
        self.assertFalse(historical["text_available"])
        self.assertIsNone(historical["objective_digest"])
        self.assertIsNone(historical["acceptance_criteria_digests"])
        self.assertIn("unavailable", historical["unavailable_reason"])

        self._amend_build()
        amended = self.result_json("read-node", "build")["node"]["attempts"][0]["contract"]
        self.assertTrue(amended["text_available"])
        self.assertEqual(
            amended["objective_digest"]["sha256"],
            hashlib.sha256(b"synthetic amended objective").hexdigest(),
        )
        self.assertEqual(
            amended["node_spec_sha256"],
            self._latest_event("node_contract_amended", "build")["metadata"][
                "to_node_spec_sha256"
            ],
        )

    def test_read_node_reuses_evidence_hashes_within_response(self) -> None:
        import types

        self._init()
        self._start_build()
        self._submit_build()
        self._review_build("rework")
        module = self._module("projectctl_evidence_cache")
        original = module.bounded_file_digest
        calls = []

        def counted(handle, relative):
            calls.append(relative)
            return original(handle, relative)

        module.bounded_file_digest = counted
        result = module.command_read_node(types.SimpleNamespace(node_id="build"), self.root.resolve())
        paths = [item["path"] for item in result["node"]["evidence"]]
        self.assertTrue(paths)
        # 证据与 loop 日志共用同一缓存：每个路径只算一次哈希。
        self.assertEqual(len(calls), len(set(paths) | {result["node"]["loop_log"]["path"]}))
        self.assertEqual(len(calls), len(set(calls)))

    def test_read_events_rejects_corrupt_hash_chain(self) -> None:
        self._init()
        path = self.root / "4.eval/control/events.jsonl"
        events = self._events()
        events[0]["event_sha256"] = "0" * 64
        path.write_text("".join(json.dumps(event) + "\n" for event in events), encoding="utf-8")
        error = self.run_cli("read-events", expected=1)
        self.assertEqual(
            json.loads(error.stdout)["error"],
            "ledger_chain_invalid: event log hash chain is broken (line 1, field event_sha256)",
        )


    # ---- n081：完整节点目录 read-node-directory ----

    def _add_planned_node(self, node_id: str, **extra) -> None:
        """在 Graph 末尾追加一个从未开工、也没有任何事件的节点（依赖 final_gate，始终 planned）。
        须在 _init 之前调用，让 init 校验并登记这一版 Graph。"""
        graph = self._load_graph()
        node = self._node(
            node_id,
            depends_on=["final_gate"],
            kind="task",
            risk="low",
            route_class="economy",
            reviewer_route="balanced",
            deliverable=f"2.code/{node_id}.txt",
            goal=f"3.prompts/goals/{node_id}.md",
            command=f"test -s 2.code/{node_id}.txt",
        )
        self._write(f"3.prompts/goals/{node_id}.md")
        self._write(f"4.eval/loops/{node_id}.md", "loop\n")
        node.update(extra)
        graph["nodes"].append(node)
        self._save_graph(graph)

    def test_read_node_directory_lists_every_graph_node_including_never_started(self) -> None:
        self._add_planned_node("later_task", name="后续任务")
        self._init()
        self._start_build()
        self._submit_build()
        self._review_build("rework")
        self.result_json("start", "build", "--actor", "worker-c", "--model", "deepseek")
        result = self.result_json("read-node-directory")
        graph_ids = [node["id"] for node in self._load_graph()["nodes"]]
        self.assertEqual(result["node_count"], len(graph_ids))
        self.assertEqual([entry["id"] for entry in result["nodes"]], graph_ids)
        self.assertEqual(result["content_policy"], "metadata-only")
        self.assertEqual(result["event_cursor"], self._events()[-1]["event_id"])
        self.assertEqual(
            result["graph"]["sha256"],
            hashlib.sha256((self.root / "work-graph.yaml").read_bytes()).hexdigest(),
        )
        entries = {entry["id"]: entry for entry in result["nodes"]}
        build = entries["build"]
        self.assertEqual(build["status"], "running")
        self.assertEqual(build["attempt_count"], 2)
        self.assertEqual(build["latest_attempt"], 2)
        self.assertEqual(build["latest_executor"]["id"], "worker-c")
        self.assertEqual(build["latest_executor"]["model"], "deepseek")
        self.assertEqual(build["last_event"]["event_type"], "node_started")
        self.assertEqual(build["last_event"]["event_id"], self._events()[-1]["event_id"])
        # 从未有事件的节点照样出现：状态来自 Graph 重放，轮次 0，执行者与最近事件为 null。
        node_ids_with_events = {event.get("node_id") for event in self._events()}
        for never in ("final_gate", "later_task"):
            self.assertNotIn(never, node_ids_with_events)
            self.assertEqual(entries[never]["status"], "planned")
            self.assertEqual(entries[never]["attempt_count"], 0)
            self.assertIsNone(entries[never]["latest_attempt"])
            self.assertIsNone(entries[never]["latest_executor"])
            self.assertIsNone(entries[never]["last_event"])
        self.assertEqual(entries["later_task"]["short_name"], "后续任务")
        self.assertIsNone(entries["build"]["short_name"])  # 没写 name → null
        self.assertEqual(entries["later_task"]["code"], "later")
        self.assertEqual(entries["final_gate"]["code"], "final")
        # 与 read-node 逐个对照：状态、轮次数、最近执行者一致。
        for node_id in graph_ids:
            node = self.result_json("read-node", node_id)["node"]
            self.assertEqual(entries[node_id]["status"], node["status"])
            self.assertEqual(entries[node_id]["attempt_count"], len(node["attempts"]))
            self.assertEqual(entries[node_id]["short_name"], node["short_name"])
            self.assertEqual(entries[node_id]["title_digest"], node["title_digest"])
            latest = node["attempts"][-1]["executor"] if node["attempts"] else None
            self.assertEqual(entries[node_id]["latest_executor"], latest)
        # 每条只有白名单键。
        for entry in result["nodes"]:
            self.assertEqual(
                set(entry),
                {"id", "code", "short_name", "title_digest", "status", "attempt_count",
                 "latest_attempt", "latest_executor", "last_event"},
            )
        self.assertEqual(
            set(result),
            {"graph", "event_cursor", "project_root", "content_policy", "node_count", "nodes"},
        )

    def test_read_node_directory_returns_more_than_list_cap_without_truncation(self) -> None:
        """节点数超过其它列表的 100 条上限时也不截断：条数始终等于 Graph 节点数。"""
        self._init()
        graph = self._load_graph()
        template = graph["nodes"][0]
        for index in range(150):
            node = json.loads(json.dumps(template))
            node["id"] = f"bulk{index:03d}_item"
            node["depends_on"] = ["final_gate"]
            graph["nodes"].append(node)
        self._save_graph(graph)
        result = self.result_json("read-node-directory")
        self.assertEqual(result["node_count"], 152)
        self.assertEqual(len(result["nodes"]), 152)
        self.assertEqual(result["nodes"][-1]["code"], "bulk149")

    def test_node_short_name_uses_the_project_short_name_rule(self) -> None:
        """节点简称与项目简称同一条规则：同一个候选值写进 README name_zh 与节点 name，
        read-project 与 read-node-directory 的判定逐个相同。阳性对照：合规值原样返回。"""
        import types

        self._init()
        module = self._module("projectctl_node_short_name")
        readme_template = (self.root / "README.md").read_text(encoding="utf-8")
        valid = ["节点目录", "SwiftUI 外壳", "登录中心·授权", "G1-外壳", "A", "一二三四五六七八九十一二三四五六"]
        invalid = [
            "一二三四五六七八九十一二三四五六七",  # 17 个字符，超长
            " 前导空格",
            "-开头",
            "名_称",
            "<b>粗</b>",
            "名\n称",
            "名\x1b[31m称",
            "rm -rf /",
            "密码: x",
            self.LEAK_MARKER,
            "",
        ]
        non_strings = [17, ["列表"], {"k": "v"}, True]
        candidates = [(value, True) for value in valid] + [(value, False) for value in invalid]
        candidates += [(value, False) for value in non_strings]
        for value, accepted in candidates:
            with self.subTest(value=value):
                graph = self._load_graph()
                graph["nodes"][1]["name"] = value
                self._save_graph(graph)
                self._write(
                    "README.md",
                    readme_template.replace(
                        "stage: design\n",
                        "stage: design\n" + yaml.safe_dump({"name_zh": value}, allow_unicode=True),
                        1,
                    ),
                )
                with module.read_root_session(self.root.resolve()):
                    project = module.command_read_project(types.SimpleNamespace(), self.root.resolve())
                    directory = module.command_read_node_directory(
                        types.SimpleNamespace(), self.root.resolve()
                    )
                node_name = directory["nodes"][1]["short_name"]
                self.assertEqual(node_name, project["project"]["short_name"])
                self.assertEqual(node_name, value if accepted else None)
                self.assertEqual(directory["node_count"], 2)

    def test_read_node_directory_rejects_ambiguous_node_tables(self) -> None:
        self._init()
        graph = self._load_graph()
        graph["nodes"].append(dict(graph["nodes"][1]))  # 重复 id
        self._save_graph(graph)
        error = self.run_cli("read-node-directory", expected=1)
        self.assertEqual(
            json.loads(error.stdout)["error"], "graph_invalid: work-graph.yaml is not a valid graph"
        )
        module = self._module("projectctl_directory_nodes")
        for nodes in ("not a list", [{"title": "no id"}], ["string node"], [{"id": 7}]):
            with self.subTest(nodes=nodes):
                with self.assertRaises(module.ReadError) as raised:
                    module.directory_graph_nodes({"nodes": nodes})
                self.assertEqual(raised.exception.code, "graph_invalid")
        # 不合格的 id 照样占一条（条数不变），但 id 与编号为 null，不回显原值。
        graph["nodes"].pop()
        bad = dict(graph["nodes"][1])
        bad["id"] = f"bad_{self.LEAK_MARKER} x"
        bad["depends_on"] = ["final_gate"]
        graph["nodes"].append(bad)
        self._save_graph(graph)
        result = self.run_cli("read-node-directory")
        self.assertNotIn(self.LEAK_MARKER, result.stdout + result.stderr)
        directory = json.loads(result.stdout)["result"]
        self.assertEqual(directory["node_count"], 3)
        self.assertIsNone(directory["nodes"][2]["id"])
        self.assertIsNone(directory["nodes"][2]["code"])
        self.assertEqual(directory["nodes"][2]["title_digest"]["field"], "nodes[?].title")

    def test_mutation_control_directory_from_events_misses_never_started_nodes(self) -> None:
        """变异对照：把节点目录换回 n079 外壳的做法（由事件去重得到节点），从未有事件的节点
        消失，「条数 = Graph 节点数」的断言立刻抓到。"""
        import types

        self._add_planned_node("later_task")
        self._init()
        self._start_build()
        module = self._module("projectctl_mut_directory_from_events")
        root = self.root.resolve()

        def from_events(graph):
            with_events = {event.get("node_id") for event in self._events()}
            return [node for node in graph["nodes"] if node["id"] in with_events]

        module.directory_graph_nodes = from_events
        with module.read_root_session(root):
            mutated = module.command_read_node_directory(types.SimpleNamespace(), root)
        graph_count = len(self._load_graph()["nodes"])
        self.assertEqual(graph_count, 3)
        self.assertNotEqual(mutated["node_count"], graph_count)
        self.assertEqual([entry["id"] for entry in mutated["nodes"]], ["build"])
        baseline = self._module("projectctl_directory_baseline")
        with baseline.read_root_session(root):
            correct = baseline.command_read_node_directory(types.SimpleNamespace(), root)
        self.assertEqual(correct["node_count"], graph_count)

    def test_mutation_control_unvalidated_node_name_leaks(self) -> None:
        """变异对照：简称不过格式校验直接返回时，合成标记出现在输出里（阳性对照成立）。"""
        import types

        self._init()
        graph = self._load_graph()
        graph["nodes"][0]["name"] = f"名称 {self.LEAK_MARKER}"
        self._save_graph(graph)
        root = self.root.resolve()
        baseline = self._module("projectctl_name_baseline")
        with baseline.read_root_session(root):
            clean = baseline.command_read_node_directory(types.SimpleNamespace(), root)
        self.assertNotIn(self.LEAK_MARKER, json.dumps(clean, ensure_ascii=False))
        module = self._module("projectctl_mut_name_unvalidated")
        module.pattern_field = lambda pattern: (lambda value: value)
        with module.read_root_session(root):
            leaked = module.command_read_node_directory(types.SimpleNamespace(), root)
        self.assertIn(self.LEAK_MARKER, json.dumps(leaked, ensure_ascii=False))

    REAL_PROJECT = Path(
        os.environ.get(
            "PROJECTCTL_REAL_PROJECT",
            str(Path.home() / "ai/00.projects/infra-visible-agent-orchestration"),
        )
    )

    @unittest.skipUnless(
        (REAL_PROJECT / "work-graph.yaml").is_file(), "real project not present on this machine"
    )
    def test_read_node_directory_matches_real_project_graph(self) -> None:
        """真实项目对照：条数与 id 顺序等于 work-graph.yaml 的节点；从未有事件的节点都在，
        且恰好是目录里 last_event 为 null 的那些。Graph 在读取期间变化时重试。"""
        root = self.REAL_PROJECT
        for _ in range(5):
            raw = (root / "work-graph.yaml").read_bytes()
            graph = yaml.safe_load(raw)
            result = subprocess.run(
                [sys.executable, str(PROJECTCTL), "--project", str(root), "--format", "json",
                 "read-node-directory"],
                text=True, capture_output=True, check=False, env=cli_env(),
            )
            self.assertEqual(result.returncode, 0, result.stdout)
            self.assertEqual(result.stderr, "")
            directory = json.loads(result.stdout)["result"]
            if directory["graph"]["sha256"] == hashlib.sha256(raw).hexdigest():
                break
            time.sleep(0.5)
        else:
            self.fail("work-graph.yaml kept changing during the read")
        graph_ids = [node["id"] for node in graph["nodes"]]
        self.assertGreater(len(graph_ids), 67)  # n079 评审时事件去重只看到 67 个
        self.assertEqual(directory["node_count"], len(graph_ids))
        self.assertEqual([entry["id"] for entry in directory["nodes"]], graph_ids)
        ledger = root / graph["state_control"]["event_log"]
        with_events = {
            json.loads(line).get("node_id")
            for line in ledger.read_text(encoding="utf-8").splitlines()
            if line.strip()
        }
        never = [node_id for node_id in graph_ids if node_id not in with_events]
        self.assertEqual(
            never, [entry["id"] for entry in directory["nodes"] if entry["last_event"] is None]
        )
        for entry in directory["nodes"]:
            if entry["id"] in never:
                self.assertEqual(entry["attempt_count"], 0)
                self.assertIsNone(entry["latest_executor"])
        names = {node["id"]: node.get("name") for node in graph["nodes"]}
        for entry in directory["nodes"]:
            name = names[entry["id"]]
            if isinstance(name, str) and re.fullmatch(r"[一-鿿]{2,8}", name):
                self.assertEqual(entry["short_name"], name)
            if name is None:
                self.assertIsNone(entry["short_name"])

if __name__ == "__main__":
    unittest.main()
