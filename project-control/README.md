# projectctl — Graph Engineering V1 控制器

`projectctl.py` 把项目的静态 `work-graph.yaml`、追加式事件账本、不可变证据和当前状态
投影连成一个可校验控制面。迁入的代码、schemas、测试与依赖位于安排仓的
`project-control/`。需要 Python 3.11+（Linux/WSL，沿用 `fcntl` 后端）和 PyYAML：

```bash
python3.12 -m pip install -r project-control/requirements.txt
python3.12 project-control/projectctl.py --project /path/to/project validate
PROJECTCTL_REAL_PROJECT=/private/tmp/project-copy python3.12 scripts/checks/controller_tests.py
```

上面从安排仓根目录运行；控制器接受显式 `--project`，不要求在仓根启动。
工作区方法论仍位于工作区的 `03.knowledge/playbook/graph-engineering-workflow.md`，
它不是控制器的运行依赖。历史来源、旧入口的定位、延后切换与回滚见
[`../docs/projectctl-migration.md`](../docs/projectctl-migration.md)。

## 项目入口

owner 于 11-07 决定：工作区真实 `01.assets/project-control/` 保留真身，不切换。
兼容入口和回滚只在隔离副本演练。旧工作区仍保留以下调用方式。
从 `00.projects/<project-id>/` 运行：

```bash
python3 ../../01.assets/project-control/projectctl.py --project . init
python3 ../../01.assets/project-control/projectctl.py --project . validate
python3 ../../01.assets/project-control/projectctl.py --project . status
python3 ../../01.assets/project-control/projectctl.py --project . next
python3 ../../01.assets/project-control/projectctl.py --project . brief <node_id>
```

节点状态只能通过以下命令变化：

```text
start -> submit -> review
block -> resume -> start
running/submitted -> fail
```

一般参数见 `python3 .../projectctl.py <command> --help`；兼容用的隐藏参数见下文。

`start` 可带 `--expected-status` 和 `--expected-attempt`。控制器在同一项目锁内核对
当前状态和最新 start 的 attempt（从未 start 时为 0），不匹配就拒绝，不写事件。
集成调用应同时提供这两个完整参数；旧参数缩写仍可使用，新增参数不接受缩写。
不带预期参数的调用保持原有行为，隐藏参数不改变旧版帮助和 usage。

`submit` 可带 `--expected-attempt` 和 `--expected-start-event-id`，在项目锁内核对
当前节点、执行者、attempt 和 start 事件；不匹配时不运行检查、不写事件。验证结束后
仍会再次核对 start。安排服务交回时必须同时传入 Run 持久化的两个值，不能从交回正文
取值。不带这两个参数的旧调用保持原有行为；为保持旧版 `submit --help` 和 usage
不变，这两个集成参数只在本处列出。

## 核心门禁

- 当前 Graph revision/hash 必须先由 `init` 验证。
- 每个节点必须有 Goal、精确 Loop log、有限预算、机械验证或 human gate、源证据与
  独立 reviewer。
- executor/reviewer 的 role 必须匹配 Graph，且 actor 不能相同。
- `submit` 会快照 deliverables、evidence 和 Loop log；`review`、`block`、`fail`
  也保存不可变快照。
- `events.jsonl` 使用事件哈希链，`ledger-head.json` 检测尾截断。
- 已 accepted 的节点规格不可原地修改；变化使用 successor node。
- `PROJECT-STATUS.md` 是生成物，不允许手改。

## 两个结构防呆

这两条来自真实事故（2026-10-15 owner 因此多批了几轮审批），已从「记住别这么做」变成
控制器检查：

- **`submit --unresolved` 要显式确认。** 带 `unresolved_items` 的提交不能被 `accept`，
  只能 `rework`。命令里只要有非空的 `--unresolved`，`submit` 就先提示这一点，并要求
  `--confirm-unresolved` 才继续；没有确认时以退出码 1 结束，不写事件、不留证据目录。
  已知问题和已披露的限制写进测试报告，不要填进 `--unresolved`。不带 `--unresolved`
  （或只有空串）时行为和输出不变；`--confirm-unresolved` 不出现在 `submit --help` 里，
  拒绝提示会给出它的名字。
- **运行中/已提交节点的规格漂移当场报。** `running` 节点绑定 `node_started`（或其后最近
  一次 `node_contract_amended`）记录的规格哈希，`submitted` 节点绑定 `node_submitted`
  记录的哈希。改了 `work-graph.yaml` 里这些节点的规格，`validate` 立即把它算作失败项，
  报出节点、绑定事件和恢复路径，不必等到 `submit` / `review accept` 时才被拒：
  - `running`：把规格改回绑定版本（递增 revision 并 `init`）；或 `block → resume →
    start` 开新 attempt；或在开启 `contract_amendment` 的项目里用 `amend`。
  - `submitted`：改回绑定版本后正常评审；或由 reviewer 记一次 procedural
    `review --decision rework`，再按新规格 `start`。`amend` 不适用于 submitted。

  `status` 照常生成状态页，但会在 stderr 打出同样的警告，JSON 结果多一个
  `contract_drift` 字段，`PROJECT-STATUS.md` 多一节「节点规格漂移」；没有漂移时三者都与
  原来一致。这项检查**不**进入其它命令的前置校验，所以 `block`、`resume`、`review`
  这些恢复命令不会被它挡住。改节点预算同样算改规格（`budget` 是节点规格的一部分）。

## 可选策略（按项目开启）

以下两个开关默认关闭，键不存在或值为 `null` 都视为关闭。对**不含
`node_contract_amended` 事件**的账本，关闭时控制器的行为、输出和校验结果与没有这两个
功能时完全一致；开关开启期间写入的修订事件，在关闭开关（需递增 revision）后仍是有效历史。
`amend` 子命令只在实际调用 `amend` 时才注册，所以顶层 `--help`、usage 和
「invalid choice」报错与原版逐字节一致；`projectctl amend --help` 照常可用。
`metadata.budget_overrun` 只在当前 Graph 开启 `node_budget_overrun` 时才做格式校验，
未开启的项目里它是普通 metadata，与原版一样不校验。开启或关闭都要改 `work-graph.yaml`，
因此同样需要递增 `graph_revision` 并重新 `init`。

### 节点预算软超支 `node_budget_overrun`

```yaml
policies:
  node_budget_overrun:
    max_extra_worker_rounds: 2   # 整数 >= 0，两个键都必填
    max_extra_frontier_calls: 1
```

- 只放宽**节点级** worker rounds / frontier calls：超出节点上限但不超过「上限 + extra」
  时不再报错，改为告警；超出「上限 + extra」仍按原格式报错
  （如 `node worker rounds budget exceeded: 6 > 3`）。项目级上限、成本、耗时始终是硬门禁。
- 告警打印到 stderr，并写进触发它的那条事件（`start`、`submit`、`review`、`resume`）的
  `metadata.budget_overrun`，例如 `["node worker rounds 6 > 5 (soft, within +2)"]`。
  它是审计记录：说明该事件发生时节点已在软超支额度内越过自身预算。
- `PROJECT-STATUS.md` 在预算表后增加「节点预算软超支」一节，列出当前超出节点预算的节点；
  没有超支节点时不出现。
- 关闭：删除 `policies.node_budget_overrun`。已写入的 `budget_overrun` 记录仍然有效；
  之后的超支重新变成硬错误。注意：已经超出节点预算的节点会立刻重新撞上硬上限，
  `review`、`resume` 等会拒绝执行，直到 Graph 调高该节点预算（并递增 revision）。

#### 用它做「预授权余量」

想在立项时声明「返工 2 轮内自动放行，超出才找人」，就用这个开关，不需要别的功能：

- **计量方式。** 每次 `start`（包括 rework 后重新 start）记 1 个 worker round，执行档位是
  `frontier` 时再记 1 次 frontier call；每次 `review` 的 `--route-class frontier` 记 1 次
  frontier call；`submit --additional-worker-rounds/--additional-frontier-calls` 申报的
  同 attempt 内额外轮次也计入。所以一轮返工 = 1 个 worker round + 0～2 次 frontier call。
- **配多少。** 节点 `budget` 按「一次做成」的正常预算写；余量写在 policy 里：
  `max_extra_worker_rounds` = 允许的返工轮数（例：2）；`max_extra_frontier_calls` =
  返工轮数 × 每轮的 frontier 次数（执行和评审都是 frontier 时为 2 × 2 = 4，只有评审是
  frontier 时为 2）。项目级 `project_budget` 始终是硬上限，要给余量留出空间，否则先撞
  项目上限。
- **余量内。** 超出节点预算但在 `上限 + extra` 内，命令照常执行，stderr 告警，事件
  `metadata.budget_overrun` 留痕，`PROJECT-STATUS.md` 列出「节点预算软超支」——这是给
  owner 事后看的审计记录，不需要事前审批。
- **超出时。** 报 `node worker rounds budget exceeded: 6 > 5` 这类硬错误，命令不执行，
  此时才找 owner。owner 同意后有两种调法，**优先调 policy**：
  1. 调高 `policies.node_budget_overrun` 的余量（或 `project_budget`）——它们不属于任何
     节点规格，递增 revision 并 `init` 后，运行中/已提交节点的绑定哈希不受影响；
  2. 调高节点自己的 `budget`——只在节点处于 `ready`、`rework`、`blocked` 时这样做；
     节点 `running`/`submitted` 时改它就是规格漂移，`validate` 会报，`submit` /
     `accept` 会被拒。
- **局限。** 余量是项目级的，所有节点同一个值，不能逐节点声明；只放宽 worker rounds 和
  frontier calls。token 预算（`soft_token_budget`）本来就只是告警、从不阻断，所以
  「token 在预算 110% 内放行」天然成立，但「超出 110% 才找人」控制器表达不了——超出后
  仍只是 stderr 告警。需要硬性的花费门禁时用 `max_cost_cny`（硬上限，不受软超支放宽），
  token 的升级靠节点 `stop_conditions.budget` 和执行者自觉停下。

### 运行中契约原地修订 `contract_amendment`

```yaml
policies:
  contract_amendment: in_place   # 唯一合法值；不写即关闭
```

默认规则不变：节点 `running` 后其规格（`node_spec_sha256`）变化，`submit` 会拒绝，
需要 block/resume 后开新 attempt。开启后，owner 认可的规格变化可以在同一 attempt 内
接续。

**只适用于 `running` 节点**，其他状态走原有路径：

- `rework`：下一次 `start` 本来就按当前规格开新 attempt，无需修订。
- `submitted`：证据是在旧契约下产出并快照的，不能事后换契约；应 `review --decision rework`
  后开新 attempt。

用法：

```bash
# 1. 修改节点规格，递增 graph_revision，重新 init
python3 .../projectctl.py --project . init
# 2. 记录 owner 原话，把运行中的 attempt 绑定到新规格
python3 .../projectctl.py --project . amend <node_id> --actor planner \
  --owner-quote "<owner 原话>" --reason "<修订原因>"
```

- 前置条件：开关已开；节点状态为 `running`；当前 Graph revision/hash 已由 `init` 验证；
  当前规格哈希不同于该 attempt 的有效规格（start 时的哈希，或最近一次修订后的哈希）；
  `--owner-quote` 非空；修订后的 `owner_role`/`route_class` 仍被当前执行者满足，
  否则仍需 block/resume 开新 attempt；`--actor` 不能是该 attempt 的执行者，`--role`
  不能是执行者角色（`owner_role`）。
- 信任模型：`--owner-quote` 是自由文本，**owner 原话本身就是授权依据**；actor/role
  身份由调用方自报，与修改 Graph 的信任模型相同。控制器只保证执行者不能给自己记修订，
  并把原话不可篡改地留在哈希链里。
- 同一 attempt 可多次修订（如 A→B→A→B），每次都是独立事件，以最后一次为准。
- 账本追加 `node_contract_amended` 事件（`running -> running`，同一 attempt，
  usage 全为 0），metadata 为 `from_node_spec_sha256`、`to_node_spec_sha256`、
  `owner_quote`、`graph_revision`。审计含义：哪一版规格在何时、凭 owner 哪句原话
  替换了运行中 attempt 的契约。
- 之后的 `submit` 与 `validate`/`verify-chain` 以该 attempt 的**有效规格哈希**比对 manifest；
  篡改修订事件（如 to-hash 与提交不符）会被 `verify-chain` 报出。没有 `amend` 的规格变化
  仍按原样拒绝。
- 校验与命令前置条件一致，会拒绝：修订事件不属于该节点当时最新的 attempt；节点当时不在
  `running`；修订者 actor 就是该 attempt 的执行者，或其 role 是执行者 role / `owner_role`；
  修订的 `graph_revision` 不大于 start 或上一次修订的 revision；其 (revision, graph_sha256)
  之前没有对应的 `graph_validated`；revision 等于当前 revision 时 to-hash 不等于当前节点规格；
  以及在开关关闭的**当前** revision 下写入的修订事件。
- 关闭：删除 `policies.contract_amendment`（需递增 revision 并 `init`）。`amend` 命令随即
  拒绝执行；更早 revision 中的 `node_contract_amended` 事件仍是有效历史，校验照常通过。

## 不写盘的 JSON 读取（只返回元数据）

以下子命令不取得项目锁、不追加事件、不重写 `PROJECT-STATUS.md`，供本机界面轮询。
每个结果都带读取时的 `graph.revision`、`graph.sha256`、`event_cursor`、`project_root`
与 `content_policy: "metadata-only"`；数据源不可读时返回错误，不用空结果代替：

```bash
python3 .../projectctl.py --project . --format json read-project
python3 .../projectctl.py --project . --format json read-node <node_id>
python3 .../projectctl.py --project . --format json read-node-directory
python3 .../projectctl.py --project . --format json read-events --limit 50
python3 .../projectctl.py --project . --format json read-events --cursor <event_id> --limit 50
python3 .../projectctl.py --project . --format json read-file <project_relative_path>
```

**读取接口不返回任何原文。** 文件正文（证据、评审报告、loop 日志、manifest）和人写文本
字段都不经这些命令（也不经安排仓的读取服务 socket）：

- 文件只给 `path`、`sha256`、`size_bytes`、`mtime_ns` 与账本引用。
- 人写文本字段只给摘要 `{length, sha256, source, field}`，GUI 按 `project_root/source`
  在本机打开原文、按 `field` 定位：事件 `reason_digest`、`metadata.required_action_digest`、
  `metadata.budget_overrun_digests`（source 为事件账本），评审 `reason_digest` 与
  `record.blocker_digests`（source 为该 `review.json`），提交 `summary_digest`，节点
  `title_digest`、合同 `objective_digest` 与 `acceptance_criteria_digests`
  （source 为 `work-graph.yaml`，field 如 `nodes[<id>].objective`）。
- 其余字段都是格式受控的标识或枚举，格式不符返回 null、不做 `str()` 转换：项目 id
  （小写字母数字连字符）、简称（中文/字母数字/空格/`·`/`-`，最多 16 字）、生命周期
  （discovery…sunset 七选一）、节点 id、事件 id（`evt_NNNNNN_xxxxxxxx`）、时间戳、
  九种状态、四种路由档、已知事件类型、actor 的 id/model/role（标识符字符集，最长 128）、
  sha256（64 位小写十六进制）、项目内相对路径（逐段检查，无 `..`、空白与控制字符）。
- 映射一律按固定键白名单输出，未知键丢弃：事件顶层、`actor`、`usage`、`metadata`、
  `loop_log_before`、`evidence_snapshots`；预算上限只输出 Graph 合同定义的键
  （项目：`max_worker_rounds`、`max_frontier_calls`、`soft_token_budget`、`max_cost_cny`、
  `max_elapsed_hours`；节点同前四个加 `max_elapsed_minutes`），非数值为 null。

命令说明：

- `read-project`：项目 id、简称、生命周期、健康度、九种节点状态计数、预算用量与上限。
- `read-node`：状态经过、每个 attempt 的执行者/模型、合同绑定与合同摘要、
  `loop_log_before`、提交、评审结论（`review.json` 内嵌哈希、账本 `review_sha256` 与实际
  内容一致时 `record.verified=true` 并给 `decision` 与 blocker 摘要）、证据清单、当前 loop
  日志元数据、节点预算。历史合同无法从当前 Graph 确认时 `text_available=false`，摘要为 null。
- `read-node-directory`：完整节点目录，Graph 里每个节点一条、按 Graph 顺序，含从未有事件的
  节点，`node_count` 等于 Graph 节点数（不分页、不截断；节点表缺 id 或 id 重复返回
  `graph_invalid`）。每条：`id`、`code`（id 的最短唯一前缀段，如 `n081`）、`short_name`
  （Graph 的 `name` 字段，与项目简称同一条格式规则，不合规为 null）、`title_digest`、
  `status`、`attempt_count`、`latest_attempt`、`latest_executor`（最近一次开工的 actor
  id/model/role/route_class）、`last_event`（最近一条事件的 id、类型、时间）；没有事件的
  节点后三项为 null。界面列表用它取全集，再用 `read-events --cursor <event_cursor>` 增量更新。
  单独一个命令而不是给 `read-project` 加字段：`read-project` 是定长摘要、被高频轮询，
  目录随节点数增长，分开后既有字段与响应大小都不变。
- `read-events`：尾部分页（`--before`）与游标增量（`--cursor`，下次用 `page.next_cursor`）。
  读取前校验事件哈希链；投影后的事件不能用来重算 `event_sha256`。
- `read-file`：项目内单个普通文件的元数据与 `references`（引用它的事件、节点、attempt 与身份：
  `evidence`、`manifest`、`review_record`、`loop_log`、`snapshot_source`、`snapshot`）。

**数据源一律安全打开。** 项目根目录描述符从 `/` 起逐级 `openat(O_NOFOLLOW|O_DIRECTORY)`
取得（Linux 用 `O_PATH`、macOS 用 `O_SEARCH`），祖先目录或根本身在解析之后被换成软链都会被
拒绝（`project_root_unsafe`）；一次读取命令只打开一次根，全程复用这一个描述符。README、
`work-graph.yaml`、事件账本、`review.json` 与证据文件再从根描述符逐层 `O_NOFOLLOW` 打开，
最终组件另加 `O_NONBLOCK`，取得描述符后立即 `fstat` 只接受普通文件，解析与哈希用同一份字节；
软链（含父目录软链）、`..`、绝对路径、FIFO、设备一律拒绝。读取期间 Graph 变化会有限重试。
源文件处理上限 50 MiB，README 与 `review.json` 1 MiB。`--project` 给的路径先按原有方式
`resolve()` 规范化（与其他命令一致），保护的是规范化之后到读取结束这段时间。

**错误是固定错误码，stdout 与 stderr 都是。** 读取命令失败时 JSON 为
`{"ok": false, "error": "<code>: <固定说明>"}`（`--format text` 时 stderr 只有
`ERROR: <code>: <固定说明>` 一行），说明里最多附行号与本模块常量里的字段名，不含任何输入或
来源文本。原始异常在任何运行模式下都丢弃，任何通道都不出现，没有调试开关；参数解析错误
（argparse 原本会回显参数）也换成 `argument_invalid`，退出码 2。排查读取失败时，用错误码与
附带的行号、字段名，再在本机自己打开对应文件查看。
错误码：`project_unresolved`、`project_root_unsafe`、`graph_unreadable`、`graph_invalid`、`graph_changed_retry`、
`ledger_unreadable`、`ledger_invalid`、`ledger_chain_invalid`、`history_invalid`、
`readme_unreadable`、`frontmatter_invalid`、`node_not_found`、`cursor_not_found`、
`argument_invalid`、`path_outside_project`、`file_not_found`、`file_unreadable`、
`file_too_large`、`record_invalid`、`read_failed`。证据条目与评审记录读不到时在条目内给
`error_code`，不让整个响应失败。非读取命令的错误输出与原来逐字一致。

## 验证实现

```bash
PROJECT_COPY=/private/tmp/project-copy  # 已准备好的隔离副本
PROJECTCTL_REAL_PROJECT="$PROJECT_COPY" \
  .venv-dev/bin/python scripts/checks/controller_tests.py
scripts/checks/local-ci.sh PR_OR_SHA "$PROJECT_COPY"
```

隔离副本须包含 `work-graph.yaml`，内部不含符号链接；控制器测试必须零跳过。
`local-ci.sh` 预检副本，在临时工作树执行完整 smoke，并报告该提交的 `local/smoke`。

机器约束位于 `schemas/`。控制器还执行 JSON Schema 难以表达的 DAG、路径、状态重放、
角色、预算、Graph 版本和证据哈希门禁。
