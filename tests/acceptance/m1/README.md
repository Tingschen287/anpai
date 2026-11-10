# M1 无界面验收（01–20）

只运行 Python 3.12 标准库客户端和 `python3.12 -m core.api`。**不运行 App 可执行文件、不执行 `open`、不打开窗口、不运行旧版 `tests/package/check-app.sh`。** 窗口、签名确认和交付包的验收见 [OWNER-TRIAL.md](OWNER-TRIAL.md)。自动通过只代表该编号已执行的服务端检查。

从仓库根目录运行：

```sh
export PY312="$HOME/.local/bin/python3.12"
PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m1/run.py --output /tmp/m1-default.json
ANPAI_M1_REAL_CLAUDE=1 PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m1/run.py --output /tmp/m1-real.json
PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m1/driver_checks.py
```

需要跨重跑共用额度时，加 `--calls /tmp/m1-private-calls.jsonl`，以后沿用同一文件；用 `--point 03 --point 09` 可只复核指定编号。私有调用账不可提交，报告会导出脱敏版本。报告的 `prior_calls` 是沿用的历史调用数，`real_calls` 是累计数。

也可用 `"$PY312" -m unittest discover -s tests/acceptance/m1 -v`，仍是 20 个编号；`driver_checks.py` 的驱动回归单独运行。沙箱必须允许 loopback 监听、读取进程和发信号。缺口是 FAIL，不用 SKIP 掩盖；六个真模型编号默认 SKIP。

每项自动创建一个权限 0700 的临时目录，内含 `workspace/m1/brief.md`、数据目录、私有 `config.json`、服务进程身份、日志及 `control_argv`。服务只监听临时 `127.0.0.1` 端口。生命周期操作沿用同一数据目录和端口；每次重启重读新令牌。测试后清理自己启动的服务和连接器进程组，删除临时数据。不会读取或修改用户的产品数据库、SSH 或终端配置。只读账本核对使用 `sqlite3 -readonly -json`。

`driver.py` 是验收夹具，不注册产品 HTTP 后门，不注入 Python 后端，不伪造 proof/principal，不写 SQLite。控制命令 stdin 为一个 JSON 对象，stdout 一个 JSON 对象；失败非零且给出具体缺口。并发控制用私有文件锁串行化。

| operation | 行为 |
|---|---|
| `launch_service` / `launch_app` | 起无界面 `core.api`，等待真实 `/v1/snapshot`；重复调用复用自己的服务。旧 `launch_app` 仅为验收兼容名称 |
| `quit_service` / `quit_app` | SIGTERM 并等待自己的服务退出；不会操作 App |
| `restart_service` | 停服务再起，保留账本、审计和幂等记录 |
| `crash_service` | SIGKILL 自己的服务，保留数据和连接器 |
| `crash_connector` | 带 `session_id`，查真实 CLI native id 和启动审计；校验 PID、生日起时、命令及进程组后 SIGKILL |
| `inspect_service` | 用 lsof 实测数据库写者和 TCP 监听地址 |
| `observe` | 带 `session_id`，读取 guard 实际启动/投递次数及只读账本里的真实工具调用 |
| `session_identity` | 仅返回连接器子进程实际收到的服务签发值，私有保存，不进入报告；没有启动过连接器则失败 |
| `cleanup` | 清理本夹具的连接器和服务 |
| `fault clear` | 当前没有安装故障时为空操作；不把未支持的注入返回成功 |

PID 操作验证进程身份，拒绝复用的 PID 或无关进程。服务崩溃后连接器可能仍活着，因此单独记录并清理它的进程组。`captured_logs`、跨 principal 正文、时钟/边界暂停等缺少服务端测试配置的操作明确失败。签名 proof、resume proof、渲染/失败界面观测明确要求 owner 试用，不会自动开窗口。

当前 `core.api` 没有测试配置开关，只注册 `claude-code`。配置请求的 `fake/fixture` **没有被启用**；服务会返回 `CONNECTOR_NOT_CONFIGURED`。不能把 fake 映射到真实模型或在驱动里伪造成功。本单只报告产品缺口；主会话需安排服务端测试配置入口，显式启用假连接器、故障边界、审计和测试时钟。`wait_recovery_cycle` 也失败：产品当前只在启动时恢复，没有可观测的周期恢复时钟，不能用 sleep 冒充两个周期。

03、04、05、08、09、10 开启真模型时固定请求 `claude-code / sonnet / low`；其余编号始终用 fake。`claude_guard.py` 原样转发真实 CLI 的 stdin/stdout/stderr 和退出码，只校验模型、记录 native session id/实际模型，并用 flock 原子预留预算。**一次全套最多启动真实 CLI 10 次**，第 11 次在启动前拒绝。报告 `calls` 逐次保留编号、call id、native session id、Sonnet 请求值、CLI init/message_start 实际模型和退出码；被 SIGKILL 的调用可能没有 exit 记录。失败不自动重试。模型内部工具及 API 请求不等于 CLI 提示调用次数，当前预算按 A3 的提示调用口径计数。重复整套会产生新预算，须先核对累计调用账，本轮不得超过 10。

第 18 条实测：无 Origin 的 `POST /v1/auth/browser` 返回 403；合法同源 Origin 返回 200。WS cookie 无 Origin 返回 401，带同源 Origin 才可订阅；cookie 仍不能代替 HTTP bearer。HTTP、WS、OS 三个子场景都保留。

连接现有隔离服务或 Linux/Windows 隧道客户端时，可用 `ANPAI_M1_CONFIG=/path/to/private-config.json` 覆盖自动夹具；文件不得提交。含 `isolated`、`base_url`、`token_file`、`db`、`timeout`、`studio`、`brief`、`test_executor`、`control_argv`、`status_argv`、`ask_argv`、`cli_env`。真实 CLI 已支持 stdin DecisionInput 和 `ANPAI_IDEMPOTENCY_KEY`，不另造 HTTP CLI。19 只配置地址/令牌，不配共享数据库或控制命令；由 Mac owner 配合签名答复。外接真模型配置也必须自行提供 Sonnet 和调用预算 guard。

旧 `ANPAI_M1_MOCK=1` 仍可跑契约假服务（需开发依赖），仅用于客户端回归，不是产品通过证据。历史结果见 [MOCK-RESULTS.md](MOCK-RESULTS.md)，本轮结果见 [RESULTS.md](RESULTS.md)。
