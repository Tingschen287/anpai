"""Hermetic tests for the read-only dispatch policy plugin (plugins/dispatch/).

Uses only temporary directories, synthetic policy JSON, local git commits and the
plugin's own Python subprocess. Never touches production paths, databases, network
or GUI applications.
"""
from __future__ import annotations

import ast
import copy
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import unittest

from jsonschema import Draft202012Validator, FormatChecker

ROOT = Path(__file__).resolve().parents[2]
PLUGIN_DIR = ROOT / "plugins" / "dispatch"
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from plugins.dispatch import policy_adapter as pa  # noqa: E402

RESULT_KEYS = {
    "request_id", "policy_version", "decision", "pause_reason", "ranked",
    "unregistered_models", "cooldowns", "rework_notice", "warnings",
}

# Exact U2 DispatchAdviseResult shape from brief-36-u2, used when this worktree is
# tested standalone before the U2 contracts branch is merged.
FALLBACK_RESULT_SCHEMA = {
    "type": "object",
    "properties": {
        "request_id": {"type": "string", "minLength": 1, "maxLength": 128},
        "policy_version": {"type": "string", "minLength": 1, "maxLength": 128},
        "decision": {"enum": ["allow", "pause"]},
        "pause_reason": {"type": ["string", "null"], "maxLength": 256},
        "ranked": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "bot_id": {"type": "string", "minLength": 1, "maxLength": 128},
                    "model": {"type": "string", "minLength": 1, "maxLength": 128},
                    "effort": {"type": "string", "minLength": 1, "maxLength": 128},
                    "recommended_host": {"enum": ["mac", "laptop"]},
                    "route_reason": {"type": "string"},
                    "reason": {"type": "string"},
                },
                "required": ["bot_id", "model", "effort", "recommended_host", "route_reason", "reason"],
                "additionalProperties": False,
            },
            "maxItems": 128,
        },
        "unregistered_models": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "model": {"type": "string", "minLength": 1, "maxLength": 128},
                    "executor_name": {"type": "string", "minLength": 1, "maxLength": 128},
                    "role": {"type": "string", "minLength": 1, "maxLength": 64},
                    "reason": {"type": "string"},
                },
                "required": ["model", "executor_name", "role", "reason"],
                "additionalProperties": False,
            },
            "maxItems": 128,
        },
        "cooldowns": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "executor_name": {"type": "string", "minLength": 1, "maxLength": 128},
                    "until_utc": {
                        "type": "string", "format": "date-time",
                        "pattern": r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z$",
                    },
                    "reason": {"type": "string"},
                },
                "required": ["executor_name", "until_utc", "reason"],
                "additionalProperties": False,
            },
            "maxItems": 128,
        },
        "rework_notice": {"type": ["string", "null"], "maxLength": 512},
        "warnings": {"type": "array", "items": {"type": "string"}, "maxItems": 64},
    },
    "required": [
        "request_id", "policy_version", "decision", "pause_reason", "ranked",
        "unregistered_models", "cooldowns", "rework_notice", "warnings",
    ],
    "additionalProperties": False,
}


def result_schema() -> dict:
    rpc = json.loads((ROOT / "contracts" / "plugin-rpc.schema.json").read_text(encoding="utf-8"))
    return (rpc.get("$defs") or {}).get("DispatchAdviseResult") or FALLBACK_RESULT_SCHEMA


def base_routing() -> dict:
    return {
        "roles": {
            "code": {
                "strategy": "rotate",
                "primary": ["exec-a", "exec-b", "exec-c"],
                "overflow": ["exec-over"],
            },
            "review": {
                "strategy": "fallback",
                "primary": ["exec-gpt-review", "exec-claude-review"],
                "overflow": ["exec-gemini-review"],
                "author_rule_only": ["exec-neon"],
                "last_resort": ["exec-last"],
            },
            "ops": {
                "strategy": "fallback",
                "primary": ["exec-g1", "exec-g2"],
                "overflow": [],
            },
        },
        "review_author_rules": {
            "role:design": "exec-gemini-review",
            "vendor:gpt": "exec-claude-review",
        },
        "executor_aliases": {"old-exec-a": "exec-a"},
        "executors": {
            "exec-a": {"model": "deepseek-a", "effort": "high", "vendor": "deepseek"},
            "exec-b": {"model": "kimi-b", "effort": "high", "vendor": "kimi"},
            "exec-c": {"model": "grok-c", "vendor": "grok"},
            "exec-over": {"model": "glm-over", "effort": "medium", "vendor": "glm"},
            "exec-gpt-review": {"model": "gpt-6-review", "effort": "high"},
            "exec-claude-review": {"model": "claude-sonnet-review", "effort": "high"},
            "exec-gemini-review": {"model": "gemini-review", "effort": "medium"},
            "exec-neon": {"model": "gemini-neon-review", "vendor": "gemini"},
            "exec-last": {"model": "gemini-flash-last", "vendor": "gemini"},
            "exec-opus": {"model": "claude-opus-review", "effort": "high"},
            "exec-mac-only": {"model": "local-only-model", "effort": "high", "macos_only": True},
            "exec-g1": {"model": "glm-g1", "effort": "high", "vendor": "glm", "cooldown_group": "grp-glm"},
            "exec-g2": {"model": "glm-g2", "effort": "high", "vendor": "glm", "cooldown_group": "grp-glm"},
            "exec-role-limited": {"model": "role-limited-m", "effort": "high", "roles_only": ["ops"]},
        },
    }


def base_candidates() -> list[dict]:
    def c(bot_id, model, effort="high", cli="opencode", role_type="worker"):
        return {"bot_id": bot_id, "cli": cli, "model": model, "effort": effort, "role_type": role_type}

    return [
        c("bot-a", "deepseek-a"),
        c("bot-b", "kimi-b"),
        c("bot-c", "grok-c"),
        c("bot-over", "glm-over", "medium"),
        c("bot-gpt-r", "gpt-6-review", cli="codex", role_type="reviewer"),
        c("bot-claude-r", "claude-sonnet-review", cli="claude", role_type="reviewer"),
        c("bot-gemini-r", "gemini-review", "medium", cli="agy", role_type="reviewer"),
        c("bot-neon", "gemini-neon-review", cli="agy", role_type="reviewer"),
        c("bot-last", "gemini-flash-last", "medium", cli="agy", role_type="reviewer"),
        c("bot-opus", "claude-opus-review", cli="claude", role_type="reviewer"),
        c("bot-mac-only", "local-only-model"),
        c("bot-g1", "glm-g1"),
        c("bot-g2", "glm-g2"),
    ]


def healthy_metrics() -> dict:
    return {
        "metrics_available": True,
        "mac": {"cpu_pct": 30, "mem_pct": 40, "samples": 6, "age_s": 5,
                "net_ok": True, "slots_used": 0, "slots_max": 3},
        "laptop": {"cpu_pct": 25, "mem_pct": 35, "samples": 6, "age_s": 5,
                   "net_ok": True, "slots_used": 1, "slots_max": 3},
    }


def make_params(**overrides) -> dict:
    params = {
        "request_id": "req-1",
        "role": "code",
        "project_key": None,
        "at_utc": "2026-12-23T04:00:00Z",
        "mode": "normal",
        "candidates": base_candidates(),
        "attempted": [],
        "review_author": None,
        "pinned_executor": None,
        "host_metrics": healthy_metrics(),
    }
    params.update(overrides)
    return params


def rule(rule_id, roles=("code",), since="2020-01-01", until=None, **fields) -> dict:
    out = {
        "id": rule_id, "roles": list(roles), "since": since, "until": until,
        "owner_quote": "synthetic test rule", "hard": False,
        "prefer": [], "demote": [], "disable": [], "add": [],
    }
    out.update(fields)
    return out


def write_json(path: Path, value) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def write_policy_dir(directory: Path, routing=None, owner=None, project=None, config=None,
                     omit_optional: bool = False) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    write_json(directory / "routing.json", base_routing() if routing is None else routing)
    write_json(directory / "owner-rules.json", {"rules": []} if owner is None else owner)
    if not omit_optional or project is not None:
        write_json(directory / "project-rules.json", {"projects": {}} if project is None else project)
    elif (directory / "project-rules.json").exists():
        (directory / "project-rules.json").unlink()
    if not omit_optional or config is not None:
        write_json(directory / "dispatch-config.json", {} if config is None else config)
    elif (directory / "dispatch-config.json").exists():
        (directory / "dispatch-config.json").unlink()


def git(repo: Path, *args: str) -> str:
    env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, timeout=15, check=False,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr}")
    return proc.stdout.strip()


def commit_policy(repo: Path, subdir: str = "skills/dispatch", message: str = "update policy") -> str:
    git(repo, "add", "-A", "--", subdir)
    git(repo, "-c", "user.name=Policy Test", "-c", "user.email=policy-test@example.invalid",
        "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", message)
    return git(repo, "rev-parse", "HEAD")


class PluginTestCase(unittest.TestCase):
    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory(prefix="dispatch-u3-test-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name)
        self._schema_validator = Draft202012Validator(result_schema(), format_checker=FormatChecker())

    def tmp_subdir(self, name: str) -> Path:
        p = self.root / name
        p.mkdir(parents=True, exist_ok=True)
        return p

    def snapshot_adapter(self, routing=None, owner=None, project=None, config=None,
                         omit_optional=False) -> pa.PolicyAdapter:
        d = self.tmp_subdir("snap-" + str(len(list(self.root.iterdir()))))
        write_policy_dir(d, routing, owner, project, config, omit_optional=omit_optional)
        return pa.PolicyAdapter(snapshot_dir=str(d))

    def assert_valid_result(self, result: dict, params: dict | None = None) -> None:
        self.assertEqual(set(result), RESULT_KEYS)
        self._schema_validator.validate(result)
        # Pure JSON, no non-finite floats or custom objects.
        json.loads(json.dumps(result, allow_nan=False, ensure_ascii=False))
        if params is not None:
            self.assertEqual(result["request_id"], params["request_id"])
            allowed = {c["bot_id"] for c in params["candidates"]}
            bot_ids = [r["bot_id"] for r in result["ranked"]]
            self.assertEqual(len(bot_ids), len(set(bot_ids)), "ranked bot_id must not repeat")
            self.assertTrue(set(bot_ids) <= allowed, "ranked bot_id must come from candidates")

    def make_git_repo(self, subdir: str = "skills/dispatch", routing=None, owner=None,
                      project=None, config=None) -> tuple[Path, str]:
        repo = self.root / ("repo-" + str(len(list(self.root.iterdir()))))
        repo.mkdir()
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", LC_ALL="C")
        proc = subprocess.run(["git", "init", "-q", "-b", "main", str(repo)],
                              env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True, timeout=15, check=False)
        if proc.returncode != 0:
            raise AssertionError(proc.stderr)
        write_policy_dir(repo / subdir, routing, owner, project, config)
        git(repo, "add", "-A", "--", subdir)
        git(repo, "-c", "user.name=Policy Test", "-c", "user.email=policy-test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "initial policy")
        sha = git(repo, "rev-parse", "refs/heads/main")
        return repo, sha

    def update_git_policy(self, repo: Path, subdir: str = "skills/dispatch", routing=None,
                          owner=None, project=None, config=None, message: str = "update policy",
                          omit_optional: bool = False) -> str:
        write_policy_dir(repo / subdir, routing, owner, project, config, omit_optional=omit_optional)
        git(repo, "add", "-A", "--", subdir)
        git(repo, "-c", "user.name=Policy Test", "-c", "user.email=policy-test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "--allow-empty", "-m", message)
        return git(repo, "rev-parse", "HEAD")


class ManifestAndBoundaryTests(PluginTestCase):
    def test_manifest_matches_contract_schema_and_exact_values(self):
        manifest = json.loads((PLUGIN_DIR / "manifest.json").read_text(encoding="utf-8"))
        schema = json.loads((ROOT / "contracts" / "plugin-manifest.schema.json").read_text(encoding="utf-8"))
        Draft202012Validator.check_schema(schema)
        Draft202012Validator(schema).validate(manifest)
        self.assertEqual(manifest, {
            "id": "dispatch",
            "name": "Dispatch Policy",
            "version": "0.1.0",
            "run": ["python3", "-B", "plugin.py"],
            "activation": ["startup"],
            "events": [],
            "panels": [],
            "actions": [],
            "permissions": ["dispatch.advise"],
            "subscriptions": [],
        })

    def test_plugin_python_files_never_import_core_or_database_or_network(self):
        forbidden_roots = {"core", "sqlite3", "_sqlite3", "socket", "urllib", "requests", "http"}
        py_files = sorted(PLUGIN_DIR.glob("*.py"))
        self.assertTrue(py_files)
        for path in py_files:
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                names = []
                if isinstance(node, ast.Import):
                    names = [a.name for a in node.names]
                elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                    names = [node.module]
                for name in names:
                    root = name.split(".", 1)[0]
                    self.assertNotIn(root, forbidden_roots, f"{path.name} imports forbidden {name}")
                    self.assertFalse(name.startswith("core."), f"{path.name} imports {name}")


class RuleAndSelectionTests(PluginTestCase):
    def test_base_primary_overflow_and_strategies(self):
        adapter = self.snapshot_adapter()
        params = make_params()
        result = adapter.advise(params)
        self.assert_valid_result(result, params)
        self.assertEqual(result["decision"], "allow")
        self.assertIsNone(result["pause_reason"])
        self.assertEqual([r["bot_id"] for r in result["ranked"]],
                         ["bot-a", "bot-b", "bot-c", "bot-over"])
        # fallback strategy for review keeps listed primary then overflow (non-held).
        review = adapter.advise(make_params(role="review", mode="normal"))
        self.assert_valid_result(review)
        self.assertEqual([r["bot_id"] for r in review["ranked"]][:3],
                         ["bot-gpt-r", "bot-claude-r", "bot-gemini-r"])
        # exec-neon is author_rule_only; exec-last is appended by last_resort.
        self.assertIn("bot-last", [r["bot_id"] for r in review["ranked"]])

    def test_rule_fields_semantics_clean_fixture(self):
        owner = {"rules": [
            rule("r1-primary-overflow", primary=["exec-b", "exec-a"], overflow=["exec-over"]),
            rule("r2-add", add=["exec-c", "exec-over"]),  # exec-over moves from overflow to primary end
            rule("r3-prefer-demote-disable", prefer=["exec-c", "exec-a"], demote=["exec-b"],
                 disable=["exec-over"]),
        ]}
        adapter = self.snapshot_adapter(owner=owner)
        result = adapter.advise(make_params())
        self.assert_valid_result(result)
        bots = [r["bot_id"] for r in result["ranked"]]
        # After r1: primary [b, a], overflow [over].
        # After r2 add: primary [b, a, c], overflow [] (over moved in; appended once).
        # After r3: disable over (removes over), prefer [c, a] -> [c, a, b], demote [b] -> [c, a, b].
        self.assertEqual(bots, ["bot-c", "bot-a", "bot-b"])
        self.assertEqual(result["unregistered_models"], [])

    def test_prefer_adds_executor_defined_outside_roster(self):
        owner = {"rules": [rule("pull-extra", prefer=["exec-mac-only"])]}
        adapter = self.snapshot_adapter(owner=owner)
        result = adapter.advise(make_params())
        bots = [r["bot_id"] for r in result["ranked"]]
        self.assertEqual(bots[0], "bot-mac-only")
        self.assertEqual(result["ranked"][0]["route_reason"], "macos_only")

    def test_iso_and_date_windows_exact_boundaries(self):
        owner = {"rules": [
            rule("date-window", since="2026-12-20", until="2026-12-20", prefer=["exec-b"]),
            rule("iso-window", roles=("ops",), since="2026-12-20T08:00:00+08:00",
                 until="2026-12-20T17:00:00+08:00", prefer=["exec-b"]),
        ]}
        # Use separate roles/fixtures cleanly: date rule on code preferring exec-b; ISO rule on code in another adapter.
        owner = {"rules": [rule("date-window", since="2026-12-20", until="2026-12-20", prefer=["exec-b"])]}
        adapter = self.snapshot_adapter(owner=owner)
        for at_utc, expected_top in (
            ("2026-12-19T23:59:59Z", "bot-a"),
            ("2026-12-20T00:00:00Z", "bot-b"),
            ("2026-12-20T23:59:59Z", "bot-b"),
            ("2026-12-21T00:00:00Z", "bot-a"),
        ):
            r = adapter.advise(make_params(at_utc=at_utc))
            self.assertEqual(r["ranked"][0]["bot_id"], expected_top, at_utc)

        # 08:00+08:00 == 00:00Z; 17:00+08:00 == 09:00Z. Left-closed [since, until).
        iso_owner = {"rules": [rule("iso-window", since="2026-12-20T08:00:00+08:00",
                                    until="2026-12-20T17:00:00+08:00", prefer=["exec-b"])]}
        iso_adapter = self.snapshot_adapter(owner=iso_owner)
        for at_utc, expected_top in (
            ("2026-12-19T23:59:59Z", "bot-a"),
            ("2026-12-20T00:00:00Z", "bot-b"),
            ("2026-12-20T08:59:59Z", "bot-b"),
            ("2026-12-20T09:00:00Z", "bot-a"),
            ("2026-12-20T17:00:00Z", "bot-a"),
        ):
            r = iso_adapter.advise(make_params(at_utc=at_utc))
            self.assertEqual(r["ranked"][0]["bot_id"], expected_top, at_utc)

    def test_invalid_dates_timezones_and_refs_fail_self_check(self):
        bad_rules = [
            [rule("naive", since="2026-12-20T08:00:00", prefer=["exec-b"])],
            [rule("bad-offset", since="2026-12-20T08:00:00+07:60", prefer=["exec-b"])],
            [rule("reversed", since="2026-12-21", until="2026-12-20", prefer=["exec-b"])],
            [rule("unknown-role", roles=("no-such-role",), prefer=["exec-b"])],
            [rule("unknown-exec", prefer=["no-such-exec"])],
        ]
        bad_rules = [
            [rule("naive", since="2026-12-20T08:00:00", prefer=["exec-b"])],
            [rule("bad-offset", since="2026-12-20T08:00:00+07:60", prefer=["exec-b"])],
            [rule("reversed", since="2026-12-21", until="2026-12-20", prefer=["exec-b"])],
            [rule("unknown-role", roles=("no-such-role",), prefer=["exec-b"])],
            [rule("unknown-exec", prefer=["no-such-exec"])],
            [rule("conflict", add=["exec-b"], disable=["exec-b"])],
            [rule("bad-hard", prefer=["exec-b"], hard="yes")],
        ]
        for bad in bad_rules:
            with self.subTest(rule=bad[0]["id"]):
                problems = pa.self_check(base_routing(), {"rules": bad}, {"projects": {}}, {})
                self.assertTrue(problems, f"expected self-check failure for {bad[0]['id']}")
                # And through a fresh adapter: initial load enters alert pause.
                adapter = self.snapshot_adapter(owner={"rules": bad})
                r = adapter.advise(make_params())
                self.assert_valid_result(r)
                self.assertEqual(r["decision"], "pause")
                self.assertEqual(r["ranked"], [])
                self.assertTrue(r["warnings"])
                self.assertTrue(r["policy_version"])

    def test_project_rules_order_and_global_ban_non_bypass(self):
        owner = {"rules": [
            rule("global-disable-b", disable=["exec-b"]),  # ordinary disable, still a global ban for projects
            rule("hard-disable-over", hard=True, disable=["exec-over"]),
        ]}
        project = {"projects": {"proj-a": {
            "name_zh": "测试项目",
            "rules": [rule("p-rule", primary=["exec-b", "exec-a"],
                           prefer=["exec-over", "exec-b"], add=["exec-c"], demote=["exec-c"])],
        }}}
        adapter = self.snapshot_adapter(owner=owner, project=project)

        # Matching project_key: project lifts nothing banned; exec-b / exec-over stay banned.
        r = adapter.advise(make_params(project_key="proj-a"))
        self.assert_valid_result(r)
        bots = [x["bot_id"] for x in r["ranked"]]
        self.assertNotIn("bot-b", bots)
        self.assertNotIn("bot-over", bots)
        self.assertEqual(bots, ["bot-a", "bot-c"])
        self.assertTrue(any("项目规则" in w and "忽略" in w for w in r["warnings"]))

        # Non-matching project and None project_key only apply global rules.
        for key in ("other-project", None):
            rg = adapter.advise(make_params(project_key=key))
            bots_g = [x["bot_id"] for x in rg["ranked"]]
            self.assertEqual(bots_g, ["bot-a", "bot-c"])

    def test_hard_global_rule_disable_cannot_be_opened_by_later_global_prefer(self):
        owner = {"rules": [
            rule("hard-ban", hard=True, disable=["exec-b"]),
            rule("ordinary-prefer-later", prefer=["exec-b"]),
        ]}
        adapter = self.snapshot_adapter(owner=owner)
        r = adapter.advise(make_params())
        self.assertNotIn("bot-b", [x["bot_id"] for x in r["ranked"]])

    def test_later_global_rule_can_lift_earlier_ordinary_disable(self):
        owner = {"rules": [
            rule("soft-ban", disable=["exec-b"]),
            rule("later-prefer", prefer=["exec-b"]),
        ]}
        adapter = self.snapshot_adapter(owner=owner)
        r = adapter.advise(make_params())
        self.assertEqual(r["ranked"][0]["bot_id"], "bot-b")

    def test_opus_model_ban_never_opened_by_rules_or_project_preferences(self):
        routing = base_routing()
        routing["roles"]["code"]["primary"] = ["exec-opus", "exec-a"]
        routing["roles"]["code"]["overflow"] = []
        owner = {"rules": [rule("prefer-opus-ordinary", primary=["exec-opus", "exec-a"],
                                prefer=["exec-opus"], add=["exec-opus"])]}
        project = {"projects": {"p": {"rules": [
            rule("project-opus", primary=["exec-opus", "exec-a"], prefer=["exec-opus"],
                 add=["exec-opus"]),
        ]}}}
        adapter = self.snapshot_adapter(routing=routing, owner=owner, project=project)
        for key in (None, "p"):
            r = adapter.advise(make_params(project_key=key))
            self.assert_valid_result(r)
            self.assertEqual([x["bot_id"] for x in r["ranked"]], ["bot-a"])
            self.assertNotIn("claude-opus-review", [u["model"] for u in r["unregistered_models"]])

    def test_project_prefer_cannot_override_roles_only(self):
        owner = {"rules": [rule("try-limited", roles=("code", "ops"), prefer=["exec-role-limited"])]}
        adapter = self.snapshot_adapter(owner=owner)
        r = adapter.advise(make_params(role="code"))
        self.assertNotIn("bot-role-limited", [x["bot_id"] for x in r["ranked"]])
        self.assertNotIn("role-limited-m", [u["model"] for u in r["unregistered_models"]])
        # Allowed on its own declared role and mapped when a matching bot is registered.
        candidates = base_candidates() + [
            {"bot_id": "bot-role-limited", "cli": "x", "model": "role-limited-m",
             "effort": "high", "role_type": "worker"},
        ]
        r_ops = adapter.advise(make_params(role="ops", candidates=candidates))
        self.assertEqual(r_ops["ranked"][0]["bot_id"], "bot-role-limited")

    def test_author_rule_only_and_last_resort_filters(self):
        adapter = self.snapshot_adapter()
        r = adapter.advise(make_params(role="review", mode="normal"))
        bots = [x["bot_id"] for x in r["ranked"]]
        self.assertNotIn("bot-neon", bots, "author_rule_only 未被邀请时不得自动进入候选")
        self.assertEqual(bots[-1], "bot-last", "非邀请的 last_resort 排在最后兜底")

        # Disabled last_resort is not appended.
        adapter2 = self.snapshot_adapter(owner={"rules": [rule("no-last", roles=("review",), disable=["exec-last"])]})
        r2 = adapter2.advise(make_params(role="review", mode="normal"))
        self.assertNotIn("bot-last", [x["bot_id"] for x in r2["ranked"]])

    def test_adapter_and_snapshot_self_check_helpers(self):
        adapter = self.snapshot_adapter()
        self.assertEqual(adapter.self_check(), [])
        snap = adapter.current_snapshot()
        self.assertIsNotNone(snap)
        self.assertEqual(pa.self_check(snap), [])
        self.assertEqual(pa.self_check({"routing": snap.routing, "owner_rules": snap.owner_rules}), [])
        # route_host also accepts pinned_executor mapping directly.
        d = pa.route_host(healthy_metrics(), pinned_executor={"bot_id": "bot-a", "host": "mac"})
        self.assertEqual((d.decision, d.recommended_host, d.route_reason), ("allow", "mac", "resume_pinned"))

    def test_unknown_weight_fields_ignored_unknown_hard_fields_rejected(self):
        r = base_routing()
        r["roles"]["code"]["weight_v2"] = {"nested": [1, 2, 3]}
        o = {"rules": [dict(rule("weighted", prefer=["exec-b"]), weight_v2=99, custom_sort_note="ok")]}
        adapter = self.snapshot_adapter(routing=r, owner=o)
        out = adapter.advise(make_params())
        self.assertEqual(out["ranked"][0]["bot_id"], "bot-b")
        self.assertEqual(out["warnings"], [])

        for key in ("forbid_vendor", "deny_model", "block_role", "require_approval_all", "hard_vendor"):
            bad = {"rules": [dict(rule("bad", prefer=["exec-b"]), **{key: True})]}
            self.assertTrue(pa.self_check(base_routing(), bad, {"projects": {}}, {}), key)

    def test_executor_aliases_in_rules(self):
        owner = {"rules": [rule("alias-prefer", prefer=["old-exec-a"])]}
        routing = base_routing()
        routing["roles"]["code"]["primary"] = ["exec-b", "exec-a"]
        adapter = self.snapshot_adapter(routing=routing, owner=owner)
        r = adapter.advise(make_params())
        self.assertEqual(r["ranked"][0]["bot_id"], "bot-a")


class ReviewReworkGapTests(PluginTestCase):
    def test_review_author_rule_table_order_and_cross_vendor(self):
        adapter = self.snapshot_adapter()
        # Author role design matches role:design (listed before vendor:gpt in table).
        r = adapter.advise(make_params(
            role="review", mode="review",
            review_author={"role": "design", "model": "gpt-6-review", "vendor": "gpt"},
        ))
        self.assert_valid_result(r)
        self.assertEqual(r["ranked"][0]["bot_id"], "bot-gemini-r")

        # Author role code misses role:design and hits vendor:gpt -> exec-claude-review.
        r2 = adapter.advise(make_params(
            role="review", mode="review",
            review_author={"role": "code", "model": "gpt-6-review", "vendor": "gpt"},
        ))
        self.assertEqual(r2["ranked"][0]["bot_id"], "bot-claude-r")
        self.assertFalse(any("退回同厂商" in w for w in r2["warnings"]))

    def test_review_author_rule_only_invited_promoted_front(self):
        routing = base_routing()
        routing["review_author_rules"] = {"role:design": "exec-neon"}
        adapter = self.snapshot_adapter(routing=routing)
        r = adapter.advise(make_params(
            role="review", mode="review",
            review_author={"role": "design", "model": "gpt-6-review", "vendor": "gpt"},
        ))
        self.assertEqual(r["ranked"][0]["bot_id"], "bot-neon")

    def test_review_cross_vendor_preferred_without_rule_match(self):
        adapter = self.snapshot_adapter()
        r = adapter.advise(make_params(
            role="review", mode="review",
            review_author={"role": "lookup", "model": "gpt-9-unknown", "vendor": "gpt"},
        ))
        self.assert_valid_result(r)
        bots = [x["bot_id"] for x in r["ranked"]]
        # Cross-vendor reviewers (claude, gemini, grok...) all precede gpt reviewers.
        self.assertNotEqual(r["ranked"][0]["model"], "gpt-6-review")
        if "bot-gpt-r" in bots:
            cross_positions = [i for i, b in enumerate(bots) if b in ("bot-claude-r", "bot-gemini-r", "bot-neon", "bot-last")]
            self.assertTrue(all(i < bots.index("bot-gpt-r") for i in cross_positions))
        self.assertFalse(any("退回同厂商" in w for w in r["warnings"]))

    def test_review_fallback_same_vendor_warns_with_reason(self):
        adapter = self.snapshot_adapter()
        gpt_only_candidates = [
            {"bot_id": "bot-gpt-r", "cli": "codex", "model": "gpt-6-review",
             "effort": "high", "role_type": "reviewer"},
        ]
        params = make_params(
            role="review", mode="review",
            candidates=gpt_only_candidates,
            review_author={"role": "code", "model": "gpt-6-review", "vendor": "gpt"},
        )
        r = adapter.advise(params)
        self.assert_valid_result(r, params)
        self.assertEqual([x["bot_id"] for x in r["ranked"]], ["bot-gpt-r"])
        joined = "\n".join(r["warnings"])
        self.assertIn("同厂商", joined)
        self.assertIn("同一家", joined)
        self.assertIn("原因", joined)
        # Cross-vendor policy models that were recommended before fallback surface as gaps, not in ranked.
        unreg_models = {u["model"] for u in r["unregistered_models"]}
        self.assertIn("claude-sonnet-review", unreg_models)
        self.assertNotIn("claude-sonnet-review", [x["model"] for x in r["ranked"]])

    def test_rework_two_rounds_notice_only_never_reorders_or_blocks(self):
        adapter = self.snapshot_adapter()
        orders = []
        notices = []
        for rounds in (0, 1, 2, 3, 8):
            r = adapter.advise(make_params(rework_rounds=rounds))
            self.assert_valid_result(r)
            self.assertEqual(r["decision"], "allow")
            self.assertIsNone(r["pause_reason"])
            orders.append([x["bot_id"] for x in r["ranked"]])
            notices.append(r["rework_notice"])
        self.assertTrue(all(o == orders[0] for o in orders), "打回轮次不得改变候选排序")
        self.assertIsNone(notices[0])
        self.assertIsNone(notices[1])
        for notice in notices[2:]:
            self.assertIsInstance(notice, str)
            self.assertIn("观察", notice)
            self.assertIn("仅提示", notice)
            self.assertIn("不改变", notice)

    def test_unregistered_models_gap_exact_shape_and_exclusion_from_ranked(self):
        routing = base_routing()
        routing["roles"]["code"]["primary"] = ["exec-b", "exec-a"]
        routing["roles"]["code"]["overflow"] = []
        adapter = self.snapshot_adapter(routing=routing)
        candidates = [
            {"bot_id": "bot-a", "cli": "opencode", "model": "deepseek-a", "effort": "high", "role_type": "worker"},
        ]
        params = make_params(candidates=candidates)
        r = adapter.advise(params)
        self.assert_valid_result(r, params)
        self.assertEqual(r["decision"], "allow")
        self.assertEqual([x["bot_id"] for x in r["ranked"]], ["bot-a"])
        self.assertEqual(len(r["unregistered_models"]), 1)
        gap = r["unregistered_models"][0]
        self.assertEqual(gap, {
            "model": "kimi-b",
            "executor_name": "exec-b",
            "role": "code",
            "reason": "派工推荐了未登记模型 kimi-b，请先登记对应员工",
        })

    def test_all_models_unregistered_pauses_clearly(self):
        adapter = self.snapshot_adapter()
        params = make_params(candidates=[
            {"bot_id": "bot-other", "cli": "x", "model": "unrelated-model", "effort": "high", "role_type": "worker"},
        ])
        r = adapter.advise(params)
        self.assert_valid_result(r, params)
        self.assertEqual(r["decision"], "pause")
        self.assertEqual(r["ranked"], [])
        self.assertIn("登记", r["pause_reason"])
        self.assertTrue(r["unregistered_models"])
        self.assertTrue(all(u["model"] != "unrelated-model" for u in r["unregistered_models"]))

    def test_effort_exact_then_model_fallback_and_bot_uniqueness(self):
        routing = base_routing()
        routing["roles"]["code"] = {"strategy": "fallback", "primary": ["exec-a"], "overflow": []}
        # Two policy executors share model deepseek-a; only one bot per model-effort slot.
        routing["executors"]["exec-a2"] = {"model": "deepseek-a", "effort": "low"}
        routing["roles"]["code"]["primary"] = ["exec-a", "exec-a2"]
        adapter = self.snapshot_adapter(routing=routing)
        params = make_params(candidates=[
            {"bot_id": "bot-low", "cli": "opencode", "model": "deepseek-a", "effort": "low", "role_type": "worker"},
            {"bot_id": "bot-high", "cli": "opencode", "model": "deepseek-a", "effort": "high", "role_type": "worker"},
        ])
        r = adapter.advise(params)
        self.assert_valid_result(r, params)
        self.assertEqual([x["bot_id"] for x in r["ranked"]], ["bot-high", "bot-low"])
        self.assertEqual(r["unregistered_models"], [])

        # Fallback by model when only effort differs.
        r2 = adapter.advise(make_params(candidates=[
            {"bot_id": "bot-low", "cli": "opencode", "model": "deepseek-a", "effort": "low", "role_type": "worker"},
        ]))
        self.assertEqual([x["bot_id"] for x in r2["ranked"]], ["bot-low"])
        self.assertEqual(r2["unregistered_models"], [])

    def test_attempted_bots_skipped(self):
        adapter = self.snapshot_adapter()
        r = adapter.advise(make_params(attempted=["bot-a", "bot-b"]))
        bots = [x["bot_id"] for x in r["ranked"]]
        self.assertNotIn("bot-a", bots)
        self.assertNotIn("bot-b", bots)
        self.assertEqual(bots[:2], ["bot-c", "bot-over"])

    def test_cooldown_group_expands_for_python_callers_and_schema_valid(self):
        adapter = self.snapshot_adapter()
        future = "2026-12-24T00:00:00Z"  # after default at_utc 2026-12-23T04:00:00Z
        params = make_params(role="ops")
        r = adapter.advise(params, cooldowns={"grp-glm": {"until": future, "reason": "quota"}})
        self.assert_valid_result(r, params)
        # Both group members cool down -> no candidate left -> pause.
        self.assertEqual(r["ranked"], [])
        self.assertEqual(r["decision"], "pause")
        self.assertEqual({c["executor_name"] for c in r["cooldowns"]}, {"exec-g1", "exec-g2"})
        for item in r["cooldowns"]:
            self.assertTrue(item["until_utc"].endswith("Z"))
            self.assertEqual(item["reason"], "quota")
        # RPC default has empty cooldowns list because contract input carries no cooldown ledger.
        rpc_r = adapter.advise(make_params(role="ops"))
        self.assertEqual(rpc_r["cooldowns"], [])
        self.assertEqual([x["bot_id"] for x in rpc_r["ranked"]], ["bot-g1", "bot-g2"])

    def test_all_branch_results_match_schema(self):
        adapter = self.snapshot_adapter()
        cases = [
            make_params(),
            make_params(role="unknown-role"),
            make_params(mode="review", role="review", review_author={"role": "code", "model": "gpt-x", "vendor": "gpt"}),
            make_params(rework_rounds=3),
            make_params(host_metrics=None),
            make_params(pinned_executor={"bot_id": "missing-bot", "host": "mac"}),
        ]
        for p in cases:
            self.assert_valid_result(adapter.advise(p), p)


class HostRouteSevenScenariosTests(PluginTestCase):
    def setUp(self):
        super().setUp()
        self.portable_routing = base_routing()
        self.portable_routing["roles"]["code"] = {
            "strategy": "fallback", "primary": ["exec-portable"], "overflow": [],
        }
        self.portable_routing["executors"]["exec-portable"] = {
            "model": "deepseek-portable", "effort": "high", "vendor": "deepseek",
        }
        self.p_cand = {"bot_id": "bot-p", "cli": "opencode", "model": "deepseek-portable",
                       "effort": "high", "role_type": "worker"}

    def advise_one(self, metrics, routing=None, **extra):
        adapter = self.snapshot_adapter(routing=routing or self.portable_routing)
        merged = {"candidates": [self.p_cand], "host_metrics": metrics}
        merged.update(extra)
        params = make_params(**merged)
        r = adapter.advise(params)
        self.assert_valid_result(r, params)
        return r

    def test_scenario_1_default_laptop(self):
        m = healthy_metrics()
        r = self.advise_one(m)
        self.assertEqual(r["decision"], "allow")
        self.assertEqual(r["ranked"][0]["recommended_host"], "laptop")
        self.assertEqual(r["ranked"][0]["route_reason"], "default_laptop")
        pure = pa.route_host(m)
        self.assertEqual((pure.decision, pure.recommended_host, pure.route_reason),
                         ("allow", "laptop", "default_laptop"))
        # Boundary age_s == 30 is still fresh; slots 2 < 3.
        m["laptop"]["age_s"] = 30
        m["laptop"]["slots_used"] = 2
        self.assertEqual(pa.route_host(m).route_reason, "default_laptop")

    def test_scenario_2_laptop_high(self):
        cases = [("cpu", 85), ("cpu", 92), ("mem", 85), ("slots", 3)]
        for kind, value in cases:
            with self.subTest(kind=kind, value=value):
                m = healthy_metrics()
                if kind == "cpu":
                    m["laptop"]["cpu_pct"] = value
                elif kind == "mem":
                    m["laptop"]["mem_pct"] = value
                else:
                    m["laptop"]["slots_used"] = value
                r = self.advise_one(m)
                self.assertEqual(r["decision"], "allow")
                self.assertEqual(r["ranked"][0]["recommended_host"], "mac")
                self.assertEqual(r["ranked"][0]["route_reason"], "laptop_high")
                self.assertEqual(pa.route_host(m)["route_reason"], "laptop_high")
        m = healthy_metrics()
        m["laptop"]["cpu_pct"] = 84.9
        self.assertEqual(pa.route_host(m).route_reason, "default_laptop")

    def test_scenario_3_laptop_offline(self):
        for mutation in ("net", "age"):
            m = healthy_metrics()
            if mutation == "net":
                m["laptop"]["net_ok"] = False
            else:
                m["laptop"]["age_s"] = 30.5
            r = self.advise_one(m)
            self.assertEqual(r["decision"], "allow")
            self.assertEqual(r["ranked"][0]["recommended_host"], "mac")
            self.assertEqual(r["ranked"][0]["route_reason"], "laptop_offline")

    def test_scenario_4_macos_only(self):
        # Explicit macos_only flag in routing.
        routing = copy.deepcopy(self.portable_routing)
        routing["roles"]["code"]["primary"] = ["exec-mac-only"]
        params = make_params(candidates=[
            {"bot_id": "bot-mac-only", "cli": "x", "model": "local-only-model",
             "effort": "high", "role_type": "worker"},
        ], host_metrics=healthy_metrics())
        adapter = self.snapshot_adapter(routing=routing)
        r = adapter.advise(params)
        self.assert_valid_result(r, params)
        self.assertEqual(r["ranked"][0]["recommended_host"], "mac")
        self.assertEqual(r["ranked"][0]["route_reason"], "macos_only")
        self.assertEqual(pa.route_host(healthy_metrics(), macos_only=True).route_reason, "macos_only")

        # cli: "codex" without vendor or gpt model prefix also identifies GPT vendor.
        cli_gpt = {"model": "custom-reasoner", "cli": "codex", "effort": "high"}
        self.assertEqual(pa._executor_vendor(cli_gpt), "gpt")

        # GPT model without explicit flag is also本机专属 -> Mac macos_only even when laptop idle.
        gpt_routing = copy.deepcopy(self.portable_routing)
        gpt_routing["roles"]["code"]["primary"] = ["exec-gpt-review"]
        gpt_adapter = self.snapshot_adapter(routing=gpt_routing)
        gpt_params = make_params(candidates=[
            {"bot_id": "bot-gpt-r", "cli": "codex", "model": "gpt-6-review", "effort": "high", "role_type": "worker"},
        ], host_metrics=healthy_metrics())
        rg = gpt_adapter.advise(gpt_params)
        self.assertEqual(rg["ranked"][0]["recommended_host"], "mac")
        self.assertEqual(rg["ranked"][0]["route_reason"], "macos_only")

    def test_scenario_5_mac_high_pauses_with_exact_prefix(self):
        for field in ("cpu_pct", "mem_pct"):
            m = healthy_metrics()
            m["laptop"]["cpu_pct"] = 95  # pushes to Mac
            m["mac"][field] = 80  # exact threshold >= 80
            r = self.advise_one(m)
            self.assertEqual(r["decision"], "pause")
            self.assertIsNotNone(r["pause_reason"])
            self.assertTrue(r["pause_reason"].startswith("Mac 负载超线"), r["pause_reason"])
            self.assertLessEqual(len(r["pause_reason"]), 256)
            self.assertEqual(r["ranked"][0]["route_reason"], "mac_high")
            self.assertEqual(r["ranked"][0]["recommended_host"], "mac")
        # Below threshold stays allowed on Mac via laptop_high.
        m2 = healthy_metrics()
        m2["laptop"]["cpu_pct"] = 90
        m2["mac"]["cpu_pct"] = 79.9
        r2 = self.advise_one(m2)
        self.assertEqual(r2["decision"], "allow")
        self.assertEqual(r2["ranked"][0]["route_reason"], "laptop_high")

    def test_scenario_6_resume_pinned_same_machine_and_offline_pause(self):
        # Pin Mac even when laptop is healthy and preferred by default.
        m = healthy_metrics()
        r_mac = self.advise_one(m, pinned_executor={"bot_id": "bot-p", "host": "mac"})
        self.assertEqual(r_mac["decision"], "allow")
        self.assertEqual(r_mac["ranked"][0]["recommended_host"], "mac")
        self.assertEqual(r_mac["ranked"][0]["route_reason"], "resume_pinned")

        # Pin laptop even when laptop is slightly busy (but below thresholds) and Mac idle.
        m["laptop"]["cpu_pct"] = 50
        r_lap = self.advise_one(m, pinned_executor={"bot_id": "bot-p", "host": "laptop"})
        self.assertEqual(r_lap["decision"], "allow")
        self.assertEqual(r_lap["ranked"][0]["recommended_host"], "laptop")
        self.assertEqual(r_lap["ranked"][0]["route_reason"], "resume_pinned")

        # Pin laptop offline: must pause and NEVER drift to Mac.
        for mode in ("offline", "stale"):
            bad = healthy_metrics()
            if mode == "offline":
                bad["laptop"]["net_ok"] = False
            else:
                bad["laptop"]["age_s"] = 45
            rp = self.advise_one(bad, pinned_executor={"bot_id": "bot-p", "host": "laptop"})
            self.assertEqual(rp["decision"], "pause")
            self.assertIsNotNone(rp["pause_reason"])
            self.assertIn("笔记本", rp["pause_reason"])
            for item in rp["ranked"]:
                self.assertNotEqual(item["recommended_host"], "mac", "续派绝不静默漂移到 Mac")
                self.assertEqual(item["recommended_host"], "laptop")
            pure = pa.route_host(bad, pinned_host="laptop")
            self.assertEqual((pure.decision, pure.recommended_host), ("pause", "laptop"))

        # Pinned bot not available in candidates -> pause, never substitute another bot.
        r_missing = self.advise_one(healthy_metrics(), candidates=[
            {"bot_id": "other-bot", "cli": "x", "model": "other-model", "effort": "high", "role_type": "worker"},
        ], pinned_executor={"bot_id": "bot-p", "host": "mac"})
        self.assertEqual(r_missing["decision"], "pause")
        self.assertEqual(r_missing["ranked"], [])

        # Pinned bot selected exclusively even when other candidates exist.
        two = [self.p_cand, {"bot_id": "bot-a", "cli": "x", "model": "deepseek-a",
                             "effort": "high", "role_type": "worker"}]
        routing = copy.deepcopy(self.portable_routing)
        routing["roles"]["code"]["primary"] = ["exec-portable", "exec-a"]
        r_only = self.advise_one(healthy_metrics(), routing=routing,
                                 candidates=two, pinned_executor={"bot_id": "bot-a", "host": "mac"})
        # bot-a model differs from exec-a here (deepseek-a matches exec-a model? base exec-a model is deepseek-a -> matches).
        self.assertTrue(all(x["bot_id"] == "bot-a" for x in r_only["ranked"]))

    def test_scenario_7_metrics_unavailable_conservative_guard(self):
        # Laptop sample missing (None) + Mac healthy -> never auto laptop, use Mac with metrics_unavailable.
        m1 = healthy_metrics()
        m1["laptop"] = None
        r1 = self.advise_one(m1)
        self.assertEqual(r1["decision"], "allow")
        self.assertEqual(r1["ranked"][0]["recommended_host"], "mac")
        self.assertEqual(r1["ranked"][0]["route_reason"], "metrics_unavailable")

        # Laptop samples == 0 (not offline) + Mac healthy -> also metrics_unavailable, not laptop.
        m2 = healthy_metrics()
        m2["laptop"]["samples"] = 0
        r2 = self.advise_one(m2)
        self.assertEqual(r2["ranked"][0]["recommended_host"], "mac")
        self.assertEqual(r2["ranked"][0]["route_reason"], "metrics_unavailable")

        # Laptop missing AND Mac sample missing -> pause, prompt 无法核实负载.
        both_missing = [
            {"metrics_available": True, "mac": None, "laptop": None},
            {"metrics_available": True, "mac": dict(healthy_metrics()["mac"], samples=0), "laptop": None},
            {"metrics_available": False, "mac": None, "laptop": dict(healthy_metrics()["laptop"])},
            None,
        ]
        for metrics in both_missing:
            with self.subTest(metrics=metrics):
                r = self.advise_one(metrics)
                self.assertEqual(r["decision"], "pause")
                self.assertIn("无法核实负载", r["pause_reason"])
                self.assertIsNotNone(r["pause_reason"])
                self.assertLessEqual(len(r["pause_reason"]), 256)
                self.assertTrue(all(x["route_reason"] == "metrics_unavailable" for x in r["ranked"]))

    def test_route_host_does_not_mutate_inputs(self):
        m = healthy_metrics()
        cfg = {"routing": {"laptop_cpu_pct": 85, "mac_cpu_pct": 80}}
        m_copy, c_copy = copy.deepcopy(m), copy.deepcopy(cfg)
        pa.route_host(m, config=cfg, pinned_host="laptop")
        self.assertEqual(m, m_copy)
        self.assertEqual(cfg, c_copy)


class GitHotReloadTests(PluginTestCase):
    def test_1_committed_main_update_switches_atomically_next_request(self):
        routing = base_routing()
        routing["roles"]["code"] = {"strategy": "fallback", "primary": ["exec-a", "exec-b"], "overflow": []}
        owner = {"rules": []}
        repo, sha1 = self.make_git_repo(routing=routing, owner=owner)
        adapter = pa.PolicyAdapter(repo=str(repo))

        r1 = adapter.advise(make_params())
        self.assert_valid_result(r1)
        self.assertEqual(r1["policy_version"], sha1)
        self.assertEqual([x["bot_id"] for x in r1["ranked"]], ["bot-a", "bot-b"])

        # Commit an update to another branch: main HEAD unchanged -> plugin unchanged.
        git(repo, "checkout", "-q", "-b", "other-branch")
        routing["roles"]["code"]["primary"] = ["exec-b", "exec-a"]
        write_policy_dir(repo / "skills/dispatch", routing, owner)
        other_sha = commit_policy(repo, message="other branch only")
        self.assertNotEqual(other_sha, sha1)
        self.assertEqual(git(repo, "rev-parse", "refs/heads/main"), sha1)
        r_other = adapter.advise(make_params())
        self.assertEqual(r_other["policy_version"], sha1)
        self.assertEqual([x["bot_id"] for x in r_other["ranked"]], ["bot-a", "bot-b"])

        # Switch worktree back to main WITHOUT touching main, still old policy; then commit to main.
        git(repo, "checkout", "-q", "main")
        routing2 = base_routing()
        routing2["roles"]["code"] = {"strategy": "fallback", "primary": ["exec-b", "exec-a"], "overflow": []}
        owner2 = {"rules": [rule("prefer-b", prefer=["exec-b"])]}
        sha2 = self.update_git_policy(repo, routing=routing2, owner=owner2)
        self.assertNotEqual(sha2, sha1)

        # Very next advise on the SAME adapter switches the whole tuple atomically.
        r2 = adapter.advise(make_params())
        self.assert_valid_result(r2)
        self.assertEqual(r2["policy_version"], sha2)
        self.assertEqual([x["bot_id"] for x in r2["ranked"]], ["bot-b", "bot-a"])
        self.assertEqual(r2["warnings"], [])

    def test_2_uncommitted_and_staged_changes_never_take_effect(self):
        routing = base_routing()
        routing["roles"]["code"] = {"strategy": "fallback", "primary": ["exec-a", "exec-b"], "overflow": []}
        repo, sha1 = self.make_git_repo(routing=routing)
        adapter = pa.PolicyAdapter(repo=str(repo))
        self.assertEqual(adapter.advise(make_params())["policy_version"], sha1)

        # Unstaged edit to both routing.json and owner-rules.json.
        dirty_r = copy.deepcopy(routing)
        dirty_r["roles"]["code"]["primary"] = ["exec-b", "exec-a"]
        dirty_o = {"rules": [rule("dirty-prefer", prefer=["exec-b"])]}
        write_policy_dir(repo / "skills/dispatch", dirty_r, dirty_o)
        r_unstaged = adapter.advise(make_params())
        self.assertEqual(r_unstaged["policy_version"], sha1)
        self.assertEqual([x["bot_id"] for x in r_unstaged["ranked"]], ["bot-a", "bot-b"])

        # Staged but uncommitted edit must also be ignored.
        git(repo, "add", "--", "skills/dispatch")
        staged_status = git(repo, "status", "--porcelain")
        self.assertTrue(staged_status.strip(), "fixture expects staged changes")
        r_staged = adapter.advise(make_params())
        self.assertEqual(r_staged["policy_version"], sha1)
        self.assertEqual([x["bot_id"] for x in r_staged["ranked"]], ["bot-a", "bot-b"])

        # Once committed, the next request uses it.
        git(repo, "-c", "user.name=Policy Test", "-c", "user.email=policy-test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "commit staged")
        sha2 = git(repo, "rev-parse", "refs/heads/main")
        r_committed = adapter.advise(make_params())
        self.assertEqual(r_committed["policy_version"], sha2)
        self.assertNotEqual(sha2, sha1)
        self.assertEqual([x["bot_id"] for x in r_committed["ranked"]], ["bot-b", "bot-a"])

    def test_3_self_check_failure_keeps_previous_verified_version_and_warns(self):
        routing = base_routing()
        routing["roles"]["code"] = {"strategy": "fallback", "primary": ["exec-a", "exec-b"], "overflow": []}
        repo, sha1 = self.make_git_repo(routing=routing)
        adapter = pa.PolicyAdapter(repo=str(repo))
        self.assertEqual(adapter.advise(make_params())["policy_version"], sha1)

        # (a) Broken JSON in committed owner-rules.json.
        (repo / "skills/dispatch" / "owner-rules.json").write_text("{ broken json", encoding="utf-8")
        git(repo, "add", "--", "skills/dispatch/owner-rules.json")
        git(repo, "-c", "user.name=Policy Test", "-c", "user.email=policy-test@example.invalid",
            "-c", "commit.gpgsign=false", "commit", "-q", "-m", "broken json")
        sha_broken_json = git(repo, "rev-parse", "main")
        self.assertNotEqual(sha_broken_json, sha1)

        r_keep = adapter.advise(make_params())
        self.assert_valid_result(r_keep)
        self.assertEqual(r_keep["policy_version"], sha1)
        self.assertEqual(r_keep["decision"], "allow")
        self.assertEqual([x["bot_id"] for x in r_keep["ranked"]], ["bot-a", "bot-b"])
        self.assertTrue(any("自检" in w and "保留" in w for w in r_keep["warnings"]))
        # Second request on same broken commit uses cached failure state and STILL warns + keeps old.
        r_keep_again = adapter.advise(make_params())
        self.assertEqual(r_keep_again["policy_version"], sha1)
        self.assertTrue(any("自检" in w for w in r_keep_again["warnings"]))

        # (b) Valid JSON but naive ISO timestamp (missing timezone) committed next.
        self.update_git_policy(repo, routing=routing,
                               owner={"rules": [rule("naive-bad", since="2026-12-20T08:00:00", prefer=["exec-b"])]},
                               message="naive date")
        r_naive = adapter.advise(make_params())
        self.assertEqual(r_naive["policy_version"], sha1)
        self.assertTrue(any("自检" in w for w in r_naive["warnings"]))

        # (c) Nonexistent executor reference committed next.
        self.update_git_policy(repo, routing=routing,
                               owner={"rules": [rule("bad-ref", prefer=["ghost-executor"])]},
                               message="bad ref")
        r_ref = adapter.advise(make_params())
        self.assertEqual(r_ref["policy_version"], sha1)
        self.assertEqual([x["bot_id"] for x in r_ref["ranked"]], ["bot-a", "bot-b"])

        # (d) Next valid commit recovers automatically without restart.
        sha_good = self.update_git_policy(
            repo, routing=routing, owner={"rules": [rule("good-b", prefer=["exec-b"])]}, message="recover good",
        )
        r_recovered = adapter.advise(make_params())
        self.assert_valid_result(r_recovered)
        self.assertEqual(r_recovered["policy_version"], sha_good)
        self.assertEqual(r_recovered["ranked"][0]["bot_id"], "bot-b")
        self.assertFalse(any("保留上一" in w for w in r_recovered["warnings"]))
        self.assertIsNone(adapter.last_error)

    def test_initial_failure_enters_alert_pause_then_recovers(self):
        bad_owner = {"rules": [rule("naive-first", since="2026-12-20T08:00:00", prefer=["exec-b"])]}
        repo, _ = self.make_git_repo(owner=bad_owner)
        adapter = pa.PolicyAdapter(env={"ANPAI_DISPATCH_POLICY_REPO": str(repo)})
        r0 = adapter.advise(make_params())
        self.assert_valid_result(r0)
        self.assertEqual(r0["decision"], "pause")
        self.assertEqual(r0["ranked"], [])
        self.assertEqual(r0["policy_version"], pa.UNVERIFIED_VERSION)
        self.assertTrue(r0["warnings"])

        sha_good = self.update_git_policy(repo, owner={"rules": [rule("ok-b", prefer=["exec-b"])]},
                                          message="fix initial policy")
        r1 = adapter.advise(make_params())
        self.assert_valid_result(r1)
        self.assertEqual(r1["decision"], "allow")
        self.assertEqual(r1["policy_version"], sha_good)
        self.assertEqual(r1["ranked"][0]["bot_id"], "bot-b")

    def test_custom_ref_and_subdir_only_read_designated_committed_ref(self):
        subdir = "custom/policies"
        routing = base_routing()
        routing["roles"]["code"]["primary"] = ["exec-a", "exec-b"]
        routing["roles"]["code"]["overflow"] = []
        repo, main_sha = self.make_git_repo(subdir=subdir, routing=routing)
        # Create branch policy-dev and change primary there; main stays untouched.
        git(repo, "checkout", "-q", "-b", "policy-dev")
        routing_dev = copy.deepcopy(routing)
        routing_dev["roles"]["code"]["primary"] = ["exec-b", "exec-a"]
        sha_dev1 = self.update_git_policy(repo, subdir=subdir, routing=routing_dev, message="dev1")
        self.assertNotEqual(sha_dev1, main_sha)

        adapter = pa.PolicyAdapter(env={
            "ANPAI_DISPATCH_POLICY_REPO": str(repo),
            "ANPAI_DISPATCH_POLICY_SUBDIR": subdir,
            "ANPAI_DISPATCH_POLICY_REF": "policy-dev",
        })
        r = adapter.advise(make_params())
        self.assertEqual(r["policy_version"], sha_dev1)
        self.assertEqual([x["bot_id"] for x in r["ranked"]], ["bot-b", "bot-a"])

        # Advance main; adapter pinned to policy-dev does not move.
        git(repo, "checkout", "-q", "main")
        sha_main2 = self.update_git_policy(repo, subdir=subdir, routing=routing, message="main advances")
        self.assertNotEqual(sha_main2, main_sha)
        r_still_dev = adapter.advise(make_params())
        self.assertEqual(r_still_dev["policy_version"], sha_dev1)

        # Advance policy-dev ref via branch update commit (checkout policy-dev then commit).
        git(repo, "checkout", "-q", "policy-dev")
        routing_dev2 = copy.deepcopy(routing_dev)
        routing_dev2["roles"]["code"]["primary"] = ["exec-a", "exec-b"]
        sha_dev2 = self.update_git_policy(repo, subdir=subdir, routing=routing_dev2, message="dev2")
        self.assertEqual(sha_dev2, git(repo, "rev-parse", "refs/heads/policy-dev"))
        r_dev2 = adapter.advise(make_params())
        self.assertEqual(r_dev2["policy_version"], sha_dev2)
        self.assertEqual([x["bot_id"] for x in r_dev2["ranked"]], ["bot-a", "bot-b"])

    def test_snapshot_dir_fingerprint_hot_reload_and_optional_files(self):
        snap = self.tmp_subdir("snap-only")
        routing = base_routing()
        routing["roles"]["code"]["primary"] = ["exec-a", "exec-b"]
        routing["roles"]["code"]["overflow"] = []
        write_policy_dir(snap, routing, omit_optional=True)
        adapter = pa.PolicyAdapter(env={"ANPAI_DISPATCH_POLICY_DIR": str(snap)})
        r1 = adapter.advise(make_params())
        self.assert_valid_result(r1)
        self.assertEqual(len(r1["policy_version"]), 64)
        self.assertEqual([x["bot_id"] for x in r1["ranked"]], ["bot-a", "bot-b"])

        # Change snapshot files: fingerprint changes, new version next call.
        routing2 = copy.deepcopy(routing)
        routing2["roles"]["code"]["primary"] = ["exec-b", "exec-a"]
        write_policy_dir(snap, routing2, omit_optional=True)
        r2 = adapter.advise(make_params())
        self.assertNotEqual(r2["policy_version"], r1["policy_version"])
        self.assertEqual([x["bot_id"] for x in r2["ranked"]], ["bot-b", "bot-a"])

        # Corrupt edit keeps previous verified version + warning.
        (snap / "routing.json").write_text("{bad", encoding="utf-8")
        r_bad = adapter.advise(make_params())
        self.assertEqual(r_bad["policy_version"], r2["policy_version"])
        self.assertEqual([x["bot_id"] for x in r_bad["ranked"]], ["bot-b", "bot-a"])
        self.assertTrue(any("自检" in w for w in r_bad["warnings"]))

        # Restore valid newer version: recovers.
        write_policy_dir(snap, routing, omit_optional=True)
        r3 = adapter.advise(make_params())
        self.assertEqual([x["bot_id"] for x in r3["ranked"]], ["bot-a", "bot-b"])
        self.assertNotEqual(r3["policy_version"], r2["policy_version"])

    def test_policy_path_bridge_env_accepts_git_root_and_snapshot_dir(self):
        routing = base_routing()
        routing["roles"]["code"]["primary"] = ["exec-b", "exec-a"]
        repo, sha = self.make_git_repo(routing=routing)
        adapter_git = pa.PolicyAdapter(env={"ANPAI_DISPATCH_POLICY_PATH": str(repo)})
        rg = adapter_git.advise(make_params())
        self.assert_valid_result(rg)
        self.assertEqual(rg["policy_version"], sha)
        self.assertEqual(rg["ranked"][0]["bot_id"], "bot-b")

        snap = self.tmp_subdir("bridge-snap")
        write_policy_dir(snap, routing)
        adapter_snap = pa.PolicyAdapter(env={"ANPAI_DISPATCH_POLICY_PATH": str(snap)})
        rs = adapter_snap.advise(make_params())
        self.assert_valid_result(rs)
        self.assertEqual(rs["ranked"][0]["bot_id"], "bot-b")


class SubprocessNDJSONTests(PluginTestCase):
    def _spawn(self, env_extra: dict, use_manifest_argv: bool = True) -> subprocess.Popen:
        argv = ["python3", "-B", "plugin.py"] if use_manifest_argv else [sys.executable, "-B", "plugin.py"]
        env = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            **env_extra,
        }
        proc = subprocess.Popen(
            argv, cwd=str(PLUGIN_DIR), env=env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        self.addCleanup(self._reap, proc)
        return proc

    @staticmethod
    def _reap(proc: subprocess.Popen) -> None:
        if proc.poll() is None:
            # Only ever terminate the exact child PID started by this test.
            proc.kill()
        try:
            proc.wait(timeout=5)
        except Exception:
            pass
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass

    @staticmethod
    def _call(proc: subprocess.Popen, request_id: int, method: str, params: dict, timeout: float = 5.0) -> dict:
        raw = (json.dumps({"jsonrpc": "2.0", "id": request_id, "method": method, "params": params},
                          ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(raw)
        proc.stdin.flush()
        ready, _, _ = select.select([proc.stdout], [], [], timeout)
        if not ready:
            raise AssertionError(f"timed out waiting for RPC response to {method} id={request_id}")
        line = proc.stdout.readline()
        if not line:
            raise AssertionError(f"plugin closed stdout early (rc={proc.poll()}); stderr={proc.stderr.read()!r}")
        packet = json.loads(line.decode("utf-8"))
        assert packet["jsonrpc"] == "2.0" and packet["id"] == request_id, packet
        return packet

    def test_end_to_end_manifest_argv_git_hot_reload_and_shutdown(self):
        routing = base_routing()
        routing["roles"]["code"] = {"strategy": "fallback", "primary": ["exec-a", "exec-b"], "overflow": []}
        repo, sha1 = self.make_git_repo(routing=routing)
        # Use the exact manifest run argv and exact host-style minimal env (PATH=os.defpath).
        manifest = json.loads((PLUGIN_DIR / "manifest.json").read_text(encoding="utf-8"))
        self.assertEqual(manifest["run"], ["python3", "-B", "plugin.py"])
        env = {
            "PATH": os.defpath,
            "LANG": "C.UTF-8",
            "PYTHONUNBUFFERED": "1",
            "ANPAI_DISPATCH_POLICY_REPO": str(repo),
        }
        proc = subprocess.Popen(manifest["run"], cwd=str(PLUGIN_DIR), env=env,
                                stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.addCleanup(self._reap, proc)

        # Must initialize before advise.
        before = self._call(proc, 1, "dispatch.advise", make_params())
        self.assertEqual(before["error"]["code"], -32001)

        init = self._call(proc, 2, "initialize", {"protocol_version": 1, "plugin_id": "dispatch"})
        self.assertEqual(init["result"], {"protocol_version": 1, "capabilities": ["dispatch_policy"]})
        self.assertNotIn("error", init)

        # First advise from committed git policy.
        r3 = self._call(proc, 3, "dispatch.advise", make_params())["result"]
        self.assert_valid_result(r3, make_params())
        self.assertEqual(r3["policy_version"], sha1)
        self.assertEqual([x["bot_id"] for x in r3["ranked"]], ["bot-a", "bot-b"])

        # Uncommitted edit inside long-running plugin session does NOT change policy.
        dirty = copy.deepcopy(routing)
        dirty["roles"]["code"]["primary"] = ["exec-b", "exec-a"]
        write_policy_dir(repo / "skills/dispatch", dirty)
        r4 = self._call(proc, 4, "dispatch.advise", make_params(request_id="req-4"))["result"]
        self.assert_valid_result(r4)
        self.assertEqual(r4["policy_version"], sha1)
        self.assertEqual([x["bot_id"] for x in r4["ranked"]], ["bot-a", "bot-b"])

        # Commit to main -> next RPC in SAME subprocess atomically switches.
        sha2 = self.update_git_policy(repo, routing=dirty, message="hot switch via RPC")
        r5 = self._call(proc, 5, "dispatch.advise", make_params(request_id="req-5"))["result"]
        self.assert_valid_result(r5)
        self.assertEqual(r5["policy_version"], sha2)
        self.assertEqual([x["bot_id"] for x in r5["ranked"]], ["bot-b", "bot-a"])

        # Extra forbidden field (task text / session / path style) rejected with -32602.
        bad_params = dict(make_params(), task_text="should not be accepted")
        e6 = self._call(proc, 6, "dispatch.advise", bad_params)
        self.assertEqual(e6["error"]["code"], -32602)
        e6b = self._call(proc, 7, "dispatch.advise", dict(make_params(), session_id="sess-1"))
        self.assertEqual(e6b["error"]["code"], -32602)

        # Unknown method rejected.
        e8 = self._call(proc, 8, "event.emit", {})
        self.assertEqual(e8["error"]["code"], -32601)

        # Shutdown returns accepted True and exits cleanly.
        s9 = self._call(proc, 9, "shutdown", {})
        self.assertEqual(s9["result"], {"accepted": True})
        self.assertEqual(proc.wait(timeout=5), 0)
        # No stray stdout bytes after shutdown response.
        self.assertEqual(proc.stdout.read(), b"")
        self.assertEqual(proc.stderr.read(), b"")

    def test_subprocess_snapshot_env_and_bad_params_isolation(self):
        snap = self.tmp_subdir("subproc-snap")
        write_policy_dir(snap)
        proc = self._spawn({"ANPAI_DISPATCH_POLICY_DIR": str(snap)}, use_manifest_argv=False)
        init = self._call(proc, 11, "initialize", {"protocol_version": 1, "plugin_id": "dispatch"})
        self.assertEqual(init["result"]["capabilities"], ["dispatch_policy"])

        bad_at = make_params(at_utc="2026-12-23T04:00:00")  # missing Z
        e = self._call(proc, 12, "dispatch.advise", bad_at)
        self.assertEqual(e["error"]["code"], -32602)

        ok = self._call(proc, 13, "dispatch.advise", make_params(request_id="req-13"))["result"]
        self.assert_valid_result(ok)
        self.assertEqual(ok["request_id"], "req-13")
        self.assertEqual(ok["decision"], "allow")

        # Duplicate request id rejected cleanly per contract.
        dup = self._call(proc, 13, "dispatch.advise", make_params(request_id="req-13-dup"))
        self.assertEqual(dup["error"]["code"], -32600)

        self.assertEqual(self._call(proc, 14, "shutdown", {})["result"], {"accepted": True})
        self.assertEqual(proc.wait(timeout=5), 0)


if __name__ == "__main__":
    unittest.main()
