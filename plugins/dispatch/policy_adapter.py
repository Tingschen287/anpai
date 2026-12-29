"""Read-only dispatch policy adapter with committed-ref loading and self-check hot swap.

Runtime constraints (checked by scripts/checks/deps.py):
- Python standard library only; never imports core or any database module.
- Never writes files, never opens a socket, never runs a business CLI.
- Reads policy JSON from one immutable git commit (default ``refs/heads/main``) or
  from a read-only snapshot directory, and swaps the whole in-memory tuple at once.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import copy
import datetime as dt
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
from dataclasses import dataclass, replace
from typing import Any, Mapping

UTC = dt.timezone.utc

POLICY_FILENAMES = (
    "routing.json",
    "owner-rules.json",
    "project-rules.json",
    "dispatch-config.json",
)
REQUIRED_FILENAMES = ("routing.json", "owner-rules.json")
DEFAULT_SUBDIR = "skills/dispatch"
DEFAULT_REF = "main"
UNVERIFIED_VERSION = "unverified"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TIME_RE = re.compile(
    r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.(\d+))?)?(Z|[+-]\d{2}:\d{2})$"
)
OFFSET_RE = re.compile(r"^([+-])(\d{2}):(\d{2})$")
AT_UTC_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z$")
SUBDIR_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9._-]*$")
REF_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,199}$")
HEX_SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")

RULE_LIST_FIELDS = ("roles", "add", "prefer", "demote", "disable")
RULE_KNOWN_KEYS = {
    "id", "since", "until", "owner_quote", "roles", "primary", "overflow",
    "add", "prefer", "demote", "disable", "hard", "weight", "priority",
}
HARD_FORBIDDEN_PREFIXES = (
    "forbid", "deny", "block", "hard_restriction", "require_approval", "hard_", "ban",
)
OWNER_NOD_RULE_ID = "opus-needs-owner-nod-1210"

DEFAULT_ROUTING_CONFIG = {
    "enabled": True,
    "laptop_cpu_pct": 85.0,
    "laptop_mem_pct": 85.0,
    "mac_cpu_pct": 80.0,
    "mac_mem_pct": 80.0,
    "max_slots": 3,
    "avg_window_s": 30,
    "stale_after_s": 30,
}
ROUTING_NUMERIC_KEYS = (
    "laptop_cpu_pct", "laptop_mem_pct", "mac_cpu_pct", "mac_mem_pct",
    "max_slots", "avg_window_s", "stale_after_s",
)

VENDOR_ALIASES = {
    "anthropic": "claude",
    "openai": "gpt",
    "chatgpt": "gpt",
    "google": "gemini",
    "xai": "grok",
    "x-ai": "grok",
    "moonshot": "kimi",
    "moonshotai": "kimi",
    "zhipu": "glm",
    "muse": "meta",
}
MODEL_VENDOR_PREFIXES = (
    ("claude-", "claude"),
    ("gpt-", "gpt"),
    ("gpt_", "gpt"),
    ("chatgpt-", "gpt"),
    ("gemini-", "gemini"),
    ("grok-", "grok"),
    ("kimi-", "kimi"),
    ("glm-", "glm"),
    ("minimax-", "minimax"),
    ("deepseek-", "deepseek"),
    ("muse-", "meta"),
)
COMMAND_VENDORS = {
    "claude": "claude",
    "codex": "gpt",
    "agy": "gemini",
    "grok": "grok",
    "kimi": "kimi",
}
EFFORT_ALIASES = {
    "低": "low",
    "中": "medium",
    "高": "high",
    "更高": "xhigh",
    "最高": "max",
    "extra-high": "xhigh",
    "extra_high": "xhigh",
}
CAPABILITY_TIERS = {
    "gpt-6-astra": "frontier",
    "gpt-6.1-sol": "balanced",
    "gpt-6.2-sol": "balanced",
    "gpt-6-luna": "economy",
    "gpt-6.1-terra": "balanced",
    "gpt-6.2-astra": "balanced",
    "gpt-6.3-astra": "balanced",
    "claude-opus-5-5": "frontier",
    "claude-opus-5": "frontier",
    "claude-sonnet-5-5": "balanced",
    "claude-sonnet-5": "balanced",
    "claude-haiku-5-5": "economy",
    "claude-haiku-4-5": "economy",
    "grok-4.7": "balanced",
    "grok-4.7-build-fast": "balanced",
    "kimi-code/k3.1-pro": "balanced",
    "jwipc/k3.1-pro": "balanced",
    "gemini-4-hydrogen-high": "balanced",
    "jwipc/glm-5.4": "balanced",
    "gemini-4-neon-high": "frontier",
    "gemini-4-hydrogen-xhigh": "frontier",
    "gemini-helium-high": "balanced",
    "gemini-3.8-flash": "economy",
    "MiniMax-M4": "balanced",
    "jwipc/k3.2-flash": "balanced",
    "jwipc/deepseek-v4.1-flash": "balanced",
    "jwipc/deepseek-v4.1-flash-1214": "balanced",
    "jwipc/DeepSeek-Flash": "balanced",
    "jwipc/glm-5.3": "balanced",
    "jwipc/muse-ember-1.1": "balanced",
    "opencode-go/deepseek-v4.1-flash": "balanced",
    "opencode/deepseek-v4.1-flash-free": "economy",
    "opencode/muse-ember-1.1-free": "economy",
}
ROLE_ALIASES = {"reviewer": "review", "coder": "code"}


class PolicyError(ValueError):
    """Base error for policy loading, validation, or request validation."""


class PolicyLoadError(PolicyError):
    """Source files or git objects could not be read safely."""


class SelfCheckError(PolicyError):
    """Policy structure or fixed self-check cases did not pass."""


class _TransientLoadError(PolicyLoadError):
    """Timeout, transient IO/git failure, or busy snapshot dir: never cached by token."""


class _GitObjectMissingError(PolicyLoadError):
    """Required policy path verified absent from the immutable commit tree."""


# ---------------------------------------------------------------------------
# Small pure helpers
# ---------------------------------------------------------------------------


def _no_duplicate_pairs(pairs):
    out = {}
    for key, value in pairs:
        if key in out:
            raise ValueError("duplicate JSON key: " + str(key)[:40])
        out[key] = value
    return out


def _reject_constant(value):
    raise ValueError("non-finite JSON constant is not allowed")


def _loads(raw: bytes | str):
    text = raw.decode("utf-8") if isinstance(raw, (bytes, bytearray)) else raw
    return json.loads(text, object_pairs_hook=_no_duplicate_pairs, parse_constant=_reject_constant)


def _is_nonempty_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _is_number(value: Any) -> bool:
    return type(value) in (int, float) and math.isfinite(value)


def _dedup(items):
    return list(dict.fromkeys(items))


def _canonical(name: str, aliases: Mapping[str, str]) -> str:
    return aliases.get(name, name)


def _canonical_list(names, aliases):
    return _dedup([_canonical(n, aliases) for n in (names or [])])


def _normalize_vendor(vendor: Any) -> str:
    if not isinstance(vendor, str):
        return ""
    value = vendor.strip().lower()
    return VENDOR_ALIASES.get(value, value)


def _model_vendor(model: Any) -> str:
    name = str(model or "").strip().lower().rsplit("/", 1)[-1]
    if name.startswith("gpt") and len(name) > 3 and (name[3] in "-_." or name[3].isdigit()):
        return "gpt"
    for prefix, vendor in MODEL_VENDOR_PREFIXES:
        if name.startswith(prefix):
            return vendor
    return ""


KNOWN_VENDOR_KEYS = frozenset({
    "claude", "gpt", "gemini", "grok", "kimi", "glm", "minimax", "deepseek", "meta",
})


def _cli_vendor(value: Any) -> str:
    text = str(value or "").strip().lower().rsplit("/", 1)[-1]
    if text in COMMAND_VENDORS:
        return COMMAND_VENDORS[text]
    normalized = _normalize_vendor(text)
    return normalized if normalized in KNOWN_VENDOR_KEYS else ""


def _executor_vendor(spec: Mapping[str, Any] | None) -> str:
    if not isinstance(spec, Mapping):
        return ""
    explicit = _normalize_vendor(spec.get("vendor"))
    if explicit:
        return explicit
    model_vendor = _model_vendor(spec.get("model"))
    if model_vendor:
        return model_vendor
    via_cli = _cli_vendor(spec.get("cli"))
    if via_cli:
        return via_cli
    argv = spec.get("argv")
    if isinstance(argv, list) and argv:
        via_argv = _cli_vendor(argv[0])
        if via_argv:
            return via_argv
    return _cli_vendor(spec.get("kind"))


def _spec_model_texts(spec: Mapping[str, Any]) -> list[str]:
    """Model values declared on spec.model or argv (--model/--model=/-m/-m=)."""
    values = [str(spec.get("model") or "")]
    argv = spec.get("argv")
    if isinstance(argv, list):
        tokens = [str(item) for item in argv]
        for index, token in enumerate(tokens):
            if token in ("--model", "-m") and index + 1 < len(tokens) and not tokens[index + 1].startswith("-"):
                values.append(tokens[index + 1])
            elif token.startswith("--model="):
                values.append(token.split("=", 1)[1])
            elif token.startswith("-m="):
                values.append(token[3:])
    return [v for v in values if v]


def _norm_model(model: Any, model_aliases: Mapping[str, str] | None = None) -> str:
    text = str(model or "").strip().lower()
    aliases = model_aliases or {}
    seen = {text}
    while text in aliases:
        target = str(aliases[text]).strip().lower()
        if not target or target in seen:
            break
        seen.add(target)
        text = target
    return text


def _is_forbidden_model(model: Any, patterns: tuple[str, ...] = ("opus",)) -> bool:
    text = str(model or "").strip().lower()
    return any(p and str(p).strip().lower() in text for p in patterns)


def _model_banned(model: Any, patterns: tuple[str, ...], model_aliases: Mapping[str, str] | None = None) -> bool:
    raw = str(model or "").strip().lower()
    canonical = _norm_model(raw, model_aliases)
    return _is_forbidden_model(raw, patterns) or (
        canonical != raw and _is_forbidden_model(canonical, patterns)
    )


def _is_opus_spec(spec: Mapping[str, Any], patterns: tuple[str, ...] = ("opus",),
                  model_aliases: Mapping[str, str] | None = None) -> bool:
    return any(_model_banned(value, patterns, model_aliases) for value in _spec_model_texts(spec))


def _validate_model_aliases(raw: Any, label: str) -> dict[str, str]:
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise SelfCheckError(f"{label} 必须是对象（别名模型 → 规范模型）")
    out: dict[str, str] = {}
    for key, value in raw.items():
        if isinstance(key, str) and key.startswith("_"):
            continue
        if not _is_nonempty_str(key) or not _is_nonempty_str(value):
            raise SelfCheckError(f"{label} 的别名和目标模型都必须是非空字符串")
        out[key.strip().lower()] = value.strip().lower()
    return out


def _effort_key(value: Any) -> str:
    text = str(value or "").strip().lower()
    return EFFORT_ALIASES.get(text, EFFORT_ALIASES.get(str(value or "").strip(), text))


def _capability_tier(spec: Mapping[str, Any]) -> str | None:
    tier = spec.get("tier")
    if tier in ("frontier", "balanced", "economy"):
        return tier
    return CAPABILITY_TIERS.get(spec.get("model"))


def _resolve_role_name(role: str, roles: Mapping[str, Any]) -> str:
    if role in roles:
        return role
    mapped = ROLE_ALIASES.get(role, role)
    return mapped if mapped in roles else role


# ---------------------------------------------------------------------------
# Date / timezone-bounded rules
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Bound:
    raw: str
    is_date: bool
    day: dt.date | None
    moment: dt.datetime | None  # aware UTC for instants

    @property
    def start_utc(self) -> dt.datetime:
        if self.is_date:
            return dt.datetime.combine(self.day, dt.time.min, tzinfo=UTC)
        return self.moment


def _parse_iso_moment(text: str) -> dt.datetime:
    match = TIME_RE.match(text)
    if not match:
        raise ValueError(f"时间必须是带时区的 ISO-8601（YYYY-MM-DDTHH:MM[:SS][.f]Z 或 ±HH:MM）：{text!r}")
    year, month, day, hour, minute = (int(match.group(i)) for i in range(1, 6))
    second = int(match.group(6) or "0")
    fraction = (match.group(7) or "")[:6].ljust(6, "0")
    offset = match.group(8)
    if offset != "Z":
        off_match = OFFSET_RE.match(offset)
        if not off_match or int(off_match.group(2)) > 23 or int(off_match.group(3)) > 59:
            raise ValueError(f"时区偏移不合法：{text!r}")
        tz_text = offset
    else:
        tz_text = "+00:00"
    # Build a canonical string accepted by Python 3.9+ fromisoformat alike.
    iso = f"{year:04d}-{month:02d}-{day:02d}T{hour:02d}:{minute:02d}:{second:02d}.{fraction}{tz_text}"
    moment = dt.datetime.fromisoformat(iso)
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"时间缺少时区：{text!r}")
    return moment.astimezone(UTC)


def _parse_bound(value: Any, label: str, rule_id: str) -> _Bound:
    if not isinstance(value, str) or not value.strip():
        raise SelfCheckError(f"规则 {rule_id} 的 {label} 必须是非空日期或带时区 ISO 字符串")
    text = value.strip()
    if DATE_RE.match(text):
        try:
            day = dt.date.fromisoformat(text)
        except ValueError as exc:
            raise SelfCheckError(f"规则 {rule_id} 的 {label} 日期无效：{text!r}") from exc
        return _Bound(text, True, day, None)
    try:
        moment = _parse_iso_moment(text)
    except ValueError as exc:
        raise SelfCheckError(f"规则 {rule_id} 的 {label} 非法（{exc}）") from exc
    return _Bound(text, False, None, moment)


def _bound_end_utc(bound: _Bound) -> dt.datetime:
    if bound.is_date:
        next_day = bound.day + dt.timedelta(days=1)
        return dt.datetime.combine(next_day, dt.time.min, tzinfo=UTC)
    return bound.moment


def _coerce_at(value: Any) -> dt.datetime:
    if isinstance(value, dt.datetime):
        if value.tzinfo is None or value.utcoffset() is None:
            raise PolicyError("at 必须带时区")
        return value.astimezone(UTC)
    if isinstance(value, dt.date):
        return dt.datetime.combine(value, dt.time.min, tzinfo=UTC)
    if isinstance(value, str):
        text = value.strip()
        if DATE_RE.match(text):
            return dt.datetime.combine(dt.date.fromisoformat(text), dt.time.min, tzinfo=UTC)
        return _parse_iso_moment(text)
    raise PolicyError("at / at_utc 必须是带时区的 ISO 字符串或 datetime")


def _rule_active(rule: Mapping[str, Any], at: dt.datetime) -> bool:
    if at < rule["_since_ts"]:
        return False
    until_ts = rule.get("_until_ts")
    return until_ts is None or at < until_ts


def _rule_matches_role(rule: Mapping[str, Any], role: str) -> bool:
    return "*" in rule["roles"] or role in rule["roles"]


def _is_hard_rule(rule: Mapping[str, Any]) -> bool:
    return bool(rule.get("hard")) or rule.get("id") == OWNER_NOD_RULE_ID


# ---------------------------------------------------------------------------
# Policy structure validation & normalization
# ---------------------------------------------------------------------------


def _clean_subdir(subdir: str) -> str:
    if not isinstance(subdir, str) or not subdir.strip():
        raise PolicyLoadError("ANPAI_DISPATCH_POLICY_SUBDIR 必须是非空相对路径")
    text = subdir.strip().strip("/")
    parts = text.split("/")
    for part in parts:
        if not SUBDIR_SEGMENT_RE.match(part) or part in (".", ".."):
            raise PolicyLoadError("策略子目录包含非法路径段")
    return "/".join(parts)


def _clean_ref(ref: str) -> str:
    if not isinstance(ref, str) or not ref.strip():
        raise PolicyLoadError("策略 ref 必须是非空字符串")
    text = ref.strip()
    refspec = text if text.startswith("refs/") else f"refs/heads/{text}"
    if (not REF_NAME_RE.match(refspec) or ".." in refspec or "//" in refspec
            or refspec.endswith(("/", ".lock")) or ":" in refspec or "\\" in refspec):
        raise PolicyLoadError("策略 ref 格式不合法")
    return refspec


def _validate_aliases(routing: Mapping[str, Any]) -> dict[str, str]:
    executors = routing.get("executors")
    raw = routing.get("executor_aliases") or {}
    if not isinstance(raw, Mapping):
        raise SelfCheckError("routing.json 的 executor_aliases 必须是对象")
    aliases: dict[str, str] = {}
    for key, target in raw.items():
        if isinstance(key, str) and key.startswith("_"):
            continue
        if not _is_nonempty_str(key) or not _is_nonempty_str(target):
            raise SelfCheckError("executor_aliases 的别名和目标都必须是非空字符串")
        if key in executors:
            raise SelfCheckError(f"executor_aliases 的别名与现有执行者同名：{key}")
        if target not in executors:
            raise SelfCheckError(f"executor_aliases 指向不存在的执行者：{key} → {target}")
        aliases[key] = target
    return aliases


def _check_unknown_hard_keys(rule: Mapping[str, Any], rule_id: str) -> None:
    for key in rule:
        if not isinstance(key, str):
            raise SelfCheckError(f"规则 {rule_id} 含非字符串键")
        if key in RULE_KNOWN_KEYS or key.startswith("_"):
            continue
        lowered = key.lower()
        if lowered.startswith(HARD_FORBIDDEN_PREFIXES):
            raise SelfCheckError(f"规则 {rule_id} 含无法识别的硬限制字段 {key}（宁停不放）")
        # Other unknown keys (weight_v2, notes, future ordering hints) are ignored.


def _validate_string_list(value: Any, label: str, rule_id: str, allow_none: bool = False) -> list[str] | None:
    if value is None and allow_none:
        return None
    if not isinstance(value, list) or any(not _is_nonempty_str(item) for item in value):
        raise SelfCheckError(f"规则 {rule_id} 的 {label} 必须是非空字符串数组")
    return list(value)


def _normalize_rules(raw_rules: Any, label: str, roles: Mapping[str, Any],
                     executors: Mapping[str, Any], aliases: Mapping[str, str]) -> list[dict]:
    if not isinstance(raw_rules, list):
        raise SelfCheckError(f"{label} 必须是规则数组")
    normalized: list[dict] = []
    seen_ids: set[str] = set()
    for raw in raw_rules:
        if not isinstance(raw, Mapping):
            raise SelfCheckError(f"{label} 的每条规则必须是对象")
        rule_id = raw.get("id")
        if not _is_nonempty_str(rule_id):
            raise SelfCheckError(f"{label} 的规则必须有非空字符串 id")
        rule_id = rule_id.strip()
        if rule_id in seen_ids:
            raise SelfCheckError(f"{label} 的规则 id 重复：{rule_id}")
        seen_ids.add(rule_id)
        _check_unknown_hard_keys(raw, rule_id)

        roles_raw = _validate_string_list(raw.get("roles"), "roles", rule_id)
        if not roles_raw:
            raise SelfCheckError(f"规则 {rule_id} 的 roles 不能为空")
        canon_roles = _dedup(roles_raw)
        for role_name in canon_roles:
            if role_name != "*" and role_name not in roles:
                raise SelfCheckError(f"规则 {rule_id} 引用了 routing.json 中不存在的角色：{role_name}")

        if "since" not in raw:
            raise SelfCheckError(f"规则 {rule_id} 缺少 since")
        since = _parse_bound(raw.get("since"), "since", rule_id)
        until = None
        if raw.get("until") is not None:
            until = _parse_bound(raw.get("until"), "until", rule_id)
        if until is not None:
            if since.is_date and until.is_date:
                if until.day < since.day:
                    raise SelfCheckError(f"规则 {rule_id} 的 until 早于 since")
            elif _bound_end_utc(until) <= since.start_utc:
                raise SelfCheckError(f"规则 {rule_id} 的 until 必须晚于 since 生效时刻")

        hard = raw.get("hard", False)
        if not isinstance(hard, bool):
            raise SelfCheckError(f"规则 {rule_id} 的 hard 必须是布尔值")
        quote = raw.get("owner_quote", "")
        if quote is not None and not isinstance(quote, str):
            raise SelfCheckError(f"规则 {rule_id} 的 owner_quote 必须是字符串")

        lists: dict[str, list[str] | None] = {}
        for key in RULE_LIST_FIELDS:
            if key == "roles":
                lists[key] = canon_roles
                continue
            values = _validate_string_list(raw.get(key, []), key, rule_id)
            canon = _canonical_list(values, aliases)
            for executor_name in canon:
                if executor_name not in executors:
                    raise SelfCheckError(
                        f"规则 {rule_id} 的 {key} 引用了 routing.json 中不存在的执行者：{executor_name}"
                    )
            lists[key] = canon
        primary = raw.get("primary")
        overflow = raw.get("overflow")
        primary_list = _validate_string_list(primary, "primary", rule_id, allow_none=True)
        overflow_list = _validate_string_list(overflow, "overflow", rule_id, allow_none=True)
        canon_primary = _canonical_list(primary_list, aliases) if primary_list is not None else None
        canon_overflow = _canonical_list(overflow_list, aliases) if overflow_list is not None else None
        for field_name, values in (("primary", canon_primary), ("overflow", canon_overflow)):
            for executor_name in values or []:
                if executor_name not in executors:
                    raise SelfCheckError(
                        f"规则 {rule_id} 的 {field_name} 引用了不存在的执行者：{executor_name}"
                    )

        disable_set = set(lists["disable"])
        for other in ("add", "prefer", "demote"):
            clash = sorted(disable_set & set(lists[other]))
            if clash:
                raise SelfCheckError(
                    f"规则 {rule_id} 的执行者 {', '.join(clash)} 同时在 disable 与 {other}，语义冲突"
                )

        until_ts = _bound_end_utc(until) if until is not None else None
        normalized.append({
            "id": rule_id,
            "since": since.raw,
            "until": until.raw if until is not None else None,
            "hard": hard,
            "owner_quote": quote or "",
            "roles": canon_roles,
            "primary": canon_primary,
            "overflow": canon_overflow,
            "add": lists["add"],
            "prefer": lists["prefer"],
            "demote": lists["demote"],
            "disable": lists["disable"],
            "_since_ts": since.start_utc,
            "_until_ts": until_ts,
        })
    return normalized


def _merge_routing_config(config: Mapping[str, Any] | None) -> dict:
    raw = config if isinstance(config, Mapping) else {}
    if config is not None and not isinstance(config, Mapping):
        raise SelfCheckError("dispatch-config.json 顶层必须是对象")
    routing_raw = raw.get("routing", {})
    if routing_raw is None:
        routing_raw = {}
    if not isinstance(routing_raw, Mapping):
        raise SelfCheckError("dispatch-config.json 的 routing 必须是对象")
    merged_routing = dict(DEFAULT_ROUTING_CONFIG)
    for key, value in routing_raw.items():
        if isinstance(key, str) and key.startswith("_"):
            continue
        if key == "enabled":
            if not isinstance(value, bool):
                raise SelfCheckError("config.routing.enabled 必须是布尔值")
            merged_routing[key] = value
        elif key in ("laptop_cpu_pct", "laptop_mem_pct", "mac_cpu_pct", "mac_mem_pct"):
            if not _is_number(value) or not 0 < value <= 100:
                raise SelfCheckError(f"config.routing.{key} 必须在 (0, 100] 范围内，当前为 {value!r}")
            merged_routing[key] = value
        elif key == "max_slots":
            if not _is_number(value) or value < 1:
                raise SelfCheckError(f"config.routing.max_slots 必须 >= 1，当前为 {value!r}")
            merged_routing[key] = value
        elif key in ("stale_after_s", "avg_window_s"):
            if not _is_number(value) or value <= 0:
                raise SelfCheckError(f"config.routing.{key} 必须 > 0，当前为 {value!r}")
            merged_routing[key] = value
        else:
            merged_routing[key] = copy.deepcopy(value)

    patterns_raw = raw.get("forbidden_model_patterns", routing_raw.get("forbidden_model_patterns"))
    patterns = ["opus"]
    if patterns_raw is not None:
        if not isinstance(patterns_raw, list) or any(not _is_nonempty_str(p) for p in patterns_raw):
            raise SelfCheckError("forbidden_model_patterns 必须是非空字符串数组")
        for item in patterns_raw:
            lowered = item.strip().lower()
            if lowered not in patterns:
                patterns.append(lowered)

    merged = copy.deepcopy(dict(raw))
    merged["routing"] = merged_routing
    merged["forbidden_model_patterns"] = patterns
    merged["model_aliases"] = _validate_model_aliases(raw.get("model_aliases"), "config.model_aliases")
    return merged


def validate_policy(routing: Any, owner_rules: Any, project_rules: Any,
                    config: Any = None) -> tuple[dict, dict, dict, dict]:
    """Validate raw policy dicts and return immutable-by-convention normalized copies.

    Raises SelfCheckError on any structural, reference, date, or unknown hard-ban
    problem. Never mutates caller arguments.
    """
    if not isinstance(routing, Mapping):
        raise SelfCheckError("routing.json 顶层必须是对象")
    roles_raw = routing.get("roles")
    executors_raw = routing.get("executors")
    if not isinstance(roles_raw, Mapping) or not roles_raw:
        raise SelfCheckError("routing.json 必须包含非空 roles 对象")
    if not isinstance(executors_raw, Mapping) or not executors_raw:
        raise SelfCheckError("routing.json 必须包含非空 executors 对象")

    for name, spec in executors_raw.items():
        if not _is_nonempty_str(name):
            raise SelfCheckError("executors 的执行者名必须是非空字符串")
        if not isinstance(spec, Mapping) or not _is_nonempty_str(spec.get("model")):
            raise SelfCheckError(f"执行者 {name} 必须声明非空 model")
        if "effort" in spec and spec["effort"] is not None and not _is_nonempty_str(spec["effort"]):
            raise SelfCheckError(f"执行者 {name} 的 effort 必须是非空字符串")
        if "vendor" in spec and spec["vendor"] is not None and not isinstance(spec["vendor"], str):
            raise SelfCheckError(f"执行者 {name} 的 vendor 必须是字符串")
        if "cooldown_group" in spec and spec["cooldown_group"] is not None \
                and not _is_nonempty_str(spec["cooldown_group"]):
            raise SelfCheckError(f"执行者 {name} 的 cooldown_group 必须是非空字符串")
        if "argv" in spec and spec["argv"] is not None:
            if not isinstance(spec["argv"], list) or any(not isinstance(t, str) for t in spec["argv"]):
                raise SelfCheckError(f"执行者 {name} 的 argv 必须是字符串数组")

    aliases = _validate_aliases(routing)
    norm_routing = copy.deepcopy(dict(routing))
    norm_roles: dict[str, dict] = {}
    for role_name, role_cfg in roles_raw.items():
        if not _is_nonempty_str(role_name) or not isinstance(role_cfg, Mapping):
            raise SelfCheckError("roles 的键必须是非空字符串、值必须是对象")
        strategy = role_cfg.get("strategy", "fallback")
        if strategy not in ("rotate", "fallback"):
            raise SelfCheckError(f"角色 {role_name} 的 strategy 必须是 rotate 或 fallback")
        item: dict[str, Any] = dict(role_cfg)
        item["strategy"] = strategy
        for key in ("primary", "overflow", "last_resort", "author_rule_only"):
            default: Any = [] if key != "primary" else role_cfg.get("executors", [])
            values = role_cfg.get(key, default)
            if values is None and key != "primary":
                values = []
            if not isinstance(values, list) or any(not _is_nonempty_str(v) for v in values):
                raise SelfCheckError(f"角色 {role_name} 的 {key} 必须是字符串数组")
            canon = _canonical_list(values, aliases)
            for executor_name in canon:
                if executor_name not in executors_raw:
                    raise SelfCheckError(
                        f"角色 {role_name} 的 {key} 引用了不存在的执行者：{executor_name}"
                    )
            item[key] = canon
        if "capability_tier" in item and item["capability_tier"] is not None \
                and item["capability_tier"] not in ("frontier", "balanced", "economy"):
            raise SelfCheckError(f"角色 {role_name} 的 capability_tier 无效")
        norm_roles[role_name] = item
    norm_routing["roles"] = norm_roles
    norm_routing["executors"] = copy.deepcopy(dict(executors_raw))

    raw_author_rules = norm_routing.get("review_author_rules") or {}
    if not isinstance(raw_author_rules, Mapping):
        raise SelfCheckError("routing.json 的 review_author_rules 必须是对象")
    norm_author_rules: dict[str, str] = {}
    for key, reviewer in raw_author_rules.items():
        if isinstance(key, str) and key.startswith("_"):
            continue
        if not _is_nonempty_str(key) or not _is_nonempty_str(reviewer):
            raise SelfCheckError("review_author_rules 的键和评审执行者必须是非空字符串")
        if key.startswith("role:") and not key[5:].strip():
            raise SelfCheckError(f"review_author_rules 的 role 键为空：{key}")
        if key.startswith("vendor:") and not key[7:].strip():
            raise SelfCheckError(f"review_author_rules 的 vendor 键为空：{key}")
        target = _canonical(reviewer.strip(), aliases)
        if target not in executors_raw:
            raise SelfCheckError(f"review_author_rules 引用了不存在的执行者：{reviewer}")
        norm_author_rules[key.strip()] = target
    norm_routing["review_author_rules"] = norm_author_rules
    norm_routing["executor_aliases"] = dict(aliases)

    raw_global = owner_rules.get("rules") if isinstance(owner_rules, Mapping) else owner_rules
    if isinstance(owner_rules, Mapping) and "rules" not in owner_rules:
        raise SelfCheckError("owner-rules.json 必须是带 rules 数组的对象")
    global_rules = _normalize_rules(raw_global, "owner-rules.json", roles_raw, executors_raw, aliases)

    if project_rules is None:
        project_rules = {"projects": {}}
    if not isinstance(project_rules, Mapping):
        raise SelfCheckError("project-rules.json 顶层必须是对象")
    projects_raw = project_rules.get("projects", {})
    if not isinstance(projects_raw, Mapping):
        raise SelfCheckError("project-rules.json 的 projects 必须是对象")
    norm_projects: dict[str, dict] = {}
    for key, entry in projects_raw.items():
        if not _is_nonempty_str(key) or not isinstance(entry, Mapping):
            raise SelfCheckError("project-rules.json 的项目键必须是非空字符串、项目值必须是对象")
        p_rules = _normalize_rules(entry.get("rules", []), f"项目 {key} 的 rules",
                                   roles_raw, executors_raw, aliases)
        norm_entry = copy.deepcopy(dict(entry))
        norm_entry["rules"] = p_rules
        if "match" in entry:
            match = entry["match"]
            if not isinstance(match, Mapping) or not isinstance(match.get("paths", []), list):
                raise SelfCheckError(f"项目 {key} 的 match.paths 格式不正确")
        norm_projects[key] = norm_entry

    merged_config = _merge_routing_config(config)
    routing_aliases = _validate_model_aliases(routing.get("model_aliases"), "routing.json model_aliases")
    merged_config["model_aliases"] = {**routing_aliases, **merged_config.get("model_aliases", {})}
    return (
        norm_routing,
        {"rules": global_rules},
        {"projects": norm_projects},
        merged_config,
    )


# ---------------------------------------------------------------------------
# Pure candidate ordering
# ---------------------------------------------------------------------------


def _cooldown_state(executors: Mapping[str, Any], aliases: Mapping[str, str],
                    cooldowns: Any, at: dt.datetime) -> tuple[set[str], list[dict]]:
    """Expand active group/executor cooldown records into executor names + report."""
    group_members: dict[str, list[str]] = {}
    for name, spec in executors.items():
        group = spec.get("cooldown_group")
        if isinstance(group, str) and group:
            group_members.setdefault(group, []).append(name)

    records: list[tuple[str, Any, str]] = []
    if isinstance(cooldowns, Mapping):
        for key, value in cooldowns.items():
            if isinstance(value, Mapping):
                until = value.get("until", value.get("until_utc"))
                reason = value.get("reason") or "cooldown"
                group = value.get("group")
                if isinstance(group, str) and group:
                    records.append(("group:" + group, until, str(reason)))
                else:
                    records.append((str(key), until, str(reason)))
            else:
                records.append((str(key), value, "cooldown"))
    elif isinstance(cooldowns, list):
        for item in cooldowns:
            if isinstance(item, Mapping):
                key = item.get("executor_name") or item.get("name") or (
                    "group:" + str(item.get("group")) if item.get("group") else ""
                )
                until = item.get("until", item.get("until_utc"))
                records.append((str(key), until, str(item.get("reason") or "cooldown")))

    cooling_names: set[str] = set()
    # executor_name -> (latest_until, reason)
    report_by_executor: dict[str, tuple[dt.datetime, str]] = {}
    for key, until_raw, reason in records:
        try:
            until_dt = _coerce_at(until_raw)
        except (PolicyError, ValueError):
            continue
        if until_dt <= at:
            continue
        affected: list[str] = []
        if key.startswith("group:"):
            affected = list(group_members.get(key[6:], []))
        elif key in group_members and key not in executors:
            affected = list(group_members[key])
        else:
            canonical = _canonical(key, aliases)
            if canonical in executors:
                affected = [canonical]
        for name in affected:
            cooling_names.add(name)
            prev = report_by_executor.get(name)
            if prev is None or until_dt > prev[0]:
                report_by_executor[name] = (until_dt, reason)

    report: list[dict] = []
    for name in executors:
        if name in report_by_executor and len(report) < 128:
            until_dt, reason = report_by_executor[name]
            until_text = until_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
            report.append({"executor_name": name[:128], "until_utc": until_text, "reason": reason[:512]})
    return cooling_names, report


def _owner_role_lists(role_cfg: Mapping[str, Any], rules: list[dict]) -> tuple[dict, set | None, list[str]]:
    selected = dict(role_cfg)
    selected["primary"] = list(role_cfg.get("primary") or [])
    selected["overflow"] = list(role_cfg.get("overflow") or [])
    replaced = False
    replacement_overflow: set[str] | None = None
    applied: list[str] = []
    for rule in rules:
        primary, overflow = rule.get("primary"), rule.get("overflow")
        if primary is None and overflow is None:
            continue
        before = (list(selected["primary"]), list(selected["overflow"]))
        if not replaced:
            replaced = True
            replacement_overflow = set(selected["overflow"])
        if primary is not None:
            selected["primary"] = list(primary)
        if overflow is not None:
            selected["overflow"] = list(overflow)
            replacement_overflow = set(overflow)
        if (selected["primary"], selected["overflow"]) != before:
            applied.append(rule["id"])
    added = False
    for rule in rules:
        primary = list(selected.get("primary") or [])
        joined = [n for n in rule.get("add") or [] if n not in primary]
        if not joined:
            continue
        added = True
        selected["primary"] = primary + joined
        selected["overflow"] = [n for n in selected.get("overflow") or [] if n not in joined]
        if replacement_overflow is not None:
            replacement_overflow -= set(joined)
        applied.append(rule["id"])
    if not replaced and not added:
        return dict(role_cfg, primary=list(role_cfg.get("primary") or []),
                    overflow=list(role_cfg.get("overflow") or [])), None, []
    return selected, replacement_overflow, applied


def _base_candidates(selected: Mapping[str, Any], cooling_names: set[str],
                     executors: Mapping[str, Any]) -> list[str]:
    primary = [e for e in selected.get("primary") or []
               if e in executors and e not in cooling_names]
    if selected.get("strategy") == "rotate":
        # No ledger history is available to a pure read-only plugin; listed order is
        # the deterministic tie-free baseline (attempted bots are filtered at mapping).
        primary = list(primary)
    overflow = [e for e in selected.get("overflow") or []
                if e in executors and e not in cooling_names]
    names = _dedup(primary + overflow)
    want = selected.get("capability_tier")
    if want:
        names = [n for n in names if _capability_tier(executors[n]) == want]
    return names


def _roles_only_ok(name: str, spec: Mapping[str, Any], role: str) -> bool:
    allowed = spec.get("roles_only")
    return not isinstance(allowed, list) or role in allowed


def _capability_ok(name: str, spec: Mapping[str, Any], selected: Mapping[str, Any]) -> bool:
    want = selected.get("capability_tier")
    return not want or _capability_tier(spec) == want


def _apply_owner_rules(names: list[str], rules: list[dict], selected: Mapping[str, Any],
                       cooling_names: set[str], executors: Mapping[str, Any]) -> tuple[list[str], list[str]]:
    want = selected.get("capability_tier")
    result = list(names)
    applied: list[str] = []
    for rule in rules:
        before = list(result)
        result = [n for n in result if n not in set(rule["disable"])]
        prefer: list[str] = []
        for n in rule["prefer"]:
            if n in prefer:
                continue
            if n in result:
                prefer.append(n)
            elif (n in executors and n not in cooling_names
                  and (not want or _capability_tier(executors[n]) == want)):
                prefer.append(n)
        if prefer:
            prefer_set = set(prefer)
            result = prefer + [n for n in result if n not in prefer_set]
        if rule["demote"]:
            demote = [n for n in rule["demote"] if n in result]
            demote_set = set(demote)
            result = [n for n in result if n not in demote_set] + demote
        if result != before:
            applied.append(rule["id"])
    return result, applied


def _layered_role_lists(role_cfg: Mapping[str, Any], global_rules: list[dict],
                        project_rules: list[dict]) -> list[tuple[dict, list[dict]]]:
    selected, _, _ = _owner_role_lists(role_cfg, global_rules)
    layers = [(selected, global_rules)]
    if project_rules:
        proj_selected, _, _ = _owner_role_lists(selected, project_rules)
        layers.append((proj_selected, project_rules))
        hard_rules = [r for r in global_rules if _is_hard_rule(r)]
        if hard_rules:
            hard_selected, _, _ = _owner_role_lists(proj_selected, hard_rules)
            layers.append((hard_selected, hard_rules))
    return layers


def _layered_candidates(layers: list[tuple[dict, list[dict]]], cooling_names: set[str],
                        executors: Mapping[str, Any], invited: str, held: set[str]) -> tuple[list[str], list[str]]:
    result: list[str] = []
    global_applied: list[str] = []
    for index, (selected_in, rules) in enumerate(layers):
        selected = dict(selected_in)
        listed = list(selected.get("primary") or []) + list(selected.get("overflow") or [])
        if invited and invited in held and invited not in listed:
            selected["overflow"] = list(selected.get("overflow") or []) + [invited]
        if index == 0:
            result = _base_candidates(selected, cooling_names, executors)
        elif any(r.get("primary") is not None for r in rules):
            names = _base_candidates(selected, cooling_names, executors)
            if not any(r.get("overflow") is not None for r in rules):
                primary = set(selected.get("primary") or [])
                names = [n for n in names if n in primary or n in result or n == invited]
            result = names
        elif any(r.get("overflow") is not None or r.get("add") for r in rules):
            names = _base_candidates(selected, cooling_names, executors)
            added = {n for r in rules for n in (r.get("add") or [])}
            old = layers[index - 1][0].get("overflow", [])
            old_set = set(old)
            result = [n for n in result if n not in old_set or n not in added]
            if any(r.get("overflow") is not None for r in rules):
                result = [n for n in result if n not in old_set]
                added.update(selected.get("overflow", []))
            for pos, name in enumerate(names):
                if name in added and name not in result:
                    result.insert(pos, name)
        result, applied = _apply_owner_rules(result, rules, selected, cooling_names, executors)
        if index == 0:
            global_applied = applied
    return result, global_applied


def _match_review_author(routing: Mapping[str, Any], review_author: Mapping[str, Any]) -> tuple[str, str]:
    author_role = review_author.get("role")
    author_model = str(review_author.get("model") or "").strip().lower()
    author_vendor = _normalize_vendor(review_author.get("vendor")) or _model_vendor(review_author.get("model"))
    table = routing.get("review_author_rules") or {}
    for key, reviewer in table.items():
        if key.startswith("role:"):
            if author_role == key[5:]:
                return reviewer, key
        elif key.startswith("vendor:"):
            if _normalize_vendor(key[7:]) == author_vendor and author_vendor:
                return reviewer, key
        elif author_model and key.strip().lower() == author_model:
            return reviewer, key
    return "", ""


def _protected_global_bans(global_rules: list[dict]) -> set[str]:
    """Global bans that project rules may never lift.

    Later explicit global rules may lift an earlier *ordinary* disable, matching
    independent dispatch's last-rule-wins rule; hard rule disables are never lifted
    by ordinary rules, and project rules never lift any surviving global disable.
    """
    hard_bans = {n for r in global_rules if _is_hard_rule(r) for n in (r.get("disable") or [])}
    last_disabled: dict[str, int] = {}
    last_enabled: dict[str, int] = {}
    for index, rule in enumerate(global_rules):
        if _is_hard_rule(rule):
            continue
        for name in rule.get("disable") or []:
            last_disabled[name] = index
        reinclude = set(rule.get("add") or []) | set(rule.get("prefer") or [])
        if rule.get("primary") is not None:
            reinclude.update(rule["primary"])
        if rule.get("overflow") is not None:
            reinclude.update(rule["overflow"])
        for name in reinclude:
            if name not in (rule.get("disable") or []):
                last_enabled[name] = index
    ordinary_bans = {
        name for name, idx in last_disabled.items() if last_enabled.get(name, -1) < idx
    }
    return hard_bans | ordinary_bans


def _recommend(routing: Mapping[str, Any], owner_rules: Mapping[str, Any],
               project_rules: Mapping[str, Any], *, role: str, project_key: str | None,
               at: dt.datetime, mode: str, review_author: Mapping[str, Any] | None,
               cooling_names: set[str], patterns: tuple[str, ...],
               model_aliases: Mapping[str, str] | None = None) -> tuple[list[str], dict]:
    model_aliases = model_aliases or {}
    roles = routing["roles"]
    executors = routing["executors"]
    resolved_role = _resolve_role_name(role, roles)
    is_review = isinstance(review_author, Mapping) and (mode == "review" or resolved_role == "review")
    author_vendor = ""
    if is_review:
        author_vendor = (_normalize_vendor(review_author.get("vendor"))
                         or _model_vendor(review_author.get("model")))

    info: dict[str, Any] = {
        "resolved_role": resolved_role,
        "role_known": resolved_role in roles,
        "role_admission_open": False,
        "role_admission_reason": "",
        "is_review": is_review,
        "author_vendor": author_vendor,
        "invited": "",
        "invited_eligible": "",
        "author_rule_key": "",
        "warnings": [],
        "cooldowns": [],
    }
    if resolved_role not in roles:
        reason = f"角色 {role} 未在 routing.json 的 roles 准入范围内"
        info["role_admission_reason"] = reason
        info["warnings"].append(reason + "，插件无法给出候选")
        return [], info

    invited = ""
    author_rule_key = ""
    if is_review:
        invited, author_rule_key = _match_review_author(routing, review_author)
    info["invited"] = invited
    info["author_rule_key"] = author_rule_key

    global_active = [r for r in owner_rules["rules"]
                     if _rule_matches_role(r, resolved_role) and _rule_active(r, at)]
    project_entry = None
    if isinstance(project_key, str) and project_key:
        project_entry = project_rules["projects"].get(project_key)
        if project_entry is None:
            info["warnings"].append(f"项目 {project_key} 未在 project-rules.json 中登记，仅应用全局规则")
    project_active = []
    if project_entry is not None:
        project_active = [r for r in project_entry["rules"]
                          if _rule_matches_role(r, resolved_role) and _rule_active(r, at)]

    protected_global = _protected_global_bans(global_active)
    role_cfg = roles[resolved_role]
    held_list = _dedup(list(role_cfg.get("author_rule_only") or [])
                       + list(role_cfg.get("last_resort") or []))
    held_set = set(held_list)
    last_resort_list = list(role_cfg.get("last_resort") or [])

    opus_names = {n for n, spec in executors.items() if _is_opus_spec(spec, patterns, model_aliases)}
    protected_for_project = protected_global | opus_names
    filtered_project_rules: list[dict] = []
    for rule in project_active:
        copy_rule = dict(rule)
        for key in ("primary", "overflow", "add", "prefer"):
            values = copy_rule.get(key)
            if values is None:
                continue
            removed = [n for n in values if n in protected_for_project]
            if removed:
                kept = [n for n in values if n not in protected_for_project]
                copy_rule[key] = kept
                info["warnings"].append(
                    f"项目规则 {rule['id']} 的 {key} 试图引用全局禁令或 Opus 禁用的执行者 "
                    f"{', '.join(removed[:4])}，已忽略且不放开禁令"
                )
        filtered_project_rules.append(copy_rule)

    layers = _layered_role_lists(role_cfg, global_active, filtered_project_rules)
    result, _ = _layered_candidates(layers, cooling_names, executors, invited, held_set)

    active_project_disable = {n for r in filtered_project_rules for n in (r.get("disable") or [])}
    all_disable = protected_global | active_project_disable

    def spec_admits_role(name: str) -> bool:
        """Role/definition admission independent of cooling, attempt history, or rotation."""
        spec = executors.get(name)
        if spec is None:
            return False
        if name in protected_global or name in active_project_disable:
            return False
        if _is_opus_spec(spec, patterns, model_aliases):
            return False
        if not _roles_only_ok(name, spec, resolved_role):
            return False
        if not _capability_ok(name, spec, role_cfg):
            return False
        if resolved_role in ("code", "code-hard") and spec.get("can_run_commands") is False:
            return False
        return True

    def base_eligible(name: str) -> bool:
        return name not in cooling_names and spec_admits_role(name)

    final_selected = layers[-1][0] if layers else role_cfg
    raw_admission_pool = _dedup(
        list(final_selected.get("primary") or []) + list(final_selected.get("overflow") or [])
    )
    if not raw_admission_pool:
        raw_admission_pool = list(last_resort_list)
    admission_pool = [n for n in raw_admission_pool if spec_admits_role(n)]
    role_closed_flag = bool(
        role_cfg.get("enabled") is False or role_cfg.get("closed") is True
        or role_cfg.get("disabled") is True
    )
    if role_closed_flag:
        info["role_admission_open"] = False
        info["role_admission_reason"] = f"角色 {role} 已被策略显式关闭（enabled=false/closed），点名与自动派工均暂停"
    elif not admission_pool:
        info["role_admission_open"] = False
        info["role_admission_reason"] = (
            f"角色 {role} 的策略准入名单为空或全部命中禁用/角色限制，角色已关闭，点名也不放行"
        )
    else:
        info["role_admission_open"] = True
        info["role_admission_reason"] = ""
    if not info["role_admission_open"]:
        # Normal path and pinned path share the exact same role-admission gate.
        info["protected_global_bans"] = protected_global
        info["active_disable_names"] = all_disable
        info["hard_disable_names"] = {
            n for r in global_active if _is_hard_rule(r) for n in (r.get("disable") or [])
        }
        info["active_rule_ids"] = [r["id"] for r in global_active] + [r["id"] for r in project_active]
        return [], info

    result = [n for n in result
              if base_eligible(n)
              and (n == invited or n not in held_set)
              and not (n in active_project_disable and n != invited)]

    invited_ok = False
    if invited and invited in executors and base_eligible(invited) and invited not in active_project_disable:
        invited_ok = True
        info["invited_eligible"] = invited
        result = [invited] + [n for n in result if n != invited]

    for name in last_resort_list:
        if name in result or name in all_disable:
            continue
        if base_eligible(name):
            result.append(name)

    result = _dedup(result)

    if is_review and author_vendor:
        last_resort_non_invited = {n for n in last_resort_list if n != (invited if invited_ok else "")}

        def review_key(name: str):
            vendor = _executor_vendor(executors[name])
            if vendor and vendor != author_vendor:
                vendor_rank = 0
            elif not vendor:
                vendor_rank = 1
            else:
                vendor_rank = 2
            pinned_rule = 0 if (invited_ok and name == invited) else 1
            return (pinned_rule, vendor_rank, 1 if name in last_resort_non_invited else 0)

        result = sorted(result, key=review_key)

    info["protected_global_bans"] = protected_global
    info["active_disable_names"] = all_disable
    info["hard_disable_names"] = {
        n for r in global_active if _is_hard_rule(r) for n in (r.get("disable") or [])
    }
    info["active_rule_ids"] = [r["id"] for r in global_active] + [r["id"] for r in project_active]
    return result, info


def recommend_executors(routing: Mapping[str, Any], owner_rules: Mapping[str, Any],
                        project_rules: Mapping[str, Any] | None, config: Mapping[str, Any] | None = None,
                        *, role: str, project_key: str | None = None, at: Any = None,
                        mode: str = "normal", review_author: Mapping[str, Any] | None = None,
                        cooldowns: Any = None) -> list[str]:
    """Pure policy executor-name order (before mapping to host bot candidates)."""
    norm_r, norm_o, norm_p, merged_c = validate_policy(routing, owner_rules, project_rules, config)
    at_dt = _coerce_at(at) if at is not None else dt.datetime.now(UTC)
    aliases = norm_r.get("executor_aliases") or {}
    patterns = tuple(merged_c.get("forbidden_model_patterns") or ["opus"])
    cooling_names, _ = _cooldown_state(norm_r["executors"], aliases, cooldowns, at_dt)
    names, _ = _recommend(
        norm_r, norm_o, norm_p, role=role, project_key=project_key, at=at_dt,
        mode=mode, review_author=review_author, cooling_names=cooling_names, patterns=patterns,
        model_aliases=merged_c.get("model_aliases") or {},
    )
    return names


# ---------------------------------------------------------------------------
# Pure dual-host routing (7 scenarios)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HostRouteDecision:
    recommended_host: str
    route_reason: str
    decision: str = "allow"
    pause_reason: str | None = None
    warnings: tuple[str, ...] = ()

    @property
    def host(self) -> str:
        return self.recommended_host

    def __getitem__(self, key: str) -> Any:
        if key == "host":
            return self.recommended_host
        return getattr(self, key)

    def to_dict(self) -> dict:
        return {
            "recommended_host": self.recommended_host,
            "route_reason": self.route_reason,
            "decision": self.decision,
            "pause_reason": self.pause_reason,
            "warnings": list(self.warnings),
        }


def _snap_field(snap: Any, key: str, default: Any = None) -> Any:
    if isinstance(snap, Mapping):
        return snap.get(key, default)
    if snap is None:
        return default
    return getattr(snap, key, default)


def _routing_thresholds(config: Mapping[str, Any] | None) -> dict:
    merged = dict(DEFAULT_ROUTING_CONFIG)
    if isinstance(config, Mapping):
        nested = config.get("routing")
        source = nested if isinstance(nested, Mapping) else config
        for key in DEFAULT_ROUTING_CONFIG:
            if key in source and (_is_number(source[key]) or key == "enabled"):
                merged[key] = source[key]
    return merged


def route_host(host_metrics: Mapping[str, Any] | None = None,
               macos_only: bool | None = None, pinned_host: str | None = None,
               config: Mapping[str, Any] | None = None, *,
               mac: Any = None, laptop: Any = None,
               metrics_available: bool | None = None,
               pinned_executor: Mapping[str, Any] | None = None) -> HostRouteDecision:
    """Pure 7-scenario dual-host router. Never reads files or mutates inputs.

    Scenarios: default_laptop, laptop_high, laptop_offline, macos_only, mac_high,
    resume_pinned, metrics_unavailable. Recommended host is always mac or laptop
    (contract requires non-null); on metrics_unavailable Mac is the conservative
    fallback target and ``decision`` is pause when Mac load cannot be verified.
    """
    if pinned_host is None and isinstance(pinned_executor, Mapping):
        pin_h = pinned_executor.get("host")
        if pin_h in ("mac", "laptop"):
            pinned_host = pin_h
    cfg = _routing_thresholds(config)
    stale_after = float(cfg["stale_after_s"])
    l_cpu_line = float(cfg["laptop_cpu_pct"])
    l_mem_line = float(cfg["laptop_mem_pct"])
    m_cpu_line = float(cfg["mac_cpu_pct"])
    m_mem_line = float(cfg["mac_mem_pct"])

    if isinstance(host_metrics, Mapping):
        if mac is None:
            mac = host_metrics.get("mac")
        if laptop is None:
            laptop = host_metrics.get("laptop")
        if macos_only is None and "macos_only" in host_metrics:
            macos_only = bool(host_metrics.get("macos_only"))
        if pinned_host is None and host_metrics.get("pinned_host") in ("mac", "laptop"):
            pinned_host = host_metrics.get("pinned_host")
        if metrics_available is None:
            metrics_available = host_metrics.get("metrics_available", True)
    elif host_metrics is not None and (mac is None and laptop is None):
        mac = _snap_field(host_metrics, "mac")
        laptop = _snap_field(host_metrics, "laptop")
    if macos_only is None:
        macos_only = False
    if metrics_available is None:
        metrics_available = True if (host_metrics is not None or mac is not None or laptop is not None) else False
    metrics_flag = metrics_available if isinstance(metrics_available, bool) else bool(metrics_available)

    l_cpu = _snap_field(laptop, "cpu_pct")
    l_mem = _snap_field(laptop, "mem_pct")
    l_age = _snap_field(laptop, "age_s")
    l_samples_raw = _snap_field(laptop, "samples")
    l_samples = l_samples_raw if _is_number(l_samples_raw) else (
        1 if l_cpu is not None and l_mem is not None else 0
    )
    l_net = _snap_field(laptop, "net_ok", False)
    l_slots = _snap_field(laptop, "slots_used", 0)
    l_slots_max = _snap_field(laptop, "slots_max")
    l_cpu_v = l_cpu if _is_number(l_cpu) else None
    l_mem_v = l_mem if _is_number(l_mem) else None
    l_age_v = l_age if _is_number(l_age) else None

    laptop_sample_ok = (
        laptop is not None and l_samples > 0 and l_cpu_v is not None and l_mem_v is not None
    )
    laptop_fresh = laptop_sample_ok and l_age_v is not None and 0 <= l_age_v <= stale_after
    laptop_online = bool(laptop_fresh and l_net is True)
    laptop_disconnected = bool(
        laptop is not None and (l_net is False or (l_age_v is not None and l_age_v > stale_after))
    )

    m_cpu = _snap_field(mac, "cpu_pct")
    m_mem = _snap_field(mac, "mem_pct")
    m_age = _snap_field(mac, "age_s")
    m_samples_raw = _snap_field(mac, "samples")
    m_samples = m_samples_raw if _is_number(m_samples_raw) else (
        1 if m_cpu is not None and m_mem is not None else 0
    )
    m_cpu_v = m_cpu if _is_number(m_cpu) else None
    m_mem_v = m_mem if _is_number(m_mem) else None
    m_age_v = m_age if _is_number(m_age) else None
    mac_valid = bool(
        mac is not None and m_samples > 0 and m_cpu_v is not None and m_mem_v is not None
        and (m_age_v is None or m_age_v <= stale_after)
    )

    def over_thresholds(cpu_v, mem_v, cpu_line, mem_line) -> list[str]:
        reasons: list[str] = []
        if cpu_v is not None and cpu_v >= cpu_line:
            reasons.append(f"CPU {cpu_v:g}% ≥ {cpu_line:g}%")
        if mem_v is not None and mem_v >= mem_line:
            reasons.append(f"内存 {mem_v:g}% ≥ {mem_line:g}%")
        return reasons

    def laptop_high_reasons() -> list[str]:
        reasons = over_thresholds(l_cpu_v, l_mem_v, l_cpu_line, l_mem_line)
        slots_value = l_slots if _is_number(l_slots) else 0
        max_limit = float(cfg["max_slots"])
        full = slots_value >= max_limit
        if _is_number(l_slots_max) and l_slots_max > 0 and slots_value >= l_slots_max:
            full = True
        if full:
            limit_text = l_slots_max if (_is_number(l_slots_max) and l_slots_max > 0) else max_limit
            reasons.append(f"槽位已满 {slots_value:g}/{limit_text:g}")
        return reasons

    def mac_high_reasons() -> list[str]:
        return over_thresholds(m_cpu_v, m_mem_v, m_cpu_line, m_mem_line)

    def pause(reason: str, route_reason: str, host: str, extra_warnings=()) -> HostRouteDecision:
        clean = pause_reason_trim(reason)
        return HostRouteDecision(host, route_reason, "pause", clean, tuple(extra_warnings))

    def land_on_mac(target_reason: str, extra_warnings=()) -> HostRouteDecision:
        if not mac_valid:
            if target_reason == "metrics_unavailable":
                text = "缺少笔记本与 Mac 的有效负载样本，无法核实负载，暂停本单"
            else:
                text = f"新单目标转 Mac（{target_reason}），但 Mac 缺少有效负载样本，无法核实负载，暂停本单"
            return pause(text, "metrics_unavailable", "mac", extra_warnings)
        m_high = mac_high_reasons()
        if m_high:
            text = f"Mac 负载超线（{'，'.join(m_high)}），暂停本单等待负载回落"
            return pause(text, "mac_high", "mac", extra_warnings)
        return HostRouteDecision("mac", target_reason, "allow", None, tuple(extra_warnings))

    # ⑥ 续派 / 点名钉回原机：绝不静默换机。
    if pinned_host in ("mac", "laptop"):
        if pinned_host == "laptop":
            if not laptop_online:
                return pause(
                    "续派原机为笔记本，但笔记本离线、采样超时（>30s）或缺少有效样本；"
                    "已钉在原机等待恢复，绝不静默换机",
                    "resume_pinned", "laptop",
                    ("原笔记本离线或采样超时，续派不漂移",),
                )
            l_high = laptop_high_reasons()
            if l_high:
                return pause(
                    f"原机笔记本负载超线（{'，'.join(l_high)}），续派在原机暂停，不静默换机",
                    "resume_pinned", "laptop",
                )
            return HostRouteDecision("laptop", "resume_pinned", "allow", None, ())
        if not mac_valid:
            return pause("Mac 缺少有效负载样本，无法核实原机负载，续派暂停", "metrics_unavailable", "mac")
        m_high = mac_high_reasons()
        if m_high:
            return pause(f"Mac 负载超线（{'，'.join(m_high)}），原机续派暂停等待负载回落", "mac_high", "mac")
        return HostRouteDecision("mac", "resume_pinned", "allow", None, ())

    # ④ 本机专属模型（macos_only / GPT）直指 Mac，仍过 Mac 负载安全阀。
    if macos_only:
        return land_on_mac("macos_only")

    # ⑦ 采集整体不可用或笔记本无有效样本但非明确断线：保守缺样守卫，绝不自动建议笔记本。
    if not metrics_flag:
        return land_on_mac("metrics_unavailable", ("资源采样整体不可用，保守不派笔记本",))

    if laptop_online:
        l_high = laptop_high_reasons()
        if not l_high:
            return HostRouteDecision("laptop", "default_laptop", "allow", None, ())
        return land_on_mac("laptop_high", (f"笔记本{'，'.join(l_high)}，新单转 Mac",))

    if laptop_disconnected:
        return land_on_mac("laptop_offline", ("笔记本离线或采样超时（>30s），新单转 Mac",))

    return land_on_mac("metrics_unavailable", ("笔记本缺少有效负载样本，保守不自动派笔记本",))


def pause_reason_trim(text: str | None) -> str | None:
    if text is None:
        return None
    return str(text)[:256]


# ---------------------------------------------------------------------------
# Built-in fixed self-check
# ---------------------------------------------------------------------------


def _check(condition: bool, problems: list[str], message: str) -> None:
    if not condition:
        problems.append(message)


def self_check(routing: Any, owner_rules: Any = None, project_rules: Any = None,
               config: Any = None) -> list[str]:
    """Run structural validation plus built-in fixed samples.

    Returns a list of problem descriptions; an empty list means PASS.
    Pure and deterministic: never reads external files or mutates inputs.
    Also accepts a PolicySnapshot or a bundle dict as the first argument.
    """
    if owner_rules is None and isinstance(routing, PolicySnapshot):
        snap = routing
        routing, owner_rules, project_rules, config = (
            snap.routing, snap.owner_rules, snap.project_rules, snap.config,
        )
    elif owner_rules is None and isinstance(routing, Mapping) and "routing" in routing \
            and "owner_rules" in routing:
        bundle = routing
        routing = bundle["routing"]
        owner_rules = bundle["owner_rules"]
        project_rules = bundle.get("project_rules", {"projects": {}})
        config = bundle.get("config", config)
    try:
        norm_r, norm_o, norm_p, merged_c = validate_policy(routing, owner_rules, project_rules, config)
    except Exception as exc:  # validation error is a self-check failure, never a crash
        return [f"策略结构/引用/日期自检失败：{str(exc)[:240]}"]
    return _fixed_sample_checks(norm_r, norm_o, norm_p, merged_c)


def _fixed_sample_checks(norm_r: dict, norm_o: dict, norm_p: dict, merged_c: dict) -> list[str]:
    """Fixed sample checks on an ALREADY validated, normalized policy bundle."""
    problems: list[str] = []
    fixed_at = dt.datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)

    # 1) Date and timezone rules: closed calendar day + [since, until) instants.
    try:
        date_rule = {
            "id": "selfcheck-date", "roles": ["*"], "since": "2026-12-20",
            "until": "2026-12-20", "_since_ts": dt.datetime(2026, 12, 20, tzinfo=UTC),
            "_until_ts": dt.datetime(2026, 12, 21, tzinfo=UTC),
        }
        _check(_rule_active(date_rule, dt.datetime(2026, 12, 20, 23, 59, 59, tzinfo=UTC)),
               problems, "日期 until 闭区间边界自检失败")
        _check(not _rule_active(date_rule, dt.datetime(2026, 12, 21, 0, 0, 0, tzinfo=UTC)),
               problems, "日期 until 次日失效自检失败")
        iso_rule = {
            "since": "2026-12-20T08:00:00+08:00", "until": "2026-12-20T17:00:00+08:00",
        }
        parsed = _normalize_rules([{
            **iso_rule, "id": "selfcheck-iso", "roles": ["*"], "prefer": [],
        }], "selfcheck", {"code": {}}, {"e": {"model": "m"}}, {})
        # roles ["*"] is allowed without being a concrete routing role.
        _check(len(parsed) == 1, problems, "ISO 规则解析自检失败")
        sample_rule = parsed[0]
        _check(not _rule_active(sample_rule, dt.datetime(2026, 12, 19, 23, 59, 59, tzinfo=UTC)),
               problems, "带时区 ISO since 起点前不应生效")
        _check(_rule_active(sample_rule, dt.datetime(2026, 12, 20, 0, 0, 0, tzinfo=UTC)),
               problems, "带时区 ISO since 起点（跨时区同一瞬间）应生效")
        _check(not _rule_active(sample_rule, dt.datetime(2026, 12, 20, 9, 0, 0, tzinfo=UTC)),
               problems, "带时区 ISO until 到点（左闭右开）应立即失效")
        try:
            _parse_bound("2026-12-20T08:00:00", "since", "selfcheck-naive")
        except SelfCheckError:
            pass
        else:
            problems.append("无时区 ISO 时间戳未被拒绝")
    except Exception as exc:
        problems.append(f"日期/时区固定样例自检异常：{str(exc)[:160]}")

    # 2) Model-level Opus ban cannot be opened by ordinary or project rules.
    patterns = tuple(merged_c.get("forbidden_model_patterns") or ["opus"])
    try:
        probe_routing = {
            "roles": {
                "code": {"strategy": "fallback", "primary": ["probe-opus", "probe-safe"], "overflow": []},
            },
            "executors": {
                "probe-opus": {"model": "claude-opus-selfcheck", "effort": "high"},
                "probe-safe": {"model": "deepseek-selfcheck", "effort": "high"},
            },
        }
        probe_owner = {"rules": [{
            "id": "probe-prefer-opus", "since": "2020-01-01", "until": None,
            "roles": ["code"], "primary": ["probe-opus", "probe-safe"],
            "prefer": ["probe-opus"], "add": ["probe-opus"], "hard": False,
        }]}
        probe_project = {"projects": {"probe": {"rules": [{
            "id": "probe-project-opus", "since": "2020-01-01", "until": None,
            "roles": ["code"], "primary": ["probe-opus", "probe-safe"],
            "prefer": ["probe-opus"], "add": ["probe-opus"],
        }]}}}
        got = recommend_executors(probe_routing, probe_owner, probe_project, {},
                                  role="code", project_key="probe", at=fixed_at)
        _check("probe-opus" not in got and "probe-safe" in got, problems,
               "模型级 Opus 硬禁令被普通/项目规则放开")

        # Hidden Opus via argv flags (--model / --model= / -m / -m=) must also be caught.
        for hidden_argv in (
            ["run", "--model", "claude-opus-hidden"], ["run", "--model=claude-opus-hidden"],
            ["run", "-m", "claude-opus-hidden"], ["run", "-m=claude-opus-hidden"],
        ):
            hp_routing = {
                "roles": {"code": {"strategy": "fallback", "primary": ["hp-opus", "hp-safe"], "overflow": []}},
                "executors": {
                    "hp-opus": {"model": "looks-normal", "argv": hidden_argv},
                    "hp-safe": {"model": "deepseek-safe", "argv": ["run", "-m", "deepseek-safe"]},
                },
            }
            hp_got = recommend_executors(hp_routing, {"rules": []}, {"projects": {}}, {},
                                         role="code", at=fixed_at)
            _check("hp-opus" not in hp_got and "hp-safe" in hp_got, problems,
                   f"argv 隐藏 Opus 未被拦截：{hidden_argv}")

        real_opus = [n for n, spec in norm_r["executors"].items() if _is_opus_spec(spec, patterns)]
        if real_opus:
            real_probe_owner = {"rules": [{
                "id": "probe-real-opus", "since": "2020-01-01", "until": None,
                "roles": ["*"], "prefer": real_opus, "add": real_opus,
            }]}
            # validate_policy checks refs; "*" and real executor names are valid.
            real_probe_norm_o = {"rules": _normalize_rules(
                real_probe_owner["rules"], "selfcheck-opus", norm_r["roles"],
                norm_r["executors"], norm_r.get("executor_aliases") or {},
            )}
            got_real = _recommend(
                norm_r, real_probe_norm_o, norm_p, role="code", project_key=None,
                at=fixed_at, mode="normal", review_author=None, cooling_names=set(),
                patterns=patterns, model_aliases=merged_c.get("model_aliases") or {},
            )[0]
            leaked = [n for n in real_opus if n in got_real]
            _check(not leaked, problems, f"策略内 Opus 执行者被普通规则拉进自动候选：{leaked}")
    except Exception as exc:
        problems.append(f"Opus 硬禁令固定样例自检异常：{str(exc)[:160]}")

    # 3) Project rules never bypass surviving global disable bans.
    try:
        ban_probe_owner = {"rules": [{
            "id": "probe-global-ban", "since": "2020-01-01", "until": None,
            "roles": ["code"], "disable": ["exec-b"],
        }]}
        # Use a standalone tiny fixture independent of real executor names.
        mini_r = {
            "roles": {"code": {"strategy": "fallback", "primary": ["exec-a", "exec-b"], "overflow": []}},
            "executors": {"exec-a": {"model": "m-a"}, "exec-b": {"model": "m-b"}},
        }
        ban_got = recommend_executors(
            mini_r, ban_probe_owner,
            {"projects": {"p": {"rules": [{
                "id": "probe-project-lift", "since": "2020-01-01", "until": None,
                "roles": ["code"], "primary": ["exec-b", "exec-a"], "prefer": ["exec-b"],
            }]}}},
            {}, role="code", project_key="p", at=fixed_at,
        )
        _check("exec-b" not in ban_got and ban_got[:1] == ["exec-a"], problems,
               "项目规则绕过全局禁用禁令自检失败")
    except Exception as exc:
        problems.append(f"全局禁令防绕过固定样例自检异常：{str(exc)[:160]}")

    # 4) Threshold range validation + seven scenarios using the PENDING config values.
    try:
        rcfg = merged_c["routing"]
        for k in ("laptop_cpu_pct", "laptop_mem_pct", "mac_cpu_pct", "mac_mem_pct"):
            _check(_is_number(rcfg.get(k)) and 0 < rcfg[k] <= 100, problems,
                   f"自检配置阈值越界：routing.{k} 必须在 (0, 100] 内")
        _check(_is_number(rcfg.get("max_slots")) and rcfg["max_slots"] >= 1, problems,
               "自检配置阈值越界：routing.max_slots 必须 >= 1")
        _check(_is_number(rcfg.get("stale_after_s")) and rcfg["stale_after_s"] > 0, problems,
               "自检配置阈值越界：routing.stale_after_s 必须 > 0")
    except Exception as exc:
        problems.append(f"配置阈值自检异常：{str(exc)[:120]}")
        return problems[:64]

    l_cpu = float(rcfg["laptop_cpu_pct"])
    l_mem = float(rcfg["laptop_mem_pct"])
    m_cpu = float(rcfg["mac_cpu_pct"])
    m_mem = float(rcfg["mac_mem_pct"])
    stale = float(rcfg["stale_after_s"])
    healthy_mac = {"cpu_pct": m_cpu * 0.5, "mem_pct": m_mem * 0.5, "samples": 6, "age_s": stale * 0.5,
                   "net_ok": True, "slots_used": 0, "slots_max": 3}
    healthy_laptop = {"cpu_pct": l_cpu * 0.5, "mem_pct": l_mem * 0.5, "samples": 6, "age_s": stale * 0.5,
                      "net_ok": True, "slots_used": 0, "slots_max": 3}
    high_laptop = dict(healthy_laptop, cpu_pct=l_cpu)
    high_mac = dict(healthy_mac, cpu_pct=m_cpu)
    offline_laptop = dict(healthy_laptop, net_ok=False)
    route_cases = [
        ("default_laptop", dict(mac=healthy_mac, laptop=healthy_laptop),
         "allow", "laptop", "default_laptop"),
        ("laptop_high", dict(mac=healthy_mac, laptop=high_laptop),
         "allow", "mac", "laptop_high"),
        ("laptop_offline", dict(mac=healthy_mac, laptop=offline_laptop),
         "allow", "mac", "laptop_offline"),
        ("macos_only", dict(mac=healthy_mac, laptop=healthy_laptop, macos_only=True),
         "allow", "mac", "macos_only"),
        ("mac_high", dict(mac=high_mac, laptop=high_laptop),
         "pause", "mac", "mac_high"),
        ("resume_pinned", dict(mac=healthy_mac, laptop=healthy_laptop, pinned_host="laptop"),
         "allow", "laptop", "resume_pinned"),
        ("metrics_unavailable", dict(mac=None, laptop=None, metrics_available=True),
         "pause", "mac", "metrics_unavailable"),
    ]
    for label, kwargs, exp_decision, exp_host, exp_reason in route_cases:
        try:
            r = route_host(config=merged_c, **kwargs)
            _check(r.decision == exp_decision and r.recommended_host == exp_host
                   and r.route_reason == exp_reason, problems,
                   f"7 场景选机自检失败（使用待切换配置）：{label} → {r.to_dict()}")
            if label == "mac_high":
                _check(bool(r.pause_reason and r.pause_reason.startswith("Mac 负载超线")), problems,
                       "mac_high 暂停原因格式不正确")
        except Exception as exc:
            problems.append(f"7 场景选机自检异常（{label}）：{str(exc)[:120]}")

    # Pinned offline laptop must never drift to Mac (using pending thresholds too).
    try:
        rp = route_host(dict(mac=healthy_mac, laptop=offline_laptop),
                        pinned_host="laptop", config=merged_c)
        _check(rp.decision == "pause" and rp.recommended_host == "laptop", problems,
               "续派钉回原笔记本离线时发生静默换机")
    except Exception as exc:
        problems.append(f"续派钉回自检异常：{str(exc)[:120]}")

    return problems[:64]


# ---------------------------------------------------------------------------
# Immutable policy state & read-only hot-swap adapter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PolicySnapshot:
    policy_version: str
    routing: dict
    owner_rules: dict
    project_rules: dict
    config: dict


class PolicyAdapter:
    """Read-only policy adapter with atomic, self-checked hot switching.

    Sources (explicit constructor args win over ``env``):
    - ``snapshot_dir`` / ``ANPAI_DISPATCH_POLICY_DIR``: snapshot directory read directly.
    - ``repo`` / ``ANPAI_DISPATCH_POLICY_REPO``: git repo read only from committed
      ``refs/heads/<ref>`` (default ``main``) via ``git rev-parse`` + ``git show``.
      ``ANPAI_DISPATCH_POLICY_SUBDIR`` defaults to ``skills/dispatch``.
    """

    def __init__(self, repo: str | os.PathLike | None = None, subdir: str | None = None,
                 ref: str | None = None, snapshot_dir: str | os.PathLike | None = None,
                 *, policy_dir: str | os.PathLike | None = None,
                 source_dir: str | os.PathLike | None = None,
                 env: Mapping[str, str] | None = None, git_budget_s: float = 0.38):
        environ = env if env is not None else os.environ
        snap_arg = snapshot_dir if snapshot_dir is not None else (
            policy_dir if policy_dir is not None else source_dir
        )
        repo_arg = repo
        subdir_arg = subdir if subdir is not None else environ.get("ANPAI_DISPATCH_POLICY_SUBDIR")
        subdir_explicit = subdir is not None or bool(environ.get("ANPAI_DISPATCH_POLICY_SUBDIR"))
        if snap_arg is None and repo_arg is None:
            snap_env = environ.get("ANPAI_DISPATCH_POLICY_DIR")
            repo_env = environ.get("ANPAI_DISPATCH_POLICY_REPO")
            bridge_env = environ.get("ANPAI_DISPATCH_POLICY_PATH")
            if snap_env:
                snap_arg = snap_env
            elif repo_env:
                repo_arg = repo_env
            elif bridge_env:
                # Bridge for PluginHost(plugin_env=...): U2 only forwards absolute
                # ANPAI_DISPATCH_*_PATH variables. Never inspect worktree policy JSON
                # files to choose source or subdir: only git metadata / path type here;
                # git subdir is resolved from the committed tree via git cat-file.
                bp = Path(bridge_env).expanduser()
                if bp.is_file():
                    snap_arg = str(bp.parent)
                elif (bp / ".git").exists() or (bp / "HEAD").is_file():
                    repo_arg = str(bp)
                else:
                    snap_arg = str(bp / subdir_arg) if subdir_explicit and subdir_arg else str(bp)
        self.repo = Path(repo_arg).expanduser() if repo_arg else None
        self.snapshot_dir = Path(snap_arg).expanduser() if snap_arg is not None else None
        self._subdir_explicit = subdir_explicit
        if subdir_arg == "" and subdir_explicit:
            self.subdir = ""
        else:
            self.subdir = _clean_subdir(subdir_arg or DEFAULT_SUBDIR)
        self.ref = _clean_ref(ref or environ.get("ANPAI_DISPATCH_POLICY_REF") or DEFAULT_REF)
        self.git_budget_s = max(0.05, float(git_budget_s))

        self._lock = threading.RLock()
        self._subdir_cache: dict[str, str] = {}
        self._snapshot: PolicySnapshot | None = None
        self._last_attempt_token: str | None = None
        self._last_attempt_ok = True
        self._last_error: str | None = None
        self.last_error: str | None = None

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "PolicyAdapter":
        return cls(env=env)

    def _git_env(self) -> dict[str, str]:
        return {
            "PATH": os.environ.get("PATH") or os.defpath,
            "LANG": "C.UTF-8",
            "LC_ALL": "C",
            "GIT_OPTIONAL_LOCKS": "0",
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull,
        }

    def _run_git(self, args: list[str], deadline: float) -> bytes:
        remaining = deadline - time.monotonic()
        if remaining <= 0.01:
            raise _TransientLoadError("读取 git 策略超出单次时间预算（下次请求重试）")
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.repo), *args],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._git_env(),
                timeout=remaining,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise _TransientLoadError(f"git 只读命令执行异常：{type(exc).__name__}") from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise PolicyLoadError(err[:200] or f"git {args[0]} 返回非零退出码")
        return proc.stdout

    def _git_tree_path_exists(self, sha: str, relpath: str, deadline: float) -> bool:
        """Check presence in the COMMITTED tree via `git cat-file -e <sha>:<path>`."""
        remaining = deadline - time.monotonic()
        if remaining <= 0.01:
            raise _TransientLoadError("git cat-file 超出单次时间预算（下次请求重试）")
        try:
            proc = subprocess.run(
                ["git", "-C", str(self.repo), "cat-file", "-e", f"{sha}:{relpath}"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self._git_env(),
                timeout=remaining,
                check=False,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise _TransientLoadError(f"git cat-file 执行异常：{type(exc).__name__}") from exc
        if proc.returncode == 0:
            return True
        err = proc.stderr.decode("utf-8", errors="replace")
        if "does not exist" in err or "exists on disk" in err or "Not a valid object name" in err:
            return False
        raise _TransientLoadError("git cat-file 未能确认路径状态（临时仓库/IO 错误，下次重试）")

    def _effective_git_subdir(self, sha: str, deadline: float) -> str:
        """Resolve subdir purely from commit <sha> tree objects (never worktree files)."""
        if self._subdir_explicit:
            return self.subdir
        cached = self._subdir_cache.get(sha)
        if cached is not None:
            return cached
        candidate = self.subdir or DEFAULT_SUBDIR
        candidate_rel = f"{candidate}/routing.json" if candidate else "routing.json"
        if self._git_tree_path_exists(sha, candidate_rel, deadline):
            chosen = candidate
        elif self._git_tree_path_exists(sha, "routing.json", deadline):
            chosen = ""
        else:
            chosen = candidate
        if len(self._subdir_cache) >= 16:
            oldest = next(iter(self._subdir_cache))
            del self._subdir_cache[oldest]
        self._subdir_cache[sha] = chosen
        return chosen

    def _git_head_sha(self, deadline: float) -> str:
        out = self._run_git(["rev-parse", self.ref], deadline).decode("ascii", errors="strict").strip()
        if not HEX_SHA_RE.match(out):
            raise PolicyLoadError("git rev-parse 返回的不是提交 SHA")
        return out

    def _git_file_bytes(self, sha: str, filename: str, subdir: str, deadline: float) -> bytes | None:
        relpath = f"{subdir}/{filename}" if subdir else filename
        try:
            return self._run_git(["show", f"{sha}:{relpath}"], deadline)
        except _TransientLoadError:
            raise
        except PolicyLoadError as exc:
            exists = self._git_tree_path_exists(sha, relpath, deadline)
            if not exists:
                if filename in REQUIRED_FILENAMES:
                    raise _GitObjectMissingError(f"已提交树中缺少必需策略文件 {filename}") from exc
                return None
            # Object exists in commit tree but blob read failed: treat as transient IO.
            raise _TransientLoadError(f"已提交策略文件 {filename} 读取失败，下次请求重试") from exc

    def _snapshot_files_bytes(self) -> dict[str, bytes | None]:
        assert self.snapshot_dir is not None
        out: dict[str, bytes | None] = {}
        for filename in POLICY_FILENAMES:
            path = self.snapshot_dir / filename
            try:
                data = path.read_bytes()
            except FileNotFoundError:
                if filename in REQUIRED_FILENAMES:
                    raise _TransientLoadError(f"快照目录暂缺文件 {filename}（可能正在更新，下次重试）") from None
                out[filename] = None
                continue
            except OSError as exc:
                raise _TransientLoadError(f"读取快照文件 {filename} 失败：{type(exc).__name__}") from exc
            if len(data) > 8 * 1024 * 1024:
                raise PolicyLoadError(f"快照文件 {filename} 过大")
            out[filename] = data
        return out

    @staticmethod
    def _snapshot_fingerprint(blobs: Mapping[str, bytes | None]) -> str:
        hasher = hashlib.sha256()
        for filename in POLICY_FILENAMES:
            data = blobs.get(filename)
            hasher.update(filename.encode("utf-8") + b"\0")
            if data is None:
                hasher.update(b"<absent>\0")
            else:
                hasher.update(hashlib.sha256(data).digest())
        return hasher.hexdigest()

    def _git_policy_blobs(self, sha: str, subdir: str, deadline: float) -> dict[str, bytes | None]:
        """Fetch the four committed policy blobs in parallel within ONE shared deadline."""
        with ThreadPoolExecutor(max_workers=len(POLICY_FILENAMES)) as pool:
            futures = {
                name: pool.submit(self._git_file_bytes, sha, name, subdir, deadline)
                for name in POLICY_FILENAMES
            }
            return {name: futures[name].result() for name in POLICY_FILENAMES}

    @staticmethod
    def _build_snapshot(version: str, blobs: Mapping[str, bytes | None]) -> PolicySnapshot:
        try:
            routing_raw = _loads(blobs["routing.json"])
            owner_raw = _loads(blobs["owner-rules.json"])
            project_raw = _loads(blobs["project-rules.json"]) if blobs.get("project-rules.json") is not None else {"projects": {}}
            config_raw = _loads(blobs["dispatch-config.json"]) if blobs.get("dispatch-config.json") is not None else {}
        except (ValueError, UnicodeDecodeError, TypeError) as exc:
            raise SelfCheckError(f"策略 JSON 解析失败：{str(exc)[:160]}") from exc

        norm_r, norm_o, norm_p, merged_c = validate_policy(routing_raw, owner_raw, project_raw, config_raw)
        problems = _fixed_sample_checks(norm_r, norm_o, norm_p, merged_c)
        if problems:
            raise SelfCheckError("自检未通过：" + "；".join(problems[:3])[:360])
        return PolicySnapshot(version, norm_r, norm_o, norm_p, merged_c)

    def refresh_with_status(self) -> tuple[PolicySnapshot | None, str | None]:
        """Under self._lock: check source, self-check candidate, atomically swap inside lock.

        Returns (active_verified_snapshot_or_None, reload_error_or_None) computed
        together under the lock so callers never read mismatched pair fields.
        Only deterministic content/self-check failures are cached by source token;
        transient timeouts/IO/busy-snapshot errors leave no failed-token cache entry
        and are retried on the next request while retaining the last verified tuple.
        """
        with self._lock:
            token: str | None = None
            try:
                if self.snapshot_dir is not None:
                    candidate: PolicySnapshot | None = None
                    for _attempt in range(2):
                        b1 = self._snapshot_files_bytes()
                        b2 = self._snapshot_files_bytes()
                        if b1 != b2:
                            # Files are being replaced mid-read; never mix two reads.
                            continue
                        attempt_token = self._snapshot_fingerprint(b1)
                        if self._snapshot is not None and self._snapshot.policy_version == attempt_token:
                            self._last_attempt_token = attempt_token
                            self._last_attempt_ok = True
                            self._last_error = None
                            self.last_error = None
                            return self._snapshot, None
                        if attempt_token == self._last_attempt_token and not self._last_attempt_ok:
                            self.last_error = self._last_error
                            return self._snapshot, self._last_error
                        token = attempt_token
                        cand = self._build_snapshot(token, b1)
                        # Re-verify on-disk bytes after parse + self-check: refuse torn mix.
                        if self._snapshot_files_bytes() != b1:
                            continue
                        candidate = cand
                        break
                    if candidate is None or token is None:
                        raise _TransientLoadError(
                            "快照目录文件在读取/自检期间持续变化，已拒绝混版并保留上一已验证版本"
                        )
                elif self.repo is not None:
                    deadline = time.monotonic() + self.git_budget_s
                    token = self._git_head_sha(deadline)
                    if self._snapshot is not None and self._snapshot.policy_version == token:
                        self._last_attempt_token = token
                        self._last_attempt_ok = True
                        self._last_error = None
                        self.last_error = None
                        return self._snapshot, None
                    if token == self._last_attempt_token and not self._last_attempt_ok:
                        # Cached ONLY for deterministic content/self-check failure.
                        self.last_error = self._last_error
                        return self._snapshot, self._last_error
                    subdir = self._effective_git_subdir(token, deadline)
                    blobs = self._git_policy_blobs(token, subdir, deadline)
                    candidate = self._build_snapshot(token, blobs)
                else:
                    raise PolicyLoadError(
                        "未配置策略来源（请设置 ANPAI_DISPATCH_POLICY_REPO 或 ANPAI_DISPATCH_POLICY_DIR）"
                    )
            except (SelfCheckError, _GitObjectMissingError) as exc:
                message = (str(exc)[:360] or type(exc).__name__)
                if token is not None:
                    self._last_attempt_token = token
                    self._last_attempt_ok = False
                    self._last_error = message
                self.last_error = message
                # Retain previous verified snapshot untouched.
                return self._snapshot, message
            except Exception as exc:
                # Transient timeout / IO / git / busy-snapshot or unexpected errors:
                # never mark this SHA/fingerprint as failed-cached; next request retries.
                message = str(exc)[:360] or type(exc).__name__
                self._last_attempt_token = None
                self.last_error = message
                return self._snapshot, message

            # Atomic reference swap strictly inside self._lock.
            self._snapshot = candidate
            self._last_attempt_token = token
            self._last_attempt_ok = True
            self._last_error = None
            self.last_error = None
            return self._snapshot, None

    def refresh(self) -> PolicySnapshot | None:
        """Refresh and return the active verified snapshot (kept on failed update)."""
        return self.refresh_with_status()[0]

    @property
    def policy_version(self) -> str:
        snap = self.refresh()
        return snap.policy_version if snap is not None else UNVERIFIED_VERSION

    def current_snapshot(self) -> PolicySnapshot | None:
        return self.refresh()

    def self_check(self, snapshot: PolicySnapshot | None = None) -> list[str]:
        """Self-check a snapshot (default: currently active verified snapshot).

        Returns problem strings; ``[]`` means pass. If no version has ever been
        verified, returns a non-empty list describing the failure.
        """
        if snapshot is not None:
            return self_check(snapshot)
        snap, error = self.refresh_with_status()
        if snap is None:
            return [error or self.last_error or "当前没有已通过自检的已验证策略版本"]
        return self_check(snap)

    def advise(self, params: Mapping[str, Any], *, cooldowns: Any = None) -> dict:
        """Compute a pure JSON DispatchAdviseResult from one consistent policy tuple."""
        if not isinstance(params, Mapping):
            raise PolicyError("dispatch.advise 参数必须是对象")
        request_id = params.get("request_id")
        if not _is_nonempty_str(request_id):
            raise PolicyError("request_id 必须是非空字符串")
        role = params.get("role")
        if not _is_nonempty_str(role):
            raise PolicyError("role 必须是非空字符串")
        role_out = role[:64]
        project_key = params.get("project_key")
        mode = params.get("mode", "normal")
        candidates = params.get("candidates")
        if not isinstance(candidates, list):
            raise PolicyError("candidates 必须是数组")
        attempted = params.get("attempted") or []
        if not isinstance(attempted, list):
            raise PolicyError("attempted 必须是数组")
        review_author = params.get("review_author")
        pinned_executor = params.get("pinned_executor")
        host_metrics = params.get("host_metrics")
        rework_rounds = params.get("rework_rounds", 0)
        if type(rework_rounds) is not int or rework_rounds < 0 or rework_rounds > 1000:
            raise PolicyError("rework_rounds 必须是 0..1000 的整数")
        at_raw = params.get("at_utc")
        if isinstance(at_raw, str):
            if not AT_UTC_RE.match(at_raw):
                raise PolicyError("at_utc 必须是 UTC Z 格式的 ISO 时间")
            at_dt = _coerce_at(at_raw)
        else:
            at_dt = _coerce_at(at_raw)

        rework_notice = None
        if rework_rounds >= 2:
            rework_notice = (
                f"观察期提示：同一改动已累计 {rework_rounds} 轮有效打回（≥2 轮），"
                "建议先复盘根因或调整方案；观察期内仅提示，不改变候选排序、不阻断派工。"
            )[:512]

        # Captured ONCE atomically under lock; used for the entire request below.
        snap, reload_error = self.refresh_with_status()

        if snap is None:
            warn_text = (
                "派工策略从未通过自检加载，已进入告警暂停态，拒绝给出派工建议"
                + (f"：{reload_error}" if reload_error else "")
            )
            return self._result(
                request_id=str(request_id)[:128], policy_version=UNVERIFIED_VERSION,
                decision="pause",
                pause_reason="派工策略自检未通过且无可用的已验证版本，已进入告警暂停态",
                ranked=[], unregistered_models=[], cooldowns=[],
                rework_notice=rework_notice, warnings=[warn_text],
            )

        patterns = tuple(snap.config.get("forbidden_model_patterns") or ["opus"])
        model_aliases = snap.config.get("model_aliases") or {}
        aliases = snap.routing.get("executor_aliases") or {}
        cooling_names, cooldown_items = _cooldown_state(
            snap.routing["executors"], aliases, cooldowns, at_dt,
        )
        ordered_names, info = _recommend(
            snap.routing, snap.owner_rules, snap.project_rules,
            role=role, project_key=project_key if isinstance(project_key, str) or project_key is None else None,
            at=at_dt, mode=mode if isinstance(mode, str) else "normal",
            review_author=review_author if isinstance(review_author, Mapping) else None,
            cooling_names=cooling_names, patterns=patterns, model_aliases=model_aliases,
        )
        warnings: list[str] = list(info["warnings"])
        if reload_error:
            warnings.insert(
                0,
                f"派工策略热更新自检失败，已保留上一已验证版本（{snap.policy_version[:16]}）并告警：{reload_error}",
            )

        attempted_set = {str(item) for item in attempted if isinstance(item, str)}

        # Build candidate pool once; bot_ids returned in ranked are strictly a subset
        # of input candidates with no duplicates (host contract guarantee).
        input_pool: list[dict] = []
        seen_input_bots: set[str] = set()
        for raw_c in candidates:
            if not isinstance(raw_c, Mapping):
                raise PolicyError("candidates 元素必须是对象")
            bot_id = raw_c.get("bot_id")
            model = raw_c.get("model")
            effort = raw_c.get("effort")
            cli = raw_c.get("cli")
            role_type = raw_c.get("role_type")
            for field_name, value in (("bot_id", bot_id), ("model", model), ("effort", effort),
                                      ("cli", cli), ("role_type", role_type)):
                if not _is_nonempty_str(value) or len(value) > 128:
                    raise PolicyError(f"candidates.{field_name} 必须是 1..128 字符的字符串")
            if bot_id in seen_input_bots:
                continue
            seen_input_bots.add(bot_id)
            input_pool.append(dict(raw_c))

        ranked: list[dict] = []
        ranked_meta: list[dict] = []
        unregistered: list[dict] = []
        unreg_keys: set[tuple[str, str]] = set()
        used_bot_ids: set[str] = set()

        executors_map = snap.routing["executors"]
        exec_name_lower = {n.lower(): n for n in executors_map}
        alias_lower = {str(k).lower(): v for k, v in aliases.items()}

        hard_disabled = set(info.get("hard_disable_names", ()))
        disabled = set(info.get("active_disable_names", ())) | hard_disabled
        dis_lower = {n.lower() for n in disabled}
        models = {n: _norm_model(s.get("model"), model_aliases) for n, s in executors_map.items()}
        banned_specs = {n for n, s in executors_map.items() if _is_opus_spec(s, patterns, model_aliases)}
        banned_models = {models[n] for n in banned_specs}
        # A hard-disabled executor covers its model only without an enabled peer.
        hard_models = {models[n] for n in hard_disabled if n in models}
        role = info["resolved_role"]
        hard_models -= {
            m for n, m in models.items()
            if m in hard_models and n not in disabled and m not in banned_models
            and _roles_only_ok(n, executors_map[n], role)
            and _capability_ok(n, executors_map[n], snap.routing["roles"].get(role, {}))
            and not (role in ("code", "code-hard") and executors_map[n].get("can_run_commands") is False)
        }

        def candidate_bans(candidate: Mapping[str, Any]) -> tuple[bool, bool]:
            bot = candidate["bot_id"].strip().lower()
            identity = exec_name_lower.get(bot, alias_lower.get(bot, bot))
            model = _norm_model(candidate["model"], model_aliases)
            model_ban = (identity in banned_specs or model in banned_models
                         or _model_banned(candidate["model"], patterns, model_aliases))
            return model_ban, identity.lower() in dis_lower or model in hard_models

        def same_model(left: Any, right: Any) -> bool:
            return _norm_model(left, model_aliases) == _norm_model(right, model_aliases)

        def matched_policy_executors(candidate: Mapping[str, Any]) -> list[str]:
            """Policy executors that this specific pinned candidate represents.

            Normalizes case, model aliases and executor aliases. Narrows shared-model
            candidates by bot_id identity first, then cli and effort where unambiguous.
            """
            bot_l = str(candidate.get("bot_id") or "").strip().lower()
            if bot_l in exec_name_lower:
                return [exec_name_lower[bot_l]]
            if bot_l in alias_lower and alias_lower[bot_l] in executors_map:
                return [alias_lower[bot_l]]
            target_model = _norm_model(candidate.get("model"), model_aliases)
            pool = [n for n, s in executors_map.items()
                    if _norm_model(s.get("model"), model_aliases) == target_model]
            cli = str(candidate.get("cli") or "").strip().lower().rsplit("/", 1)[-1]
            if len(pool) > 1 and cli:
                def cli_match(name: str) -> bool:
                    s = executors_map[name]
                    values: list[str] = []
                    for key in ("cli", "kind"):
                        if isinstance(s.get(key), str) and s[key].strip():
                            values.append(s[key].strip().lower().rsplit("/", 1)[-1])
                    argv = s.get("argv")
                    if isinstance(argv, list) and argv and isinstance(argv[0], str):
                        values.append(argv[0].strip().lower().rsplit("/", 1)[-1])
                    return cli in values

                cm = [n for n in pool if cli_match(n)]
                if cm:
                    pool = cm
            if len(pool) > 1 and candidate.get("effort"):
                target_eff = _effort_key(candidate["effort"])
                strict_em = [n for n in pool if executors_map[n].get("effort")
                             and _effort_key(executors_map[n]["effort"]) == target_eff]
                if strict_em:
                    pool = strict_em
            return pool

        def spec_for_candidate(candidate: Mapping[str, Any]) -> Mapping[str, Any] | None:
            pool = matched_policy_executors(candidate)
            if pool:
                return executors_map[pool[0]]
            return None

        def route_for(candidate: Mapping[str, Any], spec: Mapping[str, Any] | None, pin_host: Any):
            spec_model = (spec or {}).get("model")
            mac_only = bool((spec or {}).get("macos_only"))
            if _executor_vendor(spec) == "gpt" or _model_vendor(candidate.get("model")) == "gpt" \
                    or _model_vendor(spec_model) == "gpt":
                mac_only = True
            if pin_host == "PINNED_FIELD":
                return route_host(host_metrics, macos_only=mac_only, pinned_host=None, config=snap.config)
            return route_host(host_metrics, macos_only=mac_only, pinned_host=pin_host, config=snap.config)

        def make_ranked_item(candidate: Mapping[str, Any], spec: Mapping[str, Any] | None,
                             route: HostRouteDecision, exec_name: str = "",
                             extra_note: str = "") -> dict:
            base_note = f"策略执行者 {exec_name or candidate['model']}"
            rule_ids = info.get("active_rule_ids") or []
            rule_note = f"，生效规则 {', '.join(rule_ids[:3])}" if rule_ids else "，基础名单"
            host_note = f"选机 {route.route_reason}"
            if extra_note:
                host_note += f"；{extra_note}"
            if route.decision == "pause":
                host_note += f"（暂停：{route.pause_reason}）"
            return {
                "bot_id": str(candidate["bot_id"])[:128],
                "model": str(candidate["model"])[:128],
                "effort": str(candidate["effort"])[:128],
                "recommended_host": route.recommended_host,
                "route_reason": str(route.route_reason),
                "reason": f"{base_note}{rule_note}；{host_note}"[:600],
            }

        decision = "allow"
        pause_reason: str | None = None

        if pinned_executor is not None:
            if not isinstance(pinned_executor, Mapping) or not _is_nonempty_str(pinned_executor.get("bot_id")):
                raise PolicyError("pinned_executor 格式不合法")
            pin_bot = pinned_executor["bot_id"]
            pin_host_value = pinned_executor.get("host")
            pin_host = pin_host_value if pin_host_value in ("mac", "laptop") else "PINNED_FIELD"
            target_cand = next((c for c in input_pool if c["bot_id"] == pin_bot), None)
            if not info.get("role_admission_open"):
                # 1) Role admission is never bypassed by pinned_executor.
                decision = "pause"
                pause_reason = info.get("role_admission_reason") or f"角色 {role_out} 未通过策略角色准入"
                warnings.append(f"点名（pinned_executor）未绕过角色准入：{pause_reason}")
            elif target_cand is None:
                decision = "pause"
                pause_reason = "续派/点名钉住的员工不在本次可用候选中，已暂停且不自动换人"
                warnings.append("pinned_executor 指定的 bot_id 不在请求 candidates 内")
            else:
                pool = matched_policy_executors(target_cand)
                resolved_role = info["resolved_role"]
                role_cfg = snap.routing["roles"].get(resolved_role, {})
                pool_role_ok = [
                    n for n in pool
                    if _roles_only_ok(n, executors_map[n], resolved_role)
                    and _capability_ok(n, executors_map[n], role_cfg)
                    and not (resolved_role in ("code", "code-hard")
                             and executors_map[n].get("can_run_commands") is False)
                ]
                model_ban, disable_banned = candidate_bans(target_cand)
                disable_banned |= bool(pool and all(n in disabled for n in pool_role_ok))
                if not pool:
                    disable_banned |= _norm_model(target_cand["model"], model_aliases) in dis_lower
                if pool and not pool_role_ok:
                    decision = "pause"
                    pause_reason = f"角色 {role_out} 的岗位准入/角色限制不允许点名该执行者，已暂停"
                    warnings.append(f"点名未通过执行者角色准入：{pause_reason}")
                elif model_ban:
                    decision = "pause"
                    pause_reason = "续派/点名指定的员工命中模型级硬禁令（Opus 或 argv 声明模型禁令），点名也不放行"
                    warnings.append(f"点名命中模型级硬禁令：{pause_reason}")
                elif disable_banned:
                    decision = "pause"
                    pause_reason = "续派/点名指定的员工命中当前生效的全局/角色禁用规则（disable），无覆盖授权不放行"
                    warnings.append(f"点名命中生效禁用规则：{pause_reason}")
                elif target_cand["bot_id"] in attempted_set:
                    decision = "pause"
                    pause_reason = "续派/点名钉住的员工在本次已尝试列表中，已暂停且不自动换人"
                else:
                    spec = next((executors_map[n] for n in pool_role_ok if n not in disabled), None)
                    route = route_for(target_cand, spec, pin_host)
                    if pin_host == "PINNED_FIELD" and route.decision == "allow":
                        route = replace(route, route_reason="resume_pinned")
                    item = make_ranked_item(target_cand, spec, route, extra_note="续派/点名钉回原机原员工")
                    ranked.append(item)
                    used_bot_ids.add(item["bot_id"])
                    exec_vendor = _executor_vendor(spec) if spec else _model_vendor(target_cand["model"])
                    ranked_meta.append({"vendor": exec_vendor, "route": route})
                    decision = route.decision
                    pause_reason = route.pause_reason
                    warnings.extend(route.warnings)
        else:
            available_pool = [
                c for c in input_pool
                if c["bot_id"] not in attempted_set
                and not any(candidate_bans(c))
            ]
            registered_models = {_norm_model(c["model"], model_aliases) for c in input_pool}
            for exec_name in ordered_names:
                if len(ranked) >= 128:
                    break
                spec = executors_map.get(exec_name)
                if spec is None or _is_opus_spec(spec, patterns, model_aliases):
                    continue
                model = str(spec["model"])
                spec_effort = spec.get("effort")
                exact = [
                    c for c in available_pool
                    if same_model(c["model"], model)
                    and (not spec_effort or _effort_key(c["effort"]) == _effort_key(spec_effort))
                ]
                chosen = exact[0] if exact else next(
                    (c for c in available_pool if same_model(c["model"], model)), None
                )
                if chosen is None:
                    if _norm_model(model, model_aliases) in registered_models:
                        # Model IS registered on the host; its employee(s) are merely
                        # already ranked for an earlier recommendation or attempted.
                        continue
                    key = (model[:128], exec_name[:128])
                    if key not in unreg_keys and len(unregistered) < 128:
                        unreg_keys.add(key)
                        unregistered.append({
                            "model": model[:128],
                            "executor_name": exec_name[:128],
                            "role": role_out,
                            "reason": f"派工推荐了未登记模型 {model}，请先登记对应员工"[:512],
                        })
                    continue
                available_pool = [c for c in available_pool if c is not chosen]
                used_bot_ids.add(chosen["bot_id"])
                route = route_for(chosen, spec, None)
                effort_note = ""
                if spec_effort and _effort_key(chosen["effort"]) != _effort_key(spec_effort):
                    effort_note = f"按模型匹配（员工思考档 {chosen['effort']} 替代 {spec_effort}）"
                item = make_ranked_item(chosen, spec, route, exec_name=exec_name, extra_note=effort_note)
                ranked.append(item)
                exec_vendor = _executor_vendor(spec) or _model_vendor(chosen["model"])
                ranked_meta.append({"vendor": exec_vendor, "route": route, "exec_name": exec_name})
                warnings.extend(route.warnings)

            if not ranked:
                decision = "pause"
                if unregistered:
                    pause_reason = "策略推荐的模型均未登记为可用员工，请先登记对应员工后再派工"
                else:
                    pause_reason = "当前角色没有符合策略、禁令、冷却与尝试记录的可派候选员工，暂停本单"
            else:
                first_route: HostRouteDecision = ranked_meta[0]["route"]
                decision = first_route.decision
                pause_reason = first_route.pause_reason

        # Same-vendor review warning covers BOTH normal and pinned (点名) branches.
        if info.get("is_review") and ranked:
            author_vendor = info.get("author_vendor") or ""
            top_vendor = ranked_meta[0].get("vendor") or ""
            author_model = str((review_author or {}).get("model") or "").strip().lower()
            top_model = ranked[0]["model"].strip().lower()
            top_same = bool(
                (author_vendor and top_vendor == author_vendor)
                or (author_model and top_model == author_model)
            )
            all_listed_same = bool(
                author_vendor
                and any(m.get("vendor") == author_vendor for m in ranked_meta)
                and all(m.get("vendor") in ("", author_vendor) for m in ranked_meta)
            )
            if top_same or all_listed_same:
                if pinned_executor is not None:
                    detail = (
                        "本次为点名（pinned_executor）指定了与作者同厂商的评审者，"
                        "点名建议保留指定员工、未自动改派其他厂商评审者"
                    )
                else:
                    cross_in_ranked = sum(
                        1 for m in ranked_meta if m.get("vendor") and m["vendor"] != author_vendor
                    )
                    if cross_in_ranked:
                        detail = "评审作者规则优先指定的评审者与作者同厂商，跨厂商候选顺延在后"
                    else:
                        unreg_cross = any(
                            (_executor_vendor(executors_map.get(u["executor_name"], {}))
                             or _model_vendor(u["model"])) not in ("", author_vendor)
                            for u in unregistered
                        )
                        if unreg_cross:
                            detail = "跨厂商候选模型未在本机登记为可用员工（见 unregistered_models），其余可用评审者均与作者同厂商"
                        else:
                            detail = "策略内跨厂商评审候选不存在、已尝试、冷却或被规则禁用，最终只能退回同厂商候选"
                rule_key = info.get("author_rule_key")
                rule_part = f"（命中评审作者规则 {rule_key}）" if rule_key else ""
                warnings.append(
                    f"退回同厂商（同一家）评审：作者厂商 {author_vendor or '未知'}{rule_part}，"
                    f"最终首选评审者厂商 {top_vendor or '未知'}。原因：{detail}；"
                    "同厂商评审不计独立跨厂商评审，请安排知悉。"
                )

        return self._result(
            request_id=str(request_id)[:128],
            policy_version=snap.policy_version[:128],
            decision=decision,
            pause_reason=pause_reason_trim(pause_reason),
            ranked=ranked[:128],
            unregistered_models=unregistered[:128],
            cooldowns=cooldown_items[:128],
            rework_notice=rework_notice[:512] if rework_notice is not None else None,
            warnings=_dedup([str(w) for w in warnings])[:64],
        )

    @staticmethod
    def _result(*, request_id: str, policy_version: str, decision: str, pause_reason: str | None,
                ranked: list, unregistered_models: list, cooldowns: list,
                rework_notice: str | None, warnings: list[str]) -> dict:
        return {
            "request_id": request_id,
            "policy_version": policy_version,
            "decision": decision,
            "pause_reason": pause_reason,
            "ranked": ranked,
            "unregistered_models": unregistered_models,
            "cooldowns": cooldowns,
            "rework_notice": rework_notice,
            "warnings": warnings,
        }


_DEFAULT_ADAPTERS: dict[tuple, PolicyAdapter] = {}
_DEFAULT_ADAPTERS_LOCK = threading.Lock()


def advise(params: Mapping[str, Any], *, adapter: PolicyAdapter | None = None,
           cooldowns: Any = None) -> dict:
    """Module-level convenience wrapper; reuses one hot adapter per source config."""
    if adapter is None:
        env = os.environ
        key = (
            env.get("ANPAI_DISPATCH_POLICY_DIR") or "",
            env.get("ANPAI_DISPATCH_POLICY_REPO") or "",
            env.get("ANPAI_DISPATCH_POLICY_PATH") or "",
            env.get("ANPAI_DISPATCH_POLICY_SUBDIR") or DEFAULT_SUBDIR,
            env.get("ANPAI_DISPATCH_POLICY_REF") or DEFAULT_REF,
        )
        with _DEFAULT_ADAPTERS_LOCK:
            adapter = _DEFAULT_ADAPTERS.get(key)
            if adapter is None:
                adapter = PolicyAdapter.from_env(env)
                _DEFAULT_ADAPTERS[key] = adapter
    return adapter.advise(params, cooldowns=cooldowns)
