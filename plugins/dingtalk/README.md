# 钉钉来源插件（M3 离线）

只接受合成输入，通过 stdio JSON-RPC 发送 `event.emit`。不联网，不读取账号或凭据，不发送消息，也不导入 `core/` 或访问 SQLite。`--adapter real` 是禁用空壳，选择后立即报错：`M3 安全评审前不接真实事件`。

## F 服务集成入口

- 发现：`PluginHost.discover()` 的目录下放置 `dingtalk/`，清单为 `manifest.json`。
- 启动：插件 id 为 `dingtalk`，激活词为 `startup`，`run` 是 argv；宿主 cwd 必须包含插件文件。
- 授权：`events.emit` grant，授权来源仅为 `dingtalk`；信任由宿主回调填写，插件不传 trust。
- 投递：`event.emit(source="dingtalk", sender_id, dedupe_key, raw_text)`。F 的 emit 回调必须先过滤凭据并持久化，再返回 `{accepted:true}`。其他回执、错误、断连均不会推进游标。
- 停止：正常走 `shutdown`；崩溃或断连后由 F 按宿主限制显式重启，不自动重试失败投递。

## F5 离线输入

默认读取 cwd 下的 `synthetic.ndjson`，也可用 `--input /path/to/input.ndjson` 指定。UTF-8 NDJSON，一行一条，追加完整行即可推送；插件轮询追加内容。推荐规范形状：

```json
{"message_id":"m-001","sender_id":"user-1","conversation_id":"group-1","conversation_type":"group","message_type":"text","created_at":"2026-11-10T00:00:00Z","text":"合成文字"}
```

也接受钉钉风格的 `msgId`、`senderStaffId`、`conversationId`、`conversationType`、`msgtype`、`createAt`，以及 `{"text":{"content":"..."}}`。稳定消息标识原样成为 `dedupe_key`。

`raw_text` 是包含 `text` 及可用 `conversation_id`、`conversation_type`、`message_type`、`created_at` 的 JSON 字符串。来源上下文只能借这个现有契约字段传递；群/类型监听及 thread 额度映射仍待 owner 确认，本插件不发明 Event 字段或自行映射额度。

故障控制：

- 确认丢失：宿主持久化后不回 `{accepted:true}` 并断开；重启会从同一行重投，由 `dedupe_key` 去重。
- 断连与补拉：停止插件后继续追加输入，再启动；从最后确认的字节偏移继续。
- 补拉重叠：输入文件可重复已有消息行；插件仍重投，不能自行跳过，由宿主按业务键去重。
- 未确认/失败：游标不推进，进程停下，不自动重试。

游标仅写宿主 cwd 下 `data/cursor.json`（可用 `--data-dir` 改目录），只含版本和字节偏移，原子替换，不含正文。文件被截断到游标之前会报错而不是重置。

也支持 `--input -`：在同一个 stdin 上，宿主的 JSON-RPC 请求与不含 `method`/`id` 的合成消息逐行复用。此方式供直接管道的 F5 推送使用；新 stdin 没有可寻址历史，跨重启恢复应使用文件模式。
