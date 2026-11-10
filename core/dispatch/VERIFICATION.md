# M2 B 验证

2026-11-10，Python 3.12.15。全程无 App 窗口、无真实模型调用。
对应测试点 03、04、05、06、11 的库层；产品入口及真实连接器由下一批接。

| 命令 | 结果 | 退出码 |
|---|---|---|
| `python3.12 -m unittest discover -s tests/core/dispatch -v` | 29 项通过；含旧引擎 90 组固定候选顺序 | 0 |
| `ANPAI_LIANG_PATH=…/liang-pin bash scripts/checks/smoke.sh` | smoke: ok；契约 165，全仓 304（跳过 3），deps/status probe/Swift build 通过 | 0 |
| `bash -n scripts/*.sh` | 通过 | 0 |
| `git diff --check` | 通过 | 0 |
| `.venv-dev/bin/python tests/acceptance/m1/run.py --output /tmp/m2-b-m1.json` | 20 项，unittest 跳过 15；真实模型调用 0 | 0 |
| `.venv-dev/bin/python tests/acceptance/m1/driver_checks.py` | 9 项，1 error：`test_explicit_fake_and_control_without_real_calls` 读取 `status['test_mode']` 缺字段 | 1 |

驱动回归的 `test_mode` 缺字段在本单改动范围之外；未改契约、服务或驱动。
首次沙箱内普通单测因 loopback 权限失败，升权后的 smoke 已覆盖并通过。
最初依赖安装因沙箱 DNS 失败；允许网络后固定依赖已安装，最终冒烟通过。

来源正本只读。搬入政策 433 行、配置 673 行；新 Python 671 行
（含政策适配及测试），候选对照为生成数据 92 行。

下一批应把 `propose_attempt` 返回的执行意图、额度提案和 outbox 原子保存到
store，连接器仅领取首次投递。库测试验证决策与恢复输入，不代替真实执行
副作用的产品级去重验证。未知执行须保存停稳证据并经已验证的人裁定。
