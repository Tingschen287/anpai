## 验证记录

- 全量 M3：`LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --output tests/acceptance/m3/DEFAULT-RESULTS.json --markdown tests/acceptance/m3/RESULTS.md`；20 条，退出码 1。FAIL 全部是产品缺陷或缺产品入口，没有驱动异常。
- 最终补强：`LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 03 --point 16 --output /tmp/h3-matrix-final.json`；不同来源/发送者并发、全量 WS 与输出秘密矩阵，2 PASS，退出码 0。
- 固定 liang-pin 路径的 `ANPAI_LIANG_PATH=… bash scripts/checks/smoke.sh`：600 tests（8 SKIP），契约、依赖、本地服务探活和 swift build 通过，`smoke: ok`，退出码 0。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m2/run.py --output /tmp/h3-m2.json`：13 PASS / 7 SKIP / 0 FAIL，退出码 0。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/driver_checks.py`：3 PASS，退出码 0。
- `.venv-dev/bin/python -m unittest discover -s tests -v`：113 tests（4 SKIP），退出码 0。`bash -n scripts/*.sh`、Python 编译与 `git diff --check` 通过。
- 全部结束后 `LC_ALL=C ps -axww -o pid=,command=` 按本 worktree 的 Python 与服务/插件 argv 精确筛选：服务/插件/fake 残留 0，退出码 0。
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
