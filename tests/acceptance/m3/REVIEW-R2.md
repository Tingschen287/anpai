## 独立评审逐条处理（H3 第 2 轮）

以下为 H3 第 2 轮历史记录，行号及结果对应当时基线。17 已由 #69 修复并在 Q 第 17 条接真入口复验通过，当前以 RESULTS.md 为准。PASS 只指该编号的自动部分；12 的窗口部分、19、20 仍留 owner。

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
- 13、14 同 thread 续轮/第九跳；15 可执行隔离后端；17 当时缺同 epoch 留存裁剪入口；Q 复验已通过并关闭。13/14/15 保持 FAIL，没有转成 SKIP。
