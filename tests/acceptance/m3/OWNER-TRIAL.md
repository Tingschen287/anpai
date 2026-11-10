# M3 单窗口步骤（F7，仅 owner 里程碑）

本单未开窗口，未运行 tests/ui，未设置 ANPAI_WINDOW_TESTS。12 的签名桥窗口环节、19、20 共用一次 App 启动、一个窗口和一次正常退出。退出后至少冷却 10 分钟，不加入施工 smoke 或 CI。

## 与 tests/ui 对接

现有手动入口是 `python3.12 tests/ui/run.py --milestone`。它当前不会自动覆盖本单全部 M3 步骤；UI 单需把下列步骤加到既有一次运行的 steps 中，在原来的 quit 前执行。不要另起 App。沿用 tests/ui 的授权、锁、隔离服务、fake、真实 CLI 不可用及冷却检查。若没有对应夹具/观测入口，记“未验证：未实现入口”，不能凭截图勾通过。

G 已有的 AX 标识以 `tests/ui/README.md` 为准：`event-list`、`event-<id>`、`event-<id>-source`、`event-<id>-sender`、`event-<id>-summary`、`event-<id>-status`；详情为 `event-detail-<id>-raw`、`event-detail-<id>-route` 等；动作是 `event-action-<id>-draft`、`event-action-<id>-status`；关联决定为 `event-decision-<id>`。不发明另一套标识。

## 同一轮步骤

- [ ] 12：先由服务影子链路生成随机标记的草稿，HTTP 读取 Action、output_ref 和 event_id/links，与窗口目标、正文一致。用现有签名桥批准合成待定动作。只读核对新增闸门检查，没有沿用旧 allow。将已登记规则改为 deny 后再批准，仍被挡住。拒绝、过期均不能进入批准分支。Action 始终 shadow=true、executed=false，Decision 不显示已执行。需要 F6 的真实假动作调用计数为 0；缺观测不算通过。
- [ ] 19：通过正常服务入口准备 list/wake/escalate、待处理、失败、受限事件，记录随机标记与事件 ID。列表及详情核对来源、发送者、摘要、去向、草稿或决定关联。ignore 不伪装成待办。保持同一窗口，仅重启本轮隔离服务，重读令牌并恢复连接；与 HTTP 投影一致，无重复，无第二个写账服务。恢复用已完成周期观测，不靠固定等待猜测。
- [ ] 20：原文、摘要、草稿中分别加入合成 `<script>`、HTML 图片、Markdown、javascript/data/file/协议相对链接和随机合成秘密。观察过滤后可读文本。脚本执行标记保持未执行，图片不自动加载，资源请求观测为 0。危险链接不能打开，合法 http/https 也不得自动访问，不点击任何真实目标。必须有渲染执行与资源请求探针证据；截图只能补充，不能代替。

## 尚缺的窗口入口

本单已经驱动无窗口备份恢复换 epoch 与慢消费者检查。产品尚无同 epoch 留存裁剪操作。窗口脚本执行标记与资源请求观测仍需窗口单提供；19、20 保持 SKIP。

记录每步 PASS/FAIL/未验证、证据位置、事件 ID、HTTP 投影与失败原因。不要记录 bearer、会话身份、签名证明或秘密原文。未执行的复选框保持空白。
