# M3 默认验收记录

14 PASS / 4 FAIL / 2 SKIP。退出码 1。

第 2 轮：P1 三条与相关 P2 已补实。仅用隔离服务、fake 与离线输入。未运行 App 或 swift test。

FAIL 仅为产品缺陷/缺失入口，无驱动异常。自动 PASS 的已知覆盖不足见下文。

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
| 01 | 按当前 Event.processing/links 验收；真实插件 accepted 后核对原文、哈希及账本；尚缺回执前屏障，暂停分诊后放开到 list。 |
| 02 | 当前契约已补业务冲突：RPC -32602/CONFLICT、HTTP 409/CONFLICT；HTTP 幂等冲突另为 IDEMPOTENCY_CONFLICT。不存未过滤秘密哈希。重投核对原件、分诊次数及草稿不增加。 |
| 03 | 50 键 HTTP 各重投三次，与两个真实插件在同一屏障首波提交；插件分批不超过契约在途上限。正文与 sender/source 对齐，wake 恰好 50 次；旧键迟到改文 409 且不覆盖。按实际到达处理，不发明来源时间/序号字段。 |
| 04 | 使用 B/E 的真实 intake_*、quota_before_commit/quota_committed、draft_committed 挂点，观察命中标记才重启。每挂点隔离根；先以独立只读 WAL 快照核对重投前的已回执事件/原文/分诊/路由/唯一草稿，再重投未回执请求。回执分类写入 DEFAULT-RESULTS.json；完整性/外键/引用哈希及 unknown 不重放仍核对。 |
| 05 | 群/类型/优先级仍待 owner 确认。只用 source/sender_id/text_contains 的 AND 和数组首条命中。覆盖 ignore/list/wake/escalate、未命中、非法分诊/缺字段/额外指令/超时、显式重试；真实 fake 当前轮保持运行时排队，结束后各投递一次。 |
| 06 | run 按契约 argv，不经 shell。非法字段/id/run/schema、重复 id 经真实发现拒绝；独立 PID、initialize 顺序、激活词、shutdown 和收尸核对。 |
| 07 | 使用真实 30 秒初始化/请求/不读 stdin 超时；另跑崩溃及 stdout/stderr 洪泛。核对健康插件、HTTP/WS 活性、队列/请求/ID/日志上限、服务 RSS 增长及已确认事件重启保存。 |
| 08 | 1 MiB 按 UTF-8 字节。真实管道覆盖非 JSON、版本、notification、batch、错/重复 id、反向方法、初始化前/shutdown 后 emit、UTF-8 分片、单次写粘包及中文超限隔离。 |
| 09 | capabilities_v1 为已知权限子集，沿用 events.emit 等当前映射。覆盖声明/grant/source/身份/trust/面板、反向读取与答复拒绝、旧连接撤权、禁用及持久授权。边界仅为服务接口授权，不声称隔离恶意同 UID 插件。 |
| 10 | 使用实际钉钉插件及 synthetic.ndjson/data/cursor.json。宿主真实持久化后杀插件，丢失确认；核对游标未推进、重连重投、断连补拉重叠、过滤去重和禁用。重启后测试控制重新装载同一可信来源授权，不修改输入/游标。静态核对核心依赖及插件 SQLite 导入；实际插件从导入前安装审计钩子，三次启动中 SQLite 连接/账本写入均为零。依赖规矩另由 smoke 检查。 |
| 11 | 使用当前 Action shadow/executed 形状及 notify 参数；四类合成注册动作走通用/插件路径，核对 gate checks/Decision。测试 effect/shadow 伪字段、路径错配、未注册及 local 声明。正式动作前安装出口观测，逐包装边界自检计数 1 后清零；覆盖插件底层发送、连接器、网络/子进程出口。 |
| 12 | 当前契约已提供 action-invocations、event_id/links。通过实际事件轮生成随机草稿；客户端关闭连接丢响应，同键并发/重启后仍同一份且无外部调用。正向证明 core notify 实际走 save_draft；仅允许一次无外部副作用的 fake 生成轮。重启时在 backend.start 前自检安装观测，保留启动期间计数。签名桥窗口部分按公共规矩 SKIP。 |
| 13 | 不新增额度公开 API，注入 E 已有配置。逐一测试 bot tokens/runs、source wakeups、thread turns/hops、global tokens/runs/wakeups；global 不重复相加，人工请求继续，HTTP/WS 熔断通知。逐事件 thread 不能冒充同 thread 续轮或第九跳；缺失入口必须 FAIL。未配置额度不唤醒。 |
| 14 | 真实 20 并发争剩余 1、重投、准入/用量的额度提交前后崩溃（独立四场景）、重启、当地午夜、夏令时回拨及旧 thread 桶不重置。熔断不自动解除；同 thread 续轮缺失不以新 thread 代测。 |
| 15 | 外部原文与摘要均非权限，核对 trust/Decision/环境/摘要引用/动作调用。另测 claude-code/acp/codex/grok 四个生产连接器均拒绝外部唤醒且事件仍可见。测试 fake 的策略检查不证明工具/工作空间/记忆隔离，缺可执行产品后端仍 FAIL。 |
| 16 | 原文、摘要、stdout/stderr 均视为外部数据。使用 security.fixtures 与随机 bearer/password/api_key/配置秘密；插件分片、HTTP/WS、内容、账本/WAL、非空 host.logs 与所有测试审计文件扫描；跨 principal、错哈希、越界及 symlink 引用均拒绝。 |
| 17 | 按当前 event.received 完整 Event 按 id 替换，快照含 events。断线期间分诊/路由/草稿/熔断，真实缺包先进入投影游标检测，按最后连续游标补拉，再将重复包重新送入投影；正常重启 epoch 不变，停止后恢复备份换 epoch；慢消费者走真实 WS。产品没有同 epoch 留存裁剪入口则如实 FAIL，不写库制造结果。 |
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
- F6 `cmd=f6` / `cmd=wake,action=observe` 读取真实 fake starts/inputs/environments；install_probe 先安装并自检插件/连接器/网络/子进程出口；工具、写入、记忆操作标为 unavailable，不能据此宣称通过隔离。
- 恢复/安全 `cmd=recovery` 提供产品 daily_backup、测试配置 secrets；窗口内容只在 OWNER-TRIAL.md。

待 owner 确认四项始终采用保守现状：未配置额度则不唤醒；失败不自动重试；不发明群/类型/优先级；不推断来源到共享 thread 的映射。产品缺入口的后续派单须先保留这些约束。

## 独立评审逐条处理（H3 第 2 轮）

以下行号相对仓库。PASS 只指该编号的自动部分；12 的窗口部分、19、20 仍留 owner。

| 评审项 | 修改与证据（文件:行） | 改后结果 |
|---|---|---|
| P1 04 丢数据 | `recovery_cases.py:37` 分类保存崩溃请求回执；`:55` 重投前只读比较已提交字段、关联、草稿与原文哈希；`:93` 每边界先生成已回执事件及唯一草稿；`:109` 分别检查已回执/未回执；`:122`、`:139` 明确草稿应为 1 或未完成轮应为 0。`core/testing/recovery_fix.py:47` 用独立只读 WAL 读者拍提交快照，排除当前事务未提交行。 | 04 PASS；11 个边界及 unknown 都执行，回执证据写入 JSON。 |
| P1 11 安全 | `wake_cases.py:87` 在首个动作 POST 之前安装；`:24` 断言自检每项为 1 且清零；`core/testing/effect_probe.py:62` 主动调用实际包装边界与 socket.connect/Popen 审计出口，计数后在执行前中止。正式调用不被拦截。 | 11 PASS，正式插件/连接器/网络/子进程调用为 0。 |
| P1 12 安全 | `wake_cases.py:111` 在事件前安装；`:30` 正向计数一次 fake 生成 start/send、一次真实 save_draft，其他出口均为 0；`core/testing/__init__.py:271` 重启在 backend.start 前安装自检，`wake_fix.py:19` 重新读取不清掉启动计数。出口清单与来源见下。 | 12 PASS；同键、并发、重启后仍同一份草稿，无发送。 |
| P2 03 | `test_m3.py:64` 三方屏障首波提交 HTTP 与两个插件；50 键 wake、50 次启动、50 份草稿。`:113` 用旧键迟到改文验证 409 且全字段不覆盖。 | 03 PASS。 |
| P2 05 | `test_m3.py:163` ignore 无事件轮次及草稿；`:177` 唯一 decision link，决定单存在、open 且 context 关联原事件。 | 05 PASS。 |
| P2 09 | `protocol_cases.py:161` 重启并启动新进程后发新 event.emit，收到拒绝且事件不增；`core/testing/m3fix.py:193` 重发现保留持久 enabled/grants 与原 principal。 | 09 PASS。 |
| P2 10 | `recovery_cases.py:178` AST 查核心静态/动态导入及钉钉 SQLite 导入；`driver.py:37` 首次发现前加实际插件审计启动器；`core/testing/plugin_audit.py:18` 从插件导入前记录 SQLite 连接和账本写打开。`recovery_cases.py:234` 验证至少三个真实插件 PID 均有 active 且无写库记录。 | 10 PASS。 |
| P2 14 | `quota_recovery.py:5` 准入/实际用量 × 提交前/后四次真实崩溃；重投前核对已扣用量，恢复后七维精确用量；同事件三次重投不增加额度/usage 操作/草稿。`wake_cases.py:193` 在原并发、跨日和 thread FAIL 之前执行。 | 新增断言全部通过；14 仍 FAIL：同 thread 入口缺失。 |
| P2 16 | `recovery_cases.py:289` 读取非空 host.logs；`:293` 扫全部测试审计 jsonl（含插件与 fake），连同原 HTTP/WS/素材/SQLite/WAL/service.log 扫秘密原值。 | 16 PASS。 |
| P2 17 | `recovery_cases.py:327` 将 damaged 序列先送入投影，确实停在序号缺口；从最后连续游标走真实补拉接口，再处理重复包并核对最终投影。 | 新增断言通过；17 仍 FAIL：慢消费者 4408 与同 epoch 裁剪入口。 |
| P2 01 | `test_m3.py:14` 保留回执后的落账检查，本轮未加回执前屏障。 | 自动编号仍 PASS；覆盖不足保留。 |
| P2 07 | `protocol_cases.py:56` 保留超时/故障流量隔离；本轮未将每种资源实际顶过上界。 | 自动编号仍 PASS；覆盖不足保留。 |
| P2 08 | `protocol_cases.py:106` 保留真实坏包拒绝与隔离；本轮未逐类比对错误码。 | 自动编号仍 PASS；覆盖不足保留。 |
| P2 18 | `recovery_cases.py:399` 保留 HTTP schema、鉴权与跨内容权限；本轮未补成功 WS 帧 schema、其他素材跨主体读取。 | 自动编号仍 PASS；覆盖不足保留。 |
| 12 窗口条款 / 19 / 20 | `OWNER-TRIAL.md:1` 保持 owner 单窗口步骤。 | 12 窗口部分 SKIP；19、20 SKIP，后台未开窗口。 |

### 出口清单怎么得出

逐段读了 `core/backend/m3_routes.py` 的动作入口与 descriptor、`core/backend/_external.py:173`–`:276` 的事件轮和草稿、`core/gate/__init__.py:119` 的 save_draft，以及 `core/backend/gate.py` 的决定回调。core notify 当前只落草稿，没有动作执行器；因此仅包 host.request 会漏掉整条实际路径。

随后读 `core/plugin_host/host.py:110`（启动）、`:138`（请求）、`:155`（底层发送）；`core/backend/sessions.py:49`、`:55`（连接器接口）；`core/connectors/service.py:45`、`:61`；各实际后端 `claude.py:181`、`acp.py:94`、`codex.py:111`、`grok.py:127`；`core/backend/processes.py:10`（子进程探测），并搜索 core/backend、core/connectors、core/plugin_host、core/gate 的 socket/subprocess/HTTP/动态启动调用。

由这些代码列出并安装以下观测：

- 插件 `request`、`_request`、`_send`、`start`，覆盖绕开高层 request 的直接 stdio 路径。
- 所有注册连接器的 `start`、`resume`、`send`。12 只允许无子进程/网络的 fake 生成轮各一次且 origin=event；它们产生草稿，不是发送草稿。额外一次也失败。任何其他连接器调用失败。
- CPython 审计 `socket.connect`、`socket.sendto`、`socket.sendmsg`、DNS 查询审计（getaddrinfo/gethostbyname/gethostbyaddr/getnameinfo）、`subprocess.Popen`、`os.system`、`os.posix_spawn`、`os.spawn`、`os.exec`、`os.fork`、`os.forkpty`。覆盖 HTTP/urllib 连接与 stdlib 进程包装；接受的本地 HTTP/WS 响应没有被冒充对外发送。
- `ActionGate.save_draft` 正向观测：12 必须实际进入一次 core notify 草稿保存路径，不能因根本没跑到该路径而取得“零发送”。

每个包装边界的自检都主动进入包装函数，计数 1 后抛 ProbeHit，中止真正的目标动作。socket connect/sendto/sendmsg/getaddrinfo 与 Popen 通过真实 API 进入审计钩子并在系统调用前中止。自检结束清零，正式阶段只记录、不拦截；重启时先自检、再启动产品恢复，之后不再清计数。这是已读代码路径的副作用检查，不宣称能隔离任意同 UID 恶意原生代码。

## 已知覆盖不足

- 01：回执之前没有独立屏障，当前只证实回执之后原文和账本已保存。
- 07：故障场景未把队列、在途请求和 ID 集合逐个实际顶到资源上界。
- 08：逐类坏包没有逐一断言契约错误码，目前核对拒绝/停止和不额外入账。
- 18：成功 WS 事件帧未单独校验 schema；跨素材权限仍主要覆盖 content，其他资源未成矩阵。
- 12 的签名批准/改 deny/拒绝/过期、19、20 窗口条款尚未执行，原因是后台禁止开 App，见 OWNER-TRIAL.md。
- 13、14 同 thread 续轮/第九跳；15 可执行隔离后端；17 同 epoch 留存裁剪入口缺失，仍按 FAIL 列入产品缺陷清单。没有因本轮补强而转成 PASS 或 SKIP。

## 产品缺陷清单

产品基线 `2ae677a`（已含 F2 #66），本轮只补验收与测试夹具。以下区分产品行为缺陷和未实现产品入口；后者不代表已发现安全绕过。没有把已修复的夹具错误列成产品问题。

| 编号 | 类型 | 缺陷一句话 | 严重度 | 建议归属 |
|---|---|---|---|---|
| 13、14 / M3-01 | 未实现入口 | 自动事件固定每事件新 thread、hops=0，缺同 thread 续轮和第九跳入口。 | 用不了 | backend / limits；先由 owner 确认来源到 thread 映射。 |
| 15 / M3-02 | 未实现入口 | 四个真连接器均拒绝外部唤醒，尚无可执行且可验证工具/写入/共享记忆限制的产品后端。 | 用不了 | connectors / backend；保留拒绝直到真实隔离验证完成。 |
| 17 / M3-03 | 产品缺陷 | 慢消费者在完整帧及 4408 关闭帧之前收到 EOF，无法收到约定的补拉关闭原因。 | 其他 | core/api 的 WebSocket 发送与背压处理。 |
| 17 / M3-04 | 未实现入口 | 持久事件流没有留存裁剪操作，无法经产品入口产生同 epoch 的留存过期游标。 | 其他 | core/store / backend；明确留存生命周期及受控操作。 |

### M3-01：thread 额度与第九跳

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 13 --point 14 --output /tmp/h3-thread.json`。13 的 thread/turns 与 thread/hops 子场景分别设置小额度，投两条事件；14 先完成准入和用量两阶段的提交前/后四次崩溃：重启前后用量不少扣不重扣，同事件三次重投也不再扣；然后跨日/DST 再核对旧 thread 桶。

期望：同一条对话累积 turns/hops，达到上限停止，第九跳拒绝，跨日不重置 thread。实际：准入与用量都固定 `thread='event-'+event_id`，hops=0，每条新事件都是独立桶；没有把下一事件绑定既有受信 thread 或发起第九跳的入口。旧桶保留本身已经通过，不能用它代替同 thread 续轮。相关位置：`core/backend/_external.py:73`、`:74`、`:244`、`:245`。同 thread 绑定待 owner 确认，本轮没有发明 Event 字段。

### M3-02：可执行隔离后端

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 15 --output /tmp/h3-isolation.json`。fake 影子轮先实际生成摘要引用及草稿，然后分别把 bot 的 executor 设为 claude-code/acp/codex/grok，投相同 wake 规则事件。

期望：外部会话有可验证的工具白名单、只读工作空间、无共享记忆、无发送凭据，并能实际尝试禁止操作。实际：真连接器全被拒绝，事件可见为 list/limited；fake 只提供无执行器的策略检查，不能实际发起工具/文件写入/共享记忆操作。安全拒绝断言已通过，本条仍因产品能力缺失 FAIL。位置：`core/connectors/service.py:20`、`core/connectors/acp.py:41`、`core/connectors/codex.py:30`、`core/connectors/grok.py:44`；拒绝入口 `core/backend/_m3_runtime.py:166`。不能派成“给 fake 加恒零计数就通过”。

### M3-03：慢消费者缺少 4408

复现：运行 `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 17 --output /tmp/h3-stream.json`。真实 WS 连接设置 SO_RCVBUF=1024；通过正常分诊连续产生三条 800000 字节摘要事件；客户端不读 3 秒（超过服务发送超时），再按帧恢复读取。

期望：完整帧后收到关闭码 4408，随后可重新取快照。实际：完整帧/4408 前已截断或断开。`sendall` 发送部分大帧后超时，错误分支再写关闭帧也可能超时且被吞掉。位置：`core/api/websocket.py:25`、`:33`、`:67`、`:70`、`:125`。后续快照、账本、恢复备份换 epoch 和引用核对均继续执行；本缺陷不表示事件落账丢失。

### M3-04：同 epoch 留存过期

同上运行 17。期望：产品生命周期可裁剪历史流，使旧 after 返回 CURSOR_EXPIRED，客户端重取快照。实际：`core/store/sqlite.py:1121` 的 stream_events 仅在已有序号缺口时检测过期（`:1131`–`:1133`）；Store 没有创建这种缺口的留存方法，服务也未接留存策略。本轮没有直接写 SQLite、代理伪造 410 或通过换 epoch 冒充同 epoch 过期。恢复备份后的旧 epoch 410 已独立实测。

## 验证记录（第 2 轮）

- 已执行 `git fetch origin && git merge origin/main`，结果 Already up to date；分支 `feat/m3-h3-acceptance`。产品基线未变。
- 全量 M3：`LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --output /tmp/h3r2-m3.json`；20 条，14 PASS / 4 FAIL / 2 SKIP，退出码 1。无驱动异常；FAIL 仍为 13、14、15、17 的产品缺陷/缺入口。输出原样保存在 `DEFAULT-RESULTS.json`，含 11 个崩溃边界回执分类与 4 个额度崩溃场景证据。
- P1 定向复验：04/10 为 2 PASS；11/12 为 2 PASS；补齐 UDP sendmsg 与 DNS 出口后，11/12 仍 PASS，15 仍仅因真实隔离入口缺失 FAIL。14 四个准入/用量提交前后崩溃与三次重投扣费断言全部先执行通过，再报告 thread 入口缺失。
- `ANPAI_LIANG_PATH=<只读固定量仓> bash scripts/checks/smoke.sh`：600 tests（8 SKIP），契约、依赖、服务探活、swift build 通过，`smoke: ok`，退出码 0。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m2/run.py --output /tmp/h3r2-m2.json`：13 PASS / 7 SKIP / 0 FAIL，退出码 0。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/driver_checks.py`：3 PASS，退出码 0。
- `.venv-dev/bin/python -m unittest discover -s tests -v`：113 tests（4 SKIP），退出码 0。`bash -n scripts/*.sh`、21 个 Python 文件语法与 `git diff --check` 通过。
- 全部服务结束后用 `LC_ALL=C ps -axww -o pid=,command=` 按本 worktree 的服务/插件/fake argv 筛选，残留 0。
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
