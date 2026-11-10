# B 消息中心验证（2026-11-10）

对应测试点 01–05、15、16 的组件行为。只用合成事件及 fake；未接真实来源、模型或账号。完整 M3 HTTP/插件/隔离会话/草稿验收由 F/E/H 接线后执行。

| 命令 | 结果 | 退出码 |
|---|---|---|
| `.venv-dev/bin/python -m unittest discover -s tests/core/intake -v` | 15 PASS | 0 |
| `.venv-dev/bin/python -m unittest discover -s tests/core/channel -v`（最终也由 smoke 覆盖） | 14 PASS | 0 |
| `ANPAI_LIANG_PATH="$LIANG_PIN" bash scripts/checks/smoke.sh` | `smoke: ok`；契约179；Python528（8 SKIP）；deps/status/Swift build通过 | 0 |
| `LC_ALL=C .venv-dev/bin/python tests/acceptance/m2/run.py --output /tmp/b-intake-m2.json` | 13 PASS、7 SKIP、0 FAIL、0 ERROR | 0 |
| `LC_ALL=C .venv-dev/bin/python tests/acceptance/m1/driver_checks.py` | 10 PASS | 0 |
| `.venv-dev/bin/python -m unittest discover -s tests -v` | 104项（4 SKIP） | 0 |
| 逐个 `bash -n scripts/*.sh`；`git diff --check` | 通过 | 0 |
| `LC_ALL=C ps`，按本 worktree 的服务和 fake 进程路径筛选 | 无残留服务/插件进程 | 0 |

`LIANG_PIN` 指向本机只读且钉住的量仓；个人目录路径不入仓。最初受沙箱 loopback 限制的运行失败，放开测试所需权限后上述最终运行全部通过。没有运行 `swift test`，没有设置 `ANPAI_WINDOW_TESTS`，没有打开 App 窗口。

额外证据：50条不同业务事件各重投3次并打乱并发；原文、发送者、来源一一对应，只产生50条路由。真实子进程在原文落位、事件提交前后、分诊提交后、路由提交后退出，重开账本并安全重投后仍各一条事件。队列重启保留，已关联消息不重投；投递不明保持可见失败。probe暂停分诊后，事件循环仍能读取已提交分诊及未路由状态。

接线入口、故障挂点、存储方法缺口及四项「待 owner 确认」见 [README.md](README.md)。测试点旧契约缺口以 A 单当前契约为准；本单不改契约或 store。
