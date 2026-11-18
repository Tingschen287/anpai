# 里程碑单窗口验收

此测试只在里程碑验收时由人手动运行，不属于 smoke 或 CI。它启动一次 App，在同一个窗口完成全部可执行步骤，最后正常退出；不会重开 App。数据、端口和工作目录均为 `/private/tmp` 下的一次性夹具。服务使用 `--test-config` 和 `ANPAI_TEST_MODE=1`；唯一的测试主管只用 `fake`，真实 Claude 命令被替换成不存在的路径。App 也带测试标记：如果隔离服务未就绪，App 自己尝试启动的普通服务会拒绝启动。额度和项目读取使用已有的隔离夹具。

## 首次授权

在仓库根目录执行：

```sh
~/.local/bin/python3.12 tests/ui/run.py --check
```

脚本首次会编译并签名固定位置的 `tests/ui/bin/AnpaiAX`。检查只查询权限，不弹出系统授权请求。正常情况下，macOS 检查这个固定文件的辅助功能授权，从终端、tmux 或编辑器运行都用同一条授权。

如果提示未授权，在「系统设置 → 隐私与安全性 → 辅助功能」点击加号，选择这份 `AnpaiAX` 并启用。可在 Finder 用「前往文件夹」定位 `仓库路径/tests/ui/bin/AnpaiAX`。再次运行检查。若固定文件已启用仍未通过，而且输出显示「已回退」，请给启动它的终端或负责程序授权。若输出仍按固定文件检查，请核对授权列表对应的文件路径。

辅助工具源码更新时，脚本会拒绝覆盖原文件。删除 `tests/ui/bin` 后重新运行检查，并在必要时重新授权。

截图只针对本次测试的 App 窗口。测试前会无提示检查屏幕录制权限；需要截图时，可在「系统设置 → 隐私与安全性 → 屏幕录制」中启用 AnpaiAX。若系统另外列出截图调用程序，也需启用它。未授权或系统拒绝截图时，结果表会写明原因，不截取其他窗口或整个屏幕。

## 运行

准备好固定提交的量仓并完成辅助功能授权后，在仓库根目录执行：

```sh
ANPAI_LIANG_PATH=/path/to/liang-pin ~/.local/bin/python3.12 tests/ui/run.py --milestone
```

脚本先拒绝 CI 和已运行的 Anpai App，然后持锁检查冷却时间，构建临时签名包，启动独立 E1 服务并确认控制口，最后只启动一次 App。测试过程中仅重启隔离服务，不重启 App。测试结果写入 `tests/ui/results/LAST-RUN.md`，可用的窗口截图写入同目录。返回码 0 表示已执行的步骤没有失败；“部分通过”和“未执行”仍需人工审阅，不能当作完整验收通过。

冷却从 **App 退出时**开始，至少 10 分钟；未到时间拒绝运行。工作区的 `tests/ui/.state/` 和本机用户专用 `/private/tmp/anpai-ui-automation-<uid>/` 都记录时间，本机不同工作树共享锁和冷却记录。不要删除记录、改系统时钟或换工作区来绕过限制。建包和验签发生在记录启动之前，此时失败不会计入冷却。从记录启动到确认 App 退出之间，如果脚本中断，记录会保留为未完成状态并拒绝重跑；确认没有 Anpai App 窗口和进程后执行：

```sh
~/.local/bin/python3.12 tests/ui/run.py --recover-after-crash
```

恢复命令只从当前时刻重新开始计时，不启动 App；再等待至少 10 分钟才能运行。机器重启或临时目录清理后仍用同一个工作区中的记录。

## 无界面检查

```sh
PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/python3.12 tests/ui/checks.py
```

测试安全门、授权缺失时不启动、隔离环境和 E1 fake 对话及服务重启。用上面的命令准备好 AnpaiAX 后，检查还会验证独立启动和回退启动都能应答 `trusted`。它不启动 App；E1 检查需要本机 loopback 权限。文件名有意不用 `test*.py`，避免被仓库的自动测试发现机制收进 smoke。

默认还会用最小签名包走一遍里程碑的验签逻辑。它验证允许生成 Python 字节码时签名包仍可通过严格验签，并检查验签失败时是否报告受影响的资源。这个夹具无需构建 Swift。

注意：现有 `mac/Tests/AnpaiShellTests/InteractionTests.swift` 会在 `swift test` 中显示合成 `NSWindow`，不属于无界面检查。开发期间不要反复运行它；也不要用其他测试绕过单窗口和冷却规则。

## 控件标识

`<id>` 是对应对象的服务端 ID，`<sha256>` 是引用内容的完整哈希；`<n>` 从 0 开始。执行者的序号随当前顺序变化。

| 标识 | 控件 |
|---|---|
| `lead-main`、`lead-<id>`、`decisions` | 主管／bot 列表和要你定 |
| `shell-snapshot-failures` | 快照条目读取失败数 |
| `conversation-resume`、`conversation-confirm-resume`、`conversation-start` | 续接、确认续接和启动会话 |
| `conversation-input`、`conversation-stop`、`conversation-send` | 输入、打断和发送 |
| `conversation-retry-body-<id>`、`conversation-stream-gap-<seq>` | 重试单条正文、实时更新缺失标记（`<seq>` 为事件序号） |
| `conversation-history-failures` | 消息元数据读取失败数 |
| `decision-<id>-option-<n>`、`decision-<id>-submit`、`decision-confirm` | 选项、提交和确认答复 |
| `bot-search`、`bot-add`、`bot-edit` | 搜索、新建和修改 bot |
| `bot-name`、`bot-role`、`bot-studio`、`bot-brief` | bot 名称、类型、工作目录和说明 |
| `bot-role-lead`、`bot-role-worker`、`bot-role-reviewer`、`bot-role-<type>` | 类型选项；最后一项用于其他已有类型 |
| `bot-executor-<n>-cli`、`bot-executor-<n>-model`、`bot-executor-<n>-effort` | 执行者的 CLI、模型和思考程度 |
| `bot-executor-<n>-up`、`bot-executor-<n>-down`、`bot-executor-<n>-remove`、`bot-executor-add` | 调整执行者顺序、移除和添加 |
| `bot-cancel`、`bot-save` | 取消、保存或重试原请求 |
| `work-section`、`work-refresh`、`work-view-toggle` | 进入活与看板、刷新、切换看板和详情 |
| `work-task-failures` | 活列表读取失败数 |
| `work-task-<id>`、`work-card-<id>` | 活列表项、看板卡片 |
| `work-handoff-<run id>-<sha256>`、`work-review-<review id>-notes`、`work-evidence-<sha256>` | 打开交回、验收记录和证据 |
| `work-content-close` | 关闭内容窗口 |
| `event-section`、`event-title`、`event-list`、`event-empty` | 进入事件、标题、列表及空状态 |
| `event-<id>`、`event-<id>-source`、`event-<id>-sender`、`event-<id>-summary`、`event-<id>-time`、`event-<id>-status` | 事件行、来源、发送者、摘要、时间、处理状态 |
| `event-detail-<id>`、`event-detail-<id>-origin`、`event-detail-<id>-destination` | 事件详情、来源与去向分组 |
| `event-detail-<id>-group`、`event-detail-<id>-thread`、`event-detail-<id>-group-label`、`event-detail-<id>-thread-label` | 来源中的群与对话标识及其标题 |
| `event-detail-<id>-source`、`event-detail-<id>-sender`、`event-detail-<id>-summary`、`event-detail-<id>-time`、`event-detail-<id>-status`、`event-detail-<id>-reason`、`event-detail-<id>-raw`、`event-detail-<id>-route` | 详情里的来源、发送者、摘要、时间、状态、原因、原文和去向 |
| `event-<id>-link-<n>-bot`、`event-<id>-link-<n>-session`、`event-<id>-link-<n>-message` | 第 n 个关联的 bot、会话与消息 |
| `event-action-<id>-name`、`event-action-<id>-target`、`event-action-<id>-status`、`event-action-<id>-draft`、`event-action-<id>-error` | 动作名称、目标、状态、只读草稿及读取失败 |
| `event-decision-<id>`、`event-loading`、`event-raw-error`、`event-actions-error` | 进入对应决定、加载状态及读取失败 |

## 覆盖边界

| 内容 | 可自动检查 | 限制 |
|---|---|---|
| M1 试用 2 | 唯一 fake 主管可见 | E1 禁用默认主管播种，因此不能证明正式首次启动的默认主管。 |
| M1 试用 3 | 输入、分段、中文、emoji 和两轮输出 | fake 是固定脚本，不能证明模型记住上下文。 |
| M1 试用 4 | fake 经真实 `anpai ask/wait` 提问、窗口签名确认、wait 收到 B | 需要已签名 App 的真实身份桥。 |
| M1 试用 5 | 流式时停止、显示非成功、迟到内容不混入下一轮 | 只覆盖 fake。 |
| M1 试用 6 | 外来工具结果与正文作为文字显示，决定数不变 | 不证明外链未请求或页面脚本未运行。 |
| M1 试用 7 | 假证明被拒、窗口签名答复、再次答复冲突 | 需要窗口辅助功能授权。 |
| M1 试用 8 | 窗口不关闭，重启服务后续接；再触发新建会话 | 不能代替退出并重开 App；fake 不验证真实上下文。 |
| M2 19 | 进入员工栏 | 当前脚本尚未覆盖 bot 编辑器；新建、设置及重开持久化待验收。 |
| M2 20 | 无 | 当前脚本尚未覆盖活与看板；真实 Claude 验收另做。 |

本轮实际执行与截图情况见 [results/PREFLIGHT.md](results/PREFLIGHT.md)。
