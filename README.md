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

## 验证实现

```bash
python3 -m unittest discover -s 01.assets/project-control/tests -v
```

机器约束位于 `schemas/`。控制器还执行 JSON Schema 难以表达的 DAG、路径、状态重放、
角色、预算、Graph 版本和证据哈希门禁。
