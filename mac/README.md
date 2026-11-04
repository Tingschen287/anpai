# 安排 Mac 外壳

macOS 15 原生 SwiftUI 外壳。项目与节点只经 n075 的 Unix socket 读取服务取得；界面偏好只存本机。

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

测试用 Swift Testing（本机没有 XCTest 可跑）。除布局、偏好、额度交互、对比度外，
`SourceBoundaryTests` 会扫描 `Sources/`：不许出现网络 API 与项目事实文件名；钥匙串
接口不允许出现在任何外壳源码中；只有内嵌的 LiangCore 按量 App 相同规则读取。

布局截图不读项目服务，使用 n078 自带的合成额度夹具：

```bash
ANPAI_RENDER=/tmp/anpai-shots .build/debug/Anpai
```

输出 1440×900、2000×1100 的浅色/深色外壳，1440 手动开上下文栏的四栏图、主题色（橙）
生效图、悬停、卡片、完整看板与设置（浅色深色）。正常启动永远不启用这套合成夹具。

额度证据截图通过 `QuotaModel(providers:sourceIDs:snapshots:now:)` 注入离线夹具：
临时目录里的本地 JSON 文件当接口、固定的合成账号、本地 JSONL 当历史；网络、CLI、
RPC 和钥匙串均为替身。刷新、归属、快照和历史都由量的共享模型处理。夹具自建来源，
不是生产来源阵容的离线集成；后者需要量的 `ProviderFactory` 增加注入参数。Grok、Kimi、Antigravity、OpenCode、公司有数字与
历史，Claude 和 Codex 没有来源，圆环保持未知。

```bash
ANPAI_RENDER_QUOTA=/tmp/anpai-quota .build/debug/Anpai
ANPAI_QUOTA_UNKNOWN=1 ANPAI_RENDER_QUOTA=/tmp/anpai-quota-unknown .build/debug/Anpai
```

看板截图先 `showYear()` 读近一年再画，落在「加载完成」状态。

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
`7b0980694060bef25583f3fa01f87e7aa3210ab2`（量仓分支 `feat/anpai-unified-palette`：
配色统一到安排、完整看板原地返回、小圆环描边与 tooltip 文本，见量仓 PR），并拒绝包清单和
源码目录中的未提交或未跟踪改动；其他提交（包括后代提交）不通过。该分支合入量 main 后，
钉住的提交改为合并后的提交。

离线机器构建步骤：

1. 在联网机器上把量仓检出到上述完整提交，并保留 `.git` 供校验；安排仓及
   其 `mac/Package.resolved` 保持同一版本。
2. 使用相同架构和 Swift 工具链，在联网机器上设置 `ANPAI_LIANG_PATH`，进入
   `mac/` 校验后执行 `swift package --disable-keychain --disable-netrc resolve`，
   再构建一次以预备所有锁定依赖和构建产物。
3. 将两个仓库、锁文件和完整 `mac/.build` 一起带到离线机器。重新设置量仓路径，
   运行校验脚本；首次迁移后运行
   `swift package --disable-automatic-resolution --disable-keychain --disable-netrc clean`
   清除引用旧路径的编译缓存，再运行上面的构建命令；测试同样禁用自动解析与
   凭据查找。缺少缓存时先补齐，不改变锁文件。此准备方法仍需在干净离线环境完整验证。
