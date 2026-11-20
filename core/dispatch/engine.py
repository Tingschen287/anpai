"""Deterministic selection; never launches, retries, or writes a ledger."""
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta
import json
from pathlib import Path

from . import _policy as p


class PolicyError(ValueError):
    pass


class CandidateQuotaError(PolicyError):
    def __init__(self, executor, message):
        super().__init__(message)
        self.executor = executor


def _checked(fn, *args):
    try:
        return fn(*args)
    except SystemExit as exc:
        raise PolicyError(str(exc)) from None


@dataclass(frozen=True)
class Bot:
    id: str
    version: int
    role: str
    executor_order: tuple[str, ...]
    overflow: tuple[str, ...] = ()
    strategy: str = "fallback"
    capability_tier: str | None = None

    def role_config(self):
        return {"primary": list(self.executor_order), "overflow": list(self.overflow),
                "strategy": self.strategy, "capability_tier": self.capability_tier}


@dataclass(frozen=True)
class Settings:
    executors: dict
    bots: dict[str, Bot]
    owner_rules: tuple[dict, ...]
    cooldown_defaults: dict
    effort_catalog: dict


@dataclass(frozen=True)
class Selection:
    bot_id: str
    bot_version: int
    candidates: tuple[str, ...]
    owner_rules: tuple[str, ...]
    owner_rule_override: str | None = None
    override_hits: tuple[dict, ...] = ()
    effort: dict | None = None
    quota_after: dict | None = None


def validate_executor(spec):
    if not isinstance(spec, dict) or not isinstance(spec.get("model"), str):
        raise PolicyError("执行者必须声明模型")
    _checked(p.resolve_effort, spec, None, None)


def import_legacy(routing, owner_rules=None):
    """Import data, not live CLI settings. No source files are changed.

    One role becomes one versioned bot; executor definitions stay shared settings.
    Legacy argv is retained solely as connector metadata / reasoning validation.
    """
    cfg = deepcopy(routing)
    if not isinstance(cfg, dict) or not isinstance(cfg.get("roles"), dict) or not isinstance(cfg.get("executors"), dict):
        raise PolicyError("routing 必须包含 roles 和 executors 对象")
    bots = {}
    for role, rc in cfg["roles"].items():
        if not isinstance(rc, dict):
            raise PolicyError("角色设置必须是对象")
        primary = rc.get("primary", rc.get("executors", []))
        overflow = rc.get("overflow", [])
        if any(not isinstance(v, list) or any(not isinstance(n, str) or n not in cfg["executors"] for n in v)
               for v in (primary, overflow)):
            raise PolicyError("角色候选必须引用已登记执行者")
        if rc.get("strategy", "fallback") not in ("fallback", "rotate"):
            raise PolicyError("未知候选策略")
        bots[role] = Bot(role, 1, role, tuple(primary), tuple(overflow),
                         rc.get("strategy", "fallback"), rc.get("capability_tier"))
    for spec in cfg["executors"].values():
        validate_executor(spec)
    rules = _checked(p.validate_owner_rules, owner_rules if owner_rules is not None else {"rules": []}, cfg)
    return Settings(cfg["executors"], bots, tuple(rules),
                    {k: v for k, v in cfg.items() if k not in ("roles", "executors")},
                    deepcopy(p.EFFORT_CATALOG))


def load_legacy(routing_path, owner_rules_path=None):
    path = Path(routing_path)
    rules = Path(owner_rules_path) if owner_rules_path is not None else path.with_name("owner-rules.json")
    try:
        return import_legacy(json.loads(path.read_text(encoding="utf-8")),
                             json.loads(rules.read_text(encoding="utf-8")) if rules.exists() else None)
    except (OSError, ValueError) as exc:
        raise PolicyError(str(exc)) from exc


def select(settings, bot, *, at: datetime, cooldowns=None, last_used=None,
           exhausted=(), explicit=None, override_reason=None, effort=None,
           effort_reason=None, quota=None):
    """Snapshot policy. quota_after is a proposal, not a reservation.

    Caller atomically saves chosen run + quota + idempotency receipt via store
    before invoking a connector. Repeated selection has no side effects.
    """
    cd = deepcopy(cooldowns or {})
    # Treat exhausted as unavailable, including owner prefer / explicit selection.
    for name in exhausted:
        cd[name] = {"until": (at + timedelta(days=36500)).isoformat()}
    rc = bot.role_config()
    def available(name):
        return name in settings.executors and not p.cooling(name, cd, at) and (
            not bot.capability_tier or p.capability_tier(settings.executors[name]) == bot.capability_tier)
    primary = [n for n in bot.executor_order if available(n)]
    if bot.strategy == "rotate":
        primary.sort(key=lambda n: (last_used or {}).get(n, ""))
    base = primary + [n for n in bot.overflow if available(n)]
    active = p.effective_owner_rules(settings.owner_rules, bot.role, at.date())
    names, applied = p.apply_owner_rules(base, active, rc, cd, settings.executors, at)
    hits = []
    if override_reason is not None and (not isinstance(override_reason, str) or not override_reason.strip()):
        raise PolicyError("覆盖 owner 规则必须写原因")
    if explicit is not None:
        names = list(explicit)
        if not names or len(set(names)) != len(names):
            raise PolicyError("显式候选不能为空或重复")
        hits = _checked(p.explicit_executor_gate, names, active, override_reason)
        if any(not available(n) for n in names):
            raise PolicyError("显式执行者未登记、额度用尽、冷却或能力档不符")
        applied = list(dict.fromkeys(h["id"] for h in hits))
    names = list(dict.fromkeys(names))
    decision = None
    after = deepcopy(quota)
    if names:
        decision = _checked(p.resolve_effort, settings.executors[names[0]], effort, effort_reason)
        if decision:
            result = _checked(p.evaluate_quota, after, decision["effective_tier"],
                              decision["effort"], decision["capability_tier"])
            if not result["ok"]:
                raise CandidateQuotaError(names[0], result["message"])
    return Selection(bot.id, bot.version, tuple(names), tuple(applied),
                     override_reason.strip() if hits else None, tuple(hits), decision, after)


def fallback(attempts, next_spec, *, human_resolution=False):
    """Return next / stop / unknown / human; input is trusted persisted evidence.

    No automatic retry after unknown, missing result, timeout or any handoff.
    Human resolution requires stop evidence too. Never pass raw model text as
    reason: connectors must classify their terminal error, not answer contents.
    """
    if not attempts:
        return "next"
    if any(not a.get("stopped") for a in attempts):
        return "unknown"
    for a in attempts:
        if a.get("state") == "unknown" or not a.get("final_received"):
            return "next" if human_resolution else "human"
        if a.get("state") == "done":
            return "stop"
        if a.get("handoff") or a.get("reason") in ("auth", "hard_timeout"):
            return "human"
        if a.get("reason") not in ("quota", "rate_limit", "overloaded", "network", "stuck"):
            return "human"
    # All prior non-Claude attempts must qualify, not only the last attempt.
    if p.cli_family(next_spec) == "claude" and any(a.get("reason") not in
            ("quota", "rate_limit", "overloaded", "network", "stuck") for a in attempts):
        return "human"
    return "next"


def cooldown_after(settings, executor, reason, *, at):
    """Propose cooldown data for store; no local file writes."""
    spec = settings.executors[executor]
    defaults = settings.cooldown_defaults
    if reason in ("network", "overloaded"):
        key = "network_cooldown_minutes" if reason == "network" else "overload_cooldown_minutes"
        until = at + timedelta(minutes=spec.get(key, defaults.get(key, 4 if reason == "network" else 15)))
    elif reason in ("quota", "rate_limit"):
        until = ((at + timedelta(days=1)).replace(hour=0, minute=5, second=0, microsecond=0)
                 if spec.get("cooldown") == "next_day" else
                 at + timedelta(hours=spec.get("cooldown_hours", defaults.get("quota_cooldown_hours", 6))))
    else:
        return None
    return {"until": until.isoformat(), "reason": reason}


def propose_attempt(history, selection, settings, *, attempt_id, human_resolution=False):
    """Produce an idempotent run intent; does not start a connector.

    Called inside caller's store transaction. Save returned history and the
    one-shot connector outbox together. Existing IDs return create=False; an
    interrupted delivery becomes unknown, never a fresh execution on recovery.
    Selection must be recalculated for the next executor (effort/quota included).
    """
    if not isinstance(attempt_id, str) or not attempt_id:
        raise PolicyError("attempt id required")
    history = deepcopy(history)
    for old in history:
        if old["attempt_id"] == attempt_id:
            if (old["bot_id"] != selection.bot_id or old["bot_version"] != selection.bot_version
                    or not selection.candidates or old["executor"] != selection.candidates[0]):
                raise PolicyError("attempt id conflict")
            return {"create": False, "history": history, "intent": old}
    if not selection.candidates:
        return {"create": False, "history": history, "intent": None, "gate": "exhausted"}
    name = selection.candidates[0]
    if any(a["executor"] == name for a in history):
        raise PolicyError("同一派工不能偷偷重做已尝试的执行者")
    gate = fallback(history, settings.executors[name], human_resolution=human_resolution)
    if gate != "next":
        return {"create": False, "history": history, "intent": None, "gate": gate}
    intent = {"attempt_id": attempt_id, "bot_id": selection.bot_id,
              "bot_version": selection.bot_version, "executor": name,
              "state": "queued", "stopped": False, "final_received": False,
              "reason": None, "handoff": False, "effort": deepcopy(selection.effort),
              "model": settings.executors[name]["model"],
              "owner_rules": list(selection.owner_rules),
              "owner_rule_override": selection.owner_rule_override}
    history.append(intent)
    return {"create": True, "history": history, "intent": intent}
