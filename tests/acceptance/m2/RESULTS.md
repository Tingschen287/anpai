# M2 无界面验收记录

2026-11-10，基线 `49b75be`（PR #29），分支 `feat/m2-t-acceptance`。只改 `tests/acceptance/m2/`。没有打开 App，没有跑 `tests/package/check-app.sh`。真 ACP / Codex / Grok 都没开。

默认全套：20 编号，**0 PASS / 16 FAIL / 4 SKIP / 0 ERROR**，退出码 1。FAIL 都是未实现入口，不是脚本中断。16 的 SKIP 表示自动部分已经通过，剩下窗口步骤；18、19、20 在启动服务前跳过。

原始报告：[DEFAULT-RESULTS.json](DEFAULT-RESULTS.json)。

| 编号 | 结果 | 停在哪 |
|---|---|---|
| 01 | FAIL | fake 主管已启动。`anpai task` 退出码 2：`invalid choice: 'task' (choose from ask, wait, status)`。没有 Task / Run / 交回 |
| 02 | FAIL | bot 改版本、旧 If-Match 冲突、两个会话各绑自己的版本之后，`POST /v1/tasks` 501 |
| 03 | FAIL | 规则已写入夹具 `workspace/m2/owner-rules.json`。`freeze_clock` E1 不认识，日期对比没跑 |
| 04 | FAIL | `POST /v1/tasks` 501。强派、覆盖原因、非法模型、`frontier_quota_unknown` 没跑到 |
| 05 | FAIL | `quota_exhausted` E1 不认识 |
| 06 | FAIL | SIGKILL 后会话 unknown，两个恢复周期没有新启动。随后缺 `still_writing`、`missing_final_receipt`、`hard_timeout`、`side_effect_unbounded`，以及 `POST /v1/tasks` 501 |
| 07 | FAIL | 消息同键重放、换正文冲突、丢响应重试、重启重试、并发 If-Match 只成功一个。Task / Run / Review 创建都是 501 |
| 08 | FAIL | `POST /v1/tasks` 501。自验和伪填审查者没跑到 |
| 09 | FAIL | `POST /v1/tasks` 501。`hold_run` 没跑到 |
| 10 | FAIL | `POST /v1/tasks` 501。新 Run、证据、旧 Review 没跑到 |
| 11 | FAIL | `usage_sample` E1 不认识 |
| 12 | FAIL | 跨 bot fence 被拒，并发租约只有一个成功，仍在写时不能接管，重启后旧 fence 失效。并行工作目录停在 `POST /v1/tasks` 501。窗口和真连接器没跑 |
| 13 | FAIL | 迟到正文留在旧 turn，旧轮 `interrupted`，下一轮成功且不含迟到正文；取消超时为 `unknown`。后继 Run 停在 `POST /v1/tasks` 501 |
| 14 | FAIL | 五种 kind、客户端自填 from/trust/hop 被拒、同键重放和换正文冲突已过。账上 hop 都没有 ≥ 1，转发和第 9 跳无从核对 |
| 15 | FAIL | `pause_at_message_saved` 后杀服务，原目录拉起，两个恢复周期没有新启动，完整性检查和外键检查通过。缺 `pause_at_run_finished`、`pause_at_review_saved` |
| 16 | SKIP | 自动部分通过：`password=m2-sample-secret` 已遮蔽，正文仍有「已批准」，reviews 为 0，已答复的 decisions 为 0，foreign 403，symlink 409，分片秘密没有出现在 HTTP、事件页和本夹具日志。窗口见 OWNER-TRIAL，本轮跳过所以整条记 SKIP |
| 17 | FAIL | HTTP/WS 缺认证、错误 Host/Origin 已拒绝。任务补拉停在 `POST /v1/tasks` 501，旧 epoch 没跑到 |
| 18 | SKIP | `ANPAI_M2_REAL_ACP` / `ANPAI_M2_REAL_CODEX` / `ANPAI_M2_REAL_GROK` 都不是 1。没有把连接器列表当成通过 |
| 19 | SKIP | owner 试用。后台不开 App |
| 20 | SKIP | owner 试用。后台不开 App |

验证命令（仓库根目录）：

```sh
PYTHONDONTWRITEBYTECODE=1 "$HOME/.local/bin/python3.12" tests/acceptance/m2/run.py --output tests/acceptance/m2/DEFAULT-RESULTS.json
```

20 项，49.134 秒，退出码 1。

契约疑问（本轮没改契约）：

- CLI 只有 `ask` / `wait` / `status`，没有 `task` / `run`。
- `POST /v1/tasks`、`POST /v1/runs`、`POST /v1/reviews` 返回 501。
- `BotInput` 没有 prefer / demote / disable。验收把规则放在夹具 `workspace/m2/owner-rules.json`。产品若用别的入口，改验收去调那个入口。
- `RunInput` 没有覆盖原因。本轮 04 在建 Task 处停下，还没测到这个字段。
- E1 不认识：`freeze_clock`、`quota_exhausted`、`still_writing`、`missing_final_receipt`、`hard_timeout`、`side_effect_unbounded`、`usage_sample`、`pause_at_run_finished`、`pause_at_review_saved`。`frontier_quota_unknown` 和 `hold_run` 本轮没跑到，脚本里有。
- 会话消息的 hop 固定为 0，没有转发。
