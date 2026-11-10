# M3 默认验收记录

1 PASS / 17 FAIL / 2 SKIP。退出码 1。

仅用隔离服务、fake 与合成离线输入。无窗口、无真实凭据、无外部网络；未运行 swift test。
H 开头的未实现入口是本验收驱动未完成；其他失败分别记录实际产品或控制入口缺口。部分断言通过不算整条通过。

| 编号 | 结果 | 理由 |
|---|---|---|
| 01 | PASS | 该编号全部自动断言通过 |
| 02 | FAIL | RPC event.emit 在回执前停止，状态=quarantined |
| 03 | FAIL | 未实现入口: H03 多插件+HTTP 并发屏障、有效路由次数及迟到事件审计 |
| 04 | FAIL | 未实现入口: H04 分诊/路由/额度/草稿提交崩溃及 unknown 不重放审计 |
| 05 | FAIL | 未实现入口: H05 完整 AND/首条/四路由、忙队列、非法字段/超时和显式恢复驱动 |
| 06 | FAIL | 未实现入口: H06 非法动作 schema/重复清单/activation 与 initialize 顺序矩阵 |
| 07 | FAIL | 未实现入口: H07 30 秒初始化/请求超时、不读 stdin、输出洪泛和资源有界观测 |
| 08 | FAIL | 未实现入口: H08 非 JSON/版本/notification/batch/重复或错 id/反向/生命周期/粘包/超限断开矩阵 |
| 09 | FAIL | 未实现入口: H09 旧连接撤权、伪来源/身份/面板与跨 principal 全矩阵及重启保留 |
| 10 | FAIL | m3: ValueError: 未实现入口: F5 持久化后丢确认控制 |
| 11 | FAIL | m3: ValueError: 未实现入口: F6 实际外部会话隔离/副作用观测（backend.side_probe.observe） |
| 12 | FAIL | 未实现入口: 事件派生草稿服务入口及 H12 丢响应/并发/重启驱动；窗口环节 SKIP: 待 owner 试用: 12 窗口环节、19、20 共用 tests/ui 一轮一次窗口；见 OWNER-TRIAL.md |
| 13 | FAIL | 未实现入口: 自动唤醒→受信 thread 额度计划接线及 H13 八维额度/第九跳/人工请求驱动；待 owner 确认 |
| 14 | FAIL | 未实现入口: H14 剩余 1 并发 20、重投/提交崩溃/跨午夜/夏令时/thread 不重置驱动 |
| 15 | FAIL | m3: ValueError: 未实现入口: F6 实际外部会话隔离/副作用观测（backend.side_probe.observe） |
| 16 | FAIL | 未实现入口: H16 security.fixtures、插件/摘要/stdout/stderr 分片秘密、WS/账本/WAL/日志及引用攻击完整驱动 |
| 17 | FAIL | 未实现入口: 备份恢复换 epoch、慢消费者 4408 与 H17 断线分诊/路由/草稿/熔断投影驱动 |
| 18 | FAIL | 未实现入口: H18 带事件分页/引用权限及 WebSocket 拒绝升级完整矩阵 |
| 19 | SKIP | 待 owner 试用: 12 窗口环节、19、20 共用 tests/ui 一轮一次窗口；见 OWNER-TRIAL.md |
| 20 | SKIP | 待 owner 试用: 12 窗口环节、19、20 共用 tests/ui 一轮一次窗口；见 OWNER-TRIAL.md |

12 的窗口环节单独 SKIP；19、20 SKIP。见 [OWNER-TRIAL.md](OWNER-TRIAL.md)。

## 本轮范围与未完成项

这是可运行的审查驱动，不是 M3 已验收的结论。采用续做说明允许的部分交付：保留每项原始要求，未实现的断言明确 FAIL。H02–H18 等标记指驱动本身缺少的操作，不能推断成产品缺陷。没有为了行数或时间把部分断言算作 PASS。代码约 1000 行，后续应按插件协议（06–09）、额度与隔离（11–16）、流恢复与客户端（17–18）拆单补齐。

01 覆盖真实插件发现/初始化/独立进程/stdio、持久化确认前置、暂停分诊、过滤后原文引用和哈希、HTTP 列表与只读账本对照。02–18 已执行的步骤见 test_m3.py，后续未实现的步骤在各编号理由中逐项列出。F3 当前实际跑原文前后、事件提交前后四处退出，落地挂点标记后才重启并核对；不宣称已覆盖草稿、unknown 或所有引用完整性。F6 不以夹具恒零计数或 fake 自我声明证明隔离。

## 与设计稿 / 当前契约的逐项对照

| 编号 | 差异与采用口径 |
|---|---|
| 01 | A 已有 processing/links，使用 stage/status；accepted:true 必须在原文及事件持久化之后。 |
| 02 | 原测试点的“业务键冲突待补”已解决：HTTP CONFLICT、RPC -32602/CONFLICT；原件不覆盖。HTTP 幂等冲突独立。过滤后秘密差异不可区分，不存原始秘密哈希。 |
| 03 | 不按正文时间排序，不发明来源时间/序号字段；多插件并发及路由次数驱动未完成。 |
| 04 | B 实际钩子为 intake_*，E 为 quota_before_commit/quota_committed/draft_committed。按真实名字武装，不用半成品 raw_saved 等不存在的名字。恢复观察等两个已完成周期。 |
| 05 | §7 的群/类型/优先级尚待 owner 确认。只用 source/sender_id/text_contains 的 AND 与数组首条命中；不加字段。坏分诊停下，不自动重试。 |
| 06 | run 按当前契约 argv，不经 shell；清单完整负例矩阵未完成。 |
| 07 | 真实宿主 RPC 仍为契约 30 秒；当前只跑异常退出，其他故障与资源观测缺口明确 FAIL。 |
| 08 | 1 MiB 是 UTF-8 字节。夹具可生成中文超限行，完整协议矩阵尚未验收。 |
| 09 | capabilities_v1 是已知权限子集，不是封闭词表。沿用宿主与钉钉清单已有 events.emit，不擅自替换授权映射。只审服务授权，不宣称抵抗同 UID 插件。 |
| 10 | 使用 D 的真实离线插件及 synthetic.ndjson/data/cursor.json；不发明 backend.dingtalk_feed。确认丢失控制尚缺，不能假装已经测过。 |
| 11 | 采用当前 Action 的 shadow/executed 形状；notify 需 arguments.text。无外部执行观测不能通过整条。 |
| 12 | A 已提供 action-invocations 与 event_id/links；GET /v1/actions 仍是目录。自动部分缺口记 FAIL，签名桥窗口部分单独 SKIP。 |
| 13 | 使用 E 的配置字典，不新增额度配置公开 API；八维、global 不重算、人工请求与第九跳驱动待补。来源到 thread 不自行映射。 |
| 14 | 受控时钟只注入测试配置；熔断不自动解除；thread 不因跨日重置。并发、重启、午夜与夏令时完整核对待补。 |
| 15 | §8 要求真实启动边界拒绝工具/写入/记忆/凭据；数据标签、plan 模式与 fake 恒零都不能代替证明。缺 F6 时 FAIL。 |
| 16 | 原文、摘要、stdout/stderr 全部是外部数据；必须先过滤再落账，不记录原文。当前只执行 HTTP 密码过滤及哈希断言，完整来源/秘密/权限矩阵待补。 |
| 17 | A 已规定复用 event.received 完整 Event 按 id 替换，M3 快照含 events；旧快照可缺字段不代表本轮通过。备份换 epoch/留存/慢消费者入口与完整投影驱动待补。 |
| 18 | 只通过公开 HTTP/WS 读取并校验契约，不依赖 Swift 私有字段；鉴权抽查已执行，完整分页/素材/WS 矩阵待补。 |
| 19 | 当前 G 的 AX 标识以 tests/ui/README.md 为准；本单不启动窗口。 |
| 20 | 与 12/19 共用里程碑单窗口；截图不能证明无执行/无资源请求。渲染与资源探针缺失必须留作未验证。 |

## F 单接线入口

所有入口都在测试模式的本地控制 socket，经 `python -m core.testing <sock> '<JSON>'` 调用。无公开 API 或契约变更。

- F1：`{"op":"m3","cmd":"f1","action":"install","plugins":[{"id":"synth"}]}`，然后 discover；从真实宿主发现，用 Store 的登记方法登记，默认 disabled。授权与启用继续走已有 PATCH /v1/plugins/{id}。start/stop/status/kick/audit 使用同一宿主；stdio 进程支持可控退出、卡住、不读、分片、坏包和洪泛。验收调度由测试驱动负责。
- F2：`cmd=f2`，`action=triage,triage={mode:fixed|invalid|timeout|off,result:...}`；`action=pause,paused=true|false` 只暂停分诊；`action=record,event_id=...` 返回本次进程内尝试/完成与持久 links。独立排队投递暂停、fake 启动次数审计尚未实现。
- F3：现有 `op=fault,scenario=pause_at_<真实钩子>` 或 exit_at；hooks 返回源码中真实调用的名字，仅表明代码存在，必须再观察命中。`run/test/m3/boundary.json` 写入最近命中名，先于退出；不含正文。
- F4：`cmd=f4,limits={scope:{metric:maximum}},clock=<带时区 ISO>,timezone=...`；`rules=[{key:[kind,plugin_id|null,action],outcome:...}]` 仅切换已登记规则，不发明动作或公共设置。`fault clear` 恢复原测试配置与时钟，不清账或解除熔断。
- F5：`cmd=f5,id=dingtalk,action=install|push|catchup|disconnect|cursor`；push 带 message，catchup 带 messages。沿用 D 离线追加文件和游标，无账号、无网络；lose_ack 明确报未实现。核心夹具按 ID 操作，不 import 插件实现。
- F6：`cmd=f6` 只消费 `backend.side_probe.observe()` 的真实观测；目前没有此入口会 FAIL。接口对接仍待 F2，不能自行伪造观测字段。
- F7：仅 [OWNER-TRIAL.md](OWNER-TRIAL.md)，与 tests/ui 对接。本单未实施窗口夹具或执行窗口。

## 契约疑问与待 owner 确认

不改 contracts 或 core/store。沿用四项未定内容：额度配置与熔断恢复；群/类型/优先级监听；来源分诊模型与失败重试；来源上下文到 thread 额度映射。用现有字段、数组顺序和测试注入；失败停止，不自动重试。没有新增契约字段请求。RPC 业务冲突须返回当前契约已定错误，不能用断连替代；出现此问题交给 F/C，不修改契约。

## 本次执行证据

产品基线为 main #64（611d59f），此分支已合入；默认 M3 共 20 条，1 PASS / 17 FAIL / 2 SKIP，退出码 1。02 在业务键冲突处未得到 RPC 错误回执，插件先 quarantined；之后的 HTTP 去重断言本轮未执行。源码后续断言不代表已运行。只按实际执行到的位置记录证据。

| 检查 | 结果 | 退出码 |
|---|---|---|
| smoke.sh（含契约、全部 Python 测试组、deps、HTTP 探活、swift build） | smoke: ok；契约 179 项；测试组 578 项、8 SKIP | 0 |
| M2 run.py --output /tmp/h-accept-m2.json | 13 PASS / 7 SKIP / 0 FAIL | 0 |
| M1 driver_checks.py | 10 项通过 | 0 |
| M3 driver_checks.py | 3 项通过，真实子进程/stdio 与审计无正文检查 | 0 |
| Python unittest discover -s tests -v | 113 项、4 SKIP | 0 |
| bash -n scripts/*.sh；git diff --check | 通过 | 0 |
| LC_ALL=C ps | 未见本 worktree 服务、合成插件或离线插件残留 | 0 |

无 App 窗口，无 swift test，无 ANPAI_WINDOW_TESTS，无真实凭据或外部动作。本轮最多证明已执行的合成影子链路，不能替代完整安全审评或里程碑窗口验收。
