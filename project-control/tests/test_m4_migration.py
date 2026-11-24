"""Compare the frozen controller, new controller, and legacy entry in isolation.

The old controller comes from the n080 split commit and is checked against the
evidence manifest. All writable projects are synthetic and live under /private/tmp.
"""

from __future__ import annotations

import argparse
import copy
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

import test_projectctl as fixture_module


CONTROLLER = Path(__file__).resolve().parents[1]
REPO = CONTROLLER.parent
SPLIT = "f2203aec68819648e84b9ea0cc933fa76f6d728b"
LEDGER = Path("4.eval/control/events.jsonl")
HEAD = Path("4.eval/control/ledger-head.json")
TIMESTAMP = re.compile(r"\b\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?(?:Z|[+-]\d\d:\d\d)\b")
SUBMIT_SECONDS = 7.25
REVIEW_SECONDS = 13


def digest(value):
    return hashlib.sha256(value).hexdigest()


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False,
                      separators=(",", ":"), allow_nan=False).encode("utf-8")


class M4MigrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="m4-legacy-", dir="/private/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.guards = self.root / "bin"
        self.guards.mkdir()
        for name in ("claude", "codex", "grok", "kimi", "gemini", "opencode"):
            path = self.guards / name
            path.write_text("#!/bin/sh\nexit 99\n", encoding="ascii")
            path.chmod(0o700)
        self.env = {
            "HOME": str(self.home),
            "PATH": str(self.guards) + ":/usr/bin:/bin:/usr/sbin:/sbin",
            "LC_ALL": "C",
            "TZ": "UTC",
            "PYTHONNOUSERSITE": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }
        evidence = os.environ.get("ANPAI_M4_N080_EVIDENCE")
        if not evidence:
            self.fail("ANPAI_M4_N080_EVIDENCE must name the n080 evidence directory")
        manifest = json.loads((Path(evidence) / "live-controller-before.json").read_text())
        self.old = self.root / "frozen-original"
        for name, expected_hash in manifest.items():
            relative = Path(name)
            self.assertFalse(relative.is_absolute() or ".." in relative.parts)
            result = subprocess.run(
                ["git", "-c", "core.hooksPath=/dev/null", "show", f"{SPLIT}:{name}"],
                cwd=REPO, env=self.env, check=True, capture_output=True,
            )
            self.assertEqual(digest(result.stdout), expected_hash, name)
            path = self.old / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(result.stdout)

        template = self.root / "synthetic-template"
        template.mkdir()
        fixture = fixture_module.ProjectCtlTests("runTest")
        fixture.root = template
        fixture._write_fixture()
        fixture._set_policies(contract_amendment="in_place")
        # A future fractional mtime relative to second-resolution ledger times
        # otherwise makes verify-chain legitimately print -0.0 in one copy.
        fixture_mtime = int(time.time()) - 60
        for path in template.rglob("*"):
            if path.is_file():
                os.utime(path, (fixture_mtime, fixture_mtime))
        self.stages = {}
        for name in ("original", "new", "shim"):
            workspace = self.root / name
            project = workspace / "00.projects/demo-project"
            project.parent.mkdir(parents=True)
            shutil.copytree(template, project, copy_function=shutil.copy2)
            checkout = workspace / "05.code/github/Tingschen287/terminal-deck"
            target = checkout / "project-control"
            target.mkdir(parents=True)
            shutil.copy2(CONTROLLER / "projectctl.py", target / "projectctl.py")
            shutil.copytree(CONTROLLER / "schemas", target / "schemas")
            entry = workspace / "01.assets/project-control/projectctl.py"
            entry.parent.mkdir(parents=True)
            if name == "original":
                shutil.copytree(self.old, entry.parent, dirs_exist_ok=True)
            else:
                shutil.copy2(CONTROLLER / "compat/projectctl.py", entry)
            if name == "new":
                entry = target / "projectctl.py"
            self.stages[name] = {"workspace": workspace, "project": project,
                                 "entry": entry, "checkout": checkout}
            self.assert_safe_stage(name)

    def assert_safe_stage(self, stage):
        data = self.stages[stage]
        temporary_root = Path("/private/tmp").resolve()
        self.assertTrue(self.root.is_relative_to(temporary_root))
        for key in ("workspace", "project", "entry", "checkout"):
            self.assertTrue(data[key].resolve().is_relative_to(self.root), (stage, key))
        self.assertTrue(data["project"].resolve().is_relative_to(data["workspace"].resolve()))
        self.assertFalse(data["project"].is_symlink())

    def invoke(self, stage, arguments, *, cwd=None, explicit_project=True, env=None,
               relative_entry=False):
        self.assert_safe_stage(stage)
        data = self.stages[stage]
        self.assertTrue(Path(cwd or data["project"]).resolve().is_relative_to(self.root))
        entry = os.path.relpath(data["entry"], cwd or data["project"]) if relative_entry else str(data["entry"])
        command = [sys.executable, "-B", entry]
        if explicit_project:
            command += ["--project", str(data["project"])]
        command += list(arguments)
        working_dir = Path(cwd or data["project"]).resolve()
        # Parse the completed argv, including argparse's --project= and
        # abbreviated forms. Reject duplicates instead of trusting the first.
        parser = argparse.ArgumentParser(add_help=False)
        parser.add_argument("--project", action="append")
        options, _ = parser.parse_known_args(command[3:])
        projects = options.project or []
        self.assertLessEqual(len(projects), 1, "duplicate --project")
        candidate = projects[0] if projects and projects[0] else str(working_dir)
        self.assertFalse(candidate.startswith("~"), "ambiguous home expansion")
        final_path = (working_dir / candidate).resolve()
        project = data["project"].resolve()
        self.assertTrue((project / "work-graph.yaml").is_file())
        self.assertTrue(final_path.is_relative_to(project), final_path)
        self.assertTrue(final_path.is_relative_to(Path("/private/tmp").resolve()), final_path)
        return subprocess.run(command, cwd=working_dir,
                              env=self.env if env is None else env,
                              capture_output=True, text=True, timeout=30)

    def project_file(self, stage, relative):
        project = self.stages[stage]["project"].resolve()
        path = Path(relative)
        self.assertFalse(path.is_absolute() or ".." in path.parts)
        path = (project / path).resolve()
        self.assertTrue(path.is_relative_to(project))
        self.assertTrue(path.is_file(), relative)
        return path

    def checked_snapshot(self, stage, descriptor):
        snapshot = self.project_file(stage, descriptor["snapshot_path"])
        source = self.project_file(stage, descriptor["source_path"])
        self.assertEqual(descriptor["type"], "file")
        self.assertEqual(digest(snapshot.read_bytes()), descriptor["sha256"])
        self.assertEqual(snapshot.stat().st_size, descriptor["size_bytes"])
        self.assertEqual(source.read_bytes(), snapshot.read_bytes())

    def checked_document(self, stage, relative, hash_key, expected_hash):
        document = json.loads(self.project_file(stage, relative).read_text())
        body = dict(document)
        recorded_hash = body.pop(hash_key)
        self.assertEqual(recorded_hash, expected_hash)
        self.assertEqual(recorded_hash, digest(canonical(body)))
        return document

    def checked_ledger(self, stage):
        project = self.stages[stage]["project"]
        events = [json.loads(line) for line in (project / LEDGER).read_text().splitlines()]
        self.assertTrue(events)
        head = json.loads((project / HEAD).read_text())
        previous = "0" * 64
        replacements = {}
        ids = set()
        for seq, event in enumerate(events, 1):
            self.assertEqual(event["seq"], seq)
            self.assertEqual(event["prev_event_sha256"], previous)
            without_hash = dict(event)
            actual_hash = without_hash.pop("event_sha256")
            self.assertEqual(actual_hash, digest(canonical(without_hash)))
            self.assertNotIn(event["event_id"], ids)
            ids.add(event["event_id"])
            replacements[event["event_id"]] = f"<event-id-{seq}>"
            replacements[actual_hash] = f"<event-hash-{seq}>"
            descriptors = event.get("metadata", {}).get("evidence_snapshots", [])
            if descriptors:
                self.assertEqual(event["evidence_refs"],
                                 [item["snapshot_path"] for item in descriptors])
            for index, descriptor in enumerate(descriptors, 1):
                relative = Path(descriptor["snapshot_path"])
                self.assertEqual(relative.parts[:5],
                                 ("4.eval", "control", "incidents", event["event_type"], event["node_id"]))
                incident_id = relative.parts[5]
                self.assertRegex(incident_id, r"^[0-9a-f]{32}$")
                snapshot = (project / relative).resolve()
                self.assertTrue(snapshot.is_relative_to(project.resolve()))
                self.assertEqual(descriptor["type"], "file")
                self.assertEqual(digest(snapshot.read_bytes()), descriptor["sha256"])
                self.assertEqual(snapshot.stat().st_size, descriptor["size_bytes"])
                self.checked_snapshot(stage, descriptor)
                replacements[incident_id] = f"<incident-id-{seq}-{index}>"
            for relative in event["evidence_refs"]:
                self.project_file(stage, relative)
            previous = actual_hash
        self.assertEqual(head["seq"], events[-1]["seq"])
        self.assertEqual(head["event_id"], events[-1]["event_id"])
        self.assertEqual(head["event_sha256"], events[-1]["event_sha256"])
        without_hash = dict(head)
        head_hash = without_hash.pop("head_sha256")
        self.assertEqual(head_hash, digest(canonical(without_hash)))
        replacements[head_hash] = "<head-hash>"
        by_type = {event["event_type"]: event for event in events}
        if "node_submitted" in by_type:
            submitted = by_type["node_submitted"]
            metadata = submitted["metadata"]
            self.assertEqual(submitted["evidence_refs"], [metadata["manifest_path"]])
            manifest = self.checked_document(stage, metadata["manifest_path"],
                                             "manifest_sha256", metadata["manifest_sha256"])
            self.assertEqual(submitted["usage"], manifest["usage"])
            self.assertEqual(manifest["node_id"], submitted["node_id"])
            self.assertEqual(manifest["attempt"], submitted["attempt"])
            self.assertEqual(manifest["node_spec_sha256"], metadata["node_spec_sha256"])
            self.assertEqual(manifest["started_at"], by_type["node_started"]["occurred_at"])
            self.assertEqual(manifest["node_spec_sha256"],
                             by_type["node_contract_amended"]["metadata"]["to_node_spec_sha256"])
            submission_id = manifest["submission_id"]
            self.assertRegex(submission_id, r"^[0-9a-f]{32}$")
            self.assertIn("submission-" + submission_id, metadata["manifest_path"])
            replacements[submission_id] = "<submission-id>"
            replacements[manifest["manifest_sha256"]] = "<manifest-hash>"
            self.assertTrue(manifest["artifacts"] and manifest["evidence"] and manifest["checks"])
            for descriptor in manifest["artifacts"] + manifest["evidence"]:
                self.checked_snapshot(stage, descriptor)
            for index, check in enumerate(manifest["checks"], 1):
                self.assertEqual((check["exit_code"], check["passed"], check["timed_out"]),
                                 (0, True, False))
                self.assertGreaterEqual(check["elapsed_seconds"], 0)
                log = self.project_file(stage, check["log_path"])
                self.assertEqual(digest(log.read_bytes()), check["log_sha256"])
                self.assertIn("exit_code=0\ntimed_out=false\n", log.read_text())
                elapsed = re.escape(f"{check['elapsed_seconds']:.3f}")
                self.assertRegex(log.read_text(), rf"(?m)^elapsed_seconds={elapsed}$")
                replacements[check["log_sha256"]] = f"<check-log-hash-{index}>"
        if "node_accepted" in by_type:
            accepted = by_type["node_accepted"]
            metadata = accepted["metadata"]
            review = self.checked_document(stage, metadata["review_path"],
                                           "review_sha256", metadata["review_sha256"])
            self.assertEqual(accepted["usage"], review["usage"])
            self.assertEqual(review["reviewed_manifest_path"], by_type["node_submitted"]["metadata"]["manifest_path"])
            self.assertEqual(review["reviewed_manifest_sha256"], by_type["node_submitted"]["metadata"]["manifest_sha256"])
            self.assertEqual(metadata["manifest_path"], review["reviewed_manifest_path"])
            self.assertEqual(metadata["manifest_sha256"], review["reviewed_manifest_sha256"])
            self.assertEqual(review["decision"], "accept")
            self.assertTrue(review["independent_from_executor"])
            self.assertEqual(accepted["evidence_refs"], [review["report"]["snapshot_path"], metadata["review_path"]])
            self.checked_snapshot(stage, review["report"])
            review_dir = Path(metadata["review_path"]).parent.name
            self.assertRegex(review_dir, r"^review-[0-9a-f]{32}$")
            replacements[review_dir.removeprefix("review-")] = "<review-id>"
            replacements[review["review_sha256"]] = "<review-hash>"
        return events, head, replacements

    def normalized(self, stage, value, replacements):
        # Normalize only paths, timestamps, generated IDs and their hashes.
        result = value.replace(str(self.stages[stage]["workspace"]), "<workspace>")
        for original, replacement in sorted(replacements.items(), key=lambda pair: -len(pair[0])):
            result = result.replace(original, replacement)
        result = TIMESTAMP.sub("<timestamp>", result)
        return result

    def comparable_events(self, stage, events):
        """Remove measured verification time only, retaining declared usage."""
        result = copy.deepcopy(events)
        for event in result:
            if event["event_type"] != "node_submitted":
                continue
            manifest = json.loads(self.project_file(stage, event["metadata"]["manifest_path"]).read_text())
            measured = sum(check["elapsed_seconds"] for check in manifest["checks"])
            self.assertEqual(event["usage"], manifest["usage"])
            self.assertEqual(event["usage"]["elapsed_seconds"], SUBMIT_SECONDS + measured)
            event["usage"]["elapsed_seconds"] = SUBMIT_SECONDS
        return result

    def compare(self, results, replacements):
        signatures = {}
        for stage, result in results.items():
            signatures[stage] = (result.returncode,
                                 self.normalized(stage, result.stdout, replacements[stage]),
                                 self.normalized(stage, result.stderr, replacements[stage]))
        self.assertEqual(signatures["original"], signatures["new"])
        self.assertEqual(signatures["original"], signatures["shim"])

    def run_three(self, arguments, *, expected=0):
        results = {stage: self.invoke(stage, ["--format", "json", *arguments])
                   for stage in self.stages}
        for stage, result in results.items():
            self.assertEqual(result.returncode, expected, (stage, arguments, result.stderr, result.stdout))
        return results

    def prepare_amendment(self):
        for stage, data in self.stages.items():
            self.assert_safe_stage(stage)
            fixture = fixture_module.ProjectCtlTests("runTest")
            fixture.root = data["project"]
            graph = fixture._load_graph()
            graph["graph_revision"] += 1
            fixture._add_build_criterion(graph["nodes"][0])
            fixture._save_graph(graph)
            self.set_stable_mtime(data["project"] / "work-graph.yaml")
        return self.run_three(["init", "--project-id", "demo-project"])

    @staticmethod
    def set_stable_mtime(path):
        # Ledger timestamps have second precision; avoid +/- zero-day lag due
        # solely to fractional mtimes on freshly created synthetic inputs.
        timestamp = int(time.time()) - 60
        os.utime(path, (timestamp, timestamp))

    def prepare_submission(self):
        for stage, data in self.stages.items():
            self.assert_safe_stage(stage)
            fixture = fixture_module.ProjectCtlTests("runTest")
            fixture.root = data["project"]
            fixture._write("2.code/out.txt", "ok")
            fixture._record_build_loop("synthetic work complete")
            self.set_stable_mtime(data["project"] / "2.code/out.txt")
            self.set_stable_mtime(data["project"] / "4.eval/loops/build.md")

    def prepare_review(self):
        for stage, data in self.stages.items():
            self.assert_safe_stage(stage)
            fixture = fixture_module.ProjectCtlTests("runTest")
            fixture.root = data["project"]
            fixture._write("4.eval/reports/build-review.md", "independent synthetic review\n")
            self.set_stable_mtime(data["project"] / "4.eval/reports/build-review.md")

    def assert_lifecycle(self, ledgers):
        normalized = {}
        for stage, (events, head, mapping) in ledgers.items():
            self.assertEqual([event["event_type"] for event in events], [
                "project_initialized", "graph_validated", "node_blocked", "node_resumed",
                "node_started", "node_failed", "node_resumed", "node_started",
                "graph_validated", "node_contract_amended",
                "node_submitted", "node_accepted",
            ])
            self.assertEqual(events[-1]["to_status"], "accepted")
            manifest_path = events[-2]["metadata"]["manifest_path"]
            review_path = events[-1]["metadata"]["review_path"]
            manifest = json.loads(self.project_file(stage, manifest_path).read_text())
            review = json.loads(self.project_file(stage, review_path).read_text())
            measured = sum(check["elapsed_seconds"] for check in manifest["checks"])
            self.assertEqual(manifest["usage"]["elapsed_seconds"], SUBMIT_SECONDS + measured)
            self.assertEqual(events[-2]["usage"]["elapsed_seconds"], SUBMIT_SECONDS + measured)
            self.assertEqual(review["usage"]["elapsed_seconds"], REVIEW_SECONDS)
            self.assertEqual(events[-1]["usage"]["elapsed_seconds"], REVIEW_SECONDS)
            check_logs = []
            for check in manifest["checks"]:
                content = self.project_file(stage, check["log_path"]).read_text()
                # The log hash was checked against the bytes above. Compare its
                # content too, removing only the measured execution time.
                check_logs.append(re.sub(r"(?m)^elapsed_seconds=\d+(?:\.\d+)?$",
                                         "elapsed_seconds=<elapsed-time>", content))
                check["elapsed_seconds"] = "<verification-time>"
            manifest["usage"]["elapsed_seconds"] = SUBMIT_SECONDS
            normalized[stage] = self.normalized(
                stage, json.dumps([self.comparable_events(stage, events), head, manifest, review,
                                   check_logs], sort_keys=True), mapping)
        self.assertEqual(normalized["original"], normalized["new"])
        self.assertEqual(normalized["original"], normalized["shim"])

    def test_all_old_commands_and_aliases_three_way(self):
        spec = importlib.util.spec_from_file_location("frozen_m4_projectctl", self.old / "projectctl.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        parser = module.build_parser(["amend"])
        subparsers = next(action for action in parser._actions
                          if isinstance(action, argparse._SubParsersAction))
        expected = set(subparsers.choices)
        cases = [
            (["init", "--project-id", "demo-project"], 0),
            (["validate", "--static-only"], 0),
            (["verify-chain"], 0),
            (["status"], 0),
            (["render"], 0),
            (["next"], 0),
            (["brief", "build"], 0),
            (["read-project"], 0),
            (["read-node", "build"], 0),
            (["read-node-directory"], 0),
            (["read-events", "--limit", "5"], 0),
            (["read-file", "README.md"], 0),
            (["block", "build", "--actor", "worker", "--reason", "fixture",
              "--required-action", "resolve fixture"], 0),
            (["resume", "build", "--actor", "planner", "--reason", "resolved"], 0),
            (["fail", "build", "--actor", "worker", "--reason", "fixture"], 1),
            (["start", "build", "--actor", "worker-a", "--model", "glm"], 0),
            (["fail", "build", "--actor", "worker-a", "--reason", "synthetic failure",
              "--evidence", "README.md"], 0),
            (["resume", "build", "--actor", "planner", "--reason", "retry fixture"], 0),
            (["start", "build", "--actor", "worker-a", "--model", "glm"], 0),
            (["amend", "build", "--actor", "planner", "--owner-quote", "continue fixture",
              "--reason", "synthetic criterion change"], 0),
            (["submit", "build", "--actor", "worker-a", "--summary", "fixture complete",
              "--elapsed-seconds", str(SUBMIT_SECONDS)], 0),
            (["review", "build", "--decision", "accept", "--reviewer", "reviewer-b",
              "--route-class", "balanced", "--model", "kimi",
              "--report", "4.eval/reports/build-review.md", "--reason", "fixture reviewed",
              "--elapsed-seconds", str(REVIEW_SECONDS)], 0),
        ]
        self.assertEqual({args[0] for args, _ in cases}, expected)
        observations = []
        for args, code in cases:
            if args[0] == "amend":
                observations.append(self.prepare_amendment())
            if args[0] == "submit":
                self.prepare_submission()
            if args[0] == "review":
                self.prepare_review()
            observations.append(self.run_three(args, expected=code))
        ledgers = {stage: self.checked_ledger(stage) for stage in self.stages}
        replacements = {stage: value[2] for stage, value in ledgers.items()}
        for result in observations:
            self.compare(result, replacements)
        self.assert_lifecycle(ledgers)
        verified = self.run_three(["verify-chain"])
        for result in verified.values():
            chain = json.loads(result.stdout)["result"]
            self.assertTrue(chain["chain_ok"] and chain["spec_ok"])
        self.compare(verified, replacements)

    def test_write_ledger_and_references_with_narrow_normalization(self):
        commands = [
            ["init", "--project-id", "demo-project"],
            ["block", "build", "--actor", "worker", "--reason", "blocked fixture",
             "--required-action", "repair fixture", "--evidence", "README.md"],
            ["resume", "build", "--actor", "planner", "--reason", "resolved fixture"],
        ]
        results = [self.run_three(command) for command in commands]
        results.append(self.run_three(["start", "build", "--actor", "worker-a", "--model", "glm"]))
        results.append(self.run_three(["fail", "build", "--actor", "worker-a", "--reason", "synthetic failure",
                                       "--evidence", "README.md"]))
        results.append(self.run_three(["resume", "build", "--actor", "planner", "--reason", "retry fixture"]))
        results.append(self.run_three(["start", "build", "--actor", "worker-a", "--model", "glm"]))
        results.append(self.prepare_amendment())
        results.append(self.run_three([
            "amend", "build", "--actor", "planner", "--owner-quote", "continue fixture",
            "--reason", "synthetic criterion change",
        ]))
        self.prepare_submission()
        results.append(self.run_three([
            "submit", "build", "--actor", "worker-a", "--summary", "fixture complete",
            "--elapsed-seconds", str(SUBMIT_SECONDS),
        ]))
        self.prepare_review()
        results.append(self.run_three([
            "review", "build", "--decision", "accept", "--reviewer", "reviewer-b",
            "--route-class", "balanced", "--model", "kimi",
            "--report", "4.eval/reports/build-review.md", "--reason", "fixture reviewed",
            "--elapsed-seconds", str(REVIEW_SECONDS),
        ]))
        ledgers = {stage: self.checked_ledger(stage) for stage in self.stages}
        replacements = {stage: value[2] for stage, value in ledgers.items()}
        for result in results:
            self.compare(result, replacements)
        normalized = {}
        for stage, (events, head, mapping) in ledgers.items():
            returned = [json.loads(item[stage].stdout)["result"] for item in results]
            self.assertEqual(returned[0]["event_id"], events[0]["event_id"])
            self.assertEqual(returned[0]["graph_validation_event_id"], events[1]["event_id"])
            self.assertEqual(returned[1]["event_id"], events[2]["event_id"])
            self.assertEqual(returned[2]["event_id"], events[3]["event_id"])
            self.assertEqual(returned[3]["event_id"], events[4]["event_id"])
            self.assertEqual(returned[4]["event_id"], events[5]["event_id"])
            self.assertEqual(returned[5]["event_id"], events[6]["event_id"])
            self.assertEqual(returned[6]["event_id"], events[7]["event_id"])
            self.assertEqual(returned[7]["graph_validation_event_id"], events[8]["event_id"])
            self.assertEqual(returned[8]["event_id"], events[9]["event_id"])
            self.assertEqual(returned[9]["event_id"], events[10]["event_id"])
            self.assertEqual(returned[9]["manifest"], events[10]["metadata"]["manifest_path"])
            self.assertEqual(returned[10]["event_id"], events[11]["event_id"])
            self.assertEqual(returned[10]["review"], events[11]["metadata"]["review_path"])
            self.assertTrue(events[2]["evidence_refs"])
            for relative in events[2]["evidence_refs"]:
                path = (self.stages[stage]["project"] / relative).resolve()
                self.assertTrue(path.is_relative_to(self.stages[stage]["project"].resolve()))
                self.assertTrue(path.is_file())
            normalized[stage] = self.normalized(
                stage, json.dumps([self.comparable_events(stage, events), head], sort_keys=True), mapping)
        self.assert_lifecycle(ledgers)
        self.assertEqual(normalized["original"], normalized["new"])
        self.assertEqual(normalized["original"], normalized["shim"])
        verified = self.run_three(["verify-chain"])
        for result in verified.values():
            chain = json.loads(result.stdout)["result"]
            self.assertTrue(chain["chain_ok"] and chain["spec_ok"])
        self.compare(verified, replacements)

    def test_existing_hook_skill_and_cwd_invocations(self):
        # Exact Phase 5 shapes from start-new-project, run before initialization.
        skill_commands = (
            ["--project", ".", "init", "--project-id", "demo-project", "--title", "Synthetic Project"],
            ["--project", ".", "validate"],
            ["--project", ".", "status"],
        )
        original_graphs = {stage: (data["project"] / "work-graph.yaml").read_bytes()
                           for stage, data in self.stages.items()}
        skill_results = []
        for arguments in skill_commands:
            observations = {}
            for stage, data in self.stages.items():
                observations[stage] = self.invoke(stage, arguments, cwd=data["project"],
                                                  explicit_project=False, relative_entry=True)
                self.assertEqual(observations[stage].returncode, 0, observations[stage].stderr)
            skill_results.append(observations)
        ledgers = {stage: self.checked_ledger(stage) for stage in self.stages}
        replacements = {stage: value[2] for stage, value in ledgers.items()}
        for stage, data in self.stages.items():
            self.assertEqual((data["project"] / "work-graph.yaml").read_bytes(), original_graphs[stage])
            self.assertEqual(ledgers[stage][0][0]["reason"], "Synthetic Project")
            self.assertTrue((data["project"] / "PROJECT-STATUS.md").is_file())
        for observations in skill_results:
            self.compare(observations, replacements)
        # The read-client shape uses --format json and an absolute project path.
        for arguments in (["--format", "json", "read-project"], ["next"]):
            observations = {}
            for stage, data in self.stages.items():
                observations[stage] = self.invoke(stage, arguments, cwd=data["project"] / "4.eval",
                                                  explicit_project=False, relative_entry=True)
                self.assertEqual(observations[stage].returncode, 0, observations[stage].stderr)
            self.compare(observations, replacements)
        # An absolute override is honored even when launched outside the
        # project directory; the other two implementations ignore it.
        observations = {}
        for stage, data in self.stages.items():
            env = {**self.env, "ANPAI_HOME": str(data["checkout"])}
            observations[stage] = self.invoke(stage, ["--format", "json", "read-project"],
                                              cwd=data["workspace"], env=env)
            self.assertEqual(observations[stage].returncode, 0, observations[stage].stderr)
        self.compare(observations, replacements)

    def fallback_probe(self):
        entry = self.stages["shim"]["entry"]
        probe = entry.with_name("projectctl-original.py")
        counter = self.root / "fallback-execution-count"
        counter.unlink(missing_ok=True)
        probe.write_text(
            "from pathlib import Path\nimport sys\n"
            f"counter = Path({str(counter)!r})\n"
            "counter.write_text(str(int(counter.read_text()) + 1 if counter.exists() else 1))\n"
            "print('projectctl compatibility error: Anpai controller unavailable', file=sys.stderr)\n"
            "raise SystemExit(127)\n", encoding="utf-8")
        return probe, counter

    def assert_missing_target(self, result, counter):
        self.assertEqual(result.returncode, 127)
        self.assertEqual(result.stdout, "")
        self.assertIn("projectctl compatibility error: Anpai controller unavailable", result.stderr)
        self.assertNotIn("Traceback", result.stderr)
        self.assertEqual(int(counter.read_text()) if counter.exists() else 0, 0,
                         "fallback execution count")

    def test_bad_override_or_missing_target_no_fallback(self):
        data = self.stages["shim"]
        project = data["project"]
        data["project"] = Path("/outside-synthetic-project")
        try:
            with self.assertRaises(AssertionError):
                self.invoke("shim", ["start", "build"])
        finally:
            data["project"] = project
        default_target = data["checkout"] / "project-control/projectctl.py"
        probe, counter = self.fallback_probe()
        default_target.write_text(probe.read_text())
        empty_checkout = self.root / "empty-checkout"
        empty_checkout.mkdir(exist_ok=True)
        for value in ("", ".", "relative/checkout", str(self.root / "absent"), str(empty_checkout)):
            with self.subTest(override=value):
                env = {**self.env, "ANPAI_HOME": value}
                result = self.invoke("shim", ["--help"], explicit_project=False, env=env)
                self.assertEqual(result.returncode, 127)
                self.assertEqual(result.stdout, "")
                self.assertIn("projectctl compatibility error:", result.stderr)
                self.assertNotIn("Traceback", result.stderr)
                self.assertEqual(int(counter.read_text()) if counter.exists() else 0, 0)
        default_target.unlink()
        self.assertTrue(probe.is_file())
        result = self.invoke("shim", ["--help"], explicit_project=False)
        self.assert_missing_target(result, counter)

    def test_final_project_argument_is_checked_before_execution(self):
        for arguments, explicit in (
            (["--project", "/outside-synthetic-project", "start", "build"], True),
            (["--proj=/outside-synthetic-project", "start", "build"], True),
            (["--project=.", "start", "build"], True),
            (["--project", "/outside-synthetic-project", "start", "build"], False),
        ):
            with self.subTest(arguments=arguments, explicit=explicit):
                with mock.patch.object(subprocess, "run") as run:
                    with self.assertRaises(AssertionError):
                        self.invoke("shim", arguments, explicit_project=explicit)
                    run.assert_not_called()

    def assert_declared_elapsed_mismatch_is_detected(self, command):
        invoke = self.invoke
        changed = []

        def mismatched(stage, arguments, **kwargs):
            args = list(arguments)
            if stage in ("new", "shim") and command in args:
                seconds = "30" if stage == "new" else "31"
                if "--elapsed-seconds" in args:
                    args[args.index("--elapsed-seconds") + 1] = seconds
                else:
                    args += ["--elapsed-seconds", seconds]
                changed.append(stage)
            return invoke(stage, args, **kwargs)

        with mock.patch.object(self, "invoke", side_effect=mismatched):
            with self.assertRaises(AssertionError):
                self.test_write_ledger_and_references_with_narrow_normalization()
        self.assertEqual(changed, ["new", "shim"])

    def test_different_review_elapsed_is_detected(self):
        self.assert_declared_elapsed_mismatch_is_detected("review")

    def test_different_submission_elapsed_is_detected(self):
        self.assert_declared_elapsed_mismatch_is_detected("submit")

    def test_skill_command_regressions_are_detected(self):
        invoke = self.invoke
        for command in ("init", "validate", "status"):
            with self.subTest(command=command):
                changed = []

                def corrupted(stage, arguments, **kwargs):
                    result = invoke(stage, arguments, **kwargs)
                    if stage == "shim" and list(arguments[:3]) == ["--project", ".", command]:
                        changed.append(command)
                        return subprocess.CompletedProcess(result.args, result.returncode,
                                                           result.stdout + "regression\n", result.stderr)
                    return result

                with mock.patch.object(self, "invoke", side_effect=corrupted):
                    with self.assertRaises(AssertionError):
                        self.test_existing_hook_skill_and_cwd_invocations()
                self.assertEqual(changed, [command])

    def test_missing_target_faults_are_detected(self):
        invoke = self.invoke
        target = self.stages["shim"]["checkout"] / "project-control/projectctl.py"
        for fault in ("fallback", "stdout", "stderr"):
            with self.subTest(fault=fault):
                probe, counter = self.fallback_probe()
                changed = []

                def faulty(stage, arguments, **kwargs):
                    if (stage == "shim" and list(arguments) == ["--help"]
                            and kwargs.get("env") is None and not target.exists()):
                        changed.append(fault)
                        if fault == "fallback":
                            return subprocess.run([sys.executable, "-B", str(probe)], cwd=self.root,
                                                  env=self.env, capture_output=True, text=True, timeout=30)
                        result = invoke(stage, arguments, **kwargs)
                        return subprocess.CompletedProcess(
                            result.args, result.returncode,
                            "unexpected output\n" if fault == "stdout" else result.stdout,
                            "" if fault == "stderr" else result.stderr)
                    return invoke(stage, arguments, **kwargs)

                with mock.patch.object(self, "invoke", side_effect=faulty):
                    with self.assertRaises(AssertionError):
                        self.test_bad_override_or_missing_target_no_fallback()
                self.assertEqual(changed, [fault])
                if fault == "fallback":
                    self.assertEqual(counter.read_text(), "1")


if __name__ == "__main__":
    unittest.main()
