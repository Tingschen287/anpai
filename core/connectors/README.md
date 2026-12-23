# Claude Code 连接器（M1 B3，I1 接线）

`service.ClaudeCode` 把下面的 `ClaudeConnector` 接到 `core.backend` 的 Connector 接口，
`python3.12 -m core.api` 默认以 `claude-code` 注册。账本、轮次、租约和状态都归后端，
适配层只翻译：连接器事件转 `Turn.output/event`，终态转 `Turn.finish/stopped`。

- 人工会话 workdir 相对服务的 `--workspace`，必须是其中已有目录，否则建会话 409。
- 建会话时服务先定 native id；第一轮用 `--session-id <id>` 让 Claude 建会话，之后 `--resume <id>`。
  执行器的 model、effort（low…max）按会话传。
- 子进程只继承下文白名单。`turn.environment()` 为支持回调的会话提供地址和绑定本会话的代理凭据。
  `PATH` 前加仓库 `bin/`，会话能直接跑 `anpai`。启动时传 `--allowedTools "Bash(anpai:*)"` 放行该命令。
- `LeaseGate` 绑定账本锁；每次向 CLI 写入或发送打断前，在同一把锁下核验资源、主体、句柄、有效期和 generation。
- 进程组确认消失时记 `execution_stopped` 证据，unknown 轮次才能经 owner 签名续接。

Python 3.12 标准库，POSIX 进程后端。没有 Windows 原生后端。

## 正常服务的执行器

正常启动注册 Claude Code（`claude-code`）、Kimi ACP（`acp`）、Codex（`codex`）、Grok（`grok`）和 OpenCode ACP（`opencode`）。服务先查 PATH，再查各 CLI 的常用安装目录，其中 OpenCode 查 `~/.opencode/bin`。服务执行带超时的 `--version`，按可执行文件和 60 秒有效期缓存结果。找不到、无法启动、超时、非零退出或没有版本输出均有明确原因。CLI 在会话中使用已有登录。
符号链接可指向查找目录清单之外，可被他人写入的目录中的 CLI 也可能被替换，这些属于本机同用户运行范围内的风险。

OpenAPI 为 `GET /v1/connectors` 的不可用记录声明了可选字符串 `unavailable_reason`，能力标为未知。窗口与获准的主管调用 `GET /v1/status` 时仍返回全局状态。其他会话使用回调凭据调用时，只返回服务、契约版本、绑定的会话 ID 及会话状态。保存 Bot、建 Session、派 Run 或续接遇到不可用执行器时，返回 HTTP 409，`error.code` 为 `CONFLICT`，`error.message` 带原因，另有 `error.request_id`。已有会话若已接收消息再发现 CLI 不可用，`GET /v1/stream/events` 会读到该轮 `session.turn_event`，其 `kind` 为 `error`，`payload` 含 `CONNECTOR_NOT_CONFIGURED`、`cli` 和 `reason`。

Kimi ACP 按配置传模型，`effort: default` 和旧配置中的 `low` 都使用 CLI 默认思考程度。Codex 按配置传模型和支持的思考程度。Grok 的 `default` 使用 CLI 默认思考程度。适配器在原生会话确认后将其 id 绑定到服务会话和输入资源。同一服务会话的下一轮沿用该 id。显式续接从会话锁定的 Bot 版本取执行器配置。外部事件会话只支持 Claude Code 的 `tool_policy`。

OpenCode 用 `opencode acp` 启动。新建与续接均通过 ACP 确认模型、思考程度和 `build` 模式，然后发送提示。支持 `low`、`medium`、`high` 和 `default`，档位由 Bot 配置锁定。OpenCode 和 Kimi 的同名原生会话分别绑定各自的资源。OpenCode 的原生续接独占、计划模式只读与沙箱能力仍待验证。服务图片投递仍受已验证组合表约束。

### 原生 CLI 子进程环境

- 运行环境：`HOME`、`PATH`、`USER`、`LOGNAME`、`SHELL`、`TMPDIR`、`LANG`、`TERM`。
- locale：`LC_ALL`、`LC_ADDRESS`、`LC_COLLATE`、`LC_CTYPE`、`LC_IDENTIFICATION`、`LC_MEASUREMENT`、`LC_MESSAGES`、`LC_MONETARY`、`LC_NAME`、`LC_NUMERIC`、`LC_PAPER`、`LC_TELEPHONE`、`LC_TIME`。
- 出网：`HTTP_PROXY`、`HTTPS_PROXY`、`ALL_PROXY`、`NO_PROXY` 和对应小写变量，及 `SSL_CERT_FILE`、`SSL_CERT_DIR`、`NODE_EXTRA_CA_CERTS`。
- CLI 路径包括 Kimi 的 `KIMI_CODE_HOME`、`XDG_CONFIG_HOME`、`XDG_CACHE_HOME`，Codex 的 `CODEX_HOME`，Grok 的 `GROK_HOME`、`XDG_CONFIG_HOME`、`XDG_DATA_HOME`，以及 OpenCode 的 `XDG_CONFIG_HOME`、`XDG_DATA_HOME`、`XDG_CACHE_HOME`。Claude 无额外专有变量。
- 本轮回调传入 `ANPAI_BASE_URL`、`ANPAI_SESSION`、`ANPAI_SESSION_AUTH=1`、`ANPAI_PYTHON` 和前置 `bin/` 的 `PATH`。外部事件会话和版本探测没有回调。CLI 用同一个会话值填 HTTP bearer 和 `X-Anpai-Session`，仅可访问服务允许的会话接口。普通执行者可查本会话状态，并按会话 trust 发起或查询自己的决定。审查会话可按原资源权限读取任务、Run 和 Review 历史，并提交 Review。写入决定或 Review 时，锁定版本和当前 Bot 的 trust 都须为 owner。主管按已有能力白名单。窗口令牌文件路径仅供窗口客户端使用。
- Claude 只支持 `HOME` 下原有的默认登录；启动环境设置 `CLAUDE_CONFIG_DIR`、环境认证、替代认证提供方或自定义网关变量时，启动前以固定错误拒绝，不剥离变量后回退到默认账号。其他 CLI 的白名单同样不含密钥变量。

## 轮次超时：活跃重置的空闲超时与总墙钟上限

四个连接器（`ClaudeConnector`、`ACPConnector`、`CodexConnector`、`GrokConnector`）把「无输出空闲超时」与「总墙钟上限」拆开：

- `turn_timeout` 是单轮总墙钟上限，生产默认 3600 秒（1 小时）。
- `idle_timeout` 是无输出空闲超时，生产默认 900 秒（15 分钟）。子进程每收到非空 stdout/stderr 字节，
  或每解析到一条有效 JSON-RPC / stream 事件（text、tool_call、tool_result、usage、心跳帧等），
  空闲计时都从该时刻重新开始（`turn.last_activity`）。
- 超时判定为 `now - last_activity > idle_timeout or now - started > turn_timeout`；失败码沿用原约定：
  未收到回执记 `receipt_timeout`，已收到回执仍在排空记 `drain_timeout`，随后按根身份核验强杀并回收进程组。
- 显式传入的 `turn_timeout` 仍严格生效；未显式传 `idle_timeout` 时取 `min(turn_timeout, 900)`，
  所以传入短 `turn_timeout`（例如单测里的 0.5 秒）的调用方行为与改动前完全一致。
- `wiring.production_connectors` 显式接线 `turn_timeout=3600, idle_timeout=900`。

持续输出 tool_call / tool_result 的长任务（例如 10 分钟、20 分钟的代码合并加测试）不再在 5 分钟时被误杀；
真正僵死、连续 15 分钟没有任何输出的任务仍会被安全终止并回收。

## 模型目录

`catalog.ModelCatalog` 为 `GET /v1/connectors?catalog=1` 提供只读目录，账本零改动、不建会话、不调模型。首版只实装两家能证明零密钥接触的探测，其余返回空列表和后端已验证的档位上限。

| 连接器 | 探测 | `models` | 连接器级 `supported_efforts` | `model_discovery_error` |
| --- | --- | --- | --- | --- |
| `opencode` | 两段。A：空隔离目录下固定命令 `opencode --standalone models`，加 `OPENCODE_DISABLE_MODELS_FETCH=1`，不传 `OPENCODE_CONFIG`、`--refresh`，不连现有后台服务，不调用 `session/new`。B：只由 `catalog.py` 读用户 `opencode.jsonc`/`opencode.json` 的键名 | A 的每一行标 `bundled`；B 取 `provider.<provider_id>.models.<model_id>`（顶层 `providers` 同理）拼成 `<provider_id>/<model_id>`，标 `configured`。同一 ID 两者都有时保留 `configured` | `default`、`low`、`medium`、`high`（复用 `OPENCODE_EFFORTS`） | 无 |
| `codex` | 空隔离 `HOME` 下 `codex debug models --bundled` | 只保留 `visibility == "list"` 或未标记的项，投影 `slug`/`id`，全标 `bundled`；模型级档位取上游 `supported_reasoning_levels` 与 `CODEX_EFFORTS` 的交集，`ultra`、`persistent` 不透传 | `low`、`medium`、`high`、`xhigh`、`max` | 无 |
| `claude-code` | 没有独立只读列表 | 空 | `default`、`low`、`medium`、`high`、`xhigh`、`max` | `unsupported` |
| `acp`（Kimi）、`grok` | 现有目录命令会读可能含密钥的本机配置，首版不启用 | 空 | `default` | `unsupported` |

「本机已配置」只表示模型以键名出现在该配置里，「CLI 自带」表示随二进制提供；账号能否调用仍取决于登录、订阅、网关和模型本身。

### 隔离边界

- 每次读取新建 `0o700` 临时目录，同时作为 `HOME`、`XDG_CONFIG_HOME`、`XDG_DATA_HOME`、`XDG_CACHE_HOME`、`XDG_STATE_HOME` 和工作目录，Codex 另把 `CODEX_HOME` 指向它。子进程环境只含上文的运行白名单去掉全部代理和证书变量（`*_PROXY`、`SSL_CERT_*`、`NODE_EXTRA_CA_CERTS`），OpenCode 另加 `ISOLATION_ENV`（全部 `OPENCODE_DISABLE_*`）和 `OPENCODE_DISABLE_MODELS_FETCH=1`。真实 HOME 下的凭据文件、环境里的密钥变量、`ANPAI_*` 回调变量和 `OPENCODE_CONFIG_CONTENT` 都到不了子进程，用户配置也不交给任何 CLI。
- 用户配置只经 `_user_config(env)` 按文件元数据定位（显式 `OPENCODE_CONFIG`，或 `~/.config/opencode/opencode.jsonc`、`opencode.json`），再由 `configured_models` 以 `O_NOFOLLOW` 打开一次，只接受不超过 512 KiB 的普通文件。受限的 JSONC 扫描器只保留 `provider.<id>.models.<model>` 的键名（允许注释和尾逗号），其余每个值都扫过即弃：`options`、`apiKey`、`headers`、`mcp`、`plugin`、`instructions`、`command`、`agent` 等字段的值从不保存，`{file:...}`、`{env:...}` 引用从不解析，任何值都不进日志、报错或返回。文档读不了、超限、尾随内容或不是合法 JSONC 时返回 `failed`。
- 模型 ID 按契约校验：1..160 字符，无空白、控制字符和孤立代理码位，不以 `-` 开头；CLI 输出不合规返回 `invalid_output`，配置里不合规的键名丢弃。
- 可执行文件复用连接器自己的 `CLIProbe` 解析和版本探测；`--version` 失败或找不到时不做目录读取，返回 `unavailable`。
- stdout 最多读 2 MiB，条目上限 2048（去重排序后截断），stderr 从不读取。解析异常返回 `invalid_output`，非零退出返回 `failed`。原始输出不进日志、API 报错详情或数据库。
- 每个连接器冷读超时 10 秒（真机 `opencode --standalone models` 约 1.3 秒）。子进程以 `start_new_session=True` 启动，清理时只对本次拉起的进程组 `killpg(pgid)` 发 `SIGKILL`，组长先退出而同组子进程仍持有管道时也一样；不扫描进程表，不向任何组外 PID 发信号。OpenCode 2.6.6 的 `--standalone models` 会 setsid 一个 `serve --stdio` 助手，不传用户配置时它随 CLI 退出；它不在本次进程组内，目录探测不会去动它。临时目录回收遇瞬时占用时短重试几次，仍失败就留给系统临时清理，不让读取失败。

### 缓存与并发

缓存键为 `(cli, 可执行文件指纹, 配置文件元数据指纹)`，内存缓存 60 秒，时钟可注入。同键并发请求合并为一次读取；`refresh=1` 绕过缓存，但仍与并发刷新合并。读取失败时返回该键上次成功的 `models`，没有则返回该连接器上次成功的 `models`，并附本次 `model_discovery_error`，所以编辑配置后刷新失败也仍显示上一次列表；`unavailable` 和 `unsupported` 按定义返回空列表。多个连接器的读取并发执行，各受自己的超时约束。

## 接口

```python
gate = LeaseGate(store.lease_status)  # 每个服务仅一个，所有连接器和终端共用
connector = ClaudeConnector(gate, model="claude-haiku-4-5")
session = connector.start(session_id, workdir, lease_id=lease_id, generation=generation, principal=principal)
turn = connector.send(session, turn_id, text, lease_id=lease_id, generation=generation, principal=principal)
for event in turn.read():
    pass  # 服务过滤、落账后分配 epoch/seq，再经 HTTP/WS 发布
turn.wait()  # 等待进程退出、管道排空；返回最终 turn.state
connector.interrupt(session, lease_id=lease_id, generation=generation, principal=principal)
new = connector.resume(session, new_session_id, lease_id=lease_id,
                       generation=generation, principal=principal, confirmed=True)
```

`start` 只建立句柄，不调用模型。每次 `send` 启动一个 print-mode 进程，
使用 `claude -p --input-format stream-json --output-format stream-json --verbose --include-partial-messages`。
提示作为一条 stream-json 用户消息经 stdin 发送（纯文本 stdin 会被 Claude Code 当作管道材料，不算用户本人的话）；
第二轮起加 `--resume <native id>`。
人工会话只继承上述白名单，并注入 `Session.env` 里服务签发的本轮变量，不整体继承服务环境；CLI 使用 `HOME` 下现有登录，不读、复制认证或改写 CLI 配置。
人工会话不传 sandbox/MCP 参数；权限只按 `allowed_tools` 放开（服务只放 `anpai`）。sandbox 能力声明 unknown。
主管 Bot 的人工会话另走下文「主管档」的受限启动。

## 外部事件档

owner 2026-11-11 定 B：接受工具白名单 + 隔离目录，不是强隔离。`service.ClaudeCode` 声明
`tool_policy`；Kimi ACP、Codex、Grok 和 OpenCode 暂为 `none`。测试专用 fake 的 `verified` 不代表真实 CLI 隔离。
Claude Code 2.1.322 的 `--help` 提供 `--tools`、`--allowedTools`、`--safe-mode`、`--restricted`、
`--strict-mcp-config`、`--no-chrome`、`--disable-slash-commands` 和 `--no-session-persistence`；
启动只允许 `Read,Glob,Grep`，工作目录为数据目录里逐事件新建的空目录，不添加其他目录。
只传账号的 `HOME`（供 CLI 使用已有登录）和系统默认 `PATH`；不传服务身份或发送凭据。
外部档按固定位置查找 Claude，忽略命令覆盖；不支持这些参数或缺少登录时，进程可能失败。
外部启动时逐次检查本机托管设置和远端策略缓存；文件损坏、无法读取、解析不确定、是符号链接或非普通文件，
以及含钩子、辅助命令或隔离目录以外的可访问目录时，外部会话不启动。
这些设置均不存在，或确认内容安全时，允许启动。
外部档用工具白名单和隔离目录降低外部文字诱导模型越权的风险，不是强隔离；不防能以本用户或管理员身份改本机文件的攻击者。
检查只看启动时本机能读到的托管策略；读取后到进程启动前，策略或目录仍可能被替换，启动后下发或刷新的策略也不在检查范围。
真实 HOME 仍用于登录；CLI 自身的认证缓存与日志是否写盘未实测。
会话不续接，服务仅接受结构化输出并保存为影子草稿。

`Session` 提供 id/workdir/resource_id/native_id/state/turn。
`Turn` 提供 id/state/process/stopped/drained、单消费者 `read(timeout)` 和 `wait(timeout)`。
`process.pid` 及 returncode 可供服务保存停稳证据。`read` 在进程排空后结束。
不记录 stderr；持续排空以防死锁。单个 NDJSON 记录上限 1 MiB。

## 主管档

主管人工会话不启用任何内置工具。查找和读取文件等执行工作必须派给小弟。
本地 stdio MCP 仅提供 `anpai status/ask/task/dispatch/run`，其中 `run` 保留旧派工入口。MCP 适配器把固定操作送到
`/v1/supervisor/tools` 或旧派工路由，服务继续逐项验证身份、参数和操作权限。会话凭据走子进程环境。
`tools/list` 按契约给出每个工具的完整 `inputSchema`（`change` 是布尔值、`owner_bot` 是 32 位 bot_id、`task_revision` 是整数）。
参数不符时适配器在本地就拒绝，`INVALID_REQUEST` 的 `message` 写出字段和期望类型（如 `anpai_task.input.change 应为布尔值`），
不回显传入的值，也不回显未定义的键名，只列出允许的字段。`status` 的返回附带 `supervisor_bot_id`（主管自己的 bot_id，
建任务时 `owner_bot` 填它）、`dispatch_roles`（当前可派的岗位名）和 `active_runs`（自己名下小弟任务的实时 Run 摘要，最多 20 条）。

### OpenCode ACP

`OpenCodeSupervisorProbe` 在空临时目录用 `--standalone debug config` 检查配置。发现插件、附加指令、用户自定义命令（`command`/`commands`）、用户自定义代理（`agent`/`agents`）或同名 `anpai` MCP 时拒绝启动。`debug config` 的目录来源只接受核验新建的空隔离目录，外部配置目录（可能带 `commands/`）一律拒绝。
`ISOLATION_ENV` 禁用项目配置、Claude Code 配置和技能、自动更新及文件监听。`OPENCODE_CONFIG_CONTENT` 禁用全部已发现的用户 MCP，默认拒绝所有工具。
`--standalone debug agents` 必须确认 `build` 不带自定义 `system`/`prompt`，且最后一条 `deny *` 后仅放行 `anpai_status`、`anpai_ask`、`anpai_task`、`anpai_dispatch`、`anpai_run`。
每轮启动前核验并使用同一可执行文件的绝对路径。结果缓存 60 秒，CLI 身份或环境变化会重新核验。仅修改用户配置时，缓存到期前可能仍使用旧结果。

每轮单独启动 `opencode acp`。外层进程不接收回调变量。`session/new` 和 `session/load` 仅通过私有标准输入的 `mcpServers` 把地址、会话凭据和认证标志交给本地适配器。
核验失败或回调不全时拒发。主管请求仍由 `SupervisorGate` 逐项检查。Kimi ACP、Codex 和 Grok 仍拒绝主管会话。

运行 `ANPAI_LIVE_OPENCODE_SUPERVISOR=1 python3.12 -m unittest tests.core.connectors.test_opencode_supervisor -v` 可验证本机 CLI 的配置和权限，不调用模型。

### Claude Code

启动参数为 `--tools ""`（内置工具集为空）、`--allowedTools`（五个 `mcp__anpai__*` 工具逐项列出）、
`--permission-mode manual`、`--permission-prompts none`、`--strict-mcp-config`、`--mcp-config`（只加载本地 anpai）、
`--settings`（关闭 hook、Claude.ai 连接器、自动记忆、Git 工作流上下文及 `@文件` 自动展开）、`--disable-slash-commands`、`--restricted`、`--no-chrome`。
`--restricted` 忽略用户、项目和本地设置。普通执行者仍传 `--allowedTools "Bash(anpai:*)"`。

`SwitchProbe` 读取本机 `claude --help`，只认独立选项行，并核对空工具集的语义、`manual` 和 `none`。
开关核验结果按可执行文件身份和环境缓存。每轮启动前重新核对，使用通过核验的绝对路径。
`--settings` 里的 `includeGitInstructions` 和 `CLAUDE_CODE_DISABLE_FILE_MENTIONS` 不写在 `--help` 中，只在本机 CLI 2.1.337 和 2.1.339 上用合成文件和本地假模型实测过。
CLI 升级后若不再认这两项，这两道限制会悄悄失效、启动不会被告警；空工具集仍由每次启动前的 `--help` 证明。这两项靠行为探针测试保证，运行时不核对。
会话 `system/init` 回报的 `tools` 与主管白名单不完全一致时（多出或少报），只记一条服务日志警告并列出差异工具名和 CLI 版本；完全一致记调试日志，收不到 `system/init` 或没有该字段也记警告「未能核对」，不当成通过。工具名和版本格式不符时只记类型、不写原值。该自检只进日志，不拦启动、不改启动参数、不上界面。
缺少开关、CLI 不可用、带额外参数的启动覆盖、无法确认或可能覆盖白名单的本机及缓存托管策略均拒绝。
托管策略检查覆盖启动前可读的本机设置与远端缓存。

主管能力清单：

| 来源 | 限制 |
| --- | --- |
| 原生读、搜、写、执行及网络工具 | `--tools ""` 关闭全部内置工具，CLI 帮助未证明空工具集时拒绝启动。 |
| 斜杠命令和技能 | `--disable-slash-commands` 关闭。 |
| `@文件` 自动展开 | `--settings` 内设置 `CLAUDE_CODE_DISABLE_FILE_MENTIONS=1`；本机 CLI 的合成文件探针验证相对与绝对路径均未自动读出。 |
| hooks 与插件 | 显式关闭 hooks；受限模式忽略用户及项目设置、不启动插件语言服务器。托管 hooks、额外托管 MCP 或未知托管设置会使启动被拒绝。 |
| MCP 和连接器 | 严格只加载本地 anpai；显式关闭 Claude.ai 连接器及 Chrome，人工权限提示关闭。 |
| 自动记忆和指令文件 | 关闭自动记忆；本机受限模式的合成探针没有加载用户或项目 `CLAUDE.md`。 |
| Git 上下文 | `includeGitInstructions: false` 关闭 Git 工作流上下文；本机合成探针未再观察到自动 `git log`。CLI 自身仍会为配置安全检查自动运行 `git ls-files`，这不是模型可选工具。 |

这是 CLI 工具限制，不是操作系统沙箱。已有会话的历史，以及服务主动提供的岗位说明，仍可能包含先前提供的文件内容。

## 标准事件与取消

事件为 `{type,data}`，服务补充全局 version/epoch/seq，不能直接发裸事件到 WS。

| 原始事件 | 契约事件 |
| --- | --- |
| stream_event/text_delta | session.output，chunk/UTF-8 字节 offset |
| assistant/message 文本快照 | 无对应增量时补正文，避免正文重复 |
| assistant/tool_use、user/tool_result | session.turn_event，tool_call/tool_result |
| 最终 result.usage | usage，本轮 input/output；未报告为 null，忽略累计 modelUsage |
| 最终 result，is_error=false | done / succeeded |
| 最终 result，is_error=true | error / failed；退出码 0 也不算成功 |

所有事件固定携带启动时的 session_id/turn_id。thinking 不进入正文。
权限拒绝保留在终态 payload，tool_result.is_error 原样保留；done 不保证工具成功。
SIGINT 发给独立进程组后标记 cancel_pending；最终 error result 是 interrupted 回执。
取消请求后及回执后的事件均 late=true，归原 turn；重复 result 不修订首个结果。
取消后的非错误 result 不算取消回执；但打断确已送达、CLI 退出且已观察到的后代均确认结束时，
可以凭停稳证据结算 interrupted。无法确认结束则为 unknown，继续禁止下一轮写入。

启动时记录根进程 PID、启动时间、UID、进程组和系统会话；对根进程组发送 SIGINT 或超时强杀前，
在与 poll/wait 相同的锁内重新核对身份，并拒绝不安全的组或会话。轮次运行时约每秒只读一次
进程表，累计核实过的后代身份，即使它们后来脱离父子链也可在打断后逐个核实并收尾。
Claude 沿用主线的停止路径。它扫描私有系统会话时只纳入当前用户的进程，
可能漏掉已脱离父子链、换了进程组且属于其他 UID 的同会话孤儿。Codex 和 Grok 扫描所有 UID。
收尾发信号前逐个复核身份。已知局限：核对身份与实际发信号之间，如果系统恰好复用了进程号，
仍可能把信号发给新进程；这个间隙的长短也受系统调度影响。
自然结束不收尾这些后代。采样随轮次结束停止，没有常驻采样线程。
已知局限：命令在一个采样间隔内脱离父子链并另起系统会话，可能从未被观察到，不能保证发现或结束它。
这类进程在轮次自然结束时同样会留下、同样不受阻拦，产品从未对它作过保证；契约里的停稳证据针对
服务拉起并能观察到的 CLI 进程及其后代。为极少见的情形把所有带命令的打断都判 unknown，会让打断重新变得不可用。
多轮并行时应改为全服务每秒共享一份进程表；发信号前仍需逐个复核身份。

进程死亡、损坏协议、缺少 result、启动失败、超时均 unknown；不重试或自动重放。
超时只在根身份仍匹配时强杀原进程组；若未确认停稳，stopped=false，继续禁止写入。
原 unknown Session/Turn 永不因续接改判。`resume` 只建新句柄，下一条人类消息才调用 CLI。

## B1 服务接线责任

1. 服务是唯一写入者。所有 ClaudeConnector 和受管终端共用一个 LeaseGate；
   租约 acquire/renew/release 与接管也持有 `gate.lock`，在入队及实际 send 时核验身份和 fence。
   `LeaseGate.hold` 直接接 `Store.lease_status`；缺失、过期、撤销或旧 generation 一律拒绝。
   活动/未解决 unknown turn 按 resource 跨 Session、跨连接器互斥；换租约不能绕过。
2. 服务按契约将临时 resource 与 `(claude,native_id)` 原子绑定，续接记录共用 resource。
   连接器另有 native/resource 冲突检查。裸终端 Claude 不受本服务控制，须代理输入或只读。
   进程内 gate 不能替代服务单实例锁和持久 store 约束。
3. 服务负责消息幂等、唯一 turn_id、正文过滤/秘密遮蔽、历史及 Session/Turn 状态落账。
   过滤只是兜底；跨事件或跨行拆开、无固定形状、经编码的秘密不保证能识别，必须先做源头隔离。
   保存取消回执或停稳证据再转换账本终态；连接器本身不写 SQLite 或日志文件。
4. `confirmed=True` 是受信内部调用，服务必须先验证并消费绑定的 owner 签名证明，
   保存 unknown resolution，再创建新 Session；不能直接映射客户端传来的布尔值。
   重启恢复用持久记录构建 unknown Session，先核实原进程树已停，再传 `stop_verified=True`。
   没有可信停稳证据就保持阻塞。新 gate 不会启动或恢复任何旧进程。

## 验证

```sh
python3.12 -m unittest discover -s tests/core/connectors -v
ANPAI_REAL_CLAUDE=1 python3.12 -m unittest discover -s tests/core/connectors -v
```

默认全为假 CLI，真机测试跳过。显式启用才使用现有登录和 haiku，固定两次调用，
验证中文流和 native resume 上下文；不创建新认证环境，不读取认证文件。
连接器部分覆盖 M1 测试点 03、08、09、10、11、20。
完整 App/API/签名证明及真实故障验收仍由 M1 集成执行，不能以这些单测代替。

## Codex CLI 连接器

`CodexConnector` 与上面的 `ClaudeConnector` 共用 `LeaseGate`、`Session`、`Turn`。
服务仍是唯一写账本的人；连接器只翻译事件。原生线程 id 记在 `("codex", thread_id)` 下，
不跟 Claude 的 native id 混用。`capabilities.service_lease_required` 为 true。
sandbox 声明 unknown：不传 `-s`，也不传任何跳过确认的参数
（`--dangerously-bypass-approvals-and-sandbox`、`--dangerously-bypass-hook-trust`、
`--approve-for-me`、`--full-auto`）。不读、不复制认证，不改 `~/.codex`。
子进程按上述白名单使用现有登录环境，只额外带上本轮允许的 `Session.env` 回调变量。

每次 `send` 起一个进程，提示从 stdin 送（参数是 `-`），不放进 argv。
模型必须显式 `-m`，思考程度必须是 low / medium / high / xhigh / max 之一，
用 `--config model_reasoning_effort="<值>"` 只覆盖这一次进程。
缺模型或缺思考程度直接拒绝，不让 CLI 去读配置里的默认值。

- 第一轮：`codex exec --json --color never --skip-git-repo-check -m <model> --config ... -C <workdir> -`
  CLI 在 `thread.started` 里分配 `thread_id`，连接器不能预分配。
- 之后：`codex exec resume --json --skip-git-repo-check -m <model> --config ... <thread_id> -`
  （`codex exec resume` 没有 `-C` / `--color`，工作目录用子进程 cwd）。
  `--skip-git-repo-check` 只允许非 git 工作区，不跳过命令确认。

| Codex JSONL（0.165） | 契约事件 |
| --- | --- |
| `item.*` / `agent_message` 文本 | session.output；同一 item 只补新增后缀 |
| `reasoning` | 不进正文 |
| `command_execution`、`file_change`、`mcp_tool_call`、`web_search`、`collab_tool_call`、`todo_list` | tool_call，完成时再 tool_result；`declined` 记入终态 permission_denials |
| `turn.completed` | usage，然后 done / succeeded |
| `turn.failed` | usage（没有则为 null），然后 error / failed |
| 取消之后的 `turn.completed` | 不是取消回执；等待停稳证据 |
| 取消之后的 `turn.failed` | interrupted 回执 |

用量按计费口径，事件里只有本轮四个契约字段：

- `input_tokens` 含 `cached_input_tokens` 时，先减去缓存读。缓存读不进 input。
- 只有裸整数或单独的 `total_tokens` 时，全部计入 input，output 记 0。
- 缺了的分量记 null，不用 0 假装知道。`reasoning_output_tokens` 是 output 的子集，不另加。
- CLI 给的是这条线程的累计快照。同一进程里按 native id 减上一笔，事件报本轮增量。
  进程重启后没有基线，下一笔按全量报，宁高勿低。

SIGINT 打到独立进程组后标 cancel_pending。取消请求之后的事件 `late=true`，仍归这一轮。
Codex 和 Grok 共用独立的停止路径。根进程已退出、原私有系统会话和进程组内没有活进程、
已观察到的后代全部停止、输出解析和收尾均成功时，才给出停稳证据。送出打断后，
CLI 按预期退出或经身份核验强杀且已确认停稳，记为 interrupted，可继续写入。
自然超时、异常退出、缺终态、畸形记录（含终态之后的记录）及无法核实的身份均记为 unknown，拦住续写。
打断未送出仍保持 running。自然结束时仍活着的已知后代会阻止续写，连接器不会清理这些后代。
Linux 进程快照包含会话编号。macOS 上无关进程的会话编号若不可读，可能阻止打断或导致 unknown。
原 unknown 会话不因 `resume` 改判，`resume` 不调用 CLI。

```sh
python3.12 -m unittest discover -s tests/core/connectors -v
ANPAI_REAL_CODEX=1 python3.12 -m unittest discover -s tests/core/connectors -v
```

真机测试默认跳过。打开后用现有登录，显式 `-m gpt-6-luna`（可用 `ANPAI_CODEX_MODEL` 覆盖）
和思考程度 low，固定两次调用，验证中文流和 `exec resume` 上下文。
覆盖 M2 测试点 11（用量口径）和 18（Codex 事件与续接；真机两次调用默认不跑），
以及连接器侧与 M1 03、08、09、10、11、20 相同的流、回执、unknown、续接和租约。
不代替服务接线后的整单验收。

## Grok CLI 连接器

`GrokConnector` 使用与 Codex 相同的采样和停稳规则。两家都受上文所述采样盲区、
PID 复用窗口和多轮扫描开销影响。复评报告过 Codex 强杀和 Grok 停止测试偶发落入 unknown，
两条测试均已补充退出码和停稳失败原因。
macOS 上查询会话号报告进程消失时，若进程表仍列出该 PID，会短暂等待并重新核对。持续无法确认仍会拦住续写。

首轮由连接器选定原生会话 ID 并传给 CLI。Grok 出现模型或工具事件，或该工作目录、该 UUID
对应的原生会话日志已经建立，即使用 `--resume`。首轮提前结束且两种证据都取不到时，禁止再次
写入并返回 `SESSION_START_UNCONFIRMED`；需要先人工核实，避免重建已有 ID 或丢失上下文。
普通日志文件的内容目前未核对会话编号。放在指定 UUID 目录中的其他会话日志仍可能触发续写。
FIFO 只写入一部分时，直到全部读者确认停止或写端确认没有读者，才关闭写端；无法确认时保留
写端并标记 unknown。当前回收线程只短时重试：迟退的读者可能留下写端和 FIFO，直到下次发送；
服务突然退出时写端会关闭，仍在读取的进程可能把半条输入当成完整输入。修复需要服务外的独立
回收进程持有写端，直到读者全部退出；该进程可能长期存活，本轮按止损要求未引入。连接器不修改
CLI 全局配置。
