"""Ported owner-rule/effort scenarios and M2 03/04/05/06/11 negatives."""
from copy import deepcopy
from dataclasses import replace
from datetime import datetime
import json
from pathlib import Path
import tempfile
import unittest

from core.dispatch import (Bot, PolicyError, Usage, UsageCounter, cooldown_after,
                           execution_record, fallback, import_legacy, load_legacy,
                           normalize_usage, select, propose_attempt)

ROOT = Path(__file__).resolve().parents[3] / "core/dispatch"
AT = datetime(2026, 11, 10, 12)


def config():
    return {"roles": {"code": {"primary": ["a", "b"], "overflow": ["c"]}},
            "executors": {n: {"model": "gpt-6.1-sol", "argv": ["codex"]} for n in "abcd"}}


def rule(**kw):
    return {"id": "r1", "since": "2026-11-01", "until": None,
            "owner_quote": "少派 a", "roles": ["code"],
            "prefer": [], "demote": ["a"], "disable": [], **kw}


class OwnerRulesTest(unittest.TestCase):
    # Ported from source OwnerRulesTest; all checks now use the library boundary.
    def setup_settings(self, rules=None, cfg=None):
        return import_legacy(cfg or config(), {"rules": rules or []})

    def pick(self, rules=None, cfg=None, **kw):
        s = self.setup_settings(rules, cfg)
        return select(s, s.bots["code"], at=AT, **kw)

    def test_missing_file_means_no_rules(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "routing.json"
            p.write_text(json.dumps(config()))
            s = load_legacy(p)
            self.assertEqual(select(s, s.bots["code"], at=AT).candidates, ("a", "b", "c"))

    def test_bad_json_aborts(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "routing.json"
            p.write_text(json.dumps(config()))
            p.with_name("owner-rules.json").write_text("{")
            with self.assertRaises(PolicyError):
                load_legacy(p)

    def test_invalid_rules_abort(self):
        variants = [dict(id=""), dict(since="2026-02-30"), dict(since="2026-1-1"),
                    dict(until="2025-01-01"), dict(owner_quote=""), dict(roles=[]),
                    dict(roles=["missing"]), dict(prefer="a"), dict(prefer=[1]),
                    dict(prefer=["missing"]), dict(extra=True), dict(demote=[]),
                    dict(disable=["a"]), dict(disable=["b"], prefer=["b"])]
        for kw in variants:
            with self.subTest(kw=kw), self.assertRaises(PolicyError):
                self.pick([rule(**kw)])
        with self.assertRaises(PolicyError):
            self.pick([rule(), rule()])

    def test_prefer_demote_disable_order(self):
        result = self.pick([rule(prefer=["c"], disable=["b"])])
        self.assertEqual(result.candidates, ("c", "a"))
        self.assertEqual(result.owner_rules, ("r1",))

    def test_prefer_bring_registry_executor_outside_role(self):
        self.assertEqual(self.pick([rule(prefer=["d"])]).candidates, ("d", "b", "c", "a"))

    def test_prefer_respects_cooldown_and_exhaustion(self):
        for kwargs in ({"cooldowns": {"d": {"until": "2026-11-11T00:00:00"}}}, {"exhausted": ["d"]}):
            self.assertNotIn("d", self.pick([rule(prefer=["d"])], **kwargs).candidates)

    def test_multiple_rules_in_file_order(self):
        rules = [rule(prefer=["d"]), rule(id="r2", demote=[], disable=["d"]),
                 rule(id="r3", demote=[], prefer=["d"])]
        self.assertEqual(self.pick(rules).candidates[0], "d")
        self.assertEqual(self.pick(rules).owner_rules, ("r1", "r2", "r3"))

    def test_inactive_rules_and_unchanged_order_not_recorded(self):
        for r in (rule(since="2027-01-01"), rule(until="2026-11-09"),
                  rule(demote=[], prefer=["a"])):
            result = self.pick([r])
            self.assertEqual(result.candidates, ("a", "b", "c"))
            self.assertEqual(result.owner_rules, ())

    def test_explicit_demote_disable_reject_then_override(self):
        for r in (rule(), rule(demote=[], disable=["a"])):
            with self.assertRaisesRegex(PolicyError, "r1.*owner 原话.*少派 a"):
                self.pick([r], explicit=["a"])
            result = self.pick([r], explicit=["a"], override_reason="owner 核查后恢复")
            self.assertEqual(result.owner_rule_override, "owner 核查后恢复")
            self.assertEqual(result.override_hits[0]["id"], "r1")
        with self.assertRaises(PolicyError):
            self.pick([rule()], explicit=["a"], override_reason=" ")

    def test_prefer_does_not_block_explicit(self):
        self.assertEqual(self.pick([rule(demote=[], prefer=["b"])], explicit=["a"]).candidates, ("a",))

    def test_explicit_never_bypasses_unavailability(self):
        for kw in ({"exhausted": ["a"]}, {"cooldowns": {"a": {"until": "2027-01-01"}}}):
            with self.assertRaises(PolicyError):
                self.pick([rule()], explicit=["a"], override_reason="强派", **kw)

    def test_rotate_and_capability_filter(self):
        cfg = config()
        cfg["roles"]["code"].update(strategy="rotate", capability_tier="balanced")
        cfg["executors"]["d"]["tier"] = "economy"
        result = self.pick([rule(prefer=["d"], demote=[])], cfg,
                           last_used={"a": "2026-11-10", "b": "2026-11-09"})
        self.assertEqual(result.candidates, ("b", "a", "c"))

    def test_real_routing_legacy_parity_six_dates(self):
        s = load_legacy(ROOT / "routing.json")
        cases = json.loads(Path(__file__).with_name("legacy-orders.json").read_text())
        for c in cases:
            with self.subTest(date=c["date"], role=c["role"], scenario=c["scenario"]):
                bot = s.bots[c["role"]]
                if c["scenario"] == "rotate-balanced":
                    bot = replace(bot, strategy="rotate", capability_tier="balanced")
                r = select(s, bot, at=datetime.fromisoformat(c["date"]),
                           cooldowns=c["cooldowns"], last_used=c["last_used"])
                self.assertEqual(list(r.candidates), c["candidates"])
                self.assertEqual(list(r.owner_rules), c["owner_rules"])


class EffortGateTest(unittest.TestCase):
    def settings(self):
        cfg = config()
        cfg["executors"]["a"]["reasoning"] = {"default": "高", "min": "低", "max": "最高"}
        return import_legacy(cfg, {"rules": [rule()]})

    def test_effort_does_not_bypass_owner(self):
        s = self.settings()
        with self.assertRaisesRegex(PolicyError, "r1"):
            select(s, s.bots["code"], at=AT, explicit=["a"], effort="最高", effort_reason="需要")

    def test_frontier_unknown_exhausted_slots_and_envelope_stop(self):
        s = self.settings()
        for q in (None, {}, {"tiers": {"frontier": None}}, {"tiers": {"frontier": "exhausted"}},
                  {"tiers": {"frontier": "ok"}, "max_effort": "高"},
                  {"tiers": {"frontier": "ok"}, "slots": {"frontier": {"used": 1, "limit": 1}}}):
            with self.subTest(quota=q), self.assertRaises(PolicyError):
                select(s, s.bots["code"], at=AT, explicit=["a"], override_reason="确认",
                       effort="最高", effort_reason="需要", quota=q)

    def test_adjustment_and_invalid_model_fail(self):
        s = self.settings()
        for kw in ({"effort": "最高"}, {"effort": "invalid"}):
            with self.assertRaises(PolicyError):
                select(s, s.bots["code"], at=AT, explicit=["a"], override_reason="确认", **kw)
        for model in ("unknown", "claude-haiku-4-5"):
            cfg = config()
            cfg["executors"]["a"].update(model=model, reasoning={"default": "高", "min": "低", "max": "最高"})
            with self.assertRaises(PolicyError):
                import_legacy(cfg)

    def test_out_of_range_and_baked_effort_rejected(self):
        cfg = config()
        cfg["executors"]["a"]["reasoning"] = {"default": "中", "min": "低", "max": "高"}
        s = import_legacy(cfg)
        with self.assertRaises(PolicyError):
            select(s, s.bots["code"], at=AT, effort="最高", effort_reason="需要")
        for arg in ("--effort=max", "--config=model_reasoning_effort=max", "-cmodel_reasoning_effort=max"):
            broken = deepcopy(cfg)
            broken["executors"]["a"]["argv"].append(arg)
            with self.assertRaises(PolicyError):
                import_legacy(broken)
        cfg["executors"]["a"]["argv"] = ["grok"]
        with self.assertRaises(PolicyError):
            import_legacy(cfg)

    def test_quota_proposal_has_no_mutation_and_old_entry_skips_gate(self):
        s = self.settings()
        q = {"tiers": {"frontier": "ok"}, "slots": {"frontier": {"used": 0, "limit": 2}}}
        r = select(s, s.bots["code"], at=AT, explicit=["a"], override_reason="确认",
                   effort="最高", effort_reason="需要", quota=q)
        self.assertEqual(q["slots"]["frontier"]["used"], 0)
        self.assertEqual(r.quota_after["slots"]["frontier"]["used"], 1)
        self.assertEqual(r.effort["effective_tier"], "frontier")
        self.assertIsNone(select(s, s.bots["code"], at=AT, explicit=["b"], quota={}).effort)


class FallbackTest(unittest.TestCase):
    def attempt(self, **kw):
        return {"stopped": True, "state": "failed", "final_received": True,
                "reason": "quota", "handoff": False, **kw}

    def test_stopped_quota_allows_next_and_cools(self):
        s = import_legacy(config())
        self.assertEqual(fallback([self.attempt()], s.executors["b"]), "next")
        cd = cooldown_after(s, "a", "quota", at=AT)
        self.assertEqual(cd["until"], "2026-11-10T18:00:00")
        self.assertEqual(select(s, s.bots["code"], at=AT, cooldowns={"a": cd}).candidates[0], "b")
        self.assertEqual(select(s, s.bots["code"], at=AT, exhausted="abcd").candidates, ())

    def test_unconfirmed_unknown_and_restart_never_retry(self):
        for kw in ({"stopped": False}, {"state": "unknown"}, {"final_received": False}):
            attempts = [self.attempt(**kw)]
            for _ in range(2):
                attempts = json.loads(json.dumps(attempts))  # store reload boundary
                self.assertIn(fallback(attempts, {}), ("unknown", "human"))
        self.assertEqual(fallback([self.attempt(state="unknown")], {}, human_resolution=True), "next")
        self.assertEqual(fallback([self.attempt(stopped=False)], {}, human_resolution=True), "unknown")

    def test_attempt_intent_once_across_retries_and_recovery(self):
        s = import_legacy(config())
        first = select(s, s.bots["code"], at=AT)
        a = propose_attempt([], first, s, attempt_id="A")
        self.assertTrue(a["create"])
        a["history"][0].update(stopped=True, final_received=True, state="failed", reason="quota")
        second = select(s, s.bots["code"], at=AT, exhausted=["a"])
        b = propose_attempt(a["history"], second, s, attempt_id="B")
        self.assertTrue(b["create"])
        for _ in range(2):
            h = json.loads(json.dumps(b["history"]))
            self.assertFalse(propose_attempt(h, second, s, attempt_id="B")["create"])
            third = select(s, s.bots["code"], at=AT, exhausted=["a", "b"])
            self.assertEqual(propose_attempt(h, third, s, attempt_id="C")["gate"], "unknown")
        with self.assertRaises(PolicyError):
            propose_attempt(b["history"], first, s, attempt_id="redo-A")

    def test_human_resolution_cannot_skip_another_live_attempt(self):
        self.assertEqual(fallback([self.attempt(state="unknown"), self.attempt(stopped=False)],
                                  {}, human_resolution=True), "unknown")

    def test_success_and_handoff_stop_even_exit_zero_validation_failed(self):
        self.assertEqual(fallback([self.attempt(state="done")], {}), "stop")
        self.assertEqual(fallback([self.attempt(handoff=True)], {}), "human")

    def test_auth_timeout_answer_text_not_authority_for_claude(self):
        for reason in ("auth", "hard_timeout", "fail", "回答里说额度/429"):
            self.assertEqual(fallback([self.attempt(reason=reason)], {"argv": ["claude"]}), "human")
        self.assertEqual(fallback([self.attempt(), self.attempt(reason="network")],
                                  {"argv": ["claude"]}), "next")


class UsageTest(unittest.TestCase):
    def test_billable_and_cache(self):
        u = normalize_usage({"input_tokens": 100, "output_tokens": 20, "cache_read_input_tokens": 900})
        self.assertEqual(u.soft_token_budget, 120)
        self.assertEqual(u.cache_read_input_tokens, 900)
        self.assertEqual(normalize_usage({"input_tokens": 1000, "output_tokens": 20,
                         "cache_read_input_tokens": 900}, input_includes_cache=True), u)

    def test_bare_total_and_unknown(self):
        for payload in (123, {"total_tokens": 123}):
            self.assertEqual(normalize_usage(payload), Usage(123, 0))
        for payload in (None, {}, {"used": 161, "size": 1048576}):
            self.assertEqual(normalize_usage(payload), Usage())
            self.assertIsNone(normalize_usage(payload).soft_token_budget)
        self.assertIsNone(normalize_usage({"input_tokens": 12}).soft_token_budget)
        self.assertEqual(normalize_usage({"input_tokens": 0, "output_tokens": 0}).soft_token_budget, 0)

    def test_cumulative_baseline_dedup_and_restore(self):
        counter = UsageCounter(baseline=Usage(100, 10))
        counter.update("1", {"input_tokens": 110, "output_tokens": 12})
        cp = counter.checkpoint()
        counter = UsageCounter(checkpoint=cp)
        counter.update("1", {"input_tokens": 110, "output_tokens": 12})
        self.assertEqual(counter.update("2", {"input_tokens": 125, "output_tokens": 15}), Usage(25, 5))
        with self.assertRaises(ValueError):
            counter.update("2", {"input_tokens": 126})
        with self.assertRaises(ValueError):
            counter.update("3", {"input_tokens": 120, "output_tokens": 14})

    def test_delta_and_invalid_counts(self):
        c = UsageCounter(cumulative=False)
        c.update("a", {"input_tokens": 10, "output_tokens": 2})
        c.update("a", {"input_tokens": 10, "output_tokens": 2})
        self.assertEqual(c.update("b", {"input_tokens": 5, "output_tokens": 1}), Usage(15, 3))
        for value in (-1, True, 1.5):
            with self.assertRaises(ValueError):
                normalize_usage({"input_tokens": value})

    def test_record_unknown_usage_identity_and_override(self):
        b = Bot("worker", 7, "code", ("a",))
        r = execution_record(run_id="run-1", bot=b, executor="a", actual_model="actual",
                             effort="高", status="unknown", seconds=2, reason="missing result",
                             artifacts=["sha256:ref"], owner_rules=["r1"], override_reason="确认")
        self.assertEqual((r["bot_id"], r["bot_version"], r["actual_model"]), ("worker", 7, "actual"))
        self.assertIsNone(r["usage"]["input_tokens"])
        self.assertIsNone(r["soft_token_budget"])
        self.assertEqual(r["owner_rule_override"], "确认")
