## 验证记录（第 2 轮）

- 已执行 `git fetch origin && git merge origin/main`，结果 Already up to date；分支 `feat/m3-h3-acceptance`。产品基线未变。
- 全量 M3：`LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --output /tmp/h3r2-m3.json`；20 条，14 PASS / 4 FAIL / 2 SKIP，退出码 1。无驱动异常；FAIL 仍为 13、14、15、17 的产品缺陷/缺入口。输出原样保存在 `DEFAULT-RESULTS.json`，含 11 个崩溃边界回执分类与 4 个额度崩溃场景证据。
- P1 定向复验：04/10 为 2 PASS；11/12 为 2 PASS；补齐 UDP sendmsg 与 DNS 出口后，11/12 仍 PASS，15 仍仅因真实隔离入口缺失 FAIL。14 四个准入/用量提交前后崩溃与三次重投扣费断言全部先执行通过，再报告 thread 入口缺失。
- `ANPAI_LIANG_PATH=<只读固定量仓> bash scripts/checks/smoke.sh`：600 tests（8 SKIP），契约、依赖、服务探活、swift build 通过，`smoke: ok`，退出码 0。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m2/run.py --output /tmp/h3r2-m2.json`：13 PASS / 7 SKIP / 0 FAIL，退出码 0。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/driver_checks.py`：3 PASS，退出码 0。
- `.venv-dev/bin/python -m unittest discover -s tests -v`：113 tests（4 SKIP），退出码 0。`bash -n scripts/*.sh`、21 个 Python 文件语法与 `git diff --check` 通过。
- 全部服务结束后用 `LC_ALL=C ps -axww -o pid=,command=` 按本 worktree 的服务/插件/fake argv 筛选，残留 0。
- 没有运行 App、窗口测试或 swift test，没有设置窗口测试环境开关。12 窗口环节及 19、20 留待 owner。

逐条输出：

```text
01 PASS
02 PASS
03 PASS
04 PASS
05 PASS
06 PASS
07 PASS
08 PASS
09 PASS
10 PASS
11 PASS
12 PASS
13 FAIL
14 FAIL
15 FAIL
16 PASS
17 FAIL
18 PASS
19 SKIP
20 SKIP
M3: 14 PASS / 4 FAIL / 2 SKIP
```
