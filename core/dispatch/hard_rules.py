"""Read and evaluate the dispatch kernel's hard bans."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
import json
from pathlib import Path
import re
from types import MappingProxyType


class HardRuleError(ValueError):
    """The kernel cannot verify the hard bans."""


@dataclass(frozen=True)
class HardBanDecision:
    allowed: bool
    blocked_reason: str | None
    hit_rule_ids: tuple[str, ...]
    requires_single_turn_approval: bool


@dataclass(frozen=True)
class _HardRule:
    id: str
    roles: tuple[str, ...]
    since: date | datetime
    until: date | datetime | None
    disable: frozenset[str]


@dataclass(frozen=True)
class HardRuleSnapshot:
    policy_sha256: str
    rules: tuple[_HardRule, ...]
    model_aliases: Mapping[str, str]
    forbidden_model_patterns: tuple[str, ...]
    _executor_aliases: Mapping[str, str]
    _executor_models: Mapping[str, tuple[str, ...]]


# Fields in these namespaces can affect eligibility. Other fields are left to
# the ranking policy, including objects nested under ranking fields.
_RESTRICTION_PREFIXES = (
    "hardban", "hardconstraint", "hardlimit", "hardrestrict", "hardrule", "disable",
    "forbid", "deny", "block", "banned", "disallow", "restrict", "prohibit",
    "requireapproval", "requiresapproval", "requiresingleturnapproval",
    "requiressingleturnapproval", "requireownerapproval", "approvalrequired", "allowlist",
)
_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_TIMESTAMP = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}(?::[0-9]{2}(?:[.,][0-9]{1,6})?)?"
    r"(?:Z|[+-](?:[01][0-9]|2[0-3])(?::?[0-5][0-9])?)"
)
_OPUS_PATTERN = "opus"


def _reject_unknown_restrictions(data, location, *, known=()):
    for key in data:
        spaced = re.sub(r"(?<=[a-z])(?=[A-Z])", "_", key)
        words = re.split(r"[_\-\s]+", spaced.strip("_- ").casefold())
        compact = "".join(words)
        if key not in known and (
            "blacklist" in compact or "requireownernod" in compact
            or words[-1] in {"forbid", "deny", "block"} or words[0] in {"hard", "ban", "bans"}
            or compact.startswith(_RESTRICTION_PREFIXES)
        ):
            raise HardRuleError(f"{location} 含未知硬限制字段 {key}")


def _json_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate JSON key")
        result[key] = value
    return result


def _invalid_json_constant(_value):
    raise ValueError("invalid JSON constant")


def _read_object(path):
    # Committed Git blobs can be checked directly without a writable checkout.
    name = "policy" if isinstance(path, bytes) else Path(path).name
    try:
        raw = path if isinstance(path, bytes) else Path(path).read_bytes()
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_json_object,
                          parse_constant=_invalid_json_constant)
    except (OSError, ValueError, RecursionError) as exc:
        raise HardRuleError(f"无法读取或解析 {name}") from exc
    if not isinstance(data, dict):
        raise HardRuleError(f"{name} 必须是 JSON 对象")
    return raw, data


def _strings(value, label):
    if not isinstance(value, list) or any(not _nonblank(item) for item in value):
        raise HardRuleError(f"{label} 必须是非空字符串的列表")
    return tuple(item.strip() for item in value)


def _nonblank(value):
    return isinstance(value, str) and bool(value.strip())


def _boundary(value, label):
    if isinstance(value, str):
        try:
            if _DATE.fullmatch(value):
                return date.fromisoformat(value)
            if _TIMESTAMP.fullmatch(value):
                return datetime.fromisoformat(value)
        except ValueError:
            pass
    raise HardRuleError(f"{label} 必须是 YYYY-MM-DD 或带时区的 ISO-8601 时间戳")


def _load_rules(owner):
    raw_rules = owner.get("rules")
    if not isinstance(raw_rules, list):
        raise HardRuleError("owner-rules.json 的 rules 必须是列表")
    rules = []
    seen = set()
    for index, raw in enumerate(raw_rules):
        label = f"owner-rules.json 的 rules[{index}]"
        if not isinstance(raw, dict):
            raise HardRuleError(f"{label} 必须是对象")
        _reject_unknown_restrictions(raw, label, known=("disable", "hard"))
        rule_id = raw.get("id")
        if not _nonblank(rule_id) or rule_id in seen:
            raise HardRuleError(f"{label} 的 id 必须是非空且唯一的字符串")
        seen.add(rule_id)
        roles = _strings(raw.get("roles"), f"{label} 的 roles")
        if not roles:
            raise HardRuleError(f"{label} 的 roles 不能为空")
        if not isinstance(raw.get("hard", False), bool):
            raise HardRuleError(f"{label} 的 hard 必须是布尔值")
        since = _boundary(raw.get("since"), f"{label} 的 since")
        until = raw.get("until")
        if until is not None:
            until = _boundary(until, f"{label} 的 until")
            # Mixed bounds are evaluated in the caller's calendar timezone.
            if type(since) is type(until) and (
                until < since or (isinstance(until, datetime) and until == since)
            ):
                raise HardRuleError(f"{label} 的 since/until 区间无效")
        disabled = _strings(raw.get("disable", []), f"{label} 的 disable")
        rules.append(_HardRule(rule_id, roles, since, until,
                               frozenset(name.casefold() for name in disabled)))
    return tuple(rules)


def _aliases(data, key):
    raw = data.get(key, {})
    if not isinstance(raw, dict):
        raise HardRuleError(f"routing.json 的 {key} 必须是对象")
    aliases = {}
    for alias, target in raw.items():
        if alias == "_说明":
            continue
        if not _nonblank(alias) or not _nonblank(target):
            raise HardRuleError(f"routing.json 的 {key} 必须是非空字符串之间的映射")
        alias, target = alias.strip().casefold(), target.strip().casefold()
        if alias in aliases and aliases[alias] != target:
            raise HardRuleError(f"routing.json 的 {key} 有冲突的别名")
        aliases[alias] = target
    return MappingProxyType(aliases)


def _routing_models(routing):
    executors = routing.get("executors", {})
    if not isinstance(executors, dict):
        raise HardRuleError("routing.json 的 executors 必须是对象")
    models = {}
    for name, spec in executors.items():
        if not _nonblank(name) or not isinstance(spec, dict) or not _nonblank(spec.get("model")):
            raise HardRuleError("routing.json 的执行者必须声明非空模型")
        _reject_unknown_restrictions(spec, "routing.json 的执行者")
        name = name.strip().casefold()
        if name in models:
            raise HardRuleError("routing.json 有重复的执行者名称")
        argv = spec.get("argv", [])
        if not isinstance(argv, list) or any(not isinstance(arg, str) for arg in argv):
            raise HardRuleError("routing.json 的执行者 argv 必须是字符串列表")
        declared = [spec["model"]]
        # The dispatch CLI also accepts an explicit model in its launch args.
        for index, arg in enumerate(argv):
            if arg in ("--model", "-m"):
                declared.append(argv[index + 1] if index + 1 < len(argv) else "")
            elif arg.startswith(("--model=", "-m=")):
                declared.append(arg.split("=", 1)[1])
        if any(not _nonblank(model) or model.startswith("-") for model in declared):
            raise HardRuleError("routing.json 的执行者缺少 --model 的值")
        models[name] = tuple(model.strip().casefold() for model in declared)
    return MappingProxyType(models)


def load_hard_rules(owner_rules_path, routing_path=None) -> HardRuleSnapshot:
    """Load the required owner file and an optional, explicitly supplied routing file.

    Owner forbidden_model_patterns are case-insensitive regex searches, with
    Opus always included. The digest covers the bytes of both supplied files.
    """
    owner_raw, owner = _read_object(owner_rules_path)
    _reject_unknown_restrictions(owner, "owner-rules.json", known=("forbidden_model_patterns",))
    rules = _load_rules(owner)
    patterns = (_OPUS_PATTERN, *_strings(owner.get("forbidden_model_patterns", []),
                                         "owner-rules.json 的 forbidden_model_patterns"))
    for pattern in patterns:
        try:
            re.compile(pattern, re.IGNORECASE)
        except (re.error, OverflowError, RecursionError) as exc:
            raise HardRuleError("owner-rules.json 的 forbidden_model_patterns 含非法正则表达式") from exc

    digest = sha256(owner_raw)
    routing = {}
    if routing_path is not None:
        routing_raw, routing = _read_object(routing_path)
        _reject_unknown_restrictions(routing, "routing.json")
        digest.update(b"\0")
        digest.update(routing_raw)

    return HardRuleSnapshot(
        digest.hexdigest(), rules, _aliases(routing, "model_aliases"), patterns,
        _aliases(routing, "executor_aliases"), _routing_models(routing),
    )


def _related_names(names, aliases):
    # Include old and new spellings even when a candidate uses the canonical name.
    while True:
        related = {name for alias, target in aliases.items()
                   if alias in names or target in names for name in (alias, target)}
        if related <= names:
            return names
        names |= related


def _active_at(rule, at):
    since, until = rule.since, rule.until
    if (isinstance(since, datetime) or isinstance(until, datetime)) and at.utcoffset() is None:
        raise HardRuleError("评估带时间戳的禁令需要带时区的 at")
    day = at.date()
    started = at >= since if isinstance(since, datetime) else day >= since
    if not started or until is None:
        return started
    return at < until if isinstance(until, datetime) else day <= until


def evaluate_hard_bans(
    snapshot: HardRuleSnapshot, *, role: str, executor_name: str, model: str,
    at: datetime, explicit: bool = False, override_reason: str | None = None,
    prior_approval_used: bool = False, match_registered_model: bool = False, unscoped: bool = False,
) -> HardBanDecision:
    """Return the hard-ban decision. Date bounds use the calendar day of at."""
    if not isinstance(at, datetime):
        raise HardRuleError("评估禁令需要 datetime 类型的 at")
    if not all(_nonblank(value) for value in (role, executor_name, model)):
        raise HardRuleError("评估禁令需要非空的角色、执行者名和模型名")
    role = role.strip()
    executor_names = _related_names({executor_name.strip().casefold()}, snapshot._executor_aliases)
    models = _related_names({model.strip().casefold()}, snapshot.model_aliases)
    if match_registered_model:
        # Ledger IDs may be unrelated to routing names. In ambiguous cases
        # enforce every matching ban, including model flags in launch argv.
        matches = {key for key, declared in snapshot._executor_models.items() if models.intersection(declared)}
        executor_names |= _related_names(matches, snapshot._executor_aliases)
    names = executor_names | models
    for name in executor_names:
        names.update(snapshot._executor_models.get(name, ()))
    names = _related_names(names, snapshot.model_aliases)
    hits = tuple(rule.id for rule in snapshot.rules
                 if (unscoped or role in rule.roles or "*" in rule.roles)
                 and not rule.disable.isdisjoint(names) and _active_at(rule, at))
    model_banned = any(re.search(pattern, name, re.IGNORECASE)
                       for pattern in snapshot.forbidden_model_patterns for name in names)

    has_reason = explicit is True and _nonblank(override_reason)
    blocked_reason = None
    if model_banned and (not has_reason or prior_approval_used is not False):
        blocked_reason = "模型命中硬禁令，须显式点名并获得本轮单独批准"
    elif hits and not has_reason:
        blocked_reason = f"命中禁用规则 {', '.join(hits)}，显式点名须填写本轮原因"
    return HardBanDecision(blocked_reason is None, blocked_reason, hits, model_banned)
