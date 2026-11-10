# 假服务试跑记录

2026-11-10；契约基线 da2bc57；macOS；Python 3.12.15；真实模型开关关闭；未提供产品测试驱动。每项启动独立 `contracts.mock_service` 子进程，实际连 loopback HTTP/WS，不调用 Handler 内部方法或修改其状态。

命令：`ANPAI_M1_MOCK=1 PYTHONDONTWRITEBYTECODE=1 "$PY312" -m unittest discover -s tests/acceptance/m1 -v`（假服务 jsonschema 4.25.1 由既有测试环境 PYTHONPATH 提供）。

结果：**20 个编号：0 整项通过、14 整项失败、6 SKIP、0 ERROR；退出码 1。** unittest 汇总为 `Ran 20 tests / FAILED (failures=19, skipped=6)`，19 包含 07、18 的失败子场景，不是 19 个编号。以下是每项最早失败/缺证据，不表示后续断言已验证。

| 编号 | 结果 | 首个缺口 / 已通过部分 |
|---|---|---|
| 01 | FAIL | 无交付 App 生命周期测试驱动，假服务不是交付包 |
| 02 | FAIL | PUT 返回固定 version=1，不递增；HTTP 成功形状已验证 |
| 03 | SKIP | 默认不开真实 Claude 连续对话 |
| 04 | SKIP | 默认不开真实 Claude 工具子进程 anpai ask |
| 05 | SKIP | 默认不开真实 Claude / owner 答复回流 |
| 06 | FAIL | 消息 turn 永远 running，无完成/持久化后端 |
| 07 | FAIL | 三个崩溃边界均无测试驱动；假服务无持久库 |
| 08 | SKIP | 默认不开真实 Claude 打断 |
| 09 | SKIP | 默认不开真实 Claude 进程崩溃 |
| 10 | SKIP | 默认不开真实 Claude 上下文续接 |
| 11 | FAIL | 普通租约互斥、并发唯一成功、递增 fence、旧输入拒绝通过；无到期且旧进程仍写/真实终端代理驱动 |
| 12 | FAIL | 六类 HTTP 冒充/缺证明拒绝及决定不变通过；无已注册 bot 身份/签名桥/跨用户驱动 |
| 13 | FAIL | 两个独立问题返回同一固定 id；无真实签名证明 |
| 14 | FAIL | 会话/消息同键重试和异内容冲突通过；无已注册 CLI 会话身份驱动，后续未执行 |
| 15 | FAIL | 真实 WS upgrade 返回 404，无握手；不拿静态补拉冒充实时流 |
| 16 | FAIL | 正文纯文本往返通过；创建决定返回固定 context，未保存攻击样例；无真实渲染器 |
| 17 | FAIL | 合成 password 未遮蔽；后续权限/WS/日志检查未执行 |
| 18 | FAIL | 缺/错 token、恶意 Origin、query token 与 cookie 代 bearer 拒绝通过；恶意 Host 被接受，WS 无 upgrade，无真实 token 文件/监听观测 |
| 19 | FAIL | 当前是 Darwin；没有 Linux/Windows 隧道客户端证据，后续未执行 |
| 20 | FAIL | anpai 命令尚未安装，捕获为 FAIL；无四类故障配置/失败展示驱动 |

补充验证：不启动服务、不设置配置时同一命令跑 20 项，14 FAIL、6 SKIP、0 ERROR（23 个失败含子场景），退出码 1，未实现入口不会崩溃成 ERROR。68 个 HTTP/WS 正例通过内置标准库响应形状检查；独立合成 loopback 自检通过真实 WS 握手、masked pong、跨帧中文/emoji。两者只是验收客户端自检，不算产品通过。

回归：`python3.12 -m unittest contracts.test_contracts -v` 164 项通过；`python3.12 -m unittest discover -s tests -v` 原有 69 项通过；`bash -n scripts/*.sh` 与 `git diff --check` 通过，退出码均 0。原有测试中的 HOME 临时文件用例及 loopback 试跑已在允许相应操作的环境复跑成功。未调用真实 Claude，未执行 owner 试用。

未定入口：契约给出 HTTP/WS/签名桥，但没有最终 CLI 参数和服务故障测试配置格式。README 定义待产品方提供的薄测试适配器约定，没有另造产品协议、synthetic owner 或数据库造数。接入交付 App/CLI/测试驱动后，仍需真实 Claude、签名 owner 和 Linux/Windows 复验。
