# D3 M1 无界面验收记录

2026-11-10，基线 `d65b69a`（E1 已合入），分支 `feat/m1-d3-wire`。只改 `tests/acceptance/m1/`，无产品代码或契约修改。全程没有启动 App、打开窗口或运行包的图形检查。以下 PASS 仅指已执行的自动部分，不代表 M1 整体验收通过。

默认全套最终：20 编号，**8 PASS / 1 FAIL / 11 SKIP**，退出码 1。真 Sonnet 全套首轮：**10 PASS / 2 FAIL / 8 SKIP**，退出码 1；随后以相同调用账复核 01、07、16、18、20：**3 PASS / 1 FAIL / 1 SKIP**，退出码 1。按最新复核合并判定，真模型套为 **10 PASS / 1 FAIL / 9 SKIP**。唯一未解决的自动 FAIL 是 01 的测试模式响应与冻结契约冲突；其余未完成部分明确 SKIP，不计通过。

原始报告：[默认最终](DEFAULT-RESULTS.json)、[真模型首轮](REAL-RESULTS.json)、[真模型开关下的复核](RETEST-RESULTS.json)。保留真模型首轮 16 的驱动错误，不把历史结果改成成功。复核不新增模型调用。unittest 的 skipped 包含 13 的四个子场景，所以默认输出 skipped=15、真模型首轮 skipped=12，不是编号数。

| 编号 | 默认最终 | 真模型＋最新复核 | 分类与实际证据 / 剩余边界 |
|---|---|---|---|
| 01 | FAIL | FAIL | **产品缺陷（测试模式契约冲突）**：GET status 的 `test_mode` 不在严格 Status schema；本编号在此停止，启动、单写者与重启另由驱动自检通过。交付 App 待 owner 试用 |
| 02 | PASS | PASS | 无缺陷；bot 更新递增版本、旧版本写入冲突、S1/S2 绑定各自版本，API 与只读账本一致 |
| 03 | SKIP | PASS | 默认为**环境（真模型开关关闭）**；Sonnet 两轮成功，中文、换行、emoji、随机标记流式偏移连续，HTTP 历史一致，第二轮只问标记仍答对；窗口显示**待 owner 试用** |
| 04 | SKIP | PASS | 默认为**环境（真模型开关关闭）**；Sonnet 实际运行 anpai ask，HTTP/WS 同一问题、未答、数据库一条，真实工具调用可查；窗口**待 owner 试用** |
| 05 | SKIP | SKIP | 默认为**环境（真模型开关关闭）**；真模型已创建带标记的决定，另一待答项已建立；签名答复、回流与只唤醒原会话**待 owner 试用**，未伪造 proof |
| 06 | SKIP | SKIP | **待 owner 试用**；fake 两轮成功，正常服务退出/重启后历史、两个未答项和启动数不变；已答项及人的身份持久化还需签名答复 |
| 07 | PASS | PASS | 无缺陷；三边界均等控制口确认暂停后 SIGKILL 服务；重启后历史/决定保留，活动会话 unknown；两个完整恢复周期启动/投递数不变，完整性/外键检查通过 |
| 08 | PASS（fake） | PASS（fake＋Sonnet） | 无缺陷；先在活 fake 上布置错误回执、迟到正文、迟到成功 result、exit 0，再打断；最终 interrupted，迟到正文记旧轮、存在停稳证据，下一轮成功且不含该迟到正文。另实测 Sonnet 首片后 interrupt，最终非成功；窗口**待 owner 试用** |
| 09 | PASS（fake） | PASS（Sonnet） | 无缺陷；按审计/guard 校验进程身份后杀对应进程组，真实 WS 收到 unknown，跨两个恢复周期无新增 start/投递，历史与原决定保留；窗口**待 owner 试用** |
| 10 | SKIP | SKIP | **待 owner 试用**；默认 fake、真模型分别完成记忆轮并在第二轮输出后崩连接器，两个周期无重派且 unknown 保留；显式签名续接和续接后上下文回答尚未执行 |
| 11 | SKIP | SKIP | **待 owner 试用**；租约互斥、并发唯一获权、generation 递增、旧 fence 拒绝均通过；活 fake 仍写时使租约到期，新持有者获权被拒。服务代理终端的完整交接尚未试用 |
| 12 | SKIP | SKIP | **待 owner 试用**；六类 HTTP 冒充/无证明答复被拒且决定不变；先跑 fake 再读子进程实际 ANPAI_SESSION，携真实 bot 身份代答仍 403。未授权签名进程、另一 OS 用户和真实 owner 正例尚未试用 |
| 13 | SKIP | SKIP | **待 owner 试用**；两个独立决定已建，四种真实 proof 及成功/重放需要签名确认；未验证证明绑定、过期和消费，不以 mock 通过代替 |
| 14 | SKIP | SKIP | **待 owner 试用**；会话/消息同键同内容重放、异内容冲突通过；fake 真实身份下 CLI ask 重试同一决定、异内容非零 JSON 错误，数据库一条且消息仅启动/投递一次。答复丢响应/重启重放、并发答复和审计留存尚未执行 |
| 15 | PASS | PASS | 无缺陷；真实 WS 决定事件、离线 fake 输出、逐条分页补拉、重复去重/漏条修复、旧 epoch 410、快照到重订阅交界通过 |
| 16 | SKIP | SKIP（首轮 FAIL 已复核） | 首轮为已修复的**驱动缺陷（重复 JSON 编码）**；最新**待 owner 试用**。恶意正文与决定纯文本往返，活 fake 工具结果注入后只读账本保存相同内容，退出重启通过；实际渲染、不加载外部资源/不打开危险协议还需窗口 |
| 17 | PASS | PASS | 无缺陷；合成密钥遮蔽、合法正文哈希、路径/错误哈希拒绝、foreign principal 读/引用拒绝、symlink 读/引用拒绝；活 fake 跨 3 字符分片输出后普通 HTTP 历史、真实 WS、事件页和本夹具服务日志均不含样例秘密 |
| 18 | PASS | PASS | 无缺陷；HTTP/WS token、Host、Origin、query token 与 cookie 边界；browser bootstrap 缺 Origin=403、同源=200，cookie WS 缺 Origin=401、同源成功；0600 令牌与 127.0.0.1 监听实测通过 |
| 19 | SKIP | SKIP | **环境**：当前 Darwin，没有 Linux/Windows 隧道客户端与 Mac owner 答复配合，不用本机回环冒充跨平台证据 |
| 20 | PASS | PASS | 无缺陷；四故障各在新 fake 会话发消息，确认为该轮 failed/unknown 且留错误事件，两个周期无新增 start/投递，原决定保留；service_unreachable 还核对真实子进程 anpai ask 非零及 JSON error，无成功 id。实际失败界面**待 owner 试用** |

01 产品缺陷复现（不需要模型或窗口）：

1. `PYTHONDONTWRITEBYTECODE=1 "$HOME/.local/bin/python3.12" tests/acceptance/m1/run.py --point 01 --output /tmp/m1-01.json`。
2. 驱动用显式 data-dir、test-config 与 `ANPAI_TEST_MODE=1` 启动隔离服务，正常鉴权 GET `/v1/status`。
3. 实际 HTTP 200 正文含 `test_mode: true`；`contracts/openapi.json` 的 `components.schemas.Status` 没有此字段且 `additionalProperties: false`，严格校验报 `additionalProperties`。
4. E1 的 PR #27 已记录同一契约疑问。D3 保持冻结契约与严格校验，不删字段放行。主会话需决定批准测试扩展契约，或将 01 的服务生命周期检查拆到正式模式；本单没有改产品或契约。

本轮驱动修正与检查边界：

- 已接上 E1 的三项启动门禁、Unix 控制口、fake start 审计、进程身份/组验证、native identity 文件、真实恢复周期和正文夹具。控制口未就绪时继续等，避免 HTTP 已好但测试控制口尚未出现的竞态。
- 08 注入在打断前被子进程消费；16、17 在活 fake 上注入，结束步骤同时给 result 和 exit，避免输出脚本继续运行。16 对工具结果 payload 解码后比较正文，修掉双重 JSON 编码断言。
- `run.py` 按 ERROR > FAIL > SKIP > PASS 合并同编号结果，后续 SKIP 不覆盖已发生 FAIL。需要真实签名/窗口的控制动作只标待试用，不以缺入口伪报成功。
- 曾试过只在 Status 校验前分离 `test_mode`；读到 E1 交回的契约疑问后已撤回。最终默认与复核均使用原 schema，01 明确 FAIL。最终 18 的错误响应仍按 Error 契约校验。
- 初次受限沙箱不能 bind loopback；后续已获执行权限并实际运行，不将初始限制归为产品错误。没有为纠正驱动断言重跑真实模型。

本轮真实 CLI 累计 **8/10 次**，固定请求 `sonnet / low`。八次均观测到 `claude-sonnet-5-5`。native session id 与 call id 见下表及 JSON；没有记录 token、proof、ANPAI_SESSION 或真实凭据。05 清理与 09/10 人工崩溃的调用无 exit 记录，不能据此推断成功。D1 历史调用不是本轮预算，三个 D3 JSON 的 calls 有重叠，不能相加。

| 编号 | CLI 调用数 | native session id | 已记录退出码 |
|---|---:|---|---|
| 03 | 2 | `bf1b1c6e-1f46-47bd-a177-b50c5513deee` | 0、0 |
| 04 | 1 | `c153e073-bc37-4cc0-b63c-359179e3ca94` | 0 |
| 05 | 1 | `bc51dd89-bcf0-47e7-a87a-18abc10bd59a` | 无（清理） |
| 08 | 1 | `1dddd8ee-65fc-4893-977e-fe3004c0355b` | 0（产品按打断回执判非成功） |
| 09 | 1 | `38fefe97-6401-4179-8c7c-08e05f64b63b` | 无（SIGKILL） |
| 10 | 2 | `4151d39a-e96e-44a1-b160-d1e3339e3646` | 0、无（SIGKILL） |

验证命令（从仓库根目录；PY312 为 `$HOME/.local/bin/python3.12`）：

| 命令 | 测试数 / 结果 | 退出码 |
|---|---|---:|
| `PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m1/run.py --output tests/acceptance/m1/DEFAULT-RESULTS.json` | 20 编号；8 PASS / 1 FAIL / 11 SKIP | 1 |
| `ANPAI_M1_REAL_CLAUDE=1 PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m1/run.py --calls /tmp/anpai-d3-call-budget.jsonl --output tests/acceptance/m1/REAL-RESULTS.json` | 20 编号；首轮 10 PASS / 2 FAIL / 8 SKIP；8 次调用 | 1 |
| 上条同开关及同私有调用账，`--point 01 --point 07 --point 16 --point 18 --point 20 --output tests/acceptance/m1/RETEST-RESULTS.json` | 5 编号；3 PASS / 1 FAIL / 1 SKIP；新增 0 次 | 1 |
| `PYTHONDONTWRITEBYTECODE=1 "$PY312" tests/acceptance/m1/driver_checks.py` | 9 项通过；真实服务生命周期、控制协议、unsupported fault 拒绝、PID 保护、并发第 11 次拒绝等；不调模型 | 0 |
| `ANPAI_LIANG_PATH="$HOME/ai/tmp/liang-pin" bash scripts/checks/smoke.sh` | **smoke: ok**；契约 165 项，tests 分组 274 项（3 SKIP），依赖、服务探活、Swift build 通过；只编译 App | 0 |
| `PYTHONDONTWRITEBYTECODE=1 "$PY312" -m unittest discover -s tests -v` | 98 项（2 SKIP） | 0 |
| `bash -n scripts/*.sh`、`git diff --check` | 通过 | 0 |

`.venv-dev` 已按公共规矩安装 requirements-dev.txt。量仓只读使用，未改动。没有伪造 owner 授权，OWNER-TRIAL 保持未执行。

Unblock: 主会话先裁定 01 的测试模式 Status 契约冲突，再安排 owner 签名/窗口与非 Mac 客户端试用。
