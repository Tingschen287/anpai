"""Select due schedule events and wait for their durable event.emit receipts."""
from __future__ import annotations

import json
import sys
from collections import deque

# The host stages the shared plan rules beside this entry point.
from schedule_rules import PLAN_FIELDS, Plan, parse_utc


SOURCE = "schedule"
MAX_LINE = 1024 * 1024


def occurrences(params):
    through = parse_utc(params["utc"])
    due = []
    for item in params["plans"]:
        plan = Plan.parse({key: item[key] for key in PLAN_FIELDS})
        nominal = plan.latest(parse_utc(item["after_utc"]), through)
        if nominal is not None:
            due.append((nominal, plan.id, plan.event(nominal)))
    return (event for _, _, event in sorted(due, key=lambda item: item[:2]))


def serve(reader, writer):
    active = False
    scan_id = pending = None
    accepted = True
    ready = deque()
    sequence = 0

    def send(rid, **fields):
        writer.write(json.dumps({"jsonrpc": "2.0", "id": rid, **fields}).encode() + b"\n")
        writer.flush()

    while True:
        if scan_id is not None and pending is None:
            if ready:
                sequence += 1
                pending = sequence
                send(pending, method="event.emit", params=ready.popleft())
            else:
                send(scan_id, result={"accepted": accepted})
                scan_id = None

        line = reader.readline(MAX_LINE + 2)
        if not line:
            return
        if len(line) > MAX_LINE + 1 or not line.endswith(b"\n"):
            raise ValueError("invalid RPC frame")
        message = json.loads(line)
        if (not isinstance(message, dict) or message.get("jsonrpc") != "2.0"
                or type(message.get("id")) is not int or message["id"] < 1):
            raise ValueError("invalid RPC message")
        rid, method = message["id"], message.get("method")
        if method == "initialize" and not active:
            if message["params"] != {"protocol_version": 1, "plugin_id": SOURCE}:
                raise ValueError("invalid initialization")
            send(rid, result={"protocol_version": 1, "capabilities": ["events"]})
            active = True
        elif method == "shutdown" and active:
            send(rid, result={"accepted": True})
            return
        elif method == "schedule.scan" and active and scan_id is None:
            ready.extend(occurrences(message["params"]))
            scan_id, sequence, accepted = rid, rid, True
        elif method is None and pending == rid:
            accepted = accepted and message.get("result") == {"accepted": True}
            pending = None
        else:
            raise ValueError("unexpected RPC message")


if __name__ == "__main__":
    try:
        serve(sys.stdin.buffer, sys.stdout.buffer)
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit(1)
