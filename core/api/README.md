# 本机 API 骨架

`python3.12 -m core.api --data-dir /path/to/data --port 18761` 启动仅绑定 `127.0.0.1` 的服务。启动输出监听地址；本机令牌在数据目录的 `run/token`，权限 `0600`。同目录的 `run/service.lock` 在所有请求结束前保持独占锁。不要删除锁文件。

启动时取数据目录锁，打开账本，登记本机 owner（`local`，human/mac_signed），注册 `claude-code`、`acp`、`codex`、`grok`、`opencode`，跑重启恢复，最后起签名桥并报地址。`opencode` 用于本机会话，支持 `low`、`medium`、`high` 和 `default`。主管会话经限权核验通过后放行：启动前后各核验一次隔离目录、可执行文件与配置，发现插件、附加指令、用户自定义命令或代理、同名 `anpai` MCP 或 build 代理自带系统提示时不放行；核验失败默认拒绝启动。

可选参数如下。

| 参数（环境变量） | 用途，默认 |
|---|---|
| `--runtime-dir`（`ANPAI_RUNTIME_DIR`） | 签名桥 `human-proof.sock` 与密钥目录。给了 `--data-dir` 时默认 `<data-dir>/run`；都没给时 Mac 用 `~/Library/Application Support/Anpai/run`，与 App 默认一致 |
| `--workspace`（`ANPAI_WORKSPACE`） | 会话 workdir 相对它解析，必须是其中已有目录；默认家目录 |
| `--claude-command`（`ANPAI_CLAUDE_COMMAND`） | 启动 Claude 的命令，默认 `claude` |
| `--decision-ttl` | 要你定自创建起多少秒过期，默认 7 天，0 不过期；过期不改已记的答复 |
| `--stream-max-events`（`ANPAI_STREAM_MAX_EVENTS`） | 同一 epoch 最多保留的流事件数，默认 10000，必须大于 0；启动、提交事件及读取补拉时裁剪 |
| `--signer-bundle-id`、`--signer-team-id` 或 `--signer-test-anchor`（`ANPAI_SIGNER_*`） | 签名桥认可的 App；不配时桥拒绝所有对端，答复和续接都关闭 |
| `--test-config`（须同时 `ANPAI_TEST_MODE=1` 和显式 `--data-dir`） | 只给测试：假连接器、故障注入、恢复周期、夹具，见 `core/testing/README.md`；缺一拒绝启动，App 从不传 |

HTTP 需要 bearer，Host 必须等于监听地址，Origin 如有提供必须精确匹配白名单。`POST /v1/auth/browser` 还需要同源 Origin 和 `Idempotency-Key`；签发的 cookie 只用于同源 WS，不能用于 HTTP 或证明人的身份。无认证的 query token 不生效。带 `X-Anpai-Session` 的请求只在后端 `authenticate_session` 认出本进程签发、账本里仍存在的会话时才转给后端，且快照、补拉、浏览器 cookie 和 WS 一律拒绝；不注入后端时全部拒绝。人的答复只认签名桥的证明。

`LocalService(data_dir, backend=..., events=..., port=...)` 支持依赖注入。业务后端提供 `handle(operation_id, path_params, query, body, headers)`，返回 `(status, JSON 对象)`；`APIError(status, code)` 表示契约错误。路由从 `contracts/openapi.json` 加载。内置 `/v1/status`、`/v1/snapshot`、`/v1/stream/events`、`/v1/auth/browser` 和 `/v1/stream`；其余路由在未注入时返回 501（需要人类证明的操作默认拒绝）。

`GET /v1/connectors` 的 OpenAPI 契约允许不可用条目带 `unavailable_reason` 字符串。三家原生 CLI 的发现检查使用有超时和缓存的 `--version`，不调模型。保存 Bot、建 Session、派 Run 或续接遇到不可用执行器时返回 HTTP 409 和原因。续接使用旧会话锁定的 Bot 版本。

`GET /v1/connectors?catalog=1` 在每个条目上追加只读模型目录：`models`（最多 2048 项，每项 `id`、`source` 为 `configured`/`bundled`、可选 `supported_efforts`）、`supported_efforts`（连接器级档位上限）和可选 `model_discovery_error`（`unsupported`、`unavailable`、`timeout`、`failed`、`invalid_output`）。`refresh=1` 隐含目录并绕过 60 秒缓存；两者只接受精确的 `0` 或 `1`（`01`、负数、超长数字等一律拒绝），其他值或重复参数返回 `400 INVALID_REQUEST`。不传时响应与原契约逐字段一致，`/v1/status` 不带目录字段。目录读取在账本事务外执行，不读凭据、不建会话、不调模型，隔离边界见 `core/connectors/README.md`。

事件源提供 `snapshot()` 和 `page(after, limit, epoch)`。快照的对象、epoch 和高水位必须来自同一事务，事件也须与对象变更同事务提交。分页必须按 seq 升序、after 排他，并对过期游标抛 `APIError(410, 'CURSOR_EXPIRED')`、未来游标抛 400。服务持续从此来源读取，衔接补拉和实时流。`MemoryEvents` 只供联调和测试，重启会换 epoch，不持久化；带 `bot` 过滤的补拉交给业务后端，未注入时返回 501。

流保留最多 7 天，达到数量上限时提前裁剪，故高事件量下不保证保留满 7 天。旧账本升级时没有历史时间戳，从升级时开始计算这批事件的保留期。被裁掉的游标（包括 0）返回 410，客户端须重取快照；关闭码 4408 后从最后一条完整应用的事件补拉，若游标已过期也须重取快照。面板当前值独立保存，不随流裁剪丢失。

验收慢消费者时，可将订阅连接的 `SO_RCVBUF` 设为 1024、暂停读取，再持续产生大事件至服务发送阻塞超过 1 秒；恢复读取后应依次读到完整的帧和 4408。服务等待慢客户端读取完关闭帧；客户端一直不读时，服务关闭会中断等待。`tests/core/api/test_stream_transport.py` 用同步信号验证该过程。

后续真实业务后端负责调用者授权、写入字段校验、人类证明、幂等及乐观并发，并在存储事务内提交对象和事件。fixture 后端仅在测试中使用，不代表人类身份或真实业务实现。打包时须包含 OpenAPI 文件，或显式传入 `spec_path`。

## 自动额度启动配置

服务在启动时读取 `<data-dir>/limits.json`（JSON，与 `--m3-config` 相同风格）。
示例：`{"timezone":"UTC","limits":{"bot":{"tokens":1000,"runs":10},"source":{"wakeups":10},"thread":{"turns":8,"hops":8},"global":{"tokens":1000,"runs":10,"wakeups":10}}}`。
省略的上限为 0；缺文件禁止自动唤醒。损坏文件拒绝启动并打印 `invalid limits.json`，不输出内容。
改文件后重启生效，保留已经扣记的用量与熔断。生产额度以此文件为准，`--m3-config` 继续提供来源授权与密钥过滤。
thread 由受信来源插件给出的 `(source, group_id, thread_id)` 精确归并，缺 thread_id 仍按事件独立计算。
每次自动准入预扣一轮与一跳，跳数最多 8，完成用量不重复扣。对话桶不跨日重置。
熔断不会跨日或重启自动解除。owner 本机 window 可用带幂等键的 `POST /v1/limits/reset`，正文 `{scope,key}`，
解除指定身份的所有额度桶；未结清用量或在途轮次时拒绝，解除前用量、操作者和时间留在账本。
