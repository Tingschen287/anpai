# 钉钉来源插件（M3 离线）

默认只接受合成输入，通过 stdio JSON-RPC 发送 `event.emit`。不联网，不发送消息，也不导入 `core/` 或访问 SQLite。`--adapter real` 只读取并校验本地凭据文件，随后仍报错：`真实钉钉上游尚未接入，拒绝启动`。

## 真实凭据文件（上游尚未接入）

当前 stub 只从安装后的插件目录下 `credentials.json` 按需读入内存做启动校验，随后仍拒绝启动；不接入其他凭据来源，也不复制凭据。文件必须是当前用户的普通文件，不能是符号链接，权限必须正好为 `0600`；缺失、类型或权限不对、内容不是非空字符串组成的 JSON 对象，都会拒绝启动。启动入口只输出固定的未接入错误，不回显异常或凭据值。凭据不进入环境变量、argv 或 RPC。

文件形状示例（值仅为占位符）：

```json
{"app_key":"<app-key>","app_secret":"<app-secret>"}
```

App 会把安装后的插件目录下已有的 `m3.json` 作为 `--m3-config` 传给服务。该文件同样是当前用户的普通文件且权限正好为 `0600`，否则 App 的内置服务拒绝启动。这里只配置允许的来源，不把 `credentials.json` 的值再明文登记到 `secrets`：

```json
{"plugin_sources":{"dingtalk":["dingtalk"]}}
```

没有 `m3.json` 时 App 不传该参数，离线行为不变。源码启动只复制 `manifest.json`、`mapping.py`、`plugin.py`、`upstream.py` 和 `synthetic.ndjson`，不复制 `credentials.json`、`m3.json`、缓存或运行数据。可选的输出秘密过滤只是兜底，不能保证识别跨事件、跨行拆开、无固定形状或经编码的秘密，不能替代上述源头隔离。插件不获得窗口 bearer；如未来增加服务回调，只能另发绑定插件或会话、不能当窗口凭据使用的代理凭据。同一 OS 用户仍不是强隔离边界。

## F 服务集成入口

- 发现：`PluginHost.discover()` 的目录下放置 `dingtalk/`，清单为 `manifest.json`。
- 启动：插件 id 为 `dingtalk`，激活词为 `startup`，`run` 是 argv；宿主 cwd 必须包含插件文件。
- 授权：`events.emit` grant，授权来源仅为 `dingtalk`；信任由宿主回调填写，插件不传 trust。
- 投递：`event.emit(source="dingtalk", sender_id, dedupe_key, raw_text, group_id?, thread_id?)`。F 的 emit 回调必须先过滤凭据并持久化，再返回 `{accepted:true}`。其他回执、错误、断连均不会推进游标。
- 停止：正常走 `shutdown`；崩溃或断连后由 F 按宿主限制显式重启，不自动重试失败投递。

## F5 离线输入

默认读取 cwd 下的 `synthetic.ndjson`，也可用 `--input /path/to/input.ndjson` 指定。UTF-8 NDJSON，一行一条，追加完整行即可推送；插件轮询追加内容。推荐规范形状：

```json
{"message_id":"m-001","sender_id":"user-1","group_id":"group-1","thread_id":"thread-1","text":"合成文字"}
```

也接受钉钉风格的 `msgId`、`senderStaffId`、`conversationId`，以及 `{"text":{"content":"..."}}`。稳定消息标识原样成为 `dedupe_key`，`raw_text` 只放文字正文，不再封装上下文 JSON。离线合成消息应逐条给出 `group_id` 和 `thread_id`（各 1–256 字符）；旧的无标识消息仍可投递。

真实钉钉映射：群标识候选字段为机器人收消息的 `conversationId`；该字段标识会话容器，没有独立话题标识的群消息只能把同一个 `conversationId` 同时作为 `group_id` 与 `thread_id`，不能由服务猜话题。合成上游可以提供独立 `thread_id`，旧 `conversation_id` 兼容映射到对话标识。**未接真实上游，未实测**；真实接入前需核对选用接口是否另提供稳定话题标识。类型、时间和消息类型不作为监听条件传入契约。

来源标识只是外部数据。宿主鉴别插件身份与来源授权后，服务按 `(source, group_id, thread_id)` 归并额度；不能靠这些标识提升 trust、跳过分诊、过滤或授权。M3 每条事件仍先分诊再路由，不建订阅直通。

故障控制：

- 确认丢失：宿主持久化后不回 `{accepted:true}` 并断开；重启会从同一行重投，由 `dedupe_key` 去重。
- 断连与补拉：停止插件后继续追加输入，再启动；从最后确认的字节偏移继续。
- 补拉重叠：输入文件可重复已有消息行；插件仍重投，不能自行跳过，由宿主按业务键去重。
- 未确认/失败：游标不推进，进程停下，不自动重试。

游标仅写宿主 cwd 下 `data/cursor.json`（可用 `--data-dir` 改目录），只含版本和字节偏移，原子替换，不含正文。文件被截断到游标之前会报错而不是重置。

也支持 `--input -`：在同一个 stdin 上，宿主的 JSON-RPC 请求与不含 `method`/`id` 的合成消息逐行复用。此方式供直接管道的 F5 推送使用；新 stdin 没有可寻址历史，跨重启恢复应使用文件模式。
