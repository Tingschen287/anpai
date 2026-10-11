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

## 验证实现

```bash
python3 -m unittest discover -s 01.assets/project-control/tests -v
```

机器约束位于 `schemas/`。控制器还执行 JSON Schema 难以表达的 DAG、路径、状态重放、
角色、预算、Graph 版本和证据哈希门禁。
