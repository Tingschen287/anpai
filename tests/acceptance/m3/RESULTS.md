# M3 默认验收记录

14 PASS / 4 FAIL / 2 SKIP。退出码 1。

仅用隔离服务、fake 与合成离线输入。无窗口、无真实凭据、无外部网络；未运行 swift test。
FAIL 只记录已复现产品缺陷或经核对缺失的产品入口；驱动异常必须修复后重跑。部分断言通过不算整条通过。

| 编号 | 结果 | 理由 |
|---|---|---|
| 01 | PASS | 该编号全部自动断言通过 |
| 02 | PASS | 该编号全部自动断言通过 |
| 03 | PASS | 该编号全部自动断言通过 |
| 04 | PASS | 该编号全部自动断言通过 |
| 05 | PASS | 该编号全部自动断言通过 |
| 06 | PASS | 该编号全部自动断言通过 |
| 07 | PASS | 该编号全部自动断言通过 |
| 08 | PASS | 该编号全部自动断言通过 |
| 09 | PASS | 该编号全部自动断言通过 |
| 10 | PASS | 该编号全部自动断言通过 |
| 11 | PASS | 该编号全部自动断言通过 |
| 12 | PASS | 该编号全部自动断言通过 |
| 13 | FAIL | 未实现入口: 同一受信 thread 的事件续轮/第九跳入口；core/backend/_external.py:73,244 固定 event-<id> 且 hops=0 [{'scope': 'thread', 'metric': 'turns'}]；未实现入口: 同一受信 thread 的事件续轮/第九跳入口；core/backend/_external.py:73,244 固定 event-<id> 且 hops=0 [{'scope': 'thread', 'metric': 'hops'}] |
| 14 | FAIL | 未实现入口: 同一 thread 跨日及第九跳无产品入口；core/backend/_external.py:73,244 仅生成逐事件 thread |
| 15 | FAIL | 未实现入口: 具备工具白名单/只读工作空间/无共享记忆的可执行产品外部后端；core/connectors/service.py:20,core/connectors/acp.py:41,core/connectors/codex.py:30,core/connectors/grok.py:44 均拒绝外部启动，测试fake策略检查不能证明隔离 |
| 16 | PASS | 该编号全部自动断言通过 |
| 17 | FAIL | 产品缺陷: 慢消费者在4408关闭帧之前被截断/断开；core/api/websocket.py:125 [{'slow_consumer': '4408'}]；未实现入口: Store 无流留存裁剪操作，无法经产品入口制造同 epoch 过期游标；core/store/sqlite.py:1121 |
| 18 | PASS | 该编号全部自动断言通过 |
| 19 | SKIP | 待 owner 试用: 12 窗口环节、19、20 共用 tests/ui 一轮一次窗口；见 OWNER-TRIAL.md |
| 20 | SKIP | 待 owner 试用: 12 窗口环节、19、20 共用 tests/ui 一轮一次窗口；见 OWNER-TRIAL.md |

12 的窗口环节单独 SKIP；19、20 SKIP。见 [OWNER-TRIAL.md](OWNER-TRIAL.md)。

## 本轮边界

本轮只修改 `tests/acceptance/m3/` 与 `core/testing/`。所有入账、分诊、路由、额度和草稿均调用产品方法；SQLite 仅只读核对。正式启动不导入新增夹具。不运行 App、`swift test` 或窗口测试。

原 `H02–H18` 驱动占位断言已移除。没有用 SKIP 替代失败。自动编号的 FAIL 必须来自已执行断言或经代码核对确实缺失的产品入口。12 的窗口部分、19、20 单独留在 OWNER-TRIAL.md。

## 对测试点、设计与当前契约的逐条口径

| 编号 | 采用口径与实际驱动 |
|---|---|
| 01 | 按当前 Event.processing/links 验收；真实插件 accepted 前核对原文、哈希及账本，暂停分诊后放开到 list。 |
| 02 | 当前契约已补业务冲突：RPC -32602/CONFLICT、HTTP 409/CONFLICT；HTTP 幂等冲突另为 IDEMPOTENCY_CONFLICT。不存未过滤秘密哈希。重投核对原件、分诊次数及草稿不增加。 |
| 03 | 50 键各重投三次，并用两个真实插件与 HTTP 并发重投；插件分批不超过契约在途上限。正文标记与 sender/source 对齐；迟到事件另存。按实际到达处理，不发明来源时间/序号字段。 |
| 04 | 使用 B/E 的真实 intake_*、quota_before_commit/quota_committed、draft_committed 挂点，观察命中标记才重启。每挂点隔离根；原键重投、两个已完成恢复周期、完整性/外键/引用哈希及 unknown 不重放核对。 |
| 05 | 群/类型/优先级仍待 owner 确认。只用 source/sender_id/text_contains 的 AND 和数组首条命中。覆盖 ignore/list/wake/escalate、未命中、非法分诊/缺字段/额外指令/超时、显式重试；真实 fake 当前轮保持运行时排队，结束后各投递一次。 |
| 06 | run 按契约 argv，不经 shell。非法字段/id/run/schema、重复 id 经真实发现拒绝；独立 PID、initialize 顺序、激活词、shutdown 和收尸核对。 |
| 07 | 使用真实 30 秒初始化/请求/不读 stdin 超时；另跑崩溃及 stdout/stderr 洪泛。核对健康插件、HTTP/WS 活性、队列/请求/ID/日志上限、服务 RSS 增长及已确认事件重启保存。 |
| 08 | 1 MiB 按 UTF-8 字节。真实管道覆盖非 JSON、版本、notification、batch、错/重复 id、反向方法、初始化前/shutdown 后 emit、UTF-8 分片、单次写粘包及中文超限隔离。 |
| 09 | capabilities_v1 为已知权限子集，沿用 events.emit 等当前映射。覆盖声明/grant/source/身份/trust/面板、反向读取与答复拒绝、旧连接撤权、禁用及持久授权。边界仅为服务接口授权，不声称隔离恶意同 UID 插件。 |
| 10 | 使用实际钉钉插件及 synthetic.ndjson/data/cursor.json。宿主真实持久化后杀插件，丢失确认；核对游标未推进、重连重投、断连补拉重叠、过滤去重和禁用。重启后测试控制重新装载同一可信来源授权，不修改输入/游标。依赖规矩由 smoke 检查。 |
| 11 | 使用当前 Action shadow/executed 形状及 notify 参数；四类合成注册动作走通用/插件路径，核对 gate checks/Decision。测试 effect/shadow 伪字段、路径错配、未注册及 local 声明。观察真实 host.request 边界，不以常量零代替动作计数。 |
| 12 | 当前契约已提供 action-invocations、event_id/links。通过实际事件轮生成随机草稿；客户端关闭连接丢响应，同键并发/重启后仍同一份且无外部调用。签名桥窗口部分按公共规矩 SKIP。 |
| 13 | 不新增额度公开 API，注入 E 已有配置。逐一测试 bot tokens/runs、source wakeups、thread turns/hops、global tokens/runs/wakeups；global 不重复相加，人工请求继续，HTTP/WS 熔断通知。逐事件 thread 不能冒充同 thread 续轮或第九跳；缺失入口必须 FAIL。未配置额度不唤醒。 |
| 14 | 真实 20 并发争剩余 1、重投、额度提交崩溃（04）、重启、当地午夜、夏令时回拨及旧 thread 桶不重置。熔断不自动解除；同 thread 续轮缺失不以新 thread 代测。 |
| 15 | 外部原文与摘要均非权限，核对 trust/Decision/环境/摘要引用/动作调用。另测 claude-code/acp/codex/grok 四个生产连接器均拒绝外部唤醒且事件仍可见。测试 fake 的策略检查不证明工具/工作空间/记忆隔离，缺可执行产品后端仍 FAIL。 |
| 16 | 原文、摘要、stdout/stderr 均视为外部数据。使用 security.fixtures 与随机 bearer/password/api_key/配置秘密；插件分片、HTTP/WS、内容、账本/WAL及日志扫描；跨 principal、错哈希、越界及 symlink 引用均拒绝。 |
| 17 | 按当前 event.received 完整 Event 按 id 替换，快照含 events。断线期间分诊/路由/草稿/熔断，分页补拉与重复包恢复投影；正常重启 epoch 不变，停止后恢复备份换 epoch；慢消费者走真实 WS。产品没有同 epoch 留存裁剪入口则如实 FAIL，不写库制造结果。 |
| 18 | 独立 Python HTTP/WS 客户端读取与校验 schema；分页、原文、去向、鉴权、Host/Origin/session 与跨素材权限均走公开接口，不依赖 Swift 或直读账本完成展示。 |
| 19 | 窗口禁止开启；按 tests/ui 现有 AX 标识留待 owner，SKIP。 |
| 20 | 与 12/19 共用 owner 单窗口；截图不证明资源请求或脚本未执行，需真实探针，SKIP。 |

## 测试控制口

均经私有本地 socket 的 `op=m3`，不新增公开 API。

- F1 `cmd=f1`：install/discover/start/stop/status/kick/audit，以及 request/observe/activate；manifest 覆盖仅写合成插件，kick 为一次性发包；审计只存协议元数据。
- F2 `cmd=f2`：triage（fixed/invalid/timeout/off）、pause、delivery（暂停排队投递）、process（受控 retry）、drain、record（尝试/完成/持久 links/真实 fake 启动数）。失败不自动重试。
- F3 `op=fault` 的 exit_at/pause_at 真实挂点；`cmd=hooks` 列出实际调用；boundary.json 在退出前写命中。`cmd=wake,action=hold/release` 控制测试 fake 当前轮，便于 unknown 恢复检查。
- F4 `cmd=f4` 注入 E 额度、受控时钟与时区、已有规则切换；`cmd=wake,action=catalog` 注册合成动作策略，result 提供合成结构化草稿。所有扣费和草稿仍走产品。
- F5 `cmd=f5` install/push/catchup/disconnect/cursor/lose_ack；`cmd=recovery,action=reconnect` 在重启后重装可信来源授权。丢确认只在真实 receive 完成后断真实插件管道。
- F6 `cmd=f6` / `cmd=wake,action=observe` 读取真实 fake starts/inputs/environments 与 host.request 计数；工具、写入、记忆操作标为 unavailable，不能据此宣称通过隔离。
- 恢复/安全 `cmd=recovery` 提供产品 daily_backup、测试配置 secrets；窗口内容只在 OWNER-TRIAL.md。

待 owner 确认四项始终采用保守现状：未配置额度则不唤醒；失败不自动重试；不发明群/类型/优先级；不推断来源到共享 thread 的映射。产品缺入口的后续派单须先保留这些约束。

## 产品缺陷清单

基线 `2ae677a`（已含 F2 #66）。以下区分产品行为缺陷和未实现产品入口；后者不代表已发现安全绕过。没有把已修复的夹具错误列成产品问题。

| 编号 | 类型 | 缺陷一句话 | 严重度 | 建议归属 |
|---|---|---|---|---|
| 13、14 / M3-01 | 未实现入口 | 自动事件固定每事件新 thread、hops=0，缺同 thread 续轮和第九跳入口。 | 用不了 | backend / limits；先由 owner 确认来源到 thread 映射。 |
| 15 / M3-02 | 未实现入口 | 四个真连接器均拒绝外部唤醒，尚无可执行且可验证工具/写入/共享记忆限制的产品后端。 | 用不了 | connectors / backend；保留拒绝直到真实隔离验证完成。 |
| 17 / M3-03 | 产品缺陷 | 慢消费者在完整帧及 4408 关闭帧之前收到 EOF，无法收到约定的补拉关闭原因。 | 其他 | core/api 的 WebSocket 发送与背压处理。 |
| 17 / M3-04 | 未实现入口 | 持久事件流没有留存裁剪操作，无法经产品入口产生同 epoch 的留存过期游标。 | 其他 | core/store / backend；明确留存生命周期及受控操作。 |

### M3-01：thread 额度与第九跳

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 13 --point 14 --output /tmp/h3-thread.json`。13 的 thread/turns 与 thread/hops 子场景分别设置小额度，投两条事件；14 跨日/DST 后再次核对旧 thread 桶。

期望：同一条对话累积 turns/hops，达到上限停止，第九跳拒绝，跨日不重置 thread。实际：准入与用量都固定 `thread='event-'+event_id`，hops=0，每条新事件都是独立桶；没有把下一事件绑定既有受信 thread 或发起第九跳的入口。旧桶保留本身已经通过，不能用它代替同 thread 续轮。相关位置：`core/backend/_external.py:73`、`:74`、`:244`、`:245`。同 thread 绑定待 owner 确认，本轮没有发明 Event 字段。

### M3-02：可执行隔离后端

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 15 --output /tmp/h3-isolation.json`。fake 影子轮先实际生成摘要引用及草稿，然后分别把 bot 的 executor 设为 claude-code/acp/codex/grok，投相同 wake 规则事件。

期望：外部会话有可验证的工具白名单、只读工作空间、无共享记忆、无发送凭据，并能实际尝试禁止操作。实际：真连接器全被拒绝，事件可见为 list/limited；fake 只提供无执行器的策略检查，不能实际发起工具/文件写入/共享记忆操作。安全拒绝断言已通过，本条仍因产品能力缺失 FAIL。位置：`core/connectors/service.py:20`、`core/connectors/acp.py:41`、`core/connectors/codex.py:30`、`core/connectors/grok.py:44`；拒绝入口 `core/backend/_m3_runtime.py:166`。不能派成“给 fake 加恒零计数就通过”。

### M3-03：慢消费者缺少 4408

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 17 --output /tmp/h3-stream.json`。真实 WS 连接设置 SO_RCVBUF=1024；通过正常分诊连续产生三条 800000 字节摘要事件；客户端不读 3 秒（超过服务发送超时），再按帧恢复读取。

期望：完整帧后收到关闭码 4408，随后可重新取快照。实际：完整帧/4408 前已截断或断开。`sendall` 发送部分大帧后超时，错误分支再写关闭帧也可能超时且被吞掉。位置：`core/api/websocket.py:25`、`:33`、`:67`、`:70`、`:125`。后续快照、账本、恢复备份换 epoch 和引用核对均继续执行；本缺陷不表示事件落账丢失。

### M3-04：同 epoch 留存过期

同上运行 17。期望：产品生命周期可裁剪历史流，使旧 after 返回 CURSOR_EXPIRED，客户端重取快照。实际：`core/store/sqlite.py:1121` 的 stream_events 仅在已有序号缺口时检测过期（`:1131`–`:1133`）；Store 没有创建这种缺口的留存方法，服务也未接留存策略。本轮没有直接写 SQLite、代理伪造 410 或通过换 epoch 冒充同 epoch 过期。恢复备份后的旧 epoch 410 已独立实测。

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
