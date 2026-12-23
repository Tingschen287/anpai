"""Hard-ban checks through the standalone dispatch API."""

from dataclasses import FrozenInstanceError
from datetime import datetime
from hashlib import sha256
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from core.dispatch import (HardBanDecision, HardRuleError, HardRuleSnapshot,
                           evaluate_hard_bans, load_hard_rules)


def rule(**fields):
    return {"id": "r1", "roles": ["code"], "since": "2026-12-23",
            "disable": ["builder"], **fields}


class HardRulesTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.owner = Path(directory.name) / "owner-rules.json"
        self.routing = Path(directory.name) / "routing.json"

    def write_json(self, path, data):
        path.write_text(json.dumps(data), encoding="utf-8")

    def load(self, *rules, routing=None, **owner_fields):
        self.write_json(self.owner, {"rules": rules, **owner_fields})
        if routing is not None:
            self.write_json(self.routing, routing)
            return load_hard_rules(self.owner, self.routing)
        return load_hard_rules(self.owner)

    def evaluate(self, snapshot, **kwargs):
        request = {"role": "code", "executor_name": "builder", "model": "example-code",
                   "at": datetime.fromisoformat("2026-12-23T09:00:00+08:00"), **kwargs}
        return evaluate_hard_bans(snapshot, **request)

    def test_short_model_flags_and_unknown_restrictions(self):
        for args in (["-m", "Opus"], ["-m=Opus"]):
            snapshot = self.load(routing={"executors": {"builder": {"model": "safe", "argv": args}}})
            self.assertFalse(self.evaluate(snapshot).allowed)
        for key in ("blacklist", "model_forbid", "model_deny", "model_block", "require_owner_nod"):
            with self.subTest(key=key), self.assertRaises(HardRuleError):
                self.load(**{key: True})

    def test_new_ranking_fields_and_project_preferences_cannot_change_bans(self):
        snapshot = self.load(
            rule(primary=["builder", "fast"], overflow=["backup"], add=["external"],
                 prefer=["builder"], demote=["backup"], hard=True,
                 since="2026-12-23T09:00:00+08:00", until="2026-12-24T09:00:00+08:00",
                 author_rule_only=["external"], last_resort=["backup"], _说明="排序说明",
                 weight_v2={"builder": {"block_penalty": 0}}, ranking_next=["builder"],
                 bandwidth_weight=3, hardness_score=2),
            rule(id="ordering-only", disable=[], primary=None, overflow=None, add=["fast"]),
            routing={"roles": {"code": {"primary": ["builder"], "weight_v2": [1, 2]}},
                     "review_author_rules": {"sample": ["builder"]}},
        )
        self.assertEqual(self.evaluate(snapshot, executor_name="fast"),
                         HardBanDecision(True, None, (), False))
        result = self.evaluate(snapshot)
        self.assertFalse(result.allowed)
        self.assertEqual(result.hit_rule_ids, ("r1",))
        self.assertIn("r1", result.blocked_reason)

    def test_missing_or_unreadable_owner_file(self):
        with self.assertRaises(HardRuleError):
            load_hard_rules(self.owner)
        self.write_json(self.owner, {"rules": []})
        with patch.object(Path, "read_bytes", side_effect=PermissionError):
            with self.assertRaises(HardRuleError):
                load_hard_rules(self.owner)

    def test_bad_owner_document(self):
        for raw in (b"{", b"\xff", b"[]", b"{}", b'{"rules":{}}', b'{"rules":null}',
                    b'{"rules":[],"rules":[]}', b'{"rules":[],"weight":NaN}',
                    b'{"rules":[false]}'):
            with self.subTest(raw=raw), self.assertRaises(HardRuleError):
                self.owner.write_bytes(raw)
                load_hard_rules(self.owner)

    def test_unknown_hard_fields_stop_loading(self):
        for key in ("hard_restrictions", "hardLimits", "forbid_vendor", "denyModel",
                    "block-executor", "banModel", "require_approval_per_turn", "disable_models"):
            with self.subTest(key=key), self.assertRaisesRegex(HardRuleError, key):
                self.load(rule(**{key: []}, since="2099-01-01"))
        with self.assertRaisesRegex(HardRuleError, "forbid_vendor"):
            self.load(forbid_vendor=["sample"])

    def test_malformed_hard_fields_stop_loading(self):
        bad_fields = (
            {"id": ""}, {"id": 12}, {"roles": []}, {"roles": [" "]}, {"roles": "code"},
            {"roles": [None]}, {"disable": "builder"}, {"disable": None}, {"disable": [1]},
            {"disable": [" "]}, {"hard": "true"}, {"since": None}, {"since": "2026-02-30"},
            {"until": "2026-12-22"}, {"until": 1}, {"since": "2026-12-23T09:00:00"},
            {"until": "2026-12-23T09:01:00"}, {"since": "2026-12-23T09:00:00+07:60"},
            {"since": "2026-12-23T09:00:00+08:00", "until": "2026-12-23T01:00:00Z"},
        )
        for fields in bad_fields:
            with self.subTest(fields=fields), self.assertRaises(HardRuleError):
                self.load(rule(**fields))
        for key in ("id", "roles", "since"):
            missing = rule()
            del missing[key]
            with self.subTest(missing=key), self.assertRaises(HardRuleError):
                self.load(missing)
        with self.assertRaises(HardRuleError):
            self.load(rule(), rule())

    def test_bad_routing_or_patterns_stop_loading(self):
        self.load()
        with self.assertRaises(HardRuleError):
            load_hard_rules(self.owner, self.routing)
        self.routing.write_text("{", encoding="utf-8")
        with self.assertRaises(HardRuleError):
            load_hard_rules(self.owner, self.routing)
        for routing in ([], {"executor_aliases": []}, {"model_aliases": {"old": None}},
                        {"model_aliases": {"ALIAS": "a", "alias": "b"}},
                        {"executors": {"builder": {"model": ""}}},
                        {"executors": {"builder": {"model": "safe", "argv": ["--model"]}}}):
            with self.subTest(routing=routing), self.assertRaises(HardRuleError):
                self.load(routing=routing)
        for patterns in ("opus", None, [""], ["["]):
            with self.subTest(patterns=patterns), self.assertRaises(HardRuleError):
                self.load(forbidden_model_patterns=patterns)

    def test_snapshot_is_read_only_and_hash_covers_routing(self):
        snapshot = self.load(rule(), routing={"model_aliases": {"fast": "example-code"}})
        owner_raw = self.owner.read_bytes()
        self.assertIsInstance(snapshot, HardRuleSnapshot)
        self.assertEqual(load_hard_rules(self.owner).policy_sha256, sha256(owner_raw).hexdigest())
        self.assertEqual(load_hard_rules(self.owner, self.routing).policy_sha256,
                         snapshot.policy_sha256)
        self.write_json(self.routing, {"model_aliases": {"fast": "example-other"}})
        self.assertNotEqual(load_hard_rules(self.owner, self.routing).policy_sha256,
                            snapshot.policy_sha256)
        with self.assertRaises(FrozenInstanceError):
            snapshot.rules = ()
        with self.assertRaises(FrozenInstanceError):
            snapshot.rules[0].roles = ()
        with self.assertRaises(TypeError):
            snapshot.model_aliases["fast"] = "example-other"
        self.assertEqual(snapshot.model_aliases["fast"], "example-code")
        self.assertEqual(self.owner.read_bytes(), owner_raw)

    def test_opus_cannot_be_automatically_selected_or_reuse_approval(self):
        snapshot = self.load(
            {"id": "prefer-builder", "roles": ["code"], "since": "2026-12-23",
             "primary": ["builder"], "prefer": ["builder"]},
            routing={"executors": {"builder": {"model": "vendor/Claude-OpUs-9"}},
                     "executor_aliases": {"old-builder": "builder", "quiet": "old-builder"},
                     "model_aliases": {"opaque": "_older", "_older": "Claude-OpUs-9"}},
            forbidden_model_patterns=[],
        )
        for name, model in (("builder", "generic"), ("QUIET", "generic"),
                            ("turner", "opaque"), ("turner", "vendor/OPUS-9"),
                            ("former-Opus-executor", "generic")):
            with self.subTest(name=name, model=model):
                for approval in ({}, {"override_reason": "原因"}, {"explicit": True},
                                 {"explicit": True, "override_reason": " \t"},
                                 {"explicit": True, "override_reason": "原因", "prior_approval_used": True}):
                    denied = self.evaluate(snapshot, executor_name=name, model=model, **approval)
                    self.assertFalse(denied.allowed)
                    self.assertTrue(denied.requires_single_turn_approval)
                    self.assertIsNotNone(denied.blocked_reason)
                approved = self.evaluate(snapshot, executor_name=name, model=model,
                                         explicit=True, override_reason="本轮点头")
                self.assertEqual(approved, HardBanDecision(True, None, (), True))

    def test_cli_model_and_custom_patterns_require_single_turn_approval(self):
        snapshot = self.load(
            routing={"executors": {
                "builder": {"model": "example-default", "argv": ["demo", "--model", "v/OPUS-9"]},
                "reviewer": {"model": "example-default", "argv": ["demo", "--model=V/Ultra-12"]},
                "writer": {"model": "example-default", "argv": ["demo", "--other=opus"]},
            }},
            forbidden_model_patterns=[r"^v/ultra-[0-9]+$"],
        )
        self.assertTrue(self.evaluate(snapshot).requires_single_turn_approval)
        self.assertTrue(self.evaluate(snapshot, executor_name="reviewer").requires_single_turn_approval)
        self.assertTrue(self.evaluate(snapshot, executor_name="writer").allowed)

    def test_disable_matches_roles_and_names_but_not_other_executors_of_same_model(self):
        snapshot = self.load(
            rule(disable=["OLD-BUILDER"]),
            rule(id="model", roles=["*"], disable=["CODE-MODEL-ALIAS"]),
            rule(id="other-role", roles=["review"], disable=["builder"]),
            routing={"executors": {"builder": {"model": "example-code"},
                                   "other-builder": {"model": "example-code"},
                                   "specialist": {"model": "example-special"}},
                     "executor_aliases": {"old-builder": "builder"},
                     "model_aliases": {"code-model-alias": "example-special"}},
        )
        for executor in ("Builder", "old-builder"):
            denied = self.evaluate(snapshot, executor_name=executor, override_reason="原因")
            self.assertEqual(denied.hit_rule_ids, ("r1",))
            self.assertFalse(denied.allowed)
            self.assertFalse(denied.requires_single_turn_approval)
        self.assertTrue(self.evaluate(snapshot, executor_name="other-builder").allowed)
        self.assertTrue(self.evaluate(snapshot, role="docs").allowed)
        self.assertEqual(self.evaluate(snapshot, role="review").hit_rule_ids, ("other-role",))
        self.assertEqual(self.evaluate(snapshot, role="docs", executor_name="specialist").hit_rule_ids,
                         ("model",))
        self.assertEqual(self.evaluate(snapshot, role="docs", model="CODE-MODEL-ALIAS").hit_rule_ids,
                         ("model",))

    def test_explicit_override_preserves_all_hit_ids_and_model_gate(self):
        snapshot = self.load(rule(), rule(id="opus", roles=["*"], disable=["CLAUDE-OPUS-9"]))
        for reason in (None, "", " \t", 1):
            self.assertFalse(self.evaluate(snapshot, explicit=True, override_reason=reason).allowed)
        approved = self.evaluate(snapshot, explicit=True, override_reason="本轮原因",
                                 prior_approval_used=True)
        self.assertEqual(approved, HardBanDecision(True, None, ("r1",), False))
        denied = self.evaluate(snapshot, model="CLAUDE-OPUS-9", explicit=True,
                               override_reason="本轮原因", prior_approval_used=True)
        self.assertFalse(denied.allowed)
        self.assertTrue(denied.requires_single_turn_approval)
        self.assertEqual(denied.hit_rule_ids, ("r1", "opus"))

    def test_date_bounds_include_both_calendar_days(self):
        snapshot = self.load(rule(until="2026-12-24"))
        for now, allowed in (
            ("2026-12-22T23:59:59+08:00", True), ("2026-12-23T00:00:00+08:00", False),
            ("2026-12-24T23:59:59+08:00", False), ("2026-12-25T00:00:00+08:00", True),
            ("2026-12-23T12:00:00", False),
        ):
            with self.subTest(now=now):
                self.assertEqual(self.evaluate(snapshot, at=datetime.fromisoformat(now)).allowed, allowed)
        self.assertFalse(self.evaluate(self.load(rule(until=None))).allowed)
        self.assertFalse(self.evaluate(self.load(rule(until="2026-12-23"))).allowed)

    def test_timestamp_bounds_compare_instants_across_timezones(self):
        snapshot = self.load(rule(since="2026-12-23T09:00:00+08:00", until="2026-12-23T01:05:00Z"))
        for now, allowed in (
            ("2026-12-22T19:59:59-05:00", True), ("2026-12-22T20:00:00-05:00", False),
            ("2026-12-23T09:04:59+08:00", False), ("2026-12-23T02:05:00+01:00", True),
        ):
            with self.subTest(now=now):
                self.assertEqual(self.evaluate(snapshot, at=datetime.fromisoformat(now)).allowed, allowed)
        with self.assertRaises(HardRuleError):
            self.evaluate(snapshot, at=datetime(2026, 12, 23, 9))

    def test_date_and_timestamp_bounds_can_be_mixed(self):
        snapshot = self.load(rule(until="2026-12-23T01:05:00Z"))
        for now, allowed in (
            ("2026-12-22T23:59:59+08:00", True), ("2026-12-23T00:00:00+08:00", False),
            ("2026-12-23T01:04:59Z", False), ("2026-12-23T01:05:00Z", True),
        ):
            with self.subTest(now=now):
                self.assertEqual(self.evaluate(snapshot, at=datetime.fromisoformat(now)).allowed, allowed)
