# Claude Code 打断探针

- 无界面，CLI 2.1.322，Sonnet / low，隔离临时工作目录。调用账使用独立私有文件；此目录只保存过滤后的账和事件。每个 JSON 保留按到达顺序记录的 CLI stdout 事件，时间相对 SIGINT。
- 调用 1：后台 Bash `sleep 60` 发出 tool_use、tool_result、正文及成功 result；10 秒后 SIGINT。此后只有 task_notification、task_updated、background_tasks_changed，没有取消 result；CLI exit 0，约 1.002 秒排空，旧连接器判 unknown。
- 调用 2：首次前台文字输出对照过快，SIGINT 后收到成功 result，exit 0，旧连接器判 unknown。该记录保留，不当成取消回执。
- 调用 3：改用前台持续输出命令；SIGINT 后收到两个 user 事件及 error_during_execution result，exit 0，约 0.999 秒排空，旧连接器判 interrupted。
- 调用 4：修复后重复调用 1，SIGINT 后同样只有三个 system 任务事件，没有取消 result；exit 0，约 1.128 秒排空，轮次 interrupted、会话 idle。调用 5 在同一原生会话续写成功。调用 6 的前台对照取得 error_during_execution，exit 0，轮次 interrupted。
- 调用 4 的进程树显示后台 shell 和 sleep 有独立进程组；已观察的进程均已退出。此发现后增加了派生组、PID 和原系统会话核查；受 6 次预算限制，这些附加核查使用独立进程组及迟生子进程假夹具验证，没有再次调用真模型。
- 另用假 CLI 复现后台孙进程在打断前脱离进程树并另建会话：单次进程快照会漏掉它。当前只对可确认不会派生的简单 sleep 允许凭停进程结算；其他后台 Bash 保守保持 unknown，直到有更强的进程监管。该规则同样只经过假 CLI 验证。
