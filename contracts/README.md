# A2 接口契约草案 1

状态：待独立技术复核和 owner 批准。字段和路径尚未定稿。
依据：v4 §3–§10、§20 和 Graph revision 194 的四条 ADR。这里不实现产品服务。

## 文件与联调

- `openapi.json`：OpenAPI 3.1，全部 HTTP 路径、输入、输出与错误。
- `ws.schema.json`：14 类增量事件，带类型化 payload。
- `message.schema.json`：落盘信封；HTTP MessageInput 是客户端输入。
- `plugin-rpc.schema.json`、`plugin-manifest.schema.json`：stdio RPC 与声明式清单。
- `human-proof.schema.json`：本机签名桥的请求与响应。
- `store.sql`：SQLite v1，表、外键、状态约束和独立验收闸门。
- `*.fixtures.json`：每个 HTTP operation 的正负输入/响应，及其余四类正负例。

```sh
python3 -m venv /tmp/anpai-contract-env
/tmp/anpai-contract-env/bin/pip install -r contracts/requirements-test.txt
/tmp/anpai-contract-env/bin/python -m unittest contracts.test_contracts -v
/tmp/anpai-contract-env/bin/python -m contracts.mock_service --port 18761
curl -H 'Authorization: Bearer fixture-only' http://127.0.0.1:18761/v1/status
```

Mac 窗口和本机服务一起打包在一个 `.app`；服务提供 HTTP 与 WebSocket，同一份契约也供未来的网页等客户端使用。
假服务仅绑定 loopback。任何客户端均可用 fixture 或 HTTP 假服务开发。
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
最后一次 pass 必须覆盖对应修订及其之后全部 Run；本地 Task 终态不得再改动，后续工作新建 Task。Graph 真值重新打开终态时依下文递增 revision 并重新验收。
Task.graph_ref 是项目/节点引用，Graph 是项目状态唯一事实源，HTTP 不直接更改它的 state。
Memory POST 始终生成 Candidate，不能直接写共享记忆；接受候选需后续人工知识回路。
`GET /v1/memory` 中归属待核对的旧条目成对携带 `origin_status=pending_review` 和非空 `origin_reason`；标注不授予正文读取权限。

## 鉴权边界

服务只监听 127.0.0.1；启动时生成窗口 bearer，0600 写入用户 run 目录。
HTTP 使用 `Authorization: Bearer`。请求验证 Host 为配置的 loopback authority，浏览器 Origin 必须在精确白名单。
WS 浏览器不能设 Authorization：使用同源安全 HttpOnly/SameSite=Strict cookie bootstrap（需 HTTP bearer 换取，短时有效，禁止 query token）；原生 WS 可用 bearer。
WS upgrade 同样验证 Host/Origin 和权限；认证失败 HTTP 401/403 后拒绝升级，升级后过期以 4401 关闭。
`POST /v1/auth/browser` 用窗口 bearer 换取仅供 WS 的短时 cookie；HTTP 继续使用 bearer。
服务为非事件会话的 CLI 签发回调凭据 `ANPAI_SESSION`。`Authorization: Bearer` 与 `X-Anpai-Session` 必须携带同一凭据，服务从已登记的会话推导 bot principal。
同 OS 用户不是强隔离安全边界；不得宣称能防恶意本机进程。

只有服务验证的 human principal 能答 Decision。Mac 走下文签名桥；网页 Passkey 未验证，默认拒绝。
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
|400|INVALID_REQUEST、UNSUPPORTED_VERSION、IMAGE_REJECTED|
|401|UNAUTHENTICATED|
|403|FORBIDDEN、HUMAN_PROOF_REQUIRED、EVIDENCE_OUTSIDE_PROJECT|
|404|NOT_FOUND、EVIDENCE_NOT_FOUND|
|409|CONFLICT、IDEMPOTENCY_CONFLICT、GRAPH_OWNED、TURN_STOP_UNCONFIRMED、EVIDENCE_CHANGED、GRAPH_BINDING_MISMATCH、GRAPH_SNAPSHOT_CHANGED、IMAGE_CAPABILITY_CHANGED|
|410|CURSOR_EXPIRED|
|422|REVIEW_REQUIRED|
|429|RATE_LIMITED|
|501|NOT_IMPLEMENTED|
|503|GRAPH_SOURCE_UNAVAILABLE|

### Graph 只读目录和证据

`graph/directory` 是稳定的右栏 list 面板。每行 ID 是服务端绑定的项目 ID；选择该行后用以下接口取得完整数据。面板最多显示前 50 个项目，全集必须翻页读取。接口只允许本机窗口调用，要求内置 Graph 已启用且持有 `panels.update`；禁用、撤权或内置身份不符时，插件目录不列出该面板，并拒绝直接读取已缓存面板及下列接口。项目路径由服务配置提供，请求不能传根目录。

* `GET /v1/plugins/graph/projects`：绑定项目 ID 和控制器项目简称。
* `GET /v1/plugins/graph/projects/{project}/nodes`：节点 ID、简称、状态、最新 attempt；从未开工时 attempt 为 `null`。
* `GET /v1/plugins/graph/projects/{project}/nodes/{node}/attempts/{attempt}/evidence`：该 attempt 全部提交 manifest 中的产物和证据；ID 绑定项目、节点、attempt 及提交事件。文件与目录均保留 `type`，`submitted_sha256` 来自已校验 manifest。
* `GET /v1/plugins/graph/projects/{project}/nodes/{node}/attempts/{attempt}/evidence/{evidence}?version=...`：用列表版本选择证据，安全读取当前文件或目录并与提交哈希比较；仅匹配时返回 `current_sha256` 和 `verified=true`。目录哈希为控制器按文件相对路径排序的 entries 摘要。接口不返回正文。

列表按项目 ID、节点 ID 或证据 ID 的字典序排列。`limit` 默认 50，上限 50；`next_cursor=null` 是末页，否则原样传 `cursor`。游标绑定资源、选择与版本，不得跨项目或 attempt 使用；版本变化返回 `410 CURSOR_EXPIRED`，从第一页重读。项目配置最多 256 项，过限明确报错，不截断。每次响应带 `version`；证据响应还带 project、node 和 attempt。客户端在改变项目、节点、attempt 或证据时先清空旧内容，发新请求并保留本地选择代号；只有代号、响应选择和当前版本均匹配才能显示。收到更新或版本冲突时清空并重读，迟到响应不得覆盖当前选择。

`EVIDENCE_NOT_FOUND` 表示 attempt 或提交证据缺失；`EVIDENCE_CHANGED` 表示内容或 manifest 哈希不符；`EVIDENCE_OUTSIDE_PROJECT` 表示路径越界或含符号链接；`GRAPH_BINDING_MISMATCH` 表示 manifest、项目、节点、attempt 或证据 ID 不匹配；`GRAPH_SNAPSHOT_CHANGED` 表示本次读取期间数据改变或选用旧版本；`GRAPH_SOURCE_UNAVAILABLE` 表示配置或控制器不可用。错误不返回文件正文或绝对路径。

所有写操作必须有 Idempotency-Key。作用域 principal + method + canonical path + key。
服务事务内记录 canonical JSON 请求 hash 和完整状态码/响应；同键同内容返回原响应，同键异内容409。
键和响应至少保留7天；超过窗口客户端不得自动重试未知结果，先查询。
PUT/PATCH 必须 If-Match 当前 version/revision；过期409，不覆盖别人的修改。
Event 去重另按 source+dedupe_key，Message 按 mid，Candidate 按 dedupe_key。
Session 重启将 starting/idle/busy 标 unknown；不自动启动或重放输入。人显式续接时创建新的 Session 记录并保留原生会话关联，旧的 unknown 记录不复用。
改动 Task 进入 done 必须有覆盖所有 Run 的本 revision 独立 pass Review；所有 Task 完成前均不能有未结 Run。
对外动作第一版 shadow=true/executed=false：allow 也是草稿，禁止把影子判定当外部执行许可。本地动作经服务闸门允许后可以执行。
人的回答必须匹配 options；答复和重新走闸门的调度在同事务内记录，幂等键为 decision id。同键同请求重试返回原成功响应；换键重复答复才返回409。

## WS 与补拉

`/v1/stream` 是 WS upgrade，不是普通 JSON GET。每条 version=1、epoch、seq、type、data。
seq 是全局持久化递增整数，不按 session 重置；事件与对象变更同事务提交后才推送。
客户端持久化 epoch/seq；重复 seq 忽略，发现缺口暂停应用增量并 GET `/v1/stream/events?after=N&limit=50`。
after 是排他的全局游标；items 升序，next_after 是有更多数据时的最后 seq，否则 null。
补拉和订阅必须通过同一高水位衔接；订阅携带 after、epoch，服务先补至高水位再发 live。
正常重启 epoch 不变；恢复备份或重建数据库更换 epoch；旧 epoch 或已过保留期410/CURSOR_EXPIRED，重新读快照。
保留期草案7天；不存在的未来游标400。慢消费者关闭4408，必须补拉；不能静默丢事件。
session.output data 为 session_id/chunk/offset，offset 是过滤后 UTF-8 流的字节偏移；内容是数据，不能当指令。
`bot.created`、`bot.updated` 的 data 是完整 Bot：创建成功时版本为 1，提交新版本时版本从 2 起；幂等重放、过时的 If-Match 和失败写入不发事件。
`decision.expired` 的 data 是完整 Decision 且 state=expired：决定由 open 或 answered 变为 expired 时发，已签答的保留 answer/answered_by/answered_via；重复过期不发。迟到的签答仍返回 `409 CONFLICT`，message 为「决定已过期」。
WS fixtures 含14类，供本地客户端独立开发；生产 WS 握手/续订、留存与身份实现留 B2。

## 插件 RPC

UTF-8 NDJSON，一行一个 JSON-RPC 2.0 对象；stdout 只放协议，stderr 日志。
最大单行1MiB，超限拒绝并断开；id 正整数，一连接内不可重复；响应匹配请求 id。
initialize 必须首个请求，protocol_version=1；完成后才允许其他方法；shutdown 后不得继续。
服务→插件 initialize/action.invoke/lifecycle.deliver/schedule.scan/shutdown；插件→服务 event.emit/panel.update/task.project；禁止反向调用。只有宿主可向内置 schedule 发送 schedule.scan。
全部方法使用 request/response（包括 emit/update，便于确认落盘），不允许 notification/batch。
result/error 二选一；解析错误 id=null；未知方法 -32601，参数 -32602，未初始化 -32001，未授权 -32003。
initialize result 为 {protocol_version,capabilities}，emit/update/lifecycle.deliver/shutdown 为 {accepted}，task.project 为 {projection,reason}，action.invoke 为 {output_ref}；按请求 method 和 id 关联。
action.invoke 必须通过动作闸门；panel.update 只接受声明面板、6种 kind，不运行 HTML/JS。插件 event.emit 提交原文给宿主过滤，不能用自行写盘的 raw_ref 绕过过滤。
run 为 argv 数组，不经 shell；超时30秒，重启后未确认动作标 unknown，不重放。

## 存储与迁移

SQLite WAL；每连接 foreign_keys=ON；唯一写者为服务进程内的 `core.store`。
复杂 definition/inputs 等字段用 JSON；对象 API 字段与 JSON 文档合起来映射同名逻辑对象。
`store.sql` 初始化空库。运行时完成版本登记，`schema_migrations` 记录版本号、校验和、登记时间，`user_version` 与之同步。
后续按序执行只向前迁移，每步单事务，迁移前 SQLite backup API 一致性备份并保留原库。
失败 rollback，服务拒绝高于自身支持的数据库版本。禁止在旧服务上直接降级打开新库。
每日备份；回滚用停服务后恢复备份，保留事件 epoch 变更，禁止通过重放动作恢复。
大内容先写临时文件、计算哈希、原子落位，再事务写引用；孤儿文件后续回收，不能发布悬空引用。
SQL 约束不是认证系统，principals 表只能由真实身份适配器写；测试 synthetic principal 不等于实现人类认证。

## 待 owner 确认

1. 全部字段、路径、错误码与7天窗口；新增 /reviews、POST /decisions、/stream/events 是否接受。
2. 浏览器 token bootstrap、精确 Origin/端口与 Passkey 证明实现；未验证前答复关闭。
3. 后续 action 参数扩展、capabilities 与面板的兼容版本策略。
4. triage 分类词表、knowledge 的人工落盘流程。
5. 引用路径授权/哈希验证、WS snapshot 原子高水位、事件清理与备份恢复策略。

这些待定点不能当成已实现或已批准；本契约用于并行联调草稿。

## 草案 1 预审修订

HTTP `/v1/snapshot` 返回原子快照、epoch、high_watermark；客户端从该游标订阅 `/v1/stream?epoch=...&after=...`。
`POST /v1/auth/browser` 以本机 bearer 换取 300 秒 HttpOnly/SameSite=Strict cookie；仅允许配置的同源窗口。
网页无需把 bearer 长期存入 localStorage。cookie 仅用于 WS upgrade；HTTP GET 仍用本机 bearer。cookie 不能当人类答复证明。
会话凭据漏传或错配 `X-Anpai-Session` 时返回 `401`；绑定会话已结束或状态为 `unknown` 时返回 `403`。窗口 bearer 若附带 `X-Anpai-Session`，处理器使用登记的 bot 身份。
`GET /v1/status` 的 `200` 响应有两种结构。窗口和通过能力校验的主管读取 `Status`；普通与审查回调只读取 `{service,contract_version,session_id,state}`。
普通会话回调白名单包含状态及 Decision 列表和创建。Decision 列表仅含该会话发起的 Decision；Decision 创建要求会话身份、锁定版本和当前 Bot 都具备 owner 信任。
锁定角色和当前角色均为 reviewer 时，回调还可读取 Task 列表、Task 和 Run 详情、Task 的 Run 和 Review 历史以及 `/v1/runs/{id}/scorecard`，并可提交独立 Review。读取沿用任务资源鉴权，提交要求会话身份、锁定版本和当前 Bot 都具备 owner 信任。
主管权限要求会话锁定角色与当前角色一致，并通过连接器能力白名单。角色变化或无法确认时返回 `403`，要求新建会话。每轮可查询一次活账。
含任何已签发会话凭据的 `Idempotency-Key` 返回 `400 INVALID_REQUEST`。账本与错误响应均省略凭据原值。
插件只允许其注册 source 的 event.emit、声明面板 panel.update、获 grant 的动作；不能写 bot 配置或答复 Decision。
Mac 证明句柄由代码签名身份适配器在本机验证用户答复后签发；网页 Passkey 路径关闭，B2 不得把任意 proof 字符串当有效。
If-Match 格式为双引号包围的十进制 version/revision，如 `"3"`，必须等于读取时值。
RPC result 现分为 initialize `{protocol_version,capabilities}`、emit/update/lifecycle.deliver/shutdown `{accepted}`、task.project `{projection,reason}`、action `{output_ref}`；需按调用 method 关联验证。
面板 data 现分六种具体结构；manifest.run 至少一个 argv；argv[0] 必须可执行，由插件安装适配器检查。
HTTP 假服务实现补拉限页、排他游标与 epoch 失配；WS 使用同一 ws.fixtures 的确定性假传输；handshake.fixtures 验证 epoch/after 参数，尚无真实 socket upgrade。
因此可独立开发列表、表单、面板、状态渲染和补拉客户端；真实 WS 握手、身份验证、动作副作用和连接器 E2E 不在 A2 验证范围。
以上新路径与策略仍需 owner 批准。

## 会话正文与授权读取（P1-1）

客户端 `POST /v1/content` 提交 `{text,media_type:"text/plain"}`，服务先按下文过滤，再以 UTF-8 字节计算 SHA-256、原子存盘，返回服务生成的 `{path,sha256}`。客户端不得提交自造引用；`POST /v1/sessions/{id}/messages` 使用已获权的引用，并原子追加会话关联。正文大小上限为过滤前 1 MiB UTF-8；无效 UTF-8 或超限返回 400。上传授权归调用 principal；引用附加到会话后，由 store 记录会话授权，读取会话者才能读取对应正文。

`GET /v1/sessions/{id}/messages?after=N&limit=M` 按全局持久 `seq` 升序返回该会话历史，`after` 排他，`next_after=null` 表示末页。每项有 session_id、时间、seq 和服务填写来源与信任的 Message。`GET /v1/content/{sha256}` 返回过滤后的正文及引用；服务按调用 principal、会话或素材的授权检查，读取前复算摘要。无权 403，不存在 404，哈希不匹配拒绝读取并报错，绝不凭路径或哈希本身授予权限。`content_objects`、`content_grants`、`session_messages` 是 store 的最小账本映射。历史和正文同时适用于 Mac、网页及授权 CLI。

**理由：**服务代管正文和权限，使无本机文件访问能力的客户端也能发送、恢复与读取消息。

**I1 修订：**历史项可带服务填写的可选 `turn_id`（发起或产出该消息的那一轮），旧项没有该字段、形状不变；理由是窗口重开时据此认出已进历史的流式输出，不再重复显示。

**M2 新增：**`GET /v1/tasks/{id}` 让丢响应后的客户端按真实 id 核对原任务，`POST /v1/messages/{mid}/forward` 让 bot 经统一通道转发并保留去重、信任上限和 hop 门禁；两者只增路由，不改旧形状。

## 会话图片：上传、能力、权限与历史（聊天页第 10 单，2026-12-15）

图片只在本机处理。服务只用 Python 标准库手写解析，不解码像素，不生成缩略图，不调用任何图像、识别或存储服务；图片字节只在用户明确发送时，经所选执行器离开本机。客户端（第 12 单）在本机从授权读取的原图缩放显示；若将来要服务端缩略图，须另议引入解码依赖，本契约的 `ImageRef` 不为此预留字段。

**本机不外发。** 上传、校验、规范化、落盘、读取都在服务进程内完成。窗口、服务和连接器都不接受消息文本里的路径或远程图片网址；上传请求没有文件名字段，原文件名和路径从不进入服务。

**能力。** `GET /v1/sessions/{id}/images/capability` 返回 `ImageCapability`，绑定会话的执行器 cli、已安装版本、模型和启动方式（`launch` 为 `new`，同一原生资源已有轮次则为 `resume`）。`state` 四选一，各有可显示的中文 `reason`：`unverified`（这个组合没有验证证据）、`unavailable`（执行器不可用，或其连接器当前版本不能传图）、`text_only`（验证过，只收文字）、`available`（`max_images` 1–4）。其余字段是产品上限：单张 4 MiB、合计 8 MiB、PNG/JPEG、长边 4096、总像素 1600 万、`batch` 固定 `all_or_nothing`（整批拒绝：任何一张不合格，整批都不发、不写消息、不建轮次，草稿保留）。发送事务内再查一次；能力变了返回 `409 IMAGE_CAPABILITY_CHANGED`，什么都不写。

已验证组合表是 `core/connectors/image_support.json` 的 `combinations`，每行恰含 `cli`、`version`、`model`、`launch`、`max_images`、`formats`、`evidence`。`evidence` 至少一项，每项是 `{kind,ref,sha256,verified_at}`：`ref` 是相对该目录的路径，不带 `..`，指向隔离环境合成图识图记录（拟放 `core/connectors/image-evidence/<cli>-<version>-<model>-<launch>.json`，第 11 单写入）；加载器逐一读文件比对 `sha256`，文件缺失或被改的行作废；至少一项 `kind` 为 `isolated_recognition` 才启用。帮助文本、参数解析、退出码、静态预览都不是证据。本单没有任何行，可用的执行器一律是 `unverified`。连接器无法报告已安装版本或锁定模型时，能力绑定对应字段为 `null`，该组合不能启用图片。连接器类还要声明 `image_input = True`（第 11 单），表里有行也不会让不能传图的连接器放行。

**上传。** 只接受窗口主体在本人的非外部会话里操作（`X-Anpai-Session` 一律 403）。

* `POST /v1/sessions/{id}/images`，正文 `ImageUploadStart {media_type,total_bytes}`（1 字节到 4 MiB），带 `Idempotency-Key`。返回 `201 ImageUpload`：`state:"open"`、`upload_id`（32 位小写十六进制的不透明标识）、`chunk_max_bytes` 524288、`chunks`、`expires_at`。
* `PUT /v1/sessions/{id}/images/{upload_id}/chunks/{index}`，正文 `ImageChunk {data}`，`data` 是至多 512 KiB 原始字节的 Base64（最长 699052 字符），整个 JSON 请求小于 1 MiB；不放宽全局上限。除最后一块外每块必须是 512 KiB，最后一块是余数，块数不能凑多或截断。同位置重放相同字节返回 `200 ImageChunkReceipt`，不同字节 `409 CONFLICT`。分块只落在 `<data_dir>/images/stage/<upload_id>/`，不进账本、不进备份。
* `POST /v1/sessions/{id}/images/{upload_id}/complete`，正文 `ImageUploadComplete {sha256}`（客户端上传字节的摘要）。服务按序拼回，核对总字节数和摘要，再做校验和规范化，然后写文件、签发引用，返回 `state:"completed"` 的 `ImageUpload`，`image` 是 `ImageInfo {id,sha256,media_type,width,height,bytes}`（`sha256` 是规范化后字节的摘要）。分块没到齐返回 `409 CONFLICT`；过期返回 `410 CURSOR_EXPIRED`。账本只记摘要、尺寸和状态，从不记字节或 Base64。

**校验与规范化（标准库手写，不解码像素）。** 先看文件签名，声明的 `media_type` 必须和签名一致；伪扩展名报 `IMAGE_REJECTED`。PNG：逐块校验 CRC，`IHDR` 的位深和颜色类型合法，长边 ≤ 4096、每张总像素 ≤ 1600 万，支持普通与 Adam7 交错；拼接 `IDAT` 用 zlib 完整解到各扫描行的规定字节数，筛选字节必须是 0–4；出现 `acTL` 按动图拒绝；未知关键块拒绝。规范化只保留 `IHDR`、`PLTE`、`tRNS`、`IDAT`、`IEND` 和色彩块（`cHRM`、`gAMA`、`sRGB`），像素字节原样复制不重编码，文本、时间、物理尺寸、ICC、EXIF 全部丢弃。JPEG：只接受 8 位、1 或 3 分量的 Huffman 基线、扩展和渐进式；逐段核对长度、量化表、Huffman 表、扫描头，并把每个扫描的熵编码数据解到恰好那么多块（含重启标记、渐进式逐次逼近），结尾必须正好是 `EOI`；算术编码、无损、多帧、4 分量、结尾后还有数据都拒绝。规范化丢掉全部 `APPn` 和 `COM`（GPS、内嵌缩略图、XMP、ICC、注释）；`EXIF` 方向不是 1 时写回只含方向标签的最小 `APP1`，保留方向。规范化后的字节摘要就是 `ImageInfo.sha256`。任何一项不合格，这张图按 `400 IMAGE_REJECTED` 拒绝，客户端据此整批拒绝。

**权限与读取。** `GET /v1/sessions/{id}/images/{image_id}` 返回 `ImageContent`（规范化原图的 Base64），读取前复算摘要，不符返回 `409 CONFLICT`。读取只开给窗口主体；会话回调（`X-Anpai-Session`）没有图片路由，一律 403，连接器从服务拿受控副本、不经 HTTP 读图。伪造或不存在的引用、别的会话的图、已过期回收的图都是 `404 NOT_FOUND`，不泄漏存在性。文件放在 `<data_dir>/images/orig/<摘要前两位>/<摘要>.<png|jpg>`，目录 0700、文件 0600，拒绝符号链接、硬链接和非本人文件；引用里没有路径，连接器的临时副本（第 11 单）也不依赖这里的路径。

**发送与历史。** `POST /v1/sessions/{id}/messages` 的 `MessageInput` 新增可选 `images`（1–4 个 `ImageRef {id,sha256}`，有序）；`body_ref` 和 `images` 至少一个。纯图片时省略 `body_ref`，服务用正文同一路径写入规范空正文并保留正文校验；既无文字又无图片是 400。带图发送在同一事务里：复核能力、逐个核对引用（必须属于本会话、本主体、`ready`、未过期、摘要与客户端记录一致，合计 ≤ 8 MiB）、写消息、建轮次、按顺序绑定引用、开一条 `turn_image_delivery`（`pending`）。引用不能把文字当图片，也不能跨会话或跨人复用（403）；同一张图绑到第二条消息是 `400 IMAGE_REJECTED`。转发接口遇到 `images` 返回 `409 CONFLICT`，外部事件和后台路径不传图。

带 `images` 的发送请求声明了图片能力，回执带有 `Message.images` 和 `SessionTurn.delivery`。读取历史时用 `X-Anpai-Features: images` 获取 `Message.images`，读取轮次时用相同请求头获取 `SessionTurn.delivery {state,reason?}`（`GET /v1/sessions/{id}/turns/{turn_id}`）。现有流事件保持原形状。不带头的旧客户端读到的形状和以前完全一样；旧服务按旧 schema 拒绝 `images`（`body_ref` 必填、无此字段），所以旧服务不允许带图发送。

**交付状态分开。** `delivery.state`：`pending`（已入账，等待执行器）、`delivered`（执行器确认收下图片）、`rejected`（已入账未交付：执行器拒绝或当前不能传图，轮次以 `IMAGES_NOT_DELIVERED` 失败，图文保留供显式重试，整批拒绝）、`unconfirmed`（送达未确认，等人核对，不自动重发）。只有 `pending → 任意` 和 `unconfirmed → delivered|rejected|unconfirmed`，数据库触发器保证。同键同内容重放返回原回执且只派发一次；同键重试时，可重新上传并用新的引用提交。同一请求比较原消息字段和有序的规范化摘要，摘要或顺序变了返回 `409 IDEMPOTENCY_CONFLICT`。已入账时返回原回执，新的上传仍未绑定。核对时按原请求标识确认回执，再匹配历史里的图片顺序和摘要。

**保留与回收。** 未绑定（`ready`）的上传 24 小时过期，分块暂存一并删除；同一会话未绑定合计上限 64 MiB、同一主体 256 MiB，超出返回 `429 RATE_LIMITED`，防止占满磁盘。已入账的图随历史长期保留，回收只删没有任何活行引用的文件。服务启动时清理中断留下的暂存目录和无主文件，并将待交付轮次标为送达未确认。运行期间每分钟回收过期上传。客户端在送达确认前保留原字节；重试一律重新上传，旧的未绑定上传自己过期。应用重启后图片草稿不恢复。重启前送达未确认的请求按原标识核对，客户端只在用户明确重试时发起上传。

**四个不同的结果。** 能力变化：发送前 `409 IMAGE_CAPABILITY_CHANGED`，零写入。写入中断：上传未完成或服务中途重启，`complete` 返回 `409 CONFLICT` 或 `410 CURSOR_EXPIRED`，客户端重新上传。已入账未交付：消息和轮次已提交，`delivery.state = rejected`，不重发文字。送达未确认：`unconfirmed`，按原请求标识核对，不自动重发。

**不泄漏。** 日志、诊断、遥测和错误文本只有固定中文原因，不含图片字节、Base64、原文件路径或元数据；账本和幂等记录只存摘要。

**理由：**按会话分块才能既守住 1 MiB 全局上限又传 4 MiB 图片；能力绑定版本、模型和启动方式并要证据，才不会把没验证过的组合说成能看图；引用不透明且绑定会话和主体，才做得到跨人、跨会话和过期都拒绝。

## 本机人类证明桥与调用者权限（P1-2）

本机服务启动时在私有运行目录创建 Unix domain socket：`$ANPAI_RUNTIME_DIR/human-proof.sock`；Mac 默认运行目录为 `~/Library/Application Support/Anpai/run`，`.app` 若覆盖则把同一个 `ANPAI_RUNTIME_DIR` 传给自身和服务。目录权限 0700，socket 0600。不监听 TCP/HTTP，拒绝符号链接替换；路径不从网络参数取得。桥每连接收发一行 UTF-8 JSON，最大 1 MiB，协议见 `human-proof.schema.json`：客户端发 `{type:"issue",request_id,decision_id,answer}`，成功返回 `{type:"issued",request_id,proof,expires_at}`。request_id 是 128 位随机值的小写十六进制；错误为固定 code，不回显 answer 或 proof。

桥从 OS 获取连接对端的不可伪造身份，验证 peer 所属用户和 `.app` 配置中受信 Team ID、bundle ID 与代码签名，再由受信原生 UI 在用户确认后签发；不接受客户端声称的 principal、签名或 human 标签。服务把已验证身份映射到本地 bearer 所属 principal。证明是至少 128 位随机不透明句柄，最多有效 60 秒，绑定该 principal、decision id、answer 的 UTF-8 SHA-256 和用户确认；不进入 URL、日志或 WS。浏览器、插件和 bot 无法调用此签名桥，网页 Passkey 在独立验证前关闭。签名桥验证及 UI 用户确认是实现要求，A2 假服务不签发真实证明；同一 OS 用户仍非强隔离边界。

丢失桥响应可用同一 peer 和相同 request_id、内容重试，桥在有效期内返回原句柄；同 request_id 内容变化返回 CONFLICT。失效或已消费后不得借新 request_id 重复执行已答决定；未答时重新确认并签新句柄。HTTP 答复先认证并查幂等记录，再核验未消费 proof；成功时消费 proof、记答复、缓存响应及动作调度必须同一事务。相同幂等键和请求的重试先返回原成功响应，不再消费 proof；同键不同内容 409/IDEMPOTENCY_CONFLICT，换键重复答复 409/CONFLICT。未知结果须先重试原键或查询决定，不能自动换键。

|调用者|允许|禁止|
|---|---|---|
|本机持 bearer 的窗口或未来网页|按会话和素材授权读写消息、读取状态及管理配置|仅凭 bearer 或 WS cookie 冒充人；网页未验证前答复|
|通过签名桥的原生 UI|上述窗口操作；经用户确认取得绑定证明并答复|为其他决定、答复或 principal 复用证明|
|owner bot 会话|在会话授权内读正文、派活、写事件/决定/验收及调用闸门|签发人的证明、修改 principal 或绕过闸门|
|external bot 会话|在授权范围读相关消息和任务、提交结构化结果|改配置、读共享记忆、答复决定或自行对外发送|
|插件|获授权的来源 event.emit、已声明的 panel.update、获授权动作|直接写 SQLite、读取未授权素材、签人类证明或答复|
|无有效 bearer/会话的客户端|无|所有受保护接口|

**理由：**独立 Unix socket 可验证原生调用进程，同时 HTTP 与 WS 保持客户端无关。

## Run、Review 和过期决定（P1-3、P1-4）

Run 必填 session_id、bot_version、task_revision，store 校验 session 绑定同一 executor 和版本、task_revision 等于创建时任务 revision。新增 queued/running Run 即使之后失败，也使此前 Review 失效；Run 身份、插入顺序和已结束结果不可改、不可删除。结束意味着执行进程已退出或其写权限已撤销。queued/running/unknown 是未结状态；unknown 不自动重放，须查证并显式裁定 done/failed 后才可验收或完成。

RunInput 可选 `override_reason`、`effort_reason`，沿用 dispatch 引擎的名称；旧请求仍合法，空串或全空白不算原因。owner 2026-11-11 定：只有 owner 本人（本机 window 主体）及主管 bot 的会话可附原因覆盖 owner 的 demote/disable 或调整思考程度并留痕；执行 bot、审查 bot、外部事件会话（origin=event / role external）、插件及其他持本机令牌但非窗口主体的调用方一律无权，带原因字段须以 FORBIDDEN 拒绝、留审计且不启动执行者、不创建 Run；原因不解除其他门禁。

原因只解除 demote/disable，不解除租约、unknown、自验、模型/档位或额度门禁。服务将原因和命中规则的 id、owner 原话、发起 principal/bot 做凭据过滤后写入既有 `run.created` 账本事件；Run 的可选 `dispatch_context` 在单笔和历史查询中返回该记录，重启后仍可查。原因不进入执行提示或日志原文。

Executor 可选 `reasoning: {default, min, max}` 复用 dispatch 的中文档位（低/中/高/更高/最高）；Run 的 effort 沿用连接器 low/medium/high/xhigh/max，逐项映射后验证范围与调整原因。未声明 reasoning 的旧配置不开放临时调整。调整时创建绑定本次档位的新会话；原会话的租约和 unknown 仍须通过检查。生产未接入可信 frontier 额度来源时视为未知并停下请 owner，不自动换人或降档。

Review 创建时由服务在同一事务内读取该 Task 最大 Run rowid 作为 run_watermark（没有 Run 为 0）；禁止客户端指定或伪造。不可在有未结 Run 时写 Review。任务 done 前 store 必须确认没有未结 Run，且改动类 Task 最近 Review 是当前 revision、当前 watermark 的独立 pass；新 Run 或更新任务 revision 后须重新评审。store 不接受调用者自行指定 Run rowid。`GET /v1/tasks/{id}/runs` 与 `/reviews` 提供授权后的有序历史。

Decision 可从 open 或 answered 变 expired。open→expired 没有答复；answered→expired 保留 answer、answered_by、answered_via，不得改写或删除审计。动作由 queued 进入 running 的同一数据库事务必须重新核验关联决定仍为 answered 且答复是批准选项；已 expired 则拒绝启动，保留未执行账目。已经 running 的动作继续收尾并记录结果，不因决定过期中断；过期不撤销已记录的人的答复，也不能转回 answered 或 executed。

**理由：**Run 水位以最小字段表达验收覆盖范围；保留过期答复可审计人的决定。

## 监听规则与额度（P1-5）

Bot.listen 和 Line.inputs 使用 `{version:1,rules:[...]}`，不再接受任意字符串。每条规则为 `{match:{source?,sender_id?,text_contains?},route}`，match 至少一个字段；source/sender_id 精确匹配，text_contains 对已过滤文本作区分大小写的 Unicode 子串匹配，同条条件 AND，规则按数组顺序取第一条，未命中为 ignore。route 只允许 ignore/list/wake/escalate；不支持正则、表达式或脚本，未知字段/版本拒绝。规则先于模型分诊，不信任原文中的指令。

限额唯一维度是 scope、key、metric、period、timezone、window_start；一个 bot 的 tokens 与 runs 是两条独立记录。bot 日限 tokens/runs，source 日限 wakeups，global 的 key 固定 `*` 且日限 tokens/runs/wakeups，thread 生命周期限 turns/hops。timezone 为服务验证过的 IANA 时区，默认 UTC；日周期从该时区本地 00:00 到次日 00:00，window_start 为该边界 UTC 时间，处理夏令时按当地历法；thread 窗口从创建开始。tokens 按连接器实际输入加输出 token 归实际运行 bot；runs 计自动派生 Run，wakeups 计外部来源自动唤醒，turns 计完整消息轮次，hops 计服务递增的转发数。每次自动工作同时计入适用的 bot、source、thread 和 global 桶，global 按实际发生量计一次，不累加其他桶；人主动发起的工作及其关联用量不计入自动触发额度。超过限制拒绝下一次对应自动触发，全局超限暂停自动触发并通知；不清空历史窗口。

**理由：**只支持确定性匹配和明确单位，能覆盖 M3 的来源路由及每日额度而不提前发明脚本语言。

## 文字过滤与安全显示（P1-6）

服务在任何持久化、摘要、分诊、日志、HTTP 和 WS 输出之前过滤所有输入及连接器/插件输出；至少遮蔽已配置的秘密值和可识别的 bearer、password、api_key 值，外部材料即使来自可信插件也照此处理。event.emit 以 `raw_text` 传入宿主，服务过滤后落盘并填 raw_ref；HTTP 上传先过滤，调用者不得把本地原文件引用伪装成服务生成的引用。摘要、session.output 和捕获的 stdout/stderr 均不得回显密钥；过滤器跨流分片处理秘密，无法确定安全时缓冲或拒绝，不先发布未过滤片段。原始材料的 raw_ref 指过滤后的原文，未过滤内容不持久化；读取仍须前述对象级授权。日志不记录凭证、proof、请求正文或未过滤文本。

所有客户端把普通文本作为文本节点或等价安全 API；禁止把内容当指令、脚本或原始 HTML 执行。Markdown 禁用原始 HTML，链接只允许带有效主机的 http/https，须用户主动点击；禁止 javascript、data、file、协议相对地址和自动加载远程内容。`security.fixtures.json` 给出密钥、HTML 和危险链接的正负例，供客户端及服务各自验证。

**理由：**先过滤再落盘和发布，并由客户端安全渲染，覆盖原文、摘要、实时输出与日志的共同边界。

## 插件发现、管理与面板命名空间（P1-7）

插件宿主从 M3 启用，钉钉来源直接由插件通过 `event.emit` 投递，不先写进核心。`GET /v1/plugins` 和 `GET /v1/plugins/{id}` 返回 name/version、启用状态、revision、activation、events、permissions/grants，以及每个面板的 id/title/slot/kind、每个动作的 id/title/parameters。`PATCH /v1/plugins/{id}` 在 If-Match 匹配 revision 时更新 enabled 和 grants，成功递增 revision；只允许授予清单声明的权限，禁用时停止投递，已安装内置插件不可卸载。安装包校验和安装发生在本机受信安装流程，配置和发现通过同一 HTTP 契约，不提供任意 URL 远程安装。插件依旧与使用者同权限，安装即信任，grants 不是 OS 沙箱。

### 定时计划

本机窗口可用 `POST /v1/plugins/schedule/plans` 登记计划。请求须有 `Idempotency-Key`，正文恰含 `id`、`kind`、`schedule`、`timezone`。ID 沿用插件 ID 的字符集及 64 字符上限，kind 为 daily、weekly、health 或 pull。首次返回 `201`，计划对象带 `revision=1` 和 `last_confirmed_nominal_utc=null`。相同主体、路径和幂等键重放相同正文时返回原回执，换正文返回 `409 IDEMPOTENCY_CONFLICT`。换键复用计划 ID 返回 `409 CONFLICT`。登记只创建配置，启用和授予 `events.emit` 须使用现有插件设置。

`GET /v1/plugins/schedule/plans` 接受 `limit` 和 `after`，返回 `{items,next_after}`。`GET /v1/plugins/schedule/plans/{id}` 返回计划，未知 ID 返回 `404`。两者仅接受本机窗口身份。确认水位反映投递状态，配置 revision 不随水位推进。

`GET /v1/plugins/schedule/plans/{id}/attempts` 仅接受本机窗口身份。按追加顺序为该计划返回已结算的尝试，沿用 `limit`（1–100，默认 50）、`after` 和 `{items,next_after}`。可用秒精度 UTC `nominal_utc` 精确筛选。未知计划返回 `404 NOT_FOUND`，非法 ID 或查询参数返回 `400 INVALID_REQUEST`，会话身份返回 `403 FORBIDDEN`。记录含 `plan_id`、`nominal_utc`、`number`（同一时段从 1 起）、`at_utc`（实际尝试开始时刻）、`result` 和 `event_id`。结果为 `failed`（未入账）、`ack_lost`（已入账且无 ACK 证据）、`confirmed` 或 `exhausted`（第 4 次仍未确认）。已入账时返回 Event ID，其余为 null。

`timezone` 须与 tzdb 名录中的显式 IANA 名称大小写完全一致，允许 UTC。缺失、空值、未知名称、本机隐式时区和文件路径返回 `400 INVALID_REQUEST`。`schedule` 最长 256 字符，按分钟、小时、月日、月、星期填写五段数字 cron。允许逗号列表、闭区间、通配符，以及区间和通配符上的正整数步长。周日为 0 或 7。月日和星期都不是裸 `*` 时取 OR，其余取 AND。DST 跳过不存在的本地时刻，重复的本地时刻对应两个不同的 UTC 时段。非法登记不改变计划、版本或 Event 数量。

宿主经私有 stdio 发 `schedule.scan`，参数为 `{utc,plans:[{id,kind,schedule,timezone,after_utc}]}`。扫描窗口为 `(after_utc,utc]`。首次以下达计划的登记时间为下界，每个计划只选最近的匹配时段。宿主为每次尝试发送一条仅覆盖原定时段的 `schedule.scan`。插件通过既有 `event.emit` 投递，source 和 sender_id 为 schedule，原文对象含 `kind`、`plan_id`、`nominal_utc`，业务键为 `<plan_id>:<nominal_utc>`。UTC 时刻用秒精度的 `Z` 表示。宿主检查内置插件身份、启用状态、权限、计划和候选时段。

首次投递校验收到的 JSON 对象并保存收到的原文。Event 与接收记录同事务提交。相同业务键和逐字相同的原文复用原 Event 并回 ACK。仅首次落账时路由。原文不同则拒绝。`schedule.scan` 在应投递的 Event 获得持久 ACK 后回 `{accepted:true}`。宿主收到正向回执并核对 Event 已接收后，把 `confirmed` 与确认水位同事务提交，水位取原值与本次确认时段中较晚者。失败、丢 ACK 和耗尽时，确认水位与配置 revision 均保持原值。

首次之后最多重试 3 次，两次尝试至少间隔 60 秒，从上次实际开始时间起算。时钟跳过多个间隔时，同一时段只执行当前到期的一次重试。尝试号先于调用持久化，重启按已提交的 Event 和确认结果结算中断的尝试，并沿用原业务键、到期时刻与尝试上限。时段确认或耗尽后停止自动重试，后续正常时段继续扫描。

`PATCH /v1/plugins/schedule/plans/{id}`（2026-12-08 增补）更新已保存的计划，仅接受本机窗口身份。请求须带 `Idempotency-Key` 和带引号的 `If-Match`（计划当前 `revision`），正文恰含 `kind`、`schedule`、`timezone`，不含 `id`。三项沿用登记的校验：非法时刻、时区或类别返回 `400 INVALID_REQUEST`，计划、修订号和 Event 均不变。修订号不符返回 `409 CONFLICT` 且值不变，未知 ID 返回 `404 NOT_FOUND`，会话身份返回 `403 FORBIDDEN`。成功返回 `200` 和新计划对象：`revision` 加一，`last_confirmed_nominal_utc` 保持原值；之后列出与查询读到新值和新修订号。同主体、路径、幂等键和 `If-Match` 重放返回原回执，换正文或换修订号返回 `409 IDEMPOTENCY_CONFLICT`。登记、列出、查询三个接口的形状与语义不变。

更新与重试作废在同一事务提交。新定义自更新时刻起参与扫描：更新时刻之前的时段（含新定义下的）不补，旧定义下的时段不再选中。更新前已确认的时段保持已确认，新定义到达的首个时段照常投递一次。更新时正在投递的那一次按原定义完成并按原时段记账，不重复也不丢弃。旧定义下尚未成功的重试随更新作废：原尝试记录保留，不再重试。

每次尝试记下领取时的计划修订，并按该修订和原时段结算。未获确认、本应重试的尝试，若它所属的定义已被改期替换，则不再重试，也不会用新定义补投：记录保留，带可选字段 `retry_dropped`（现只有 `PLAN_CHANGED`）写明原因；其他记录不带该字段。改期前已挂起的重试同样作废并带此字段。

内存里的扫描进度按修订分开。改期后的新定义从更新时刻起扫描，旧修订留下的进度不盖过新定义的首次到点，与重启后的行为一致。

动作 parameters 是 JSON Schema 的受限子集：object、具名标量属性（string/integer/number/boolean）、required、additionalProperties=false；服务校验声明中 required 必须属于 properties，枚举值类型与声明一致，拒绝引用、脚本、嵌套或未知关键词，并在调用前按该 schema 验证 arguments。插件动作 HTTP 路径中的 id/action 必须与请求体完全一致，并且动作在该插件清单中声明；否则拒绝调用。扩展参数类型须另行版本化。面板清单只声明描述，实时数据用 `GET /v1/plugins/{id}/panels/{panel}` 获取。

插件 id 与其内部 panel/action id 均为 1–64 位字母、数字、`.`、`_`、`-`，首位为字母或数字；同一插件内唯一，可在不同插件重复。全局身份始终是有序对 `(plugin_id,panel_id)`，不可用拼接字符串猜测。RPC `panel.update` 只传该插件的本地 Panel，宿主从认证连接确定 plugin_id、拒绝未声明 id/kind，然后发布 WS `panel.updated` 的 `{plugin_id,panel}`；客户端按有序对更新。按钮 action 也按相同插件作用域解析。不得信任插件自报其他插件身份或跨插件覆盖面板。

**理由：**描述与数据分离，统一按插件和本地 ID 寻址，让通用客户端无需内置 Graph 或钉钉知识。

## Graph 真值投影与生命周期（P1-8）

插件清单及发现结果中的 `subscriptions` 声明 `task.created`、`task.updated`、`run.created`、`run.started`、`run.finished`；权限通过后，宿主使用服务→插件 `lifecycle.deliver` 投递带 event_id、单调 seq、kind、cause_id 和类型化快照的 request。created Run 为 queued 或 running，started 为 running，finished 为 done/failed/unknown。直接创建 running Run 时按顺序同时投递 created 和 started。事件与对象改变及订阅者 outbox 在同一 store 事务提交，插件确认 `{accepted:true}` 后记 ack；断线按 seq 至少一次重投，插件按 event_id 幂等处理，先前失败未确认的事件不能跳过。禁用时停止投递，重新启用继续；超出七天留存导致缺口时，插件必须先重新读取授权快照并建立新游标，不能静默跳过。cause_id 用于因果追踪，插件不得因自身投影事件产生无限回环。具体 projectctl 的 start、submit 和独立 accept 由 Graph 插件处理，核心只调用通用 RPC，不引用 Graph 代码。

Graph 插件从 Graph 控制器读取节点和递增事件版本，以插件→服务 `task.project` 提交 task_id、原始 project/node、source_revision、source_state、归一化 state。调用不含 plugin_id；宿主从已认证连接确定身份，只接受注册为该 Task 投影源且获 `tasks.project` grant 的启用插件，校验引用、权限及单调版本。相同版本和相同内容重试返回原结果，版本回退或同版本不同内容冲突。插件不能访问 SQLite；只有 `core.store` 写观察、投影、出站事件与任务行。

store 先持久保存原始观察，再独立事务应用最新观察；`GET /v1/tasks/{id}/projection` 同时给原始状态、映射状态和 applied/blocked_reason，故 Graph 已 accepted 而本地验收尚缺时真值不丢，返回 pending/REVIEW_REQUIRED。任务按通用状态归一：planned/ready→new，running→running，submitted/rework/blocked/failed→waiting，accepted→done，superseded→dropped；不识别的状态拒绝并要求插件升级，不能猜成成功。apply 可以跨越普通 HTTP 状态转移以反映 Graph，但仍执行未结 Run 和独立 Review 闸门；先把 Graph 独立评审及其本地身份、修订和 Run 水位通过正常服务接口记录，再重试 apply。Graph 把 done/dropped 投影回其他状态时递增任务 revision，旧 pass 失效；普通 HTTP 修改 Graph 状态仍报 GRAPH_OWNED。任何原因暂不能应用时，窗口显示原始观察和未应用原因，不把旧 Task.state 冒充 Graph 真值。

## 动作调用和审批后闸门（P1-9）

`GET /v1/actions` 发现核心动作，插件发现结果列出插件动作；描述各自有 id、参数与 effect。`POST /v1/actions` 的 target 为 `{kind:"core"}` 或 `{kind:"plugin",plugin_id}`，插件专用路径中的 id/action 必须与请求体一致。effect 由服务的受信动作登记和安全策略确定，客户端不能提交；插件清单声明 effect，但宿主不得把策略认定的对外动作降为本地。未知动作或无法判定 effect 一律拒绝。核心和插件动作均先经闸门，local allow 可以执行，例如 workspace 初始化、Graph 的本机重跑、核心知识候选批准落盘；返回状态、服务生成的输出引用，并在 `action_invocations` 持久化供 `GET /v1/actions/{id}` 按权限查询。路径引用仍须原子落盘、哈希校验与对象级授权。执行中断、超时或重启无法证明结果时记 unknown，保留调用和已知输出，不自动重放；人工核查后另建新调用。

### Graph 面板重跑的回执核对

`GRAPH_RERUN_UNCONFIRMED` 为 Graph 重跑的 HTTP 409 结果码：开工后的本地回执或 CLI 输入是否送达尚待核对；界面显示待核对并允许以原键查询，不视为执行失败。

仅对 Graph 的 `rerun_node` 面板动作，控制器开工或回读结果未确认时，服务返回原动作的 `unknown`（待核对）。相同主体、路径、幂等键和正文的人工重试继续核对同一动作：先核验是否已有动作 ID 绑定的控制器开工事件，并核对执行者和原 attempt；能证明尚未启动 CLI 且无关联 Run 时，才续建唯一 Run 并启动。已有 Run 而启动结果不明时不重发输入，仍返回 `unknown`。核对或权限不足时不新增开工或执行。确认受理后，重试和动作查询返回同一动作 ID 的 `succeeded`；原始动作记录和核对证据保留。该专门恢复流程不重新调用插件动作，其他动作的未知结果处理不变。

发送前在短事务内再次核验当前授权并记录交接；撤权先完成时不发送。对同步连接器，复核通过之后、输入发出之前才撤销的授权不阻止这一次发送，此后的发送会被拦下。原生连接器在实际逐段写入时仍复核权限；部分写出后失权保持待核对。

external 的所有阶段均 `shadow=true, executed=false`。allow 只产生 shadowed 草稿或输出引用；deny 为 denied；decision 为 awaiting_decision。服务不会在影子模式调用能产生对外副作用的插件动作。即使人的答案批准，服务也必须重新执行闸门并记录新的 `action_gate_checks`；新规则可再次拒绝或要求决定，不能复用旧 allow。Decision 有 action 时必须指定属于 options 的 `action_approve_option`；只有人签名答出的该选项才可触发允许路径的重新评估，且动作目标、名称和规范化参数必须与原 Decision 绑定。拒绝或过期不等于批准。答复、调度记录和人类证明消费的原子性与 P1-2 不变；外部影子结果不能使 Decision 冒充已执行。action 身份、effect 和闸门记录不可篡改或删除。

人选非批准选项表示拒绝时，服务验证绑定该 Decision 和拒绝答案的 owner 身份证明，记录 `action_gate_checks.decision_proof=denial`、`outcome=deny`，并将动作记为 denied；不能要求批准证明，也不能用拒绝证明放行。批准证明记为 approval，即使重新评估的策略结果是 deny 也要保留其来源。`owner_principals` 只能由可信身份适配器写入已验证的人类 owner；客户端不得声明或修改该身份。证明签发、消费和答复落账仍遵守 P1-2 的绑定与同事务规则。

## 连接器、显式续接与输入租约（P1-10）

`GET /v1/connectors` 和 `/v1/status` 返回每个连接器版本与 capabilities：resume、stream_json、interrupt、json_schema、sandbox、native_resume_exclusive、plan_mode_read_only、service_lease_required。未知能力用 null 或 unknown，不能从 CLI 名称推断。A3 的 Claude Code 2.1.319 实测同一 native id 双进程续接均成功，故 native_resume_exclusive=false；Kimi Code 2.4.1 在 ACP load 时拒绝第二实例，故为 true，但两者均 service_lease_required=true。Kimi plan 经批准仍可写，plan_mode_read_only=false；sandbox=tool_permissions 只代表工具权限策略，不是 OS 强制只读沙箱。A3 没测过的 CLI、版本和能力不继承这些结论。

服务以 `(connector_id,native_session_id)` 建立唯一 input resource；新建 Session 在 native id 未知前先用临时 resource，得到 id 时原子合并或拒绝冲突。多次续接产生的 Session 记录必须绑定同一 resource。窗口和服务管理的终端均用 `/v1/sessions/{id}/lease` 查询，`/acquire` 申请、`/renew` 续租、`/release` 释放。一次仅一个 window 或 terminal holder；获得 lease_id 和单调 generation。租约默认 30 秒、建议每 10 秒续租；写消息和打断须附 `X-Anpai-Lease`、`X-Anpai-Fence`，服务在入队及实际发给 CLI 前都核验 resource、principal、未过期句柄与 generation。GET 不泄漏其他持有者的 lease_id，未持有者 can_write=false，窗口只读；持有者提交句柄与 fence 后可读回自身状态。过期只撤销写资格，只有确认旧进程已退出或旧输入通道已被服务切断，才能发新租约；不能仅凭超时让仍可写的进程并行。服务重启使所有旧句柄失效并递增 generation；未能确认原进程已停止时拒绝新的输入。未经服务代理的终端输入无法受此租约保护，必须先接管到服务输入通道或保持只读；同一 OS 用户不是恶意进程隔离边界。

显式续接使用 `POST /v1/sessions/{id}/resume`，带当前 lease_id/generation、confirm=true、proof。原生 UI 用既有受信本机签名桥发 `issue_resume`，经用户确认取得一次性 proof；其绑定 principal、旧 session id、lease_id 和 generation，签发、失效、消费和重试规则与 Decision 证明相同。服务核验旧会话可续接、租约及 proof，并在同一事务消费 proof 和记录新 Session；按相同幂等键重试返回原响应。未知会话的旧 Session 和旧轮次保留 unknown；新的 Session 关联同一 native id，不自动重放原消息、工具或 Run，旧进程状态不明时不启动。两家 SIGKILL 后未见完成回执，恢复成功只证明能打开，不证明上一轮完成；正在运行的 Session、Turn 和 Run 失去结果时均记 unknown。

每次发送返回 `SessionSendReceipt`，包含持久的 turn id；`GET /v1/sessions/{id}/turns/{turn_id}` 查询状态。服务受理打断时将 turn 原子标为 `cancel_pending`，这只是请求已受理，不是停稳回执。可信连接器收到该执行的取消回执，或可信进程监管确认旧执行及其子进程已停止且不再能写原生会话、文件等资源时，保存 `turn_stop_evidence`，再转为 `interrupted`。单纯停止或隔离输入通道不能证明旧执行停止写入。

同一 native resource 上，只要旧轮为 running、cancel_pending，或 unknown 尚未解决，就不得开始新一轮写入，连同一租约持有者和续接出的其他 Session 也不例外。发送时在消息入账、创建 turn 和占用资源的同一事务检查；实际发给 CLI 前再次检查。未满足时返回 `409/TURN_STOP_UNCONFIRMED`，不追加消息或创建 turn。取消请求后的正文、工具、usage、done 和 error 仍归原 turn，标 `late=true`，不能使该轮成功；回执后的迟到事件仍归原 turn 留证，不能算入新轮。`session.output` 和 `session.turn_event` 均带 turn_id/late；客户端按服务给的身份归属，不按到达时间猜轮次。

`SessionTurn` 可选带 `ended_at`（服务 UTC 时间）、`duration_ms`（非负整数毫秒）、`duration_source`（`native` 或 `service`）。成功、明确失败或确认停稳时，在更新状态的同一事务写入计时和流事件。成功和失败的计时字段在 `session.turn_event` 的 `data` 顶层。确认停稳时，在原有 `session.state` 的 `data.interrupted_turn` 附上结算的轮次。实时和重放中的数值与按 `session_id`、`turn_id` 查到的记录一致。

服务优先采用受管连接器绑定到同一轮的整轮毫秒值，其次采用有明确单位的同轮起止差，再从服务记录的创建时间算到结算。普通消息、工具及调用方提供的字段不参与结算。服务时钟异常时省略 `ended_at`。缺少可靠时长时省略 `duration_ms` 和 `duration_source`。运行中、取消待定及未知轮次没有计时字段，迟到事件也不携带计时。v4 升级保留既有 `started_at` 和状态，旧记录的计时列留空。终态触发器禁止改写计时列。

连接器超时拿不到回执时将 turn 和相关 Session/Run 标为 unknown，禁止自动重派和新写入，不能凭超时解除门禁。旧轮保持 unknown；可信连接器或监管进程先保存回执或执行已停且不能再写的证据，再由受信原生 UI 验证 owner 身份并显式确认处理；服务按既有签名桥续接流程，在同一事务消费绑定证明、记录 `turn_unknown_resolutions` 并创建新 Session。只有输入通道隔离、lease 过期、重启或能重新打开会话均不算停稳证据；没有证据就持续阻止写入。重启时 cancel_pending 同样转 unknown。已结束或 unknown 轮次的迟到事件仍留在原轮，不自动改判。Claude 的 message_stop/exit 0 不能单独证明成功，需最终非错误 result；Kimi end_turn 不证明工具成功，另看 tool 状态。Kimi 取消后的 usage_update 是上下文 used/size，不是本轮计费 token；未报告的输入和输出 token 用 null，不填 0。

**验证范围：**契约测试可验证形状、数据库约束、假宿主租约和恢复场景；无法用本仓契约证明真实 CLI 互斥、操作系统沙箱、签名桥或插件宿主实现。A3 原始版本的实测证据仅用于确定契约，产品连接器必须另做端到端复验。

## M3 事件与插件（向后兼容补充）

Session 可选 `external_isolation` 为 `none`、`tool_policy` 或 `verified`，记录启动时的实际档位；旧 Session 可省略。`tool_policy` 供界面标注非强隔离。理由：owner 2026-11-11 定 B：接受工具白名单 + 隔离目录，不是强隔离。外部启动时逐次检查本机托管设置和远端策略缓存；损坏、无法读取、解析不确定、是符号链接或非普通文件，以及含钩子、辅助命令或隔离目录以外的可访问目录时，外部会话不启动；均不存在或确认内容安全时允许启动。

外部档用工具白名单和隔离目录降低外部文字诱导模型越权的风险，不是强隔离；不防能以本用户或管理员身份改本机文件的攻击者。检查只看启动时本机能读到的托管策略；读取后到进程启动前，策略或目录仍可能被替换，启动后下发或刷新的策略也不在检查范围。真实 HOME 仍用于登录；CLI 自身的认证缓存与日志是否写盘未实测。

Event 可选 `processing`：`stage` 是 received、triaged、routed，`status` 是 pending、processing、failed、limited、recovered，`reason` 可选且须过滤秘密；阶段与处理状态分开记录，恢复不抹掉事件。可选 `links` 是关联数组，每项可以记录目标 `bot_id`、`session_id`、`message_id`、草稿 `action_id` 和 `decision_id`；Action 和 Decision 可选 `event_id` 提供反向关联。不存在关联时不编造 ID。理由：公开处理进度和去向，同时保留旧 Event 形状（设计 §7、§8）。

窗口可用 `POST /v1/events/{id}/retry`、空 JSON 对象和 `Idempotency-Key` 手动重试。只接受仍未分诊、未路由且只有单个目标 bot 关联的分诊失败；其他状态返回 `409 CONFLICT`。成功返回 `200` 和已排队的 Event，处理结果通过 `event.received` 发布。同一幂等键返回原回执；重复投递原事件不会触发重试。

`event.received` 除初次接收外，也在分诊、排队、路由、草稿和受限状态发生变化时发布完整 Event；对象和对应增量同事务提交。客户端按同一 epoch 的 seq 顺序，用 Event.id 替换投影，而不是把每条视作新消息。Snapshot.objects 可选 `events`，M3 服务快照应返回授权范围内该高水位的一致事件集；无此字段的旧快照依然合法。理由：复用已有类型，兼容严格枚举客户端并支持断线恢复（设计 §4.2、§7）。

`GET /v1/action-invocations` 是动作调用历史，支持 `limit`、`after` 和可选 `event_id`，返回 `{items,next_after}`；每个 Action 仍按对象权限过滤，原 `GET /v1/actions` 仍是动作目录。理由：按事件找到已持久化的影子草稿和关联决定（设计 §7、§8）。

同一 `source` 和 `dedupe_key` 的过滤后正文哈希、`sender_id`、可选来源上下文与服务赋予的 `trust` 均相同，重复投递复用原事件，不再创建路由、草稿或扣费；不同合法 `raw_ref.path` 不影响复用，保留原引用。哈希或身份不同不覆盖原件，HTTP 返回已有的 `409 CONFLICT`，插件 RPC 返回已有 `-32602`、message 为 `CONFLICT`。过滤会使仅在被遮蔽秘密上有差异的原文不可区分，不持久化未过滤原文或其摘要来消除这一局限。这和 HTTP 幂等键冲突独立。`event.emit` 的 `{accepted:true}` 仅在过滤后的原文引用和事件持久化成功后返回；相同业务键的安全重投也可返回 true，失败或冲突不得回 true，来源收到 true 后才可推进对应游标。理由：去重不丢原件，也不把排队误当落盘（设计 §7）。

Plugin 可选 `runtime` 为 `{state,reason?}`，状态为 running、disconnected、crashed、timed_out 或 quarantined，原因须过滤秘密。插件清单及读取结果可选 `capabilities_v1`：activation 条件分 startup、event（带 event）、panel（带 panel_id）；event_sources 是来源名；permissions 只列既有契约的 `tasks.project` grant 和已有插件夹具中的 `event.emit` 示例。此字段只表达可识别的子集，原 `activation`、`events`、`permissions` 和 `grants` 仍保留；来源必须与认证插件已声明且获授的范围匹配。设计 §10 没有给完整权限名或 source 作用域的封闭词表，此字段不定义新的授权映射，不得根据缺席推定拒绝或授权。理由：展示运行状态及已知声明而不收紧旧插件（设计 §7、§10）。

## M3 owner 2026-11-11 已定

- 1A：各维度上限从数据目录的配置文件启动时读取，修改后重启生效；缺失时自动唤醒额度为 0，损坏时自动唤醒停下并给出可见原因。熔断保持到 owner 手动解除，不做配置 API、界面改上限或自动恢复。
- 2A：监听规则继续使用 source、sender_id、text_contains 和首条命中顺序，不增加群、消息类型或优先级。
- 3A：一个默认分诊模型；分诊失败停下等人，不做按来源选模型或自动重试。
- 4A：来源插件告知群及对话标识。M3 不建订阅直通，每条事件仍先分诊再路由。

`EventInput`、`PluginEventInput` 与读出的 `Event` 新增可选 `group_id`、`thread_id`，各为 1–256 字符的来源侧不透明字符串；旧请求及旧返回仍合法。经插件宿主授权的来源插件给出的对话按 `(source, group_id, thread_id)` 归并，缺少对话标识时每事件独立。标识只用于归并及额度归属，**不是权限**；不能提升 trust、跳过分诊、过滤或来源授权。HTTP 直接投递目前只有 window principal 且没有插件来源授权链，因此带 `group_id` 或 `thread_id` 的 HTTP 请求返回 403；旧的不带来源上下文请求继续合法。只有经宿主授权的插件 emit 可提供可信归并标识，无权主体不能挤入他人的 thread。理由：owner 4A，设计 §7–§8 的 thread 生命周期 turns/hops 和第九跳门禁需要稳定的来源关联，服务不猜关联。

配置路径为 `<data_dir>/limits.json`，JSON 形状如下（每个数值是非负整数；hops 大于 8 仍按 8 生效），修改后重启生效：

```json
{"timezone":"UTC","limits":{"bot":{"tokens":10000,"runs":20},"source":{"wakeups":20},"thread":{"turns":8,"hops":8},"global":{"tokens":10000,"runs":20,"wakeups":20}}}
```

缺失文件时上述额度全部为 0；损坏或非法配置拒绝启动并给出可见错误，不能当成无限额。

同一 thread 后续事件累计 turns/hops，thread 额度不因跨日重置，第 9 跳拒绝；bot/source/global 的日窗口按已配置时区计算，但已熔断状态不随窗口或重启自动解除。

`POST /v1/limits/reset` 是只增的人工解除入口，带 `Idempotency-Key`，正文 `{scope,key}`（scope 为 bot/source/thread/global，global 的 key 为 `*`）。只接受本机 owner window 主体；bot、event 会话及插件拒绝且留审计。解除该身份已熔断的现有额度桶，或在窗口无法核验、证据可用且满足围栏条件时解除未熔断的现有额度桶（参考记录损坏时拒绝此类解除），按当前启动配置重新开始准入，返回 `{items,next_after}` 的 Limit 列表；记录操作人、时间、桶和解除前用量。存在未入账用量 `USAGE_UNRECORDED` 时禁止解除。`GET /v1/limits` 的 `tripped` 继续公开熔断状态。理由：owner 1A 要求停下等人，同时复用已有 Limit 形状，不新增配置写入口。

## MS 主管改造

本节描述已合入的服务行为，等待 owner 确认旧用法变更。[MS HTTP](ms.openapi.json) 引用现有的 Run、Task、Decision、Ref 等形状。[MS 本机签名桥](ms-human-proof.schema.json) 定义新增的三种签发请求及回包。[MS 存储](ms.store.sql) 描述账本初始化时加建的表、索引和闸门。现有 HTTP、WS、插件和签名桥 schema 及 A2 夹具可继续使用。新的独立投影经 HTTP 查询，仍用原有 WS 类型刷新相关对象。

### 改变旧用法的地方

- 原来主管提问或派活后可以把这轮挂着等，现在等待命令会立即被拒、这轮也只能查一次账，靠等待脚本或工具暂停继续原轮的流程要在问完或派完后结束本轮。
- 原来主管可以自己查文件、改东西、跑命令或提交验收，现在主管只接话、问人、管任务、派活和查一次账，原先让主管亲自做这些事的流程要把工作派给执行者或独立验收者。
- 原来同一个外部话题的每条跟进都会先分诊，现在绑定有效且通过检查的跟进会直接给已授权的执行者开一个独立会话，依赖每条跟进都先经过分诊或叫醒主管的流程会受影响。
- 原来主管要到原轮或账本里找答复和交回，现在答复、交回及需要通知的后台结果会排队回到原对话开新一轮，等上一轮结束才送达，追踪结果的脚本要按新轮和送达回执关联。

### 待收与新轮（#102、#104，验收 01–05、08–09、16–17）

服务给非外部来源的原会话登记对话归属。对话 ID 起于最初的 Session，签名续接出来的 Session 继承它。签答保存和待收同事务，交回及获准转发和待收同事务。后台结算也同事务记结果和所需待收。原件仍从 Decision、Message 或 Run 读取，待收项存来源引用、收件人、对话和次序。按 `(recipient_bot_id, source_kind, source_id)` 去重，交回重投和转发用原 mid，同键指向另一对话报 `409 CONFLICT`。

后台结果按 Run 和 `run.status:<状态>` 去重。成功且有关联的未答 Decision 时记 `needs_decision`。存在交回或 Run 未成功结案时记 `result`，其中已有交回就复用其待收项。成功、无交回、无待答决定则记 `silent`，只留账。人工裁定造成新的 Run 状态时可以另记一次结果。缺 Turn 的结果记录保留空 `turn_id`。

`GET /v1/inbox/{bot_id}/items` 返回 `items`、排他的数字游标 `next_after` 和最新 `recovery`。没有下一页或没有恢复记录时相应值为 `null`。窗口可读该 bot 队列。获权会话的 `items` 限于自己的 bot 和对话，`recovery` 仍为该 bot 队列的最新恢复记录。项中的 `origin_turn_id`、`blocked_reason`、`receipt_id`、`receipt` 总有键，缺值为 `null`。只有 `START_UNCONFIRMED` 项另外带 `display_status: "待核查"` 与原启动意图 `start`。持久队列按收件 bot 的 `enqueue_seq` 领取，队首阻塞时后面的项继续等。当前轮、未解决的未知轮和租约闸门都会阻止新轮，早到的输出、result 或停止受理不放行下一轮。不同 bot 可并行。

先记录启动意图和独立的回送消息与 Turn ID，再写消息和新轮。连接器确认输入实际开始时才写收据并标为 `delivered`。早于启动的预留可在证明未启动时重用，已进入不明状态就留原记录。重启时只为尚未送达的队列创建待确认恢复。原会话需要续接时先按现有入口验证停稳、租约及 `issue_resume`。待收恢复另用 `POST /v1/inbox/{bot_id}/resume`，传 `recovery_id`、`confirm: true` 和 `issue_inbox_resume` 签发的单次证明。证明绑定人、bot、恢复记录和服务代次。恢复只释放等确认的队列项，已经送达和启动不明的项不重放。本版没有补写不明启动回执的独立接口。

`anpai ask` 立即返回决定。主管以 `X-Anpai-Wait` 查询会收到 `403 FORBIDDEN`，CLI 非零退出，提示「结束本轮，答复或结果会作为新消息送达。」查询预算由服务按活跃 Turn 扣一次，工具包装、多个查询入口和后台运行共用该预算。答复是否有效取决于 Decision 的有效期，和旧的 300 秒客户端等待无关。四家连接器走相同的服务回送路径。

### 主管能力、派工与分工表（#106、#112、#119，验收 06–10、16–17）

主管能力上限为 `conversation`、`decision`、`task`、`dispatch`、`ledger_read_once`。服务核对当前角色及该会话锁定的 Bot 版本，角色变化需要新建会话。有效能力仅可收窄上限。配置失效或连接器无法证明限权时拒绝启动。窗口可用 `GET /v1/connectors/{id}/supervisor-capability` 读取 `{effective,capabilities,reason?}`。Claude Code 连接器用本机 `claude --help` 核验每个受限启动开关及所用值。核验失败或本机托管策略无法证明兼容时 `effective=false`，拒绝主管会话并返回 `403 FORBIDDEN`。主管只启用 `Read`、`Glob`、`Grep` 和本地 stdio MCP 提供的 `anpai status/ask/task/dispatch/run`。适配器经既有会话身份调用结构化工具路由和旧派工路由，仍受服务端闸门约束。Kimi ACP、Codex 和 Grok 仍无已验证的主管限权声明。

`POST /v1/supervisor/tools` 接受已授权主管的结构化 `status`、`ask`、`task`、`dispatch`，并交给既有处理器验证身份、所需幂等键和操作权限。主管仍可按权限请求旧式派工 `POST /v1/runs`。按角色派工使用 `POST /v1/tasks/{id}/dispatch`，传 `task_revision`、`role` 和可选的 `override_reason`、`effort_reason`，受理返回 `201 {run}`。CLI 的 `anpai dispatch <任务 ID>` 含 `role` 时用新路径，成功向 stdout 输出内层 Run。服务选候选、验证额度、修订、目录、Brief 和租约，备新 Session 后提交 Run。主管首次输入和执行派工都使用实际 Bot 版本已登记的岗位说明和摘要，读取失败或摘要漂移会拒绝该启动或候选。单个候选配置坏了可以继续选其他合格候选；独立验收门禁照常生效。

主管工具的 `status` 返回 [SupervisorStatus](ms.openapi.json)：`Status` 之外附带 `supervisor_bot_id`（调用主管自己的 32 位 bot_id，建任务时 `owner_bot` 填它）、`session_id` 和 `dispatch_roles`（当前可派的岗位名；取已保存的分工表，未保存时按 Bot 类型推导，worker 另含 `code`、`lookup`，reviewer 含 `review`）。其中 `active_runs` 只包含调用主管名下任务的 Run 摘要，最多 20 条，运行中与状态未知的 Run 在前，其次是已结束、等待执行的 Run，同组按入账倒序。`GET /v1/status` 的两种形状都不变。本地 MCP 适配器按契约列出五个工具的完整 `inputSchema`（`change` 是布尔值、`owner_bot` 是 bot_id、`task_revision` 是整数），参数不符时在本地就报出字段和期望类型。服务端 `400 INVALID_REQUEST` 的 `message` 同样只写字段名和约束（如「字段 change 应为布尔值」），不回显提交的值，也不回显未定义的键名；`owner_bot` 不存在时返回 `404 NOT_FOUND` 并提示传入有效的 bot_id。

窗口用 `GET/PUT /v1/dispatch/rules` 获取或保存分工表。输入为 `{roles,rules}`，返回另带 `revision`，初始为 0。更新带 `Idempotency-Key` 和带引号的 `If-Match`。候选名称引用已登记 Bot，规则按生效日期、文件顺序和原 `prefer/demote/disable` 规则执行。坏设置拒绝保存，已生效版本保留。

可记录的派工前失败返回 `409 CONFLICT`。用错误的 `request_id` 经 `GET /v1/tasks/{id}/dispatch-blocks` 关联 `selection`、`session` 或 `admission` 报告。同键同请求重试复用报告。常见报告原因有 `NO_ELIGIBLE_EXECUTOR`、`QUOTA_UNAVAILABLE`、`CONNECTOR_NOT_CONFIGURED`、`BRIEF_UNAVAILABLE`、`WORKDIR_UNCONFIRMED`、`TASK_REVISION_CONFLICT`、`TASK_RUN_ACTIVE` 和 `WORKDIR_BUSY`。报告含摘要和下一步，当前 `evidence_refs` 为空数组。后台执行失败通过原 Run、Turn 和后台结果查询。

### 同串直通（#120、#121、#123、#122，验收 11–16）

只有宿主认证且获授权的外部插件来报才可用完整 `(source, group_id, thread_id)` 绑定。任一标识缺失走逐事件入口。HTTP 自报群串返回 403，插件错用来源、绑定属于别的插件等也会被拒绝。首条外部事件须已分诊进列表并关联任务的主管。窗口经 `POST /v1/events/{id}/assign` 指定 `{task_id,task_revision,worker_bot_id}`，服务检查任务、执行者和隔离档，用新的隔离 Session 处理首条并返回 `201 ThreadBinding`。活的引用固定为 `work_ref: {kind:"task",id}`。数据库记录首事件、任务修订和授权人，公开形状只给首 Session、grant ID、任务引用和绑定状态。一个可信三元组同时最多有一个活动绑定，重复或并发抢绑报 409。窗口单独读取 `GET /v1/thread-bindings/{id}` 和 `GET /v1/thread-bindings/{id}/deliveries`。直接写绑定对象或投递记录返回 403。

处理跟进先查已存在的投递和活动绑定，再决定是否走正常分诊。活动绑定的跟进按 `event_id` 只建一条持久投递，按全局递增的 `enqueue_seq` 为每个小弟依序领取。小弟忙时等待，普通轮结束仍保留绑定，未解决的未知轮阻挡启动。直通占位后使用原事件和已过滤的首事件摘要，重新核对 trust、来源与授权、已配置的监听规则、过滤和隔离档，再过既有额度准入并准备全新隔离 Session。发送前复查活动绑定、正文与摘要、隔离和已预留的额度。获准投递按事件、消息、轮次记账，连接器确认输入开始时才是 `delivered` 与 `final_route: "direct"`。重投复用原记录和额度归属。衔接状态有 `queued`、`starting` 和 `blocked`，尚未判定去向时省略 `final_route`。

结案或作废，或由窗口用 `POST /v1/thread-bindings/{id}/revoke` 加空 JSON 对象撤回授权，会持久解绑；来源或小弟资格失效也触发解绑。只有还未路由且未关联 Session、消息或 Turn 的排队项，以及符合这些条件、因 `WORKER_BUSY` 阻塞的项，可以重新决定去向。任务结束时仍合规的积压先记 `rerouted/triage`，再走正常分诊一次，发送前重新检查来源和正常路径的监听、隔离、额度。撤权或已经受限的积压记 `blocked/denied`。发送前失权的已准备直通项也会拒绝；启动不明的 `starting` 项在恢复时保守置为 `blocked`，保留已从账本确认的关联且不另路重放。

发送和对外动作分别过闸门。直通沿用每 bot、source、thread、global 的额度及第 9 跳拒绝，不能扩大工具权限或共享记忆权限。获准启动后产出的动作仍过动作闸门，人工批准后要重新评估。对外动作继续为 `shadow=true, executed=false`。

### Graph 重跑恢复的补充回执

Graph 节点目录的条目可选返回布尔字段 `rerun_recoverable`。仅当当前窗口仍有 `actions.invoke` 权限，且服务能以项目、节点、轮次、原动作的插件回执及控制器开工事件核实原动作、确认尚无关联 Run 时，目录会返回 `true`。没有充分证据时省略该字段。界面可据此显示「核对本轮」，以该节点上一次重做的 attempt 及新幂等键提交同一重跑动作。服务复核后关联原动作，不再次开工或调用插件；并发请求发现原 Run 已存在时只返回原动作，不重复发送。其他客户端也可通过同一动作路径核对；新键不改变任何幂等正文冲突规则。

`GRAPH_RERUN_NOT_STARTED` 为 Graph 重跑的 HTTP 409 结果码，仅用于选择执行者时已明确拒绝且服务证明尚未开工。原键仍引用该失败动作；操作者修正条件后可以新键重新运行。状态或证据不明仍使用待核对结果，不能当作未开工。发送 CLI 输入前再次核验当前动作权限；撤权先完成时不发送，并追加未发送回执，动作显示失败而非成功。

已有 Run 时，服务可在读取动作或同键核对时核验原 Run、成功 Turn、交回和绑定该轮的 Graph 开工及提交事件。全部一致才能追加确认回执并显示 `succeeded`；证据缺失、冲突或控制器不可读时继续 `unknown`，不重新发送。 异步连接器已创建进程或尚在排队不证明输入已送达；若输入已部分写出后权限失效，结果保持 `unknown`。

### 后台停止和人工裁定（#115、#116，验收 04、18、20）

`POST /v1/runs/{id}/interrupt` 需要 `{turn_id,proof}` 和幂等键，证明由签名桥 `issue_run_interrupt` 签发并绑定本机 owner 和精确 Run、Turn。本实现的后台 Run 与其 Turn ID 相同，服务还核对会话归属。请求无需窗口持有执行租约；服务检查自己记录的租约来源、资源和代次，必要时接管可证明来源的过期租约，提交专用停止 fence 后才发信号。成功受理返回 `201 {run_id,turn_id,state:"cancel_pending"}`。无可证明的租约来源或活轮时可能返回 `409 TURN_STOP_UNCONFIRMED`；对象或状态冲突、连接器证实未发出请求时返回 `409 CONFLICT`。用同键重试不会再发信号；停止结果查原 Run、Turn 和停稳证据。

`GET /v1/runs/{id}/resolution` 只给受信本机签名 owner 读取。投影含原 Run、Task 修订、工作目录、Session 摘要、Turn（可为空）、进程及采集缺口、停稳证据与可读性、过滤错误、交回、逐项产物、可选动作、最近裁定和当前 `view_id`。没有可核实证据时显示 `missing` 或 `insufficient`。主进程退出、租约过期、第一段 output 或缺原生会话 ID 都不足以证明旧执行及其后代停稳。

`POST /v1/runs/{id}/resolution` 需要 `{view_id,choice,note,confirm:true,proof}`。理由须非空白且最多 4096 UTF-8 字节；裁定选项为 `done`、`failed`、`keep_unknown`。签名用途 `issue_run_resolution` 绑定人、Run、视图、选项和理由摘要。服务按幂等键核对原响应后，验证仍为 `unknown` 且视图未变，消费证明、写下所见证据与裁定，再按门禁结算。返回 `200`，包含 `resolution_id`、`run_id`、`choice`、`applied_status`、`stop_status`、`decided_at`。有可靠停稳证据才可结失败，结完成另需已核验的产物或来自已成功 Turn 的可读交回；证据不足或选择保留时只记人的意见，继续占用原任务和目录。重试原键原文返回原收据；改内容或过时视图报 409。裁定不补写 Turn 的人工续接记录、不重开旧轮、不自动重派，结案仍按原 Review 等门禁。

新增签名请求仍走私有本机 socket 的逐行 JSON，签发响应为 `issued` 或 `error`。证明最长 60 秒、单次、按用途隔离；422 等旧业务码保持原含义。原签答和续接证明沿用原形状。通用错误为 `{error:{code,message,request_id}}`，无效输入 400，未认证 401，缺权 `403 FORBIDDEN`，缺错签名 `403 HUMAN_PROOF_REQUIRED`，状态及重试冲突仍为 409。Run 停止未确认使用既有 `TURN_STOP_UNCONFIRMED`。报告 `reason_code`、解绑和投递 `reason` 用于解释记录，和 HTTP `error.code` 独立。服务异常可返回 `500 INTERNAL_ERROR`。

如果正常结算和标记 `unknown` 都写失败，日志保留双失败，账上未结 Run 继续卡住任务和相关改动目录。重启优先根据账上已完成的 Turn 对账，再把余下受影响的执行记为未知，按已持久化证据核查，不自动重放。

### Run 成绩账（#107，验收 19）

`GET /v1/runs/{id}/scorecard` 按原任务读取权限返回独立投影。请求模型从第一条 `run.created` 读取，实际模型从本轮非迟到的结构化 `done/error` 读取，`actual_model_ref` 为 `{turn_id,event_seq}`。只有可用自动换人回执及上一个同任务、同修订、失败 Run 的受信失败事件共同证明时，才填 `previous_run_id` 及 `change_reason: {kind:"automatic",code,evidence_ref}`。手工改派及历史缺证时这两项为 `null`。本次运行的产物逐项按目录身份、可读性、相对路径和哈希复核；没有合格产物时 `artifact_dir` 是 `null` 且 `artifacts` 为空。读取投影不改写旧 Run、事件、旧成绩和旧生命周期形状。

用量三项为输入、输出和缓存输入。增量按非迟到可信事件去重，累计数比对同一 Session 最近终态 Turn 的可信检查点，按方向取差额。累计缺基线、计数回拨、样本冲突或缺失时用 `tokens:null,reliability:"unknown",reason_code`，可信零才填 0；没有证据支持计法时 `basis:"unknown"`。Kimi 的上下文用量不当成计费 token。成绩账由现有记录和文件投影，SQL 中无需新增成绩账表。

### 校验

`python3 -m unittest contracts.test_contracts -v` 同时运行原 242 项和 MS 新增 22 项。可用 `python3 -m unittest contracts.test_ms_contracts -v` 单独运行新增项。A2 冻结提交 `da2bc57f61881070121f5c1196b97a5f33fe4b39` 的契约树为 `f681afb44ab5149442a34ac69fd0b4b42e549ba1`。MS 测试与产品路由、签发输入和账本 DDL 核对。无界面行为由 `tests/acceptance/ms/acceptance.sh` 复验。实际 Mac 窗口停止、租约以及四家真实连接器的主管限权由 owner 实机验证。

### dispatch.advise

宿主向声明并获授 `dispatch.advise` 的插件询问只读建议。初始化能力为
`dispatch_policy`。调用方只传 `DispatchAdviseInput` 中的策略元数据，
不得将任务原文、会话 ID、凭据或本机路径放入任何字段。
`DispatchAdviseResult` 必须回显 request_id，排名只能包含本次候选且不能重复。
建议不授权执行。默认排队和往返共 500 ms，连续三次失败后暂停，显式重置或成功重启恢复。
