# MS 验收基线

- 产品基线：`3d7230ecefc9b16658b61ae5f7b622bbea852f57`（包含 #102）。
- 实测冻结提交：`27280f1b0e1a2b9cfdca659cf48c51485d18832d`，即上述产品基线加本分支测试夹具；本报告随后单独提交。
- 测试点文档的静态基线是 `a6d4e96d84c4eedf6e480fffb9c00557065b0287`，不是本次产品基线。
- 独立验收退出码：`1`；20 项中 5 项通过、15 项失败。每项使用独立临时账本和假 CLI，四家命令均在启动前确认解析到假夹具。
- 原预期只有 04、05、16 通过；02、03 现已通过，其他实测结果与原预期一致。

| 编号 | 原预期 | 实测 | 首个失败或通过证据 |
| --- | --- | --- | --- |
| 01 | FAIL | FAIL | 主管的旧 `wait` 仍阻塞。 |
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
01 FAIL 主管的等待仍阻塞
02 PASS 超过 300 秒仍送达，三次并发重试只开 1 个新轮
03 PASS 2 个重启阶段，未确认 0 次启动，未知项 0 次重放
04 PASS 2 段输出，旧 fence 0 信号，有效停止 1 信号，旧轮 interrupted
05 PASS 2 个正常轮，每轮 ≥2 个 WS 分片，历史各 1 份
06 FAIL 入口未实现：POST /v1/tasks/dc786bf41ff945aba3307f8cb63c3559/dispatch HTTP 404
07 FAIL 入口未实现：PUT /v1/dispatch/rules HTTP 404
08 FAIL 入口未实现：POST /v1/tasks/4a2298966f344686bb962c3d3e5a6947/dispatch HTTP 404
09 FAIL 入口未实现：POST /v1/tasks/6b839dc240324f5eb5b6f1e9dcce6031/dispatch HTTP 404
10 FAIL 夹具入口缺失或拒绝：ms.tools
11 FAIL 入口未实现：POST /v1/events/e-3c55c19b99c5e5abdf502a02fd4358e2/assign HTTP 404
12 FAIL 入口未实现：POST /v1/events/e-d7626f7c5b22c9279a135ab2a69eb7e1/assign HTTP 404
13 FAIL 入口未实现：POST /v1/events/e-8e87a34dd3cef8363b26d2bcced64329/assign HTTP 404
14 FAIL 入口未实现：POST /v1/events/e-d3244f11460bedbedef2daba46964993/assign HTTP 404
15 FAIL 入口未实现：POST /v1/events/e-2174841fc3684ca8110c718c930dd636/assign HTTP 404
16 PASS M2 07、14 及真实启动、单次副作用、分项伪填和外部信任回归通过
17 FAIL 入口未实现：POST /v1/tasks/54e1acf4d8e94535a912a4e9f6f66ce1/dispatch HTTP 404
18 FAIL 入口未实现：POST /v1/tasks/28b9d816ad90479897d2629fb133ca33/dispatch HTTP 404
19 FAIL 入口未实现：PUT /v1/dispatch/rules HTTP 404
20 FAIL 入口未实现：POST /v1/tasks/e4933c1e0f2a4207ad8d48c49a5a55e7/dispatch HTTP 404
总计 20，通过 5，失败 15
```
