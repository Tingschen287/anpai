## 产品缺陷清单

产品基线 `2ae677a`（已含 F2 #66），本轮只补验收与测试夹具。以下区分产品行为缺陷和未实现产品入口；后者不代表已发现安全绕过。没有把已修复的夹具错误列成产品问题。

| 编号 | 类型 | 缺陷一句话 | 严重度 | 建议归属 |
|---|---|---|---|---|
| 13、14 / M3-01 | 未实现入口 | 自动事件固定每事件新 thread、hops=0，缺同 thread 续轮和第九跳入口。 | 用不了 | backend / limits；先由 owner 确认来源到 thread 映射。 |
| 15 / M3-02 | 未实现入口 | 四个真连接器均拒绝外部唤醒，尚无可执行且可验证工具/写入/共享记忆限制的产品后端。 | 用不了 | connectors / backend；保留拒绝直到真实隔离验证完成。 |
| 17 / M3-03 | 产品缺陷 | 慢消费者在完整帧及 4408 关闭帧之前收到 EOF，无法收到约定的补拉关闭原因。 | 其他 | core/api 的 WebSocket 发送与背压处理。 |
| 17 / M3-04 | 未实现入口 | 持久事件流没有留存裁剪操作，无法经产品入口产生同 epoch 的留存过期游标。 | 其他 | core/store / backend；明确留存生命周期及受控操作。 |

### M3-01：thread 额度与第九跳

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 13 --point 14 --output /tmp/h3-thread.json`。13 的 thread/turns 与 thread/hops 子场景分别设置小额度，投两条事件；14 先完成准入和用量两阶段的提交前/后四次崩溃：重启前后用量不少扣不重扣，同事件三次重投也不再扣；然后跨日/DST 再核对旧 thread 桶。

期望：同一条对话累积 turns/hops，达到上限停止，第九跳拒绝，跨日不重置 thread。实际：准入与用量都固定 `thread='event-'+event_id`，hops=0，每条新事件都是独立桶；没有把下一事件绑定既有受信 thread 或发起第九跳的入口。旧桶保留本身已经通过，不能用它代替同 thread 续轮。相关位置：`core/backend/_external.py:73`、`:74`、`:244`、`:245`。同 thread 绑定待 owner 确认，本轮没有发明 Event 字段。

### M3-02：可执行隔离后端

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 15 --output /tmp/h3-isolation.json`。fake 影子轮先实际生成摘要引用及草稿，然后分别把 bot 的 executor 设为 claude-code/acp/codex/grok，投相同 wake 规则事件。

期望：外部会话有可验证的工具白名单、只读工作空间、无共享记忆、无发送凭据，并能实际尝试禁止操作。实际：真连接器全被拒绝，事件可见为 list/limited；fake 只提供无执行器的策略检查，不能实际发起工具/文件写入/共享记忆操作。安全拒绝断言已通过，本条仍因产品能力缺失 FAIL。位置：`core/connectors/service.py:20`、`core/connectors/acp.py:41`、`core/connectors/codex.py:30`、`core/connectors/grok.py:44`；拒绝入口 `core/backend/_m3_runtime.py:166`。不能派成“给 fake 加恒零计数就通过”。

### M3-03：慢消费者缺少 4408

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 17 --output /tmp/h3-stream.json`。真实 WS 连接设置 SO_RCVBUF=1024；通过正常分诊连续产生三条 800000 字节摘要事件；客户端不读 3 秒（超过服务发送超时），再按帧恢复读取。

期望：完整帧后收到关闭码 4408，随后可重新取快照。实际：完整帧/4408 前已截断或断开。`sendall` 发送部分大帧后超时，错误分支再写关闭帧也可能超时且被吞掉。位置：`core/api/websocket.py:25`、`:33`、`:67`、`:70`、`:125`。后续快照、账本、恢复备份换 epoch 和引用核对均继续执行；本缺陷不表示事件落账丢失。

### M3-04：同 epoch 留存过期

同上运行 17。期望：产品生命周期可裁剪历史流，使旧 after 返回 CURSOR_EXPIRED，客户端重取快照。实际：`core/store/sqlite.py:1121` 的 stream_events 仅在已有序号缺口时检测过期（`:1131`–`:1133`）；Store 没有创建这种缺口的留存方法，服务也未接留存策略。本轮没有直接写 SQLite、代理伪造 410 或通过换 epoch 冒充同 epoch 过期。恢复备份后的旧 epoch 410 已独立实测。
