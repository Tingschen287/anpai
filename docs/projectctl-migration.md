# projectctl 的维护位置与工作区切换

控制器随安排仓维护：`project-control/projectctl.py`、`schemas/`、`tests/`、
`README.md`、`requirements.txt` 与 MIT `LICENSE`。Python 3.11+、PyYAML 6.x；
运行后端沿用现有 POSIX `fcntl`，此次迁移不新增平台支持。
合并门禁在本机运行 `scripts/checks/local-ci.sh`，并为所测提交发布 `local/smoke`
状态。该入口预检显式指定的隔离项目副本，在固定提交的隔离工作树中运行完整
`scripts/checks/smoke.sh`；后者包括控制器全套测试、契约与其他 Python 测试、
依赖检查、状态探针及 Swift 构建和无窗口测试。控制器测试要求非零用例、零跳过；
完整 smoke 成功的末行为 `smoke: ok`。合并前核对同一 PR head 的 `local/smoke`。
隔离副本必须解析后位于 `/tmp`（macOS 的 `/private/tmp`）下，包含
`work-graph.yaml` 且不含符号链接；缺少或不合格时退出，不回退到真实项目。

```bash
# 将 123 和副本路径替换为待测 PR 号（或提交 SHA）及实际隔离副本绝对路径。
bash scripts/checks/local-ci.sh 123 /private/tmp/project-copy
```

## 提交历史

源资产仓基线是 `b42c693f7197807589966cda7263fbefd502ef3d`，其中控制器最近提交为
`388410d`。在隔离克隆中执行 `git subtree split --prefix=project-control HEAD`，
得到 `f2203aec68819648e84b9ea0cc933fa76f6d728b`，含 17 个控制器历史提交。
随后在本分支执行不带 `--squash` 的 `git subtree add --prefix=project-control`。
导入提交为 `49c9a5d32e5f1cd55e091dac413bd2cc3027fedc`。
源目录树和 split 根树均为 `a47e79fc6063bb1b4fb73e9ba1e8ccdbbda136ea`。
导入时控制器文件逐字节相同，源作者、日期与提交消息保留；资产仓其他目录的历史不导入。
源仓根的 MIT 许可证另行随代码带入；原资产仓历史不删除、不改写。

可独立检查：

```bash
git merge-base --is-ancestor f2203aec68819648e84b9ea0cc933fa76f6d728b HEAD
git rev-list --count f2203aec68819648e84b9ea0cc933fa76f6d728b
git rev-parse 49c9a5d32e5f1cd55e091dac413bd2cc3027fedc:project-control
git log f2203aec68819648e84b9ea0cc933fa76f6d728b --format=fuller
```

## 旧入口的定位

候选薄壳是 `project-control/compat/projectctl.py`。资产仓禁止依赖另一仓的软链，
薄壳也能在目标缺失时给出明确错误。以下定位方式仅用于隔离副本中的转发演练：

1. 若设置 `ANPAI_HOME`，它必须是安排仓根的绝对路径。空值、相对路径、目标缺失
   均以退出码 127 报错，不再试其他位置。
2. 未设置时，从薄壳自身位置求工作区根，再定位
   `05.code/github/Tingschen287/terminal-deck/project-control/projectctl.py`。
   这是工作区 `2.code/link.md` 已有的本机克隆约定，不依赖当前目录。
3. 目标必须存在且带 `schemas/work-graph.schema.json`，不得指回薄壳自身。
   缺失时报 `Anpai controller unavailable; set ANPAI_HOME to an Anpai checkout`。
4. 薄壳以同一 `sys.executable` 做 `exec`，不解析业务参数、不改变当前目录或环境，
   不捕获标准输出/错误。原命令、退出码和信号处理沿用真身。项目根的默认语义仍是 cwd。

演练时若更改克隆目录，在调用者环境设置 `ANPAI_HOME=/absolute/path/to/anpai`，
或者按该工作区既有约定放置安排仓。hook/skill 无需重写业务命令。

## 交付状态与切换门槛

n080 的实施只在分支与隔离副本进行。owner 于 11-07 决定：工作区实际的
`01.assets/project-control/` 保留真身，**不切换**。现役入口、工作区文档、项目
数据、hook 和 skill 不因本次迁入改动；切换、薄壳转发与回滚只在隔离副本或夹具中
演练。当前 M4 的 08–11 验收不要求真实工作区切换。若以后发现某项确需真实切换，
必须列明要求原文、实际路径和副本无法覆盖的原因，暂停并交由 owner 决定是否另行
授权切换窗口或按流程修订测试点。现有决定不能自行扩大。

切换评估须通过独立评审及本机 CI 门禁，并以同一组获准的 18 个隔离项目快照分别
运行原版、薄壳转发和回滚真身：三阶段各 18/18 次 `validate` 退出 0，总计 54/54；
每个项目的 stdout、stderr、退出码在三阶段逐字节一致。本项目各阶段还要运行
`verify-chain`，3/3 退出 0，`chain_ok` 和 `spec_ok` 均为真，输出一致。旧 n080
证据中每阶段为 17/18 通过，尚不满足这一门槛；须先由原项目主管按合法流程修复
既存规格漂移、提供可核对的修复记录，再用同批修复后的获准快照复验。不能改写
真实项目的 Graph 或账本来凑通过数。上述门槛通过也不等于获得真实切换的授权。

项目证据 `4.eval/results/n080_projectctl_home/` 提供：

- `assets-cutover.patch`：资产仓转发层与项目模板的待应用补丁。
- `workspace-docs.patch`：工作区 AGENTS 和 playbook 的待应用补丁。
- `workspace/`：18 个项目 validate 及本项目 verify-chain 的原版、转发、回滚输出。
- `test-report.md`、`commit.txt`：验证结果、已知限制与提交号。

这些本机证据不随公开代码仓提交。补丁必须先审阅，当前文件相对基线有变化时重新
生成并复验；不得使用强制覆盖，也不得对真实项目执行 `init` 来掩盖校验失败。

## 隔离副本中的切换演练

1. 以保留 subtree 历史的方式集成，不 squash 掉历史导入。准备隔离的旧真身、工作区
   文档与获准项目快照，确认固定提交、Python 和依赖。暂停副本中的调用并排空在途
   验证；未排空前不替换实现。
2. 在副本中检查两份待应用补丁的完整 diff，记录旧 controller 的 SHA-256 与源提交，
   备份完整旧 `project-control/`；备份不可作为入口。
3. 在对应副本中分别对 `assets-cutover.patch` 和 `workspace-docs.patch` 执行
   `git apply --check`。检查失败就停止并重新生成补丁。
4. 仅在副本中应用补丁。模拟切换后旧目录只留薄壳与兼容说明；本轮不提供会修改
   真实工作区的安装器。
5. 按上述 54/54、逐字节比较和 3/3 链校验的门槛检查三个阶段。有差异就回滚副本，
   不修改真实项目数据。注入半途故障，验证恢复过程和受保护文件哈希。
6. 演练恢复副本中的调用者并核对健康状态，记录版本、结果和证据。

## 隔离副本中的回滚

暂停副本中的调用者，先撤回本次补丁（确认没有后续改动，再 `git apply -R --check` 与
`git apply -R`），或从切换前已校验的离线备份原样恢复整个旧目录。
移走薄壳后才能恢复，避免两种入口混用；不要 reset/clean 整个资产仓，不碰其他项目
数据、不删资产仓历史。重新对 18 项目 validate 和本项目 verify-chain 逐字节比较，
再恢复调用者。文档补丁独立逆向撤回。

隔离演练实际做了「完整旧目录 → 仅薄壳 → 完整旧目录」，三阶段使用同一份项目
快照与同一解释器；结果见节点测试报告。真实工作区维持原状，真实切换和回滚不在
当前授权范围内。
