# MS 验收基线

- 产品基线：`1dbe05656d5bf68f1711a7947d61579ff7178fd5`（包含 #102、#104）。
- 实测冻结提交：`057f7526345426da5a49e3463e77d973f0409395`，即上述产品基线加本分支测试夹具；本报告随后单独提交。
- 测试点文档的静态基线是 `a6d4e96d84c4eedf6e480fffb9c00557065b0287`，不是本次产品基线。
- 独立验收退出码：`1`；20 项中 6 项通过、14 项失败。每项使用独立临时账本和假 CLI，四家命令均在启动前确认解析到假夹具。
- 原预期只有 04、05、16 通过；01、02、03 现已通过，其他实测结果与原预期一致。

| 编号 | 原预期 | 实测 | 首个失败或通过证据 |
| --- | --- | --- | --- |
| 01 | FAIL | PASS | #104 已禁止主管等待；原轮退出，拒绝在 3 秒内返回。 |
| 02 | FAIL | PASS | #102 已接入签答回送；单决定虚拟时钟推进超过 300 秒后，三次并发重试只启动一轮。 |
| 03 | FAIL | PASS | #102 已接入待收恢复；启动前及启动后两种崩溃均经过真实挂点、重启和签名确认。 |
| 04 | PASS | PASS | 两段输出、旧 fence 零信号、有效停止一次。 |
| 05 | PASS | PASS | 两轮中文流输出和历史均通过。 |
| 06 | FAIL | FAIL | 按角色派工入口返回 404。 |
| 07 | FAIL | FAIL | 分工规则保存入口返回 404。 |
| 08 | FAIL | FAIL | 按角色派工返回 404；尚未执行到交回断言。 |
| 09 | FAIL | FAIL | 按角色派工返回 404；尚未执行到待收排序和后台结局断言。 |
| 10 | FAIL | FAIL | 产品没有可观测的主管工具限权闸门，`ms.tools` 如实拒绝；尚未执行到卡住报告断言。 |
| 11 | FAIL | FAIL | 首事件授权指派入口返回 404。 |
| 12 | FAIL | FAIL | 首事件授权指派入口返回 404；尚未执行到忙时排队断言。 |
| 13 | FAIL | FAIL | 首事件授权指派入口返回 404；尚未执行到解绑断言。 |
| 14 | FAIL | FAIL | 首事件授权指派入口返回 404，没有可测的活动绑定。 |
| 15 | FAIL | FAIL | 首事件授权指派入口返回 404；尚未执行到直通闸门断言。 |
| 16 | PASS | PASS | 旧 M2 07/14、真实启动与单次副作用、分项伪填及外部信任转发均通过。 |
| 17 | FAIL | FAIL | 按角色派工返回 404；尚未执行到新增的主管派工看板场景。 |
| 18 | FAIL | FAIL | 按角色派工返回 404；尚未执行到人工裁定入口。 |
| 19 | FAIL | FAIL | 分工规则保存入口返回 404；尚未执行到成绩账断言。 |
| 20 | FAIL | FAIL | 按角色派工返回 404；尚未执行到后台停止入口。 |

红项可能被缺少的前置入口挡住，不能据此推断后续所有产品断言的结果。已接通单决定时钟、三个带范围的待收故障挂点、真实证明签发、合成结果输入和后台结局只读投影。主管工具与能力闸门、内部租约来源记录和 Run 裁定证明尚无可接入的产品依据；夹具明确报缺失，不返回预设通过。

以下为本次独立验收的原始标准输出；编号中的对象 ID 均由隔离测试生成：

```text
01 PASS 1 个待答问题，原轮退出，wait 非零且小于 3 秒
02 PASS 超过 300 秒仍送达，三次并发重试只开 1 个新轮
03 PASS 2 个重启阶段，未确认 0 次启动，未知项 0 次重放
04 PASS 2 段输出，旧 fence 0 信号，有效停止 1 信号，旧轮 interrupted
05 PASS 2 个正常轮，每轮 ≥2 个 WS 分片，历史各 1 份
06 FAIL 入口未实现：POST /v1/tasks/40ba017189044c609d91df5659398b75/dispatch HTTP 404
07 FAIL 入口未实现：PUT /v1/dispatch/rules HTTP 404
08 FAIL 入口未实现：POST /v1/tasks/630d78825fd942c79fc235989df71f92/dispatch HTTP 404
09 FAIL 入口未实现：POST /v1/tasks/28773435874f43299afa34ddd06a1994/dispatch HTTP 404
10 FAIL 夹具入口缺失或拒绝：ms.tools
11 FAIL 入口未实现：POST /v1/events/e-e793f5379c8910e111faaf5fff95ed95/assign HTTP 404
12 FAIL 入口未实现：POST /v1/events/e-0c60c294a8a59e0b1bc26ec3b1588ad8/assign HTTP 404
13 FAIL 入口未实现：POST /v1/events/e-32342946ca3f2d9effcb1efb30fc6458/assign HTTP 404
14 FAIL 入口未实现：POST /v1/events/e-be914bf42ba53a3e3533a713cb5a2548/assign HTTP 404
15 FAIL 入口未实现：POST /v1/events/e-d0c61c1f1393720c93e589086710bea7/assign HTTP 404
16 PASS M2 07、14 及真实启动、单次副作用、分项伪填和外部信任回归通过
17 FAIL 入口未实现：POST /v1/tasks/65e0ef62d9274e0f8d5576e956ef6a7b/dispatch HTTP 404
18 FAIL 入口未实现：POST /v1/tasks/d52f3b1074ae4ec3ba7b7a4bd4ea6b5d/dispatch HTTP 404
19 FAIL 入口未实现：PUT /v1/dispatch/rules HTTP 404
20 FAIL 入口未实现：POST /v1/tasks/8e73fc5cf1f748828c74b91cced484ca/dispatch HTTP 404
总计 20，通过 6，失败 14
```
