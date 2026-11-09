# A2 接口契约草案 1

状态：待独立技术复核和 owner 批准。字段和路径尚未定稿。
依据：v4 §3–§10、§20；Graph revision 193。这里不实现产品服务。

## 文件与联调

- `openapi.json`：OpenAPI 3.1，全部 HTTP 路径、输入、输出与错误。
- `ws.schema.json`：10 类增量事件，带类型化 payload。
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
最后一次 pass 必须覆盖对应修订及其之后全部 Run；终态不得再改动，后续工作新建 Task。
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
改动 Task 进入 done 必须有覆盖所有 Run 的本 revision 独立 pass Review；所有 Task 完成前均不能有未结 Run。
动作第一版 shadow=true/executed=false：allow 也是草稿，禁止把影子判定当外部执行许可。
人的回答必须匹配 options；答复和动作调度在同事务内记录，执行幂等键 decision id。同键同请求重试返回原成功响应；换键重复答复才返回409。

## WS 与补拉

`/v1/stream` 是 WS upgrade，不是普通 JSON GET。每条 version=1、epoch、seq、type、data。
seq 是全局持久化递增整数，不按 session 重置；事件与对象变更同事务提交后才推送。
客户端持久化 epoch/seq；重复 seq 忽略，发现缺口暂停应用增量并 GET `/v1/stream/events?after=N&limit=50`。
after 是排他的全局游标；items 升序，next_after 是有更多数据时的最后 seq，否则 null。
补拉和订阅必须通过同一高水位衔接；订阅携带 after、epoch，服务先补至高水位再发 live。
正常重启 epoch 不变；恢复备份或重建数据库更换 epoch；旧 epoch 或已过保留期410/CURSOR_EXPIRED，重新读快照。
保留期草案7天；不存在的未来游标400。慢消费者关闭4408，必须补拉；不能静默丢事件。
session.output data 为 session_id/chunk/offset，offset 是过滤后 UTF-8 流的字节偏移；内容是数据，不能当指令。
WS fixtures 含10类，供本地客户端独立开发；生产 WS 握手/续订、留存与身份实现留 B2。

## 插件 RPC

UTF-8 NDJSON，一行一个 JSON-RPC 2.0 对象；stdout 只放协议，stderr 日志。
最大单行1MiB，超限拒绝并断开；id 正整数，一连接内不可重复；响应匹配请求 id。
initialize 必须首个请求，protocol_version=1；完成后才允许其他方法；shutdown 后不得继续。
服务→插件 initialize/action.invoke/shutdown；插件→服务 event.emit/panel.update；禁止反向调用。
全部方法使用 request/response（包括 emit/update，便于确认落盘），不允许 notification/batch。
result/error 二选一；解析错误 id=null；未知方法 -32601，参数 -32602，未初始化 -32001，未授权 -32003。
initialize result 为 {protocol_version,capabilities}，emit/update/shutdown 为 {accepted}，action.invoke 为 {output_ref}；按请求 method 和 id 关联。
action.invoke 必须通过动作闸门；panel.update 只接受声明面板、6种 kind，不运行 HTML/JS。插件 event.emit 提交原文给宿主过滤，不能用自行写盘的 raw_ref 绕过过滤。
run 为 argv 数组，不经 shell；超时30秒，重启后未确认动作标 unknown，不重放。

## 存储与迁移

SQLite WAL；每连接 foreign_keys=ON；唯一写者为服务进程内的 `core.store`。
复杂 definition/inputs 等字段用 JSON；对象 API 字段与 JSON 文档合起来映射同名逻辑对象。
store.sql 是空库→v1；schema_migrations 记录版本、校验和、时间，user_version 同步。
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
以上新路径与策略仍需 owner 批准。

## 会话正文与授权读取（P1-1）

客户端 `POST /v1/content` 提交 `{text,media_type:"text/plain"}`，服务先按下文过滤，再以 UTF-8 字节计算 SHA-256、原子存盘，返回服务生成的 `{path,sha256}`。客户端不得提交自造引用；`POST /v1/sessions/{id}/messages` 使用已获权的引用，并原子追加会话关联。正文大小上限为过滤前 1 MiB UTF-8；无效 UTF-8 或超限返回 400。上传授权归调用 principal；引用附加到会话后，由 store 记录会话授权，读取会话者才能读取对应正文。

`GET /v1/sessions/{id}/messages?after=N&limit=M` 按全局持久 `seq` 升序返回该会话历史，`after` 排他，`next_after=null` 表示末页。每项有 session_id、时间、seq 和服务填写来源与信任的 Message。`GET /v1/content/{sha256}` 返回过滤后的正文及引用；服务按调用 principal、会话或素材的授权检查，读取前复算摘要。无权 403，不存在 404，哈希不匹配拒绝读取并报错，绝不凭路径或哈希本身授予权限。`content_objects`、`content_grants`、`session_messages` 是 store 的最小账本映射。历史和正文同时适用于 Mac、网页及授权 CLI。

**理由：**服务代管正文和权限，使无本机文件访问能力的客户端也能发送、恢复与读取消息。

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

Review 创建时由服务在同一事务内读取该 Task 最大 Run rowid 作为 run_watermark（没有 Run 为 0）；禁止客户端指定或伪造。不可在有未结 Run 时写 Review。任务 done 前 store 必须确认没有未结 Run，且改动类 Task 最近 Review 是当前 revision、当前 watermark 的独立 pass；新 Run 或更新任务 revision 后须重新评审。store 不接受调用者自行指定 Run rowid。`GET /v1/tasks/{id}/runs` 与 `/reviews` 提供授权后的有序历史。

Decision 可从 open 或 answered 变 expired。open→expired 没有答复；answered→expired 保留 answer、answered_by、answered_via，不得改写或删除审计。expired 只取消尚未执行动作的资格，不撤销已记录的人的答复，也不能转回 answered 或 executed。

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

动作 parameters 是 JSON Schema 的受限子集：object、具名标量属性（string/integer/number/boolean）、required、additionalProperties=false；服务校验声明中 required 必须属于 properties，枚举值类型与声明一致，拒绝引用、脚本、嵌套或未知关键词，并在调用前按该 schema 验证 arguments。插件动作 HTTP 路径中的 id/action 必须与请求体完全一致，并且动作在该插件清单中声明；否则拒绝调用。扩展参数类型须另行版本化。面板清单只声明描述，实时数据用 `GET /v1/plugins/{id}/panels/{panel}` 获取。

插件 id 与其内部 panel/action id 均为 1–64 位字母、数字、`.`、`_`、`-`，首位为字母或数字；同一插件内唯一，可在不同插件重复。全局身份始终是有序对 `(plugin_id,panel_id)`，不可用拼接字符串猜测。RPC `panel.update` 只传该插件的本地 Panel，宿主从认证连接确定 plugin_id、拒绝未声明 id/kind，然后发布 WS `panel.updated` 的 `{plugin_id,panel}`；客户端按有序对更新。按钮 action 也按相同插件作用域解析。不得信任插件自报其他插件身份或跨插件覆盖面板。

**理由：**描述与数据分离，统一按插件和本地 ID 寻址，让通用客户端无需内置 Graph 或钉钉知识。
