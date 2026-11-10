# M1 验收（01–20）

`test_m1.py` 每个编号一个 unittest，共 20 个。契约以仓库 `contracts/`（基线 da2bc57）为准。只用 Python 3.12 标准库；不写产品代码、不直接写 SQLite、不伪造人类证明。`OWNER-TRIAL.md` 是人工部分，自动通过不能替代试用。

从仓库根目录运行（`$PY312` 指向本机 Python 3.12）：

```sh
export PY312="$HOME/.local/bin/python3.12"
PYTHONDONTWRITEBYTECODE=1 "$PY312" -m unittest discover -s tests/acceptance/m1 -v
ANPAI_M1_MOCK=1 PYTHONDONTWRITEBYTECODE=1 "$PY312" -m unittest discover -s tests/acceptance/m1 -v
ANPAI_M1_CONFIG=/path/to/private-test-config.json PYTHONDONTWRITEBYTECODE=1 "$PY312" -m unittest discover -s tests/acceptance/m1 -v
ANPAI_M1_REAL_CLAUDE=1 ANPAI_M1_CONFIG=/path/to/private-test-config.json PYTHONDONTWRITEBYTECODE=1 "$PY312" -m unittest discover -s tests/acceptance/m1 -v
```

第一条默认连 `http://127.0.0.1:18761`，未实现入口为 FAIL。第二条每个用例独立启动/终止 `python -m contracts.mock_service`，用临时 loopback 端口；需要系统允许本机监听。假服务自身依赖 `contracts/requirements-test.txt`，可在临时 venv 安装后以其 Python 3.12 跑，或通过 PYTHONPATH 提供依赖；验收客户端没有第三方依赖。不要把 mock 模式用于产品通过证明。

03、04、05、08、09、10 默认 SKIP，说明会输出。开启真实 Claude 会消耗额度，需预先登录；其余测试默认请求测试连接器 `fake`，产品须在测试配置启用它，不得把它映射为真实模型。真模型模式默认 executor 为 claude-code / claude-haiku-4-5。06、07、11、14–17 的故障及自动对话先用测试连接器，里程碑通过仍须真实链路复验。缺少 App、签名驱动、CLI、数据库或测试适配器均 FAIL，不以 SKIP 掩盖。19 必须另在 Linux/Windows 测试进程跑，Mac 本机执行会 FAIL。

配置文件放私有测试目录，不提交真实路径、令牌或凭据。例如：

```json
{
  "isolated": true,
  "base_url": "http://127.0.0.1:18761",
  "token_file": "/path/to/test/run/token",
  "db": "/path/to/test/ledger.sqlite3",
  "timeout": 60,
  "studio": "m1",
  "brief": "m1/brief.md",
  "test_executor": {"cli": "fake", "model": "fixture", "effort": "low"},
  "executor": {"cli": "claude-code", "model": "claude-haiku-4-5", "effort": "low"},
  "control_argv": ["/path/to/test-driver"],
  "status_argv": ["anpai", "status"],
  "ask_argv": ["/path/to/anpai-ask-test-adapter"],
  "cli_env": {}
}
```

测试驱动约定是**验收夹具接口**，不是新增产品 HTTP API。产品尚未实现，驱动也尚未提供；不能靠返回固定成功值使验收变绿。驱动只控制独立测试账号/数据目录，通过产品公开入口造数。所有命令用 argv 执行，不经 shell。控制输入 stdin 为一行 JSON `{operation,...参数}`，stdout 一行 JSON，失败非零。普通操作回 `{}`，下列读取操作返回所列实测数据：

| operation | 参数与实际职责 / 返回 |
|---|---|
| launch_app / quit_app | 启动交付 .app / 完整正常退出；保持相同测试数据目录；等待服务就绪 |
| inspect_service | 从操作系统检查：`writer_pids:[整数]`、`listeners:[绑定IP]`；不能用配置值充当观测 |
| session_identity | session_id；从连接器启动测试适配器取得服务已签发关联值 `{anpai_session}`，不用可伪造标签；供 12 和 CLI 14 验证注册 bot |
| observe | session_id；从连接器进程监管与投递审计读 `connector_starts`、`deliveries`（计数）、`tool_calls:[命令文本]`；不得返回凭据 |
| wait_recovery_cycle | 真正跨过一个产品恢复周期；两个调用须跨过两个周期 |
| crash_service / crash_connector | 后者带 session_id；只杀隔离测试进程，保留 App/服务的对应其他部分 |
| fault | scenario；由**服务测试配置**启用/撤销下列故障，不向生产 API 加后门 |
| proof | decision_id、answer；驱动签名 App 经真实用户确认向桥申请，回 `{proof}`；不能直接写 proof 表或用 synthetic principal |
| resume_proof | session_id、lease_id、generation；签名 App 经用户确认申请，回 `{proof}` |
| takeover_lease | session_id；确认旧进程及子进程停稳后，经公开 lease API 接管，返回 LeaseView；不改旧 unknown |
| reject_untrusted_bridge_peers | decision_id；实际未授权签名进程、bot 子进程和另一 OS 用户尝试签名桥，任意成功即非零退出 |
| expire_proof / expire_decision | proof / decision_id；测试时钟或 TTL 配置推进过期，不直接改数据库 |
| restart_service | 脚本实际发送答复后主动关闭连接、不读响应，再查已落账；此操作重启服务且不删除审计或幂等记录 |
| assert_old_turn_stopped / assert_terminal_proxy | session_id；核实进程树停稳 / 终端确实受服务代理且不能绕过租约；不满足则非零 |
| foreign_content_ref | 用另一授权 principal 经正文接口创建素材，回 `{body_ref}`；同时准备 symlink/escape 逃逸场景 |
| captured_logs | 回 `{text}`，只限测试服务/连接器 stdout、stderr 和日志 |
| inspect_renderer | session_id；真实渲染观测 `script_executions:0`、`external_resource_requests:[]`、`unsafe_link_opens:[]` |
| inspect_failure | 读实际失败展示及调度审计 `{state:"failed或unknown",automatic_retries:0}` |

fault scenario：`pause_at_message_saved`、`pause_at_output_published`、`pause_at_decision_saved`（在已确认保存/发布后暂停连接器）；`late_error_exit_zero`（附 session_id/turn_id，模拟 exit 0 但最终 error 且迟到）；`lease_expiry_still_writing`；`tool_result_text`（附 text）；`split_secret_output`（跨 chunk 分割合成密钥）；`claude_missing`、`claude_logged_out`、`model_unreachable`、`service_unreachable`；`clear` 清除。驱动只做注入，判定仍查产品 HTTP/WS/CLI/只读账本。故障清理注册为 unittest cleanup。

CLI 调用传入 stdin JSON（DecisionInput），环境 `ANPAI_BASE_URL`、`ANPAI_IDEMPOTENCY_KEY` 及 cli_env；stdout 必须是产品 JSON，成功 0，失败非零并有 error、无伪造 id。ask_argv 的薄适配器必须按交付 `anpai ask --help` 把 JSON/幂等键/已注册 ANPAI_SESSION 转成真实 CLI 参数，再原样转发输出与退出码；不能自己发 HTTP 替代 `anpai`。契约没有定 CLI 参数和服务测试配置格式，所以这里未臆造产品 flags。凭据通过文件和私有配置传递，不进命令参数或 Git。

SQL 仅运行 `sqlite3 -readonly -json` 的 SELECT、integrity_check、foreign_key_check；无数据库时失败，不建替代库。WS 用 RFC6455 真握手、分片、ping/pong，校验响应/事件的契约形状；不把 ws fixtures 当实时订阅。历史、补拉有分页上限，坏游标会失败。

19 的 Linux/Windows 进程只配置 base_url/token_file，不配 db/control_argv，SSH 测试隧道终点保持服务只监听 127.0.0.1；owner 在 Mac 签名 App 中答复。该用例不读共享文件、不用 Mac SDK、不读库。timeout 留足人工答复时间。

当前结果见 [MOCK-RESULTS.md](MOCK-RESULTS.md)。所有编号在产品与人工条件满足前都不得勾“里程碑已通过”。
