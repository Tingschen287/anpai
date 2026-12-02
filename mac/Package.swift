// swift-tools-version: 6.0
import Foundation
import PackageDescription

/// 量仓的位置（K1：不提交绝对 home 路径）。
///
/// SwiftPM 的清单沙箱不能访问文件系统，所以这里只做字符串选择，不验
/// 证路径存在；存在性由构建报错与 `scripts/check-liang.sh` 负责。
///
/// 解析顺序：
///   1. 环境变量 `ANPAI_LIANG_PATH`（相对路径以本包目录为准）；
///   2. 约定相对路径 `../../liang`（从本包目录出发，适合把两个仓库并排
///      放在同一个上层目录里的布局）。
///
/// 离线构建：见 mac/README.md「依赖量仓与离线构建」——量仓 checkout 到
/// scripts/check-liang.sh 校验的固定提交，`Package.resolved` 锁远端依赖。
/// 禁止自动解析不能代替预备全部依赖缓存，离线验证情况见 README。
let configuredLiangPath = ProcessInfo.processInfo.environment["ANPAI_LIANG_PATH"]
let liangPath = configuredLiangPath.flatMap { $0.isEmpty ? nil : $0 } ?? "../../liang"

let package = Package(
    name: "AnpaiMac",
    platforms: [.macOS(.v15)],
    products: [
        .library(name: "AnpaiShell", targets: ["AnpaiShell"]),
        .executable(name: "Anpai", targets: ["Anpai"]),
    ],
    dependencies: [
        // 量：本机 clone（位置见文件头 liangPath 的解析），提交由
        // scripts/check-liang.sh 校验。不用 git URL，构建时不拉仓。
        .package(name: "Liang", path: liangPath),
    ],
    targets: [
        .target(
            name: "AnpaiShell",
            dependencies: [
                .product(name: "LiangKit", package: "Liang"),
                .product(name: "LiangCore", package: "Liang"),
                .product(name: "LiangUI", package: "Liang"),
            ],
            path: "Sources/AnpaiShell"
        ),
        .executableTarget(
            name: "Anpai",
            dependencies: ["AnpaiShell",
                           .product(name: "LiangKit", package: "Liang"),
                           .product(name: "LiangCore", package: "Liang"),
                           .product(name: "LiangUI", package: "Liang")],
            path: "Sources/Anpai"
        ),
        .testTarget(
            name: "AnpaiShellTests",
            dependencies: ["Anpai", "AnpaiShell",
                           .product(name: "LiangKit", package: "Liang"),
                           .product(name: "LiangCore", package: "Liang"),
                           .product(name: "LiangUI", package: "Liang")],
            path: "Tests/AnpaiShellTests"
        ),
    ]
)
