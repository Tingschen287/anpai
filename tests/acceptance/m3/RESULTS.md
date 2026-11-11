# M3 默认验收记录：S 第 13、14 条

产品基线：`origin/main@2261243`。分支：`feat/m3-s-thread-limits`。以下为 S 轮最终结果；Q/R 历史记录保留在后面。

`LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --output /tmp/s-m3.json`：20 条，**18 PASS / 0 FAIL / 2 SKIP**，514.673 秒，退出码 0。原始 JSON 原样写入 [DEFAULT-RESULTS.json](DEFAULT-RESULTS.json)。无 App 窗口、真实模型或真实钉钉上游。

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
13 PASS
14 PASS
15 PASS
16 PASS
17 PASS
18 PASS
19 SKIP
20 SKIP
M3: 18 PASS / 0 FAIL / 2 SKIP
```

12 的窗口部分及 19、20 仍留 owner 试用，见 [OWNER-TRIAL.md](OWNER-TRIAL.md)。本单不打开窗口，也不改变这三处边界。

## 13、14 的真实断言

- 13：隔离 `data/limits.json` 启动，分别到达 bot tokens/runs、source wakeups、thread turns/hops、global tokens/runs/wakeups 上限后停；固定用量归属于实际 bot、来源 S、global `*`，global tokens 不重复相加。受权来源插件提供相同群/对话标识，前 8 跳启动，第 9 跳拒绝。HTTP/WS 全局熔断可见。人工 fake 工作继续且自动桶完全不变。原目录重启仍停，owner 调用 `/v1/limits/reset` 后新事件才恢复；无额度配置时不唤醒。
- 14：20 个不同事件争剩余 1，恰好 1 次启动、19 条保存且受限，各 scope/metric 固定用量精确合计；所有事件重投、重启不多扣、不少扣。准入/用量提交前后四个真实崩溃场景核对边界命中、持久计数、唯一用量操作及 3 次重投不变。同一真实来源对话跨午夜保持 thread key/window_start 并累计；轮数到 3 后下一轮拒绝；夏令时回拨两次 01:30 共用同一个日窗口，另一对话仍可续轮。

最终代码逐条连续三遍：

| 编号 | 第 1 遍 | 第 2 遍 | 第 3 遍 | 每遍结果 |
|---|---|---|---|---|
| 13 | 64.053 秒 | 104.294 秒 | 82.776 秒 | 1 PASS / 0 FAIL / 0 SKIP，退出 0 |
| 14 | 53.286 秒 | 41.531 秒 | 33.850 秒 | 1 PASS / 0 FAIL / 0 SKIP，退出 0 |

13 输出为 `/tmp/s-accept-13-fixed-{1,2,3}.json`；14 为 `/tmp/s-accept-14-final-{1,2,3}.json`。完整 M3 与这三遍使用相同产品代码；14 最后增加的并发各桶精确合计断言由这三遍补足。修复后的单独 `route/quota_before_commit` 真崩溃探针连续 10 次全 PASS，日志 `/tmp/s-m3-route-probe-fixed.log`。

## 失败证据及修复

首轮完整 M3 实测 17 PASS / 1 FAIL / 2 SKIP（553.707 秒，退出 1），14 在 `route/quota_before_commit` 已命中后等待恢复草稿超时。原件保留在 `/tmp/s-m3-first-full-failed.json`、`.log`。随后仅该挂点连续探针在第 10 次再次复现：事件已有 triage，却成为 `route=list`、`limited/未配置分诊，已放入列表`，没有 turn、quota receipt 或用量。合成证据保存在 `/tmp/s-m3-quota-failure-confirmed.json`。

根因是测试夹具在 `backend.start()` 恢复 pending 事件之后才绑定分诊配置。现由 `TestMode.prepare()` 在恢复前绑定，控制口及恢复检查周期随后启动；新增回归覆盖控制口未开时 pending triaged 事件恢复到 wake、草稿与用量。第二次旧代码全量由本单 SIGINT 中断（退出 130），只保留 `/tmp/s-m3-second-interrupted.log`，不计结果。修复后重跑才得到上面的最终 18/0/2。施工未全部接线时另一次 13/14 预跑为 1 PASS / 1 FAIL，14 等待崩溃前轮次启动超时；没有将预跑当成通过。

## 其他最终验证

- `ANPAI_LIANG_PATH=<只读固定量仓> bash scripts/checks/smoke.sh`：186 项契约、692 项测试（8 SKIP），`smoke: ok`，退出 0。日志 `/tmp/s-smoke.log`。
- M2：13 PASS / 0 FAIL / 7 SKIP，66.013 秒，退出 0。
- M1 驱动：10 PASS / 0 FAIL。M1 验收：9 PASS / 0 FAIL / 11 SKIP，54.386 秒，退出 0。
- 根目录 unittest：115 项、4 SKIP，通过。临时 App 包：16 项无界面检查全部 PASS，7.930 秒；6 个关键源码与包内逐字相同。日志 `/tmp/s-package-check.log`。
- Swift 仅 build，未运行 `swift test`。未验证真实钉钉上游、真实模型、12 窗口部分及 19、20。

覆盖范围见 [SCOPE.md](SCOPE.md)。

## Q/R 历史记录


> R 第 3 轮完整复验：16 PASS / 2 FAIL / 2 SKIP；15 已通过，13、14 仍为既有 thread 入口缺失。以下 Q 记录是历史结果，R 复验见文末。

产品基线：最新 main `e3a4367`，含 #69（`a649105`）。分支 `test/m3-q-accept-17`。

20 条：15 PASS / 3 FAIL / 2 SKIP。退出码 1，无驱动异常。17 已通过；13、14、15 仍因既有产品缺失入口 FAIL。

只用隔离服务、fake 与合成离线输入。未开 App，未跑 swift test。12 的窗口环节单独 SKIP；19、20 留 owner 试用。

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
| 17 | PASS | 该编号全部自动断言通过 |
| 18 | PASS | 该编号全部自动断言通过 |
| 19 | SKIP | 待 owner 试用: 12 窗口环节、19、20 共用 tests/ui 一轮一次窗口；见 OWNER-TRIAL.md |
| 20 | SKIP | 待 owner 试用: 12 窗口环节、19、20 共用 tests/ui 一轮一次窗口；见 OWNER-TRIAL.md |

## 第 17 条证据

`recovery_cases.py` 保留断线分诊/路由/草稿/熔断、缺口与重复包、正常重启和恢复备份换 epoch 的断言。`stream_cases.py` 新增真实背压和留存复验。所有读取都带超时或观测条件，没有固定 sleep、恒真断言或绕过分支。

- 慢端设 SO_RCVBUF=1024，通过正常 HTTP 事件及受控分诊产生 800000 字节摘要；私有探针只观测并原样传递真实 SlowConsumer。恢复读取时逐帧比对 opcode、FIN、长度、正文，完整帧后收到关闭码 4408。完整消息才推进 seq，未完成分片从最后完整游标重拉。
- 健康 WS 与慢端同一快照起订，一直按 seq 校验 schema；慢端保持不读时，健康端须收到背压后的新事件。慢端分页补拉再接 live，逐字段及 links 对比 HTTP 全量和独立 sqlite3 -readonly 账本。
- 服务启动传公开环境变量 ANPAI_STREAM_MAX_EVENTS=8；正常事件超过上限后，同 epoch 留存只剩连续 8 条。旧非零游标的 HTTP 补拉与 WS 握手均 410，HTTP 错误码 CURSOR_EXPIRED。重取快照后再造真实事件，补拉与 live 续订 seq 连续、不漏不重；裁剪后的普通重启仍同 epoch。
- 真备份由产品 daily_backup 生成；停止服务后恢复备份并更换 epoch。旧 epoch 返回 410/CURSOR_EXPIRED，快照、HTTP 与只读账本及素材引用继续一致。

全量运行中的实际观测：

```json
{
  "slow_consumer": {
    "timeout": {
      "port": 61579,
      "elapsed": 1.0001546539715491,
      "remaining": 8764,
      "started": true
    },
    "frames": 46,
    "payload_bytes": 706160,
    "partial_message_bytes": 704512,
    "last_complete": 25,
    "close": 4408,
    "replayed_through": 52,
    "healthy_through": 47
  },
  "retention": {
    "epoch_unchanged": true,
    "expired_after": 52,
    "retained_from": 60,
    "snapshot_high": 67,
    "replayed_through": 77,
    "retained_count": 8,
    "http_expired": "CURSOR_EXPIRED",
    "ws_expired": 410
  }
}
```

连续三遍定向运行（最终代码；各运行 1 条，均 1 PASS / 0 FAIL / 0 SKIP、退出 0）：

| 遍数 | 结果 | 实测发送阻塞 | 当时未发完字节 | 恢复读到完整帧数 | 关闭码 |
|---|---|---|---|---|---|
| 1 | PASS / 退出 0 | 1.001478 秒 | 560 | 43 | 4408 |
| 2 | PASS / 退出 0 | 1.000558 秒 | 560 | 43 | 4408 |
| 3 | PASS / 退出 0 | 1.001312 秒 | 8764 | 46 | 4408 |

三遍都观测到 started=true 的半帧发送超时，均先完成当前帧再 4408。HTTP/WS 过期、重取快照后增量与正常重启/备份恢复断言每遍都执行。

## 验证

## 验证记录（Q 第 17 条接真入口复验）

- 分支 `test/m3-q-accept-17`，最新 main `e3a4367`；已 `git fetch origin`，HEAD 与 origin/main 一致后施工。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --output /tmp/q17-m3.json`：20 条，15 PASS / 3 FAIL / 2 SKIP，312.096 秒，退出码 1。FAIL 仅 13、14、15 的既有缺失入口，无驱动异常。原始 JSON 原样存入 DEFAULT-RESULTS.json；11 个提交边界回执和 4 个额度提交崩溃证据保留。
- 连续三遍：`LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/run.py --point 17 --output /tmp/q17-repeat-N.json`，N 依次为 1、2、3。耗时依次 13.882 / 15.080 / 14.103 秒；每遍 1 PASS / 0 FAIL / 0 SKIP，退出码均 0。真实半帧、4408、健康订阅、补拉/续订、同 epoch 裁剪、重取快照及两类重启全部执行。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m2/run.py --output /tmp/q17-m2.json`：20 条，13 PASS / 7 SKIP / 0 FAIL，59.256 秒，退出码 0。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m3/driver_checks.py`：3 PASS，退出码 0。
- `.venv-dev/bin/python -m unittest discover -s tests -v`：113 项，4 SKIP，退出码 0。`bash -n scripts/*.sh`、5 个修改代码文件语法与 `git diff --check` 通过。
- 首轮并行 smoke：既有 `test_codex.CodexTests.test_11_lease_fence_and_other_connector` 的子进程清理出现 `os.killpg PermissionError`，最终 `turn still draining`，退出 1。未修改该测试或产品。该测试单独复验 1 PASS、退出 0；未发现遗留的合成 Codex 子进程。
- `ANPAI_LIANG_PATH=<只读固定量仓> bash scripts/checks/smoke.sh` 串行复跑：179 项契约、613 项测试（8 SKIP）、deps、服务探活、swift build 全部通过，`smoke: ok`，退出码 0。Swift 仅 build（98.73 秒），未跑 test 或窗口。
- 最终 `LC_ALL=C ps -axww -o pid=,command=` 按本 worktree 的 Python argv 检查服务、插件、fake、驱动（含首轮异常的合成 Codex），残留 0。
- 未开 App，未运行 swift test 或窗口检查，未设置 ANPAI_WINDOW_TESTS。12 窗口条款及 19、20 留 owner。

逐条输出与统计行（全量原始日志中的状态）：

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
17 PASS
18 PASS
19 SKIP
20 SKIP
M3: 15 PASS / 3 FAIL / 2 SKIP
```

覆盖范围与夹具见 [SCOPE.md](SCOPE.md)，剩余产品缺失及两个已关闭缺陷见 [FINDINGS.md](FINDINGS.md)。历史独立评审及未补覆盖见 [REVIEW-R2.md](REVIEW-R2.md)。结构化原始输出见 [DEFAULT-RESULTS.json](DEFAULT-RESULTS.json)。

## R 第 15 条复验（2026-11-11）

第 3 轮按主会话裁定，只检查启动时本机能读到的托管策略。离线夹具只重定向策略文件路径、替换 Claude 子进程，仍执行生产策略文件读取与解析：没有文件时真实连接器会启动；加入含 hooks 的托管文件后拒绝启动并返回原因；删掉文件后再次启动。验收保留 argv、环境、空目录、伪指令、影子动作和 HTTP/WS 档位断言，以及 ACP、Codex、Grok 真实实例在初次路由、队列和恢复三条路径上的拒绝断言。CLI 为登录仍使用本机账号 HOME；启动后远程下发或刷新的策略不在检查范围内；CLI 的认证缓存与日志是否写盘未实测。

第 3 轮 `LC_ALL=C PYTHONDONTWRITEBYTECODE=1 .venv-dev/bin/python tests/acceptance/m3/run.py --point 15 --output /tmp/r3-policy-15.json`：1 PASS / 0 FAIL / 0 SKIP，32.612 秒，退出码 0。

第 3 轮完整复验 `LC_ALL=C PYTHONDONTWRITEBYTECODE=1 .venv-dev/bin/python tests/acceptance/m3/run.py --output /private/tmp/anpai-r3-final-m3.json`：16 PASS / 2 FAIL / 2 SKIP，退出码 1。逐条结果：

```text
01 PASS   02 PASS   03 PASS   04 PASS   05 PASS
06 PASS   07 PASS   08 PASS   09 PASS   10 PASS
11 PASS   12 PASS   13 FAIL   14 FAIL   15 PASS
16 PASS   17 PASS   18 PASS   19 SKIP   20 SKIP
```

13、14 仍缺同一 thread 续轮和第九跳入口。12 的窗口环节及 19、20 留待 owner 试用。

第 2 轮历史说明：第 15 条的 Claude 离线夹具显式提供已知空托管策略，验证启动参数及影子结果；真实 CLI 因远端策略可能在启动后更新而被拒绝。ACP、Codex、Grok 的真实连接器实例及离线进程夹具在初次路由、队列和恢复三条路径均受入口监视，不能以未注册连接器代替。

第 2 轮 `LC_ALL=C PYTHONDONTWRITEBYTECODE=1 .venv-dev/bin/python tests/acceptance/m3/run.py --output /tmp/r2-m3.json`：16 PASS / 2 FAIL / 2 SKIP，退出码 1；01–12、15–18 PASS，13、14 为原有 thread 入口缺失，19、20 为窗口环节 SKIP。第 15 条为 `test_15_external_is_not_authority`，策略读取、动态变化和事件原因另由 `test_managed_policy.py`、`test_each_external_launch_rechecks_changed_managed_policy`、`test_managed_hooks_are_visible_in_list_without_start`、`test_queued_event_rechecks_managed_policy_before_connector_start`、`test_managed_policy_change_at_spawn_is_reported_on_event`、`test_delayed_spawn_refusal_updates_already_delivered_event` 覆盖。

依据 owner 2026-11-11 定 B：接受工具白名单 + 隔离目录，不再要求 OS 强隔离证明。原判定把四个真实连接器全部拒绝、且测试 fake 不足以证明隔离，故 15 FAIL。新判定在不调用模型的前提下，以离线子进程截获生产 Claude 连接器的 argv、环境和新建空目录；检查只读工具白名单、限制用户自定义配置/钩子/MCP 的参数、没有绕过审批参数、没有额外工作目录、没有发送凭据，且 HTTP/WS 显示 `tool_policy`，不声称 `verified`。CLI 的管理员托管策略仍可能生效；其是否自动改写自身全局登录或配置未验证。伪指令不能修改 trust、配置或已有 Decision；影子草稿 `shadow=true, executed=false`，对外动作计数为 0。无确定白名单的其余连接器仍受限。

`LC_ALL=C PYTHONDONTWRITEBYTECODE=1 .venv-dev/bin/python tests/acceptance/m3/run.py --output /tmp/r-m3.json`：394.491 秒，退出码 1；逐条：

```text
01 PASS   02 PASS   03 PASS   04 PASS   05 PASS
06 PASS   07 PASS   08 PASS   09 PASS   10 PASS
11 PASS   12 PASS   13 FAIL   14 FAIL   15 PASS
16 PASS   17 PASS   18 PASS   19 SKIP   20 SKIP
```

13、14 的同一 thread 续轮、跨日及第九跳入口属另案，本轮未改。19、20 窗口步骤留待 owner。`ANPAI_LIANG_PATH=<固定量仓> bash scripts/checks/smoke.sh`：契约 180 项、其他测试 617 项（8 SKIP），`smoke: ok`，退出码 0。M2：13 PASS / 7 SKIP / 0 FAIL；M1 驱动：10 PASS。没有运行 `swift test`、App 窗口或真实模型。
