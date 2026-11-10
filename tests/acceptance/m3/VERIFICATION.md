## 验证记录（Q 第 17 条接真入口复验）

- 分支 `test/m3-q-accept-17`，最新 main `e3a4367`；已 `git fetch origin`，HEAD 与 origin/main 一致后施工。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --output /tmp/q17-m3.json`：20 条，15 PASS / 3 FAIL / 2 SKIP，312.096 秒，退出码 1。FAIL 仅 13、14、15 的既有缺失入口，无驱动异常。原始 JSON 原样存入 DEFAULT-RESULTS.json；11 个提交边界回执和 4 个额度提交崩溃证据保留。
- 连续三遍：`LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 17 --output /tmp/q17-repeat-N.json`，N 依次为 1、2、3。耗时依次 13.882 / 15.080 / 14.103 秒；每遍 1 PASS / 0 FAIL / 0 SKIP，退出码均 0。真实半帧、4408、健康订阅、补拉/续订、同 epoch 裁剪、重取快照及两类重启全部执行。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m2/run.py --output /tmp/q17-m2.json`：20 条，13 PASS / 7 SKIP / 0 FAIL，59.256 秒，退出码 0。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/driver_checks.py`：3 PASS，退出码 0。
- `.venv-dev/bin/python -m unittest discover -s tests -v`：113 项，4 SKIP，退出码 0。`bash -n scripts/*.sh`、5 个修改代码文件语法与 `git diff --check` 通过。
- 首轮并行 smoke：既有 `test_codex.CodexTests.test_11_lease_fence_and_other_connector` 的子进程清理出现 `os.killpg PermissionError`，最终 `turn still draining`，退出 1。未修改该测试或产品。该测试单独复验 1 PASS、退出 0；未发现遗留的合成 Codex 子进程。
- `ANPAI_LIANG_PATH=<只读固定量仓> bash scripts/checks/smoke.sh` 串行复跑：179 项契约、613 项测试（8 SKIP）、deps、服务探活、swift build 全部通过，`smoke: ok`，退出码 0。Swift 仅 build（98.73 秒），未跑 test 或窗口。
- 最终 `LC_ALL=C ps -axww -o pid=,command=` 按本 worktree 的 Python argv 检查服务、插件、fake、驱动（含首轮异常的合成 Codex），残留 0。
- 未开 App，未运行 swift test 或窗口检查，未设置 ANPAI_WINDOW_TESTS。12 窗口条款及 19、20 留 owner。
