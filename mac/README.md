# 安排 Mac 外壳

macOS 15 原生 SwiftUI 外壳。项目与节点只经 n075 的 Unix socket 读取服务取得；界面偏好只存本机。

## 构建与运行

依赖量仓本机 clone（`/Users/joy/ai/05.code/github/Tingschen287/liang`，提交 `8a224dd`，含非敏感额度快照）。然后：

```bash
cd mac
swift build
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

要多验证一次真实读取链路，先启动上面的读取服务，再：

```bash
ANPAI_RENDER_LIVE=/tmp/anpai-live .build/debug/Anpai
```

它经 socket 读一次项目和节点，额度用本机 `~/.liang/quota-snapshots.json`（不读钥匙串），
打印 `live read: error=... nodes=... graphRevision=...`，画出 `live-read-service-1440.png` 后退出。
服务没起时会打印 `error=service_unavailable`。正常启动同样走这份快照，不用合成夹具。
