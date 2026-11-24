"""Build schedule events and deliver them over the existing plugin RPC."""

from __future__ import annotations

import json
import os
import re
import select
import sys
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

if __package__:
    from .cron import Cron
else:
    from cron import Cron


SOURCE = "schedule"
KINDS = frozenset({"daily", "weekly", "health", "pull"})
PLAN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PLAN_FIELDS = {"id", "kind", "schedule", "timezone"}
MAX_LINE = 1024 * 1024


@dataclass(frozen=True)
class Plan:
    id: str
    kind: str
    cron: Cron
    timezone: ZoneInfo

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or value.keys() != PLAN_FIELDS:
            raise ValueError("expected id, kind, schedule and timezone")
        plan_id, kind, schedule, zone = (value[key] for key in ("id", "kind", "schedule", "timezone"))
        if not isinstance(plan_id, str) or not PLAN_ID.fullmatch(plan_id):
            raise ValueError("invalid plan id")
        if not isinstance(kind, str) or kind not in KINDS:
            raise ValueError("invalid plan kind")
        if (not isinstance(zone, str) or not zone or len(zone) > 128
                or zone in {"localtime", "posixrules"} or zone.startswith(("right/", "posix/"))):
            raise ValueError("expected explicit IANA timezone")
        try:
            parsed_zone = ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("unknown IANA timezone") from None
        return cls(plan_id, kind, Cron.parse(schedule), parsed_zone)


@dataclass(frozen=True)
class Occurrence:
    plan: Plan
    nominal: datetime

    def event(self):
        nominal = self.nominal.isoformat(timespec="seconds").replace("+00:00", "Z")
        body = {"kind": self.plan.kind, "plan_id": self.plan.id, "nominal_utc": nominal}
        return {"source": SOURCE, "sender_id": SOURCE,
                "dedupe_key": f"{self.plan.id}:{nominal}",
                "raw_text": json.dumps(body, separators=(",", ":"))}


@dataclass
class Entry:
    plan: Plan
    observed_through: datetime
    confirmed: datetime | None = None


class Scheduler:
    """In-process plan registry. Time and delivery are supplied by the caller."""

    def __init__(self, clock):
        self.clock = clock
        self._plans = {}

    def _now(self):
        now = self.clock()
        if not isinstance(now, datetime) or now.utcoffset() is None:
            raise ValueError("clock must return an aware datetime")
        return now.astimezone(timezone.utc)

    def register(self, value):
        plan = Plan.parse(value)
        if plan.id in self._plans:
            raise ValueError("plan already registered")
        self._plans[plan.id] = Entry(plan, self._now())
        return plan

    def __bool__(self):
        return bool(self._plans)

    def tick(self):
        now = self._now()
        due = []
        for entry in self._plans.values():
            if now <= entry.observed_through:
                continue
            nominal = entry.plan.cron.latest(entry.observed_through, now, entry.plan.timezone)
            entry.observed_through = now
            if nominal is not None:
                due.append(Occurrence(entry.plan, nominal))
        return sorted(due, key=lambda item: (item.nominal, item.plan.id))

    def confirm(self, occurrence):
        entry = self._plans[occurrence.plan.id]
        if entry.confirmed is None or occurrence.nominal > entry.confirmed:
            entry.confirmed = occurrence.nominal

    def last_confirmed(self, plan_id):
        return self._plans[plan_id].confirmed


def serve(scheduler, reader, writer, wait):
    """Send one event at a time and confirm only a positive response."""
    active = False
    sequence = 0
    pending = None
    ready = deque()

    def send(rid, **fields):
        writer.write(json.dumps({"jsonrpc": "2.0", "id": rid, **fields}).encode() + b"\n")
        writer.flush()

    while True:
        if active and pending is None and ready:
            # The host allocates max(seen ids)+1. Leave that slot for shutdown.
            sequence += 2
            pending = ready.popleft()
            send(sequence, method="event.emit", params=pending.event())

        if not wait(1 if active and scheduler else None):
            if pending is None and not ready:
                ready.extend(scheduler.tick())
            continue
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
            sequence = rid
            send(rid, result={"protocol_version": 1, "capabilities": ["events"]})
            active = True
            if scheduler:
                ready.extend(scheduler.tick())
        elif method == "shutdown" and active:
            send(rid, result={"accepted": True})
            return
        elif method is None and pending is not None and rid == sequence:
            result = message.get("result")
            if isinstance(result, dict) and result.get("accepted") is True:
                scheduler.confirm(pending)
            pending = None
        else:
            raise ValueError("unexpected RPC message")


def main():
    # No plan source is wired until the host's plan interface is approved.
    scheduler = Scheduler(lambda: datetime.now(timezone.utc))
    with os.fdopen(os.dup(sys.stdin.fileno()), "rb", buffering=0) as reader:
        def wait(timeout):
            return bool(select.select([reader], [], [], timeout)[0])

        serve(scheduler, reader, sys.stdout.buffer, wait)


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, KeyError, TypeError):
        sys.exit(1)
