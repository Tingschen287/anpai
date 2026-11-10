# 本机 API 骨架

`python3.12 -m core.api --data-dir /path/to/data --port 18761` 启动仅绑定 `127.0.0.1` 的服务。启动输出监听地址；本机令牌在数据目录的 `run/token`，权限 `0600`。同目录的 `run/service.lock` 在所有请求结束前保持独占锁。不要删除锁文件。

启动时依次：取数据目录锁，打开账本，登记本机 owner（`local`，human/mac_signed），注册 Claude 连接器（`claude-code`），跑重启恢复，最后起签名桥并报地址。可选参数：

| 参数（环境变量） | 用途，默认 |
|---|---|
| `--runtime-dir`（`ANPAI_RUNTIME_DIR`） | 签名桥 `human-proof.sock` 与密钥目录。给了 `--data-dir` 时默认 `<data-dir>/run`；都没给时 Mac 用 `~/Library/Application Support/Anpai/run`，与 App 默认一致 |
| `--workspace`（`ANPAI_WORKSPACE`） | 会话 workdir 相对它解析，必须是其中已有目录；默认家目录 |
| `--claude-command`（`ANPAI_CLAUDE_COMMAND`） | 启动 Claude 的命令，默认 `claude` |
| `--decision-ttl` | 要你定自创建起多少秒过期，默认 7 天，0 不过期；过期不改已记的答复 |
| `--signer-bundle-id`、`--signer-team-id` 或 `--signer-test-anchor`（`ANPAI_SIGNER_*`） | 签名桥认可的 App；不配时桥拒绝所有对端，答复和续接都关闭 |
| `--test-config`（须同时 `ANPAI_TEST_MODE=1` 和显式 `--data-dir`） | 只给测试：假连接器、故障注入、恢复周期、夹具，见 `core/testing/README.md`；缺一拒绝启动，App 从不传 |

HTTP 需要 bearer，Host 必须等于监听地址，Origin 如有提供必须精确匹配白名单。`POST /v1/auth/browser` 还需要同源 Origin 和 `Idempotency-Key`；签发的 cookie 只用于同源 WS，不能用于 HTTP 或证明人的身份。无认证的 query token 不生效。带 `X-Anpai-Session` 的请求只在后端 `authenticate_session` 认出本进程签发、账本里仍存在的会话时才转给后端，且快照、补拉、浏览器 cookie 和 WS 一律拒绝；不注入后端时全部拒绝。人的答复只认签名桥的证明。

`LocalService(data_dir, backend=..., events=..., port=...)` 支持依赖注入。业务后端提供 `handle(operation_id, path_params, query, body, headers)`，返回 `(status, JSON 对象)`；`APIError(status, code)` 表示契约错误。路由从 `contracts/openapi.json` 加载。内置 `/v1/status`、`/v1/snapshot`、`/v1/stream/events`、`/v1/auth/browser` 和 `/v1/stream`；其余路由在未注入时返回 501（需要人类证明的操作默认拒绝）。

事件源提供 `snapshot()` 和 `page(after, limit, epoch)`。快照的对象、epoch 和高水位必须来自同一事务，事件也须与对象变更同事务提交。分页必须按 seq 升序、after 排他，并对过期游标抛 `APIError(410, 'CURSOR_EXPIRED')`、未来游标抛 400。服务持续从此来源读取，衔接补拉和实时流。`MemoryEvents` 只供联调和测试，重启会换 epoch，不持久化；带 `bot` 过滤的补拉交给业务后端，未注入时返回 501。

后续真实业务后端负责调用者授权、写入字段校验、人类证明、幂等及乐观并发，并在存储事务内提交对象和事件。fixture 后端仅在测试中使用，不代表人类身份或真实业务实现。打包时须包含 OpenAPI 文件，或显式传入 `spec_path`。
