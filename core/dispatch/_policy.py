"""Pure policy extracted from Eugene's dispatch.py; see README for provenance.

No process, network, environment, ledger or state-directory access.
Legacy validation failures are exposed as PolicyError by the public facade.
"""
import datetime as dt
import json
import re
from pathlib import Path


def cooling(name, cooldowns, at):
    until = cooldowns.get(name, {}).get("until")
    return bool(until) and dt.datetime.fromisoformat(until) > at

CAPABILITY_TIERS = {
    "gpt-6-astra": "frontier",
    "gpt-6.1-sol": "balanced",
    "gpt-6-luna": "economy",
    "gpt-6.1-terra": "balanced",
    "claude-opus-5-5": "frontier",
    "claude-opus-5": "frontier",
    "claude-sonnet-5-5": "balanced",
    "claude-sonnet-5": "balanced",
    "claude-haiku-5-5": "economy",
    "claude-haiku-4-5": "economy",
    "grok-4.7": "balanced",
    "grok-4.7-build-fast": "balanced",
    "grok-4.6": "balanced",
    "grok-4.5": "economy",
    "kimi-code/k3.1-pro": "balanced",
    "kimi-code/k3": "balanced",
    "gemini-3.8-flash": "economy",
    "opencode/deepseek-v4.1-flash-free": "economy",
    "jwipc/glm-5.3": "balanced",
}

FAMILY_BY_ARGV = {
    "codex": "codex",
    "claude": "claude",
    "grok": "grok",
    "kimi": "kimi",
    "opencode": "opencode",
    "agy": "antigravity",
}

TIER_NAMES = ("frontier", "balanced", "economy")

def forbidden_token(token):
    text = str(token).lower()
    if "dangerously" in text or "skip-permissions" in text or "bypasspermissions" in text:
        return True
    return text in {"--yolo", "--full-auto"}

def load_effort_catalog(path):
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    values = data.get("values")
    if values != ["低", "中", "高", "更高", "最高"]:
        raise SystemExit("思考程度取值表必须是低、中、高、更高、最高")
    families = data.get("families") or {}
    for name in ("codex", "claude", "grok", "kimi", "opencode", "antigravity"):
        if name not in families:
            raise SystemExit(f"取值表缺少 {name}")
    for name, fam in families.items():
        if not fam.get("open"):
            continue
        argv = fam.get("argv") or {}
        for value in values:
            got = argv.get(value)
            if (not isinstance(got, list) or len(got) < 2
                    or any(type(item) is not str or not item for item in got)):
                raise SystemExit(f"取值表损坏：{name} {value}")
            for token in got:
                if forbidden_token(token):
                    raise SystemExit("取值表含跳过权限确认的参数")
    models = data.get("models")
    if not isinstance(models, dict):
        raise SystemExit("取值表缺少模型支持表")
    sources = models.get("sources")
    entries = models.get("entries")
    if not isinstance(sources, list) or not sources:
        raise SystemExit("模型支持表缺少来源版本")
    for source in sources:
        if (not isinstance(source, dict) or not str(source.get("version") or "")
                or not str(source.get("ref") or "")):
            raise SystemExit("模型支持表的来源必须写 version 和 ref")
    if not isinstance(entries, dict) or not entries:
        raise SystemExit("模型支持表缺少模型")
    for model_name, levels in entries.items():
        if not isinstance(model_name, str) or not model_name or not isinstance(levels, list):
            raise SystemExit(f"模型支持表损坏：{model_name}")
        if any(level not in values for level in levels) or len(levels) != len(set(levels)):
            raise SystemExit(f"模型支持表取值无效：{model_name}")
    return data

EFFORT_CATALOG = load_effort_catalog(Path(__file__).with_name("effort_catalog.json"))
EFFORT_RANK = {v: i for i, v in enumerate(EFFORT_CATALOG["values"])}

def cli_family(spec):
    argv = spec.get("argv") or []
    argv0 = Path(argv[0]).name.lower() if argv else ""
    if argv0 in FAMILY_BY_ARGV:
        return FAMILY_BY_ARGV[argv0]
    kind = spec.get("kind")
    if kind in EFFORT_CATALOG["families"]:
        return kind
    model = spec.get("model", "")
    if model.startswith("opencode/") or model.startswith("jwipc/"):
        return "opencode"
    if model.startswith("kimi"):
        return "kimi"
    return ""

def capability_tier(spec):
    """能力档。故意不看 self_reported_tier，也不看执行者事后输出。"""
    tier = spec.get("tier")
    if tier in TIER_NAMES:
        return tier
    return CAPABILITY_TIERS.get(spec.get("model", ""))

def supported_efforts(model):
    """模型支持表。未登记返回 None（未知）。空列表表示这个模型不支持思考程度。

    派工和读取接口共用 effort_catalog.json 的 models。不按 CLI 家族放行。
    """
    entries = (EFFORT_CATALOG.get("models") or {}).get("entries") or {}
    if model not in entries:
        return None
    return list(entries[model])

def effective_tier(capability, effort):
    """最高按 frontier 计消耗。其他思考程度不改变能力档。"""
    if effort == "最高":
        return "frontier"
    return capability

def reasoning_block(spec):
    block = spec.get("reasoning")
    if block is None:
        return None
    if not isinstance(block, dict):
        raise SystemExit("思考程度定义必须写 default、min、max，请改定义。")
    default, low, high = block.get("default"), block.get("min"), block.get("max")
    values = EFFORT_CATALOG["values"]
    for label, value in (("默认", default), ("下限", low), ("上限", high)):
        if value not in EFFORT_RANK:
            raise SystemExit(f"思考程度{label}不在取值表（{'、'.join(values)}），请改定义。")
    if EFFORT_RANK[low] > EFFORT_RANK[high]:
        raise SystemExit(f"思考程度下限「{low}」高于上限「{high}」，请改定义。")
    if not EFFORT_RANK[low] <= EFFORT_RANK[default] <= EFFORT_RANK[high]:
        raise SystemExit(f"思考程度默认值「{default}」不在范围 {low}–{high} 内，请改定义。")
    return {"default": default, "min": low, "max": high}

def thinking_spans(argv):
    """找出命令里的思考参数。覆盖等号、短参数连写和分开写。

    只认旗标形态，不扫任务说明正文。返回每个出现位置的 token 列表。
    """
    spans = []
    index = 0
    count = len(argv)
    while index < count:
        token = str(argv[index])
        if token in ("--effort", "--reasoning-effort"):
            end = index + 1
            if index + 1 < count and not str(argv[index + 1]).startswith("-"):
                end = index + 2
            spans.append([str(item) for item in argv[index:end]])
            index = end
            continue
        if token.startswith("--effort=") or token.startswith("--reasoning-effort="):
            spans.append([token])
            index += 1
            continue
        if token in ("-c", "--config"):
            nxt = str(argv[index + 1]) if index + 1 < count else ""
            if "model_reasoning_effort" in nxt:
                spans.append([token, nxt])
                index += 2
                continue
            index += 1
            continue
        glued = token.startswith("--config=") or (token.startswith("-c") and not token.startswith("--"))
        if "model_reasoning_effort" in token and (glued or token.startswith("-")):
            spans.append([token])
            index += 1
            continue
        index += 1
    return spans

def reject_baked_effort(spec):
    """启用 reasoning 时，模板里不能再有任何思考参数。"""
    argv = [str(item) for item in (spec.get("argv") or [])]
    if thinking_spans(argv):
        raise SystemExit("argv 里已经写了思考程度，请只留定义里的 reasoning，不要两处同时写。")

def assert_final_effort_command(argv, expected):
    """最终命令里只能有取值表生成的那一对，不能再混进别的思考参数。"""
    spans = thinking_spans([str(item) for item in argv])
    if spans != [list(expected)]:
        raise SystemExit("最终命令里的思考参数必须且只能是取值表生成的那一对。请去掉模板里的思考参数。")
    return list(expected)

def assert_effort_argv(family, effort, fragment):
    """只接受取值表里的那一对参数。不相等就拒绝，不改写、不降档。"""
    fam = EFFORT_CATALOG["families"].get(family) or {}
    expected = (fam.get("argv") or {}).get(effort) if fam.get("open") else None
    if not isinstance(expected, list) or list(fragment) != list(expected):
        raise SystemExit("思考程度参数未通过取值表逐字比对")
    for token in expected:
        if forbidden_token(token):
            raise SystemExit("拒绝跳过权限确认的参数")
    return list(expected)

def append_effort_argv(argv, extra):
    out = list(argv)
    if "{prompt}" in out:
        index = out.index("{prompt}")
        return out[:index] + list(extra) + out[index:]
    return out + list(extra)

def resolve_effort(spec, requested, reason):
    """算出这次派工的思考程度。旧条目没写 reasoning、也没要求调整时返回 None。"""
    if isinstance(requested, str):
        requested = requested.strip()
    if requested == "":
        requested = None
    block = reasoning_block(spec)
    if block is None and requested is None:
        return None
    family = cli_family(spec)
    fam = EFFORT_CATALOG["families"].get(family) or {}
    if not fam.get("open"):
        label = fam.get("label") or "该 CLI"
        raise SystemExit(f"{label}暂不支持选思考程度，使用其默认。请改定义，去掉思考程度。")
    if block is None:
        raise SystemExit("该执行者定义没有思考程度范围，不能临时指定。请改定义。")
    chosen = requested if requested is not None else block["default"]
    if chosen not in EFFORT_RANK:
        raise SystemExit(
            f"思考程度不在取值表（{'、'.join(EFFORT_CATALOG['values'])}），请改定义。"
        )
    if not EFFORT_RANK[block["min"]] <= EFFORT_RANK[chosen] <= EFFORT_RANK[block["max"]]:
        raise SystemExit(
            f"思考程度「{chosen}」超出定义允许范围 {block['min']}–{block['max']}，请改定义后再派。"
        )
    if EFFORT_RANK[chosen] > EFFORT_RANK[block["default"]]:
        direction = "up"
    elif EFFORT_RANK[chosen] < EFFORT_RANK[block["default"]]:
        direction = "down"
    else:
        direction = "none"
    reason_text = (reason or "").strip()
    if direction != "none" and not reason_text:
        raise SystemExit("调整思考程度必须带一句原因。")
    if direction == "none":
        reason_text = ""
    model_name = spec.get("model") or ""
    support = supported_efforts(model_name)
    if support is None:
        raise SystemExit(f"模型「{model_name}」没有思考程度支持登记，请改定义。")
    if chosen not in support:
        if not support:
            raise SystemExit(f"模型「{model_name}」不支持思考程度，请改定义，去掉思考程度。")
        raise SystemExit(
            f"思考程度「{chosen}」不在模型「{model_name}」的支持范围（{'、'.join(support)}），请改定义。"
        )
    reject_baked_effort(spec)
    argv = assert_effort_argv(family, chosen, fam["argv"][chosen])
    final_argv = append_effort_argv([str(item) for item in (spec.get("argv") or [])], argv)
    assert_final_effort_command(final_argv, argv)
    capability = capability_tier(spec)
    if capability not in TIER_NAMES:
        raise SystemExit("这个模型没有能力档登记，不能计算有效消耗档。请在执行者条目写 tier，或改定义。")
    return {
        "effort": chosen,
        "default": block["default"],
        "adjustment": direction,
        "reason": reason_text,
        "argv": argv,
        "capability_tier": capability,
        "effective_tier": effective_tier(capability, chosen),
        "family": family,
    }

def _quota_stop(effective, capability, effort, word):
    effort_text = effort or "默认"
    return {
        "ok": False,
        "message": (
            f"有效消耗档 {effective}（能力档 {capability}，思考程度 {effort_text}）"
            f"额度{word}，已停下问 owner，不自动换下一家。"
        ),
    }

def _frontier_state(data):
    """frontier 额度。缺失、null 或其他非法值都当作未知，返回 None。"""
    tiers = data.get("tiers") if isinstance(data, dict) else None
    if not isinstance(tiers, dict) or "frontier" not in tiers:
        return None
    status = tiers.get("frontier")
    if status in ("ok", "unknown", "exhausted"):
        return status
    return None

def evaluate_quota(data, effective, effort, capability):
    """纯判断。只给写了思考程度的新条目用。不读执行者自报。

    有效消耗档是 frontier 时，缺失或非法状态视为未知并停下。
    其他档仍只在明确用尽或名额满时停下，避免把「中」误判成 frontier。
    """
    if not isinstance(data, dict) or len(data) == 0:
        return _quota_stop(effective, capability, effort, "未知")
    # 缺 frontier 状态、null 或其他非法值：新条目一律当未知。旧条目不进这个函数。
    status = _frontier_state(data)
    if status is None:
        return _quota_stop(effective, capability, effort, "未知")
    if effective == "frontier":
        if status == "unknown":
            return _quota_stop(effective, capability, effort, "未知")
        if status == "exhausted":
            return _quota_stop(effective, capability, effort, "已用尽")
    envelope = data.get("max_effort")
    if effort and envelope:
        if envelope not in EFFORT_RANK or effort not in EFFORT_RANK:
            raise SystemExit("额度包络里的思考程度不在取值表，请改定义。")
        if EFFORT_RANK[effort] > EFFORT_RANK[envelope]:
            return {
                "ok": False,
                "message": (
                    f"思考程度「{effort}」超出预算包络允许的最高「{envelope}」，"
                    "已停下问 owner，不自动换下一家。"
                ),
            }
    slots = data.get("slots")
    if isinstance(slots, dict) and isinstance(slots.get(effective), dict):
        slot = slots[effective]
        limit = slot.get("limit")
        used = int(slot.get("used") or 0)
        if isinstance(limit, int) and not isinstance(limit, bool) and used >= limit:
            return {
                "ok": False,
                "message": (
                    f"有效消耗档 {effective} 名额已满（{used}/{limit}），"
                    "已停下问 owner，不自动换下一家。"
                ),
            }
        slot["used"] = used + 1
    return {"ok": True}

DATE_ONLY_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")

RULE_FIELDS = ("id", "since", "until", "owner_quote", "roles", "prefer", "demote", "disable")

def _rule_date(value, label, rule_id):
    if not isinstance(value, str) or not DATE_ONLY_RE.fullmatch(value):
        raise SystemExit(f"owner 规则 {rule_id} 的 {label} 必须是 YYYY-MM-DD 日期：{value!r}，请改 owner-rules.json")
    try:
        return dt.date.fromisoformat(value)
    except ValueError:
        raise SystemExit(f"owner 规则 {rule_id} 的 {label} 不是合法日期：{value}，请改 owner-rules.json")

def validate_owner_rules(data, cfg):
    if not isinstance(data, dict) or not isinstance(data.get("rules"), list):
        raise SystemExit("owner 派工规则必须是对象且带 rules 数组，请改 owner-rules.json")
    rules = []
    seen = set()
    for raw in data["rules"]:
        if not isinstance(raw, dict):
            raise SystemExit("owner 派工规则的每条规则必须是对象，请改 owner-rules.json")
        rule_id = raw.get("id")
        if not isinstance(rule_id, str) or not rule_id or rule_id in seen:
            raise SystemExit(f"owner 规则 id 必须是非空字符串且不重复：{rule_id!r}，请改 owner-rules.json")
        seen.add(rule_id)
        unknown = [key for key in raw if key not in RULE_FIELDS]
        if unknown:
            raise SystemExit(f"owner 规则 {rule_id} 有未知字段：{', '.join(unknown)}，"
                             f"只允许 {'/'.join(RULE_FIELDS)}，请改 owner-rules.json")
        since = _rule_date(raw.get("since"), "since", rule_id)
        until = raw.get("until", None)
        if until is not None:
            until = _rule_date(until, "until", rule_id)
            if until < since:
                raise SystemExit(f"owner 规则 {rule_id} 的 until（{until}）早于 since（{since}），请改 owner-rules.json")
        quote = raw.get("owner_quote")
        if not isinstance(quote, str) or not quote:
            raise SystemExit(f"owner 规则 {rule_id} 的 owner_quote 必须是非空字符串，请改 owner-rules.json")
        rule = {"id": rule_id, "since": since, "until": until, "owner_quote": quote}
        for key in ("roles", "prefer", "demote", "disable"):
            value = raw.get(key, None if key == "roles" else [])
            if key == "roles" and not value:
                raise SystemExit(f"owner 规则 {rule_id} 的 roles 不能为空，请改 owner-rules.json")
            if not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value):
                raise SystemExit(f"owner 规则 {rule_id} 的 {key} 必须是字符串数组，请改 owner-rules.json")
            rule[key] = list(value)
        if not (rule["prefer"] or rule["demote"] or rule["disable"]):
            raise SystemExit(f"owner 规则 {rule_id} 的 prefer/demote/disable 全为空，"
                             f"这条规则什么都不会做，请删掉它或补上动作。请改 owner-rules.json")
        for name in rule["roles"]:
            if name not in cfg["roles"]:
                raise SystemExit(f"owner 规则 {rule_id} 引用了 routing.json 里没有的角色：{name}。请改 owner-rules.json")
        for key in ("prefer", "demote", "disable"):
            for name in rule[key]:
                if name not in cfg["executors"]:
                    raise SystemExit(f"owner 规则 {rule_id} 引用了 routing.json 里没有的执行者：{name}。请改 owner-rules.json")
        for name in rule["disable"]:
            clash = [key for key in ("prefer", "demote") if name in rule[key]]
            if clash:
                raise SystemExit(
                    f"owner 规则 {rule_id} 里 {name} 同时在 disable 和 {'/'.join(clash)}，"
                    f"语义冲突（prefer 会把 disable 移除的人加回来），请拆成两条或去掉一处。请改 owner-rules.json")
        rules.append(rule)
    return rules

def effective_owner_rules(rules, role, today):
    """roles 含当前角色、since ≤ 今天、until 为空或 ≥ 今天的规则，保持文件顺序。"""
    return [r for r in rules
            if role in r["roles"] and r["since"] <= today
            and (r["until"] is None or r["until"] >= today)]

def apply_owner_rules(names, rules, role_cfg, cooldowns, executors, at):
    """在 candidates() 之后按文件顺序逐条应用生效的 owner 规则。

    返回 (调整后的候选, 实际改变了候选顺序的规则 id 列表)。

    disable 移除；prefer 按列出顺序提到最前——候选里没有但 routing.json executors
    里登记过的执行者，只要未冷却且通过该角色现有的能力档筛选，也加进候选（owner 的
    「少派 kimi 换 GLM」要能越过角色分工表生效）；demote 挪到最后。冷却中的执行者
    照旧剔除（不会被 prefer 加回来）。多条规则冲突时后应用的规则胜出。
    """
    want = role_cfg.get("capability_tier")
    result = list(names)
    applied = []
    for rule in rules:
        before = result
        result = [n for n in result if n not in set(rule["disable"])]
        prefer = []
        for n in rule["prefer"]:
            if n in prefer:
                continue
            if n in result:
                prefer.append(n)
            elif (n in executors and not cooling(n, cooldowns, at)
                  and (not want or capability_tier(executors.get(n, {})) == want)):
                prefer.append(n)
        if prefer:
            result = prefer + [n for n in result if n not in set(prefer)]
        if rule["demote"]:
            demote = [n for n in rule["demote"] if n in result]
            result = [n for n in result if n not in set(rule["demote"])] + demote
        if result != before:
            applied.append(rule["id"])
    return result, applied

def explicit_executor_gate(names, rules, override_reason):
    """显式指定的执行者（--executor 单个、--executors 列表，含与 --fanout 组合）命中
    当前角色生效规则的 demote/disable 时拒绝，除非带非空覆盖原因。

    返回被覆盖放行的规则（id + 执行者 + 动作）；未命中时返回空列表（拒绝直接抛 SystemExit）。
    """
    overridden = (override_reason or "").strip()
    hits = []
    for name in names:
        for rule in rules:
            if name in rule["demote"] or name in rule["disable"]:
                action = "disable" if name in rule["disable"] else "demote"
                if overridden:
                    hits.append({"id": rule["id"], "executor": name, "action": action,
                                 "owner_quote": rule["owner_quote"]})
                    continue
                raise SystemExit(
                    f"显式指定的执行者 {name} 命中 owner 派工规则 {rule['id']} 的 {action}。"
                    f"owner 原话：「{rule['owner_quote']}」确要强派，"
                    f"加 --override-owner-rule \"<原因>\"。")
    return hits
