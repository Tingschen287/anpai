# Claude Code 连接器（M1 B3，I1 接线）

`service.ClaudeCode` 把下面的 `ClaudeConnector` 接到 `core.backend` 的 Connector 接口，
`python3.12 -m core.api` 默认以 `claude-code` 注册。账本、轮次、租约和状态都归后端，
适配层只翻译：连接器事件转 `Turn.output/event`，终态转 `Turn.finish/stopped`。

- 会话 workdir 相对服务的 `--workspace`，必须是其中已有目录，否则建会话 409。
- 建会话时服务先定 native id；第一轮用 `--session-id <id>` 让 Claude 建会话，之后 `--resume <id>`。
  执行器的 model、effort（low…max）按会话传。
- 子进程环境来自 `turn.environment()`：`ANPAI_SESSION`（服务签发）、`ANPAI_BASE_URL`、
  `ANPAI_TOKEN_FILE`、`ANPAI_PYTHON`，`PATH` 前加仓库 `bin/`，所以主管能直接跑 `anpai`。
  只多传一个 `--allowedTools "Bash(anpai:*)"`，允许跑 `anpai` 这一个命令；不改 Claude 全局配置。
- `LeaseGate.lock` 用账本锁：租约写入都持有它，派发前的核验不会和接管交错。
- 进程组确认消失时记 `execution_stopped` 证据，unknown 轮次才能经 owner 签名续接。

Python 3.12 标准库，POSIX 进程后端。没有 Windows 原生后端。

## 接口

```python
gate = LeaseGate(store.lease_status)  # 每个服务仅一个，所有连接器和终端共用
connector = ClaudeConnector(gate, model="claude-haiku-4-5")
session = connector.start(session_id, workdir, lease_id=lease_id, generation=generation)
turn = connector.send(session, turn_id, text, lease_id=lease_id, generation=generation)
for event in turn.read():
    pass  # 服务过滤、落账后分配 epoch/seq，再经 HTTP/WS 发布
turn.wait()  # 等待进程退出、管道排空；返回最终 turn.state
connector.interrupt(session, lease_id=lease_id, generation=generation)
new = connector.resume(session, new_session_id, lease_id=lease_id,
                       generation=generation, confirmed=True)
```

`start` 只建立句柄，不调用模型。每次 `send` 启动一个 print-mode 进程，
使用 `claude -p --input-format stream-json --output-format stream-json --verbose --include-partial-messages`。
提示作为一条 stream-json 用户消息经 stdin 发送（纯文本 stdin 会被 Claude Code 当作管道材料，不算用户本人的话）；
第二轮起加 `--resume <native id>`。
只注入 `Session.env` 里服务签发的变量，继承现有登录环境；不读、复制认证或改写 CLI 配置。
不传 sandbox/MCP 参数；权限只按 `allowed_tools` 放开（服务只放 `anpai`）。sandbox 能力声明 unknown。

`Session` 提供 id/workdir/resource_id/native_id/state/turn。
`Turn` 提供 id/state/process/stopped/drained、单消费者 `read(timeout)` 和 `wait(timeout)`。
`process.pid` 及 returncode 可供服务保存停稳证据。`read` 在进程排空后结束。
不记录 stderr；持续排空以防死锁。单个 NDJSON 记录上限 1 MiB。

## 标准事件与取消

事件为 `{type,data}`，服务补充全局 version/epoch/seq，不能直接发裸事件到 WS。

| 原始事件 | 契约事件 |
| --- | --- |
| stream_event/text_delta | session.output，chunk/UTF-8 字节 offset |
| assistant/message 文本快照 | 无对应增量时补正文，避免正文重复 |
| assistant/tool_use、user/tool_result | session.turn_event，tool_call/tool_result |
| 最终 result.usage | usage，本轮 input/output；未报告为 null，忽略累计 modelUsage |
| 最终 result，is_error=false | done / succeeded |
| 最终 result，is_error=true | error / failed；退出码 0 也不算成功 |

所有事件固定携带启动时的 session_id/turn_id。thinking 不进入正文。
权限拒绝保留在终态 payload，tool_result.is_error 原样保留；done 不保证工具成功。
SIGINT 发给独立进程组，先标 cancel_pending；只有最终 error result 才是 interrupted 回执。
取消请求后及回执后的事件均 late=true，归原 turn；重复 result 不修订首个结果。
取消后的非错误 result 不算取消回执，结论 unknown。
即使收到 result，也要等进程排空且确认进程组消失才允许下一轮。

进程死亡、损坏协议、缺少 result、启动失败、超时均 unknown；不重试或自动重放。
超时杀掉原进程组并收割子进程；若组仍存在，stopped=false，继续禁止写入。
原 unknown Session/Turn 永不因续接改判。`resume` 只建新句柄，下一条人类消息才调用 CLI。

## B1 服务接线责任

1. 服务是唯一写入者。所有 ClaudeConnector 和受管终端共用一个 LeaseGate；
   租约 acquire/renew/release 与接管也持有 `gate.lock`，在入队及实际 send 时核验身份和 fence。
   `LeaseGate.hold` 直接接 `Store.lease_status`；缺失、过期、撤销或旧 generation 一律拒绝。
   活动/未解决 unknown turn 按 resource 跨 Session、跨连接器互斥；换租约不能绕过。
2. 服务按契约将临时 resource 与 `(claude,native_id)` 原子绑定，续接记录共用 resource。
   连接器另有 native/resource 冲突检查。裸终端 Claude 不受本服务控制，须代理输入或只读。
   进程内 gate 不能替代服务单实例锁和持久 store 约束。
3. 服务负责消息幂等、唯一 turn_id、正文过滤/秘密遮蔽、历史及 Session/Turn 状态落账。
   保存取消回执或停稳证据再转换账本终态；连接器本身不写 SQLite 或日志文件。
4. `confirmed=True` 是受信内部调用，服务必须先验证并消费绑定的 owner 签名证明，
   保存 unknown resolution，再创建新 Session；不能直接映射客户端传来的布尔值。
   重启恢复用持久记录构建 unknown Session，先核实原进程树已停，再传 `stop_verified=True`。
   没有可信停稳证据就保持阻塞。新 gate 不会启动或恢复任何旧进程。

## 验证

```sh
python3.12 -m unittest discover -s tests/core/connectors -v
ANPAI_REAL_CLAUDE=1 python3.12 -m unittest discover -s tests/core/connectors -v
```

默认全为假 CLI，真机测试跳过。显式启用才使用现有登录和 haiku，固定两次调用，
验证中文流和 native resume 上下文；不创建新认证环境，不读取认证文件。
连接器部分覆盖 M1 测试点 03、08、09、10、11、20。
完整 App/API/签名证明及真实故障验收仍由 M1 集成执行，不能以这些单测代替。
