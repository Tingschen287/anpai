# 安排 Mac 外壳

macOS 15 原生 SwiftUI 外壳。项目与节点只经 n075 的 Unix socket 读取服务取得；界面偏好只存本机。

## 构建与运行

依赖量仓本机 clone；路径、固定提交和离线准备方法见下。然后：

```bash
cd mac
export ANPAI_LIANG_PATH=/path/to/liang  # 并排存放时可省略
scripts/check-liang.sh
swift build --disable-automatic-resolution --disable-keychain --disable-netrc
.build/debug/Anpai
```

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
swift test -Xswiftc -F -Xswiftc "$F" \
  -Xswiftc -Xfrontend -Xswiftc -disable-cross-import-overlays \
  -Xlinker -F -Xlinker "$F" -Xlinker -rpath -Xlinker "$F"
```

测试用 Swift Testing（本机没有 XCTest 可跑）。除布局、偏好、额度交互、对比度外，
`SourceBoundaryTests` 会扫描 `Sources/`：不许出现网络 API、钥匙串、项目事实文件名。

布局截图不读项目服务，使用 n078 自带的合成额度夹具：

```bash
ANPAI_RENDER=/tmp/anpai-shots .build/debug/Anpai
```

输出 1440×900、2000×1100 的浅色/深色外壳，1440 手动开上下文栏的四栏图、主题色（橙）
生效图、悬停、卡片、完整看板与设置（浅色深色）。正常启动永远不启用这套合成夹具。

额度证据走 `LiveQuotaModel` 读一份快照文件，不读钥匙串。不设 `ANPAI_QUOTA_SNAPSHOT`
时，下面这条会写一份夹具再画：Grok、Kimi、Antigravity、OpenCode、公司有数字，
Claude 和 Codex 没有快照，圆环保持未知。

```bash
ANPAI_RENDER_QUOTA=/tmp/anpai-quota .build/debug/Anpai
ANPAI_QUOTA_UNKNOWN=1 ANPAI_RENDER_QUOTA=/tmp/anpai-quota-unknown .build/debug/Anpai
```

要多验证一次真实读取链路，先启动上面的读取服务，再：

```bash
ANPAI_RENDER_LIVE=/tmp/anpai-live .build/debug/Anpai
```

它经 socket 读一次项目和 `node_directory`，额度用本机 `~/.liang/quota-snapshots.json`
（可用 `ANPAI_QUOTA_SNAPSHOT` 改指到别的文件，不读钥匙串），
打印 `live read: error=... nodes=... graphRevision=...`，画出 `live-read-service-1440.png` 后退出。
服务没起时会打印 `error=service_unavailable`。正常启动同样走这份快照，不用合成夹具。

## 依赖量仓与离线构建

`Package.swift` 从 `ANPAI_LIANG_PATH` 或默认相对路径 `../../liang` 定位量仓；
环境变量的相对路径以 `mac/` 为基准。每次构建或测试前运行
`scripts/check-liang.sh`，它要求 HEAD 恰好是
`98e62e9fdf671ae251f9a943dcecf5717ca0fc76`，并拒绝包清单和源码目录的未提交或
未跟踪改动。其他提交（包括后代）不通过。清单本身只选择路径，不校验版本。

离线准备：

1. 在联网机器上把量仓检出到上述固定提交，保留 `.git` 供校验；保留本仓
   `mac/Package.resolved`。
2. 使用相同架构和 Swift 工具链，在联网机器上设置 `ANPAI_LIANG_PATH`，进入
   `mac/` 校验后执行 `swift package --disable-keychain --disable-netrc resolve`，
   再构建一次以预备所有锁定依赖和构建产物。
3. 将两个仓库、锁文件和完整 `mac/.build` 一起带到离线机器。重新设置量仓路径，
   运行校验脚本；首次迁移后运行
   `swift package --disable-automatic-resolution --disable-keychain --disable-netrc clean`
   清除引用旧路径的编译缓存，再运行上面的构建命令；测试同样禁用自动解析与
   凭据查找。缺少缓存时先补齐，不改变锁文件。此准备方法仍需在干净离线环境完整验证。
