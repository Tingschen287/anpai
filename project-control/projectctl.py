#!/usr/bin/env python3
"""Local Graph Engineering control plane for projects in this workspace."""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import errno
import fcntl
import hashlib
import io
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import uuid
import warnings
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Iterator

try:
    import yaml
except ImportError as exc:  # pragma: no cover - environment failure
    raise SystemExit("projectctl requires PyYAML: install the 'yaml' package first") from exc


SCHEMA_VERSION = "1.0"
MAX_SNAPSHOT_FILE_BYTES = 50 * 1024 * 1024
MAX_SNAPSHOT_TOTAL_BYTES = 200 * 1024 * 1024
MAX_SNAPSHOT_FILES = 10_000
NODE_STATES = (
    "planned",
    "ready",
    "running",
    "submitted",
    "accepted",
    "rework",
    "blocked",
    "failed",
    "superseded",
)
ROUTE_CLASSES = ("economy", "balanced", "frontier", "human")
ROUTE_RANK = {name: index for index, name in enumerate(ROUTE_CLASSES)}
RISK_MIN_ROUTE = {
    "low": "economy",
    "medium": "balanced",
    "high": "frontier",
    "critical": "frontier",
}
NODE_KINDS = ("task", "review", "human_gate")
PLACEHOLDER_PATTERNS = (
    re.compile(r"<[^>\n]+>"),
    re.compile(r"\bYYYY-MM-DD\b"),
    re.compile(r"\bTODO\b", re.IGNORECASE),
    re.compile(r"\bTBD\b", re.IGNORECASE),
    # 「待补项」是名词（指别处的待办清单），不是没填的槽位。
    re.compile(r"待补(?!项)"),
)

# 代码块和行内代码里的尖括号是在描述格式，不是没填的空。
# 例：`references/source-<hash>.md` 说的是文件名长什么样；
#     `domains/<域>/<包>` 说的是路径模板。
# 不剥掉这些，占位符检查会天天误报，然后就没人看了。
CODE_FENCE_RE = re.compile(r"```.*?```|~~~.*?~~~", re.S)
INLINE_CODE_RE = re.compile(r"`[^`\n]*`")
CRITICAL_PROJECT_FILES = (
    "README.md",
    "AGENTS.md",
    "work-graph.yaml",
    "0.context/README.md",
    "1.design/decision-log.md",
    "1.design/model-routing.md",
    "4.eval/baseline.md",
    "4.eval/control/dingtalk-sync.yaml",
)
TRANSITIONS = {
    "node_started": ({"ready", "rework"}, "running"),
    "node_contract_amended": ({"running"}, "running"),
    "verification_failed": ({"running"}, "running"),
    "node_submitted": ({"running"}, "submitted"),
    "node_accepted": ({"submitted"}, "accepted"),
    "node_rework": ({"submitted"}, "rework"),
    "node_blocked": ({"ready", "running", "submitted", "rework"}, "blocked"),
    "node_resumed": ({"blocked", "failed"}, "ready"),
    "node_failed": ({"running", "submitted"}, "failed"),
    "node_superseded": ({"planned", "ready", "blocked", "failed"}, "superseded"),
}
# Opt-in per-project policies. An absent key means the feature is off and the
# controller behaves exactly as before the policy existed.
NODE_BUDGET_OVERRUN_FIELDS = ("max_extra_worker_rounds", "max_extra_frontier_calls")
CONTRACT_AMENDMENT_MODES = ("in_place",)


class ProjectCtlError(RuntimeError):
    """A user-actionable control-plane error."""


class MissingSnapshotSource(ProjectCtlError):
    """A declared snapshot source was absent when it was read."""


def utc_now() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds")


def canonical_json(value: Any) -> bytes:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")


def sha256_bytes(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    descriptor, temporary_name = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_path, path)
    finally:
        temporary_path.unlink(missing_ok=True)


def atomic_write_json(path: Path, value: Any) -> None:
    atomic_write_text(
        path,
        json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
    )


def resolve_project_root(candidate: str | None) -> Path:
    start = Path(candidate or Path.cwd()).expanduser().resolve()
    if start.is_file():
        start = start.parent
    for path in (start, *start.parents):
        if (path / "work-graph.yaml").is_file():
            return path
    raise ProjectCtlError(f"work-graph.yaml not found from {start}")


def safe_project_path(root: Path, relative: str, *, allow_url: bool = False) -> Path | None:
    if allow_url and re.match(r"^[a-z][a-z0-9+.-]*://", relative):
        return None
    path = Path(relative)
    if path.is_absolute():
        raise ProjectCtlError(f"absolute project path is not allowed: {relative}")
    resolved = (root / path).resolve()
    try:
        resolved.relative_to(root)
    except ValueError as exc:
        raise ProjectCtlError(f"path escapes project root: {relative}") from exc
    return resolved


def load_yaml(path: Path) -> dict[str, Any]:
    try:
        value = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        raise ProjectCtlError(f"cannot read YAML {path}: {exc}") from exc
    if not isinstance(value, dict):
        raise ProjectCtlError(f"YAML root must be a mapping: {path}")
    return value


def load_graph(root: Path) -> dict[str, Any]:
    return load_yaml(root / "work-graph.yaml")


def graph_sha256(root: Path) -> str:
    return sha256_file(root / "work-graph.yaml")


def load_readme_frontmatter(root: Path) -> dict[str, Any]:
    path = root / "README.md"
    text = path.read_text(encoding="utf-8")
    match = re.match(r"\A---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
    if not match:
        raise ProjectCtlError("README.md is missing YAML frontmatter")
    try:
        value = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ProjectCtlError(f"invalid README.md frontmatter: {exc}") from exc
    if not isinstance(value, dict):
        raise ProjectCtlError("README.md frontmatter must be a mapping")
    return value


def control_paths(root: Path, graph: dict[str, Any]) -> tuple[Path, Path]:
    state_control = graph.get("state_control", {})
    if not isinstance(state_control, dict):
        raise ProjectCtlError("state_control must be a mapping")
    missing = [
        key
        for key in ("event_log", "status_projection", "loop_log_directory")
        if key not in state_control
    ]
    if missing:
        raise ProjectCtlError(
            "state_control is missing required paths: " + ", ".join(missing)
        )
    event_relative = state_control.get("event_log", "4.eval/control/events.jsonl")
    status_relative = state_control.get("status_projection", "PROJECT-STATUS.md")
    loop_relative = state_control.get("loop_log_directory", "4.eval/loops")
    if (
        not isinstance(event_relative, str)
        or not isinstance(status_relative, str)
        or not isinstance(loop_relative, str)
    ):
        raise ProjectCtlError("state_control paths must be strings")
    if event_relative != "4.eval/control/events.jsonl":
        raise ProjectCtlError(
            "state_control.event_log must be '4.eval/control/events.jsonl'"
        )
    if status_relative != "PROJECT-STATUS.md":
        raise ProjectCtlError(
            "state_control.status_projection must be 'PROJECT-STATUS.md'"
        )
    if loop_relative != "4.eval/loops":
        raise ProjectCtlError(
            "state_control.loop_log_directory must be '4.eval/loops'"
        )
    event_path = safe_project_path(root, event_relative)
    status_path = safe_project_path(root, status_relative)
    assert event_path is not None and status_path is not None
    return event_path, status_path


@contextlib.contextmanager
def project_lock(root: Path) -> Iterator[None]:
    lock_path = root / "4.eval/control/.projectctl.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def read_events(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    events: list[dict[str, Any]] = []
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            value = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise ProjectCtlError(f"{path}:{line_number}: invalid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise ProjectCtlError(f"{path}:{line_number}: event must be an object")
        events.append(value)
    return events


def ledger_head_path(event_path: Path) -> Path:
    return event_path.parent / "ledger-head.json"


def make_ledger_head(event: dict[str, Any]) -> dict[str, Any]:
    head = {
        "schema_version": SCHEMA_VERSION,
        "project_id": event["project_id"],
        "seq": event["seq"],
        "event_id": event["event_id"],
        "event_sha256": event["event_sha256"],
    }
    head["head_sha256"] = sha256_bytes(canonical_json(head))
    return head


def write_ledger_head(event_path: Path, event: dict[str, Any]) -> None:
    atomic_write_json(ledger_head_path(event_path), make_ledger_head(event))


def append_event_unlocked(path: Path, event: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(
            json.dumps(event, ensure_ascii=False, sort_keys=True, allow_nan=False)
            + "\n"
        )
        handle.flush()
        os.fsync(handle.fileno())
    write_ledger_head(path, event)


def event_usage(
    *,
    worker_rounds: int = 0,
    frontier_calls: int = 0,
    input_tokens: int = 0,
    output_tokens: int = 0,
    cost_cny: float = 0.0,
    elapsed_seconds: float = 0.0,
) -> dict[str, int | float]:
    return {
        "worker_rounds": worker_rounds,
        "frontier_calls": frontier_calls,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cost_cny": cost_cny,
        "elapsed_seconds": elapsed_seconds,
    }


def make_event(
    *,
    events: list[dict[str, Any]],
    graph: dict[str, Any],
    graph_hash: str,
    event_type: str,
    idempotency_key: str,
    actor_id: str,
    actor_role: str,
    route_class: str | None,
    model: str | None,
    node_id: str | None = None,
    attempt: int | None = None,
    from_status: str | None = None,
    to_status: str | None = None,
    reason: str = "",
    evidence_refs: list[str] | None = None,
    usage: dict[str, int | float] | None = None,
    metadata: dict[str, Any] | None = None,
) -> dict[str, Any]:
    seq = len(events) + 1
    previous_hash = events[-1].get("event_sha256") if events else "0" * 64
    event = {
        "schema_version": SCHEMA_VERSION,
        "seq": seq,
        "event_id": f"evt_{seq:06d}_{uuid.uuid4().hex[:8]}",
        "idempotency_key": idempotency_key,
        "occurred_at": utc_now(),
        "project_id": graph["project_id"],
        "graph_revision": graph["graph_revision"],
        "graph_sha256": graph_hash,
        "event_type": event_type,
        "node_id": node_id,
        "attempt": attempt,
        "from_status": from_status,
        "to_status": to_status,
        "actor": {
            "id": actor_id,
            "role": actor_role,
            "route_class": route_class,
            "model": model,
        },
        "reason": reason,
        "evidence_refs": evidence_refs or [],
        "usage": usage or event_usage(),
        "metadata": metadata or {},
        "prev_event_sha256": previous_hash,
    }
    event["event_sha256"] = sha256_bytes(canonical_json(event))
    return event


def append_idempotent_event(
    path: Path, events: list[dict[str, Any]], event: dict[str, Any]
) -> tuple[dict[str, Any], bool]:
    key = event["idempotency_key"]
    existing = next((item for item in events if item.get("idempotency_key") == key), None)
    if existing is not None:
        return existing, False
    append_event_unlocked(path, event)
    events.append(event)
    return event, True


def nodes_by_id(graph: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {node["id"]: node for node in graph.get("nodes", [])}


def derive_ready(
    states: dict[str, str], node_map: dict[str, dict[str, Any]]
) -> dict[str, str]:
    derived = dict(states)
    for node_id, node in node_map.items():
        if derived[node_id] != "planned":
            continue
        if all(derived.get(dependency) == "accepted" for dependency in node["depends_on"]):
            derived[node_id] = "ready"
    return derived


def replay_states(
    graph: dict[str, Any], events: list[dict[str, Any]], *, validate_transitions: bool = True
) -> tuple[dict[str, str], list[str]]:
    node_map = nodes_by_id(graph)
    states = {node_id: "planned" for node_id in node_map}
    errors: list[str] = []
    for event in events:
        event_type = event.get("event_type")
        node_id = event.get("node_id")
        if event_type in {"project_initialized", "graph_validated", "external_sync"}:
            continue
        if event_type not in TRANSITIONS:
            errors.append(f"event {event.get('event_id')}: unknown event_type {event_type!r}")
            continue
        if node_id not in node_map:
            errors.append(f"event {event.get('event_id')}: unknown node {node_id!r}")
            continue
        states = derive_ready(states, node_map)
        current = states[node_id]
        allowed_from, expected_to = TRANSITIONS[event_type]
        from_status = event.get("from_status")
        to_status = event.get("to_status")
        if validate_transitions and current not in allowed_from:
            errors.append(
                f"event {event.get('event_id')}: {event_type} cannot start from {current}"
            )
        if validate_transitions and from_status != current:
            errors.append(
                f"event {event.get('event_id')}: from_status {from_status!r} != {current!r}"
            )
        if validate_transitions and to_status != expected_to:
            errors.append(
                f"event {event.get('event_id')}: to_status {to_status!r} != {expected_to!r}"
            )
        states[node_id] = expected_to
    return derive_ready(states, node_map), errors


def latest_start(events: list[dict[str, Any]], node_id: str) -> dict[str, Any] | None:
    starts = [
        event
        for event in events
        if event.get("event_type") == "node_started" and event.get("node_id") == node_id
    ]
    return starts[-1] if starts else None


def effective_node_spec_sha256(
    events: list[dict[str, Any]], start_event: dict[str, Any]
) -> Any:
    """Node spec hash the attempt is currently bound to.

    This is the start hash unless an owner-approved node_contract_amended event
    for the same attempt rebound it; the latest amendment wins.
    """
    effective = start_event.get("metadata", {}).get("node_spec_sha256")
    after_start = False
    for event in events:
        if event.get("event_id") == start_event.get("event_id"):
            after_start = True
            continue
        if (
            after_start
            and event.get("event_type") == "node_contract_amended"
            and event.get("node_id") == start_event.get("node_id")
            and event.get("attempt") == start_event.get("attempt")
        ):
            effective = event.get("metadata", {}).get("to_node_spec_sha256")
    return effective


def node_contract_drift(
    graph: dict[str, Any], events: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """running/submitted 节点里，当前规格哈希偏离已绑定哈希的那些。

    绑定点：running 取该 attempt 的 node_started，或其后最近一次
    node_contract_amended；submitted 取最近一次 node_submitted。这正是
    submit / review accept 各自比对的哈希，所以这里报出的漂移必然会让它们拒绝。
    只读，不写事件；也不进 ensure_valid，否则 block/review 这些恢复命令会被一起挡住。
    """
    node_map = nodes_by_id(graph)
    if not node_map or not events:
        return []
    states, _ = replay_states(graph, events)
    drifts: list[dict[str, Any]] = []
    for node_id, node in node_map.items():
        state = states.get(node_id)
        bound_event: dict[str, Any] | None = None
        bound_hash: Any = None
        if state == "running":
            start_event = latest_start(events, node_id)
            if start_event is None:
                continue
            bound_event = start_event
            bound_hash = start_event.get("metadata", {}).get("node_spec_sha256")
            for event in events[events.index(start_event) + 1 :]:
                if (
                    event.get("event_type") == "node_contract_amended"
                    and event.get("node_id") == node_id
                    and event.get("attempt") == start_event.get("attempt")
                ):
                    bound_event = event
                    bound_hash = event.get("metadata", {}).get("to_node_spec_sha256")
        elif state == "submitted":
            bound_event = next(
                (
                    event
                    for event in reversed(events)
                    if event.get("event_type") == "node_submitted"
                    and event.get("node_id") == node_id
                ),
                None,
            )
            if bound_event is None:
                continue
            bound_hash = bound_event.get("metadata", {}).get("node_spec_sha256")
        else:
            continue
        # 绑定哈希缺失或畸形属于账本问题，由 validate_evidence 另行报告。
        if not isinstance(bound_hash, str) or not bound_hash:
            continue
        current_hash = node_spec_sha256(node)
        if current_hash == bound_hash:
            continue
        drifts.append(
            {
                "node_id": node_id,
                "state": state,
                "attempt": bound_event.get("attempt"),
                "bound_event_id": bound_event.get("event_id"),
                "bound_event_type": bound_event.get("event_type"),
                "bound_graph_revision": bound_event.get("graph_revision"),
                "bound_node_spec_sha256": bound_hash,
                "current_node_spec_sha256": current_hash,
            }
        )
    return drifts


def node_contract_drift_message(drift: dict[str, Any], *, amendment_enabled: bool) -> str:
    node_id = drift["node_id"]
    head = (
        f"节点规格漂移：节点 {node_id} 处于 {drift['state']}（attempt {drift['attempt']}），"
        f"但 work-graph.yaml 中它的当前规格哈希 {drift['current_node_spec_sha256'][:12]} "
        f"与 {drift['bound_event_type']} 事件 {drift['bound_event_id']}"
        f"（graph_revision {drift['bound_graph_revision']}）绑定的 "
        f"{drift['bound_node_spec_sha256'][:12]} 不一致"
    )
    revert = "把该节点规格改回绑定版本（仍需递增 graph_revision 并 init）"
    if drift["state"] == "running":
        if amendment_enabled:
            amend = (
                f"或由 owner 认可后运行 amend {node_id} --owner-quote '<owner 原话>' "
                "--reason '<原因>'，在同一 attempt 内绑定新规格"
            )
        else:
            amend = (
                "本项目未开启 policies.contract_amendment，不能用 amend 原地修订"
            )
        return (
            f"{head}；不处理的话 submit 必然被拒。恢复：{revert}；"
            f"或 block {node_id} → resume {node_id} → 重新 start（开新 attempt，"
            f"按新规格执行）；{amend}"
        )
    return (
        f"{head}；不处理的话 review accept 必然被拒。恢复：{revert}后正常评审；"
        f"或由 reviewer 记 review {node_id} --decision rework（procedural rework，"
        "blocker 注明规格在提交后被修改），再按新规格 start 新 attempt；"
        "amend 不适用于 submitted 节点"
    )


def node_contract_drift_errors(root: Path) -> list[str]:
    """validate/status 用的漂移报告；读不了 Graph 或账本时返回空，由原有校验报错。"""
    try:
        graph = load_graph(root)
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        drifts = node_contract_drift(graph, events)
    except (ProjectCtlError, OSError, ValueError, KeyError, TypeError, AttributeError):
        return []
    amendment_enabled = contract_amendment_enabled(graph)
    return [
        node_contract_drift_message(drift, amendment_enabled=amendment_enabled)
        for drift in drifts
    ]


def attempt_count(events: list[dict[str, Any]], node_id: str) -> int:
    return sum(
        1
        for event in events
        if event.get("event_type") == "node_started" and event.get("node_id") == node_id
    )


REVIEWER_ROLES = frozenset({"reviewer"})


def event_actor_role(event: dict[str, Any]) -> str:
    actor = event.get("actor")
    if isinstance(actor, dict) and actor.get("role"):
        return str(actor["role"])
    return "executor"


def accumulated_usage(
    events: list[dict[str, Any]],
    node_id: str | None = None,
    *,
    exclude_roles: frozenset[str] | None = None,
) -> dict[str, int | float]:
    total: dict[str, int | float] = event_usage()
    for event in events:
        if node_id is not None and event.get("node_id") != node_id:
            continue
        if exclude_roles is not None and event_actor_role(event) in exclude_roles:
            continue
        usage = event.get("usage", {})
        if not isinstance(usage, dict):
            continue
        for key in total:
            value = usage.get(key, 0)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total[key] += value
    return total


def route_meets(actual: str, required: str) -> bool:
    if actual == "human":
        return True
    if required == "human":
        return actual == "human"
    return ROUTE_RANK.get(actual, -1) >= ROUTE_RANK.get(required, 99)


# 只给人看的字段：不进节点规格哈希，运行中或已提交的节点补改它不算规格漂移。
NODE_DISPLAY_FIELDS = ("name",)


def node_spec_sha256(node: dict[str, Any]) -> str:
    spec = {key: value for key, value in node.items() if key not in NODE_DISPLAY_FIELDS}
    return sha256_bytes(canonical_json(spec))


def node_code(node_id: str, all_ids: list[str]) -> str:
    """节点 id 里能唯一认出它的最短前缀段：n003_build_auth_server → n003。"""
    parts = node_id.split("_")
    for size in range(1, len(parts) + 1):
        prefix = "_".join(parts[:size])
        matches = [
            other for other in all_ids if other == prefix or other.startswith(prefix + "_")
        ]
        if matches == [node_id]:
            return prefix
    return node_id


def node_label(node: dict[str, Any], all_ids: list[str]) -> str:
    """汇报和状态页里称呼节点的写法：简称 + 编号；没有简称时用 id。"""
    name = node.get("name")
    if isinstance(name, str) and name.strip():
        return f"{name.strip()} {node_code(node['id'], all_ids)}"
    return node["id"]


def node_budget_overrun_policy(graph: dict[str, Any]) -> dict[str, int] | None:
    """Soft node-budget allowance, or None when the project has not opted in."""
    policies = graph.get("policies")
    if not isinstance(policies, dict):
        return None
    # An explicit null is the same as an absent key: feature off.
    configured = policies.get("node_budget_overrun")
    if not isinstance(configured, dict):
        return None
    allowance: dict[str, int] = {}
    for field in NODE_BUDGET_OVERRUN_FIELDS:
        value = configured.get(field, 0)
        valid = isinstance(value, int) and not isinstance(value, bool) and value >= 0
        allowance[field] = value if valid else 0
    return allowance


def contract_amendment_enabled(graph: dict[str, Any]) -> bool:
    policies = graph.get("policies")
    return isinstance(policies, dict) and policies.get("contract_amendment") == "in_place"


def check_positive_integer(value: Any, label: str, errors: list[str], *, allow_zero: bool = False) -> None:
    minimum = 0 if allow_zero else 1
    if not isinstance(value, int) or isinstance(value, bool) or value < minimum:
        errors.append(f"{label} must be an integer >= {minimum}")


def check_nonnegative_number(value: Any, label: str, errors: list[str], *, nullable: bool) -> None:
    if nullable and value is None:
        return
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or (isinstance(value, float) and not math.isfinite(value))
        or value < 0
    ):
        errors.append(f"{label} must be a non-negative number" + (" or null" if nullable else ""))


def check_positive_number(value: Any, label: str, errors: list[str]) -> None:
    if (
        not isinstance(value, (int, float))
        or isinstance(value, bool)
        or (isinstance(value, float) and not math.isfinite(value))
        or value <= 0
    ):
        errors.append(f"{label} must be a finite number > 0")


def placeholder_hits(path: Path) -> list[str]:
    if not path.is_file():
        return ["missing"]
    text = path.read_text(encoding="utf-8", errors="replace")
    # Reusable examples may intentionally show placeholder syntax. Only executable
    # project content outside fenced examples is an admission gate.
    text = re.sub(r"`{3,}.*?`{3,}", "", text, flags=re.DOTALL)
    hits: list[str] = []
    scannable = INLINE_CODE_RE.sub(" ", CODE_FENCE_RE.sub(" ", text))
    for pattern in PLACEHOLDER_PATTERNS:
        match = pattern.search(scannable)
        if match:
            hits.append(match.group(0))
    return hits


def path_prefix_overlap(first: str, second: str) -> bool:
    first_parts = Path(first).parts
    second_parts = Path(second).parts
    shortest = min(len(first_parts), len(second_parts))
    return first_parts[:shortest] == second_parts[:shortest]


def normalized_project_relative(root: Path, relative: str) -> str:
    path = safe_project_path(root, relative)
    assert path is not None
    normalized = path.relative_to(root).as_posix()
    return normalized or "."


def protected_control_overlap(root: Path, relative: str) -> bool:
    normalized = normalized_project_relative(root, relative)
    return any(
        path_prefix_overlap(normalized, protected)
        for protected in (
            "work-graph.yaml",
            "PROJECT-STATUS.md",
            "4.eval/control",
        )
    )


def path_is_within(root: Path, child: str, parent: str) -> bool:
    child_parts = Path(normalized_project_relative(root, child)).parts
    parent_parts = Path(normalized_project_relative(root, parent)).parts
    return child_parts[: len(parent_parts)] == parent_parts


def dependency_closure(node_id: str, node_map: dict[str, dict[str, Any]]) -> set[str]:
    result: set[str] = set()
    stack = list(node_map[node_id]["depends_on"])
    while stack:
        dependency = stack.pop()
        if dependency in result or dependency not in node_map:
            continue
        result.add(dependency)
        stack.extend(node_map[dependency]["depends_on"])
    return result


def validate_graph_static(root: Path, graph: dict[str, Any]) -> list[str]:
    errors: list[str] = []
    if str(graph.get("schema_version")) != SCHEMA_VERSION:
        errors.append(f"schema_version must be {SCHEMA_VERSION!r}")
    project_id = graph.get("project_id")
    if not isinstance(project_id, str) or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+", project_id):
        errors.append("project_id must be lowercase kebab-case with at least one hyphen")
    if not isinstance(graph.get("graph_revision"), int) or graph.get("graph_revision", 0) < 1:
        errors.append("graph_revision must be a positive integer")
    try:
        control_paths(root, graph)
    except ProjectCtlError as exc:
        errors.append(str(exc))

    try:
        frontmatter = load_readme_frontmatter(root)
    except ProjectCtlError as exc:
        errors.append(str(exc))
    else:
        if frontmatter.get("project-id") != project_id:
            errors.append("README project-id must equal work-graph project_id")
        if frontmatter.get("execution-mode") != "graph":
            errors.append("README execution-mode must be 'graph'")
        if frontmatter.get("risk-tier") not in RISK_MIN_ROUTE:
            errors.append("README risk-tier must be low|medium|high|critical")
        if root.name != project_id:
            errors.append(f"project directory name {root.name!r} must equal project_id {project_id!r}")

    policies = graph.get("policies")
    if not isinstance(policies, dict):
        errors.append("policies must be a mapping")
        policies = {}
    check_positive_integer(policies.get("max_parallel_nodes"), "policies.max_parallel_nodes", errors)
    if policies.get("independent_review_required") is not True:
        errors.append("policies.independent_review_required must be true")
    if policies.get("evidence_required_before_submission") is not True:
        errors.append("policies.evidence_required_before_submission must be true")
    project_budget = policies.get("project_budget")
    if not isinstance(project_budget, dict):
        errors.append("policies.project_budget must be a mapping")
        project_budget = {}
    check_positive_integer(
        project_budget.get("max_worker_rounds"),
        "policies.project_budget.max_worker_rounds",
        errors,
    )
    check_positive_integer(
        project_budget.get("max_frontier_calls"),
        "policies.project_budget.max_frontier_calls",
        errors,
        allow_zero=True,
    )
    check_positive_integer(
        project_budget.get("soft_token_budget"),
        "policies.project_budget.soft_token_budget",
        errors,
    )
    check_nonnegative_number(
        project_budget.get("max_cost_cny"),
        "policies.project_budget.max_cost_cny",
        errors,
        nullable=True,
    )
    check_positive_number(
        project_budget.get("max_elapsed_hours"),
        "policies.project_budget.max_elapsed_hours",
        errors,
    )
    # Opt-in policies: an absent key or an explicit null means "off".
    if policies.get("node_budget_overrun") is not None:
        overrun = policies["node_budget_overrun"]
        if not isinstance(overrun, dict):
            errors.append("policies.node_budget_overrun must be a mapping")
        else:
            for field in NODE_BUDGET_OVERRUN_FIELDS:
                check_positive_integer(
                    overrun.get(field),
                    f"policies.node_budget_overrun.{field}",
                    errors,
                    allow_zero=True,
                )
            unknown = sorted(str(key) for key in overrun if key not in NODE_BUDGET_OVERRUN_FIELDS)
            if unknown:
                errors.append(
                    "policies.node_budget_overrun has unknown keys: " + ", ".join(unknown)
                )
    if (
        policies.get("contract_amendment") is not None
        and policies["contract_amendment"] not in CONTRACT_AMENDMENT_MODES
    ):
        errors.append(
            f"policies.contract_amendment must be one of {CONTRACT_AMENDMENT_MODES} "
            "or absent/null"
        )

    nodes = graph.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        errors.append("nodes must be a non-empty list")
        return errors

    node_map: dict[str, dict[str, Any]] = {}
    required_fields = (
        "id",
        "title",
        "kind",
        "objective",
        "depends_on",
        "risk",
        "route_class",
        "owner_role",
        "read_scope",
        "write_scope",
        "resources",
        "deliverables",
        "verification",
        "budget",
        "review_policy",
        "stop_conditions",
    )
    for index, node in enumerate(nodes):
        label = f"nodes[{index}]"
        if not isinstance(node, dict):
            errors.append(f"{label} must be a mapping")
            continue
        for field in required_fields:
            if field not in node:
                errors.append(f"{label}.{field} is required")
        node_id = node.get("id")
        if not isinstance(node_id, str) or not re.fullmatch(r"[a-z][a-z0-9_]*", node_id):
            errors.append(f"{label}.id must be snake_case")
            continue
        if node_id in node_map:
            errors.append(f"duplicate node id: {node_id}")
            continue
        node_map[node_id] = node

    for node_id, node in node_map.items():
        label = f"node {node_id}"
        if node.get("kind") not in NODE_KINDS:
            errors.append(f"{label}.kind must be one of {NODE_KINDS}")
        if not isinstance(node.get("title"), str) or not node.get("title", "").strip():
            errors.append(f"{label}.title must be non-empty")
        if "name" in node and (
            not isinstance(node["name"], str) or not node["name"].strip()
        ):
            errors.append(f"{label}.name must be a non-empty short Chinese name when present")
        if not isinstance(node.get("objective"), str) or not node.get("objective", "").strip():
            errors.append(f"{label}.objective must be non-empty")
        risk = node.get("risk")
        if risk not in RISK_MIN_ROUTE:
            errors.append(f"{label}.risk must be low|medium|high|critical")
        route_class = node.get("route_class")
        if route_class not in ROUTE_CLASSES:
            errors.append(f"{label}.route_class must be one of {ROUTE_CLASSES}")
        elif risk in RISK_MIN_ROUTE and not route_meets(route_class, RISK_MIN_ROUTE[risk]):
            errors.append(
                f"{label}.route_class {route_class!r} is below the {risk} minimum "
                f"{RISK_MIN_ROUTE[risk]!r}"
            )
        if node.get("kind") == "human_gate" and route_class != "human":
            errors.append(f"{label} human_gate must use route_class 'human'")
        if not isinstance(node.get("owner_role"), str) or not node.get("owner_role", "").strip():
            errors.append(f"{label}.owner_role must be non-empty")

        dependencies = node.get("depends_on")
        if not isinstance(dependencies, list) or not all(
            isinstance(item, str) for item in dependencies
        ):
            errors.append(f"{label}.depends_on must be a list of node IDs")
            dependencies = []
        for dependency in dependencies:
            if dependency == node_id:
                errors.append(f"{label} cannot depend on itself")
            elif dependency not in node_map:
                errors.append(f"{label} depends on unknown node {dependency!r}")

        for field in ("read_scope", "write_scope", "resources", "deliverables"):
            values = node.get(field)
            if not isinstance(values, list) or not values or not all(
                isinstance(item, str) and item.strip() for item in values
            ):
                errors.append(f"{label}.{field} must be a non-empty list of strings")
                continue
            if field in {"write_scope", "deliverables"}:
                for value in values:
                    try:
                        safe_project_path(root, value)
                    except ProjectCtlError as exc:
                        errors.append(f"{label}.{field}: {exc}")
                        continue
                    if protected_control_overlap(root, value):
                        errors.append(
                            f"{label}.{field} overlaps protected control state: {value}"
                        )

        expected_goal = f"3.prompts/goals/{node_id}.md"
        resources = node.get("resources", [])
        if isinstance(resources, list) and expected_goal not in resources:
            errors.append(f"{label}.resources must include {expected_goal}")
        expected_loop_log = f"4.eval/loops/{node_id}.md"
        write_scope = node.get("write_scope", [])
        if isinstance(write_scope, list) and not any(
            isinstance(scope, str)
            and path_is_within(root, expected_loop_log, scope)
            for scope in write_scope
        ):
            errors.append(
                f"{label}.write_scope must include the durable loop log "
                f"{expected_loop_log}"
            )

        deliverables = node.get("deliverables", [])
        if isinstance(deliverables, list) and isinstance(write_scope, list):
            for deliverable in deliverables:
                if not isinstance(deliverable, str):
                    continue
                if not any(
                    isinstance(scope, str)
                    and path_is_within(root, deliverable, scope)
                    for scope in write_scope
                ):
                    errors.append(
                        f"{label}.deliverables path is outside write_scope: {deliverable}"
                    )

        workdir = node.get("workdir", ".")
        if not isinstance(workdir, str):
            errors.append(f"{label}.workdir must be a string")
        else:
            try:
                safe_project_path(root, workdir)
            except ProjectCtlError as exc:
                errors.append(f"{label}.workdir: {exc}")

        verification = node.get("verification")
        if not isinstance(verification, dict):
            errors.append(f"{label}.verification must be a mapping")
            verification = {}
        commands = verification.get("commands")
        criteria = verification.get("acceptance_criteria")
        if not isinstance(commands, list) or not all(isinstance(item, str) for item in commands):
            errors.append(f"{label}.verification.commands must be a list of strings")
            commands = []
        if node.get("kind") != "human_gate" and not commands:
            errors.append(f"{label} requires at least one deterministic verification command")
        if not isinstance(criteria, list) or not criteria or not all(
            isinstance(item, str) and item.strip() for item in criteria
        ):
            errors.append(f"{label}.verification.acceptance_criteria must be non-empty")
        evidence_paths = verification.get("evidence_paths")
        if not isinstance(evidence_paths, list) or not evidence_paths or not all(
            isinstance(item, str) and item.strip() for item in evidence_paths
        ):
            errors.append(f"{label}.verification.evidence_paths must be non-empty")
        else:
            for value in evidence_paths:
                try:
                    safe_project_path(root, value)
                except ProjectCtlError as exc:
                    errors.append(f"{label}.verification.evidence_paths: {exc}")
                    continue
                if protected_control_overlap(root, value):
                    errors.append(
                        f"{label}.verification.evidence_paths overlaps protected "
                        f"control state: {value}"
                    )
            if expected_loop_log not in evidence_paths:
                errors.append(
                    f"{label}.verification.evidence_paths must include durable "
                    f"loop log {expected_loop_log}"
                )

        budget = node.get("budget")
        if not isinstance(budget, dict):
            errors.append(f"{label}.budget must be a mapping")
            budget = {}
        check_positive_integer(
            budget.get("max_worker_rounds"), f"{label}.budget.max_worker_rounds", errors
        )
        check_positive_integer(
            budget.get("max_frontier_calls"),
            f"{label}.budget.max_frontier_calls",
            errors,
            allow_zero=True,
        )
        check_positive_integer(
            budget.get("soft_token_budget"), f"{label}.budget.soft_token_budget", errors
        )
        check_nonnegative_number(
            budget.get("max_cost_cny"),
            f"{label}.budget.max_cost_cny",
            errors,
            nullable=True,
        )
        check_positive_number(
            budget.get("max_elapsed_minutes"),
            f"{label}.budget.max_elapsed_minutes",
            errors,
        )

        review_policy = node.get("review_policy")
        if not isinstance(review_policy, dict):
            errors.append(f"{label}.review_policy must be a mapping")
            review_policy = {}
        if review_policy.get("required") is not True:
            errors.append(f"{label}.review_policy.required must be true")
        if review_policy.get("independent_from_executor") is not True:
            errors.append(f"{label}.review_policy.independent_from_executor must be true")
        review_route = review_policy.get("route_class")
        if review_route not in ROUTE_CLASSES:
            errors.append(f"{label}.review_policy.route_class must be one of {ROUTE_CLASSES}")
        elif route_class in ROUTE_CLASSES and not route_meets(review_route, route_class):
            errors.append(f"{label} reviewer route cannot be below executor route")
        if not isinstance(review_policy.get("reviewer_role"), str):
            errors.append(f"{label}.review_policy.reviewer_role must be a string")

        stop_conditions = node.get("stop_conditions")
        if not isinstance(stop_conditions, dict):
            errors.append(f"{label}.stop_conditions must be a mapping")
        else:
            for field in ("success", "blocked", "failed", "budget", "safety"):
                if not isinstance(stop_conditions.get(field), str) or not stop_conditions[
                    field
                ].strip():
                    errors.append(f"{label}.stop_conditions.{field} is required")

    if len(node_map) == len(nodes):
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(node_id: str) -> None:
            if node_id in visiting:
                errors.append(f"dependency cycle includes {node_id}")
                return
            if node_id in visited:
                return
            visiting.add(node_id)
            for dependency in node_map[node_id].get("depends_on", []):
                if dependency in node_map:
                    visit(dependency)
            visiting.remove(node_id)
            visited.add(node_id)

        for node_id in node_map:
            visit(node_id)

        closures = {node_id: dependency_closure(node_id, node_map) for node_id in node_map}
        node_ids = list(node_map)
        for index, first_id in enumerate(node_ids):
            for second_id in node_ids[index + 1 :]:
                if first_id in closures[second_id] or second_id in closures[first_id]:
                    continue
                first_writes = node_map[first_id].get("write_scope", [])
                second_writes = node_map[second_id].get("write_scope", [])
                if any(
                    path_prefix_overlap(first, second)
                    for first in first_writes
                    for second in second_writes
                ):
                    errors.append(
                        f"parallel-capable nodes {first_id!r} and {second_id!r} "
                        "have overlapping write_scope"
                    )

    for relative in CRITICAL_PROJECT_FILES:
        path = root / relative
        for hit in placeholder_hits(path):
            errors.append(f"{relative}: unresolved placeholder {hit!r}")

    for node_id, node in node_map.items():
        for resource in node.get("resources", []):
            path = safe_project_path(root, resource, allow_url=True)
            if path is not None and not path.exists():
                errors.append(f"node {node_id}.resources missing: {resource}")
            elif path is not None and path.suffix.lower() in {
                ".md",
                ".yaml",
                ".yml",
                ".json",
                ".txt",
            }:
                for hit in placeholder_hits(path):
                    errors.append(
                        f"node {node_id}.resources {resource}: unresolved placeholder {hit!r}"
                    )
    return errors


def validate_event_envelope(
    graph: dict[str, Any],
    events: list[dict[str, Any]],
    current_graph_hash: str,
    *,
    require_current_validation: bool = True,
) -> list[str]:
    errors: list[str] = []
    if not events:
        return ["event ledger is not initialized; run projectctl init"]
    initialized = [
        (index, event)
        for index, event in enumerate(events, start=1)
        if event.get("event_type") == "project_initialized"
    ]
    if len(initialized) != 1:
        errors.append("event ledger must contain exactly one project_initialized event")
    elif initialized[0][0] != 1:
        errors.append("project_initialized must be the first event")

    seen_ids: set[str] = set()
    seen_keys: set[str] = set()
    validated_pairs: set[tuple[int, str]] = set()
    overrun_policy_enabled = node_budget_overrun_policy(graph) is not None
    previous_hash = "0" * 64
    previous_revision = 0
    for index, event in enumerate(events, start=1):
        label = f"event line {index}"
        if str(event.get("schema_version")) != SCHEMA_VERSION:
            errors.append(f"{label}: schema_version must be {SCHEMA_VERSION}")
        if event.get("seq") != index:
            errors.append(f"{label}: seq must be {index}")
        event_id = event.get("event_id")
        if not isinstance(event_id, str) or not event_id:
            errors.append(f"{label}: event_id is required")
        elif event_id in seen_ids:
            errors.append(f"{label}: duplicate event_id {event_id}")
        seen_ids.add(event_id)
        key = event.get("idempotency_key")
        if not isinstance(key, str) or not key:
            errors.append(f"{label}: idempotency_key is required")
        elif key in seen_keys:
            errors.append(f"{label}: duplicate idempotency_key {key}")
        seen_keys.add(key)
        if event.get("project_id") != graph.get("project_id"):
            errors.append(f"{label}: project_id mismatch")
        revision = event.get("graph_revision")
        if not isinstance(revision, int) or revision < 1 or revision > graph.get(
            "graph_revision", 0
        ):
            errors.append(f"{label}: invalid graph_revision")
        elif revision < previous_revision:
            errors.append(f"{label}: graph_revision must be monotonic")
        else:
            previous_revision = revision
        event_graph_hash = event.get("graph_sha256")
        if not isinstance(event_graph_hash, str) or not re.fullmatch(
            r"[0-9a-f]{64}", event_graph_hash
        ):
            errors.append(f"{label}: graph_sha256 must be a lowercase SHA-256")
        if not isinstance(event.get("occurred_at"), str):
            errors.append(f"{label}: occurred_at is required")
        event_type = event.get("event_type")
        if not isinstance(event_type, str) or not event_type:
            errors.append(f"{label}: event_type is required")
        actor = event.get("actor")
        if not isinstance(actor, dict) or not isinstance(actor.get("id"), str):
            errors.append(f"{label}: actor.id is required")
        elif (
            not isinstance(actor.get("role"), str)
            or actor.get("route_class") not in {*ROUTE_CLASSES, None}
            or not isinstance(actor.get("model"), (str, type(None)))
        ):
            errors.append(f"{label}: actor envelope is invalid")
        if not isinstance(event.get("reason"), str):
            errors.append(f"{label}: reason must be a string")
        evidence_refs = event.get("evidence_refs")
        if not isinstance(evidence_refs, list) or not all(
            isinstance(item, str) for item in evidence_refs
        ):
            errors.append(f"{label}: evidence_refs must be a list of strings")
        if not isinstance(event.get("metadata"), dict):
            errors.append(f"{label}: metadata must be a mapping")
        elif overrun_policy_enabled and "budget_overrun" in event["metadata"]:
            # Only checked for projects that opted in; elsewhere the key is
            # opaque metadata exactly as before the policy existed.
            overrun = event["metadata"]["budget_overrun"]
            if not isinstance(overrun, list) or not overrun or not all(
                isinstance(item, str) and item for item in overrun
            ):
                errors.append(
                    f"{label}: metadata.budget_overrun must be a non-empty list of strings"
                )
        if event.get("prev_event_sha256") != previous_hash:
            errors.append(f"{label}: prev_event_sha256 chain mismatch")
        claimed_event_hash = event.get("event_sha256")
        event_without_hash = dict(event)
        event_without_hash.pop("event_sha256", None)
        try:
            actual_event_hash = sha256_bytes(canonical_json(event_without_hash))
        except (TypeError, ValueError) as exc:
            errors.append(f"{label}: event is not canonical JSON: {exc}")
            actual_event_hash = ""
        else:
            if claimed_event_hash != actual_event_hash:
                errors.append(f"{label}: event_sha256 mismatch")
        previous_hash = claimed_event_hash if isinstance(claimed_event_hash, str) else ""
        usage = event.get("usage")
        if not isinstance(usage, dict):
            errors.append(f"{label}: usage must be a mapping")
        else:
            for field in event_usage():
                value = usage.get(field)
                if (
                    not isinstance(value, (int, float))
                    or isinstance(value, bool)
                    or (isinstance(value, float) and not math.isfinite(value))
                    or value < 0
                ):
                    errors.append(f"{label}: usage.{field} must be non-negative")
                elif field in {
                    "worker_rounds",
                    "frontier_calls",
                    "input_tokens",
                    "output_tokens",
                } and not isinstance(value, int):
                    errors.append(f"{label}: usage.{field} must be an integer")
        pair = (
            revision if isinstance(revision, int) else -1,
            event_graph_hash if isinstance(event_graph_hash, str) else "",
        )
        if event_type == "graph_validated":
            metadata = event.get("metadata", {})
            if metadata.get("graph_sha256") != event_graph_hash:
                errors.append(f"{label}: graph_validated metadata hash mismatch")
            validated_pairs.add(pair)
        elif event_type != "project_initialized" and pair not in validated_pairs:
            errors.append(
                f"{label}: event references a graph revision/hash that was not validated first"
            )

    current_pair = (graph.get("graph_revision"), current_graph_hash)
    if require_current_validation and current_pair not in validated_pairs:
        errors.append(
            "current graph revision/hash is not validated; increment graph_revision "
            "for amendments and run projectctl init"
        )
    _, transition_errors = replay_states(graph, events)
    return errors + transition_errors


def verify_hashed_json(path: Path, expected_hash: str, hash_field: str) -> dict[str, Any]:
    if not path.is_file():
        raise ProjectCtlError(f"evidence file missing: {path}")
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise ProjectCtlError(f"evidence file must contain an object: {path}")
    embedded_hash = value.get(hash_field)
    without_hash = dict(value)
    without_hash.pop(hash_field, None)
    actual_hash = sha256_bytes(canonical_json(without_hash))
    if embedded_hash != actual_hash or expected_hash != actual_hash:
        raise ProjectCtlError(f"evidence hash mismatch: {path}")
    return value


def validate_ledger_head(
    event_path: Path,
    graph: dict[str, Any],
    events: list[dict[str, Any]],
) -> list[str]:
    if not events:
        return []
    path = ledger_head_path(event_path)
    if not path.is_file():
        return [f"ledger head is missing: {path}"]
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return [f"cannot read ledger head {path}: {exc}"]
    if not isinstance(raw, dict):
        return [f"ledger head must be an object: {path}"]
    embedded_hash = raw.get("head_sha256")
    without_hash = dict(raw)
    without_hash.pop("head_sha256", None)
    try:
        actual_hash = sha256_bytes(canonical_json(without_hash))
    except (TypeError, ValueError) as exc:
        return [f"ledger head is not canonical JSON: {exc}"]
    errors: list[str] = []
    if embedded_hash != actual_hash:
        errors.append("ledger head hash mismatch")
    latest = events[-1]
    expected = {
        "schema_version": SCHEMA_VERSION,
        "project_id": graph.get("project_id"),
        "seq": latest.get("seq"),
        "event_id": latest.get("event_id"),
        "event_sha256": latest.get("event_sha256"),
    }
    for field, value in expected.items():
        if raw.get(field) != value:
            errors.append(
                f"ledger head {field} mismatch; event ledger may be truncated"
            )
    return errors


def validate_snapshot_descriptor(
    root: Path,
    descriptor: Any,
    *,
    label: str,
    required_prefix: str,
    require_file: bool = False,
) -> list[str]:
    errors: list[str] = []
    if not isinstance(descriptor, dict):
        return [f"{label}: snapshot descriptor must be a mapping"]
    source_relative = descriptor.get("source_path")
    snapshot_relative = descriptor.get("snapshot_path")
    if not isinstance(source_relative, str) or not source_relative:
        errors.append(f"{label}: source_path is required")
    if not isinstance(snapshot_relative, str) or not snapshot_relative:
        errors.append(f"{label}: snapshot_path is required")
        return errors
    try:
        if not path_is_within(root, snapshot_relative, required_prefix):
            errors.append(
                f"{label}: snapshot_path must be under {required_prefix}"
            )
        current = artifact_descriptor(root, snapshot_relative)
    except ProjectCtlError as exc:
        errors.append(f"{label}: {exc}")
        return errors
    if require_file and current.get("type") != "file":
        errors.append(f"{label}: snapshot must be a file")
    for field in ("type", "sha256", "size_bytes"):
        if descriptor.get(field) != current.get(field):
            errors.append(
                f"{label}: immutable snapshot drift {snapshot_relative} ({field})"
            )
    return errors


def validate_evidence(
    root: Path, graph: dict[str, Any], events: list[dict[str, Any]]
) -> list[str]:
    errors: list[str] = []
    node_map = nodes_by_id(graph)
    starts: dict[tuple[str, int], dict[str, Any]] = {}
    latest_attempts: dict[Any, Any] = {}
    # Attempts whose contract was rebound in place: key -> latest to-hash.
    amended_specs: dict[tuple[str, int], Any] = {}
    amended_revisions: dict[tuple[str, int], Any] = {}
    validated_graphs: set[tuple[Any, Any]] = set()
    submitted_manifests: dict[tuple[str, int], dict[str, Any]] = {}
    amendment_enabled = contract_amendment_enabled(graph)
    for event in events:
        event_type = event.get("event_type")
        node_id = event.get("node_id")
        attempt = event.get("attempt")
        key = (node_id, attempt)
        if event_type == "graph_validated":
            validated_graphs.add((event.get("graph_revision"), event.get("graph_sha256")))
        if event_type == "node_contract_amended":
            # Amendments from earlier graph revisions stay valid after the
            # policy is switched off (that switch needs a revision bump). One
            # stamped with the current revision while the policy is off cannot
            # have been written legitimately. Running-state is enforced by
            # replay_states via TRANSITIONS.
            label = f"event {event.get('event_id')}"
            metadata = event.get("metadata", {})
            if not amendment_enabled and event.get("graph_revision") == graph.get(
                "graph_revision"
            ):
                errors.append(
                    f"{label}: amendment recorded at the current graph revision "
                    "while policies.contract_amendment is off"
                )
            start = starts.get(key)
            if start is None:
                errors.append(f"{label}: amendment has no matching node_started")
                continue
            if latest_attempts.get(node_id) != attempt:
                errors.append(
                    f"{label}: amendment attempt is not the node's latest started attempt"
                )
            if event.get("actor", {}).get("id") == start.get("actor", {}).get("id"):
                errors.append(
                    f"{label}: amendment actor equals the attempt's executor"
                )
            # Mirror the amend command's preconditions so a hand-written event
            # cannot claim what the command would have refused.
            amender_role = event.get("actor", {}).get("role")
            current_node = node_map.get(node_id)
            if amender_role == start.get("actor", {}).get("role") or (
                current_node is not None and amender_role == current_node.get("owner_role")
            ):
                errors.append(f"{label}: amendment actor role is the executor role")
            revision = event.get("graph_revision")
            previous_revision = amended_revisions.get(key, start.get("graph_revision"))
            if (
                not isinstance(revision, int)
                or not isinstance(previous_revision, int)
                or revision <= previous_revision
            ):
                errors.append(
                    f"{label}: amendment graph_revision must be greater than the "
                    "attempt's start or previous amendment revision"
                )
            if (revision, event.get("graph_sha256")) not in validated_graphs:
                errors.append(
                    f"{label}: amendment graph revision/hash has no prior graph_validated"
                )
            from_hash = metadata.get("from_node_spec_sha256")
            to_hash = metadata.get("to_node_spec_sha256")
            expected_from = amended_specs.get(
                key, start.get("metadata", {}).get("node_spec_sha256")
            )
            if from_hash != expected_from:
                errors.append(
                    f"{label}: amendment from_node_spec_sha256 does not match the "
                    "attempt's effective contract"
                )
            if not isinstance(to_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", to_hash):
                errors.append(
                    f"{label}: amendment to_node_spec_sha256 must be a lowercase SHA-256"
                )
            elif to_hash == from_hash:
                errors.append(f"{label}: amendment does not change the node contract")
            elif (
                revision == graph.get("graph_revision")
                and current_node is not None
                and to_hash != node_spec_sha256(current_node)
            ):
                errors.append(
                    f"{label}: amendment to_node_spec_sha256 does not match the "
                    "node spec at the current graph revision"
                )
            owner_quote = metadata.get("owner_quote")
            if not isinstance(owner_quote, str) or not owner_quote.strip():
                errors.append(f"{label}: amendment owner_quote is required")
            if metadata.get("graph_revision") != event.get("graph_revision"):
                errors.append(f"{label}: amendment graph_revision mismatch")
            usage = event.get("usage")
            if isinstance(usage, dict) and any(usage.get(field) for field in event_usage()):
                errors.append(f"{label}: amendment must not consume budget")
            amended_specs[key] = to_hash
            amended_revisions[key] = revision
            continue
        if event_type == "node_started":
            starts[key] = event
            latest_attempts[node_id] = attempt
            metadata = event.get("metadata", {})
            spec_hash = metadata.get("node_spec_sha256")
            if not isinstance(spec_hash, str):
                errors.append(
                    f"event {event.get('event_id')}: node_started is missing node_spec_sha256"
                )
            loop_before = metadata.get("loop_log_before")
            if (
                not isinstance(loop_before, dict)
                or loop_before.get("path") != f"4.eval/loops/{node_id}.md"
            ):
                errors.append(
                    f"event {event.get('event_id')}: node_started is missing "
                    "loop_log_before"
                )
            continue

        if event_type in {"node_submitted", "verification_failed"}:
            metadata = event.get("metadata", {})
            relative = metadata.get("manifest_path")
            expected_hash = metadata.get("manifest_sha256")
            if not isinstance(relative, str) or not isinstance(expected_hash, str):
                errors.append(f"event {event.get('event_id')}: missing manifest metadata")
                continue
            try:
                path = safe_project_path(root, relative)
                assert path is not None
                manifest = verify_hashed_json(path, expected_hash, "manifest_sha256")
            except (ProjectCtlError, json.JSONDecodeError) as exc:
                errors.append(f"event {event.get('event_id')}: {exc}")
                continue
            evidence_prefix = (
                f"4.eval/control/evidence/{node_id}/attempt-{attempt:03d}"
                if isinstance(node_id, str) and isinstance(attempt, int)
                else "4.eval/control/evidence"
            )
            if not path_is_within(root, relative, evidence_prefix):
                errors.append(
                    f"event {event.get('event_id')}: manifest must be under "
                    f"{evidence_prefix}"
                )
            for field, expected in (
                ("project_id", graph.get("project_id")),
                ("graph_revision", event.get("graph_revision")),
                ("graph_sha256", event.get("graph_sha256")),
                ("node_id", node_id),
                ("attempt", attempt),
            ):
                if manifest.get(field) != expected:
                    errors.append(
                        f"event {event.get('event_id')}: manifest {field} mismatch"
                    )
            start = starts.get(key)
            start_spec_hash = (
                start.get("metadata", {}).get("node_spec_sha256")
                if start is not None
                else None
            )
            if start is None:
                errors.append(
                    f"event {event.get('event_id')}: manifest has no matching node_started"
                )
            if key in amended_specs:
                if manifest.get("node_spec_sha256") != amended_specs[key]:
                    errors.append(
                        f"event {event.get('event_id')}: manifest node spec differs "
                        "from amended contract"
                    )
            elif manifest.get("node_spec_sha256") != start_spec_hash:
                errors.append(
                    f"event {event.get('event_id')}: manifest node spec differs from start"
                )
            if metadata.get("node_spec_sha256") != manifest.get("node_spec_sha256"):
                errors.append(
                    f"event {event.get('event_id')}: event node_spec_sha256 mismatch"
                )
            if start is not None:
                expected_executor = {
                    "actor": start.get("actor", {}).get("id"),
                    "role": start.get("actor", {}).get("role"),
                    "route_class": start.get("actor", {}).get("route_class"),
                    "model": start.get("actor", {}).get("model"),
                }
                if manifest.get("executor") != expected_executor:
                    errors.append(
                        f"event {event.get('event_id')}: manifest executor differs "
                        "from node_started actor"
                    )
            checks = manifest.get("checks")
            if not isinstance(checks, list):
                errors.append(f"event {event.get('event_id')}: checks must be a list")
                checks = []
            if event_type == "node_submitted" and not all(
                check.get("passed") is True for check in checks
            ):
                errors.append(f"event {event.get('event_id')}: submitted manifest has failed checks")
            if event_type == "verification_failed" and all(
                check.get("passed") is True for check in checks
            ) and not manifest.get("budget_errors"):
                errors.append(
                    f"event {event.get('event_id')}: verification_failed has no failed "
                    "check or budget error"
                )
            missing_loop_evidence: list[str] = []
            for collection_name in ("artifacts", "evidence"):
                collection = manifest.get(collection_name)
                missing_name = f"missing_{collection_name}"
                missing = manifest.get(missing_name, [])
                if (
                    not isinstance(missing, list)
                    or any(not isinstance(item, str) or not item.strip() for item in missing)
                    or (missing and (event_type != "verification_failed" or all(
                        check.get("passed") is True for check in checks
                    )))
                ):
                    errors.append(f"event {event.get('event_id')}: invalid {missing_name}")
                    missing = []
                if collection_name == "evidence":
                    missing_loop_evidence = missing
                current_node = node_map.get(node_id)
                if missing and current_node is not None and (
                    node_spec_sha256(current_node) == manifest.get("node_spec_sha256")
                ):
                    declared = (current_node["deliverables"] if collection_name == "artifacts"
                                else current_node["verification"]["evidence_paths"])
                    if any(item not in declared for item in missing):
                        errors.append(f"event {event.get('event_id')}: undeclared {missing_name}")
                if not isinstance(collection, list) or (not collection and not missing):
                    errors.append(
                        f"event {event.get('event_id')}: {collection_name} snapshots "
                        "must be non-empty"
                    )
                    continue
                for index, descriptor in enumerate(collection, start=1):
                    errors.extend(
                        validate_snapshot_descriptor(
                            root,
                            descriptor,
                            label=(
                                f"event {event.get('event_id')} "
                                f"{collection_name}[{index}]"
                            ),
                            required_prefix=evidence_prefix,
                        )
                    )
            loop_source = f"4.eval/loops/{node_id}.md"
            loop_snapshot = next(
                (
                    item
                    for item in manifest.get("evidence", [])
                    if isinstance(item, dict)
                    and item.get("source_path") == loop_source
                ),
                None,
            )
            loop_before = (
                start.get("metadata", {}).get("loop_log_before", {})
                if start is not None
                else {}
            )
            if not isinstance(loop_snapshot, dict) and loop_source not in missing_loop_evidence:
                errors.append(
                    f"event {event.get('event_id')}: manifest is missing Loop log snapshot"
                )
            elif isinstance(loop_snapshot, dict) and (
                loop_snapshot.get("size_bytes", 0) <= 0
                or loop_snapshot.get("sha256") == loop_before.get("sha256")
            ):
                errors.append(
                    f"event {event.get('event_id')}: Loop log was not updated "
                    "after node start"
                )
            for check in checks:
                log_relative = check.get("log_path")
                expected_log_hash = check.get("log_sha256")
                if not isinstance(log_relative, str) or not isinstance(
                    expected_log_hash, str
                ):
                    errors.append(
                        f"event {event.get('event_id')}: verification log metadata missing"
                    )
                    continue
                try:
                    if not path_is_within(root, log_relative, evidence_prefix):
                        raise ProjectCtlError(
                            f"verification log must be under {evidence_prefix}"
                        )
                    log_path = safe_project_path(root, log_relative)
                    assert log_path is not None
                    current_log_hash = sha256_file(log_path)
                except (ProjectCtlError, OSError) as exc:
                    errors.append(f"event {event.get('event_id')}: {exc}")
                    continue
                if current_log_hash != expected_log_hash:
                    errors.append(
                        f"event {event.get('event_id')}: verification log drift "
                        f"{log_relative}"
                    )
            if event_type == "node_submitted":
                submitted_manifests[key] = manifest

        elif event_type in {"node_accepted", "node_rework"}:
            metadata = event.get("metadata", {})
            relative = metadata.get("review_path")
            expected_hash = metadata.get("review_sha256")
            if not isinstance(relative, str) or not isinstance(expected_hash, str):
                errors.append(f"event {event.get('event_id')}: missing review metadata")
                continue
            try:
                path = safe_project_path(root, relative)
                assert path is not None
                review = verify_hashed_json(path, expected_hash, "review_sha256")
            except (ProjectCtlError, json.JSONDecodeError) as exc:
                errors.append(f"event {event.get('event_id')}: {exc}")
                continue
            review_prefix = (
                f"4.eval/control/reviews/{node_id}/attempt-{attempt:03d}"
                if isinstance(node_id, str) and isinstance(attempt, int)
                else "4.eval/control/reviews"
            )
            if not path_is_within(root, relative, review_prefix):
                errors.append(
                    f"event {event.get('event_id')}: review must be under {review_prefix}"
                )
            manifest = submitted_manifests.get(key)
            if manifest is None:
                errors.append(
                    f"event {event.get('event_id')}: review has no submitted manifest"
                )
                continue
            expected_decision = "accept" if event_type == "node_accepted" else "rework"
            if review.get("decision") != expected_decision:
                errors.append(
                    f"event {event.get('event_id')}: review decision is not "
                    f"{expected_decision}"
                )
            blockers = review.get("blockers")
            if not isinstance(blockers, list):
                errors.append(f"event {event.get('event_id')}: blockers must be a list")
            elif event_type == "node_accepted" and blockers:
                errors.append(
                    f"event {event.get('event_id')}: accepted review contains blockers"
                )
            elif event_type == "node_rework" and not blockers:
                errors.append(
                    f"event {event.get('event_id')}: rework review has no blocker"
                )
            for field, expected in (
                ("project_id", graph.get("project_id")),
                ("graph_revision", event.get("graph_revision")),
                ("graph_sha256", event.get("graph_sha256")),
                ("node_id", node_id),
                ("attempt", attempt),
                ("node_spec_sha256", manifest.get("node_spec_sha256")),
            ):
                if review.get(field) != expected:
                    errors.append(
                        f"event {event.get('event_id')}: review {field} mismatch"
                    )
            if review.get("reviewer", {}).get("actor") == manifest.get("executor", {}).get("actor"):
                errors.append(f"event {event.get('event_id')}: reviewer equals executor")
            if review.get("reviewer", {}) != {
                "actor": event.get("actor", {}).get("id"),
                "role": event.get("actor", {}).get("role"),
                "route_class": event.get("actor", {}).get("route_class"),
                "model": event.get("actor", {}).get("model"),
            }:
                errors.append(
                    f"event {event.get('event_id')}: review actor differs from event actor"
                )
            if review.get("reviewed_manifest_sha256") != manifest.get("manifest_sha256"):
                errors.append(
                    f"event {event.get('event_id')}: review references a different manifest"
                )
            if metadata.get("manifest_path") != review.get("reviewed_manifest_path"):
                errors.append(
                    f"event {event.get('event_id')}: review manifest path metadata mismatch"
                )
            if metadata.get("manifest_sha256") != manifest.get("manifest_sha256"):
                errors.append(
                    f"event {event.get('event_id')}: review manifest hash metadata mismatch"
                )
            errors.extend(
                validate_snapshot_descriptor(
                    root,
                    review.get("report"),
                    label=f"event {event.get('event_id')} review report",
                    required_prefix=review_prefix,
                    require_file=True,
                )
            )
            if event_type == "node_accepted":
                current_node = node_map.get(node_id)
                current_spec_hash = (
                    node_spec_sha256(current_node) if current_node is not None else None
                )
                if manifest.get("node_spec_sha256") != current_spec_hash:
                    errors.append(
                        f"event {event.get('event_id')}: accepted node spec was "
                        "changed; add a successor node instead"
                    )
                if manifest.get("unresolved_items"):
                    errors.append(
                        f"event {event.get('event_id')}: accepted manifest has "
                        "unresolved_items"
                    )
                if current_node is not None:
                    if (
                        manifest.get("executor", {}).get("role")
                        != current_node.get("owner_role")
                    ):
                        errors.append(
                            f"event {event.get('event_id')}: executor role does not "
                            "match accepted node owner_role"
                        )
                    if (
                        review.get("reviewer", {}).get("role")
                        != current_node.get("review_policy", {}).get("reviewer_role")
                    ):
                        errors.append(
                            f"event {event.get('event_id')}: reviewer role does not "
                            "match accepted node policy"
                        )
            if metadata.get("node_spec_sha256") != manifest.get("node_spec_sha256"):
                errors.append(
                    f"event {event.get('event_id')}: event node_spec_sha256 mismatch"
                )
        elif event_type in {"node_blocked", "node_failed"}:
            metadata = event.get("metadata", {})
            descriptors = metadata.get("evidence_snapshots")
            if not isinstance(descriptors, list):
                errors.append(
                    f"event {event.get('event_id')}: evidence_snapshots must be a list"
                )
                continue
            incident_prefix = (
                f"4.eval/control/incidents/{event_type}/{node_id}"
                if isinstance(node_id, str)
                else f"4.eval/control/incidents/{event_type}"
            )
            for index, descriptor in enumerate(descriptors, start=1):
                errors.extend(
                    validate_snapshot_descriptor(
                        root,
                        descriptor,
                        label=f"event {event.get('event_id')} evidence[{index}]",
                        required_prefix=incident_prefix,
                    )
                )
            expected_refs = [
                item.get("snapshot_path")
                for item in descriptors
                if isinstance(item, dict)
            ]
            if event.get("evidence_refs") != expected_refs:
                errors.append(
                    f"event {event.get('event_id')}: evidence_refs do not match "
                    "incident snapshots"
                )
    return errors


def validate_project(root: Path, *, include_events: bool = True) -> list[str]:
    try:
        graph = load_graph(root)
    except ProjectCtlError as exc:
        return [str(exc)]
    errors = validate_graph_static(root, graph)
    if not include_events:
        return errors
    try:
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
    except ProjectCtlError as exc:
        return errors + [str(exc)]
    current_graph_hash = graph_sha256(root)
    errors.extend(validate_event_envelope(graph, events, current_graph_hash))
    errors.extend(validate_ledger_head(event_path, graph, events))
    errors.extend(validate_evidence(root, graph, events))
    return errors


def ensure_valid(root: Path, *, include_events: bool = True) -> dict[str, Any]:
    errors = validate_project(root, include_events=include_events)
    if errors:
        joined = "\n".join(f"- {error}" for error in errors)
        raise ProjectCtlError(f"validation failed:\n{joined}")
    return load_graph(root)


def load_valid_graph_snapshot(
    root: Path, *, include_events: bool = True
) -> tuple[dict[str, Any], str]:
    before = graph_sha256(root)
    graph = ensure_valid(root, include_events=include_events)
    after = graph_sha256(root)
    if before != after:
        raise ProjectCtlError("work-graph.yaml changed during validation; retry")
    return graph, after


def artifact_descriptor(root: Path, relative: str) -> dict[str, Any]:
    path = safe_project_path(root, relative)
    assert path is not None
    if not path.exists():
        raise ProjectCtlError(f"artifact does not exist: {relative}")
    if path.is_symlink():
        raise ProjectCtlError(f"symlink artifacts are not supported: {relative}")
    if path.is_file():
        return {
            "path": relative,
            "type": "file",
            "sha256": sha256_file(path),
            "size_bytes": path.stat().st_size,
        }
    if path.is_dir():
        entries: list[dict[str, Any]] = []
        total_size = 0
        for child in sorted(item for item in path.rglob("*") if item.is_file()):
            if child.is_symlink():
                raise ProjectCtlError(f"symlink artifacts are not supported: {relative}")
            child_relative = child.relative_to(path).as_posix()
            size = child.stat().st_size
            total_size += size
            entries.append(
                {"path": child_relative, "sha256": sha256_file(child), "size_bytes": size}
            )
        return {
            "path": relative,
            "type": "directory",
            "sha256": sha256_bytes(canonical_json(entries)),
            "size_bytes": total_size,
            "entries": entries,
        }
    raise ProjectCtlError(f"unsupported deliverable type: {relative}")


def loop_log_state(root: Path, node_id: str) -> dict[str, Any]:
    relative = f"4.eval/loops/{node_id}.md"
    path = safe_project_path(root, relative)
    assert path is not None
    if not path.exists():
        return {
            "path": relative,
            "exists": False,
            "sha256": None,
            "size_bytes": 0,
        }
    if path.is_symlink() or not path.is_file():
        raise ProjectCtlError(f"Loop log must be a regular file: {relative}")
    return {
        "path": relative,
        "exists": True,
        "sha256": sha256_file(path),
        "size_bytes": path.stat().st_size,
    }


def snapshot_artifact(
    root: Path,
    source_relative: str,
    snapshot_directory: Path,
    label: str,
) -> dict[str, Any]:
    source_path = safe_project_path(root, source_relative)
    assert source_path is not None
    if not source_path.exists():
        raise MissingSnapshotSource(f"artifact does not exist: {source_relative}")
    if source_path.is_symlink():
        raise ProjectCtlError(f"symlink artifacts are not supported: {source_relative}")

    target_root = snapshot_directory / label
    target_path = target_root / source_path.name
    target_root.mkdir(parents=True, exist_ok=False)
    if source_path.is_file():
        if source_path.stat().st_size > MAX_SNAPSHOT_FILE_BYTES:
            raise ProjectCtlError(
                f"artifact exceeds 50MB snapshot limit: {source_relative}; "
                "store it externally and submit a small signed manifest"
            )
        shutil.copy2(source_path, target_path)
    elif source_path.is_dir():
        file_count = 0
        total_size = 0
        for child in source_path.rglob("*"):
            if child.is_symlink():
                raise ProjectCtlError(
                    f"symlink artifacts are not supported: {source_relative}"
                )
            if not child.is_file():
                continue
            file_count += 1
            size = child.stat().st_size
            total_size += size
            if size > MAX_SNAPSHOT_FILE_BYTES:
                raise ProjectCtlError(
                    f"artifact member exceeds 50MB snapshot limit: "
                    f"{child.relative_to(root).as_posix()}"
                )
            if file_count > MAX_SNAPSHOT_FILES:
                raise ProjectCtlError(
                    f"artifact directory exceeds {MAX_SNAPSHOT_FILES} file snapshot "
                    f"limit: {source_relative}"
                )
            if total_size > MAX_SNAPSHOT_TOTAL_BYTES:
                raise ProjectCtlError(
                    f"artifact directory exceeds 200MB total snapshot limit: "
                    f"{source_relative}; store it externally and submit a small "
                    "signed manifest"
                )
        shutil.copytree(source_path, target_path)
    else:
        raise ProjectCtlError(f"unsupported artifact type: {source_relative}")

    snapshot_relative = target_path.relative_to(root).as_posix()
    source = artifact_descriptor(root, source_relative)
    snapshot = artifact_descriptor(root, snapshot_relative)
    if source["sha256"] != snapshot["sha256"] or source["size_bytes"] != snapshot["size_bytes"]:
        raise ProjectCtlError(f"artifact snapshot verification failed: {source_relative}")
    descriptor = dict(snapshot)
    descriptor["source_path"] = source_relative
    descriptor["snapshot_path"] = snapshot_relative
    descriptor.pop("path", None)
    return descriptor


def snapshot_incident_evidence(
    root: Path,
    node_id: str,
    event_type: str,
    sources: list[str],
) -> tuple[list[str], list[dict[str, Any]]]:
    if not sources:
        return [], []
    incident_directory = (
        root
        / "4.eval/control/incidents"
        / event_type
        / node_id
        / uuid.uuid4().hex
    )
    descriptors: list[dict[str, Any]] = []
    for index, relative in enumerate(sources, start=1):
        if re.match(r"^[a-z][a-z0-9+.-]*://", relative):
            raise ProjectCtlError(
                "block/fail evidence must be a local project path; record external "
                "references in a local note first"
            )
        path = safe_project_path(root, relative)
        assert path is not None
        if not path.exists():
            raise ProjectCtlError(f"incident evidence does not exist: {relative}")
        if protected_control_overlap(root, relative):
            raise ProjectCtlError(
                "incident evidence source cannot be inside protected control state"
            )
        descriptors.append(
            snapshot_artifact(
                root,
                relative,
                incident_directory / "snapshots",
                f"evidence-{index:02d}",
            )
        )
    return [item["snapshot_path"] for item in descriptors], descriptors


def budget_limits(graph: dict[str, Any], node: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    return graph["policies"]["project_budget"], node["budget"]


def budget_errors(
    graph: dict[str, Any],
    node: dict[str, Any],
    events: list[dict[str, Any]],
    **extras: Any,
) -> list[str]:
    """Hard budget errors only; see budget_check for soft overrun warnings."""
    return budget_check(graph, node, events, **extras)[0]


def budget_overrun_metadata(warnings: list[str]) -> dict[str, Any]:
    """Event metadata recording soft node-budget overruns; empty when none."""
    return {"budget_overrun": list(warnings)} if warnings else {}


def report_budget_overrun(warnings: list[str]) -> None:
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)


def budget_check(
    graph: dict[str, Any],
    node: dict[str, Any],
    events: list[dict[str, Any]],
    *,
    extra_worker_rounds: int = 0,
    extra_frontier_calls: int = 0,
    extra_tokens: int = 0,
    extra_cost_cny: float = 0.0,
    extra_elapsed_seconds: float = 0.0,
    extra_token_role: str = "executor",
) -> tuple[list[str], list[str]]:
    """Return (hard errors, soft node-budget overrun warnings).

    Warnings are only produced when policies.node_budget_overrun is configured;
    callers record them as metadata.budget_overrun on the event they append.
    """
    errors: list[str] = []
    overrun_warnings: list[str] = []
    overrun_policy = node_budget_overrun_policy(graph)
    # Only node-level round/call limits may be softened; project limits stay hard.
    soft_extra = (
        {
            "node worker rounds": overrun_policy["max_extra_worker_rounds"],
            "node frontier calls": overrun_policy["max_extra_frontier_calls"],
        }
        if overrun_policy is not None
        else {}
    )
    project_limit, node_limit = budget_limits(graph, node)
    project_used = accumulated_usage(events)
    node_used = accumulated_usage(events, node["id"])
    node_executor_used = accumulated_usage(
        events, node["id"], exclude_roles=REVIEWER_ROLES
    )
    for label, used, limit in (
        (
            "project worker rounds",
            project_used["worker_rounds"] + extra_worker_rounds,
            project_limit["max_worker_rounds"],
        ),
        (
            "node worker rounds",
            node_used["worker_rounds"] + extra_worker_rounds,
            node_limit["max_worker_rounds"],
        ),
        (
            "project frontier calls",
            project_used["frontier_calls"] + extra_frontier_calls,
            project_limit["max_frontier_calls"],
        ),
        (
            "node frontier calls",
            node_used["frontier_calls"] + extra_frontier_calls,
            node_limit["max_frontier_calls"],
        ),
    ):
        if used <= limit:
            continue
        extra = soft_extra.get(label, 0)
        if extra and used <= limit + extra:
            overrun_warnings.append(f"{label} {used} > {limit} (soft, within +{extra})")
        else:
            errors.append(f"{label} budget exceeded: {used} > {limit}")
    extra_executor_tokens = extra_tokens if extra_token_role != "reviewer" else 0
    project_tokens = (
        int(project_used["input_tokens"])
        + int(project_used["output_tokens"])
        + extra_tokens
    )
    node_tokens = (
        int(node_executor_used["input_tokens"])
        + int(node_executor_used["output_tokens"])
        + extra_executor_tokens
    )
    # soft_token_budget is advisory. Reviewer tokens are a separate pool and
    # never consume the node's executor token budget (adr_011).
    if project_tokens > project_limit["soft_token_budget"]:
        print(
            "warning: project soft token budget reached: "
            f"{project_tokens} > {project_limit['soft_token_budget']}",
            file=sys.stderr,
        )
    if node_tokens > node_limit["soft_token_budget"]:
        print(
            "warning: node soft token budget reached: "
            f"{node_tokens} > {node_limit['soft_token_budget']}",
            file=sys.stderr,
        )
    for label, used, limit in (
        (
            "project cost",
            project_used["cost_cny"] + extra_cost_cny,
            project_limit.get("max_cost_cny"),
        ),
        (
            "node cost",
            node_used["cost_cny"] + extra_cost_cny,
            node_limit.get("max_cost_cny"),
        ),
    ):
        if limit not in (None, 0) and used > limit:
            errors.append(f"{label} budget exceeded: {used} > {limit}")
    project_elapsed_limit = project_limit["max_elapsed_hours"] * 3600
    node_elapsed_limit = node_limit["max_elapsed_minutes"] * 60
    if project_used["elapsed_seconds"] + extra_elapsed_seconds > project_elapsed_limit:
        errors.append("project elapsed-time budget reached")
    if node_used["elapsed_seconds"] + extra_elapsed_seconds > node_elapsed_limit:
        errors.append("node elapsed-time budget reached")
    return errors, overrun_warnings


def project_health(states: dict[str, str]) -> str:
    values = set(states.values())
    if values and values <= {"accepted", "superseded"} and "accepted" in values:
        return "complete"
    if "blocked" in values or "failed" in values:
        return "blocked"
    if "rework" in values:
        return "at_risk"
    return "on_track"


def node_overrun_status_lines(
    graph: dict[str, Any], events: list[dict[str, Any]], states: dict[str, str]
) -> list[str]:
    """PROJECT-STATUS section for nodes past their node budget (soft overrun)."""
    if node_budget_overrun_policy(graph) is None:
        return []
    rows: list[str] = []
    all_ids = [item["id"] for item in graph["nodes"]]
    for node in graph["nodes"]:
        used = accumulated_usage(events, node["id"])
        limit = node["budget"]
        if (
            used["worker_rounds"] > limit["max_worker_rounds"]
            or used["frontier_calls"] > limit["max_frontier_calls"]
        ):
            rows.append(
                f"| {node_label(node, all_ids)} | {states[node['id']]} | "
                f"{used['worker_rounds']}/{limit['max_worker_rounds']} | "
                f"{used['frontier_calls']}/{limit['max_frontier_calls']} |"
            )
    if not rows:
        return []
    return [
        "## 节点预算软超支",
        "",
        "| 节点 | status | worker_rounds | frontier_calls |",
        "|---|---|---:|---:|",
        *rows,
        "",
    ]


def node_contract_drift_status_lines(
    graph: dict[str, Any], events: list[dict[str, Any]]
) -> list[str]:
    """PROJECT-STATUS section for running/submitted nodes whose spec drifted."""
    drifts = node_contract_drift(graph, events)
    if not drifts:
        return []
    return [
        "## 节点规格漂移",
        "",
        "以下节点的当前规格与 start/submit 时绑定的规格不一致，submit 或 review accept "
        "会被拒绝。运行 `projectctl validate` 查看每个节点的恢复路径。",
        "",
        "| id | status | attempt | 绑定事件 | 绑定哈希 | 当前哈希 |",
        "|---|---|---:|---|---|---|",
        *(
            f"| {drift['node_id']} | {drift['state']} | {drift['attempt']} | "
            f"{drift['bound_event_type']} {drift['bound_event_id']} | "
            f"{drift['bound_node_spec_sha256'][:12]} | "
            f"{drift['current_node_spec_sha256'][:12]} |"
            for drift in drifts
        ),
        "",
    ]


def render_status(root: Path, graph: dict[str, Any], events: list[dict[str, Any]]) -> str:
    states, transition_errors = replay_states(graph, events)
    if transition_errors:
        raise ProjectCtlError("cannot render invalid event history")
    node_map = nodes_by_id(graph)
    frontmatter = load_readme_frontmatter(root)
    all_ids = [node["id"] for node in graph["nodes"]]
    name_zh = str(frontmatter.get("name_zh") or "").strip()
    counts = Counter(states.values())
    usage = accumulated_usage(events)
    project_budget = graph["policies"]["project_budget"]
    ready_nodes = [node for node in graph["nodes"] if states[node["id"]] == "ready"]
    active_nodes = [
        node
        for node in graph["nodes"]
        if states[node["id"]] in {"running", "submitted", "rework"}
    ]
    blocked_nodes = [
        node for node in graph["nodes"] if states[node["id"]] in {"blocked", "failed"}
    ]

    lines = [
        "<!-- GENERATED FILE — DO NOT EDIT. -->",
        "",
        f"# {f'[{name_zh}] ' if name_zh else ''}{graph['project_id']} — 当前状态",
        "",
        f"- 生成时间：{utc_now()}",
        f"- 项目生命周期：{frontmatter.get('stage', '')}",
        f"- Graph revision：{graph['graph_revision']}",
        f"- 事件游标：{events[-1]['event_id'] if events else 'none'}",
        f"- 总体健康度：{project_health(states)}",
        "",
        "## 节点摘要",
        "",
        "| status | count |",
        "|---|---:|",
    ]
    for state in NODE_STATES:
        lines.append(f"| {state} | {counts.get(state, 0)} |")

    lines.extend(
        [
            "",
            "## 下一可执行节点",
            "",
            "| 节点 | title | route_class | owner_role | dependencies |",
            "|---|---|---|---|---|",
        ]
    )
    if ready_nodes:
        for node in ready_nodes:
            dependencies = ", ".join(node["depends_on"]) or "none"
            lines.append(
                f"| {node_label(node, all_ids)} | {node['title']} | {node['route_class']} | "
                f"{node['owner_role']} | {dependencies} |"
            )
    else:
        lines.append("| none | — | — | — | — |")

    lines.extend(
        [
            "",
            "## 执行中与待评审",
            "",
            "| 节点 | status | actor | attempt | latest evidence |",
            "|---|---|---|---:|---|",
        ]
    )
    if active_nodes:
        for node in active_nodes:
            node_events = [event for event in events if event.get("node_id") == node["id"]]
            latest = node_events[-1] if node_events else {}
            actor = latest.get("actor", {}).get("id", "")
            evidence = ", ".join(latest.get("evidence_refs", [])) or "none"
            lines.append(
                f"| {node_label(node, all_ids)} | {states[node['id']]} | {actor} | "
                f"{attempt_count(events, node['id'])} | {evidence} |"
            )
    else:
        lines.append("| none | — | — | — | — |")

    lines.extend(
        [
            "",
            "## 阻塞与失败",
            "",
            "| 节点 | status | reason | required action |",
            "|---|---|---|---|",
        ]
    )
    if blocked_nodes:
        for node in blocked_nodes:
            node_events = [event for event in events if event.get("node_id") == node["id"]]
            latest = node_events[-1] if node_events else {}
            required = latest.get("metadata", {}).get("required_action", "")
            lines.append(
                f"| {node_label(node, all_ids)} | {states[node['id']]} | "
                f"{latest.get('reason', '')} | {required} |"
            )
    else:
        lines.append("| none | — | — | — |")

    token_used = usage["input_tokens"] + usage["output_tokens"]
    cost_limit = project_budget.get("max_cost_cny")
    cost_display = "not_enforced" if cost_limit in (None, 0) else str(cost_limit)
    lines.extend(
        [
            "",
            "## 预算",
            "",
            "| worker_rounds | frontier_calls | tokens | cost_cny |",
            "|---:|---:|---:|---:|",
            f"| {usage['worker_rounds']}/{project_budget['max_worker_rounds']} | "
            f"{usage['frontier_calls']}/{project_budget['max_frontier_calls']} | "
            f"{token_used}/{project_budget['soft_token_budget']} | "
            f"{usage['cost_cny']}/{cost_display} |",
            "",
        ]
    )
    lines.extend(node_overrun_status_lines(graph, events, states))
    lines.extend(node_contract_drift_status_lines(graph, events))
    lines.extend(
        [
            "## 最近事件",
            "",
            "| occurred_at | event_id | node | event | actor | evidence |",
            "|---|---|---|---|---|---|",
        ]
    )
    for event in events[-10:]:
        lines.append(
            f"| {event.get('occurred_at', '')} | {event.get('event_id', '')} | "
            f"{event.get('node_id') or 'project'} | {event.get('event_type', '')} | "
            f"{event.get('actor', {}).get('id', '')} | "
            f"{', '.join(event.get('evidence_refs', [])) or 'none'} |"
        )
    if not events:
        lines.append("| — | — | — | — | — | — |")
    lines.append("")
    return "\n".join(lines)


def write_status(root: Path, graph: dict[str, Any], events: list[dict[str, Any]]) -> Path:
    _, status_path = control_paths(root, graph)
    atomic_write_text(status_path, render_status(root, graph, events))
    return status_path


def output_value(value: Any, output_format: str) -> None:
    if output_format == "json":
        print(json.dumps(value, ensure_ascii=False, indent=2, allow_nan=False))
    elif isinstance(value, str):
        print(value)
    elif isinstance(value, dict):
        for key, item in value.items():
            print(f"{key}: {item}")
    elif isinstance(value, list):
        for item in value:
            print(item)
    else:
        print(value)


def nonnegative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be >= 0")
    return parsed


def nonnegative_float(value: str) -> float:
    parsed = float(value)
    if not math.isfinite(parsed) or parsed < 0:
        raise argparse.ArgumentTypeError("must be finite and >= 0")
    return parsed


def command_init(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    with project_lock(root):
        graph, graph_hash = load_valid_graph_snapshot(root, include_events=False)
        if args.project_id and args.project_id != graph["project_id"]:
            raise ProjectCtlError("--project-id does not match work-graph.yaml")
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        if events:
            history_errors = validate_event_envelope(
                graph,
                events,
                graph_hash,
                require_current_validation=False,
            )
            history_errors.extend(validate_ledger_head(event_path, graph, events))
            history_errors.extend(validate_evidence(root, graph, events))
            if history_errors:
                raise ProjectCtlError(
                    "existing event ledger is invalid:\n"
                    + "\n".join(f"- {item}" for item in history_errors)
                )
            validations = [
                item for item in events if item.get("event_type") == "graph_validated"
            ]
            latest_validation = validations[-1] if validations else None
            if latest_validation is not None:
                latest_revision = latest_validation["graph_revision"]
                latest_hash = latest_validation["graph_sha256"]
                if latest_hash != graph_hash and graph["graph_revision"] <= latest_revision:
                    raise ProjectCtlError(
                        "work-graph.yaml changed without incrementing graph_revision"
                    )
                if latest_hash == graph_hash and graph["graph_revision"] != latest_revision:
                    raise ProjectCtlError(
                        "graph_revision changed but work-graph.yaml hash did not"
                    )
        if graph_sha256(root) != graph_hash:
            raise ProjectCtlError("work-graph.yaml changed before initialization; retry")
        event, created = append_idempotent_event(
            event_path,
            events,
            make_event(
                events=events,
                graph=graph,
                graph_hash=graph_hash,
                event_type="project_initialized",
                idempotency_key=f"project_initialized:{graph['project_id']}",
                actor_id=args.actor,
                actor_role="planner",
                route_class="frontier",
                model=args.model,
                reason=args.title or "project control plane initialized",
            ),
        )
        if graph_sha256(root) != graph_hash:
            raise ProjectCtlError(
                "work-graph.yaml changed during initialization; rerun init after review"
            )
        validation_event, validation_created = append_idempotent_event(
            event_path,
            events,
            make_event(
                events=events,
                graph=graph,
                graph_hash=graph_hash,
                event_type="graph_validated",
                idempotency_key=(
                    f"graph_validated:{graph['project_id']}:{graph['graph_revision']}:{graph_hash}"
                ),
                actor_id=args.actor,
                actor_role="planner",
                route_class="frontier",
                model=args.model,
                reason="static graph validation passed",
                metadata={"graph_sha256": graph_hash},
            ),
        )
        write_status(root, graph, events)
    return {
        "project_id": graph["project_id"],
        "initialized": created,
        "event_id": event["event_id"],
        "graph_validation_event_id": validation_event["event_id"],
        "graph_validation_created": validation_created,
        "event_log": str(event_path.relative_to(root)),
    }


STALE_DEFAULT_DAYS = 7

# 找「最近改动的工作文件」时跳过的目录：依赖、缓存、构建产物都不算人的改动。
AUDIT_SKIP_DIRS = frozenset({
    ".git", ".venv", "venv", "node_modules", "__pycache__",
    ".pytest_cache", ".mypy_cache", ".ruff_cache", ".tox",
    "dist", "build", "target", ".next", ".cache",
})

# 这些文件是台账自己的产物，改动不代表项目有进展。
AUDIT_SKIP_FILES = frozenset({"PROJECT-STATUS.md"})


def parse_iso_utc(value: Any) -> datetime | None:
    """把台账里的 occurred_at 解析成带时区的 datetime；解析不了返回 None。"""
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def newest_work_file(root: Path) -> tuple[str | None, datetime | None]:
    """项目里最近被改动的工作文件。

    排除 4.eval/control/（台账自己）和 PROJECT-STATUS.md（台账生成物），
    否则「文件比台账新」永远不成立，告警就永远不会响。
    """
    control = (root / "4.eval" / "control").resolve()
    newest_path: Path | None = None
    newest_mtime = 0.0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [name for name in dirnames if name not in AUDIT_SKIP_DIRS]
        current = Path(dirpath).resolve()
        if current == control or control in current.parents:
            dirnames[:] = []
            continue
        for name in filenames:
            if name in AUDIT_SKIP_FILES or name.startswith("."):
                continue
            path = Path(dirpath) / name
            try:
                mtime = path.lstat().st_mtime
            except OSError:
                continue
            if mtime > newest_mtime:
                newest_mtime = mtime
                newest_path = path
    if newest_path is None:
        return None, None
    try:
        relative = str(newest_path.relative_to(root))
    except ValueError:
        relative = str(newest_path)
    return relative, datetime.fromtimestamp(newest_mtime, tz=UTC)


def command_verify_chain(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    """校验哈希链完整性，并检查台账是否已经跟不上文件改动。

    与 `validate` 的区别：本命令永不抛异常，把问题装进返回值。
    这样全仓扫描时一个坏项目不会中断整轮。
    """
    stale_days = getattr(args, "stale_days", STALE_DEFAULT_DAYS)
    errors: list[str] = []
    warnings: list[str] = []
    events: list[dict[str, Any]] = []
    project_id = root.name

    # 链完整性和规格正确性是两回事，必须分开报。
    # 混在一起的话，一个没填的占位符会被喊成「链损坏」，周检很快就没人信了。
    chain_errors: list[str] = []
    spec_errors: list[str] = []
    try:
        with project_lock(root):
            graph = load_graph(root)
            project_id = graph.get("project_id", root.name)
            event_path, _ = control_paths(root, graph)
            events = read_events(event_path)
            current_graph_hash = graph_sha256(root)
            chain_errors = [
                *validate_event_envelope(graph, events, current_graph_hash),
                *validate_ledger_head(event_path, graph, events),
            ]
            spec_errors = [
                *validate_graph_static(root, graph),
                *validate_evidence(root, graph, events),
            ]
    except (ProjectCtlError, OSError, ValueError, json.JSONDecodeError) as exc:
        chain_errors.append(f"unreadable: {exc}")
    errors = chain_errors + spec_errors

    last_event_at = parse_iso_utc(events[-1].get("occurred_at")) if events else None
    file_relative, file_at = newest_work_file(root)

    stale = False
    lag_days: float | None = None
    if last_event_at is not None and file_at is not None:
        lag_days = (file_at - last_event_at).total_seconds() / 86400.0
        if lag_days > stale_days:
            stale = True
            warnings.append(
                f"台账落后文件 {lag_days:.1f} 天（阈值 {stale_days}）："
                f"最新改动 {file_relative}，台账末事件 {last_event_at.date()}"
            )
    elif not events:
        warnings.append("台账为空：有 work-graph.yaml 但一条事件都没有")

    return {
        "project_id": project_id,
        "chain_ok": not chain_errors,
        "spec_ok": not spec_errors,
        "events": len(events),
        "chain_errors": chain_errors[:20],
        "spec_errors": spec_errors[:20],
        "errors": errors[:20],
        "error_count": len(errors),
        "last_event_at": last_event_at.isoformat() if last_event_at else None,
        "newest_file": file_relative,
        "newest_file_at": file_at.isoformat() if file_at else None,
        "lag_days": round(lag_days, 1) if lag_days is not None else None,
        "stale": stale,
        "warnings": warnings,
        # main() 读这个字段决定退出码；给 CI 和周检用。
        "audit_failed": bool(errors) or stale,
    }


def command_validate(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    with project_lock(root):
        # 运行中/已提交节点的规格漂移只在 validate 里算失败项，不进 ensure_valid：
        # 否则 block、review 这些恢复命令会被同一个错误挡住。没有漂移时走原路径，
        # 输出与原版一致。
        drift_errors = [] if args.static_only else node_contract_drift_errors(root)
        if drift_errors:
            errors = validate_project(root) + drift_errors
            joined = "\n".join(f"- {error}" for error in errors)
            raise ProjectCtlError(f"validation failed:\n{joined}")
        graph, _ = load_valid_graph_snapshot(
            root, include_events=not args.static_only
        )
    return {
        "valid": True,
        "project_id": graph["project_id"],
        "graph_revision": graph["graph_revision"],
        "mode": "static" if args.static_only else "full",
    }


def command_status(_args: argparse.Namespace, root: Path) -> dict[str, Any]:
    with project_lock(root):
        graph, _ = load_valid_graph_snapshot(root)
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        status_path = write_status(root, graph, events)
    states, _ = replay_states(graph, events)
    result: dict[str, Any] = {
        "project_id": graph["project_id"],
        "health": project_health(states),
        "status_path": str(status_path.relative_to(root)),
        "states": dict(Counter(states.values())),
    }
    # 只读提醒：不改变退出码，没有漂移时输出与原版一致。
    drifts = node_contract_drift(graph, events)
    if drifts:
        amendment_enabled = contract_amendment_enabled(graph)
        for drift in drifts:
            message = node_contract_drift_message(drift, amendment_enabled=amendment_enabled)
            print(f"warning: {message}", file=sys.stderr)
        result["contract_drift"] = drifts
    return result


def command_next(_args: argparse.Namespace, root: Path) -> list[dict[str, Any]]:
    with project_lock(root):
        graph, _ = load_valid_graph_snapshot(root)
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        states, _ = replay_states(graph, events)
    result = []
    for node in graph["nodes"]:
        if states[node["id"]] != "ready":
            continue
        result.append(
            {
                "id": node["id"],
                "title": node["title"],
                "risk": node["risk"],
                "route_class": node["route_class"],
                "owner_role": node["owner_role"],
                "depends_on": node["depends_on"],
            }
        )
    return result


def command_brief(args: argparse.Namespace, root: Path) -> str:
    with project_lock(root):
        graph, _ = load_valid_graph_snapshot(root)
        node_map = nodes_by_id(graph)
        if args.node_id not in node_map:
            raise ProjectCtlError(f"unknown node: {args.node_id}")
        node = node_map[args.node_id]
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        states, _ = replay_states(graph, events)
    lines = [
        f"# Node Brief: {node['id']} — {node['title']}",
        "",
        f"- Project: `{graph['project_id']}`",
        f"- Graph revision: `{graph['graph_revision']}`",
        f"- Current state: `{states[node['id']]}`",
        f"- Kind: `{node['kind']}`",
        f"- Risk: `{node['risk']}`",
        f"- Required route: `{node['route_class']}`",
        f"- Owner role: `{node['owner_role']}`",
        f"- Depends on: {', '.join(node['depends_on']) or 'none'}",
        "",
        "## Objective",
        "",
        node["objective"],
        "",
        "## Allowed scope",
        "",
        "Read:",
        *[f"- `{item}`" for item in node["read_scope"]],
        "",
        "Write:",
        *[f"- `{item}`" for item in node["write_scope"]],
        "",
        "## Required resources",
        "",
        *[f"- `{item}`" for item in node["resources"]],
        "",
        "## Deliverables",
        "",
        *[f"- `{item}`" for item in node["deliverables"]],
        "",
        "## Verification",
        "",
        *[f"- `{item}`" for item in node["verification"]["commands"]],
        "",
        "Acceptance criteria:",
        *[f"- {item}" for item in node["verification"]["acceptance_criteria"]],
        "",
        "Evidence sources:",
        *[f"- `{item}`" for item in node["verification"]["evidence_paths"]],
        "",
        f"Durable Loop log: `4.eval/loops/{node['id']}.md`",
        "",
        "## Budget",
        "",
        *[f"- {key}: {value}" for key, value in node["budget"].items()],
        "",
        "## Review",
        "",
        f"- Reviewer role: `{node['review_policy']['reviewer_role']}`",
        f"- Required review route: `{node['review_policy']['route_class']}`",
        "- Reviewer must be independent from executor.",
        "",
        "## Stop conditions",
        "",
        *[f"- {key}: {value}" for key, value in node["stop_conditions"].items()],
        "",
        "Execute bounded Loop iterations, append the durable loop log, and stop after "
        "`projectctl submit` succeeds or any stop condition is reached.",
    ]
    return "\n".join(lines)


def command_start(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    with project_lock(root):
        graph, graph_hash = load_valid_graph_snapshot(root)
        node_map = nodes_by_id(graph)
        if args.node_id not in node_map:
            raise ProjectCtlError(f"unknown node: {args.node_id}")
        node = node_map[args.node_id]
        actual_route = args.route_class or node["route_class"]
        if actual_route not in ROUTE_CLASSES or not route_meets(
            actual_route, node["route_class"]
        ):
            raise ProjectCtlError(
                f"route {actual_route!r} does not satisfy required "
                f"{node['route_class']!r}"
            )
        if actual_route != "human" and not args.model:
            raise ProjectCtlError("--model is required for non-human execution")
        if node["kind"] == "human_gate" and actual_route != "human":
            raise ProjectCtlError("human_gate nodes must be started with route_class human")
        actual_role = args.role or node["owner_role"]
        if actual_role != node["owner_role"]:
            raise ProjectCtlError(
                f"executor role {actual_role!r} does not match node owner_role "
                f"{node['owner_role']!r}"
            )
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        states, transition_errors = replay_states(graph, events)
        if transition_errors:
            raise ProjectCtlError("event history is invalid")
        state = states[node["id"]]
        expected_status = getattr(args, "expected_status", None)
        expected_attempt = getattr(args, "expected_attempt", None)
        last_start = latest_start(events, node["id"])
        if expected_status is not None and state != expected_status:
            raise ProjectCtlError("expected status does not match current node")
        if expected_attempt is not None and (last_start["attempt"] if last_start else 0) != expected_attempt:
            raise ProjectCtlError("expected attempt does not match current start")
        if state not in {"ready", "rework"}:
            raise ProjectCtlError(f"node {node['id']} is {state}, not ready or rework")
        running_count = sum(1 for value in states.values() if value == "running")
        max_parallel = graph["policies"]["max_parallel_nodes"]
        if running_count >= max_parallel:
            raise ProjectCtlError(
                f"max_parallel_nodes reached: {running_count}/{max_parallel}"
            )
        frontier_increment = int(actual_route == "frontier")
        budget_problems, budget_overrun = budget_check(
            graph,
            node,
            events,
            extra_worker_rounds=1,
            extra_frontier_calls=frontier_increment,
        )
        if budget_problems:
            raise ProjectCtlError("; ".join(budget_problems))
        attempt = attempt_count(events, node["id"]) + 1
        key = f"node_started:{node['id']}:{attempt}"
        if graph_sha256(root) != graph_hash:
            raise ProjectCtlError("work-graph.yaml changed before node start; retry")
        event, created = append_idempotent_event(
            event_path,
            events,
            make_event(
                events=events,
                graph=graph,
                graph_hash=graph_hash,
                event_type="node_started",
                idempotency_key=key,
                actor_id=args.actor,
                actor_role=actual_role,
                route_class=actual_route,
                model=args.model or "human",
                node_id=node["id"],
                attempt=attempt,
                from_status=state,
                to_status="running",
                reason=args.reason or "node execution started",
                usage=event_usage(
                    worker_rounds=1,
                    frontier_calls=frontier_increment,
                ),
                metadata={
                    "node_spec_sha256": node_spec_sha256(node),
                    "loop_log_before": loop_log_state(root, node["id"]),
                    **budget_overrun_metadata(budget_overrun),
                },
            ),
        )
        if created:
            report_budget_overrun(budget_overrun)
        write_status(root, graph, events)
    return {
        "node_id": node["id"],
        "state": "running",
        "attempt": attempt,
        "event_id": event["event_id"],
        "created": created,
    }


def run_verification(
    root: Path,
    node: dict[str, Any],
    evidence_directory: Path,
    timeout_seconds: float,
) -> list[dict[str, Any]]:
    workdir = safe_project_path(root, node.get("workdir", "."))
    assert workdir is not None
    if not workdir.is_dir():
        raise ProjectCtlError(f"verification workdir does not exist: {node.get('workdir', '.')}")
    checks: list[dict[str, Any]] = []
    deadline = time.monotonic() + max(0.0, timeout_seconds)
    for index, command in enumerate(node["verification"]["commands"], start=1):
        started = time.monotonic()
        timed_out = False
        remaining_seconds = deadline - started
        try:
            if remaining_seconds <= 0:
                raise subprocess.TimeoutExpired(command, timeout=0)
            result = subprocess.run(
                command,
                cwd=workdir,
                shell=True,
                text=True,
                capture_output=True,
                timeout=remaining_seconds,
                check=False,
            )
            exit_code = result.returncode
            stdout = result.stdout
            stderr = result.stderr
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            exit_code = 124
            stdout = exc.stdout or ""
            stderr = exc.stderr or ""
            if isinstance(stdout, bytes):
                stdout = stdout.decode("utf-8", errors="replace")
            if isinstance(stderr, bytes):
                stderr = stderr.decode("utf-8", errors="replace")
        elapsed = time.monotonic() - started
        log_relative = (
            evidence_directory.relative_to(root) / f"check-{index:02d}.log"
        ).as_posix()
        log_path = root / log_relative
        log_content = (
            f"$ {command}\n"
            f"exit_code={exit_code}\n"
            f"timed_out={str(timed_out).lower()}\n"
            f"elapsed_seconds={elapsed:.3f}\n\n"
            f"[stdout]\n{stdout}\n\n[stderr]\n{stderr}\n"
        )
        atomic_write_text(log_path, log_content)
        checks.append(
            {
                "command": command,
                "workdir": node.get("workdir", "."),
                "exit_code": exit_code,
                "passed": exit_code == 0,
                "timed_out": timed_out,
                "elapsed_seconds": round(elapsed, 3),
                "log_path": log_relative,
                "log_sha256": sha256_file(log_path),
            }
        )
    return checks


UNRESOLVED_SUBMIT_NOTICE = (
    "带 unresolved_items 的提交不能被 accept，只能 rework；"
    "已知问题和限制应写进测试报告，不要填进 --unresolved"
)


def submitted_unresolved_items(args: argparse.Namespace) -> list[str]:
    # 空串不是未解决项（见 manifest 里的同一归一规则）。
    return [item.strip() for item in args.unresolved if item and item.strip()]


def check_unresolved_confirmation(args: argparse.Namespace) -> None:
    """--unresolved 会让本次提交无法 accept；要求显式确认后才继续。

    2026-10-15 n056 事故：已知问题被填进 --unresolved，独立评审判 accept 却记不上，
    只能 rework 再开一轮。检查放在任何加锁、验证、快照之前，拒绝时不写事件也不留证据目录。
    """
    items = submitted_unresolved_items(args)
    if not items:
        return
    listed = "; ".join(items)
    if not getattr(args, "confirm_unresolved", False):
        raise ProjectCtlError(
            f"{UNRESOLVED_SUBMIT_NOTICE}。本次 --unresolved: {listed}。"
            "确属未完成、须评审打回的事项时，加 --confirm-unresolved 重新提交；"
            "否则去掉 --unresolved，把问题写进测试报告后提交"
        )
    print(
        f"warning: {UNRESOLVED_SUBMIT_NOTICE}（已用 --confirm-unresolved 确认）："
        f"{listed}",
        file=sys.stderr,
    )


def command_submit(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    check_unresolved_confirmation(args)
    # Phase 1 only captures an immutable execution contract. Verification is
    # intentionally outside the project lock so status and other independent
    # nodes remain observable while a long check is running.
    with project_lock(root):
        graph, captured_graph_hash = load_valid_graph_snapshot(root)
        node_map = nodes_by_id(graph)
        if args.node_id not in node_map:
            raise ProjectCtlError(f"unknown node: {args.node_id}")
        node = node_map[args.node_id]
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        states, transition_errors = replay_states(graph, events)
        if transition_errors:
            raise ProjectCtlError("event history is invalid")
        if states[node["id"]] != "running":
            raise ProjectCtlError(f"node {node['id']} is not running")
        start_event = latest_start(events, node["id"])
        if start_event is None:
            raise ProjectCtlError("running node has no start event")
        if start_event.get("node_id") != args.node_id:
            raise ProjectCtlError("start event node does not match submission")
        expected_attempt = getattr(args, "expected_attempt", None)
        expected_start = getattr(args, "expected_start_event_id", None)
        if (expected_attempt is not None
                and start_event.get("attempt") != expected_attempt):
            raise ProjectCtlError("expected attempt does not match current start")
        if expected_start is not None and start_event.get("event_id") != expected_start:
            raise ProjectCtlError("expected start event does not match current start")
        executor = start_event["actor"]
        if (expected_attempt is not None or expected_start is not None) and executor.get("id") != args.actor:
            raise ProjectCtlError("only the current executor may submit this attempt")
        captured_node_hash = node_spec_sha256(node)
        # The attempt is bound to its start contract, or to the latest
        # owner-approved in-place amendment when the project allows those.
        if effective_node_spec_sha256(events, start_event) != captured_node_hash:
            raise ProjectCtlError(
                "node contract changed after start; block/resume and start a new attempt"
            )
        if executor.get("id") != args.actor:
            raise ProjectCtlError("only the current executor may submit this attempt")
        attempt = start_event["attempt"]
        start_event_id = start_event["event_id"]
        loop_before = start_event.get("metadata", {}).get("loop_log_before")
        if not isinstance(loop_before, dict):
            raise ProjectCtlError("node start event is missing loop_log_before")
        loop_after = loop_log_state(root, node["id"])
        if (
            not loop_after["exists"]
            or loop_after["size_bytes"] <= 0
            or loop_after["sha256"] == loop_before.get("sha256")
        ):
            raise ProjectCtlError(
                f"durable Loop log must be non-empty and updated after start: "
                f"{loop_after['path']}"
            )
        extra_tokens = args.input_tokens + args.output_tokens
        # Soft overrun warnings are recorded from the post-check below, which
        # is the accounting that actually lands in the ledger.
        budget_problems, _ = budget_check(
            graph,
            node,
            events,
            extra_worker_rounds=args.additional_worker_rounds,
            extra_frontier_calls=args.additional_frontier_calls,
            extra_tokens=extra_tokens,
            extra_cost_cny=args.cost_cny,
            extra_elapsed_seconds=args.elapsed_seconds,
        )
        if budget_problems:
            raise ProjectCtlError("; ".join(budget_problems))
        project_limit, node_limit = budget_limits(graph, node)
        project_used = accumulated_usage(events)
        node_used = accumulated_usage(events, node["id"])
        verification_timeout_seconds = min(
            project_limit["max_elapsed_hours"] * 3600
            - float(project_used["elapsed_seconds"])
            - args.elapsed_seconds,
            node_limit["max_elapsed_minutes"] * 60
            - float(node_used["elapsed_seconds"])
            - args.elapsed_seconds,
        )
        if node["verification"]["commands"] and verification_timeout_seconds <= 0:
            raise ProjectCtlError("no elapsed-time budget remains for verification")

    submission_uid = uuid.uuid4().hex
    evidence_directory = (
        root
        / "4.eval/control/evidence"
        / node["id"]
        / f"attempt-{attempt:03d}"
        / f"submission-{submission_uid}"
    )
    evidence_directory.mkdir(parents=True, exist_ok=False)
    checks = run_verification(
        root,
        node,
        evidence_directory,
        verification_timeout_seconds,
    )
    # Only a Run-bound, actually failed check may record absent paths. Legacy
    # callers and successful checks retain the original strict snapshot rule.
    allow_missing = (
        expected_attempt is not None and expected_start is not None
        and any(not check["passed"] for check in checks)
    )
    missing_artifacts: list[str] = []
    missing_evidence: list[str] = []

    def snapshot_declared(paths: list[str], label: str, missing: list[str]) -> list[dict[str, Any]]:
        snapshots = []
        for index, relative in enumerate(paths, start=1):
            try:
                snapshots.append(snapshot_artifact(
                    root, relative, evidence_directory / "snapshots", f"{label}-{index:02d}"
                ))
            except MissingSnapshotSource:
                if not allow_missing:
                    raise
                missing.append(relative)
            except FileNotFoundError:
                source_path = safe_project_path(root, relative)
                if not allow_missing or source_path is None or source_path.exists():
                    raise
                missing.append(relative)
        return snapshots

    artifacts = snapshot_declared(node["deliverables"], "deliverable", missing_artifacts)
    evidence_snapshots = snapshot_declared(
        node["verification"]["evidence_paths"], "evidence", missing_evidence
    )
    total_elapsed_seconds = args.elapsed_seconds + sum(
        float(check["elapsed_seconds"]) for check in checks
    )
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "project_id": graph["project_id"],
        "graph_revision": graph["graph_revision"],
        "graph_sha256": captured_graph_hash,
        "node_id": node["id"],
        "node_spec_sha256": captured_node_hash,
        "attempt": attempt,
        "submission": 0,
        "submission_id": submission_uid,
        "objective": node["objective"],
        "executor": {
            "actor": executor.get("id"),
            "role": executor.get("role"),
            "route_class": executor.get("route_class"),
            "model": executor.get("model"),
        },
        "started_at": start_event["occurred_at"],
        "submitted_at": utc_now(),
        "summary": args.summary,
        "artifacts": artifacts,
        "evidence": evidence_snapshots,
        "checks": checks,
        "acceptance_criteria": node["verification"]["acceptance_criteria"],
        "usage": event_usage(
            worker_rounds=args.additional_worker_rounds,
            frontier_calls=args.additional_frontier_calls,
            input_tokens=args.input_tokens,
            output_tokens=args.output_tokens,
            cost_cny=args.cost_cny,
            elapsed_seconds=total_elapsed_seconds,
        ),
        # 空串不是未解决项。`--unresolved ''` 会让 manifest 得到 [""]，
        # 而 accept 闸门只判列表真假，于是把一次实质通过的评审挡成 rework。
        # 归一：去空白、丢空项；真有内容的未解决项仍照常阻断 accept。
        "unresolved_items": submitted_unresolved_items(args),
        "budget_errors": [],
    }
    if missing_artifacts or missing_evidence:
        manifest["missing_artifacts"] = missing_artifacts
        manifest["missing_evidence"] = missing_evidence
    manifest_relative = (
        evidence_directory.relative_to(root) / "manifest.json"
    ).as_posix()
    manifest_path = root / manifest_relative

    # Phase 2 rechecks the graph, attempt and shared project budget before the
    # result becomes an event. Orphaned unreferenced evidence is safe if a race
    # invalidates the captured contract.
    with project_lock(root):
        current_graph, current_graph_hash = load_valid_graph_snapshot(root)
        if current_graph_hash != captured_graph_hash:
            raise ProjectCtlError(
                "work-graph.yaml changed during verification; evidence was not submitted"
            )
        current_node = nodes_by_id(current_graph).get(node["id"])
        if current_node is None or node_spec_sha256(current_node) != captured_node_hash:
            raise ProjectCtlError(
                "node contract changed during verification; evidence was not submitted"
            )
        events = read_events(event_path)
        states, transition_errors = replay_states(current_graph, events)
        if transition_errors:
            raise ProjectCtlError("event history is invalid")
        if states[node["id"]] != "running":
            raise ProjectCtlError(
                f"node {node['id']} changed to {states[node['id']]} during verification"
            )
        current_start = latest_start(events, node["id"])
        if current_start is None or current_start.get("event_id") != start_event_id:
            raise ProjectCtlError("node attempt changed during verification")
        if effective_node_spec_sha256(events, current_start) != captured_node_hash:
            raise ProjectCtlError(
                "node contract changed during verification; evidence was not submitted"
            )
        submission_number = (
            sum(
                1
                for item in events
                if item.get("node_id") == node["id"]
                and item.get("attempt") == attempt
                and item.get("event_type") in {"verification_failed", "node_submitted"}
            )
            + 1
        )
        post_check_budget_problems, post_check_budget_overrun = budget_check(
            current_graph,
            current_node,
            events,
            extra_worker_rounds=args.additional_worker_rounds,
            extra_frontier_calls=args.additional_frontier_calls,
            extra_tokens=extra_tokens,
            extra_cost_cny=args.cost_cny,
            extra_elapsed_seconds=total_elapsed_seconds,
        )
        manifest["submission"] = submission_number
        manifest["budget_errors"] = post_check_budget_problems
        manifest.pop("manifest_sha256", None)
        manifest["manifest_sha256"] = sha256_bytes(canonical_json(manifest))
        atomic_write_json(manifest_path, manifest)
        all_passed = (
            all(check["passed"] for check in checks) and not post_check_budget_problems
        )
        event_type = "node_submitted" if all_passed else "verification_failed"
        to_status = "submitted" if all_passed else "running"
        if graph_sha256(root) != captured_graph_hash:
            raise ProjectCtlError(
                "work-graph.yaml changed before submission event; evidence was not "
                "submitted"
            )
        event, created = append_idempotent_event(
            event_path,
            events,
            make_event(
                events=events,
                graph=current_graph,
                graph_hash=captured_graph_hash,
                event_type=event_type,
                idempotency_key=(
                    f"{event_type}:{node['id']}:{attempt}:{manifest['manifest_sha256']}"
                ),
                actor_id=args.actor,
                actor_role=executor.get("role") or node["owner_role"],
                route_class=executor.get("route_class"),
                model=executor.get("model"),
                node_id=node["id"],
                attempt=attempt,
                from_status="running",
                to_status=to_status,
                reason=(
                    args.summary
                    if all_passed
                    else "; ".join([args.summary, *post_check_budget_problems]).strip("; ")
                ),
                evidence_refs=[manifest_relative],
                usage=manifest["usage"],
                metadata={
                    "manifest_path": manifest_relative,
                    "manifest_sha256": manifest["manifest_sha256"],
                    "node_spec_sha256": captured_node_hash,
                    **budget_overrun_metadata(post_check_budget_overrun),
                },
            ),
        )
        if created:
            report_budget_overrun(post_check_budget_overrun)
        write_status(root, current_graph, events)
    result = {
        "node_id": node["id"],
        "attempt": attempt,
        "state": to_status,
        "checks_passed": all_passed,
        "manifest": manifest_relative,
        "event_id": event["event_id"],
        "created": created,
    }
    if not all_passed:
        raise ProjectCtlError(
            "verification failed; node remains running; "
            f"inspect {manifest_relative}"
        )
    return result


def command_review(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    report_path = safe_project_path(root, args.report)
    assert report_path is not None
    if not report_path.is_file():
        raise ProjectCtlError(f"review report does not exist: {args.report}")
    if protected_control_overlap(root, args.report):
        raise ProjectCtlError("review report source cannot be inside protected control state")

    with project_lock(root):
        graph, graph_hash = load_valid_graph_snapshot(root)
        node_map = nodes_by_id(graph)
        if args.node_id not in node_map:
            raise ProjectCtlError(f"unknown node: {args.node_id}")
        node = node_map[args.node_id]
        required_route = node["review_policy"]["route_class"]
        if args.route_class not in ROUTE_CLASSES or not route_meets(
            args.route_class, required_route
        ):
            raise ProjectCtlError(
                f"review route {args.route_class!r} does not satisfy "
                f"{required_route!r}"
            )
        if args.route_class != "human" and not args.model:
            raise ProjectCtlError("--model is required for non-human review")
        if node["kind"] == "human_gate" and args.route_class != "human":
            raise ProjectCtlError("human_gate acceptance requires a human reviewer")
        required_role = node["review_policy"]["reviewer_role"]
        if args.role != required_role:
            raise ProjectCtlError(
                f"reviewer role {args.role!r} does not match required "
                f"{required_role!r}"
            )
        if args.decision == "accept" and args.blocker:
            raise ProjectCtlError("an accept decision cannot contain blockers")
        if args.decision == "rework" and not args.blocker:
            raise ProjectCtlError("a rework decision requires at least one --blocker")
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        states, transition_errors = replay_states(graph, events)
        if transition_errors:
            raise ProjectCtlError("event history is invalid")
        if states[node["id"]] != "submitted":
            raise ProjectCtlError(f"node {node['id']} is not submitted")
        submitted = next(
            (
                event
                for event in reversed(events)
                if event.get("event_type") == "node_submitted"
                and event.get("node_id") == node["id"]
            ),
            None,
        )
        if submitted is None:
            raise ProjectCtlError("submitted node has no manifest event")
        manifest_relative = submitted["metadata"]["manifest_path"]
        manifest_path = safe_project_path(root, manifest_relative)
        assert manifest_path is not None
        manifest = verify_hashed_json(
            manifest_path,
            submitted["metadata"]["manifest_sha256"],
            "manifest_sha256",
        )
        if manifest["executor"]["actor"] == args.reviewer:
            raise ProjectCtlError("reviewer must be independent from executor")
        if not all(check.get("passed") is True for check in manifest.get("checks", [])):
            raise ProjectCtlError("manifest contains failed verification checks")
        if args.decision == "accept" and manifest.get("unresolved_items"):
            raise ProjectCtlError(
                "cannot accept a submission with unresolved_items; request rework"
            )
        current_node_spec_hash = node_spec_sha256(node)
        manifest_node_spec_hash = manifest.get("node_spec_sha256")
        if args.decision == "accept" and manifest_node_spec_hash != current_node_spec_hash:
            raise ProjectCtlError(
                "node contract changed after submission; request rework and start "
                "a new attempt"
            )
        review_frontier_calls = int(args.route_class == "frontier")
        review_tokens = args.input_tokens + args.output_tokens
        budget_problems, budget_overrun = budget_check(
            graph,
            node,
            events,
            extra_frontier_calls=review_frontier_calls,
            extra_tokens=review_tokens,
            extra_cost_cny=args.cost_cny,
            extra_elapsed_seconds=args.elapsed_seconds,
            extra_token_role="reviewer",
        )
        if budget_problems:
            raise ProjectCtlError("; ".join(budget_problems))

        attempt = submitted["attempt"]
        review_directory = (
            root
            / "4.eval/control/reviews"
            / node["id"]
            / f"attempt-{attempt:03d}"
            / f"review-{uuid.uuid4().hex}"
        )
        review_directory.mkdir(parents=True, exist_ok=False)
        report_snapshot = snapshot_artifact(
            root,
            args.report,
            review_directory / "snapshots",
            "report",
        )
        review: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "project_id": graph["project_id"],
            "graph_revision": graph["graph_revision"],
            "graph_sha256": graph_hash,
            "node_id": node["id"],
            "node_spec_sha256": manifest_node_spec_hash,
            "attempt": attempt,
            "reviewed_manifest_path": manifest_relative,
            "reviewed_manifest_sha256": manifest["manifest_sha256"],
            "reviewer": {
                "actor": args.reviewer,
                "role": args.role,
                "route_class": args.route_class,
                "model": args.model or "human",
            },
            "independent_from_executor": True,
            "decision": args.decision,
            "reason": args.reason,
            "blockers": args.blocker,
            "usage": event_usage(
                frontier_calls=review_frontier_calls,
                input_tokens=args.input_tokens,
                output_tokens=args.output_tokens,
                cost_cny=args.cost_cny,
                elapsed_seconds=args.elapsed_seconds,
            ),
            "report": report_snapshot,
            "reviewed_at": utc_now(),
        }
        review["review_sha256"] = sha256_bytes(canonical_json(review))
        review_relative = (
            review_directory.relative_to(root) / "review.json"
        ).as_posix()
        review_path = root / review_relative
        atomic_write_json(review_path, review)
        if graph_sha256(root) != graph_hash:
            raise ProjectCtlError(
                "work-graph.yaml changed during review; review was not recorded"
            )
        event_type = "node_accepted" if args.decision == "accept" else "node_rework"
        to_status = "accepted" if args.decision == "accept" else "rework"
        event, created = append_idempotent_event(
            event_path,
            events,
            make_event(
                events=events,
                graph=graph,
                graph_hash=graph_hash,
                event_type=event_type,
                idempotency_key=(
                    f"{event_type}:{node['id']}:{attempt}:{review['review_sha256']}"
                ),
                actor_id=args.reviewer,
                actor_role=args.role,
                route_class=args.route_class,
                model=args.model or "human",
                node_id=node["id"],
                attempt=attempt,
                from_status="submitted",
                to_status=to_status,
                reason=args.reason,
                evidence_refs=[report_snapshot["snapshot_path"], review_relative],
                usage=event_usage(
                    frontier_calls=review_frontier_calls,
                    input_tokens=args.input_tokens,
                    output_tokens=args.output_tokens,
                    cost_cny=args.cost_cny,
                    elapsed_seconds=args.elapsed_seconds,
                ),
                metadata={
                    "review_path": review_relative,
                    "review_sha256": review["review_sha256"],
                    "manifest_path": manifest_relative,
                    "manifest_sha256": manifest["manifest_sha256"],
                    "node_spec_sha256": manifest_node_spec_hash,
                    **budget_overrun_metadata(budget_overrun),
                },
            ),
        )
        if created:
            report_budget_overrun(budget_overrun)
        write_status(root, graph, events)
    return {
        "node_id": node["id"],
        "attempt": attempt,
        "decision": args.decision,
        "state": to_status,
        "review": review_relative,
        "event_id": event["event_id"],
        "created": created,
    }


def command_block(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    with project_lock(root):
        graph, captured_graph_hash = load_valid_graph_snapshot(root)
        node_map = nodes_by_id(graph)
        if args.node_id not in node_map:
            raise ProjectCtlError(f"unknown node: {args.node_id}")
        node = node_map[args.node_id]
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        states, _ = replay_states(graph, events)
        state = states[node["id"]]
        if state not in TRANSITIONS["node_blocked"][0]:
            raise ProjectCtlError(f"cannot block node from state {state}")

    evidence_refs, evidence_snapshots = snapshot_incident_evidence(
        root, node["id"], "node_blocked", args.evidence
    )
    with project_lock(root):
        current_graph, current_graph_hash = load_valid_graph_snapshot(root)
        if current_graph_hash != captured_graph_hash:
            raise ProjectCtlError(
                "work-graph.yaml changed while block evidence was captured"
            )
        events = read_events(event_path)
        states, transition_errors = replay_states(current_graph, events)
        if transition_errors:
            raise ProjectCtlError("event history is invalid")
        state = states[node["id"]]
        if state not in TRANSITIONS["node_blocked"][0]:
            raise ProjectCtlError(f"cannot block node from state {state}")
        attempt = attempt_count(events, node["id"]) or None
        block_number = (
            sum(
                1
                for item in events
                if item.get("event_type") == "node_blocked"
                and item.get("node_id") == node["id"]
            )
            + 1
        )
        if graph_sha256(root) != captured_graph_hash:
            raise ProjectCtlError("work-graph.yaml changed before block event; retry")
        event, created = append_idempotent_event(
            event_path,
            events,
            make_event(
                events=events,
                graph=current_graph,
                graph_hash=captured_graph_hash,
                event_type="node_blocked",
                idempotency_key=f"node_blocked:{node['id']}:{block_number}",
                actor_id=args.actor,
                actor_role=args.role,
                route_class=None,
                model=None,
                node_id=node["id"],
                attempt=attempt,
                from_status=state,
                to_status="blocked",
                reason=args.reason,
                evidence_refs=evidence_refs,
                metadata={
                    "required_action": args.required_action,
                    "evidence_snapshots": evidence_snapshots,
                },
            ),
        )
        write_status(root, current_graph, events)
    return {
        "node_id": node["id"],
        "state": "blocked",
        "event_id": event["event_id"],
        "created": created,
    }


def command_resume(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    with project_lock(root):
        graph, graph_hash = load_valid_graph_snapshot(root)
        node_map = nodes_by_id(graph)
        if args.node_id not in node_map:
            raise ProjectCtlError(f"unknown node: {args.node_id}")
        node = node_map[args.node_id]
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        states, _ = replay_states(graph, events)
        state = states[node["id"]]
        if state not in TRANSITIONS["node_resumed"][0]:
            raise ProjectCtlError(
                f"node {node['id']} is {state}, not blocked or failed"
            )
        if not all(states[dependency] == "accepted" for dependency in node["depends_on"]):
            raise ProjectCtlError("dependencies are not accepted")
        budget_problems, budget_overrun = budget_check(graph, node, events)
        if budget_problems:
            raise ProjectCtlError("; ".join(budget_problems))
        attempt = attempt_count(events, node["id"]) or None
        resume_number = (
            sum(
                1
                for item in events
                if item.get("event_type") == "node_resumed"
                and item.get("node_id") == node["id"]
            )
            + 1
        )
        if graph_sha256(root) != graph_hash:
            raise ProjectCtlError("work-graph.yaml changed before resume event; retry")
        event, created = append_idempotent_event(
            event_path,
            events,
            make_event(
                events=events,
                graph=graph,
                graph_hash=graph_hash,
                event_type="node_resumed",
                idempotency_key=f"node_resumed:{node['id']}:{resume_number}",
                actor_id=args.actor,
                actor_role=args.role,
                route_class=None,
                model=None,
                node_id=node["id"],
                attempt=attempt,
                from_status=state,
                to_status="ready",
                reason=args.reason,
                metadata=budget_overrun_metadata(budget_overrun),
            ),
        )
        if created:
            report_budget_overrun(budget_overrun)
        write_status(root, graph, events)
    return {
        "node_id": node["id"],
        "state": "ready",
        "event_id": event["event_id"],
        "created": created,
    }


def command_fail(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    with project_lock(root):
        graph, captured_graph_hash = load_valid_graph_snapshot(root)
        node_map = nodes_by_id(graph)
        if args.node_id not in node_map:
            raise ProjectCtlError(f"unknown node: {args.node_id}")
        node = node_map[args.node_id]
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        states, transition_errors = replay_states(graph, events)
        if transition_errors:
            raise ProjectCtlError("event history is invalid")
        state = states[node["id"]]
        if state not in TRANSITIONS["node_failed"][0]:
            raise ProjectCtlError(f"cannot fail node from state {state}")

    evidence_refs, evidence_snapshots = snapshot_incident_evidence(
        root, node["id"], "node_failed", args.evidence
    )
    with project_lock(root):
        current_graph, current_graph_hash = load_valid_graph_snapshot(root)
        if current_graph_hash != captured_graph_hash:
            raise ProjectCtlError(
                "work-graph.yaml changed while failure evidence was captured"
            )
        events = read_events(event_path)
        states, transition_errors = replay_states(current_graph, events)
        if transition_errors:
            raise ProjectCtlError("event history is invalid")
        state = states[node["id"]]
        if state not in TRANSITIONS["node_failed"][0]:
            raise ProjectCtlError(f"cannot fail node from state {state}")
        attempt = attempt_count(events, node["id"]) or None
        failure_number = (
            sum(
                1
                for item in events
                if item.get("event_type") == "node_failed"
                and item.get("node_id") == node["id"]
            )
            + 1
        )
        if graph_sha256(root) != captured_graph_hash:
            raise ProjectCtlError("work-graph.yaml changed before failure event; retry")
        event, created = append_idempotent_event(
            event_path,
            events,
            make_event(
                events=events,
                graph=current_graph,
                graph_hash=captured_graph_hash,
                event_type="node_failed",
                idempotency_key=f"node_failed:{node['id']}:{failure_number}",
                actor_id=args.actor,
                actor_role=args.role,
                route_class=None,
                model=None,
                node_id=node["id"],
                attempt=attempt,
                from_status=state,
                to_status="failed",
                reason=args.reason,
                evidence_refs=evidence_refs,
                metadata={"evidence_snapshots": evidence_snapshots},
            ),
        )
        write_status(root, current_graph, events)
    return {
        "node_id": node["id"],
        "state": "failed",
        "event_id": event["event_id"],
        "created": created,
    }


def command_amend(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    """Rebind a running attempt to an owner-approved amended node contract.

    Opt-in via policies.contract_amendment: in_place. The amended spec must
    already be in a validated graph revision; this only records, with the
    owner's words, that the running attempt now answers to it.
    """
    with project_lock(root):
        graph, graph_hash = load_valid_graph_snapshot(root)
        if not contract_amendment_enabled(graph):
            raise ProjectCtlError(
                "in-place contract amendment is disabled for this project; set "
                "policies.contract_amendment: in_place or block/resume and start "
                "a new attempt"
            )
        node_map = nodes_by_id(graph)
        if args.node_id not in node_map:
            raise ProjectCtlError(f"unknown node: {args.node_id}")
        node = node_map[args.node_id]
        if not args.owner_quote.strip():
            raise ProjectCtlError("--owner-quote must record the owner's exact words")
        if not args.reason.strip():
            raise ProjectCtlError("--reason must be non-empty")
        event_path, _ = control_paths(root, graph)
        events = read_events(event_path)
        states, transition_errors = replay_states(graph, events)
        if transition_errors:
            raise ProjectCtlError("event history is invalid")
        state = states[node["id"]]
        if state not in TRANSITIONS["node_contract_amended"][0]:
            raise ProjectCtlError(
                f"node {node['id']} is {state}, not running; only a running attempt "
                "can be amended in place"
            )
        start_event = latest_start(events, node["id"])
        if start_event is None:
            raise ProjectCtlError("running node has no start event")
        from_hash = effective_node_spec_sha256(events, start_event)
        to_hash = node_spec_sha256(node)
        if from_hash == to_hash:
            raise ProjectCtlError(
                "node contract is unchanged since start or the last amendment; "
                "nothing to amend"
            )
        executor = start_event["actor"]
        # Identities are self-asserted (same trust model as graph edits); the
        # owner quote is the authority. Still, the executor may not record an
        # amendment of its own contract.
        if args.actor == executor.get("id"):
            raise ProjectCtlError(
                "the running executor cannot amend its own contract; the amendment "
                "must be recorded by another actor"
            )
        if args.role in {node["owner_role"], executor.get("role")}:
            raise ProjectCtlError(
                f"amendment role {args.role!r} is the executor role; record it as "
                "planner/owner instead"
            )
        # The running executor must still qualify under the amended contract;
        # otherwise the attempt could never be accepted.
        if executor.get("role") != node["owner_role"]:
            raise ProjectCtlError(
                f"amended owner_role {node['owner_role']!r} does not match running "
                f"executor role {executor.get('role')!r}; block/resume and start a "
                "new attempt"
            )
        if not route_meets(str(executor.get("route_class")), node["route_class"]):
            raise ProjectCtlError(
                f"running executor route {executor.get('route_class')!r} does not "
                f"satisfy amended route_class {node['route_class']!r}; block/resume "
                "and start a new attempt"
            )
        attempt = start_event["attempt"]
        # Numbered per attempt so A->B, B->A, A->B never collide on the key.
        amendment_number = (
            sum(
                1
                for item in events
                if item.get("event_type") == "node_contract_amended"
                and item.get("node_id") == node["id"]
                and item.get("attempt") == attempt
            )
            + 1
        )
        if graph_sha256(root) != graph_hash:
            raise ProjectCtlError("work-graph.yaml changed before amendment event; retry")
        event, created = append_idempotent_event(
            event_path,
            events,
            make_event(
                events=events,
                graph=graph,
                graph_hash=graph_hash,
                event_type="node_contract_amended",
                idempotency_key=(
                    f"node_contract_amended:{node['id']}:{attempt}:"
                    f"{amendment_number}:{to_hash}"
                ),
                actor_id=args.actor,
                actor_role=args.role,
                route_class=args.route_class,
                model=args.model,
                node_id=node["id"],
                attempt=attempt,
                from_status=state,
                to_status="running",
                reason=args.reason,
                usage=event_usage(),
                metadata={
                    "from_node_spec_sha256": from_hash,
                    "to_node_spec_sha256": to_hash,
                    "owner_quote": args.owner_quote,
                    "graph_revision": graph["graph_revision"],
                },
            ),
        )
        write_status(root, graph, events)
    return {
        "node_id": node["id"],
        "state": "running",
        "attempt": attempt,
        "from_node_spec_sha256": from_hash,
        "to_node_spec_sha256": to_hash,
        "event_id": event["event_id"],
        "created": created,
    }


# 只读接口只返回「元数据」，不返回任何自由文本原文（rev 175，attempt 6 收紧）。
#
# - 文件（证据、评审报告、loop 日志、manifest）：路径、大小、sha256、mtime、账本引用。
# - 人写文本字段（事件 reason、required_action、budget_overrun，评审 blockers 与 reason，
#   提交说明，节点标题、合同目标与验收标准）：只返回 {length, sha256, source, field}，
#   原文由 GUI 按 source + field 在本机自己读（events.jsonl、review.json、work-graph.yaml）。
# - 其余字段都是格式受控的标识或枚举：id、时间戳、状态、路由档、事件类型、简称、生命周期、
#   路径。格式不符合规则一律返回 null，不做 str() 转换。
# - 映射一律按固定键白名单输出，未知键丢弃；没有任何地方遍历输入的键。
# - 错误一律是固定错误码 + 固定说明（只可能附带行号与本模块常量里的字段名）。stdout 与
#   stderr 都只有这一行；原始异常在任何运行模式下都丢弃，没有调试开关（attempt 8，R15）。
#   参数解析错误同样换成固定码，不回显参数。
# - 项目根目录描述符从 / 起逐级 openat(O_NOFOLLOW|O_DIRECTORY) 取得，祖先或根本身是软链
#   即拒绝；一次读取命令全程复用这一个描述符（attempt 7，R17）。读取的每个数据源（README、
#   work-graph.yaml、事件账本、证据文件）再从它逐层 O_NOFOLLOW 打开，校验普通文件，解析与
#   哈希用同一份字节。
READ_SOURCE_MAX_BYTES = 50 * 1024 * 1024
READ_RECORD_MAX_BYTES = 1024 * 1024
READ_SNAPSHOT_ATTEMPTS = 3
READ_LIST_ITEMS = 100
READ_FILE_REFERENCES = 200
README_RELATIVE = "README.md"
GRAPH_RELATIVE = "work-graph.yaml"
SHA256_HEX_RE = re.compile(r"[0-9a-f]{64}")
IDENTIFIER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:@+/-]{0,127}")
PROJECT_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
NODE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}")
EVENT_ID_RE = re.compile(r"evt_[0-9]{6,}_[0-9a-f]{8}")
TIMESTAMP_RE = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,9})?"
    r"(?:Z|[+-][0-9]{2}:[0-9]{2})"
)
SCHEMA_VERSION_RE = re.compile(r"[0-9]{1,3}\.[0-9]{1,3}")
# 简称：中文或字母数字开头，最多 16 个字符，只允许中文、字母数字、空格、·、- 。
SHORT_NAME_RE = re.compile(
    r"[0-9A-Za-z㐀-鿿豈-﫿][0-9A-Za-z㐀-鿿豈-﫿·・ -]{0,15}"
)
PATH_SEGMENT_RE = re.compile(r"[^\x00-\x20\x7f/\\]{1,255}")
LIFECYCLE_STAGES = frozenset(
    {"discovery", "design", "poc", "dev", "online", "maintained", "sunset"}
)
EVENT_TYPES_KNOWN = frozenset({*TRANSITIONS, "project_initialized", "graph_validated", "external_sync"})
SNAPSHOT_TYPES = frozenset({"file", "directory"})
PROJECT_BUDGET_KEYS = (
    "max_worker_rounds",
    "max_frontier_calls",
    "soft_token_budget",
    "max_cost_cny",
    "max_elapsed_hours",
)
NODE_BUDGET_KEYS = (
    "max_worker_rounds",
    "max_frontier_calls",
    "soft_token_budget",
    "max_cost_cny",
    "max_elapsed_minutes",
)
READ_ERROR_MESSAGES = {
    "project_unresolved": "project root with work-graph.yaml was not found",
    "project_root_unsafe": "project root path must be absolute and must not traverse symlinks",
    "graph_unreadable": "work-graph.yaml cannot be read as a regular project file",
    "graph_invalid": "work-graph.yaml is not a valid graph",
    "graph_changed_retry": "work-graph.yaml changed during read; retry",
    "ledger_unreadable": "event log cannot be read as a regular project file",
    "ledger_invalid": "event log contains an invalid line",
    "ledger_chain_invalid": "event log hash chain is broken",
    "history_invalid": "event history failed state replay",
    "readme_unreadable": "README.md cannot be read as a regular project file",
    "frontmatter_invalid": "README.md frontmatter is missing or invalid",
    "node_not_found": "requested node does not exist in the graph",
    "cursor_not_found": "requested event cursor does not exist",
    "argument_invalid": "read arguments are invalid",
    "path_outside_project": "path must be project-relative, without '..', and must not traverse symlinks",
    "file_not_found": "file does not exist",
    "file_unreadable": "file is not a readable regular file",
    "file_too_large": "file exceeds the read processing limit",
    "record_invalid": "controller record failed validation",
    "read_failed": "read failed",
}


class ReadError(ProjectCtlError):
    """读取接口的错误：固定错误码 + 固定说明，绝不拼入来源值。"""

    def __init__(self, code: str, *, line: int | None = None, field: str | None = None) -> None:
        if code not in READ_ERROR_MESSAGES:
            code = "read_failed"
        self.code = code
        detail = ""
        if line is not None:
            detail += f" (line {int(line)}"
            detail += f", field {field})" if field else ")"
        super().__init__(f"{code}: {READ_ERROR_MESSAGES[code]}{detail}")


def read_failure(exc: BaseException) -> ReadError:
    """把读取命令的任何异常换成固定错误。原始异常在任何运行模式下都丢弃：不写 stdout，
    不写 stderr，也没有调试开关。只返回固定码、固定说明与安全定位（行号、常量字段名）。"""
    if isinstance(exc, ReadError):
        return exc
    if isinstance(exc, ProjectCtlError) and str(exc).startswith("work-graph.yaml not found"):
        return ReadError("project_unresolved")
    return ReadError("read_failed")


def text_digest(value: Any, source: str, field: str) -> dict[str, Any] | None:
    """人写文本只给长度与 sha256，以及去哪里读原文（source 文件 + field 位置）。"""
    if not isinstance(value, str):
        return None
    return {
        "length": len(value),
        "sha256": sha256_bytes(value.encode("utf-8", "surrogatepass")),
        "source": source,
        "field": field,
    }


def pattern_field(pattern: re.Pattern[str]) -> Any:
    def project(value: Any) -> str | None:
        return value if isinstance(value, str) and pattern.fullmatch(value) else None

    return project


def enum_field(allowed: Any) -> Any:
    def project(value: Any) -> str | None:
        return value if isinstance(value, str) and value in allowed else None

    return project


identifier_field = pattern_field(IDENTIFIER_RE)
event_id_field = pattern_field(EVENT_ID_RE)
node_id_field = pattern_field(NODE_ID_RE)
timestamp_field = pattern_field(TIMESTAMP_RE)
sha256_field = pattern_field(SHA256_HEX_RE)
state_field = enum_field(NODE_STATES)
route_field = enum_field(ROUTE_CLASSES)
event_type_field = enum_field(EVENT_TYPES_KNOWN)


def path_field(value: Any) -> str | None:
    """项目内相对路径：逐段检查，不允许空段、`.`、`..`、空白与控制字符。"""
    if not isinstance(value, str) or not value or len(value) > 512 or value.startswith("/"):
        return None
    for segment in value.split("/"):
        if segment in ("", ".", "..") or not PATH_SEGMENT_RE.fullmatch(segment):
            return None
    return value


def int_field(value: Any) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) else None


def number_field(value: Any) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return value


def bool_field(value: Any) -> bool | None:
    return value if isinstance(value, bool) else None


def list_field(value: Any, item: Any) -> list[Any] | None:
    if not isinstance(value, list):
        return None
    return [item(entry) for entry in value[:READ_LIST_ITEMS]]


def mapping_field(value: Any, fields: dict[str, Any]) -> dict[str, Any] | None:
    """按字段白名单投影一个映射；只遍历白名单，不在白名单里的键直接丢弃。"""
    if not isinstance(value, dict):
        return None
    return {key: project(value[key]) for key, project in fields.items() if key in value}


ACTOR_FIELDS: dict[str, Any] = {
    "id": identifier_field,
    "model": identifier_field,
    "role": identifier_field,
    "route_class": route_field,
}
USAGE_FIELDS: dict[str, Any] = {
    key: number_field
    for key in (
        "cost_cny",
        "elapsed_seconds",
        "frontier_calls",
        "input_tokens",
        "output_tokens",
        "worker_rounds",
    )
}
FILE_STATE_FIELDS: dict[str, Any] = {
    "path": path_field,
    "exists": bool_field,
    "sha256": sha256_field,
    "size_bytes": int_field,
}
EVIDENCE_SNAPSHOT_FIELDS: dict[str, Any] = {
    "type": enum_field(SNAPSHOT_TYPES),
    "source_path": path_field,
    "snapshot_path": path_field,
    "sha256": sha256_field,
    "size_bytes": int_field,
}
# metadata 的结构化已知键；人写文本键（required_action、budget_overrun）在
# project_event 里单独转成摘要，owner_quote 等其余键一律丢弃。
EVENT_METADATA_FIELDS: dict[str, Any] = {
    "graph_sha256": sha256_field,
    "graph_revision": int_field,
    "node_spec_sha256": sha256_field,
    "from_node_spec_sha256": sha256_field,
    "to_node_spec_sha256": sha256_field,
    "manifest_path": path_field,
    "manifest_sha256": sha256_field,
    "review_path": path_field,
    "review_sha256": sha256_field,
    "loop_log_before": lambda value: mapping_field(value, FILE_STATE_FIELDS),
    "evidence_snapshots": lambda value: list_field(
        value, lambda item: mapping_field(item, EVIDENCE_SNAPSHOT_FIELDS)
    ),
}
EVENT_FIELDS: dict[str, Any] = {
    "event_id": event_id_field,
    "seq": int_field,
    "schema_version": pattern_field(SCHEMA_VERSION_RE),
    "event_type": event_type_field,
    "occurred_at": timestamp_field,
    "project_id": pattern_field(PROJECT_ID_RE),
    "node_id": node_id_field,
    "attempt": int_field,
    "from_status": state_field,
    "to_status": state_field,
    "graph_revision": int_field,
    "graph_sha256": sha256_field,
    "prev_event_sha256": sha256_field,
    "event_sha256": sha256_field,
    "actor": lambda value: mapping_field(value, ACTOR_FIELDS),
    "evidence_refs": lambda value: list_field(value, path_field),
    "usage": lambda value: mapping_field(value, USAGE_FIELDS),
}
EVENT_PROJECTION_NOTE = (
    "whitelist projection: unknown fields are dropped; free-text fields are returned as "
    "{length, sha256, source, field} digests; event_sha256 is the ledger hash of the full "
    "record and cannot be recomputed from this projection"
)


def event_metadata(event: dict[str, Any]) -> dict[str, Any]:
    metadata = event.get("metadata")
    return metadata if isinstance(metadata, dict) else {}


def event_evidence_refs(event: dict[str, Any]) -> list[Any]:
    refs = event.get("evidence_refs")
    return refs[:READ_LIST_ITEMS] if isinstance(refs, list) else []


def project_event(event: dict[str, Any], ledger: str) -> dict[str, Any]:
    projected = mapping_field(event, EVENT_FIELDS)
    assert projected is not None
    if "reason" in event:
        projected["reason_digest"] = text_digest(event["reason"], ledger, "reason")
    if "metadata" in event:
        source = event_metadata(event)
        metadata = mapping_field(source, EVENT_METADATA_FIELDS) or {}
        if "required_action" in source:
            metadata["required_action_digest"] = text_digest(
                source["required_action"], ledger, "metadata.required_action"
            )
        if "budget_overrun" in source:
            metadata["budget_overrun_digests"] = (
                [
                    text_digest(item, ledger, f"metadata.budget_overrun[{index}]")
                    for index, item in enumerate(source["budget_overrun"][:READ_LIST_ITEMS])
                ]
                if isinstance(source["budget_overrun"], list)
                else None
            )
        projected["metadata"] = metadata
    return projected


def budget_limits_projection(limits: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    """预算上限只输出 Graph 合同定义的固定键；未知键丢弃，非数值为 null。"""
    source = limits if isinstance(limits, dict) else {}
    return {key: number_field(source.get(key)) for key in keys}


def check_read_relative(relative: Any) -> list[str]:
    if not isinstance(relative, str) or not relative or relative.startswith("/") or "\x00" in relative:
        raise ReadError("path_outside_project")
    parts = relative.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ReadError("path_outside_project")
    return parts


# 逐级打开祖先目录只需要「可进入」权限：Linux 用 O_PATH，macOS 用 O_SEARCH，都没有时退回只读。
ROOT_WALK_FLAGS = (
    getattr(os, "O_PATH", 0) or getattr(os, "O_SEARCH", 0) or os.O_RDONLY
) | os.O_DIRECTORY | os.O_NOFOLLOW
ROOT_ERROR_CODES = frozenset({"project_unresolved", "project_root_unsafe"})
_READ_ROOT: contextvars.ContextVar[tuple[str, int] | None] = contextvars.ContextVar(
    "projectctl_read_root", default=None
)


def open_root_directory(root: Path) -> int:
    """从 / 起逐级 openat(O_NOFOLLOW|O_DIRECTORY) 打开到项目根，返回根目录描述符。

    不按绝对路径一次 open：那样 O_NOFOLLOW 只管最后一级，祖先目录被换成软链时仍会跟随。
    这里每一级都在上一级的描述符里打开，任何一级（含根本身）是软链都会失败并拒绝。"""
    text = os.fspath(root)
    if not os.path.isabs(text) or "\x00" in text:
        raise ReadError("project_root_unsafe")
    parts = [part for part in text.split("/") if part]
    if any(part in (".", "..") for part in parts):
        raise ReadError("project_root_unsafe")
    try:
        descriptor = os.open("/", ROOT_WALK_FLAGS)
    except OSError as exc:
        raise ReadError("project_unresolved") from exc
    try:
        for part in parts:
            next_descriptor = os.open(part, ROOT_WALK_FLAGS, dir_fd=descriptor)
            os.close(descriptor)
            descriptor = next_descriptor
        if not stat.S_ISDIR(os.fstat(descriptor).st_mode):
            raise ReadError("project_root_unsafe")
    except OSError as exc:
        os.close(descriptor)
        if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
            raise ReadError("project_root_unsafe") from exc
        raise ReadError("project_unresolved") from exc
    except BaseException:
        os.close(descriptor)
        raise
    return descriptor


@contextlib.contextmanager
def read_root_session(root: Path, inherited_fd: int | None = None) -> Iterator[int]:
    """一次读取命令只安全打开一次项目根，期间所有数据源都从这个描述符打开。"""
    if inherited_fd is None:
        descriptor = open_root_directory(root)
    else:
        try:
            if inherited_fd < 3:
                raise ReadError("project_root_unsafe")
            descriptor = os.dup(inherited_fd)
            try:
                inherited = os.fstat(descriptor)
                if not stat.S_ISDIR(inherited.st_mode):
                    raise ReadError("project_root_unsafe")
                # Compare before reading any project file; keep using the held descriptor afterwards.
                declared_fd = open_root_directory(root)
                try:
                    declared = os.fstat(declared_fd)
                    if (inherited.st_dev, inherited.st_ino) != (declared.st_dev, declared.st_ino):
                        raise ReadError("project_root_unsafe")
                finally:
                    os.close(declared_fd)
            except BaseException:
                os.close(descriptor)
                raise
        except OSError as exc:
            raise ReadError("project_root_unsafe") from exc
    token = _READ_ROOT.set((os.fspath(root), descriptor))
    try:
        yield descriptor
    finally:
        _READ_ROOT.reset(token)
        os.close(descriptor)


def acquire_root_descriptor(root: Path) -> tuple[int, bool]:
    """返回 (根描述符, 是否需要调用方关闭)。处在 read_root_session 内则复用会话描述符；
    否则（直接调用的辅助函数）按同样的逐级方式现开一个。"""
    held = _READ_ROOT.get()
    if held is not None and held[0] == os.fspath(root):
        return held[1], False
    return open_root_directory(root), True


def open_project_file(root: Path, relative: str) -> int:
    """从项目根目录描述符逐层打开：每层 O_NOFOLLOW，最终组件另加 O_NONBLOCK 并立即
    fstat 只接受普通文件。检查与读取用同一个描述符，没有检查后再按路径打开的窗口。
    根描述符本身由 open_root_directory 从 / 起逐级安全取得。"""
    parts = check_read_relative(relative)
    flags = os.O_RDONLY | os.O_NOFOLLOW
    directory_flags = flags | os.O_DIRECTORY
    root_descriptor, owns_root = acquire_root_descriptor(root)
    parent_descriptor = root_descriptor
    try:
        try:
            for component in parts[:-1]:
                next_descriptor = os.open(component, directory_flags, dir_fd=parent_descriptor)
                if parent_descriptor != root_descriptor:
                    os.close(parent_descriptor)
                parent_descriptor = next_descriptor
            descriptor = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent_descriptor)
        except OSError as exc:
            if exc.errno == errno.ENOENT:
                raise ReadError("file_not_found") from exc
            if exc.errno in (errno.ELOOP, errno.ENOTDIR, errno.EMLINK):
                # O_NOFOLLOW 碰到软链（或软链形成的「非目录」）：可能指出项目，一律拒绝。
                raise ReadError("path_outside_project") from exc
            raise ReadError("file_unreadable") from exc
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ReadError("file_unreadable")
        except BaseException:
            os.close(descriptor)
            raise
        return descriptor
    finally:
        if parent_descriptor != root_descriptor:
            os.close(parent_descriptor)
        if owns_root:
            os.close(root_descriptor)


def read_project_bytes(
    root: Path, relative: str, limit: int, *, unreadable_code: str = "file_unreadable"
) -> bytes:
    """固定数据源（README、Graph、账本、评审记录）的安全读取：同一描述符检查并读取。"""
    try:
        descriptor = open_project_file(root, relative)
    except ReadError as exc:
        if unreadable_code == "file_unreadable" or exc.code in ROOT_ERROR_CODES:
            raise
        raise ReadError(unreadable_code) from exc
    with os.fdopen(descriptor, "rb") as handle:
        if os.fstat(handle.fileno()).st_size > limit:
            raise ReadError("file_too_large")
        data = handle.read(limit + 1)
    if len(data) > limit:
        raise ReadError("file_too_large")
    return data


def bounded_file_digest(handle: Any, relative: str) -> tuple[str, int]:
    if os.fstat(handle.fileno()).st_size > READ_SOURCE_MAX_BYTES:
        raise ReadError("file_too_large")
    digest = hashlib.sha256()
    processed = 0
    while True:
        chunk = handle.read(min(1024 * 1024, READ_SOURCE_MAX_BYTES + 1 - processed))
        if not chunk:
            break
        processed += len(chunk)
        if processed > READ_SOURCE_MAX_BYTES:
            raise ReadError("file_too_large")
        digest.update(chunk)
    return digest.hexdigest(), processed


def yaml_error_line(exc: BaseException) -> int | None:
    mark = getattr(exc, "problem_mark", None)
    return mark.line + 1 if mark is not None else None


def read_graph_raw(root: Path) -> bytes:
    return read_project_bytes(
        root, GRAPH_RELATIVE, READ_SOURCE_MAX_BYTES, unreadable_code="graph_unreadable"
    )


def read_graph_digest(root: Path) -> str:
    return sha256_bytes(read_graph_raw(root))


def parse_read_graph(raw: bytes) -> dict[str, Any]:
    try:
        graph = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise ReadError("graph_invalid", line=yaml_error_line(exc)) from exc
    if not isinstance(graph, dict):
        raise ReadError("graph_invalid")
    return graph


def read_event_relative(graph: dict[str, Any]) -> str:
    state_control = graph.get("state_control")
    relative = state_control.get("event_log") if isinstance(state_control, dict) else None
    if not isinstance(relative, str):
        raise ReadError("graph_invalid")
    return relative


def parse_read_events(raw: bytes) -> list[dict[str, Any]]:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReadError("ledger_invalid") from exc
    events: list[dict[str, Any]] = []
    for line_number, raw_line in enumerate(text.splitlines(), start=1):
        if not raw_line.strip():
            continue
        try:
            value = json.loads(raw_line)
        except json.JSONDecodeError as exc:
            raise ReadError("ledger_invalid", line=line_number) from exc
        if not isinstance(value, dict):
            raise ReadError("ledger_invalid", line=line_number)
        events.append(value)
    return events


def read_hash_chain_error(events: list[dict[str, Any]]) -> ReadError | None:
    previous_hash = "0" * 64
    for index, event in enumerate(events, start=1):
        if event.get("prev_event_sha256") != previous_hash:
            return ReadError("ledger_chain_invalid", line=index, field="prev_event_sha256")
        claimed_hash = event.get("event_sha256")
        without_hash = dict(event)
        without_hash.pop("event_sha256", None)
        try:
            actual_hash = sha256_bytes(canonical_json(without_hash))
        except (TypeError, ValueError):
            return ReadError("ledger_chain_invalid", line=index, field="event_sha256")
        if claimed_hash != actual_hash:
            return ReadError("ledger_chain_invalid", line=index, field="event_sha256")
        previous_hash = claimed_hash
    return None


def read_snapshot(root: Path) -> tuple[dict[str, Any], str, list[dict[str, Any]], str]:
    """返回 (graph, graph_sha256, events, 账本相对路径)。Graph 版本与哈希同源。"""
    for attempt in range(READ_SNAPSHOT_ATTEMPTS):
        raw = read_graph_raw(root)
        graph = parse_read_graph(raw)
        graph_hash = sha256_bytes(raw)
        ledger = read_event_relative(graph)
        events = parse_read_events(
            read_project_bytes(
                root, ledger, READ_SOURCE_MAX_BYTES, unreadable_code="ledger_unreadable"
            )
        )
        if read_graph_digest(root) != graph_hash:
            if attempt + 1 < READ_SNAPSHOT_ATTEMPTS:
                continue
            raise ReadError("graph_changed_retry")
        chain_error = read_hash_chain_error(events)
        if chain_error is not None:
            raise chain_error
        _, transition_errors = replay_states(graph, events)
        if transition_errors:
            # 重放错误文本含来源值（事件 id、类型、状态），只作为异常链留给本机 stderr。
            raise ReadError("history_invalid") from ProjectCtlError(transition_errors[0])
        return graph, graph_hash, events, ledger
    raise AssertionError("unreachable")


def read_frontmatter(root: Path) -> dict[str, Any]:
    raw = read_project_bytes(
        root, README_RELATIVE, READ_RECORD_MAX_BYTES, unreadable_code="readme_unreadable"
    )
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ReadError("frontmatter_invalid") from exc
    match = re.match(r"\A---\s*\n(.*?)\n---\s*\n", text, re.DOTALL)
    if not match:
        raise ReadError("frontmatter_invalid")
    try:
        value = yaml.safe_load(match.group(1))
    except yaml.YAMLError as exc:
        raise ReadError("frontmatter_invalid", line=yaml_error_line(exc)) from exc
    if not isinstance(value, dict):
        raise ReadError("frontmatter_invalid")
    return value


def read_envelope(
    root: Path, graph: dict[str, Any], graph_hash: str, events: list[dict[str, Any]]
) -> dict[str, Any]:
    return {
        "graph": {"revision": int_field(graph.get("graph_revision")), "sha256": graph_hash},
        "event_cursor": event_id_field(events[-1].get("event_id")) if events else None,
        # GUI 打开原文用：项目内相对路径拼在这个本机根目录下，由 GUI 自己读。
        "project_root": str(root),
        "content_policy": "metadata-only",
    }


def read_budget(usage: dict[str, int | float], limits: Any, keys: tuple[str, ...]) -> dict[str, Any]:
    # usage 来自 accumulated_usage，键集合固定为 event_usage() 的六个键。
    return {
        "used": {
            **usage,
            "tokens": usage["input_tokens"] + usage["output_tokens"],
            "elapsed_minutes": usage["elapsed_seconds"] / 60,
        },
        "limits": budget_limits_projection(limits, keys),
    }


def command_read_project(_args: argparse.Namespace, root: Path) -> dict[str, Any]:
    graph, graph_hash, events, _ = read_snapshot(root)
    frontmatter = read_frontmatter(root)
    states, _ = replay_states(graph, events)
    policies = graph.get("policies")
    project_budget = policies.get("project_budget") if isinstance(policies, dict) else None
    counts = Counter(states.values())
    short_name = frontmatter.get("name_zh")
    return {
        **read_envelope(root, graph, graph_hash, events),
        "project": {
            "id": pattern_field(PROJECT_ID_RE)(graph.get("project_id")),
            "short_name": pattern_field(SHORT_NAME_RE)(short_name),
            "lifecycle": enum_field(LIFECYCLE_STAGES)(frontmatter.get("stage")),
            "health": project_health(states),
            "node_counts": {state: counts.get(state, 0) for state in NODE_STATES},
            "budget": read_budget(accumulated_usage(events), project_budget, PROJECT_BUDGET_KEYS),
        },
    }


def file_metadata(root: Path, relative: Any, cache: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """一个项目内文件的元数据：只有路径、可读性、大小、sha256、mtime，没有正文。"""
    if not isinstance(relative, str):
        return {"path": None, "readable": False, "error_code": "path_outside_project"}
    if relative not in cache:
        metadata: dict[str, Any] = {
            "path": path_field(relative),
            "readable": False,
            "sha256": None,
            "size_bytes": None,
            "mtime_ns": None,
        }
        try:
            with os.fdopen(open_project_file(root, relative), "rb") as handle:
                mtime_ns = os.fstat(handle.fileno()).st_mtime_ns
                digest, size = bounded_file_digest(handle, relative)
            metadata.update(readable=True, sha256=digest, size_bytes=size, mtime_ns=mtime_ns)
        except ReadError as exc:
            metadata["error_code"] = exc.code
        except OSError:
            metadata["error_code"] = "file_unreadable"
        cache[relative] = metadata
    return dict(cache[relative])


def evidence_entry(
    root: Path,
    relative: Any,
    event: dict[str, Any],
    cache: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    return {
        **file_metadata(root, relative, cache),
        "event_id": event_id_field(event.get("event_id")),
        "event_type": event_type_field(event.get("event_type")),
        "attempt": int_field(event.get("attempt")),
    }


def node_field_prefix(node: dict[str, Any]) -> str:
    return f"nodes[{node_id_field(node.get('id')) or '?'}]"


def contract_digests(node: dict[str, Any]) -> dict[str, Any]:
    prefix = node_field_prefix(node)
    verification = node.get("verification")
    criteria = verification.get("acceptance_criteria") if isinstance(verification, dict) else None
    return {
        "objective_digest": text_digest(node.get("objective"), GRAPH_RELATIVE, f"{prefix}.objective"),
        "acceptance_criteria_digests": (
            [
                text_digest(
                    item, GRAPH_RELATIVE, f"{prefix}.verification.acceptance_criteria[{index}]"
                )
                for index, item in enumerate(criteria[:READ_LIST_ITEMS])
            ]
            if isinstance(criteria, list)
            else None
        ),
    }


def attempt_contract(
    node: dict[str, Any], event: dict[str, Any], *, amended: bool = False
) -> dict[str, Any]:
    metadata = event_metadata(event)
    spec_hash = (
        metadata.get("to_node_spec_sha256") if amended else metadata.get("node_spec_sha256")
    )
    text_available = spec_hash == node_spec_sha256(node)
    unavailable = {"objective_digest": None, "acceptance_criteria_digests": None}
    return {
        "graph_revision": int_field(event.get("graph_revision")),
        "graph_sha256": sha256_field(event.get("graph_sha256")),
        "node_spec_sha256": sha256_field(spec_hash),
        "text_available": text_available,
        **(contract_digests(node) if text_available else unavailable),
        **({} if text_available else {"unavailable_reason": "historical contract text is unavailable"}),
    }


def review_record_summary(root: Path, relative: Any, expected_hash: Any) -> dict[str, Any]:
    """评审记录 review.json 的结构化结论：decision 与 blockers 摘要，不含任何原文。

    只有内嵌哈希、账本 review_sha256 与实际内容三者一致才返回，否则 verified=false。
    """
    summary: dict[str, Any] = {
        "path": path_field(relative),
        "verified": False,
        "decision": None,
        "blocker_digests": None,
    }
    try:
        raw = read_project_bytes(root, relative, READ_RECORD_MAX_BYTES)
        value = json.loads(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise ReadError("record_invalid")
        without_hash = dict(value)
        embedded_hash = without_hash.pop("review_sha256", None)
        actual_hash = sha256_bytes(canonical_json(without_hash))
        if embedded_hash != actual_hash or expected_hash != actual_hash:
            raise ReadError("record_invalid")
    except ReadError as exc:
        summary["error_code"] = exc.code
        return summary
    except (OSError, UnicodeDecodeError, ValueError, TypeError):
        summary["error_code"] = "record_invalid"
        return summary
    blockers = value.get("blockers")
    summary.update(
        verified=True,
        decision=enum_field({"accept", "rework"})(value.get("decision")),
        blocker_digests=(
            [
                text_digest(item, relative, f"blockers[{index}]")
                for index, item in enumerate(blockers[:READ_LIST_ITEMS])
            ]
            if isinstance(blockers, list)
            else None
        ),
    )
    return summary


def review_summary(root: Path, event: dict[str, Any], ledger: str) -> dict[str, Any]:
    metadata = event_metadata(event)
    review_path = metadata.get("review_path")
    return {
        "event_id": event_id_field(event.get("event_id")),
        "occurred_at": timestamp_field(event.get("occurred_at")),
        "decision": "accept" if event.get("event_type") == "node_accepted" else "rework",
        "reviewer": mapping_field(event.get("actor"), ACTOR_FIELDS),
        "reason_digest": text_digest(event.get("reason"), ledger, "reason"),
        "report_path": path_field(
            next(
                (path for path in event_evidence_refs(event) if path != review_path),
                review_path,
            )
        ),
        "review_path": path_field(review_path),
        "review_sha256": sha256_field(metadata.get("review_sha256")),
        "record": review_record_summary(root, review_path, metadata.get("review_sha256")),
    }


def status_entry(event: dict[str, Any], ledger: str) -> dict[str, Any]:
    entry = {
        "event_id": event_id_field(event.get("event_id")),
        "occurred_at": timestamp_field(event.get("occurred_at")),
        "event_type": event_type_field(event.get("event_type")),
        "attempt": int_field(event.get("attempt")),
        "from_status": state_field(event.get("from_status")),
        "to_status": state_field(event.get("to_status")),
        "reason_digest": text_digest(event.get("reason"), ledger, "reason"),
        "actor": mapping_field(event.get("actor"), ACTOR_FIELDS),
    }
    metadata = event_metadata(event)
    if "required_action" in metadata:
        entry["required_action_digest"] = text_digest(
            metadata["required_action"], ledger, "metadata.required_action"
        )
    return entry


def command_read_node(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    graph, graph_hash, events, ledger = read_snapshot(root)
    node = nodes_by_id(graph).get(args.node_id)
    if node is None:
        raise ReadError("node_not_found")
    states, _ = replay_states(graph, events)
    node_events = [event for event in events if event.get("node_id") == args.node_id]
    attempts: dict[int, dict[str, Any]] = {}
    file_cache: dict[str, dict[str, Any]] = {}
    for event in node_events:
        attempt_number = event.get("attempt")
        if not isinstance(attempt_number, int) or isinstance(attempt_number, bool):
            continue
        attempt = attempts.setdefault(
            attempt_number,
            {
                "attempt": attempt_number,
                "executor": None,
                "contract": None,
                "loop_log_before": None,
                "submissions": [],
                "reviews": [],
                "evidence": [],
            },
        )
        event_type = event.get("event_type")
        metadata = event_metadata(event)
        if event_type == "node_started":
            attempt["executor"] = mapping_field(event.get("actor"), ACTOR_FIELDS)
            attempt["contract"] = attempt_contract(node, event)
            attempt["loop_log_before"] = mapping_field(
                metadata.get("loop_log_before"), FILE_STATE_FIELDS
            )
        if event_type == "node_contract_amended":
            attempt["contract"] = attempt_contract(node, event, amended=True)
        if event_type == "node_submitted":
            attempt["submissions"].append(
                {
                    "event_id": event_id_field(event.get("event_id")),
                    "occurred_at": timestamp_field(event.get("occurred_at")),
                    "summary_digest": text_digest(event.get("reason"), ledger, "reason"),
                    "manifest_path": path_field(metadata.get("manifest_path")),
                    "manifest_sha256": sha256_field(metadata.get("manifest_sha256")),
                }
            )
        if event_type in {"node_accepted", "node_rework"}:
            attempt["reviews"].append(review_summary(root, event, ledger))
        for relative in event_evidence_refs(event):
            attempt["evidence"].append(evidence_entry(root, relative, event, file_cache))
    for attempt_number, attempt in attempts.items():
        attempt_events = [event for event in node_events if event.get("attempt") == attempt_number]
        attempt["budget"] = read_budget(
            accumulated_usage(attempt_events), node.get("budget"), NODE_BUDGET_KEYS
        )
    node_id = node["id"]
    return {
        **read_envelope(root, graph, graph_hash, events),
        "node": {
            "id": node_id_field(node_id),
            "title_digest": text_digest(
                node.get("title"), GRAPH_RELATIVE, f"{node_field_prefix(node)}.title"
            ),
            "short_name": pattern_field(SHORT_NAME_RE)(node.get("name")),
            "status": states[node_id],
            "contract": {
                **contract_digests(node),
                "depends_on": list_field(node.get("depends_on", []), node_id_field),
                "read_scope": list_field(node.get("read_scope", []), path_field),
                "write_scope": list_field(node.get("write_scope", []), path_field),
                "deliverables": list_field(node.get("deliverables", []), path_field),
                "spec_sha256": node_spec_sha256(node),
            },
            "status_history": [status_entry(event, ledger) for event in node_events],
            "attempts": [attempts[key] for key in sorted(attempts)],
            "evidence": [
                evidence_entry(root, relative, event, file_cache)
                for event in node_events
                for relative in event_evidence_refs(event)
            ],
            "loop_log": file_metadata(root, f"4.eval/loops/{node_id}.md", file_cache),
            "budget": read_budget(
                accumulated_usage(events, node_id), node.get("budget"), NODE_BUDGET_KEYS
            ),
        },
    }


def directory_graph_nodes(graph: dict[str, Any]) -> list[dict[str, Any]]:
    """节点目录按 Graph 顺序逐个列出节点；节点表不是映射列表、缺 id 或 id 重复都算 Graph 无效，
    保证返回条数与 Graph 节点数一一对应，不静默合并或丢弃。"""
    nodes = graph.get("nodes")
    if not isinstance(nodes, list):
        raise ReadError("graph_invalid")
    seen: set[str] = set()
    for node in nodes:
        node_id = node.get("id") if isinstance(node, dict) else None
        if not isinstance(node_id, str) or node_id in seen:
            raise ReadError("graph_invalid")
        seen.add(node_id)
    return nodes


def command_read_node_directory(_args: argparse.Namespace, root: Path) -> dict[str, Any]:
    """完整节点目录：Graph 里每个节点一条（含从未有事件的节点），按 Graph 顺序。

    每条只有编号、格式校验过的简称（Graph 的 name 字段，规则与项目简称相同，不合规为 null）、
    标题摘要、当前状态、attempt 数、最近一次开工的执行者与最近一条事件的定位；不含任何原文。
    """
    graph, graph_hash, events, _ = read_snapshot(root)
    nodes = directory_graph_nodes(graph)
    states, _ = replay_states(graph, events)
    all_ids = [node["id"] for node in nodes]
    attempt_counts: Counter[str] = Counter()
    latest_starts: dict[str, dict[str, Any]] = {}
    latest_events: dict[str, dict[str, Any]] = {}
    for event in events:
        node_id = event.get("node_id")
        if not isinstance(node_id, str):
            continue
        latest_events[node_id] = event
        if event.get("event_type") == "node_started":
            attempt_counts[node_id] += 1
            latest_starts[node_id] = event
    entries = []
    for node in nodes:
        node_id = node["id"]
        start = latest_starts.get(node_id)
        last = latest_events.get(node_id)
        entries.append(
            {
                "id": node_id_field(node_id),
                # 编号是 id 的唯一前缀段（n081_read_node_directory → n081）；id 不合格时同为 null。
                "code": (
                    node_id_field(node_code(node_id, all_ids)) if node_id_field(node_id) else None
                ),
                "short_name": pattern_field(SHORT_NAME_RE)(node.get("name")),
                "title_digest": text_digest(
                    node.get("title"), GRAPH_RELATIVE, f"{node_field_prefix(node)}.title"
                ),
                "status": states[node_id],
                "attempt_count": attempt_counts[node_id],
                "latest_attempt": int_field(start.get("attempt")) if start else None,
                "latest_executor": mapping_field(start.get("actor"), ACTOR_FIELDS) if start else None,
                "last_event": (
                    {
                        "event_id": event_id_field(last.get("event_id")),
                        "event_type": event_type_field(last.get("event_type")),
                        "occurred_at": timestamp_field(last.get("occurred_at")),
                    }
                    if last
                    else None
                ),
            }
        )
    return {
        **read_envelope(root, graph, graph_hash, events),
        "node_count": len(entries),
        "nodes": entries,
    }


def event_index(events: list[dict[str, Any]], cursor: str) -> int:
    for index, event in enumerate(events):
        if event.get("event_id") == cursor:
            return index
    raise ReadError("cursor_not_found")


def command_read_events(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    if args.cursor and args.before:
        raise ReadError("argument_invalid")
    if not 1 <= args.limit <= 500:
        raise ReadError("argument_invalid")
    graph, graph_hash, events, ledger = read_snapshot(root)
    if args.cursor:
        start = event_index(events, args.cursor) + 1
        page = events[start : start + args.limit]
        has_more = start + len(page) < len(events)
        direction = "incremental"
    else:
        end = event_index(events, args.before) if args.before else len(events)
        start = max(0, end - args.limit)
        page = events[start:end]
        has_more = start > 0
        direction = "tail"
    next_cursor = page[-1].get("event_id") if page else args.cursor
    return {
        **read_envelope(root, graph, graph_hash, events),
        "projection": EVENT_PROJECTION_NOTE,
        "ledger_path": path_field(ledger),
        "events": [project_event(event, ledger) for event in page],
        "page": {
            "direction": direction,
            "cursor": event_id_field(next_cursor),
            "next_cursor": event_id_field(next_cursor),
            "before_cursor": event_id_field(page[0].get("event_id") if page else args.before),
            "has_more": has_more,
        },
    }


def normalized_reference(value: Any) -> str | None:
    if not isinstance(value, str) or not value:
        return None
    return Path(value).as_posix()


def file_references(events: list[dict[str, Any]], relative: str) -> list[dict[str, Any]]:
    """账本里哪些事件引用了这个文件、以什么身份（证据、manifest、评审记录、loop 日志、快照）。"""
    target = normalized_reference(relative)
    references: list[dict[str, Any]] = []
    for event in events:
        metadata = event_metadata(event)
        candidates: list[tuple[str, Any]] = [
            ("evidence", path) for path in event_evidence_refs(event)
        ]
        candidates.append(("manifest", metadata.get("manifest_path")))
        candidates.append(("review_record", metadata.get("review_path")))
        loop_before = metadata.get("loop_log_before")
        if isinstance(loop_before, dict):
            candidates.append(("loop_log", loop_before.get("path")))
        snapshots = metadata.get("evidence_snapshots")
        for snapshot in snapshots[:READ_LIST_ITEMS] if isinstance(snapshots, list) else []:
            if isinstance(snapshot, dict):
                candidates.append(("snapshot_source", snapshot.get("source_path")))
                candidates.append(("snapshot", snapshot.get("snapshot_path")))
        for role in sorted({role for role, path in candidates if normalized_reference(path) == target}):
            references.append(
                {
                    "event_id": event_id_field(event.get("event_id")),
                    "event_type": event_type_field(event.get("event_type")),
                    "node_id": node_id_field(event.get("node_id")),
                    "attempt": int_field(event.get("attempt")),
                    "role": role,
                }
            )
    return references


def command_read_file(args: argparse.Namespace, root: Path) -> dict[str, Any]:
    """项目内单个文件的元数据。正文不经此接口返回，GUI 按 project_root/path 自己打开。"""
    graph, graph_hash, events, _ = read_snapshot(root)
    with os.fdopen(open_project_file(root, args.path), "rb") as handle:
        mtime_ns = os.fstat(handle.fileno()).st_mtime_ns
        digest, size = bounded_file_digest(handle, args.path)
    references = file_references(events, args.path)
    return {
        **read_envelope(root, graph, graph_hash, events),
        "file": {
            "path": path_field(args.path),
            "sha256": digest,
            "size_bytes": size,
            "mtime_ns": mtime_ns,
            "references": references[:READ_FILE_REFERENCES],
            "references_truncated": len(references) > READ_FILE_REFERENCES,
        },
    }


READ_HANDLERS = frozenset(
    {
        command_read_project,
        command_read_node,
        command_read_node_directory,
        command_read_events,
        command_read_file,
    }
)


GLOBAL_VALUE_OPTIONS = ("--project", "--format")


def invoked_command(argv: list[str], *, service_read: bool = False) -> str | None:
    """First positional token of argv, i.e. the subcommand name, if any."""
    value_options = GLOBAL_VALUE_OPTIONS + (("--bound-root-fd",) if service_read else ())
    index = 0
    while index < len(argv):
        token = argv[index]
        if token == "--":
            return argv[index + 1] if index + 1 < len(argv) else None
        if token.startswith("-"):
            # argparse accepts unambiguous prefixes such as --proj X.
            if (
                token.startswith("--")
                and "=" not in token
                and len(token) > 2
                and any(option.startswith(token) for option in value_options)
            ):
                index += 1
            index += 1
            continue
        return token
    return None


class ProjectArgumentParser(argparse.ArgumentParser):
    def _get_option_tuples(self, option_string: str) -> list:
        return [item for item in super()._get_option_tuples(option_string)
                if item[1] not in getattr(self, "exact_only_options", ())]


def build_parser(argv: list[str] | None = None, *, service_read: bool = False) -> argparse.ArgumentParser:
    parser = ProjectArgumentParser(
        description="Validate and operate a local Graph Engineering project."
    )
    parser.add_argument(
        "--project",
        help="Project root or a path inside it; defaults to current directory",
    )
    if service_read:
        parser.add_argument("--bound-root-fd", type=int, help=argparse.SUPPRESS)
    parser.add_argument("--format", choices=("text", "json"), default="text")
    subparsers = parser.add_subparsers(dest="command", required=True)

    init_parser = subparsers.add_parser(
        "init", help="Idempotently initialize the event ledger and status projection"
    )
    init_parser.add_argument("--project-id", help="Optional consistency check")
    init_parser.add_argument("--title", help="Optional initialization reason/title")
    init_parser.add_argument("--actor", default="planner")
    init_parser.add_argument("--model", default="gpt-5.6-sol")
    init_parser.set_defaults(handler=command_init)

    validate_parser = subparsers.add_parser("validate", help="Validate graph and evidence")
    validate_parser.add_argument(
        "--static-only", action="store_true", help="Skip event/evidence validation"
    )
    validate_parser.set_defaults(handler=command_validate)

    verify_parser = subparsers.add_parser(
        "verify-chain",
        help="Verify the hash chain and flag a ledger that lags file changes",
    )
    verify_parser.add_argument(
        "--stale-days",
        type=nonnegative_int,
        default=STALE_DEFAULT_DAYS,
        help=f"Warn when files are newer than the last event by more than N days (default {STALE_DEFAULT_DAYS})",
    )
    verify_parser.set_defaults(handler=command_verify_chain)

    status_parser = subparsers.add_parser(
        "status", aliases=["render"], help="Regenerate PROJECT-STATUS.md"
    )
    status_parser.set_defaults(handler=command_status)

    next_parser = subparsers.add_parser("next", help="List dependency-ready nodes")
    next_parser.set_defaults(handler=command_next)

    brief_parser = subparsers.add_parser("brief", help="Render one bounded node contract")
    brief_parser.add_argument("node_id")
    brief_parser.set_defaults(handler=command_brief)

    read_project_parser = subparsers.add_parser(
        "read-project", help="Read the project summary without writing any file"
    )
    read_project_parser.set_defaults(handler=command_read_project)

    read_node_parser = subparsers.add_parser(
        "read-node", help="Read node history, attempts, reviews, evidence and budget"
    )
    read_node_parser.add_argument("node_id")
    read_node_parser.set_defaults(handler=command_read_node)

    read_node_directory_parser = subparsers.add_parser(
        "read-node-directory",
        help="Read every graph node with code, validated short name, status, attempt count "
        "and latest executor",
    )
    read_node_directory_parser.set_defaults(handler=command_read_node_directory)

    read_events_parser = subparsers.add_parser(
        "read-events", help="Read an event tail page or an increment after a cursor"
    )
    read_events_parser.add_argument("--cursor", help="Return events strictly after this event id")
    read_events_parser.add_argument("--before", help="Return a tail page before this event id")
    read_events_parser.add_argument("--limit", type=nonnegative_int, default=50)
    read_events_parser.set_defaults(handler=command_read_events)

    read_file_parser = subparsers.add_parser(
        "read-file",
        help="Read metadata (size, sha256, mtime, ledger references) of a project file; "
        "never returns file content",
    )
    read_file_parser.add_argument("path")
    read_file_parser.set_defaults(handler=command_read_file)

    start_parser = subparsers.add_parser("start", help="Start one ready or rework node")
    start_parser.add_argument("node_id")
    start_parser.add_argument("--actor", required=True)
    start_parser.add_argument("--role")
    start_parser.add_argument("--route-class", choices=ROUTE_CLASSES)
    start_parser.add_argument("--model")
    start_parser.add_argument("--reason", default="")
    # The new integration flags cannot introduce ambiguity for old abbreviations.
    start_parser.exact_only_options = {"--expected-status", "--expected-attempt"}
    start_parser.add_argument("--expected-status", choices=NODE_STATES, help=argparse.SUPPRESS)
    start_parser.add_argument("--expected-attempt", type=nonnegative_int, help=argparse.SUPPRESS)
    start_parser.set_defaults(handler=command_start)

    submit_parser = subparsers.add_parser(
        "submit", help="Run deterministic checks and submit an evidence manifest"
    )
    submit_parser.add_argument("node_id")
    submit_parser.add_argument("--actor", required=True)
    submit_parser.add_argument("--summary", required=True)
    # Keep legacy submit --help/usage byte-identical; these integration options
    # are documented in the controller README.
    submit_parser.add_argument("--expected-attempt", type=nonnegative_int, help=argparse.SUPPRESS)
    submit_parser.add_argument("--expected-start-event-id", help=argparse.SUPPRESS)
    submit_parser.add_argument("--input-tokens", type=nonnegative_int, default=0)
    submit_parser.add_argument("--output-tokens", type=nonnegative_int, default=0)
    submit_parser.add_argument(
        "--additional-worker-rounds",
        type=nonnegative_int,
        default=0,
        help="Loop rounds completed after the initial start dispatch",
    )
    submit_parser.add_argument(
        "--additional-frontier-calls",
        type=nonnegative_int,
        default=0,
        help="Frontier-model calls made after the initial routed start dispatch",
    )
    submit_parser.add_argument("--cost-cny", type=nonnegative_float, default=0.0)
    submit_parser.add_argument("--elapsed-seconds", type=nonnegative_float, default=0.0)
    submit_parser.add_argument("--unresolved", action="append", default=[])
    # 不进 --help/usage：不带 --unresolved 时 submit 的帮助输出保持原样；
    # 需要它的人会从拒绝提示里看到这个参数名。
    submit_parser.add_argument(
        "--confirm-unresolved", action="store_true", help=argparse.SUPPRESS
    )
    submit_parser.set_defaults(handler=command_submit)

    review_parser = subparsers.add_parser(
        "review", help="Independently accept or request rework for a submitted node"
    )
    review_parser.add_argument("node_id")
    review_parser.add_argument("--decision", choices=("accept", "rework"), required=True)
    review_parser.add_argument("--reviewer", required=True)
    review_parser.add_argument("--role", default="reviewer")
    review_parser.add_argument("--route-class", choices=ROUTE_CLASSES, required=True)
    review_parser.add_argument("--model")
    review_parser.add_argument("--report", required=True)
    review_parser.add_argument("--reason", required=True)
    review_parser.add_argument("--blocker", action="append", default=[])
    review_parser.add_argument("--input-tokens", type=nonnegative_int, default=0)
    review_parser.add_argument("--output-tokens", type=nonnegative_int, default=0)
    review_parser.add_argument("--cost-cny", type=nonnegative_float, default=0.0)
    review_parser.add_argument("--elapsed-seconds", type=nonnegative_float, default=0.0)
    review_parser.set_defaults(handler=command_review)

    block_parser = subparsers.add_parser("block", help="Block a node with a concrete reason")
    block_parser.add_argument("node_id")
    block_parser.add_argument("--actor", required=True)
    block_parser.add_argument("--role", default="executor")
    block_parser.add_argument("--reason", required=True)
    block_parser.add_argument("--required-action", required=True)
    block_parser.add_argument("--evidence", action="append", default=[])
    block_parser.set_defaults(handler=command_block)

    resume_parser = subparsers.add_parser(
        "resume", help="Return a resolved blocked node to ready"
    )
    resume_parser.add_argument("node_id")
    resume_parser.add_argument("--actor", required=True)
    resume_parser.add_argument("--role", default="planner")
    resume_parser.add_argument("--reason", required=True)
    resume_parser.set_defaults(handler=command_resume)

    fail_parser = subparsers.add_parser(
        "fail", help="Move a running or submitted node to failed"
    )
    fail_parser.add_argument("node_id")
    fail_parser.add_argument("--actor", required=True)
    fail_parser.add_argument("--role", default="executor")
    fail_parser.add_argument("--reason", required=True)
    fail_parser.add_argument("--evidence", action="append", default=[])
    fail_parser.set_defaults(handler=command_fail)

    # The opt-in `amend` command is registered only when it is the command
    # being invoked, so --help, usage and "invalid choice" output stay
    # identical to the controller without it for every other invocation.
    if invoked_command(sys.argv[1:] if argv is None else argv, service_read=service_read) != "amend":
        return parser
    amend_parser = subparsers.add_parser(
        "amend",
        help=(
            "Bind a running attempt to an owner-approved amended node contract "
            "(requires policies.contract_amendment: in_place)"
        ),
    )
    amend_parser.add_argument("node_id")
    amend_parser.add_argument("--actor", required=True)
    amend_parser.add_argument("--role", default="planner")
    amend_parser.add_argument("--route-class", choices=ROUTE_CLASSES)
    amend_parser.add_argument("--model")
    amend_parser.add_argument(
        "--owner-quote",
        required=True,
        help="The owner's exact words approving the amendment",
    )
    amend_parser.add_argument("--reason", required=True)
    amend_parser.set_defaults(handler=command_amend)
    return parser


def read_invocation_format(argv: list[str]) -> str:
    """参数解析失败时 args 不可用，只从原始参数里认出 --format json。"""
    for index, token in enumerate(argv):
        if token == "--":
            break
        if token == "--format=json" or (
            token == "--format" and index + 1 < len(argv) and argv[index + 1] == "json"
        ):
            return "json"
    return "text"


def emit_read_error(error: ReadError, output_format: str) -> None:
    if output_format == "json":
        print(json.dumps({"ok": False, "error": str(error)}, ensure_ascii=False, indent=2))
    else:
        print(f"ERROR: {error}", file=sys.stderr)


def parse_read_arguments(parser: argparse.ArgumentParser, argv: list[str]) -> argparse.Namespace:
    """读取命令的参数解析：argparse 的报错会回显参数原文，这里截下，换成固定错误码。
    --help 照常输出到 stdout。原报错在任何运行模式下都丢弃。"""
    captured = io.StringIO()
    try:
        with contextlib.redirect_stderr(captured):
            return parser.parse_args(argv)
    except SystemExit as exc:
        if exc.code in (0, None):
            raise
        emit_read_error(ReadError("argument_invalid"), read_invocation_format(argv))
        raise SystemExit(2) from None


def main() -> int:
    argv = sys.argv[1:]
    # Private service entry; the ordinary CLI never accepts a root descriptor.
    service_read = bool(argv and argv[0] == "__graph_read_service")
    if service_read:
        argv = argv[1:]
    parser = build_parser(argv, service_read=service_read)
    # 读取命令（read-*，含拼错的 read-xxx）：参数错误、任何异常都换成固定错误码，
    # stdout 与 stderr 都不出现原始异常或来源值。其余命令的输出与原来逐字一致。
    read_invocation = (invoked_command(argv, service_read=service_read) or "").startswith("read-")
    if read_invocation:
        warnings.simplefilter("ignore")
        args = parse_read_arguments(parser, argv)
    else:
        args = parser.parse_args(argv)
    read_command = getattr(args, "handler", None) in READ_HANDLERS
    try:
        try:
            if service_read:
                if not read_command or args.bound_root_fd is None or not args.project:
                    raise ReadError("argument_invalid")
                root = Path(args.project)
                if not root.is_absolute() or ".." in root.parts or "\x00" in args.project:
                    raise ReadError("project_root_unsafe")
            else:
                root = resolve_project_root(args.project)
            if read_command:
                with read_root_session(root, args.bound_root_fd if service_read else None):
                    result = args.handler(args, root)
            else:
                result = args.handler(args, root)
        except Exception as exc:
            if read_command:
                raise read_failure(exc) from None
            raise
    except (ProjectCtlError, OSError, ValueError, json.JSONDecodeError) as exc:
        if args.format == "json":
            print(
                json.dumps(
                    {"ok": False, "error": str(exc)},
                    ensure_ascii=False,
                    indent=2,
                    allow_nan=False,
                )
            )
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1
    output_value({"ok": True, "result": result}, args.format)
    # 校验类命令要能被脚本判读：有问题就返回非零，别让周检默默通过。
    if isinstance(result, dict) and result.get("audit_failed"):
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
