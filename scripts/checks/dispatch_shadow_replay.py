#!/usr/bin/env python3
"""Replay an offline dispatch.db copy against the local dispatch plugin."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
from contextlib import closing, contextmanager, suppress
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[2]
if __name__ == "__main__":
    sys.dont_write_bytecode = True
    sys.path.insert(0, str(ROOT))

from core.backend._dispatch_advisory import _source, mac_thresholds, mac_unavailable
from core.backend.redact import redact
from core.dispatch import evaluate_hard_bans
from core.plugin_host.schema import RPC, valid
from core.store import metrics_ro

PLUGIN = ROOT / "plugins/dispatch/plugin.py"


def _load_validator():
    # Discovery can already have imported tests/plugins as "plugins".
    # The stdio entry point changes both settings for its own process.
    path, no_bytecode = sys.path[:], sys.dont_write_bytecode
    try:
        return runpy.run_path(str(PLUGIN))["valid_advise_params"]
    finally:
        sys.path[:] = path
        sys.dont_write_bytecode = no_bytecode


valid_advise_params = _load_validator()

RESULT = RPC["$defs"]["DispatchAdviseResult"]
IDENTIFIER = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+@-]{0,127}")
RUN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.+@-]*")
MODEL_PART = r"[A-Za-z0-9][A-Za-z0-9_.+@-]{0,63}"
MODEL = re.compile(rf"{MODEL_PART}(?:/{MODEL_PART})?")
EFFORT = re.compile(rf"{IDENTIFIER.pattern}|低|中|高|更高|最高")
POLICY_FILES = ("routing.json", "owner-rules.json", "project-rules.json", "dispatch-config.json")
LIMITATIONS = [
    "RPC 无 cooldowns / last_used 输入，无法复现冷却或轮转；项目、点名、续派和返工上下文也未回放。",
    "使用提供的策略与策略执行者名单，无法复原历史策略版本或当时的员工登记。",
    "一致率以通过 RPC 结果校验的样本为分母。暂停仍统计插件返回的排名，未映射样本计为未命中。",
    "Trial.check 模拟基于历史实际执行者和时点指标，模拟一期 active 派工实际在 Mac 执行。",
]
WARNING_PREFIXES = {
    "派工策略从未通过自检": "策略自检失败",
    "派工策略热更新自检失败": "策略热更新失败",
    "资源采样整体不可用": "资源采样整体不可用",
    "笔记本": "笔记本负载或槽位超线",
    "角色 ": "角色未准入",
}
PAUSE_PREFIXES = {
    "派工策略自检未通过": "策略自检失败",
    "缺少笔记本与 Mac": "缺少双机有效样本",
    "新单目标转 Mac": "缺少 Mac 有效样本",
    "Mac 负载超线": "Mac 负载超线",
    "策略推荐的模型均未登记": "推荐模型未登记",
    "当前角色没有符合策略": "无合格候选",
}


def safe_label(value, pattern=IDENTIFIER):
    return (isinstance(value, str) and len(value) <= 128 and pattern.fullmatch(value)
            and ".." not in value and redact(value, historical=True) == value)


def utc_datetime(value):
    parsed = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed.astimezone(timezone.utc)


def utc_text(value):
    return value.isoformat().replace("+00:00", "Z")


@contextmanager
def database_snapshot(path):
    # SQLite read-only WAL readers may create or modify -shm. Stage any WAL
    # companions privately before opening them. The CLI takes an offline copy.
    connect = metrics_ro.sqlite3.connect
    with tempfile.TemporaryDirectory(prefix="dispatch-shadow-") as directory:
        root = Path(directory)
        wal = path.with_name(path.name + "-wal")
        journal = path.with_name(path.name + "-journal")
        sidecars = [file for file in (wal, journal) if file.is_file() and file.stat().st_size]
        if sidecars:
            staged = root / "input"
            staged.mkdir()
            for file in [path, *sidecars]:
                shutil.copyfile(file, staged / file.name)
            source_uri = (staged / path.name).as_uri() + "?mode=ro"
        else:
            source_uri = path.as_uri() + "?mode=ro&immutable=1"
        snapshot = root / "snapshot.sqlite3"
        with (closing(connect(source_uri, uri=True)) as source,
              closing(connect(snapshot)) as target):
            source.backup(target)
        with closing(connect(snapshot.as_uri() + "?mode=ro", uri=True)) as db:
            db.execute("PRAGMA query_only=ON")
            yield db, snapshot


def routing_candidates(routing):
    executors = routing["executors"]
    review = routing.get("roles", {}).get("review", {})
    reviewers = {name for key in ("primary", "overflow", "author_rule_only", "last_resort")
                 for name in review.get(key, [])}
    candidates = []
    for name, spec in sorted(executors.items())[:128]:
        argv = spec.get("argv") or []
        command = spec.get("cli") or (argv[0] if argv else "unknown")
        cli = Path(command).name
        candidate = dict(
            bot_id=name, cli=cli, model=spec["model"], effort=spec.get("effort") or "default",
            role_type="reviewer" if (spec.get("role_type") == "reviewer" or name in reviewers
                                     or "review" in (spec.get("roles_only") or [])) else "worker",
        )
        if not all(safe_label(value, {"model": MODEL, "effort": EFFORT}.get(key, IDENTIFIER))
                   for key, value in candidate.items()):
            raise ValueError("invalid routing identifiers")
        candidates.append(candidate)
    return candidates


def replay_inputs(db, snapshot, candidates, role, since):
    have_model = "model" in {row[1] for row in db.execute("PRAGMA table_info(runs)")}
    model_expr = "model" if have_model else "NULL"
    # Parse times before comparing so offsets and fractional seconds sort correctly.
    for run_id, executor, model, started_at in db.execute(
        f"SELECT run_id, executor, {model_expr}, started_at FROM runs WHERE role=? ORDER BY started_at, run_id",
        (role,),
    ):
        try:
            at = utc_datetime(started_at)
        except (AttributeError, ValueError, OverflowError):
            continue
        if at < since:
            continue
        params = None
        raw_id = str(run_id) if isinstance(run_id, (str, int)) else ""
        if RUN_ID.fullmatch(raw_id) and ".." not in raw_id and redact(raw_id, historical=True) == raw_id:
            request_id = f"replay:{raw_id}"[:128]
            metrics = metrics_ro.read_host_metrics(snapshot, now=at.timestamp())
            params = dict(request_id=request_id, role=role, project_key=None, at_utc=utc_text(at),
                          mode="review" if role == "review" else "normal",
                          candidates=candidates, attempted=[], review_author=None,
                          pinned_executor=None, host_metrics=metrics)
            if not valid_advise_params(params):
                params = None
        yield executor, model, at, params


def plugin_results(policy_dir, inputs):
    def packet(number, method, params):
        return json.dumps(dict(jsonrpc="2.0", id=number, method=method, params=params),
                          ensure_ascii=True, allow_nan=False) + "\n"

    requests = [packet(1, "initialize", {"protocol_version": 1, "plugin_id": "dispatch"})]
    requests.extend(packet(i, "dispatch.advise", params) for i, params in enumerate(inputs, 2))
    requests.append(packet(len(requests) + 1, "shutdown", {}))
    result = subprocess.run(
        ["python3", "-B", "-S", str(PLUGIN)],
        env={"PATH": os.defpath, "ANPAI_DISPATCH_POLICY_DIR": str(policy_dir)},
        input="".join(requests), encoding="utf-8", stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL, timeout=120, check=True,
    )
    responses = result.stdout.splitlines()
    if len(responses) != len(requests):
        raise ValueError("invalid response count")

    def response(line, number):
        value = json.loads(line)
        if value.get("jsonrpc") != "2.0" or value.get("id") != number or "error" in value:
            return None
        return value.get("result")

    if (response(responses[0], 1) != {"protocol_version": 1, "capabilities": ["dispatch_policy"]}
            or response(responses[-1], len(responses)) != {"accepted": True}):
        raise ValueError("invalid RPC lifecycle")
    return (response(line, i) for i, line in enumerate(responses[1:-1], 2))


def trial_check(executor, model, at, params, result, version, rules, thresholds):
    if rules is None:
        return "HARD_RULES_UNAVAILABLE"
    if not isinstance(executor, str) or not executor.strip() or not isinstance(model, str) or not model.strip():
        return "not_evaluable"
    decision = evaluate_hard_bans(rules, role=params["role"], executor_name=executor, model=model,
                                  at=at, match_registered_model=True)
    if not decision.allowed:
        return "HARD_BAN"
    if result["policy_version"] == "unverified" or result["policy_version"] != version:
        return "advisory_fallback"
    ranked, gaps = result["ranked"], result["unregistered_models"]
    if result["decision"] == "pause" and (ranked or not gaps):
        return "POLICY_PAUSE"
    if (ranked or gaps) and mac_unavailable(params["host_metrics"], thresholds):
        return "MAC_UNAVAILABLE"
    return "allow"


def topic(message, prefixes):
    # Some plugin diagnostics include arbitrary policy values or filesystem errors.
    return next((label for prefix, label in prefixes.items() if message.startswith(prefix)), "其他")


def summarize(rows, policy_dir, routing, candidates):
    try:
        version, rules, thresholds = _source({"policy_dir": str(policy_dir)}, time.monotonic(), thresholds=True)
    except (OSError, ValueError, KeyError):
        version, rules, thresholds = None, None, mac_thresholds()
    models = {item["bot_id"]: item["model"] for item in candidates}
    aliases = routing.get("executor_aliases") or {}
    executors = routing["executors"]
    responses = iter(plugin_results(policy_dir, [params for _, _, _, params in rows if params is not None]))
    hosts = Counter({"mac": 0, "laptop": 0, "pause": 0})
    groups = defaultdict(Counter)
    counts = Counter()
    unregistered, pauses, warnings, trial = Counter(), Counter(), Counter(), Counter()
    for executor, model, at, params in rows:
        actual = aliases.get(executor, executor)
        if actual not in executors:
            actual = None
        # Only validated policy identifiers can label a group, including on truncation.
        group = groups[actual if safe_label(actual) else "未映射"]
        group["total"] += 1
        counts["unmapped"] += actual is None
        counts["outside"] += actual not in models
        if params is None:
            counts["invalid_input"] += 1
            continue
        counts["metrics"] += params["host_metrics"]["metrics_available"]
        result = next(responses)
        if not valid(RESULT, result) or result["request_id"] != params["request_id"]:
            counts["rpc_errors"] += 1
            continue
        counts["valid"] += 1
        group["valid"] += 1
        ranked = result["ranked"]
        bots = [item["bot_id"] for item in ranked]
        host = "pause" if result["decision"] == "pause" or not ranked else ranked[0]["recommended_host"]
        hosts[host] += 1
        group[host] += 1
        group["top1"] += bool(bots and bots[0] == actual)
        group["top3"] += actual in bots[:3]
        group["in_ranked"] += actual in bots
        for item in result["unregistered_models"]:
            name = item["model"]
            unregistered[name if safe_label(name, MODEL) else "已省略"] += 1
        if result["pause_reason"]:
            pauses[topic(result["pause_reason"], PAUSE_PREFIXES)] += 1
        warnings.update(topic(warning, WARNING_PREFIXES) for warning in result["warnings"])
        historical_model = model or executors.get(actual, {}).get("model")
        trial[trial_check(executor, historical_model, at, params, result, version, rules, thresholds)] += 1

    def rate(key):
        return sum(group[key] for group in groups.values()) / counts["valid"] if counts["valid"] else None

    return dict(
        total_samples=len(rows), valid_samples=counts["valid"], rpc_errors=counts["rpc_errors"],
        invalid_input_samples=counts["invalid_input"], host_metrics_samples=counts["metrics"],
        top1_agree_rate=rate("top1"), top3_agree_rate=rate("top3"), in_ranked_rate=rate("in_ranked"),
        unmapped_executor_samples=counts["unmapped"], executor_not_in_candidates_samples=counts["outside"],
        candidates=len(candidates), candidates_truncated=len(executors) > len(candidates),
        recommended_hosts=dict(hosts),
        by_actual_executor={name: {key: group[key] for key in
                                   ("total", "valid", "top1", "top3", "in_ranked", "mac", "laptop", "pause")}
                            for name, group in sorted(groups.items())},
        unregistered_models=dict(unregistered), pause_reason=dict(pauses), warnings=dict(warnings),
        trial_check=dict(trial), limitations=LIMITATIONS,
    )


def markdown(report):
    def percent(key):
        value = report[key]
        return "无有效样本" if value is None else f"{value:.1%}"

    host = report["recommended_hosts"]
    lines = [
        "# 派工 Shadow 离线回放", "",
        f"岗位 `{report['role']}`，起点 `{report['since_utc']}`。", "",
        f"- 样本 {report['total_samples']}，有效 {report['valid_samples']}，"
        f"RPC 报错 {report['rpc_errors']}，输入无效 {report['invalid_input_samples']}，"
        f"含主机指标 {report['host_metrics_samples']}。",
        f"- Top 1 {percent('top1_agree_rate')}，Top 3 {percent('top3_agree_rate')}，"
        f"进入排名 {percent('in_ranked_rate')}。",
        f"- 实际执行者未映射 {report['unmapped_executor_samples']}，"
        f"实际执行者不在候选 {report['executor_not_in_candidates_samples']}。",
        f"- 推荐 Mac {host['mac']}，笔记本 {host['laptop']}，暂停 {host['pause']}。",
        "", "## 按实际执行者", "",
        "| 执行者 | 样本 | 有效 | Top 1 | Top 3 | 进入排名 | Mac | 笔记本 | 暂停 |",
        "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for name, group in report["by_actual_executor"].items():
        lines.append("| " + " | ".join([name, *(str(value) for value in group.values())]) + " |")
    for title, key in (
        ("Trial.check 拦截模拟", "trial_check"), ("未登记模型", "unregistered_models"),
        ("暂停原因", "pause_reason"), ("插件告警", "warnings"),
    ):
        lines.extend(["", f"## {title}", ""])
        lines.extend([f"- {label} × {count}" for label, count in sorted(report[key].items())] or ["- 无"])
    lines.extend(["", "## 已知局限", "", *(f"- {item}" for item in report["limitations"])])
    if report["candidates_truncated"]:
        lines.append("- 候选名单已截断至 128 项。")
    return "\n".join(lines) + "\n"


class ReplayParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "回放参数无效，请用 --help 查看用法。\n")


def main(argv=None):
    parser = ReplayParser(prog="dispatch_shadow_replay.py", description=__doc__)
    parser.add_argument("--dispatch-db", required=True, type=Path, help="静止的 SQLite 副本")
    parser.add_argument("--policy-dir", required=True, type=Path)
    parser.add_argument("--role", required=True)
    parser.add_argument("--since", required=True, help="起始时间（日期按 UTC 午夜处理）")
    parser.add_argument("--json-out", required=True, type=Path, help="新建 JSON 报告")
    parser.add_argument("--md-out", required=True, type=Path, help="新建 Markdown 报告")
    args = parser.parse_args(argv)
    created = []
    try:
        if not safe_label(args.role) or len(args.role) > 64:
            raise ValueError("invalid role")
        since = utc_datetime(args.since)
        db_path = args.dispatch_db.resolve(strict=True)
        policy_dir = args.policy_dir.resolve(strict=True)
        outputs = (args.json_out, args.md_out)
        resolved = tuple(path.resolve() for path in outputs)
        reserved = {db_path, *(db_path.with_name(db_path.name + suffix)
                               for suffix in ("-wal", "-shm", "-journal")),
                    *((policy_dir / name).resolve() for name in POLICY_FILES)}
        if resolved[0] == resolved[1] or any(path in reserved or path.exists() for path in resolved):
            raise ValueError("outputs must be distinct new report files")
        routing = json.loads((policy_dir / "routing.json").read_bytes())
        candidates = routing_candidates(routing)
        with database_snapshot(db_path) as (db, snapshot):
            rows = list(replay_inputs(db, snapshot, candidates, args.role, since))
        report = dict(role=args.role, since_utc=utc_text(since),
                      **summarize(rows, policy_dir, routing, candidates))
        contents = (json.dumps(report, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
                    markdown(report))
        for path, content in zip(outputs, contents):
            with path.open("x", encoding="utf-8") as stream:
                created.append(path)
                stream.write(content)
    except (OSError, ValueError, TypeError, AttributeError, KeyError, OverflowError, RuntimeError,
            metrics_ro.sqlite3.Error, subprocess.SubprocessError, KeyboardInterrupt):
        for path in created:
            with suppress(OSError):
                path.unlink(missing_ok=True)
        print("离线回放失败，请检查数据库副本、策略目录与报告参数。", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
