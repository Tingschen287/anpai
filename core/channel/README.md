# 统一消息通道

主管与小弟、bot 与 bot 之间的信都走这一条。落盘、去重、防循环只在这里写一处。

## 接口

```python
from core.channel import Actor, Channel, ChannelError, WakeLimit

channel = Channel(store, wake_limit=WakeLimit(maximum=5, window_seconds=600))
actor = Actor.from_bot(store, "主管 bot id", session_id="可选：认证过的会话")
receipt = channel.deliver(
    {"mid": "m-1", "thread": "t-1", "kind": "dispatch", "body_ref": ref},
    actor=actor, bot_id="小弟 bot id", auto_wake=True)
```

| 调用 | 用途 |
|---|---|
| `deliver(body, actor=..., session_id=... \| bot_id=..., auto_wake=False)` | 投一封信到**一个**目标会话 |
| `forward(source_mid, body, actor=..., session_id=... \| bot_id=..., auto_wake=True)` | 转发已存的一封信：hop +1，trust 不提高，第 9 跳拒绝 |

- `body` 只接受 `mid`、`thread`、`kind`、`to`、`body_ref`；`body_ref` 为 `{path, sha256}`，正文先经 `POST /v1/content` 落盘。
- `from`、`trust`、`hop` 一律由这里按 `actor` 填写；请求体里带这三个字段直接 `INVALID_REQUEST`。
- `to` 可省（目标已知）。给了就必须等于目标会话所属 bot，否则 `FORBIDDEN`（不串台）。
- `bot_id` 投递时选该 bot 的一个未结束会话：idle 优先，其次 busy、starting、unknown，再取最新；没有会话返回 `NOT_FOUND`。只写这一个会话，不抄送同 bot 的其他会话。
- 返回 `{"message", "session_id", "seq", "fresh"}`。`fresh=False` 表示同 `mid` 重投，拿到的是原件回执。
- 消息经 `core.store.append_message` 落 `messages` + `session_messages`，HTTP `GET /v1/sessions/{id}/messages` 能直接读到。

## 幂等

- 以 `mid` 为键走 `core.store.execute_idempotent`：同 `mid` 同内容返回原回执，同 `mid` 换正文/目标返回 `IDEMPOTENCY_CONFLICT`，原件不动。
- 不同发送方复用同一个 `mid` 会在 `messages` 主键上冲突（`CONFLICT`），不会多投一封。
- 全部在账本里，重启后重投仍是原回执，不新增消息。

## 防无限互相叫醒

- `auto_wake=True` 才算「自动唤醒」；人主动发的不计数。
- 同一对 bot 共用一个额度（A→B 与 B→A 合并计数），按固定时间窗（默认 5 次 / 600 秒）计。
- 到上限后**不投递**，并生成一条「要你定」草稿（`decisions` 表，`decision.created` 事件），同一对 bot 同一窗口只开一条；`ChannelError('RATE_LIMITED', reason='WAKE_LIMIT')` 带回 `decision_id`、`pair`、`used`、`maximum`、`window_start`。不去自动继续。
- 额度计数与消息在同一事务提交：投递失败不占额度，重启也不清零。
- 转发超过 8 跳同样拒绝，`reason='HOP_LIMIT'`，不建「要你定」。

## 接入点（下一批）

- `core/backend/sessions.py` 的 `POST /v1/sessions/{id}/messages` 现在直接写账本；搬过来后改调 `Channel.deliver`，就能统一校验 `from/trust/hop`。
- `core/dispatch` 派活、交回、回执时调 `deliver` / `forward`，并把 bot 的自动唤醒标成 `auto_wake=True`。
- 验收测试点 14 的通道部分与 07 的通道幂等部分；「其他 bot 的交回不能记到本活」由 dispatch/验收侧按 Run 归属判断，不在信封里解决。

## 契约疑问（未改 contracts）

- `Message` 没有 `created_at`、`session_id`，时间在 `session_messages.created_at`，会话在链接表；通道回执因此另给 `session_id`、`seq`。
- 契约里没有 bot 之间「自动唤醒额度」的字段；额度写进 `limits` 表需要改 store 仓库方法，本单不改契约，暂用账本幂等表的内部行（与 `core/backend/decisions.py` 同款做法）。若后续要 `limit.tripped` 事件，需在契约里补 `scope=pair` 之类。
