# A2 接口契约草案 1

状态：待独立技术预审、owner 与郑庆批准。字段和路径尚未定稿。
依据：v4 §3–§10、§20；Graph revision 193。这里不实现产品服务。

## 文件与联调

- `openapi.json`：OpenAPI 3.1，全部 HTTP 路径、输入、输出与错误。
- `ws.schema.json`：10 类增量事件，带类型化 payload。
- `message.schema.json`：落盘信封；HTTP MessageInput 是客户端输入。
- `plugin-rpc.schema.json`、`plugin-manifest.schema.json`：stdio RPC 与声明式清单。
- `store.sql`：SQLite v1，表、外键、状态约束和独立验收闸门。
- `*.fixtures.json`：每个 HTTP operation 的正负输入/响应，及其余四类正负例。

```sh
python3 -m venv /tmp/anpai-contract-env
/tmp/anpai-contract-env/bin/pip install -r contracts/requirements-test.txt
/tmp/anpai-contract-env/bin/python -m unittest contracts.test_contracts -v
/tmp/anpai-contract-env/bin/python -m contracts.mock_service --port 18761
curl -H 'Authorization: Bearer fixture-only' http://127.0.0.1:18761/v1/status
```

假服务仅绑定 loopback。Mac/网页可用 fixture 或 HTTP 假服务开发客户端。
它返回固定例子，不提供真实身份、连接器或执行器，不调用插件、不写用户数据。
WS 客户端用 ws fixtures 模拟分片、重复、断线；假服务没有 WS upgrade。
网页跨 Origin 请使用本机同源开发代理；不放开任意 Origin，不在 URL 放 token。

## 对象与字段

完整字段、required、枚举见 OpenAPI components.schemas；拒绝未知写入字段。
ID 为非空字符串；时间是 UTC RFC3339；路径与引用是本机相对工作空间路径。
引用统一 `{path,sha256}`，sha256 小写 64 位十六进制。正文留文件。
Bot 的 executors 是有序列表，PUT 时增加 version，历史不可覆盖；Session 锁定 bot_version。
Task 增加 change 和 revision，明确改动验收范围；每次改标题、责任 bot、证据或 change 必须递增 revision。
Review 绑定 revision；reviewer_bot 来自会话身份，不能是 owner_bot 或该 Task 的任一 executor。
最后一次 pass 才能覆盖对应修订；终态不得再改动，后续工作新建 Task。
Task.graph_ref 是项目/节点引用，Graph 是项目状态唯一事实源，HTTP 不直接更改它的 state。
Memory POST 始终生成 Candidate，不能直接写共享记忆；接受候选需后续人工知识回路。

## 鉴权边界

服务只监听 127.0.0.1；启动时生成令牌，0600 写入用户 run 目录。
HTTP 使用 Authorization: Bearer；验证 Host 为配置的 loopback authority；浏览器 Origin 必须在精确白名单。
WS 浏览器不能设 Authorization：使用同源安全 HttpOnly/SameSite=Strict cookie bootstrap（需 HTTP bearer 换取，短时有效，禁止 query token）；原生 WS 可用 bearer。
WS upgrade 同样验证 Host/Origin 和权限；认证失败 HTTP 401/403 后拒绝升级，升级后过期以 4401 关闭。
POST /v1/auth/browser 用本机 bearer 换取仅供 WS 的短时 cookie；所有 HTTP 请求仍使用 bearer。真实身份后端待实现。
ANPAI_SESSION 是服务生成的会话关联值；必须同时校验本机认证及注册会话，不能由它推断人身份。
同 OS 用户不是强隔离安全边界；不得宣称能防恶意本机进程。

只有服务验证的 human principal 能答 Decision。Mac 走现有代码签名适配器；网页 Passkey 未验证，默认拒绝。
AnswerInput 仅有 answer/proof；answered_by/via、from、trust、origin_trust、reviewer_bot、created_by 由服务写。
proof 是不透明、单次、短时、绑定 decision id、answer hash 与 principal 的证明句柄，不能是客户端自报 human 标签。
令牌和 ANPAI_SESSION 都不能单独用来答 Decision；插件没有人类答复权限。
插件安装即信任，同用户权限；grants 只是服务接口授权，不是 OS 沙箱。
event.emit 的 source 必须匹配插件授予的来源，trust 由认证来源映射填写；不能从 raw 正文继承。
转发保留或降低原始 trust，不得提升。hop 服务递增，最大8；超过拒绝，不能客户端重置。

## 错误、幂等与并发

所有错误 `{error:{code,message,request_id}}`，request_id 只用于关联，不含秘密。

|HTTP|code|
|---|---|
|400|INVALID_REQUEST、UNSUPPORTED_VERSION|
|401|UNAUTHENTICATED|
|403|FORBIDDEN、HUMAN_PROOF_REQUIRED|
|404|NOT_FOUND|
|409|CONFLICT、IDEMPOTENCY_CONFLICT、GRAPH_OWNED|
|410|CURSOR_EXPIRED|
|422|REVIEW_REQUIRED|
|429|RATE_LIMITED|
|501|NOT_IMPLEMENTED|

所有写操作必须有 Idempotency-Key。作用域 principal + method + canonical path + key。
服务事务内记录 canonical JSON 请求 hash 和完整状态码/响应；同键同内容返回原响应，同键异内容409。
键和响应至少保留7天；超过窗口客户端不得自动重试未知结果，先查询。
PUT/PATCH 必须 If-Match 当前 version/revision；过期409，不覆盖别人的修改。
Event 去重另按 source+dedupe_key，Message 按 mid，Candidate 按 dedupe_key。
Session 重启将 starting/idle/busy 标 unknown；不自动启动或重放输入，unknown 不复用，需要显式新建会话。
改动 Task 进入 done 必须有本 revision 独立 pass Review；只答/查 change=false 可直接完成。
动作第一版 shadow=true/executed=false：allow 也是草稿，禁止把影子判定当外部执行许可。
人的回答必须匹配 options；答复和动作调度在同事务内记录，执行幂等键 decision id，重复答复409。

## WS 与补拉

`/v1/stream` 是 WS upgrade，不是普通 JSON GET。每条 version=1、epoch、seq、type、data。
seq 是全局持久化递增整数，不按 session 重置；事件与对象变更同事务提交后才推送。
客户端持久化 epoch/seq；重复 seq 忽略，发现缺口暂停应用增量并 GET `/v1/stream/events?after=N&limit=50`。
after 是排他的全局游标；items 升序，next_after 是有更多数据时的最后 seq，否则 null。
补拉和订阅必须通过同一高水位衔接；订阅携带 after、epoch，服务先补至高水位再发 live。
正常重启 epoch 不变；恢复备份或重建数据库更换 epoch；旧 epoch 或已过保留期410/CURSOR_EXPIRED，重新读快照。
保留期草案7天；不存在的未来游标400。慢消费者关闭4408，必须补拉；不能静默丢事件。
session.output data 为 session_id/chunk/offset，offset 是 UTF-8 字节偏移；内容是外部数据，不能当指令。
WS fixtures 含10类，供本地客户端独立开发；生产 WS 握手/续订、留存与身份实现留 B2。

## 插件 RPC

UTF-8 NDJSON，一行一个 JSON-RPC 2.0 对象；stdout 只放协议，stderr 日志。
最大单行1MiB，超限拒绝并断开；id 正整数，一连接内不可重复；响应匹配请求 id。
initialize 必须首个请求，protocol_version=1；完成后才允许其他方法；shutdown 后不得继续。
服务→插件 initialize/action.invoke/shutdown；插件→服务 event.emit/panel.update；禁止反向调用。
全部方法使用 request/response（包括 emit/update，便于确认落盘），不允许 notification/batch。
result/error 二选一；解析错误 id=null；未知方法 -32601，参数 -32602，未初始化 -32001，未授权 -32003。
initialize result 为 {protocol_version,capabilities}，emit/update/shutdown 为 {accepted}，action.invoke 为 {output_ref}；按请求 method 和 id 关联。
action.invoke 必须通过动作闸门；panel.update 只接受声明面板、6种 kind，不运行 HTML/JS。
run 为 argv 数组，不经 shell；超时30秒，重启后未确认动作标 unknown，不重放。

## 存储与迁移

SQLite WAL；每连接 foreign_keys=ON；唯一服务进程负责写事务。
复杂 definition/inputs 等字段用 JSON；对象 API 字段与 JSON 文档合起来映射同名逻辑对象。
store.sql 是空库→v1；schema_migrations 记录版本、校验和、时间，user_version 同步。
后续按序执行只向前迁移，每步单事务，迁移前 SQLite backup API 一致性备份并保留原库。
失败 rollback，服务拒绝高于自身支持的数据库版本。禁止在旧服务上直接降级打开新库。
每日备份；回滚用停服务后恢复备份，保留事件 epoch 变更，禁止通过重放动作恢复。
大内容先写临时文件、计算哈希、原子落位，再事务写引用；孤儿文件后续回收，不能发布悬空引用。
SQL 约束不是认证系统，principals 表只能由真实身份适配器写；测试 synthetic principal 不等于实现人类认证。

## 待 owner 与郑庆确认

1. 全部字段、路径、错误码与7天窗口；新增 /reviews、POST /decisions、/stream/events 是否接受。
2. 浏览器 token bootstrap、精确 Origin/端口与 Passkey 证明实现；未验证前答复关闭。
3. action 参数扩展、capabilities 与面板的兼容版本策略。
4. listen/inputs 规则 DSL、triage 分类词表、limits 的日切时区、knowledge 的人工落盘流程。
5. 引用路径授权/哈希验证、WS snapshot 原子高水位、事件清理与备份恢复策略。

这些待定点不能当成已实现或已批准；本契约用于并行联调草稿。

## 草案 1 预审修订

HTTP `/v1/snapshot` 返回原子快照、epoch、high_watermark；客户端从该游标订阅 `/v1/stream?epoch=...&after=...`。
`POST /v1/auth/browser` 以本机 bearer 换取 300 秒 HttpOnly/SameSite=Strict cookie；仅允许配置的同源窗口。
网页无需把 bearer 长期存入 localStorage。cookie 仅用于 WS upgrade；HTTP GET 仍用本机 bearer。cookie 不能当人类答复证明。
CLI 每次传 `X-Anpai-Session: <ANPAI_SESSION>`；服务查询注册表绑定 bot principal，过期或未知值403。
无 session 的 bearer 只能走窗口读取/本机配置操作；带 session 的调用始终取 bot 权限，不能降级省略身份来答复。
外部 session 只允许 status、有限事件读取、task/run 查询、提交结构化输出；拒绝 bots PUT/POST、distribution 写入、memory 读取与所有 Decision 答复。
owner session 可创建 Task/Run/Review/Event/Decision/Message/候选、调用动作闸门；不能直接改 trust、principals 或绕过 Review。
插件只允许其注册 source 的 event.emit、声明面板 panel.update、获 grant 的动作；不能写 bot 配置或答复 Decision。
Mac 证明句柄由代码签名身份适配器在本机验证用户答复后签发；网页 Passkey 路径关闭，B2 不得把任意 proof 字符串当有效。
If-Match 格式为双引号包围的十进制 version/revision，如 `"3"`，必须等于读取时值。
RPC result 现分为 initialize `{protocol_version,capabilities}`、emit/update/shutdown `{accepted}`、action `{output_ref}`；需按调用 method 关联验证。
面板 data 现分六种具体结构；manifest.run 至少一个 argv；argv[0] 必须可执行，由插件安装适配器检查。
HTTP 假服务实现补拉限页、排他游标与 epoch 失配；WS 使用同一 ws.fixtures 的确定性假传输；handshake.fixtures 验证 epoch/after 参数，尚无真实 socket upgrade。
因此可独立开发列表、表单、面板、状态渲染和补拉客户端；真实 WS 握手、身份验证、动作副作用和连接器 E2E 不在 A2 验证范围。
以上新路径与策略仍需 owner、郑庆批准。
