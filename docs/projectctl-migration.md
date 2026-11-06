# projectctl 的维护位置与工作区切换

控制器随安排仓维护：`project-control/projectctl.py`、`schemas/`、`tests/`、
`README.md`、`requirements.txt` 与 MIT `LICENSE`。Python 3.11+、PyYAML 6.x；
运行后端沿用现有 POSIX `fcntl`，此次迁移不新增平台支持。
CI 的 `project-control.yml` 跑控制器全部测试、旧启动器测试与 shell 语法检查。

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

选用 `project-control/compat/projectctl.py` 薄壳。资产仓禁止依赖另一仓的软链，
薄壳也能在目标缺失时给出明确错误。安装到工作区旧入口后：

1. 若设置 `ANPAI_HOME`，它必须是安排仓根的绝对路径。空值、相对路径、目标缺失
   均以退出码 127 报错，不再试其他位置。
2. 未设置时，从薄壳自身位置求工作区根，再定位
   `05.code/github/Tingschen287/terminal-deck/project-control/projectctl.py`。
   这是工作区 `2.code/link.md` 已有的本机克隆约定，不依赖当前目录。
3. 目标必须存在且带 `schemas/work-graph.schema.json`，不得指回薄壳自身。
   缺失时报 `Anpai controller unavailable; set ANPAI_HOME to an Anpai checkout`。
4. 薄壳以同一 `sys.executable` 做 `exec`，不解析业务参数、不改变当前目录或环境，
   不捕获标准输出/错误。原命令、退出码和信号处理沿用真身。项目根的默认语义仍是 cwd。

换机器或更改克隆目录时，在调用者环境设置 `ANPAI_HOME=/absolute/path/to/anpai`，
或者按该工作区既有约定放置安排仓。hook/skill 无需重写业务命令。

## 交付状态：尚未切换真实工作区

n080 的实施只在分支与隔离副本进行。现役 `01.assets/project-control/`、项目数据、
hook 和 skill 均未修改；本分支导入代码在集成前仅供评审。切换前仍由现役资产仓版本
服务所有项目，不在两处并行开发控制器。切换后仅安排仓可维护真身，旧目录只留
`projectctl.py` 薄壳与 `README.md` 兼容说明，不留 schemas、测试或备用实现。

项目证据 `4.eval/results/n080_projectctl_home/` 提供：

- `assets-cutover.patch`：资产仓转发层与项目模板的待应用补丁。
- `workspace-docs.patch`：工作区 AGENTS 和 playbook 的待应用补丁。
- `workspace/`：18 个项目 validate 及本项目 verify-chain 的原版、转发、回滚输出。
- `test-report.md`、`commit.txt`：验证结果、已知限制与提交号。

这些本机证据不随公开代码仓提交。补丁必须先审阅，当前文件相对基线有变化时重新
生成并复验；不得使用强制覆盖，也不得对真实项目执行 `init` 来掩盖校验失败。

## Owner 在场时的切换

1. 完成独立评审并将本分支以保留 subtree 历史的方式集成到安排仓；不要 squash
   掉历史导入。确认规范克隆的提交号、Python 与依赖，并暂停会使用控制器的节点、
   hook、读取服务等调用者。不要在仍有调用时替换实现。
2. 对资产仓和工作区文档检查待应用补丁的完整 diff，记录现役 controller 的 SHA-256
   与源提交；备份整个旧 `project-control/` 到工作区外的归档位置。备份不可作为入口。
3. 在资产仓运行 `git apply --check /path/to/assets-cutover.patch`，在工作区根运行
   `git apply --check /path/to/workspace-docs.patch`。检查失败就停止并重新生成补丁。
4. 在暂停窗口分别应用两份补丁。旧目录只能剩薄壳与兼容说明；清掉旧的
   `__pycache__/` 等本机生成物。本轮不提供会自动修改真实工作区的安装器。
5. 从每个项目根用原命令 `python3.12 ../../01.assets/project-control/projectctl.py
   --project . validate` 复验全部 18 个项目；与切换前 stdout、stderr、退出码逐字节
   比较。本项目另比 `verify-chain`。有差异就回滚，不改项目数据。
6. 重启读取服务等调用者并做健康检查，再恢复节点；工作区文档中的旧路径标注为
   兼容入口。此后控制器改动仅在安排仓提交、评审和发布。

## 回滚

暂停调用者，先撤回本次补丁（确认没有后续改动，再 `git apply -R --check` 与
`git apply -R`），或从切换前已校验的离线备份原样恢复整个旧目录。
移走薄壳后才能恢复，避免两种入口混用；不要 reset/clean 整个资产仓，不碰其他项目
数据、不删资产仓历史。重新对 18 项目 validate 和本项目 verify-chain 逐字节比较，
再恢复调用者。文档补丁独立逆向撤回。

隔离演练实际做了「完整旧目录 → 仅薄壳 → 完整旧目录」，三阶段使用同一份项目
快照与同一解释器；结果见节点测试报告。真实切换和真实回滚均留给 owner 在场时执行。
