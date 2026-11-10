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
thread_started_at=..., amounts=..., at=None)` records additional actual usage once
via `record_event_usage`, even after overage or a circuit-breaker trip. The result
is an execution report, not admission. Unknown or omitted metrics are `None`;
known zero must be explicit. Do not charge the same usage here and at admission.
Use the execution's original quota window and a globally unique execution ID.

Set `automatic=False` only for requests authenticated as human initiated. Such
requests bypass automatic quotas; this package does not establish identity.
`status()` returns `tripped` and persisted `limits`. The store emits the existing
`limit.tripped` WS event on first trip. A global trip remains latched even after
midnight and service restart; it is not automatically cleared. Daily windows use
local midnight including DST. Thread windows use their supplied creation instant.

待 owner 确认：额度配置及熔断恢复入口、来源与 thread 归属。No public config
or recovery API is added, and this package never guesses a thread mapping.
事件轮次结果为 unknown 后，同一 bot 的排队事件保持可见且不重派；出口待 owner 确认。

已执行轮次按启动时持久化的完整额度桶快照补账。缺少快照或入账失败时，
所有自动事件停止；事件显示 `USAGE_UNRECORDED`，`GET /v1/limits` 返回带原因的冲突。
事后入账的桶上限即使与已存上限不同也照实计入，已有桶继续使用其已存上限；
这不改变 Store 的新工作准入规则。无快照的旧轮次不能猜测上限，须保持停机待处理。

Fault probes are `quota_before_commit` (inside the outer transaction after quota
and route changes, so a fault rolls all back) and `quota_committed` (after that
transaction commits, before the response). With a probe set, nested transactions
fail before writing; an enclosing F transaction must fire its own post-commit hook.
