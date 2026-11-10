# Dispatch 库

只计算策略、执行意图、冷却和用量。不启动 CLI、不调用网络、不写数据库。
对应 M2 测试点 03、04、05、06、11；真实连接器与产品入口验收由下一批接入。

## 接口

- `load_legacy(path)` / `import_legacy(routing, owner_rules)` 导入旧配置。
  `Settings.executors` 是共享执行者设置，`Settings.bots` 把每个角色变为
  v1 bot（角色、候选顺序、overflow、rotate、能力档）。设置还含思考目录、
  owner 规则和冷却默认值。缺规则文件等于无规则；坏规则抛 `PolicyError`。
- `select(settings, bot, at=..., cooldowns=..., last_used=..., exhausted=...)`
  返回候选顺序和实际改变顺序的规则 ID。显式指定用 `explicit=[...]`；
  demote/disable 需要 `override_reason`，理由和规则命中随结果返回。
  指定思考程度必须经过同一 owner 门，调整须有原因；frontier 额度门拒绝时
  抛错，不能跳到下一家。`quota_after` 只是名额预留提案，不修改输入。
- `cooldown_after` 返回待保存的冷却。时钟、冷却、轮转历史、普通额度用尽名单
  都由调用者注入；时钟与冷却时间须使用同一时区。
- `fallback` 只接收可信连接器保存的终止证据，不解析回答中的额度词。
  未停稳返回 unknown；缺最终回执或 unknown 须由人裁定，且必须已停稳。
  有交回、认证失败、硬超时和非基础设施失败停止自动换人。
- `propose_attempt` 生成一次性执行意图。相同 attempt ID 返回原意图，
  `create=False`；已有未停稳执行或已尝试过同一执行者时不创建重做。
  换人前重新 `select`，重新算该执行者的思考程度与名额。
- `normalize_usage` 的 input 是非缓存 input；缓存读另记，预算=input+output。
  inclusive input 必须显式声明，裸总数全记 input。缺失为 null，ACP used/size
  不记账。`UsageCounter` 的累计快照替换而非相加，delta 按事件 ID 去重。
  session 累计量必须传入开始时 baseline；baseline 未知字段传 null。
- `execution_record` 提供 run ID、bot/版本、实际模型、思考程度、耗时、原因、
  产物及用量的记账数据；不使用代理报告的美元成本。

调用方必须在 **store 同一事务** 保存 run 意图、额度提案、幂等记录和连接器
outbox。只有 `create=True` 的已提交意图可以首次投递；重启后的不明投递记
unknown，禁止重放。attempt history、usage checkpoint 和可信停稳/人工裁定
也由 store 保存。此库没有存储事务或连接器，不宣称独立提供跨进程 exactly-once。
`human_resolution=True` 只能由已验证人的裁定进入，不接受模型或 HTTP 自报。
设置中的 dict 是内部快照，调用者应按版本替换，不应就地修改。

## 来源与行数

Eugene 的 dispatch 工作区正本只读；本次抽取未改来源。
`_policy.py` 从 dispatch.py 抽取 433 行（含能力档、目录校验、思考门、额度门、
owner 规则），其余为导入与无状态适配。三个 JSON 共 673 行为搬入配置；
routing 中本机绝对路径换成 `${WORKSPACE_ROOT}` / `${CLAUDE_CONFIG_ROOT}`，
仅作旧格式导入样例，库不展开或执行模板。
新写 Python（含测试及适配）约 671 行；旧场景按库接口重写测试，计入新写。
`legacy-orders.json` 是旧引擎只计算候选的 90 组固化输出（生成数据 92 行），
覆盖 11 月 3、4、9、10、12、13 日、5 角色、普通/冷却/轮转能力筛选。

来源 SHA-256：

| 文件 | SHA-256 |
|---|---|
| scripts/dispatch.py | 92200dcdc994a8694b717b35cb03e0e3dabe827aad9916949220e9c2fecc62e9 |
| scripts/test_dispatch.py | 07c167ed4efdb2f34c4d518a759f4c4f346043ffa91de41fe5a3a60654e69d7d |
| routing.json | 762cd3e328e82873b29f80bb59c4024777ab84cfa9b37ea86b52a442733c42ad |
| owner-rules.json | e64a560ec0a1d97bc2035a93c75a57b4fad6c72c950739be5ef6132e819651ee |
| effort_catalog.json | 3afd1fe0567a6ff2479b2374ddcace23c217eb46ac2e3d17ac4db279b853f9a1 |

验证：`python3.12 -m unittest discover -s tests/core/dispatch -v`。
