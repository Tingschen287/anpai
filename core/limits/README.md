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
`limit.tripped` WS event on first trip. Every tripped identity remains latched even after
midnight and service restart; it is not automatically cleared. Daily windows use
local midnight including DST. Thread windows use their supplied creation instant.

owner 2026-11-11 已定：启动读 `<data-dir>/limits.json`，缺失时全零，损坏拒绝启动；改后重启生效。
配置格式见 `core/api/README.md`。来源插件经宿主授权后提供可选 group_id/thread_id，
Store.event_thread 按 `(source, group_id 或空串, thread_id)` 返回稳定键和首条事件时间；缺 thread_id 每事件独立。
每次自动准入预扣 turns=1、hops=1，完成只补 tokens/runs，不重扣轮数与跳数；第 9 跳拒绝。
`POST /v1/limits/reset` 仅本机 owner window 可调用，按当前配置清除指定 scope/key 的额度，审计保留旧用量。
有未结清或在途用量时不能解除。解除前事件的旧排队预留不能复用，后续新事件重新准入。
不增加配置 API，不猜 thread，不跳过分诊。
事件轮次结果为 unknown 后，同一 bot 的排队事件保持可见且不重派；出口待 owner 确认。

已执行轮次按启动时持久化的完整额度桶快照补账。缺少快照或入账失败时，
所有自动事件停止；事件显示 `USAGE_UNRECORDED`，`GET /v1/limits` 返回带原因的冲突。
事后入账的桶上限即使与已存上限不同也照实计入，已有桶继续使用其已存上限；
这不改变 Store 的新工作准入规则。无快照的旧轮次不能猜测上限，须保持停机待处理。

Fault probes are `quota_before_commit` (inside the outer transaction after quota
and route changes, so a fault rolls all back) and `quota_committed` (after that
transaction commits, before the response). With a probe set, nested transactions
fail before writing; an enclosing F transaction must fire its own post-commit hook.
