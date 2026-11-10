# Automatic-work quota

## Integration (B and F)

Construct `Quota(store, limits, tz='UTC', clock=None, probe=None)` once per service.
The trusted startup/test `limits` mapping has keys `bot`, `source`, `thread`,
`global`; their metrics are respectively `tokens/runs`, `wakeups`, `turns/hops`,
and `tokens/runs/wakeups`. Omitted numbers default to zero. Hops are capped at 8.
`clock` returns a timezone-aware datetime; `tz` must be an IANA timezone.

`admit_event_route(event_id, charge_id, 'wake', bot=..., thread=...,
thread_started_at=..., amounts=..., links=(), processing=None, at=None)` is the
automatic route entry point. `amounts` must supply all five nonnegative integers
`tokens/runs/wakeups/turns/hops`; `wakeups` must be 1. Values are actual usage,
not estimates. Use zero only when that work has actually used none, never for
unknown usage. The source comes from the persisted event. The trusted caller must
resolve bot, thread and thread creation time; the service must stop if usage or
the binding is unknown. Reuse the same `charge_id` and request on retry. This
entry calls the store's `admit_event_route` inside a single durable transaction,
including its quota, route, links and notifications. Only a successful response
after the outer transaction commits permits the caller to start work.

`commit_usage(event_id, charge_id, bot=..., source=..., thread=...,
thread_started_at=..., amounts=..., at=None)` charges additional known actual
usage once via `commit_event_quota`. Do not charge the same usage both here and
at admission. The store rejects an amount exceeding remaining capacity or a
charge against an already tripped bucket; it does not record that actual usage.
A caller that learns token use only after execution needs a separate actual-usage
ledger/reconciliation before it can claim exact accounting. No estimate or
invented zero fixes this store limitation.

Set `automatic=False` only for requests authenticated as human initiated. Such
requests bypass automatic quotas; this package does not establish identity.
`status()` returns `tripped` and persisted `limits`. The store emits the existing
`limit.tripped` WS event on first trip. A global trip remains latched even after
midnight and service restart; it is not automatically cleared. Daily windows use
local midnight including DST. Thread windows use their supplied creation instant.

待 owner 确认：额度配置及熔断恢复入口、来源与 thread 归属。No public config
or recovery API is added, and this package never guesses a thread mapping.

Fault probes are `quota_before_commit` (inside the outer transaction after quota
and route changes, so a fault rolls all back) and `quota_committed` (after that
transaction commits, before the response). With a probe set, nested transactions
fail before writing; an enclosing F transaction must fire its own post-commit hook.
