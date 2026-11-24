"""Numeric five-field cron evaluated against a named IANA timezone."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timezone
from functools import cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError, available_timezones


UTC = timezone.utc
ITEM = re.compile(r"(?:(\*)|([0-9]+)(?:-([0-9]+))?)(?:/([0-9]+))?")
BOUNDS = ((0, 59), (0, 23), (1, 31), (1, 12), (0, 7))


def field(text, minimum, maximum):
    values = set()
    for item in text.split(","):
        match = ITEM.fullmatch(item)
        if not match:
            raise ValueError("invalid cron field")
        star, start, end, step = match.groups()
        first = minimum if star else int(start)
        last = maximum if star else int(end or start)
        stride = int(step or 1)
        if not minimum <= first <= last <= maximum or not stride or (step and not (star or end)):
            raise ValueError("invalid cron range or step")
        values.update(range(first, last + 1, stride))
    return frozenset(values)


def local_instants(wall, zone):
    for fold in (0, 1):
        try:
            instant = wall.replace(tzinfo=zone, fold=fold).astimezone(UTC)
            roundtrip = instant.astimezone(zone)
        except OverflowError:
            continue
        if roundtrip.replace(tzinfo=None) == wall and roundtrip.fold == fold:
            yield instant


@dataclass(frozen=True)
class Cron:
    times: tuple[time, ...]
    month_days: frozenset[int]
    months: frozenset[int]
    week_days: frozenset[int]
    every_month_day: bool
    every_week_day: bool

    @classmethod
    def parse(cls, text):
        if not isinstance(text, str) or len(text) > 256 or len(parts := text.split()) != 5:
            raise ValueError("expected five cron fields")
        minutes, hours, month_days, months, week_days = (
            field(part, *bounds) for part, bounds in zip(parts, BOUNDS)
        )
        return cls(tuple(time(h, m) for h in sorted(hours) for m in sorted(minutes)),
                   month_days, months, frozenset(day % 7 for day in week_days),
                   parts[2] == "*", parts[4] == "*")

    def matches_day(self, day):
        if day.month not in self.months:
            return False
        month_match = day.day in self.month_days
        week_match = (day.weekday() + 1) % 7 in self.week_days
        if self.every_month_day or self.every_week_day:
            return month_match and week_match
        return month_match or week_match

    def latest(self, after, through, zone):
        """Return the last nominal instant in (after, through], or None."""
        # Comparing wall times with the same tzinfo ignores fold. Search and
        # compare on the UTC timeline even when the clock supplies local times.
        after, through = after.astimezone(UTC), through.astimezone(UTC)
        if through <= after:
            return None
        # Any UTC offset is strictly less than a day. Include the neighboring
        # local dates, then stop once an earlier date cannot beat the best slot.
        last = min(date.max.toordinal(), through.date().toordinal() + 1)
        first = max(1, after.date().toordinal() - 1)
        best = after
        for ordinal in range(last, first - 1, -1):
            if ordinal + 2 <= best.date().toordinal():
                break
            day = date.fromordinal(ordinal)
            if self.matches_day(day):
                for clock in self.times:
                    for instant in local_instants(datetime.combine(day, clock), zone):
                        if best < instant <= through:
                            best = instant
        return best if best > after else None


KINDS = frozenset({"daily", "weekly", "health", "pull"})
PLAN_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
PLAN_FIELDS = ("id", "kind", "schedule", "timezone")
ZONE = re.compile(r"[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*")


@cache
def _timezone_names():
    # ZoneInfo can open the wrong casing on a case-insensitive filesystem.
    return frozenset(available_timezones())


@dataclass(frozen=True)
class Plan:
    id: str
    kind: str
    cron: Cron
    timezone: ZoneInfo

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or value.keys() != set(PLAN_FIELDS):
            raise ValueError("expected id, kind, schedule and timezone")
        plan_id, kind, schedule, zone = (value[key] for key in PLAN_FIELDS)
        if not isinstance(plan_id, str) or not PLAN_ID.fullmatch(plan_id):
            raise ValueError("invalid plan id")
        if not isinstance(kind, str) or kind not in KINDS:
            raise ValueError("invalid plan kind")
        if (not isinstance(zone, str) or len(zone) > 128 or not ZONE.fullmatch(zone)
                or zone in {"localtime", "posixrules"} or zone.startswith(("right/", "posix/"))):
            raise ValueError("expected explicit IANA timezone")
        if zone not in _timezone_names():
            raise ValueError("unknown IANA timezone")
        try:
            parsed_zone = ZoneInfo(zone)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("unknown IANA timezone") from None
        return cls(plan_id, kind, Cron.parse(schedule), parsed_zone)

    def latest(self, after, through):
        """Select once after the confirmed watermark, including after a clock jump."""
        return self.cron.latest(after, through, self.timezone)

    def event(self, nominal):
        nominal_utc = utc_stamp(nominal)
        body = {"kind": self.kind, "plan_id": self.id, "nominal_utc": nominal_utc}
        return {"source": "schedule", "sender_id": "schedule",
                "dedupe_key": f"{self.id}:{nominal_utc}",
                "raw_text": json.dumps(body, separators=(",", ":"))}


def utc_stamp(instant):
    return instant.astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_utc(value):
    if not isinstance(value, str):
        raise ValueError("expected a seconds-precision UTC timestamp")
    instant = datetime.fromisoformat(value)
    if instant.tzinfo != UTC or utc_stamp(instant) != value:
        raise ValueError("expected a seconds-precision UTC timestamp")
    return instant
