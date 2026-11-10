# D1 M1 无界面验收记录

2026-11-10，基线 `5ad3607`，分支 `feat/m1-d1-driver`。只改本目录，没有产品代码、数据库写入或契约修改。没有启动 App/窗口，也没有运行旧包检查。01 的 PASS 仅指服务端部分，签名窗口和所有 owner 试用均未执行。

默认全套：20 个编号，**3 PASS / 11 FAIL / 6 SKIP / 0 ERROR**，退出码 1。真 Claude 首轮全套：20 个编号，**4 PASS / 16 FAIL / 0 SKIP / 0 ERROR**，退出码 1。失败子场景另计，unittest 分别显示 failures=20、failures=28，不能当作编号数。03、09 复核 2 项仍 FAIL，退出码 1；09 已越过杀进程/unknown 检查，停在恢复周期缺口。

逐项原始结果：[默认](DEFAULT-RESULTS.json)、[真模型首轮](REAL-RESULTS.json)、[03/09 复核和累计调用账](RETEST-RESULTS.json)。后两份含相同的历史调用，**不可相加**：真实 CLI 累计启动 **9/10 次**，请求 `sonnet`，已收到的 init/message_start 都报告 `claude-sonnet-5-5`。杀掉的调用可能没有 exit；10 的第二次在模型握手前被杀，实际模型未知，不能填已验证。没有隐含重试。

| 编号 | 默认 | 真模型 / 复核 | 失败分类、原因及验证边界 |
|---|---|---|---|
| 01 | PASS | PASS | 服务起停、重复启动单写者、HTTP/WS、只读账本不变通过；交付 App 待 owner |
| 02 | PASS | PASS | bot 版本递增、乐观锁冲突、会话版本锁定和账本核对通过 |
| 03 | SKIP | FAIL，两轮首轮即停 | **驱动缺陷（提示歧义）/环境（模型未逐字输出）**：两次真实模型均省略“第二行”；复核时 CLI 原始增量、assistant 快照与产品文本的 SHA-256 一致，不能归因为产品传输丢字。已把测试提示改成 JSON 字符串字面量；修订提示未再跑真实两轮，剩余 1 次不足两轮。上下文保持未验证 |
| 04 | SKIP | PASS | Sonnet 真实运行 `anpai ask`，HTTP/WS 决定相同、数据库仅一条、真实工具调用审计通过；窗口待 owner |
| 05 | SKIP | FAIL | **环境**：已真实创建提问，缺签名窗口中的 owner 确认；后台禁止取 synthetic proof，回流未验证 |
| 06 | FAIL | FAIL | **产品缺陷/测试能力缺口**：fake 未注册，实际 turn 为 failed（CONNECTOR_NOT_CONFIGURED）；两轮历史/签名答复尚不能验 |
| 07 | FAIL | FAIL | **产品测试能力缺口**：缺三种保存/发布边界暂停配置。驱动服务 SIGKILL 和重启本身已独立通过；不等于三个边界已验 |
| 08 | SKIP | FAIL | **产品测试能力缺口**：真实输出、interrupt、最终非成功通过；缺 late_error_exit_zero 注入，下一轮隔离未验 |
| 09 | SKIP | FAIL；复核已见 unknown | 首轮提示过短，杀进程后 WS 等 unknown 超时，属于**驱动缺陷（注入时机脆弱）**。已改为至少 10000 行并检查 busy；复核真实 SIGKILL 后 WS 收到 unknown。仍缺**产品测试能力**：可观测的两个恢复周期；不重派、历史保存后续断言未验 |
| 10 | SKIP | FAIL | **产品测试能力缺口**：真实记忆轮完成、第二轮已杀连接器；缺恢复周期入口，因此尚未到签名续接及上下文检查。签名步骤另有环境依赖 |
| 11 | FAIL | FAIL | 普通互斥、并发唯一获租约、递增 generation、旧 fence 拒绝通过；**产品测试能力缺口**：到期旧进程仍写与终端代理观测 |
| 12 | FAIL | FAIL | 六类 HTTP 冒充/缺证明拒绝及决定不变通过；**产品测试能力缺口**：fake 无子进程，无法从真实子进程取得已签发身份；签名桥/跨 OS 用户和 owner 成功待试用 |
| 13 | FAIL | FAIL | **环境**：两个独立决定建立成功，四种独立 proof 均因无真实签名确认失败；绑定/过期/消费未验证 |
| 14 | FAIL | FAIL | 会话/消息同键重放、异内容冲突通过；**产品测试能力缺口**：fake 无子进程身份，CLI ask 幂等、答复丢响应/重启、并发答复后续未验 |
| 15 | FAIL | FAIL | 真实 WS 接入和决定事件通过；**产品测试能力缺口**：fake 不能完成，离线输出、分页补拉、快照交界未验 |
| 16 | FAIL | FAIL | 恶意文字正文/决定纯文本往返、决定未答通过；**产品测试能力缺口**：工具结果注入；实际渲染还需 owner 窗口 |
| 17 | FAIL | FAIL | 合成秘密遮蔽、正文哈希、拒绝附带任意 body_ref 通过；**产品测试能力缺口**：另一授权 principal 的正文及 symlink 夹具；跨 chunk/日志等后续未验 |
| 18 | PASS | PASS | HTTP/WS token、Host、Origin、query token、cookie 边界及 OS 监听/0600 全通过；浏览器登录缺 Origin=403、同源=200；cookie WS 缺 Origin=401、同源=101 |
| 19 | FAIL | FAIL | **环境**：当前 Darwin，缺 Linux/Windows 测试隧道客户端及 Mac owner 配合，未声称跨平台通过 |
| 20 | FAIL | FAIL | 产品 CLI status 通过；**产品测试能力缺口**：四种服务测试故障配置不存在；实际失败界面另待 owner |

03 复核文本为 `中文\n🙂 fff98d64bf20459ea6dd283a879d4cb2`（此处 `\n` 表示真实换行）。原始增量、CLI 快照、产品响应三者摘要均为 `9a6713809a4c7e256861ce6e29589a851a16c7b0ddbf00a654edf95e046e1f42`。只留摘要，没有记录原始 CLI 元信息或凭据。

首轮真实全套另触发 10、17、20 清理错误：macOS 在退出瞬间替换 ps 命令字段，驱动误判 PID 已复用。已修为“发信号前严格核身份，发信号后仅按 PID+出生时间等退出，不再发信号”。随后驱动 9 项自检及默认 20 项复跑无该错误；真实 03/09 复核清理也正常。没有为验证清理错误额外花模型额度。首轮原始报告保留该错误，未篡改为成功。

服务端缺口来自 `core/api/__main__.py` 只构造 `{'claude-code': claude}`，没有测试配置参数；`core/backend/sessions.py` 未注册的 fake 返回明确失败。当前只有启动恢复，没有可供驱动核对的周期恢复计数；用两个 sleep 会是假证据。本单没有用现有 Python 依赖注入接口替换生产入口，也没把假的 CLI 挂在 claude-code 冒充产品通过。

验证命令和结果：

- `PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/python3.12 tests/acceptance/m1/run.py --output tests/acceptance/m1/DEFAULT-RESULTS.json`：20 编号，3 PASS / 11 FAIL / 6 SKIP，退出 1。
- 加 `ANPAI_M1_REAL_CLAUDE=1`，输出 `REAL-RESULTS.json`：20 编号，4 PASS / 16 FAIL，首轮 7 次调用，退出 1。
- 同一开关，加 `--point 03 --point 09 --calls /tmp/anpai-d1-call-budget.jsonl --output tests/acceptance/m1/RETEST-RESULTS.json`：私有账先从首轮导入 7 条调用，新增 2 次，累计 9 次；2 FAIL，退出 1。
- `PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/python3.12 tests/acceptance/m1/driver_checks.py`：**9 项通过，退出 0**。包括实服务单实例、SIGTERM/重启令牌轮换、SIGKILL 后保存的决定与 integrity_check、真实进程组终止（合成子进程）、PID 误杀保护、并发第 11 次拒绝、非 Sonnet/非真模型拒绝；自检不调用真实模型。
- 公共规矩的 `.venv-dev` 已按 requirements-dev.txt 安装；`ANPAI_LIANG_PATH="$HOME/ai/tmp/liang-pin" bash scripts/checks/smoke.sh`：**smoke: ok，退出 0**。契约 165 项，tests 各组 257 项（5 SKIP），依赖规矩、服务探活、Swift build 均通过；只有编译，没有运行 App。
- `PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/python3.12 -m unittest discover -s tests -v`：93 项（4 SKIP），退出 0。
- `bash -n scripts/*.sh`、`git diff --check`：通过，退出 0。

首次受限沙箱不能 bind loopback、不能访问依赖源；获执行权限后安装、默认/真模型、smoke 均实际执行，不把该限制算作最终产品失败。OWNER-TRIAL 全部未执行，签名 proof 没有伪造。

Unblock: 主会话补服务端显式测试配置入口（fake、故障边界、子进程身份/审计和恢复周期观测），再安排 owner 签名窗口及非 Mac 客户端试用。
