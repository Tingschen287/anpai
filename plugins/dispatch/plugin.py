"""NDJSON JSON-RPC entry point for the read-only dispatch policy plugin.

Wire surface (host -> plugin only; plugin never emits reverse requests):
  initialize      -> {"protocol_version": 1, "capabilities": ["dispatch_policy"]}
  dispatch.advise -> DispatchAdviseResult
  shutdown        -> {"accepted": true}, then exit 0

Runs with the host's minimal environment (PATH=os.defpath, no HOME/tokens) and on
the system python3; uses Python standard library only and writes no files.
"""
from __future__ import annotations

import json
import math
from pathlib import Path
import re
import sys

# Never create __pycache__ even if invoked without -B; keep the plugin read-only.
sys.dont_write_bytecode = True
sys.path.insert(0, str(Path(__file__).resolve().parent))

from policy_adapter import PolicyAdapter, PolicyError  # noqa: E402

MAX_LINE = 1024 * 1024
AT_UTC_RE = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]+)?Z$")

ADVISE_REQUIRED = {
    "request_id", "role", "project_key", "at_utc", "mode",
    "candidates", "attempted", "review_author", "pinned_executor", "host_metrics",
}
ADVISE_ALLOWED = ADVISE_REQUIRED | {"rework_rounds"}
CANDIDATE_KEYS = {"bot_id", "cli", "model", "effort", "role_type"}
METRIC_KEYS = {
    "cpu_pct", "mem_pct", "samples", "age_s", "net_ok", "slots_used", "slots_max",
}


def _str_between(value, lo: int, hi: int) -> bool:
    return isinstance(value, str) and lo <= len(value) <= hi


def _num_between(value, lo: float, hi: float) -> bool:
    return type(value) in (int, float) and math.isfinite(value) and lo <= value <= hi


def _nonneg_int(value) -> bool:
    return type(value) is int and value >= 0


def _valid_metric(value) -> bool:
    if not isinstance(value, dict) or set(value) != METRIC_KEYS:
        return False
    return (
        _num_between(value["cpu_pct"], 0, 100)
        and _num_between(value["mem_pct"], 0, 100)
        and _nonneg_int(value["samples"])
        and _num_between(value["age_s"], 0, float("inf"))
        and type(value["net_ok"]) is bool
        and _nonneg_int(value["slots_used"])
        and _nonneg_int(value["slots_max"])
    )


def valid_advise_params(params) -> bool:
    """Strict DispatchAdviseInput shape check (additionalProperties: false).

    Rejects task text, session IDs, credentials, local-path extras, and any field
    outside the U2 read-only contract.
    """
    if not isinstance(params, dict):
        return False
    keys = set(params)
    if not ADVISE_REQUIRED <= keys or not keys <= ADVISE_ALLOWED:
        return False
    if not _str_between(params["request_id"], 1, 128):
        return False
    if not _str_between(params["role"], 1, 64):
        return False
    if params["project_key"] is not None and not _str_between(params["project_key"], 0, 128):
        return False
    if not isinstance(params["at_utc"], str) or not AT_UTC_RE.match(params["at_utc"]):
        return False
    if params["mode"] not in ("normal", "review", "rework", "fallback"):
        return False

    candidates = params["candidates"]
    if not isinstance(candidates, list) or len(candidates) > 128:
        return False
    for item in candidates:
        if not isinstance(item, dict) or set(item) != CANDIDATE_KEYS:
            return False
        if not all(_str_between(item[k], 1, 128) for k in CANDIDATE_KEYS):
            return False

    attempted = params["attempted"]
    if not isinstance(attempted, list) or len(attempted) > 128:
        return False
    if any(not isinstance(x, str) for x in attempted):
        return False

    author = params["review_author"]
    if author is not None:
        if not isinstance(author, dict) or set(author) != {"role", "model", "vendor"}:
            return False
        if not (_str_between(author["role"], 1, 64) and _str_between(author["model"], 1, 128)
                and _str_between(author["vendor"], 1, 128)):
            return False

    pinned = params["pinned_executor"]
    if pinned is not None:
        if not isinstance(pinned, dict) or set(pinned) != {"bot_id", "host"}:
            return False
        if not _str_between(pinned["bot_id"], 1, 128) or pinned["host"] not in ("mac", "laptop", None):
            return False

    metrics = params["host_metrics"]
    if metrics is not None:
        if not isinstance(metrics, dict) or set(metrics) != {"metrics_available", "mac", "laptop"}:
            return False
        if type(metrics["metrics_available"]) is not bool:
            return False
        if metrics["mac"] is not None and not _valid_metric(metrics["mac"]):
            return False
        if metrics["laptop"] is not None and not _valid_metric(metrics["laptop"]):
            return False

    if "rework_rounds" in params:
        rounds = params["rework_rounds"]
        if type(rounds) is not int or not 0 <= rounds <= 1000:
            return False
    return True


def send(packet) -> None:
    raw = json.dumps(packet, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode("utf-8")
    if len(raw) > MAX_LINE:
        raise ValueError("outbound packet exceeds line limit")
    sys.stdout.buffer.write(raw + b"\n")
    sys.stdout.buffer.flush()


def send_error(request_id, code: int, message: str) -> None:
    rid = request_id if type(request_id) is int and request_id >= 1 else None
    send({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})


def main() -> int:
    initialized = False
    stopped = False
    adapter: PolicyAdapter | None = None
    used_ids: set[int] = set()

    while not stopped:
        try:
            line = sys.stdin.buffer.readline(MAX_LINE + 2)
        except OSError:
            return 1
        if not line:
            return 0
        if not line.endswith(b"\n") or len(line) - 1 > MAX_LINE:
            # Contract: oversize/unterminated lines disconnect without responding.
            return 1
        try:
            packet = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            send_error(None, -32700, "parse error")
            continue

        if not isinstance(packet, dict) or packet.get("jsonrpc") != "2.0" \
                or type(packet.get("id")) is not int or packet.get("id") < 1 \
                or not isinstance(packet.get("method"), str) or not isinstance(packet.get("params"), dict):
            rid = packet.get("id") if isinstance(packet, dict) else None
            send_error(rid, -32600, "invalid JSON-RPC request")
            continue

        request_id = packet["id"]
        method = packet["method"]
        params = packet["params"]
        if request_id in used_ids:
            send_error(request_id, -32600, "duplicate request id")
            continue
        used_ids.add(request_id)

        if not initialized and method != "initialize":
            send_error(request_id, -32001, "not initialized")
            continue

        if method == "initialize":
            if initialized:
                send_error(request_id, -32001, "already initialized")
                continue
            version = params.get("protocol_version")
            plugin_id = params.get("plugin_id", "dispatch")
            if type(version) is not int or version != 1 or not isinstance(plugin_id, str) or not plugin_id:
                send_error(request_id, -32602, "invalid initialize params")
                continue
            try:
                adapter = PolicyAdapter.from_env()
            except PolicyError:
                send_error(request_id, -32603, "policy adapter configuration invalid")
                return 1
            initialized = True
            send({"jsonrpc": "2.0", "id": request_id,
                  "result": {"protocol_version": 1, "capabilities": ["dispatch_policy"]}})
            continue

        if method == "shutdown":
            send({"jsonrpc": "2.0", "id": request_id, "result": {"accepted": True}})
            stopped = True
            continue

        if method == "dispatch.advise":
            if adapter is None or not valid_advise_params(params):
                send_error(request_id, -32602, "invalid dispatch.advise params")
                continue
            try:
                result = adapter.advise(params)
            except PolicyError:
                send_error(request_id, -32602, "invalid dispatch.advise request")
                continue
            except Exception:
                # Never leak paths, rule text, or exception internals over RPC; host
                # treats this as a failed advisory and applies its own circuit breaker.
                send_error(request_id, -32603, "dispatch policy evaluation failed")
                continue
            send({"jsonrpc": "2.0", "id": request_id, "result": result})
            continue

        send_error(request_id, -32601, "unknown method")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
