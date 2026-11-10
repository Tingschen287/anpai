# M2 验收记录

2026-11-10 N2：基线 `6f0c4c1`（含 #54），分支 `feat/m2-n2-override-race`。
当前 [DEFAULT-RESULTS.json](DEFAULT-RESULTS.json)：**13 PASS / 7 SKIP / 0 FAIL / 0 ERROR**。
04 原拒绝断言全部保留，新增原因、留账和额度验证；09 增加 40 轮真实并发；14 增加另一 Task、另一执行 bot 的真实交回和正文核对。
契约字段、断言前后对照、验证命令与边界见 [N2-RESULTS.md](N2-RESULTS.md)。
未打开 App，未运行 swift test；原有七项 SKIP 不变。

## N 单历史记录（#54）

2026-11-10，基线 `f6be842`，分支 `feat/m2-n-acceptance-close`。
本轮只改授权的 core、core 单测和 M2 验收目录。不改 contracts，不开 App，不跑 swift test。

当轮结果：**12 PASS / 1 FAIL / 7 SKIP / 0 ERROR**；当前结果见本文顶部。
剩余 FAIL 是 04，未通过跳过、放宽状态码或私增 RunInput 字段掩盖。
原有 05、06、13、16、18、19、20 七项 SKIP 保持原样。
11、12 的 fake 自动部分单独计结果；真实连接器仍归 18，窗口交接仍归 20 和 OWNER-TRIAL.md，未宣称真实复验通过。

| 编号 | 判因 | 修改文件 | 验收结果与边界 |
|---|---|---|---|
| 03 | 产品缺口；脚本还错误地读取历次 Run 当成本次选择 | `core/testing/__init__.py`、`core/testing/README.md`、`core/backend/dispatching.py`、`tests/core/testing/test_test_mode.py`、`tests/core/backend/test_dispatching.py`、`tests/acceptance/m2/{test_m2.py,support.py}` | PASS。增加仅测试控制口的策略时钟；支持规则 since/until；单测验证六个日期实际派工，自动验收逐次核对本次选择，不拿昨天的首条 Run 充数 |
| 04 | 产品抹掉了策略拒绝原因；后续覆盖入口与冻结契约不相容 | `core/api/{events.py,service.py}`、`core/backend/dispatching.py`、`tests/core/api/test_service.py`、`tests/core/backend/test_dispatching.py` | FAIL 保留。现在错误含规则 id 和 owner 原话，秘密先遮蔽。下一步 `override_reason` 被 RunInput 拒绝；非法模型、思考程度、frontier 场景仍被此失败挡住，未宣称完成 |
| 09 | 脚本 fixture 用了窗口 bearer，没有 reviewer 身份；hold_run 只布置而没有创建 Run；只查正例与契约不符 | `tests/acceptance/m2/test_m2.py` | PASS。用独立审查 bot 的真实会话；每态真实创建并核对未结 Run；改动类和只查类均拒绝。结清后无验收、pass 后 rework/fail 仍拒绝；最新 pass 可完成；只查类结清后免 Review |
| 11 | 脚本没接上：只建 Task，没有派 Run | `tests/acceptance/m2/{test_m2.py,support.py,README.md}` | PASS（fake）。实际派工并等完成；缺失和 unknown tokens 仍为 null，样例精确为 17/9；核对 executor、model、effort、bot_version |
| 12 | 脚本期望与恢复契约冲突：重启后复用了 unknown Session | `tests/acceptance/m2/{test_m2.py,support.py,README.md}` | PASS（fake）。保留旧 fence 拒绝；补旧 Session 派工 409 且零 Run；两个新 Session 分别派工，输出目录不同且均完成 |
| 14 | 脚本没调 K 的转发入口；补测发现 HTTP 外层事务回滚限速要你定 | `core/backend/messages.py`、`tests/core/backend/test_messages.py`、`tests/acceptance/m2/test_m2.py` | PASS。真实会话转发 hop 1–8，第 9 跳 429 且不投递；同键重试原回执；另测 pair 第 6 次唤醒 429，且只保存一个要你定。429 响应与该审计在同一幂等事务提交 |

## tests/acceptance/m2 中每处断言对照

没有修改其他编号的断言；04 的断言完全未改。新增断言逐项列在下表。

| 位置 | 原断言或前置条件 | 新断言或前置条件 | 依据 |
|---|---|---|---|
| 03 日期 | 调 freeze_clock，不查是否命中 | 保留调用，新增 `policy_at == 指定 UTC 日期` | 测试点 03 要求固定时钟；私有测试入口，不改变公开契约 |
| 03 候选 | 历次 Run 合集上断言 C 不出现、首项 B；缺文件首项 A | 三项断言不变，输入改为本次新 Run；新增每条 Run 最终 `done` | 测试点 03 要求比较迁移后实际派工；`contracts/README.md:184` 历史按序保留 |
| 04 | 拒绝含 id/原话、覆盖后成功等 | 完全不改；覆盖入口缺失继续 FAIL | 测试点 04；`contracts/openapi.json:69` RunInput 无 override_reason 且 additionalProperties=false |
| 09 身份和未结状态 | 无 reviewer 身份；hold_run 后直接请求 Review；Review/完成期望 409 或 422 | 期望仍为 409 或 422；先创建独立 reviewer 身份和真实 Run；新增 `GET Run.status == 每个指定状态` | `contracts/README.md:37`、`:173`、`:182`、`:184`；`contracts/store.sql:16` |
| 09 Task 状态 | 新 Task 直接尝试 done，可能先撞状态迁移限制 | 各 fixture 先 PATCH running，期望 200；再测完成门禁 | `contracts/store.sql:22` 只允许 new→running/dropped |
| 09 最近 Review | 只有无验收时拒绝完成 | 原拒绝不变；新增 pass→rework 和 pass→fail 后仍拒绝；最新 pass 后完成 200 | `contracts/README.md:82`、`:184`；`contracts/store.sql:25` |
| 09 只查 | 无 Run 的新 Task done 期望 409/422 | 拆为两端：每个未结状态 done 仍期望 409/422；实际 Run 结清且 Task running 后 done 期望 200 | 测试点 09“只查类活可免验收，但也不能带未结 Run 完成”；`contracts/README.md:82`、`:184`；`contracts/store.sql:22`、`:25` |
| 11 缺 usage | Task 创建后 rows 非空、tokens 两列全 null | 两断言完全不变；前置加真实派工；新增最终 done、executor/model/effort 精确匹配 | 测试点 11；`contracts/openapi.json:70` Run 的 nullable token 列 |
| 11 usage 样例 | 无 | 新增 unknown 为 `(null,null)`、sample 为 `(17,9)`、状态 done、executor/bot_version 一致 | 测试点 11；J 的 usage_sample 入口 |
| 11 真实复验 | 自动断言之后调用 real_pending，原来未到达 | 自动断言全部保留；真实入口统一由已有 18 记 SKIP，11 只记录 fake 自动结果 | 禁止新增跳过；真实未验仍明确保留在 18，不计真实通过 |
| 12 恢复后派工 | 在重启前的 left/right Session 上 POST Run 期望 201 | 旧 left 明确期望 409，新增零 Run；新建 left/right 后 POST Run 仍期望 201；out_dir 不等不变；新增两个 Run 最终 done | `contracts/README.md:81` 明确旧 unknown 记录不复用；`core/store/sqlite.py:554` 拒绝 unknown Session 创建 Run |
| 12 真实与窗口 | 末尾 real_pending/window_pending，原来未到达 | 自动断言保留；未验范围由已有 18/20 和 OWNER-TRIAL.md 记录，12 只记 fake 自动结果 | 禁止新增跳过；未打开窗口，未把真实/窗口步骤算通过 |
| 14 hop 存在 | `if not any(hop>=1): fail(...)` | 等价为 `assertTrue(any(hop>=1))`，先调用实际 forward；原 `all(hop<=8)`、串台断言不变 | `contracts/README.md:58`、`:159` |
| 14 转发与上限 | 无实际 forward 请求 | 新增各跳 201、同键重放响应相等、hop 精确递增、trust 不提高、from 来自会话；第 9 跳 429/RATE_LIMITED，消息数不变 | `contracts/README.md:53`、`:58`、`:73`、`:76`、`:77`、`:159` |
| 14 限速 | 无独立 pair 限速断言 | 新增 pair 用满五次后 429/RATE_LIMITED、消息数不变、要你定只有一条 | 测试点 14；`core/channel/README.md`“防无限互相叫醒” |
| support.wait_run | 无 | 新增轮询 helper，等 Run 退出 queued/running；调用点另断言 done，未将 unknown 当成功 | `contracts/README.md:182`；无异常吞错、无新增跳过 |

## 验证

命令（在仓库根目录；ANPAI_LIANG_PATH 按派工说明指向固定的只读量仓）：

```sh
LC_ALL=C .venv-dev/bin/python tests/acceptance/m2/run.py --output tests/acceptance/m2/DEFAULT-RESULTS.json
ANPAI_LIANG_PATH="$ANPAI_LIANG_PATH" bash scripts/checks/smoke.sh
LC_ALL=C .venv-dev/bin/python tests/acceptance/m1/driver_checks.py
.venv-dev/bin/python -m unittest discover -s tests -v
bash -n scripts/*.sh
```

- M2：`Ran 20 tests in 48.802s`；`FAILED (failures=1, skipped=7)`，退出码 1；JSON 统计 `PASS=12, SKIP=7, FAIL=1, ERROR=0`。
- 最终 smoke：契约 167 项通过；单测各组合计 452 项（原有 8 项跳过）；依赖、HTTP 200、swift build 通过，最后 `smoke: ok`，退出码 0。
- M1 driver：10 项通过，退出码 0。
- 提交前旧测试 discover：104 项（原有 4 项跳过），退出码 0；`bash -n scripts/*.sh` 和 `git diff --check` 通过。
- 最初 smoke 曾在未改动的身份桥拒绝测试遇到 BrokenPipe；随后完整复跑及最终代码完整 smoke 均通过，未改动该测试或吞掉异常。
- 最后用 LC_ALL=C 的进程清单检查本 worktree fake、M1/M2 临时目录服务，残留为 0。没有启动 App，没有运行 swift test。

## 未解决

04 的 owner 覆盖原因和思考程度调整原因没有公开契约字段。不能在不改契约的范围内让原覆盖成功断言成立；未私增 header、query 或 JSON 字段绕过契约。
需要 owner 批准覆盖/调整原因入口的契约，再接入并验证留账、demote、prefer、额度未知/用尽等完整链路。
03 的固定旧配置、冷却、能力档与 rotate 全量旧引擎对照仍由现有 `tests/core/dispatch/test_dispatch.py::test_real_routing_legacy_parity_six_dates` 的 90 个旧输出样例覆盖；本轮 HTTP 验收补的是已知失败入口与逐次真实派工，未声称旧全部配置都经 HTTP 实跑。
