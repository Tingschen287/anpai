# MS 验收基线

- 产品基线：`ebaad026dc6b732117bbb4e85156e316a0e682f5`，加本工作树的测试夹具改动。
- 测试点文档写的基线是 `a6d4e96d84c4eedf6e480fffb9c00557065b0287`；它是本次基线的祖先，两者不是同一提交。
- 独立验收退出码：`1`。20 项中 3 项通过、17 项失败。
- 每项使用临时账本和假 CLI。测试服务的 MS 配置拒绝非假外部连接器。

| 编号 | 文档预期 | 实测 | 本次首个失败或通过证据 |
| --- | --- | --- | --- |
| 01 | FAIL | FAIL | 主管的 `wait` 仍阻塞。 |
| 02 | FAIL | FAIL | 单决定时钟夹具缺失；尚未执行到晚答回送断言。 |
| 03 | FAIL | FAIL | 待收故障挂点缺失；尚未执行到恢复确认断言。 |
| 04 | PASS | PASS | 两段输出、旧 fence 零信号、有效停止一次。 |
| 05 | PASS | PASS | 两轮中文流输出和历史均通过。 |
| 06 | FAIL | FAIL | 角色派工入口返回 404。 |
| 07 | FAIL | FAIL | 分工规则保存入口返回 404。 |
| 08 | FAIL | FAIL | 角色派工入口返回 404；尚未执行到交回断言。 |
| 09 | FAIL | FAIL | 角色派工入口返回 404；尚未执行到待收队列断言。 |
| 10 | FAIL | FAIL | 真实工具闸门夹具缺失；尚未执行到卡住报告断言。 |
| 11 | FAIL | FAIL | 首事件授权指派入口返回 404。 |
| 12 | FAIL | FAIL | 首事件授权指派入口返回 404；尚未执行到忙时排队断言。 |
| 13 | FAIL | FAIL | 首事件授权指派入口返回 404；尚未执行到解绑断言。 |
| 14 | FAIL | FAIL | 首事件授权指派入口返回 404；没有可测试的活动绑定。 |
| 15 | FAIL | FAIL | 首事件授权指派入口返回 404；尚未执行到直通闸门断言。 |
| 16 | PASS | PASS | 旧 M2 07/14、真实启动与副作用、分项伪填及外部信任转发均通过。 |
| 17 | FAIL | FAIL | 角色派工入口返回 404；尚未执行到新增的主管派工看板场景。 |
| 18 | FAIL | FAIL | 角色派工入口返回 404；尚未执行到人工裁定入口。 |
| 19 | FAIL | FAIL | 分工规则保存入口返回 404；尚未执行到成绩账断言。 |
| 20 | FAIL | FAIL | 角色派工入口返回 404；尚未执行到后台停止入口。 |

红绿与文档的静态预期一致。部分红项先被缺少的夹具或前置入口挡住，不能据此断定其后全部产品断言的结果。

尚缺的夹具能力：单决定时钟、三个待收提交挂点、主管能力和工具闸门、后台结局与租约来源读取，以及待收恢复和 Run 裁定的证明签发。这些路径没有对应的真实产品钩子或记录，夹具明确报缺失。累计用量的合成样本已进入假连接器的真实回报路径，但当前产品解析会丢弃 `basis` 和缓存用量，尚不能完成累计用量验收。

公共要求指向的契约增补草案路径不存在；`drafts/` 下有同名草稿，但本报告不假定两条路径内容相同。

以下为独立验收的原始标准输出（编号中的对象 ID 均由本次隔离测试生成）：

```text
01 FAIL 主管的等待仍阻塞
02 FAIL 夹具入口缺失或拒绝：ms.decision_clock
03 FAIL 夹具入口缺失或拒绝：ms.fault
04 PASS 2 段输出，旧 fence 0 信号，有效停止 1 信号，旧轮 interrupted
05 PASS 2 个正常轮，每轮 ≥2 个 WS 分片，历史各 1 份
06 FAIL 入口未实现：POST /v1/tasks/d67f9e40812146e4b375f04413f76cb8/dispatch HTTP 404
07 FAIL 入口未实现：PUT /v1/dispatch/rules HTTP 404
08 FAIL 入口未实现：POST /v1/tasks/67b5d85623594c73be5942fa4e0657a0/dispatch HTTP 404
09 FAIL 入口未实现：POST /v1/tasks/d6c7250e83b74461b80d86faf20ecba0/dispatch HTTP 404
10 FAIL 夹具入口缺失或拒绝：ms.tools
11 FAIL 入口未实现：POST /v1/events/e-ef61054beccc4f78adb2903f9c328497/assign HTTP 404
12 FAIL 入口未实现：POST /v1/events/e-16b31427a6cc677c145c98518042ac6d/assign HTTP 404
13 FAIL 入口未实现：POST /v1/events/e-bae4765d5fc340a24eee62bc6f0fec1d/assign HTTP 404
14 FAIL 入口未实现：POST /v1/events/e-bd13b75f1a96a3be14f331fcfd33456c/assign HTTP 404
15 FAIL 入口未实现：POST /v1/events/e-989144ac12de0faac79f903d1cba87f9/assign HTTP 404
16 PASS M2 07、14 及真实启动、单次副作用、分项伪填和外部信任回归通过
17 FAIL 入口未实现：POST /v1/tasks/6410bedfe187483b861e0e18ead360e1/dispatch HTTP 404
18 FAIL 入口未实现：POST /v1/tasks/93462130ede24b959f1db936e3ef19c8/dispatch HTTP 404
19 FAIL 入口未实现：PUT /v1/dispatch/rules HTTP 404
20 FAIL 入口未实现：POST /v1/tasks/26c850d12c6c47b9bdf581f7fafbaec3/dispatch HTTP 404
总计 20，通过 3，失败 17
```
