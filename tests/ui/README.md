# 里程碑单窗口验收

此测试只在里程碑验收时由人手动运行，不属于 smoke 或 CI。它启动一次 App，在同一个窗口完成全部可执行步骤，最后正常退出；不会重开 App。数据、端口和工作目录均为 `/private/tmp` 下的一次性夹具。服务使用 `--test-config` 和 `ANPAI_TEST_MODE=1`；测试主管、执行者和验收者只用 `fake`，真实 Claude 命令被替换成不存在的路径。App 也带测试标记：如果隔离服务未就绪，App 自己尝试启动的普通服务会拒绝启动。额度和项目读取使用已有的隔离夹具。

## 首次授权

在仓库根目录先创建本机 UI 测试专用的签名身份：

```sh
bash tests/ui/make-signing-identity.sh
```

脚本会将自签名身份导入登录钥匙串，只允许 `codesign` 使用私钥，并仅为代码签名信任证书。系统会要求确认；身份已存在时不会重复创建。证书有效期为 10 年；到期或信任设置不完整时，先按下方命令删除身份，再重新创建并授权。然后执行：

```sh
~/.local/bin/python3.12 tests/ui/run.py --check
```

首次检查会编译并签名 `tests/ui/bin/AnpaiAX`。如果提示未授权，在「系统设置 → 隐私与安全性 → 辅助功能」点击加号，选择并启用该文件，再运行一次检查。可在 Finder 用「前往文件夹」定位 `仓库路径/tests/ui/bin/AnpaiAX`。检查只查询权限，不弹出授权请求。若输出显示「已回退」，请给启动它的终端或负责程序授权；否则请核对授权列表中的文件路径。

同一工作树保留同一签名身份时，源码更新会自动重编，授权不需重做。旧的临时签名或更换、删除后重建证书，会改变身份要求；这种情况下需移除旧授权并添加新文件。不要为了重编而删除签名身份。`.sha256` 文件记录源码和脱敏规则的哈希、身份名、标识及证书指纹，用于判断是否需要重编。

需要核对时执行：

```sh
codesign -dr - tests/ui/bin/AnpaiAX
```

输出应包含固定标识 `app.anpai.ui.ax` 和证书要求，而非仅有随构建变化的临时签名要求。身份不再需要时，可删除身份及其用户信任设置：

```sh
security delete-identity -t -c 'Anpai UI Test Signing (local)'
```

本轮以脱敏元素树留证。即使已授予屏幕录制权限，脚本也不截屏或保存窗口图像。

## 运行

准备好固定提交的量仓并完成辅助功能授权后，在仓库根目录执行：

```sh
ANPAI_LIANG_PATH=/path/to/liang-pin ~/.local/bin/python3.12 tests/ui/run.py --milestone
```

脚本先拒绝 CI 和已运行的 Anpai App，然后持锁检查冷却时间，构建临时签名包，启动独立 E1 服务并确认控制口，最后只启动一次 App。辅助程序只绑定同一启动器创建的临时包和进程，每个读取或操作的 AX 元素都核对 PID。测试过程中可重启隔离服务。

结果写入 `tests/ui/results/LAST-RUN.md`。每步失败会在恢复界面前保存 `<run>-<step>-ax.json` 和 `<run>-<step>-service.log`，文件名写在「失败现场」列。AX 文件保存父节点、固定枚举内的角色、符合格式的控件标识、启用状态和焦点。未知角色记为 `other`，未知标识只留占位符和长度，标题、描述和值只留长度。文本比对在辅助程序内完成，只返回是否匹配。服务日志仅保留已知结构、错误类型和 fake 审计事件。返回码 0 表示已执行的步骤没有失败。「部分通过」和「未执行」仍需人工审阅。

冷却从 **App 退出时**开始，至少 10 分钟；未到时间拒绝运行。工作区的 `tests/ui/.state/` 和本机用户专用 `/private/tmp/anpai-ui-automation-<uid>/` 都记录时间，本机不同工作树共享锁和冷却记录。不要删除记录、改系统时钟或换工作区来绕过限制。建包和验签发生在记录启动之前，此时失败不会计入冷却。从记录启动到确认 App 退出之间，如果脚本中断，记录会保留为未完成状态并拒绝重跑；确认没有 Anpai App 窗口和进程后执行：

```sh
~/.local/bin/python3.12 tests/ui/run.py --recover-after-crash
```

恢复命令只从当前时刻重新开始计时，不启动 App；再等待至少 10 分钟才能运行。机器重启或临时目录清理后仍用同一个工作区中的记录。

每个步骤都准备自己的前置条件。冒充答复步骤独立建立一条待答复决定。签名答复和续接都先按标识或精确标题定位提交后出现的弹层，再在该弹层里找确认按钮。恢复只使用已知弹层的取消或关闭控件，原生确认框使用其 AX 取消按钮引用。找不到控件时留现场。

打断前，脚本用服务记录核对本轮会话和活动回合，并要求当前窗口的打断按钮提供 `conversation-stop-<session id>-<turn id>`。标识不匹配时，打断和需要确认活动回合的重启步骤会停止。

绑定时用内核记录的进程启动时间核对同一 PID 是否仍指向本轮进程。进程启动时间读不到时拒绝绑定，阶段码为 `PROCESS_START_TIME_UNAVAILABLE`。启动时间变化时拒绝绑定，阶段码为 `PROCESS_START_TIME_MISMATCH`。绑定失败时，查看结果中 setup 行「启动诊断」里的阶段码。

## 无界面检查

```sh
PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/python3.12 tests/ui/checks.py
```

检查安全门、控件标识、步骤依赖、报告格式及脱敏，并验证跨 PID 元素拒绝、已知弹层恢复和打断归属。E1 检查覆盖 fake 对话、回合工具事件、服务重启、派活、额度换人、交回、验收，以及主管发问后不阻塞、答复在新一轮送达。准备好 AnpaiAX 后，检查还会验证独立启动和回退启动都能应答 `trusted`。测试只运行辅助程序和隔离 E1 服务，需要本机 loopback 权限。文件名避开仓库自动测试的 `test*.py` 发现规则。

默认还会用最小签名包走一遍里程碑的验签逻辑。它验证允许生成 Python 字节码时签名包仍可通过严格验签，并检查验签失败时是否报告受影响的资源。这个夹具无需构建 Swift。

注意：现有 `mac/Tests/AnpaiShellTests/InteractionTests.swift` 会在 `swift test` 中显示合成 `NSWindow`，不属于无界面检查。开发期间不要反复运行它；也不要用其他测试绕过单窗口和冷却规则。

## 控件标识

`<id>` 是对应对象的服务端 ID，`<sha256>` 是引用内容的完整哈希；`<n>` 从 0 开始。执行者的序号随当前顺序变化。

| 标识 | 控件 |
|---|---|
| `lead-main`、`lead-<id>`、`decisions` | 主管／bot 列表和要你定 |
| `shell-snapshot-failures` | 快照条目读取失败数 |
| `conversation-resume`、`conversation-confirm-resume`、`conversation-start` | 续接、确认续接和启动会话 |
| `conversation-input`、`conversation-stop-<session id>-<turn id>`、`conversation-send` | 输入、打断和发送 |
| `conversation-retry-body-<id>`、`conversation-stream-gap-<seq>` | 重试单条正文、实时更新缺失标记（`<seq>` 为事件序号） |
| `conversation-history-failures` | 消息元数据读取失败数 |
| `decisions-tab-open`、`decisions-tab-settled` | 要你定的「待定」「已定」页签 |
| `decision-<id>-option-<n>`、`decision-<id>-submit` | 选项；按所选提交（或「知道了」），不再弹确认框 |
| `bot-search`、`bot-add`、`bot-edit` | 搜索、招人、修改 bot |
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
| M1 试用 4 | fake 经真实 `anpai ask` 发问后本轮即结束，旧 `wait` 被拒；窗口签名确认 B 后作为新消息在下一轮送达，并从两轮工具事件分别核对 | 需要已签名 App 的真实身份桥。 |
| M1 试用 5 | 流式时停止、显示非成功、迟到内容不混入下一轮 | 只覆盖 fake。 |
| M1 试用 6 | 外来工具结果与正文作为文字显示，决定数不变 | 不证明外链未请求或页面脚本未运行。 |
| M1 试用 7 | 假证明被拒、窗口签名答复、再次答复冲突 | 需要窗口辅助功能授权。 |
| M1 试用 8 | 窗口不关闭，重启服务后续接；再触发新建会话 | 不能代替退出并重开 App；fake 不验证真实上下文。 |
| M2 19 | 对话栏新建主管、执行、验收 bot，记录第二次点击并核对去重。编辑前实际运行一轮，编辑及服务重启后核对原会话绑定、版本和配置。验证未注册执行者保存被拒且原因可见 | 合入 PR #83 前，服务会接受未注册的执行者，脚本会报产品失败。退出再打开 App 由 owner 试用。 |
| M2 20 | 窗口里的 fake 主管派改动活、只查活。逐项核对状态列、执行者、额度错误、交回、证据、本人要求返工与本人通过、验收返工和通过记录 | 活详情可查看验收记录，待验收时由本人按「通过」「要求返工」并经确认后提交，取消不留记录，结论记为 owner。界面没有收尾入口，结案仍由主管会话办理。夹具由 fake bot 对话写入记录，当前不重做返工、演练 unknown 或重开 App。 |

「员工」、bot 表单标题与保存错误、看板标题和状态列、活详情状态及执行和验收行缺标识，暂按界面标题或文本匹配。原生弹层中的确认、类型选项优先用标识，必要时按标题找。

历史预检见 [results/PREFLIGHT.md](results/PREFLIGHT.md)。

## 已知局限

- 不校验启动端和包的代码签名身份，因为同用户伪造的仿包超出本测试的威胁模型。
- 不消除重查启动时间与 AX 调用之间进程换代的极短窗口。

## 亲手试用（不驱动窗口）

里程碑脚本自己走完步骤就退出，不能用来手点。要亲手试体验和动效时用这个启动器：它持同一把锁、守同一个 10 分钟冷却，建同样的临时签名包和隔离 E1 服务，只启动一次 App，然后阻塞到窗口退出。

```sh
ANPAI_LIANG_PATH=/path/to/liang-pin ~/.local/bin/python3.12 tests/ui/hand.py
```

灌入的合成数据（全部是假数据）：主管 1 位 + 执行 2 位；3 个会话（29 轮长会话，含标题、列表、代码块、表格、长链接、中英混排、emoji、工具步骤折叠行，其中 1 轮已停止，账本记了用时；一个约 110 秒的流式会话；一个空会话）；要你定 3 条（待定 2、已定 1）；事件 3 条（2 条已分诊、1 条未分诊）；活 2 件（进行中 1、待验收 1，后者在等待中且尚无验收记录）。App 用 `open -g -n` 启动，请求不置前。对话气泡目前不显示用时。

窗口退出后自动停服务、从退出时刻起记 10 分钟冷却、清理 `/private/tmp` 夹具。只有在确认本轮 App 已经退出之后才会停服务和清夹具；App 还在跑、或进程状态查不出来时，夹具和服务都保留，冷却记录保持未完成。信号从启动一开始就接管，启动期间按 Ctrl-C 或收到 SIGTERM 时，会先找到并请本轮 App 正常退出，再收尾。也可以在另一个终端执行：

```sh
~/.local/bin/python3.12 tests/ui/hand.py --stop
```

`--stop` 发出退出请求后最多等 30 秒，轮询确认本轮 App 进程真的没了才报「已退出」（退出码 0）。窗口被弹层或未保存提示挡住、30 秒后仍在跑时，它不会谎报成功，而是打印「App 没有退出：可能有弹窗或未保存提示挡着。请关掉弹窗后重试，或确认后运行 `hand.py --stop --force`」并以非零退出码结束，方便脚本和排队的测试立刻看出这一轮没结束。

确认这一轮可以放弃时，用强制结束：

```sh
~/.local/bin/python3.12 tests/ui/hand.py --stop --force
```

它只对本轮启动器自己记录的那个 App 进程发信号：启动时就记下 PID、可执行路径和内核记录的进程启动时间（`proc_pidinfo` 的 `pbi_start_tvsec`/`pbi_start_tvusec`），每次发信号（SIGTERM 和 SIGKILL 各一次）之前都立刻重新核对这三项，并且用一个 `kqueue` 的 `EVFILT_PROC`/`NOTE_EXIT` 盯住原进程——knote 绑的是进程对象而不是号码，原进程一退出它就触发，即使 PID 已被别的进程接手。核对不上或读不出来就报「身份变了，未发信号」并以非零退出码结束，绝不按进程名清理，也不碰进程表里任何别的进程。先 SIGTERM，5 秒后仍不退出再 SIGKILL。信号发完之后仍由前台启动器照常停服务、记冷却、清夹具。状态查不清（读不到进程路径或启动时间、状态文件里的路径不在本轮临时包里、没有记录启动时间）时一律不发任何信号，退出码非零。`--force` 只能和 `--stop` 一起用。记录的 PID 已不在、但本轮临时包里还有别的进程在跑时，`--stop` 不报「已退出」，也不发信号。剩余风险：最后一次核验与 `kill()` 之间仍有极短的窗口，理论上原进程恰好在这之间退出且 PID 立刻被复用；窗口已缩到一次系统调用量级，无法用 `kill()` 本身消除。

无窗口自测：只建夹具和服务、打印灌了什么，不启动 App，不写冷却记录。

```sh
ANPAI_LIANG_PATH=/path/to/liang-pin PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/python3.12 tests/ui/hand.py --seed-only --dry-run
```

手点窗口的帧记录写在本轮夹具的 `frames.jsonl`，不会碰里程碑的 `tests/ui/results/LAST-FRAMES.jsonl`（App 启动时会清空帧记录）。查不到进程状态（`lsappinfo`、`ps` 或内核读进程路径失败）时一律拒绝启动，`--stop` 和 `--stop --force` 在状态不明时都不发任何信号。无窗口自测失败时，服务日志留在本轮自己的私有临时文件里，不覆盖固定路径。

启动器的无窗口自检（不建包、不起服务、不开窗）：

```sh
PYTHONDONTWRITEBYTECODE=1 ~/.local/bin/python3.12 tests/ui/hand_checks.py
```

它和 `run.py` 共用工作区 `.state` 与本机共享冷却记录，两者不能同时跑。进程被强杀但窗口确认已关掉时，用 `run.py --recover-after-crash` 从当前时刻重新计时。
