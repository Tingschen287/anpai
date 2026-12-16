# 安排 Mac 外壳

macOS 15 原生 SwiftUI 外壳。项目与节点只经 n075 的 Unix socket 读取服务取得；界面偏好只存本机。

## M3 事件界面接线

- `ConversationModel` 使用现有 `APIStream`：快照的 `objects.events` 是该水位的完整授权事件集；`event.received` 按事件 ID 整条替换。M3 服务须在快照中提供 events；旧快照不含该字段时仍能解码。
- `APIClient.actionInvocations(eventID:after:limit:)` 读取 `/v1/action-invocations` 的分页历史；`EventModel` 对仅有正向关联的旧动作回退读取 `/v1/actions/{id}`。原文和草稿通过 `/v1/content/{sha256}` 读取，须返回相同引用和 `text/plain`，并由服务先完成过滤与对象授权。
- 去向只显示 Event.route 和 links 中现有的 bot、会话、消息、动作及决定；决定也可通过 `event_id` 反查。外部动作只有 `shadow=true, executed=false` 时才作为只读草稿显示，界面不提供直接发送。
- 待 owner 确认：额度配置及熔断恢复、监听规则的群/类型/优先级、分诊模型与失败重试、来源上下文与 thread 额度映射。界面不推断这些值，也不自动重试失败的分诊。

## M1 App 打包

在仓库根目录执行（量仓须为下文规定的固定提交）：

```bash
export ANPAI_LIANG_PATH=/path/to/liang
export ANPAI_SWIFT_SCRATCH=/path/to/prefetched-swift-cache
scripts/package/build-app.sh
# 无界面检查：包结构、签名、Info.plist、服务状态和数据重启
tests/package/check-app.sh
```

打包前将 `ANPAI_SWIFT_SCRATCH` 指向预取的离线 Swift 缓存，脚本设了 `GIT_ALLOW_PROTOCOL=file`，缺少缓存时会因无法从 GitHub 拉依赖而失败。

脚本先构建 Swift release，打包窗口、`core/`、运行所需契约、账本 schema 和
`bin/anpai`，默认用 `codesign -s -` 做 ad-hoc 签名。也可向构建脚本传入以
`/Anpai.app` 结尾的输出路径。交付包内的命令位于
`Anpai.app/Contents/Resources/bin/anpai`。无界面检查只运行包内的服务启动入口，
使用独立临时数据目录和端口，不运行 App 的图形界面；它不能代替 owner 的窗口试用。

App 自动启动本机服务；数据默认放在 `~/Library/Application Support/Anpai`，
HTTP 和 WebSocket 只监听 `127.0.0.1:18761`。再次打开时复用持有同一数据目录锁、
且能通过该目录令牌认证的服务；退出时只停止本 App 拉起的进程。`ANPAI_DATA_DIR`、
`ANPAI_API_PORT` 可供隔离测试，运行目录默认是数据目录下的 `run/`。从终端直接使用
打包命令默认使用同一数据目录；非默认数据目录设置 `ANPAI_DATA_DIR`，
非默认端口设置 `ANPAI_BASE_URL`。

已知限制：M1 不内嵌 Python。运行账户必须有 `~/.local/bin/python3.12`；应用的
`Info.plist` 记录这个位置，找不到时窗口显示错误。打包只使用本机架构的 Swift
release 产物。项目、节点栏仍使用旧读取服务；M1 API 的对话栏使用本机 API。

本机人类证明桥验证内核提供的对端系统用户和运行中代码的签名。启动入口先验包，
并要求签名标识与 Info.plist 的 Bundle ID 一致。ad-hoc 开发包将 Bundle ID 和
该版本的 cdhash 固定给桥；重新打包后要启动对应版本的服务。这个开发身份不能隔离
同一系统用户下的恶意进程。

正式版可通过 `ANPAI_SIGN_IDENTITY` 指定本机 Developer ID Application 签名身份。
有 Team ID 的签名走 Apple 签名锚、Team ID 和 Bundle ID 校验，绝不退回 ad-hoc 路径；
分发前还须公证和验签。不要把证书私钥或个人机器路径提交到仓库。

## 构建与运行

依赖量仓的本机 clone（详见下文「依赖量仓与离线构建」，提交由
`scripts/check-liang.sh` 校验固定提交和构建文件）。然后：

```bash
cd mac
export ANPAI_LIANG_PATH=/path/to/liang  # 并排存放时可省略
scripts/check-liang.sh
swift build --disable-automatic-resolution --disable-keychain --disable-netrc
.build/debug/Anpai
```

量仓并排放在同一上层目录时（`…/上层/liang` 与 `…/上层/anpai`）不用设环境变量，
约定相对路径 `../../liang` 直接生效。

先启动读取服务（在安排仓根目录）：

```bash
python3.12 svc/read_service.py serve \
  --socket /tmp/anpai-read-$UID.sock \
  --projectctl /path/to/project-control/projectctl.py
```

默认项目为当前用户 `~/ai/00.projects/infra-visible-agent-orchestration`。可用环境变量覆盖：
`ANPAI_READ_SOCKET` 与 `ANPAI_PROJECT`。读取服务未启动时，外壳明确显示错误，不使用合成项目数据。

## 测试与截图

本机 CLT 26.3 的测试需要：

```bash
F=/Library/Developer/CommandLineTools/Library/Developer/Frameworks
swift test --disable-automatic-resolution --disable-keychain --disable-netrc --disable-prefetching \
  -Xswiftc -F -Xswiftc "$F" \
  -Xswiftc -Xfrontend -Xswiftc -disable-cross-import-overlays \
  -Xlinker -F -Xlinker "$F" -Xlinker -rpath -Xlinker "$F"
```

`swift test` 默认不显示窗口（真实 NSWindow 的测试会跳过）；`ANPAI_WINDOW_TESTS=1 swift test` 只在里程碑验收时手动跑，两次间隔至少 10 分钟。

合并前在本机运行 `scripts/checks/local-ci.sh <PR号|提交SHA> /private/tmp/project-copy`，只对已审阅、可信的提交运行。第二个参数是 `/tmp` 下的项目隔离副本，准备方法见 [`docs/projectctl-migration.md`](../docs/projectctl-migration.md)。
脚本在临时工作树安装开发依赖，并执行 `scripts/checks/smoke.sh` 中列出的无窗口 Swift 测试类。
日志保存在 `~/ai/tmp/local-ci/<SHA>.log`。用 SHA 运行时先推送该提交，脚本会把结果写到该提交的 `local/smoke` 状态。
合并前在 PR 页面确认当前 head 的 `local/smoke` 为绿色。PR 更新后要重新运行。

测试用 Swift Testing（本机没有 XCTest 可跑）。除布局、偏好、额度交互、对比度外，
`SourceBoundaryTests` 会扫描 `Sources/`：不许出现网络 API 与项目事实文件名；钥匙串
接口不允许出现在任何外壳源码中；只有内嵌的 LiangCore 按量 App 相同规则读取。

布局截图不读项目服务，使用 n078 自带的合成额度夹具：

```bash
ANPAI_RENDER=/tmp/anpai-shots .build/debug/Anpai
```

输出浅色/深色两套：窄（1100×700，窗口最小尺寸）、1440×900、宽（2000×1100）外壳，
悬停圆环（只亮圆环自己的方块；一行额度是系统 tooltip，位图画不出 tooltip 窗口，
文字打印在日志 `tooltip ring-…` 行）、点开卡片（贴着圆环打开）、窄窗口下最低处的公司
卡片、窄与宽两种完整看板、数字模式与设置；另有 1440 四栏图和主题色（橙）生效图。
正常启动永远不启用这套合成夹具。

外壳的间距与尺寸都来自 `Sources/AnpaiShell/Metrics.swift`：4pt 栅格的 `Space`，和
`Metrics`（各栏标题行 48、侧栏 56、侧栏控件 32 见方、圆环 24、列表行 40、图标 28 等），
`MetricsTests` 检查它们都是 4 的倍数；`InteractionTests` 检查侧栏控件同尺寸同中线、
各栏标题行同一中线、主管行与「要你定」同一左边缘、悬停圆环不在侧栏外画任何东西、
卡片贴圆环打开、窄窗口完整看板的返回/时间范围/数据时间/刷新互不重叠且返回按钮可关闭。

额度证据截图通过 `QuotaModel(providers:sourceIDs:snapshots:now:)` 注入离线夹具：
临时目录里的本地 JSON 文件当接口、固定的合成账号、本地 JSONL 当历史；网络、CLI、
RPC 和钥匙串均为替身。刷新、归属、快照和历史都由量的共享模型处理。夹具自建来源，
不是生产来源阵容的离线集成；后者需要量的 `ProviderFactory` 增加注入参数。Grok、Kimi、Antigravity、OpenCode、公司有数字与
历史，Claude 和 Codex 没有来源，圆环保持未知。

```bash
ANPAI_RENDER_QUOTA=/tmp/anpai-quota .build/debug/Anpai
ANPAI_QUOTA_UNKNOWN=1 ANPAI_RENDER_QUOTA=/tmp/anpai-quota-unknown .build/debug/Anpai
```

看板截图先 `showYear()` 读近一年再画，落在「加载完成」状态；看板在 2000×1100、
1440×900、1100×700 各画浅色深色。`owner-compare-shell-1440.png` 复现 owner 真机那一帧：
读取服务没起（不存在的 socket，`service_unavailable`）、悬停 Claude 圆环。

要多验证一次真实读取链路，先启动上面的读取服务，再：

```bash
ANPAI_RENDER_LIVE=/tmp/anpai-live .build/debug/Anpai
```

它经 socket 读一次项目和 `node_directory`，额度经内嵌量模块按量 App 同一规则
读本机钥匙串，快照单独保存在 `~/Library/Application Support/Anpai/quota-snapshots.json`，打印
`live read: error=... nodes=... graphRevision=...`，画出 `live-read-service-1440.png`
后退出。服务没起时会打印 `error=service_unavailable`。正常启动时额度先刷新一次，
之后每轮结束再等 180 秒刷新；多次打开窗口不会叠加轮询。安排与量 App 的快照互相独立。

## 依赖量仓与离线构建

`Package.swift` 不写绝对路径：量仓位置按 `ANPAI_LIANG_PATH` 环境变量、再按
约定相对路径 `../../liang`（两个仓库并排放在同一上层目录的布局）解析；
环境变量的相对路径以 `mac/` 为基准。`Package.swift` 只选择路径，不校验版本；
每次构建或测试前必须运行 `scripts/check-liang.sh`。脚本要求量仓 HEAD **恰好**为
`2cfab39c1e47f57ed18d75abbb5d95caa44e07e4`（量仓 PR #5 的合并提交：
降低 JWIPC 查询频率并共享 429 退避，退避期限落盘与清理收成原子事务），并拒绝包清单和
源码目录中的未提交或未跟踪改动；其他提交（包括后代提交）不通过。

列表头的搜索和「添加 bot」尚未实现，暂时隐藏，标题行仍保持 48pt；实现后再放回。

离线机器构建步骤：

1. 在联网机器上获取量仓 main 的合并提交，并以 `git checkout --detach 2cfab39c1e47f57ed18d75abbb5d95caa44e07e4` 检出；保留 `.git` 供校验；安排仓及
   其 `mac/Package.resolved` 保持同一版本。
2. 使用相同架构和 Swift 工具链，在联网机器上设置 `ANPAI_LIANG_PATH`，进入
   `mac/` 校验后执行 `swift package --disable-keychain --disable-netrc resolve`，
   再构建一次以预备所有锁定依赖和构建产物。
3. 将两个仓库、锁文件和完整 `mac/.build` 一起带到离线机器。重新设置量仓路径，
   运行校验脚本；首次迁移后运行
   `swift package --disable-automatic-resolution --disable-keychain --disable-netrc clean`
   清除引用旧路径的编译缓存，再运行上面的构建命令；测试同样禁用自动解析与
   凭据查找。缺少缓存时先补齐，不改变锁文件。此准备方法仍需在干净离线环境完整验证。
