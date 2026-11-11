# M3 消息中心（影子）

只用标准库，不联网、不加载模型、不启动会话、不执行动作。对应测试点 01–05、15、16 的组件层；HTTP、权限、隔离会话与草稿由 F/E 接线后验收。

## F 接线入口

- `Intake(store, data_dir, triage=None, quota=None, busy=None, deliver=None, timeout=1, configured_secrets=(), probe=None)`：每个服务只建一个实例，所有 async 方法在同一个事件循环调用。默认分诊失败、唤醒拒绝、投递停止。正式启动 `probe=None`。
- `receive(source=…, sender_id=…, dedupe_key=…, raw_text=…, principal=…, trust=…, group_id=None, thread_id=None) -> Event`：同步、可在线程调用。信任和 principal 由认证层传入，不能取请求正文；所有文字字段过滤后再落盘。HTTP 必须先用现有素材权限/哈希/路径校验读取 `raw_ref`，再传入文字，不能让客户端路径直接变成文件读取。收到返回才可确认。先落原文，再由 `execute_idempotent` 把 `put_content`（含 principal 授权）及 `record_event` 同一事务提交。业务冲突统一 `StoreError('CONFLICT')`。原文失败、事务失败不确认；孤儿过滤文件可留待回收。
- `await emit(plugin_id, params, authorization) -> {accepted: True}`：C 的异步 emit 回调；使用相同 receive，在线程执行文件/SQLite 操作，不阻塞插件循环。F 先登记非人类 `plugin:<id>` principal；宿主检查声明、grant 与来源。F 把 StoreError 冲突映射成 RPC `-32602 / CONFLICT`。接收与后台 process 分开，确认不等待分诊。
- `await process(event_id, bot_id, retry=False) -> Event`：F 明确目标主管后调用，持久化唯一 bot 关联；不同目标冲突。只读现有 `Bot.definition.listen`，AND、数组首条命中、未命中 list。`triage(external_data)` 是可取消、不阻塞的异步 fake/测试配置接口，固定输出 category/urgency/summary；拒绝多字段、缺字段、重复 JSON key、非法紧急度和超时。所有异常只存固定原因，不回显模型文字。失败/受限不自动重试，显式 `retry=True` 才再处理。
- `quota(event, bot_id) -> (charge_id, charges) | None`：受信同步 E 适配器；B 总是调用 `store.admit_event_route` 原子提交额度与 wake 路由。不接受裸 allow 布尔值，不自行生成额度。缺省标 triaged/limited，不叫醒。
- `await drain(bot_id)`：只投递队列中一条；`busy(bot_id)` 缺省 True，同一主管已有未结束轮时不投递。`await turn_finished(bot_id)` 只在 F 确认该主管当前轮真正结束后调用，释放当前轮并投下一条。异常/unknown 不能调用这个结束入口。
- `deliver(bot_id, external_summary)` 是异步、仅 M3 fake 的服务回调。参数只有 `external:true`、`trust:external`、event_id、过滤摘要和原文引用，没有原文或权限。F 保证隔离的外部会话（工具白名单、只读、无发送凭据、无共享记忆）；B 不宣称数据标记替代隔离。F 写入摘要内容并登记，调用 `Channel.deliver_event(event_id, session_id, summary_ref)` 原子落信封及事件关联，然后启动该轮。此通道方法不启动轮次，不再扣 M2 pair 额度。
- `recover() -> [Event]`：启动时调用，不启动或重放任何工作。未完成事件明确列出。processing 若已有 message 关联收为 recovered/DELIVERED，否则 failed/RECOVERY_REQUIRED。F 显式续处理 pending；分诊失败需人工/受控重试；不明投递不可自动重放。已关联但轮次启动结果不明时由 F 保持会话 unknown，不因 DELIVERED 自动起轮。

`receive` 必须从 HTTP 外层幂等事务之外调用；F 可传 `transaction(operation)` 同步回调，在里面调用 `store.execute_idempotent(principal, 'POST', '/v1/events', http_key, canonical_request, operation)`，返回 `(status, Event)`，该回调返回前必须完成提交。这样 HTTP 完整响应、凭据过滤后的引用注册和事件在同一事务；相同 HTTP 键异请求在运行 operation 前拒绝，不增加业务事件。此模式保留 `IDEMPOTENCY_CONFLICT` 和原完整 Event 响应；业务 source+key 冲突仍为 `CONFLICT`。不能在已经打开的事务里直接调用 receive，嵌套调用明确拒绝，防止外层未提交就确认。当前 Store 没有公开的事务状态读取入口，本模块只在 Store 锁下读 `_conn.in_transaction`，不执行 SQL。source/sender_id/dedupe_key 必须保持身份精确性，含可识别凭据时直接拒绝，不用遮蔽后合并身份。

escalate 原子创建现有「要你定」及事件 decision link，只给「稍后处理」，不带动作、不批准权限。`Decision.event_id` 在契约中可用，但 `Store.create_decision` 不收该字段；暂用 Event.links，待 A/F 提供反向投影。

## H 故障挂点

与现有 probe 一致，`probe.reached(name)`；正式无 probe，无审计正文：

`intake_raw_before`、`intake_raw_saved`、`intake_event_before`、`intake_event_saved`、`intake_triage_saved`、`intake_route_saved`、`intake_delivery_before`、`intake_delivery_saved`。

saved 都在对应提交后。delivery_before 在持久化 DELIVERY_UNCONFIRMED 后、调用回调前。route_saved 对 wake 在额度和路由联合提交后，额度拒绝时状态也已提交。H 可直接注入 probe，控制口配置由 H 增补，不增加公开 API。

## owner 2026-11-11 已定 / 接线限制

1. 额度配置与熔断恢复：数据目录 limits.json 启动读取，未配置拒绝，不自动恢复；owner window 手动解除。
2. 监听不加群/类型/显式优先级，只按现有数组顺序。
3. 模型配置及失败重试：只接 fake/测试配置，失败后停下，显式重试。
4. 来源上下文：仅宿主授权插件给 group_id/thread_id，服务按来源、群、对话精确归并；无 thread_id 时每事件独立。标识不赋予权限，每条事件仍先分诊再路由。

多 bot 同时监听的全局选择不在现有单个 Event.route 里定义，F 需明确传入目标 bot，不由 B 发明跨 bot 优先级。测试点把旧契约缺口列为待补，其中 processing/links/去重/accepted 已由 A 解决，以当前契约为准。
