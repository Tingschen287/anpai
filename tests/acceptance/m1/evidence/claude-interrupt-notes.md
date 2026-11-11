# Claude Code 打断探针

- 无界面，CLI 2.1.322，Sonnet / low，隔离临时工作目录。调用账使用独立私有文件；此目录只保存过滤后的账和事件。每个 JSON 保留按到达顺序记录的 CLI stdout 事件，时间相对 SIGINT。
- 调用 1：后台 Bash `sleep 60` 发出 tool_use、tool_result、正文及成功 result；10 秒后 SIGINT。此后只有 task_notification、task_updated、background_tasks_changed，没有取消 result；CLI exit 0，约 1.002 秒排空，旧连接器判 unknown。
- 调用 2：首次前台文字输出对照过快，SIGINT 后收到成功 result，exit 0，旧连接器判 unknown。该记录保留，不当成取消回执。
- 调用 3：改用前台持续输出命令；SIGINT 后收到两个 user 事件及 error_during_execution result，exit 0，约 0.999 秒排空，旧连接器判 interrupted。
- 调用 4：修复后重复调用 1，SIGINT 后同样只有三个 system 任务事件，没有取消 result；exit 0，约 1.128 秒排空，轮次 interrupted、会话 idle。调用 5 在同一原生会话续写成功。调用 6 的前台对照取得 error_during_execution，exit 0，轮次 interrupted。
- 调用 4 的进程树显示后台 shell 和 sleep 有独立进程组；已观察的进程均已退出。此发现后增加了派生组、PID 和原系统会话核查；受 6 次预算限制，这些附加核查使用独立进程组及迟生子进程假夹具验证，没有再次调用真模型。
- 另用假 CLI 复现后台孙进程在打断前脱离进程树并另建会话：单次进程快照会漏掉它。当前只对可确认不会派生的简单 sleep 允许凭停进程结算；其他后台 Bash 保守保持 unknown，直到有更强的进程监管。该规则同样只经过假 CLI 验证。

## 第 2 轮：最终版本复验

- 无界面，CLI 2.1.322，Haiku / low；沿用原私有调用账，累计上限调整为 12。以下原始事件见 `claude-interrupt-final-*.json`，写入前已过滤凭据和本机路径。
- 调用 7：后台 `sleep 60` 产生 Bash tool_use、tool_result、正文和首个成功 result；约 10 秒后发 SIGINT。打断后依次收到 `task_notification`、`task_updated`、`background_tasks_changed`，没有取消 result；CLI exit 0，1.703 秒排空。快照中的独立进程组 sleep 已结束，轮次 interrupted、会话 idle。调用 8 在同一会话续写成功，exit 0。
- 调用 9：后台 `sleep 20` 未打断；从后台工具调用到排空 23.361 秒，CLI exit 0，轮次 succeeded、会话 idle。探针曾观察到 sleep 存活，随后自然结束，没有发取消或收尾信号。
- 调用 10：前台持续输出时发 SIGINT；收到两个 user 事件和 `error_during_execution` 取消 result，CLI exit 0，1.897 秒排空，轮次 interrupted、会话 idle。打断前观察到的 sleep 已结束。
- 此轮新增 4 次调用，累计 10/12。快照前已脱离父子链或无法排除提前脱链的后台程序，仍不能凭猜测证明停稳；已确认的快照进程会先收尾，并在事件中写明未确认原因。

## 第 3 轮：身份锚点与周期采样的中途版本

- 无界面，Haiku / low；沿用同一私有调用账，累计上限 16。原始事件见 `claude-interrupt-final2-*.json`。
- 调用 11：后台 `sleep 60` 的首个 result 后约 10 秒发 SIGINT；随后依次收到 `task_notification`、`task_updated`、`background_tasks_changed`，没有取消 result。CLI exit 0，打断后 1.402 秒排空；观察到的 sleep 已结束，轮次 interrupted、会话 idle。调用 12 在同一会话续写 succeeded，exit 0。
- 调用 13：后台 `sleep 20` 未打断；从后台工具调用到排空 23.044 秒，CLI exit 0，轮次 succeeded、会话 idle。观察到 sleep 存活并自然结束；未调用根进程强杀或后代收尾。
- 调用 14：前台持续输出时发 SIGINT；收到两个 user 事件及 `error_during_execution` result，CLI exit 0，1.981 秒排空，轮次 interrupted、会话 idle。
- 此轮新增 4 次调用，累计 14/16。周期采样只能记录见过的后代；在一个采样间隔内出生并脱离已知父子链的进程可能漏掉。

## 第 3 轮：最终版本复验

- 调用 15：后台 `sleep 60` 首个 result 约 10 秒后发 SIGINT；CLI exit 0，1.486 秒排空，已观察到的 sleep 消失，轮次 interrupted、会话 idle。
- 调用 16：同一会话续写运行后台 `sleep 20`，未打断。CLI 报告任务启动、约 20 秒后完成并 exit 0；轮次 succeeded、会话 idle。连接器未执行根进程强杀或后代收尾。从后台工具调用到排空 22.894 秒。原始事件和连接器记录在 `claude-interrupt-final3-background.json` 的 `continuation`。
- 本次探针退出码 1：续写开始时 CLI 先发出了上一轮的成功 result，探针误把它当作本轮后台命令的 result，提前采样，未捕获本轮 sleep 的 PID。上述自然结束事实来自任务启动、完成及 exit 0 原始事件，并非本机 sleep PID 观察；已修正探针等待本轮后台 Bash 后的 result，未再调用模型。
- 本轮共新增 6 次调用，累计 16/16。前台对照（调用 14）发生在补齐后代 PID 复用身份记录之前；最终版前台场景未另行调用。
- 调用 15、16 后，smoke 发现 ACP 继承的旧收尾路径需要兼容保护，遂在 `_kill` 中增加仅适用于 ACP 的分支。复核又补了进程表缺项时的身份查询和未知错误码保护，防止把无法查证误当作已退出。额度已用完，这些改动后的提交未再运行真 CLI；相关分支由合成进程回归验证。

## 第 4 轮：最终版本复验

- 无界面，Haiku / low；沿用私有调用账，累计上限 18。经过过滤的事件及进程快照见 `claude-interrupt-final4-background.json`。
- 调用 17：后台 `sleep 60`，本轮 Bash 工具调用及对应工具结果后的首个 result 约 10 秒后发 SIGINT。之后收到 `task_notification`、`task_updated`、`background_tasks_changed`，没有取消 result；CLI exit 0，打断后 1.452 秒排空。记录的 sleep PID 89106 已结束；执行后代收尾，轮次 interrupted、会话 idle。
- 调用 18：同一会话后台 `sleep 20`，未打断；CLI exit 0，轮次 succeeded、会话 idle。本轮 sleep PID 89365 曾存活，距 Bash 工具调用 23.059 秒后排空时已结束；没有触发根进程强杀或后代收尾，符合自然结束。
- 第 18 次先收到上一轮 success result；探针等待本轮后台 Bash、相同 tool-use ID 的工具结果及其后的 result，才记录本轮进程。两次调用结束后，本轮记录的 claude 和 sleep 均无残留；其他会话的既有 claude 进程未动。累计 18/18。
