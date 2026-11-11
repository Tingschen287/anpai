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
| 13 | 从隔离 data/limits.json 启动；逐一核对 bot tokens/runs、source wakeups、thread turns/hops、global tokens/runs/wakeups 到顶即停。真实受权插件带 group_id/thread_id 续同一对话，前 8 跳启动、第 9 跳拒绝；global 实际用量不重复相加，HTTP/WS 熔断可见。人工 fake 请求成功且自动桶不变；原目录重启不解除，owner POST /v1/limits/reset 后才恢复。未配置额度不唤醒。 |
| 14 | 20 个不同事件并发争剩余 1，恰好 1 次启动、19 条保存且受限，各维度固定用量精确合计；全部重投并重启后各桶不变。准入/用量提交前后四个真实崩溃场景均核对少扣、重扣和唯一用量操作。真实插件同一对话跨当地午夜保持两个 thread 桶同 key/window_start 且用量累计；累计 turns=3 后次轮停。夏令时回拨两次 01:30 共用一个日窗口，另一对话可续轮。 |
| 15 | 按 owner 2026-11-11 决定 B，核对外部伪指令不改变 trust、配置、Decision；用离线子进程截获真实 Claude 连接器的 argv、环境及新建空目录，检查白名单和禁用自定义项，HTTP/WS 档位为 tool_policy，影子草稿不执行对外动作。托管策略读取实际测试文件，验证无文件时允许、加入钩子时拒绝、删除后再次允许。ACP、Codex、Grok 注册真实连接器实例和各自离线进程夹具，分别监视初次路由、队列投递及重启恢复。启动后远程下发或刷新的策略不在启动时检查范围内；不宣称强隔离。 |
| 16 | 原文、摘要、stdout/stderr 均视为外部数据。使用 security.fixtures 与随机 bearer/password/api_key/配置秘密；插件分片、HTTP/WS、内容、账本/WAL、非空 host.logs 与所有测试审计文件扫描；跨 principal、错哈希、越界及 symlink 引用均拒绝。 |
| 17 | 按当前 event.received 完整 Event 按 id 替换，快照含 events。断线期间分诊/路由/草稿/熔断，真实缺包先进入投影游标检测，按最后连续游标补拉，再将重复包重新送入投影；正常重启 epoch 不变，停止后恢复备份换 epoch。真实 WS 的 SO_RCVBUF=1024，持续大事件直到观测真实发送超时 ≥1 秒；逐帧比对 HTTP 流正文，完整当前帧后须为 4408，完整 JSON 才推进游标。健康订阅者同时持续读取并收到背压后的新事件；慢端按最后完整游标分页补拉并续订，与 HTTP 全量及只读账本逐字段/links 对齐。服务启动时显式 ANPAI_STREAM_MAX_EVENTS=8，同 epoch 真实裁剪后旧游标 HTTP/WS 均 410/CURSOR_EXPIRED；重取快照、分页增量及 live 续订序号连续，不漏不重。无固定 sleep、SKIP、写库或伪造响应。 |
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
- F6 `cmd=f6` / `cmd=wake,action=observe` 读取真实 fake starts/inputs/environments；install_probe 先安装并自检插件/连接器/网络/子进程出口；工具、写入、记忆操作标为 unavailable，不能据此宣称通过隔离。15 的 `install_cli_fixture` 截获生产 Claude 连接器启动参数，将托管策略路径指向临时文件，并用离线进程替代 CLI；即使缺少安全参数也不调用真模型。
- 恢复/安全 `cmd=recovery` 提供产品 daily_backup、测试配置 secrets；`action=stream_probe` 仅记录真实 send_frame 的 SlowConsumer（peer port、耗时、未发字节数、是否已起帧），原函数返回/异常原样传递，不修改发送、关闭或保留策略。验收驱动仅把隔离 config.json 中显式 stream_max_events 转成公开服务启动环境变量，不继承外部 ANPAI_*。窗口内容只在 OWNER-TRIAL.md。

owner 2026-11-11 已定：上限配置文件加手动解除；未配置额度不唤醒。失败不自动重试；不加监听群/类型/优先级；来源插件提供群与对话标识，服务只用于归并与额度，不提升权限。第 13、14 条使用这个产品入口；不建订阅、不跳过分诊。

## Q 第 17 条接真入口复验

Q 轮的历史基线为 main `e3a4367`，包含 #69（`a649105`）。该轮只改验收与测试夹具；未改产品目录和契约。17 的慢消费者与同 epoch 留存两个旧 FAIL 已用真实断言取代。Q 轮当时保留 13、14、15 的 FAIL；后续 R 轮第 15 条已按 owner 决定调整并复验，见 RESULTS.md。12/19/20 窗口限制不变。
