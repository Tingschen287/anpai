# M1 无界面验收（01–20）

只运行 Python 3.12 客户端和 `python3.12 -m core.api`。**不运行 App 可执行文件、不执行 `open`、不打开窗口、不运行 `tests/package/check-app.sh`。** 签名答复、续接及窗口检查见 [OWNER-TRIAL.md](OWNER-TRIAL.md)。PASS 只覆盖已执行的自动部分。

从仓库根目录运行：

```sh
export PY312="$HOME/.local/bin/python3.12"
PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m1/run.py --output /tmp/m1-default.json
ANPAI_M1_REAL_CLAUDE=1 PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m1/run.py --calls /tmp/m1-private-calls.jsonl --output /tmp/m1-real.json
PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m1/driver_checks.py
```

也可 `"$PY312" -m unittest discover -s tests/acceptance/m1 -v`。驱动回归单独运行。沙箱需允许 loopback、进程检查和信号。重跑真模型必须沿用同一个私有 `--calls` 文件；`--point 03 --point 09` 可选编号。报告 `prior_calls` 是此前调用数，`real_calls` 是累计数；不同报告的历史调用不能相加。私有账不可提交。

每项创建 0700 临时目录，含隔离 workspace、data、0600 配置、服务日志及进程身份。服务仅监听临时 127.0.0.1 端口；重启沿用数据与端口并重读令牌。启动同时传显式 `--data-dir`、`--test-config <夹具>/test-config.json`，清理继承的 `ANPAI_*` 后只加回 `ANPAI_TEST_MODE=1`。等待 HTTP 快照和控制口都就绪。`/v1/status` 在测试模式含 `test_mode: true`；验收仍严格校验原契约，不删字段或放宽 schema。当前该字段与冻结 Status schema 冲突，01 会 FAIL，详见 RESULTS.md。

fake 是产品测试入口注册的真实子进程，经产品 Claude stream-json 适配器，不调用模型。默认脚本分片输出并成功；匹配 `持续|M1_WAIT` 时持续输出，供故障注入。驱动不注入后端、不写 SQLite、不伪造 proof 或 principal。只读核对使用 `sqlite3 -readonly -json`。

控制协议详见 `core/testing/README.md`。驱动通过 `core.testing.control.call` 访问 `data/run/test/control.sock`，不增加 HTTP 后门：

| operation | 行为 |
|---|---|
| `launch_service` / `launch_app` | 起无界面服务；旧 app 名称只是兼容别名 |
| `quit_service` / `quit_app` / `restart_service` | 停自己的服务，重启保留账本 |
| `crash_service` / `crash_connector` | SIGKILL；按进程命令、启动时间和进程组校验身份 |
| `inspect_service` | lsof 核对单写者与监听地址 |
| `observe` | 读取 fake audit 或真实 guard 的 start 数和只读工具调用 |
| `session_identity` | 按 native id 读取子进程实际收到的 ANPAI_SESSION；仅私有使用 |
| `fault` | 转发 E1 故障协议；clear 真正撤销故障 |
| `wait_recovery_cycle` | 等待一次可观测 recovery，要求 reached 且无 orphans；不是 sleep |
| `test_status` | 读取边界命中、暂停及恢复计数 |
| `foreign_content_ref` / `symlink_content_ref` | 通过 E1 fixture 取得跨 principal / 符号链接正文 |
| `injection_taken` / `fake_runs` / `captured_logs` | 只读本夹具注入文件、审计和服务日志 |
| `cleanup` | 清理本夹具连接器进程组和服务 |

07 等边界实际暂停后再崩服务。08 在正在输出的 fake 上布置迟到错误，等待注入被取走再打断，核对停稳证据、旧轮归属和下一轮隔离。09、10 核对两个恢复周期与启动数。11 在旧 fake 仍写时到期租约。12 先完成 fake 轮次再读取身份。14 用该身份执行真实 CLI ask 幂等。16、17 先让 fake 跑起来再注入；完成结果后显式退出子进程。20 每个故障后给新 fake 会话发消息，核对该轮失败和无重派；服务不可达另核对子进程 CLI 非零与 JSON 错误。

03、04、05 默认 SKIP；08、09、10 默认执行 fake 部分。开启真模型时，03、04、05、08、09、10 的真实部分固定 `claude-code / sonnet / low`。`claude_guard.py` 透传 CLI 协议和退出码，flock 原子预留额度，第 11 次启动前拒绝。总限额 10 次，失败不自动重试。报告逐次记录编号、call id、native session id、请求/实际模型与退出码；被杀调用可能没有 exit。按 CLI 提示调用计数，不等同模型内部 API 请求数。

需要真实签名 App、终端代理、渲染或非 Mac 隧道的部分明确 SKIP（待 owner 试用 / 环境），不会打开窗口或伪造确认。已有 FAIL 的编号不会被后续子场景 SKIP 覆盖。编号 SKIP 可能已通过部分服务端断言；逐项边界见 [RESULTS.md](RESULTS.md)。

外接隔离服务可设置 `ANPAI_M1_CONFIG` 为私有 JSON，含 `isolated`、`base_url`、`token_file`、`db`、`timeout`、`studio`、`brief`、`test_executor`、`control_argv`、`status_argv`、`ask_argv`、`cli_env`。19 仅提供契约 HTTP/WS 与隧道，不配共享库或生命周期控制；Mac owner 配合签名答复。外接真模型也必须提供 Sonnet 预算 guard。旧 `ANPAI_M1_MOCK=1` 仅作客户端契约回归，不能作产品通过证据。
