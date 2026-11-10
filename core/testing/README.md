# 测试模式（只给测试和验收驱动用）

```sh
ANPAI_TEST_MODE=1 python3.12 -m core.api --data-dir D --test-config CFG.json [其余参数照常]
```

三样缺一就拒绝启动（退出码 2，不取锁、不写令牌、不监听）：`--test-config`、`ANPAI_TEST_MODE=1`、显式 `--data-dir`。
只设环境变量、只给参数、环境变量不是 `1`、配置有未知字段或坏步骤，都拒绝。App 只传 `--data-dir --port`，
正式启动不导入本目录。公开接口与契约一字不差：`/v1/status` 不加 `test_mode`。
`fake`（version `test-fake`）符合契约 Connector（`id` 为非空字符串），留在 `/v1/status` 的 `connectors` 和 `GET /v1/connectors`。
控制口 `run/test/control.sock` 存在即测试模式。

状态目录 `D/run/test/`（0700）：`control.sock`、`fake.json`、`audit.jsonl`、`identity-<native>.json`，
以及运行中的 `faults.json`、`inject-<native>.json`。故障随进程消失：重启时清掉，按配置的 `faults` 重新布置。
unix socket 路径不能超过 104 字节，数据目录放短路径（如 `/private/tmp/...`）。

## fake 连接器

bot 执行器写 `{"cli": "fake", ...}`。`fake` 是产品自己的 Claude 适配器（`ClaudeCode`），只把 `claude`
换成 `fake_claude.py`：每轮起一个真子进程，走真实的 stream-json 解析、SIGINT 回执、迟到事件、进程组收尸和
停稳证据。子进程拿到服务注入的环境（`ANPAI_SESSION`、`ANPAI_BASE_URL`、`ANPAI_TOKEN_FILE`、
`PATH` 里有 `bin/anpai`），开局把实际收到的 `ANPAI_SESSION` 写进 `identity-<native>.json`。不调模型，不读凭据。

## 配置文件

```json
{
  "fake": {
    "scripts": [{"match": "持续输出", "steps": [{"stream": "第 {n} 行\n"}],
                 "on_interrupt": [{"result": "error"}, {"text": "迟到\n"}, {"result": "success"}, {"exit": 0}]}],
    "default": {"steps": [{"text": "fake reply\n"}, {"result": "success"}]},
    "turn_timeout": 300, "cancel_timeout": 10
  },
  "recovery_interval": 0.5,
  "faults": ["pause_at_message_saved"],
  "quota_exhausted": ["<bot id>"],
  "hold_run": "queued",
  "usage_sample": {"kind": "missing"}
}
```

`scripts` 按顺序对消息正文（服务遮蔽后的）做 `re.search`，都不中用 `default`。`on_interrupt` 默认
`[{"result": "error"}]`，即 Claude 的打断回执，随后 exit 0。全部字段可省。`faults` 只放全局故障
（边界暂停/退出、连接器罐头，见下表）。`quota_exhausted`、`hold_run`、`usage_sample` 是可选字段，
省略等于没布置；`clear` 会撤掉，包括配置里带来的，直到进程按配置重新启动。

| 步骤 | 作用 |
|---|---|
| `{"text": s, "split": n}` | 输出正文，每 n 个字符一片 |
| `{"stream": "… {n} …", "count": n, "interval": 秒}` | 逐行输出；省略 count 就一直输出到被打断 |
| `{"tool_result": s, "is_error": b}` | 一条工具结果（外来文字） |
| `{"run": [argv], "stdin": s, "unreachable": b}` | 真起子进程，记 tool_call 和 tool_result（stdout、退出码≠0 记 is_error）；unreachable 让它连不上服务 |
| `{"sleep": 秒}` / `{"wait": true}` | 等待；wait 等一次注入（之前已到的也算） |
| `{"result": "success"/"error", "message": s}` | 最终结果；之后的步骤都是迟到事件 |
| `{"exit": n}` / `{"die": true}` | 以 n 退出（不写 result 就是缺结果→unknown）/ 自己 SIGKILL |

## 控制

`python3.12 -m core.testing D/run/test/control.sock '<JSON>'`，或 `core.testing.control.call(path, request)`。
一行请求一行回答，失败是 `{"ok": false, "error": ...}`。

| 请求 | 回答 |
|---|---|
| `{"op": "status"}` | 可见标记：`test_mode: true`，以及 `boundary`、`paused`、`hits`、`connector_fault`、`recovery_cycles`、`quota_exhausted`、`hold_run`、`usage_sample` |
| `{"op": "recovery", "wait": 2, "timeout": 30}` | 等再跑完 2 个完整恢复周期：`recovery_cycles`、`reached`、`orphans` |
| `{"op": "fixture", "name": "foreign_content" 或 "symlink_content"}` | `body_ref` |
| `{"op": "fault", "scenario": …}` | 见下表，回答带当前 status |

| scenario | 参数 | 作用 |
|---|---|---|
| `pause_at_` / `exit_at_` + `message_saved`、`output_published`、`decision_saved`、`run_finished`、`review_saved` | | 该边界提交后：exit 立刻退出进程（退出码 86，不保证回 HTTP）；pause 从此冻结所有轮次（派发和连接器回报都等），HTTP 照常回答。`run_finished` 在 Run 状态写入之后；`review_saved` 在 Review 行写入之后 |
| `claude_missing` | | 每个 Claude 适配器（含 claude-code）下一次起进程用不存在的路径 → 真实启动失败 |
| `claude_logged_out`、`model_unreachable`、`service_unreachable` | | 新的 fake 轮次改跑罐头脚本：未登录、模型连不上（result 报错、exit 1）；子进程 `anpai ask` 连不上服务后 result 报错 |
| `still_writing` | | 新的 fake 轮次一直写、不交最终结果，轮次保持 running |
| `missing_final_receipt` | | 有正文，没有最终回执就退出 → unknown，不自动换人 |
| `hard_timeout` | | 轮次超时收成 0.3 秒，脚本睡住 → unknown。`clear` 或其他故障恢复原超时 |
| `side_effect_unbounded` | | 先真起子进程写下 `side-effect.txt`，再无回执退出 → unknown，文件留在工作目录 |
| `quota_exhausted` | `bot_id` | 该执行者此后每次起轮次前直接失败，错误码 `QUOTA_EXHAUSTED`，不起进程。产品自己的换人逻辑决定下一位。可多次调用，累加 bot；配置里写 id 数组 |
| `frontier_quota_unknown` / `frontier_quota_exhausted` / `frontier_quota_ok` | | 仅 E1 的策略额度夹具；对应 frontier 未知、用尽、可用。`clear` 和服务重启均撤销。生产没有该注入，未知额度必须停下请 owner |
| `hold_run` | `status`: `queued` / `running` / `unknown` | 此后新建的 Run 停在这个状态：不建轮次、不起连接器、不结束、不换人。`clear` 不补跑已经按住的 Run。配置字段同名，取值相同 |
| `freeze_clock` | `at`: 带时区的 ISO 时间 | 固定派工策略的日期，状态中的 `policy_at` 返回 UTC；不改租约或轮次超时的真实时钟。`clear` 撤销，重启不保留 |
| `usage_sample` | `kind`: `missing` / `unknown` / `sample` | 连接器回报的用量改成指定值。`missing` 和 `unknown` 两边都是 null，不会记成 0。`sample` 再带 `input_tokens`、`output_tokens`，各是非负整数或 null。配置字段是同一个对象 |
| `lease_expiry_still_writing` | `session_id` | 当前租约立刻到期（等于 30 s 没续）；在跑的旧进程继续写；回答带 `lease` |
| `tool_result_text` / `split_secret_output` | `session_id`、`text` | 注入正在跑的 fake 进程：一条工具结果 / 按 3 字符分片输出 |
| `late_error_exit_zero` | `session_id` | 注入新的打断处理：回执、迟到正文、迟到成功 result、exit 0。要在打断之前布置 |
| `inject` | `session_id`、`steps`、可选 `on_interrupt` | 任意注入 |
| `clear` | | 撤掉所有故障，放开暂停，删未取走的注入 |

注入只发给该会话正在跑的 fake 轮次，在它下一个安全点执行。

## 审计、恢复周期、夹具

- `audit.jsonl` 每行一条，不记正文：`start`（native_id、pid、pgid、script、identity、prompt_sha256、flags）、
  `run`（command、returncode）、`inject`、`signal`、`exit`（code）。进程被 SIGKILL 就没有 exit。
  重启不清空，可用来数“启动/投递次数”和“有没有自动重试”。
- 恢复周期：产品本身只在启动时恢复轮次，周期性工作只有要你定过期。测试模式每 `recovery_interval` 秒跑一个周期：
  跑一遍全部周期性工作（要你定过期），并列出账本里在跑却没有活连接器句柄的轮次（`orphans`，应为空）。
  周期只看不改轮次：不重启、不续接、不重送。
- `foreign_content`：第二个已登记 principal（`test:foreign`，bot/session）拥有并被授权的正文；窗口读它或拿它发消息都是 403。
- `symlink_content`：窗口自己的正文，存储文件被换成指向 `D/run/test/` 下同内容文件的符号链接；读和引用都被拒（409），不返回内容。

## M3 夹具（不是公开 API）

控制口 `{"op":"m3","cmd":...}`。只在测试模式进程里存在。正式启动不导入本目录，`/v1/status` 不加字段。
可选测试配置对象 `m3`（`timezone`、`limits`、`triage`、`rules`）只放进 `probe`，本包不替产品入账。
未接上的提交边界不能武装：`pause_at_` / `exit_at_` 加上 `raw_saved`、`event_committed`、`triage_committed`、`route_committed`、`quota_committed`、`draft_committed`，产品源码里还没有对应的 `probe.reached` 时，回答是 `未实现入口`。

| cmd | 作用 |
|---|---|
| `hooks` | 哪些产品钩子已经接上。缺的写在 `missing`，理由以 `未实现入口:` 开头 |
| `f1` | 合成插件：`install` / `discover` / `start` / `stop` / `status` / `kick` / `audit` / `argv`。真实发现、清单校验、独立进程、stdio。审计只记 pid、方法、请求 id、字节数 |
| `f2` | `pause`（分诊 / 排队投递）、`triage`（fixed / invalid / timeout / off）、`record` |
| `f4` | 测试配置注入额度、受控时钟、闸门规则。不提供额度写入或熔断恢复的公开 API |
| `f5` | `push` / `disconnect` / `catchup` / `lose_ack` / `cursor`。不联网、不要账号、不记正文 |
| `f6` | 假外部动作计数、工具白名单、工作空间写保护、共享记忆、发送凭据。夹具自己的 tcp 计数恒为 0，不能当成隔离证明 |

F3 仍走原来的 `fault`。产品要自己调用 `probe.reached`，并在源码里引用 `m3_triage`、`m3_pause`、`m3_limits`、`m3_clock`、`m3_rules`（或提供 `backend.intake`）。
F 单接线用的对象：`backend.plugin_host`、`backend.plugin_loop`、`backend.dingtalk_feed`、`backend.side_probe`、`backend.events.loaders['events']`。
待 owner 确认：额度怎么配与熔断恢复、监听规则的群/类型/优先级、分诊模型与失败重试、来源上下文与 thread 额度映射。
这里用现有字段、数组顺序、测试配置注入；失败后停下，不自动重试（`m3_retry` 恒为 false）。
