# 账本视图

`GET /v1/views/handoff/export` 输出旧交接索引的四列表；普通 `handoff` 视图和 `rebuild_views` 的四份文件仍使用原有格式。每行对应一条 `messages.kind=handoff`，按 `session_messages.seq` 排序，不读回导出的 Markdown。

| 索引列 | 账本来源 |
|---|---|
| 会话 | 交接消息关联的 `session_messages.session_id`。 |
| 归哪个主会话 | 交接所属 task 的 `owner_bot`，显示该 bot 的 `bots.name`。这是账本中已有的任务归属，不把 `messages.to` 的接收方改作归属；内部未限定项目时，无法关联 task 的交接显示 `未记录归属`。 |
| 交接 | 消息 `body_ref.path` 原值，格式为 `content/<前两位>/<sha256>.txt`，相对于服务数据目录。该路径指向原正文；也可用其中的 SHA-256 经窗口接口 `/v1/content/<sha256>` 回读正文和原 `body_ref`。 |
| 停点 | 同一会话、同一项目的最新 `session_turns` 停点状态（`cancel_pending`、`interrupted` 或 `unknown`），按账本插入顺序取最后一条；无可归属的停点时为 `暂无停点`。停点的项目通过对应 run 和 task 的 `graph_ref.project` 确定，不借用其他项目的停点；交接项目未知时不匹配任何停点。 |

`project` 优先通过消息关联的 turn、run 和 task 的 `graph_ref.project` 限定；没有对应 run 时，才用消息 `thread` 关联 task。`bot` 使用该 task 的 `owner_bot`。没有可确定项目的消息不会出现在项目限定的导出中；内部渲染器不限定项目时仍可列出。消息内容和接收方语义保持不变，不新增账本字段。单元格转义兼容旧主会话 hook 的按列解析。
