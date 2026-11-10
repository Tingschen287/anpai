## 产品缺陷清单

产品基线 `e3a4367`（最新 main，含 F2 #66 和流恢复 #69），Q 第 17 条复验只补验收与测试夹具。以下区分产品行为缺陷和未实现产品入口；后者不代表已发现安全绕过。没有把已修复的夹具错误列成产品问题。

| 编号 | 类型 | 缺陷一句话 | 严重度 | 建议归属 |
|---|---|---|---|---|
| 13、14 / M3-01 | 未实现入口 | 自动事件固定每事件新 thread、hops=0，缺同 thread 续轮和第九跳入口。 | 用不了 | backend / limits；先由 owner 确认来源到 thread 映射。 |
| 15 / M3-02 | 未实现入口 | 四个真连接器均拒绝外部唤醒，尚无可执行且可验证工具/写入/共享记忆限制的产品后端。 | 用不了 | connectors / backend；保留拒绝直到真实隔离验证完成。 |

### M3-01：thread 额度与第九跳

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 13 --point 14 --output /tmp/h3-thread.json`。13 的 thread/turns 与 thread/hops 子场景分别设置小额度，投两条事件；14 先完成准入和用量两阶段的提交前/后四次崩溃：重启前后用量不少扣不重扣，同事件三次重投也不再扣；然后跨日/DST 再核对旧 thread 桶。

期望：同一条对话累积 turns/hops，达到上限停止，第九跳拒绝，跨日不重置 thread。实际：准入与用量都固定 `thread='event-'+event_id`，hops=0，每条新事件都是独立桶；没有把下一事件绑定既有受信 thread 或发起第九跳的入口。旧桶保留本身已经通过，不能用它代替同 thread 续轮。相关位置：`core/backend/_external.py:73`、`:74`、`:244`、`:245`。同 thread 绑定待 owner 确认，本轮没有发明 Event 字段。

### M3-02：可执行隔离后端

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 15 --output /tmp/h3-isolation.json`。fake 影子轮先实际生成摘要引用及草稿，然后分别把 bot 的 executor 设为 claude-code/acp/codex/grok，投相同 wake 规则事件。

期望：外部会话有可验证的工具白名单、只读工作空间、无共享记忆、无发送凭据，并能实际尝试禁止操作。实际：真连接器全被拒绝，事件可见为 list/limited；fake 只提供无执行器的策略检查，不能实际发起工具/文件写入/共享记忆操作。安全拒绝断言已通过，本条仍因产品能力缺失 FAIL。位置：`core/connectors/service.py:20`、`core/connectors/acp.py:41`、`core/connectors/codex.py:30`、`core/connectors/grok.py:44`；拒绝入口 `core/backend/_m3_runtime.py:166`。不能派成“给 fake 加恒零计数就通过”。

### 已关闭：M3-03 / M3-04（Q 第 17 条接真入口复验）

#69 已合入 main。本轮通过真实公开入口复验，没有改产品或直接写库造过期：

- 慢消费者：真实 WS 设置 SO_RCVBUF=1024，暂停读取；正常事件入口产生 800000 字节摘要。私有探针只观测真实发送阻塞超过 1 秒。恢复读后逐帧核对长度、opcode、FIN 和 HTTP 流对应正文，完整帧后收到 4408。健康订阅者在慢端未恢复时仍收到背压后的新事件。慢端从最后完整 JSON 的 seq 分页补拉并 live 续订，投影与 HTTP 全量及只读账本所有事件字段、links 一致。
- 同 epoch 留存：启动服务传 ANPAI_STREAM_MAX_EVENTS=8，经 HTTP 连续造数；只读确认历史流仅剩连续 8 条，epoch 未变。旧游标的补拉和 WS 握手均 410，HTTP 为 CURSOR_EXPIRED，客户端重取快照；后续接收、分诊、路由增量和 live 续订全部连续且不漏不重。正常重启 epoch 保持；停止后恢复真实备份换 epoch 的原断言保留。

复现：`LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 17 --output /tmp/q17-stream.json`。完整结果和三遍证据见 RESULTS.md；结构化观测见 DEFAULT-RESULTS.json 的 stream_evidence。原 H3 第 2 轮的 17 FAIL 是修复前历史结果。
