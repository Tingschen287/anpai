# M2 N2：04、09、14

2026-11-10；基线 `6f0c4c1`（main 含 #54）；分支 `feat/m2-n2-override-race`。
判据为 owner 确认的 `test-points-v1.md`；按 `n-assertion-review-kimi.md` 补 P1/09 和 P2/14。
03 HTTP 逐案对照、11 更全对账、14 实际投递次数不在本单范围。

所有契约改动只加可选内容，原 required 列表和旧正例不变。四份嵌入契约同步 OpenAPI。

| 契约位置 | 新增可选字段 | 作用 |
|---|---|---|
| RunInput | `override_reason` | 沿用 dispatch 名称；覆盖 demote/disable 的原因；空串、全空白及非字符串拒绝 |
| RunInput | `effort_reason` | 沿用 dispatch 名称；调整思考程度的原因；空串、全空白及非字符串拒绝 |
| Executor | `reasoning` | 接入既有引擎的 default/min/max 范围；档位为低/中/高/更高/最高，连接器 effort 对应 low/medium/high/xhigh/max |
| Run | `dispatch_context` | principal、bot_id、遮蔽后的两种原因、全部命中规则 id/action/executor/owner_quote；来自既有 run.created 事件，单笔与历史查询可读 |

覆盖权限沿用现有 dispatch 的“调用方附原因并留痕”；**权限范围待 owner 确认**，已写入 contracts/README.md。原因只解除 demote/disable；不进入执行提示，不保留凭据原文。生产没有可信 frontier 额度来源时停下请 owner；E1 的可用额度仅是隔离测试夹具，不代表真实额度已经接通。

| 验收位置 | 修改前 | 修改后 |
|---|---|---|
| 04 原有拒绝与放行 | 缺原因拒绝且含 id/owner 原话；零 Run；有原因才能成功；非法模型/档位拒绝；frontier unknown 不开 max | 原断言和字段名全部保留，均实际执行到；未放宽任何已有期望 |
| 04 覆盖留账 | 无覆盖成功后的查询断言 | 新增 Run done、原因、发起 principal/bot、规则 id/owner 原话精确核对；空白原因拒绝 |
| 04 其余门禁 | 非法请求仍可能先撞 owner 规则 | 新增带合法覆盖原因后的非法模型、档位及无调整原因拒绝；缺/空/空白 effort_reason 拒绝；frontier unknown/exhausted 均含 owner 提示且不新建 Run；合法调整的实际 effort 与遮蔽后原因留账 |
| 09 并发 | 全部串行 | 保留所有原断言；40 轮 Barrier(2)+两条真实 HTTP 请求；改动类先有独立 pass、只查类交替覆盖；每轮只能一方成功；SQLite 只读查 done+queued/running/unknown 为零，run.created 晚于 done 事件为零 |
| 14 串台材料 | 没有另一 Task 交回；SELECT 只有 hop/kind/to | 新建本 Task 和另一 Task，分别由两个执行 bot 真实执行；另一 Task 注入唯一“别的活”标记并交回；关联既有 turn 链接读取完整消息和正文 |
| 14 串台断言 | 检查未选出的正文，恒不命中 | 原 hop>=1、hop<=8、原串台断言保留；查询补 thread/body_ref/body，原断言真正读取正文；新增两份交回各一条、thread/to/from 正确、另一 Task 正文含标记、本 Task 不含标记、本 Task 不得关联该标记 |

09 的原有 Store 事务与终态约束通过并发验证，没有发现需要重写的竞态。产品增加同事务内的终态早拒绝，避免在建 Run 前触碰新会话。core 单测另有 40 轮屏障并发和两种固定先后顺序。

core 单测还验证多规则全部留账、幂等重放、重启查询、prefer 不阻止显式选择、两种原因遮蔽、非法模型/范围、租约、unknown、自验、额度名额上限，以及 reasoning Run 额度失败后即使 bot 配置变更仍不自动换人。旧 bot 版本读取原配置回执并校验模型/档位，防止覆盖原因借旧版本跳过校验；02 验收保持通过。

验证（所有命令退出码 0）：

- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m2/run.py --output /tmp/n2-m2.json`：20 项；`OK (skipped=7)`；`PASS=13, SKIP=7, FAIL=0, ERROR=0`。结果同步 DEFAULT-RESULTS.json。
- `ANPAI_LIANG_PATH="$ANPAI_LIANG_PATH" bash scripts/checks/smoke.sh`：契约 168 项；单测 460 项（原有 8 SKIP）；依赖、HTTP 探活、无窗口 swift build；`smoke: ok`。
- `LC_ALL=C .venv-dev/bin/python tests/acceptance/m1/driver_checks.py`：10 项通过。
- `LC_ALL=C .venv-dev/bin/python -m unittest discover -s tests -v`：104 项（原有 4 SKIP）通过；`bash -n scripts/*.sh`、`git diff --check` 通过。
- 最后以 `LC_ALL=C ps` 核对本 worktree 测试服务与 fake 连接器残留为 0。没有打开 App，没有运行 swift test。

七项 SKIP 仍为 05、06、13、16、18、19、20；真实连接器和窗口步骤未冒充通过。
