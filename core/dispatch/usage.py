"""Per-execution accounting, without persistence or cost estimates."""
from dataclasses import asdict, dataclass
from copy import deepcopy


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None  # non-cache input
    output_tokens: int | None = None
    cache_read_input_tokens: int | None = None
    cache_creation_input_tokens: int | None = None

    @property
    def soft_token_budget(self):
        if self.input_tokens is None or self.output_tokens is None:
            return None
        return self.input_tokens + self.output_tokens


def _count(value):
    if value is not None and (type(value) is not int or value < 0):
        raise ValueError("token count must be a nonnegative integer or null")
    return value


def normalize_usage(payload=None, *, input_includes_cache=False):
    """Canonical connector usage only; ACP used/size deliberately ignored.

    Claude input_tokens excludes cache. Connectors reporting inclusive input
    must explicitly set input_includes_cache, and supply the cache read count.
    A bare integer or sole total_tokens is booked entirely to input.
    """
    if type(payload) is int:
        return Usage(_count(payload), 0)
    if payload is None:
        return Usage()
    if not isinstance(payload, dict):
        raise ValueError("usage must be object, integer or null")
    inp = _count(payload.get("input_tokens"))
    out = _count(payload.get("output_tokens"))
    cache = _count(payload.get("cache_read_input_tokens"))
    creation = _count(payload.get("cache_creation_input_tokens"))
    if inp is None and out is None and payload.get("total_tokens") is not None:
        return Usage(_count(payload["total_tokens"]), 0, cache, creation)
    if input_includes_cache:
        inp = None if inp is None or cache is None else _count(inp - cache)
    return Usage(inp, out, cache, creation)


class UsageCounter:
    """Replace cumulative snapshots; deduplicate delta event IDs.

    One counter per Run, one mode per counter. Restore checkpoint through store
    after restart. For session-wide counters pass an explicit baseline; unknown
    baselines stay unknown. A lower cumulative value is rejected.
    """
    def __init__(self, *, cumulative=True, baseline=None, checkpoint=None):
        self.cumulative = cumulative
        self.baseline = baseline or Usage(0, 0, 0, 0)
        self.value = Usage()
        self.events = {}
        if checkpoint is not None:
            self.cumulative = checkpoint["cumulative"]
            self.baseline = Usage(**checkpoint["baseline"])
            self.value = Usage(**checkpoint["value"])
            self.events = deepcopy(checkpoint["events"])

    def update(self, event_id, payload, **options):
        if not isinstance(event_id, str) or not event_id:
            raise ValueError("usage event needs an id")
        usage = normalize_usage(payload, **options)
        data = asdict(usage)
        if event_id in self.events:
            if self.events[event_id] != data:
                raise ValueError("usage event id conflict")
            return self.value
        result = {}
        for key, count in data.items():
            old = getattr(self.value, key)
            base = getattr(self.baseline, key)
            if self.cumulative:
                v = None if count is None or base is None else _count(count - base)
                if old is not None and v is not None and v < old:
                    raise ValueError("cumulative usage decreased")
            else:
                v = None if count is None else count + (old or 0)
                # Missing a component in any delta makes that component unknown.
                if self.events and old is None:
                    v = None
            result[key] = v
        self.value = Usage(**result)
        self.events[event_id] = data
        return self.value

    def checkpoint(self):
        return {"cumulative": self.cumulative, "baseline": asdict(self.baseline),
                "value": asdict(self.value), "events": deepcopy(self.events)}


def execution_record(*, run_id, bot, executor, actual_model, effort, status,
                     seconds, reason, artifacts, usage=None, owner_rules=(),
                     override_reason=None):
    """Return a record for store upsert keyed by run_id, never append on retry."""
    if not run_id or not actual_model or seconds < 0:
        raise ValueError("execution identity, actual model and elapsed time required")
    u = usage if usage is not None else Usage()
    return {"run_id": run_id, "bot_id": bot.id, "bot_version": bot.version,
            "executor": executor, "actual_model": actual_model,
            "effort": deepcopy(effort), "status": status, "seconds": seconds,
            "reason": reason, "artifacts": list(artifacts),
            "usage": asdict(u), "soft_token_budget": u.soft_token_budget,
            "owner_rules": list(owner_rules), "owner_rule_override": override_reason}
