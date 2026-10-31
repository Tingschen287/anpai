# projectctl — Graph Engineering V1 控制器

`projectctl.py` 把项目的静态 `work-graph.yaml`、追加式事件账本、不可变证据和当前状态
投影连成一个可校验控制面。完整方法见
`../../03.knowledge/playbook/graph-engineering-workflow.md`。

## 项目入口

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

所有实际参数以 `python3 .../projectctl.py <command> --help` 为准。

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

## 不写盘的 JSON 读取

以下子命令不取得项目锁、不追加事件、不重写 `PROJECT-STATUS.md`，供本机界面轮询。
每个结果都带读取时的 `graph.revision`、`graph.sha256` 和 `event_cursor`；Graph 或事件账本
不可读时返回错误，不用空结果代替：

```bash
python3 .../projectctl.py --project . --format json read-project
python3 .../projectctl.py --project . --format json read-node <node_id>
python3 .../projectctl.py --project . --format json read-events --limit 50
python3 .../projectctl.py --project . --format json read-events --cursor <event_id> --limit 50
python3 .../projectctl.py --project . --format json read-text <project_relative_path>
```

- `read-project`：项目 id、简称、生命周期、健康度、九种节点状态计数和预算用量/上限；
  外部文字同样经过打码与限长。
- `read-node`：状态经过、每个 attempt 的执行者/模型/合同绑定、提交与评审结论、
  证据路径与当前 sha256、节点预算。attempt 使用启动及后续 `node_contract_amended`
  形成的有效绑定；历史正文无法从当前 Graph 确认时，`contract.text_available=false`，
  正文为 null 并附 `unavailable_reason`，不会拿当前合同冒充历史合同。
- `read-events`：默认按时间正序返回尾部一页；`--before` 继续向旧事件翻页，
  `--cursor` 返回该事件之后的增量。下次增量使用响应的 `page.next_cursor`，
  不要用全局 `event_cursor` 覆盖分页位置。读取前校验事件哈希链，损坏会明确报错。
- `read-text`：只接受项目内相对路径，从项目根目录描述符逐层以 `O_NOFOLLOW` 打开，
  最终组件另加 `O_NONBLOCK`，取得描述符后立即 `fstat`，拒绝软链、FIFO、设备等一切
  非普通文件；内容、大小和哈希来自同一描述符。返回 UTF-8 纯文本，全文去掉
  ANSI/控制序列并打码疑似密钥（含 JSON/YAML 单双引号键名）后才截断。默认上限 1 MiB，
  `--max-bytes` 最大 5 MiB；源文件处理上限 50 MiB，超限明确报错。截断时
  `file.truncated` 为 true，哈希仍是完整源文件的 sha256。

### 密钥打码：「键 = 值」结构化判定

四类读取共用同一个打码函数，判定不看又一条正则，而是逐个识别键值结构：

- 识别 `KEY=VALUE`（含 `export KEY=...`）、`key: value`（YAML）、`"key": value`
  （JSON，单双引号均可）三种写法，键名允许任意前缀与点号/连字符/驼峰。
- 键名按 `_` `-` `.` 和驼峰切段后，**最后一段**命中敏感词（password、passwd、pwd、
  pass、secret、token、apikey、credential、auth、authorization、cookie、session、
  passphrase 等），或**最后两段**拼成 `api_key`、`access_key`、`secret_key`、
  `private_key`、`client_secret`、`session_key`、`encryption_key` 等组合，即把整个值
  遮成 `[REDACTED]`。值带配对引号时遮到闭引号，否则遮到行尾（空格、逗号一并遮掉，
  宁多勿漏）。
- 敏感词不在键名结尾的不遮：`soft_token_budget`、`input_tokens`、`token_count`、
  `tokenizer`、`api_keynote`、`cookies_enabled` 均原样返回。
- PEM 私钥整块遮蔽（含未闭合截断），`Bearer`/`Authorization` 头单独遮蔽；
  打码先于截断执行，截断不会把尾巴上的秘密放出来。
- ANSI 清理对无结束符的 OSC 序列封顶在单行 1024 字符，构造性输入（如
  连续 `\x1b]`）不会引起平方级回溯。
- 打码行为由 `tests/redaction_corpus.py` 固定样本逐条锁定：正例覆盖 .env、
  shell export、JSON、YAML、INI、驼峰、前缀、带空格值、PEM、Bearer；
  反例锁定不误伤。

Graph 的版本与哈希来自同一份字节；读取期间 Graph 变化会有限重试，账本打开失败
不会伪造空账本。节点响应内同一路径的证据哈希只计算一次。

## 验证实现

```bash
python3 -m unittest discover -s 01.assets/project-control/tests -v
```

机器约束位于 `schemas/`。控制器还执行 JSON Schema 难以表达的 DAG、路径、状态重放、
角色、预算、Graph 版本和证据哈希门禁。
