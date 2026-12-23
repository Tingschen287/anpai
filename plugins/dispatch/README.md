# Dispatch Policy 插件（`dispatch`）

`dispatch` 是方案 A 一期的**独立只读派工策略插件**：把独立派工 `routing.json` / `owner-rules.json` / `project-rules.json` / `dispatch-config.json` 的选人、规则合并、跨厂商评审与双机选机逻辑封装成纯只读建议进程。安排内核仍是唯一执行者；本插件不派单、不写账、不批准、不改评审结论。

## 安全与依赖边界

- **纯标准库**：只用 Python 标准库；不 import `core`，不 import `sqlite3` / `_sqlite3`（通过 `scripts/checks/deps.py`）。
- **零副作用**：不写文件（`run` 带 `-B`，入口同时设 `sys.dont_write_bytecode = True`），不访问网络，不执行业务 CLI，不读账本或指标数据库，不派生采集器。
- **唯一子进程是只读 git**：git 来源下只执行 `git rev-parse <ref>`、只读存在性检查 `git cat-file -e <commit_sha>:<path>` 与 `git show <commit_sha>:<path>`，带超时、`GIT_OPTIONAL_LOCKS=0`、`GIT_TERMINAL_PROMPT=0`，不 `checkout`、不写索引。单次刷新 git 读取共享总预算默认 0.38s（四个 `git show` 并行拉取同一不可变 commit 的文件），留出 500ms 建议总预算余量。
- **零事件、零面板、零动作**：`manifest.json` 的 `events` / `panels` / `actions` / `subscriptions` 均为空数组，`permissions` 仅 `["dispatch.advise"]`，`activation` 为 `["startup"]`。
- **进程兼容性**：宿主以 `PATH=os.defpath` 启动 `["python3", "-B", "plugin.py"]`（macOS 上可能是 `/usr/bin/python3` 3.9），代码兼容 Python 3.9–3.12 标准库，且不依赖 `HOME` 或服务凭据环境变量。

## NDJSON JSON-RPC 接口

一行一个 UTF-8 JSON-RPC 2.0 对象（单行上限 1 MiB），`stdout` 只输出协议帧。`id` 必须是正整数且一连接内不重复。

| 方法 | 时机与参数 | 返回 |
|---|---|---|
| `initialize` | 首个请求，`protocol_version: 1`（`plugin_id` 为字符串） | `{"protocol_version": 1, "capabilities": ["dispatch_policy"]}` |
| `dispatch.advise` | 初始化完成后，参数严格符合 U2 `DispatchAdviseInput`（`additionalProperties: false`） | 严格 9 字段 `DispatchAdviseResult` |
| `shutdown` | 初始化完成后 | `{"accepted": true}` 并 flush 后退出（退出码 0） |

错误码遵循插件契约：解析失败 `-32700`、请求形状非法或重复 id `-32600`、未初始化/重复初始化 `-32001`、未知方法 `-32601`、`dispatch.advise` 参数不合契约 `-32602`、内部评估失败 `-32603`（错误消息不含路径、任务内容或堆栈）。宿主传入任务原文、会话 ID、凭据或本机路径等额外字段会被 `-32602` 拒绝。

`dispatch.advise` 返回字典字段固定为：
`request_id`（原样回显）、`policy_version`、`decision`（`"allow"` / `"pause"`）、`pause_reason`（`string | null`）、`ranked`、`unregistered_models`、`cooldowns`、`rework_notice`（`string | null`）、`warnings`。`ranked` 中每个 `bot_id` 都来自本次请求的 `candidates` 且不重复，长度上限全部满足契约（`ranked`/`unregistered_models`/`cooldowns` ≤ 128，`warnings` ≤ 64）。

## 策略来源与只读热更新

### 1. Git 仓已提交来源（默认推荐）

环境变量（或构造 `PolicyAdapter(repo=..., subdir=..., ref=..., env=...)`）：

- `ANPAI_DISPATCH_POLICY_REPO`：git 仓路径（绝对路径）。
- `ANPAI_DISPATCH_POLICY_SUBDIR`：策略目录在仓内的相对路径，默认 `skills/dispatch`。
- `ANPAI_DISPATCH_POLICY_REF`：可选，默认 `main`（解析为 `refs/heads/main`，也可指定其他分支 ref）。

每次请求前只做轻量 `git rev-parse refs/heads/main` 检查 HEAD commit SHA：

- **HEAD 未变**：直接使用当前内存中已验证的策略元组（热路径不重新解析、不重跑自检；实测约 30–40ms）。
- **HEAD 变化**：用固定住的 `<commit_sha>:<subdir>/<file>` 读取四个文件并解析、自检。**从不读工作区文件**，因此未 `add` 的改动、已 `git add` 但未 commit 的暂存改动、以及未合并进 `main` 的其他分支改动都**绝不生效**。
- **子目录也只按已提交树判定**：显式指定了 `subdir` / `ANPAI_DISPATCH_POLICY_SUBDIR` 时固定使用该子目录；未显式指定（默认 `skills/dispatch`）时，用 `git cat-file -e <commit_sha>:<subdir>/routing.json`（必要时再查 `<commit_sha>:routing.json`）在**已提交树**中判定子目录并按 commit SHA 缓存结果，绝不因未提交的工作区文件增删、删除或 `git add` 而改变子目录选择，`self.subdir` 属性本身也永不就地改写。
- `policy_version` 为已验证的 commit SHA。

### 2. 离线快照目录来源（离线单测 / 固定快照）

设置 `ANPAI_DISPATCH_POLICY_DIR`（或构造 `PolicyAdapter(snapshot_dir=...)`）指向直接存放四个 JSON 的目录。每次读取这 4 份文件内容计算 SHA-256 作为指纹与 `policy_version`；内容指纹变化时整套解析 + 自检，通过才原子替换；未变化不重解析。显式 `snapshot_dir` 参数优先于显式 `repo`；环境变量中 `ANPAI_DISPATCH_POLICY_DIR` 优先于 `ANPAI_DISPATCH_POLICY_REPO`。**防撕裂**：读快照先做连续双读字节一致性检查，自检后再复核四文件字节与最初读取完全一致；不一致最多重试一次，仍不一致则拒绝安装混版、保留上一已验证版本并告警（按瞬时错误处理，不缓存失败指纹）。

### 3. 与 U2 `PluginHost(plugin_env=...)` 的环境变量桥接

U2 宿主只放行 `DISPATCH_PATHS` 中的绝对路径变量（`ANPAI_DISPATCH_CONFIG_PATH`、`ANPAI_DISPATCH_POLICY_PATH`、`ANPAI_DISPATCH_REGISTRY_PATH`、`ANPAI_DISPATCH_MODELS_PATH`）。为此本插件额外接受 `ANPAI_DISPATCH_POLICY_PATH` 作为后备来源（仅在前两者都未设置时生效）：

- 路径带 `.git`（或裸仓 `HEAD`）：按 git 仓根目录处理，子目录严格由该提交树里的 `git cat-file -e` 结果决定（不看工作区 `routing.json` 是否存在）。
- 普通目录（非 git 仓）：直接作为快照目录处理（若显式给了非空子目录参数则拼接该子目录）。
- 路径是 JSON 文件：取其父目录作为快照目录。

宿主侧配置示例：`PluginHost(..., plugin_env={"dispatch": {"ANPAI_DISPATCH_POLICY_PATH": "/path/to/policy-repo"}})`，并在授权中启用插件且 `grants` 包含 `dispatch.advise`。

### 四个策略文件

- **必需**：`routing.json`、`owner-rules.json`（缺失即加载失败，Fail-Closed）。
- **可选**：`project-rules.json`（缺失按 `{"projects": {}}`）、`dispatch-config.json`（缺失按 `{}`，其 `routing` 阈值深合并到内置默认阈值：`laptop_cpu_pct=85`、`laptop_mem_pct=85`、`mac_cpu_pct=80`、`mac_mem_pct=80`、`max_slots=3`、`stale_after_s=30`）。

## 内置自检与原子切换 / 告警暂停

`self_check(routing, owner_rules, project_rules, config)` 返回问题字符串列表（空列表 = 通过，不抛异常、不改入参）；`validate_policy` 做严格结构校验。自检包含：

1. **合法角色/执行者引用**：`roles` 的 `primary`/`overflow`/`last_resort`/`author_rule_only`、规则里的执行者列表（先按 `executor_aliases` 归一）、`review_author_rules`、`executor_aliases` 目标都必须存在；规则 `roles` 必须存在于 `routing.roles` 或为 `"*"`；规则 id 非空且不重复，`disable` 不与同条 `add`/`prefer`/`demote` 冲突。
2. **规则日期与时区**：`since` 必填，`until` 可空；接受 `YYYY-MM-DD`（闭区间含当天）或**带时区** ISO-8601（`Z` 或 `±HH:MM`，`[since, until)` 左闭右开，跨时区按 UTC 瞬间比较）。无时区的日期时间、非法时区偏移、`until` 不晚于 `since` 一律拒绝。
3. **前向兼容与未知禁令 Fail-Closed**：未知排序/权重字段（如 `weight_v2`、`weight`）和 `_` 说明键忽略；但规则里出现 `forbid*`、`deny*`、`block*`、`hard_*`、`require_approval*` 等无法识别的硬限制键，或非布尔 `hard`，一律判自检失败，宁停不放。
4. **模型级 `opus` 硬禁令不可被普通规则放开**：代码硬编码按模型名（含 `model_aliases` 归一后模型名）及执行者 `argv` 中的 `--model` / `--model=` / `-m` / `-m=` 参数值匹配 `opus`（统一 `strip().lower()` 大小写不敏感，并合并 `forbidden_model_patterns` 配置），不依赖 `owner-rules.json` 是否写了 `opus-needs-owner-nod-1210`。自检用内存合成样例（含 4 种 `argv` 隐藏 Opus 写法）+ 当前策略内全部 Opus 执行者验证：普通与点名路径都绝不进入候选。
5. **项目规则永不绕过全局禁令**：生效全局规则留下的 `disable`（及全部 `hard: true` / `opus-needs-owner-nod-1210` 规则的 `disable`）在分层合并前先从项目规则的 `primary`/`overflow`/`add`/`prefer` 中剔除并写 `warnings`，分层后再复查。全局规则彼此之间保持独立派工的「后一条显式规则可覆盖前一条普通 disable」语义；硬规则 `disable` 不被普通规则覆盖。
6. **待切换配置阈值校验与 7 种双机选机固定样例**：强制校验 `laptop_cpu_pct` / `laptop_mem_pct` / `mac_cpu_pct` / `mac_mem_pct` 均在 **`(0, 100]`**，`max_slots >= 1`，`stale_after_s > 0`（如 `mac_cpu_pct=101`、`max_slots=0` 一律拒绝）。固定样例按**待切换 `dispatch-config.json` 的实际合并阈值**构造边界负载数据并调用 `route_host(config=待切换配置)`，断言 `decision` / `recommended_host` / `route_reason`、阈值触发行为与 `mac_high` 的 `pause_reason` 前缀，以及续派钉住离线笔记本不换机。

**热切换原子性**：候选策略在局部变量里完整构造为冻结的 `PolicySnapshot`（含 `policy_version`、`routing`、`owner_rules`、`project_rules`、`config`），自检全过后**严格在 `self._lock` 内**做一次引用替换；`refresh_with_status()` 在同一锁内原子返回 `(snapshot, error)`，避免外部分别读字段造成错配。每次 `advise` 只读取一次返回的引用并贯穿整次计算，旧快照对象不被原地修改，**单次请求内绝不混用两版**。

- **自检失败且已有旧版**：保留上一个已验证版本，正常按旧版给建议，`warnings` 明确写明「热更新自检失败，已保留上一已验证版本」及原因；`policy_version` 仍为旧版 SHA/指纹。**只有确定性内容/自检失败**（`SelfCheckError`：JSON 语法/编码、结构/引用/日期/阈值自检失败，以及经 `git cat-file -e` 确认已提交树缺失必需文件）才按失败 token 缓存（避免每单重复解析坏版本拖爆 500ms），一旦 HEAD/指纹再次变化立即重试。**任何 `git show` 超时（`TimeoutExpired`）、IO 异常、预算超时、临时仓库错误或快照防撕裂拒绝都属于瞬时错误，绝不把该 SHA 标死缓存**——下一请求即使 SHA 不变也立即重试拉取（若首次加载就遇到瞬时超时，下一单无需新提交即可恢复）。
- **首次加载就自检失败（从未成功过）**：进入**告警暂停态**——`decision="pause"`、`pause_reason` 说明策略自检失败告警暂停、`policy_version="unverified"`、`ranked=[]`、`warnings` 给出告警。之后只要提交了合法策略，下一单自动自检通过并切到新版恢复。

## 选人、评审、缺口与提示语义

### 名单与规则合并

- 应用顺序：**基础名单 → 全局生效规则 → 项目生效规则 → 全局硬禁令 / 全局 `disable` 与 `opus` 禁令复查**。
- 支持 `primary` / `overflow` 替换、`add`（未在主力中的追加到主力末尾，在兜底的挪入主力）、`prefer`（按列出顺序提前，可将 `executors` 中已定义但不在名单内的执行者拉入，但不能绕过冷却、`roles_only`、能力档、全局禁令、`author_rule_only` 规则）、`demote`（挪到末尾）、`disable`（移除）；多条规则按文件顺序后者胜出。
- `author_rule_only` 与 `last_resort` 不进常规轮流：未被本次作者规则邀请的 `author_rule_only` 不出现；`last_resort` 在前序全部筛完后追加在末尾（同样受 `disable`、冷却、`opus`、`roles_only` 约束）；被 `review_author_rules` 邀请的执行者可以突破保留限制提到最前。
- `roles_only` 与 `code`/`code-hard` 的 `can_run_commands: false` 属于执行者定义约束，项目 `prefer` 也不能绕开。
- 生效时间以请求 `at_utc`（UTC `Z`）为准；项目规则按显式 `project_key` 查找 `project-rules.json.projects`。契约刻意不传 `cwd` 本机路径，因此 `project_key=None` 时不做路径前缀猜测，只用全局规则；未知 `project_key` 记 warning 后只用全局规则。

### 映射回本机员工与未登记模型缺口

策略先产出**执行者名顺序**（纯函数 `recommend_executors`），再按下列顺序映射到请求 `candidates`（员工）：

1. 精确匹配 `(model, effort)`（模型大小写不敏感；思考档支持英文 `low/medium/high/xhigh/max` 与中文 `低/中/高/更高/最高` 等价换算；策略执行者未声明 `effort` 时直接按模型匹配）。
2. 次优按 `model` 匹配（在 `reason` 注明思考档差异）。

- **执行者级 `disable` 只禁被点名执行者，不误杀同模型同伴**：`disable` 列表是执行者名（先经 `executor_aliases` 归一），只从执行者顺序中移除该执行者；不再把「被禁执行者的 `model`」扩展为整模型封禁。因此共享同一 `model`（如 `gpt-6.2-sol`）但未在 `disable` 中的另一执行者（如 `codex-jwipc-sol-review` 对被禁的 `codex-sol-high-review`）仍会进入 `ordered_names` 并正常映射到对应员工（精确 `(model, effort)` 优先区分档位）。只有**模型级硬禁令**（`forbidden_model_patterns` / `opus` / `model_aliases` 归一后命中）才按模型封禁所有同名候选员工。
- `attempted` 中出现的 `bot_id` 视为本次已尝试过，跳过不再排入。
- 策略排入候选且通过禁令筛选的执行者，若本机 `candidates` 中没有对应 `model`（且非冷却跳过），**绝不放进 `ranked`**，写入 `unregistered_models`：`{model, executor_name, role, reason}`，`reason` 形如 `派工推荐了未登记模型 <model>，请先登记对应员工`。若该 `model` 在 `candidates` 中已登记、只是对应员工已排在 `ranked` 前位或已在 `attempted` 中，则不误报为「未登记模型」。被 `opus` 或规则 `disable` 排除的执行者不是候选，同样不会误报成「未登记模型」。
- 若映射后 `ranked` 非空：`decision` 取首选员工路由的结果（首选可派为 `allow`）。若 `ranked` 为空（全部推荐模型未登记、或全部被尝试/冷却/规则排除）：`decision="pause"` 并写明原因——与「有合格备选标明选了谁，没有则暂停本单」一致。
- `cooldowns`：U2 RPC 入参不含冷却账本字段，本插件也不读数据库/账本，因此 **RPC 返回的 `cooldowns` 恒为 `[]`**（不编造冷却截止时间）。在 Python 内直接调用 `PolicyAdapter.advise(params, cooldowns=...)` 或 `recommend_executors(..., cooldowns=...)` 时可传入冷却映射（支持执行者名、`cooldown_group` 或 `group:<组名>` 键），同组冷却会展开剔除对应成员并在 `cooldowns` 中输出 UTC Z 的 `until_utc`。

### 跨厂商评审（`mode == "review"` 且传入 `review_author`）

- `review_author` 为 `{role, model, vendor}`。按 `routing.json.review_author_rules` **文件键顺序取第一条命中**：`role:<role>` 匹配作者角色、`vendor:<vendor>` 匹配作者厂商、其他键按作者模型名精确匹配。厂商识别顺序与独立派工一致：显式 `vendor`（支持 `openai→gpt` 等常见别名归一）→ 模型前缀（去掉网关前缀后识别 `gpt`/`claude`/`gemini`/`grok`/`kimi`/`glm`/`minimax`/`deepseek`/`meta`）→ 单厂商命令行。
- 命中的指定评审者（`invited`）若未冷却、未被全局/项目 `disable`、非 `opus`、`roles_only` 允许，提到第一位（即使它在 `author_rule_only` / `last_resort` 中）。
- 其余候选在策略顺序基础上稳定分组：**不同厂商候选 → 厂商未知候选 → 同厂商候选**，同档内非 `last_resort` 优先于 `last_resort`。多个作者规则命中不同评审者时取表序第一条。
- **同厂商退回告警（普通与点名分支都覆盖）**：最终 `ranked` 首选与作者同厂商（或同模型）时，在 `warnings` 写入明确原因。非点名分支原因如：规则指定同厂商、跨厂商模型未在本机登记、跨厂商候选已尝试/冷却/被禁用或策略无跨厂商候选；**点名分支（`pinned_executor`）若指定了与作者同厂商的评审者，也明确告警原因**（点名保留指定员工、未自动改派跨厂商），文案同时包含「同厂商」「同一家」「原因」便于检索。

### 观察期打回提示

`rework_rounds >= 2` 时输出 `rework_notice`（说明累计轮次与「观察期仅提示」），**不修改排序、不改变 `ranked`、不阻断派工（`decision` 不因它变为 `pause`）**；`rework_rounds` 为 0 或 1 时 `rework_notice` 为 `None`。`rework_notice` 纯由请求轮次决定，策略告警暂停时也照常返回。

## 7 种双机选机场景（纯函数 `route_host`）

`route_host(host_metrics, *, macos_only=False, pinned_host=None, config=None)` 纯函数只看入参，不改入参，返回 `HostRouteDecision`（属性 `recommended_host` / `host`、`route_reason`、`decision`、`pause_reason`、`warnings`，同时支持字典下标访问和 `.to_dict()`）。

`recommended_host` 始终为 `"mac"` 或 `"laptop"`（契约不允许 `null`），通过 `decision` / `pause_reason` 表达是否暂停：

| 场景 | 条件 | `recommended_host` | `route_reason` | `decision` / 说明 |
|---|---|---|---|---|
| `default_laptop` | 非 `macos_only`、无钉回；笔记本 `net_ok=true`、`samples>0`、CPU/内存齐全、`age_s <= 30`、CPU<85%、内存<85%、槽位<3（未满） | `laptop` | `default_laptop` | `allow` |
| `laptop_high` | 笔记本在线新鲜但 CPU≥85% 或内存≥85% 或槽位满（≥3 / `slots_max`） | `mac` | `laptop_high`（Mac 也超线时 `mac_high`；Mac 缺样时 `metrics_unavailable`） | Mac 健康则 `allow`，否则 `pause` |
| `laptop_offline` | 笔记本 `net_ok=false` 或 `age_s > 30` | `mac` | `laptop_offline`（Mac 缺样时 `metrics_unavailable`） | Mac 健康则 `allow`，否则 `pause` |
| `macos_only` | 执行者 `macos_only: true` 或 GPT（`vendor=gpt` / `gpt-` 模型）新单 | `mac` | `macos_only`（Mac 超线时 `mac_high`） | 直指 Mac 并过 Mac 安全阀 |
| `mac_high` | 落到 Mac 时 Mac CPU≥80% 或内存≥80% | `mac` | `mac_high` | `pause`，`pause_reason` 以 **`Mac 负载超线`** 开头 |
| `resume_pinned` | `pinned_host` / `pinned_executor` 指定原机（`host` 非空） | 原机 `mac` 或 `laptop` | `resume_pinned`（原 Mac 超线落 `mac_high`） | 钉回原机，绝不换机；原笔记本离线/超时/缺样时 `decision="pause"` 且 `recommended_host` 仍为 `laptop` |
| `metrics_unavailable` | 采样整体不可用、或笔记本无有效样本（非明确离线） | 不自动选 `laptop`，回落 `mac` | `metrics_unavailable` | Mac 有有效健康样本则 `allow` 建议本机；**Mac 样本也缺失/不可信时 `pause`，`pause_reason` 提示「无法核实负载」** |

通过 `PolicyAdapter.advise` 时，`pinned_executor` 只排被钉住的 `bot_id`（不自动换员工），**绝不绕过角色准入、硬禁令或禁用规则**：

- **角色准入**：与 `_recommend` 共用同一准入判定。角色不在 `routing.roles` 准入范围内、被显式关闭（`enabled=false` / `closed=true` / `disabled=true`）、或准入名单（含替换后的 `primary`/`overflow`）为空或全部命中 `disable`/`roles_only` 等限制（如 `ops` 关闭）时，无论普通请求还是点名都返回 `pause`（`ranked=[]`）。点名执行者自身的 `roles_only`、角色 `capability_tier`、代码角色 `can_run_commands=false` 不符时同样 `pause`。
- **模型/argv 硬禁令与大小写/别名归一**：模型比较统一 `strip().lower()` 并应用 `model_aliases`（`routing.json` 或 `dispatch-config.json` 中的「别名模型 → 规范模型」映射），执行者别名经 `executor_aliases` 归一。点名候选自身的 `model` 命中模型级禁令（`opus` 等），或其对应策略执行者声明普通模型但 `argv`（`--model`/`--model=`/`-m`/`-m=`）指定了 `opus` 时，`pause` 且 `ranked=[]`。
- **`disable` 与尝试记录**：无覆盖原因字段（契约不含 `override_reason`）时，点名命中 `hard: true` 全局规则 `disable`，或匹配到的策略执行者全部命中当前生效 `disable`（按大小写/别名/模型精确匹配候选代表的具体执行者，不误杀共享同模型的合法执行者），或在 `attempted` 中，均返回 `pause` 且 `ranked=[]`。
- 若员工不在 `candidates` 中也返回 `pause`、`ranked=[]`。通过上述准入检查后，每名候选的 `recommended_host` 与 `route_reason` 独立按其是否 `macos_only` 计算，整体 `decision` / `pause_reason` 取首选员工的路由结果；评审模式下点名同厂商评审者仍输出同厂商 `warnings` 告警。

## 模块级 Python API（便于单测与集成）

- `PolicyAdapter(repo=..., subdir=..., ref=..., snapshot_dir=..., env=...)` / `PolicyAdapter.from_env(env)`
- `adapter.refresh() -> PolicySnapshot | None`：`adapter.last_error` 为最近一次刷新错误（正常为 `None`），`adapter.policy_version` 为当前已验证版本字符串；`adapter.self_check()` 对当前已验证快照重跑自检并返回问题列表（`[]` 为通过）。
- `adapter.advise(params, *, cooldowns=None) -> dict`：纯 JSON 进出结果。
- 模块函数 `advise(params, adapter=None)`：按环境变量复用进程内默认 `PolicyAdapter`。
- `recommend_executors(routing, owner_rules, project_rules, config=None, *, role, project_key=None, at=None, mode="normal", review_author=None, cooldowns=None) -> list[str]`：纯选人顺序。
- `route_host(...) -> HostRouteDecision`、`validate_policy(...)`、`self_check(...) -> list[str]`。

## 自检命令

在仓库根目录执行（不要提交 `.venv-dev` 软链）：

```bash
.venv-dev/bin/python -m unittest tests.plugins.test_dispatch_plugin -v
.venv-dev/bin/python scripts/checks/deps.py
.venv-dev/bin/python scripts/checks/test_groups.py
```
