// swift-tools-version: 6.0
import PackageDescription

let package = Package(
    name: "AnpaiMac",
    platforms: [.macOS(.v15)],
    products: [
        .library(name: "AnpaiShell", targets: ["AnpaiShell"]),
        .executable(name: "Anpai", targets: ["Anpai"]),
    ],
    dependencies: [
        // 量：本机 clone，离线构建。路径上的 HEAD 是 98e62e9，其中包含
        // 8a224dd 的「保留最后成功额度」。不改用 git URL，避免构建时再去拉仓。
        .package(path: "/Users/joy/ai/05.code/github/Tingschen287/liang"),
    ],
    targets: [
        .target(
            name: "AnpaiShell",
            dependencies: [
                .product(name: "LiangKit", package: "Liang"),
                .product(name: "LiangUI", package: "Liang"),
            ],
            path: "Sources/AnpaiShell"
        ),
        .executableTarget(
            name: "Anpai",
            dependencies: ["AnpaiShell"],
            path: "Sources/Anpai"
        ),
        .testTarget(
            name: "AnpaiShellTests",
            dependencies: ["AnpaiShell"],
            path: "Tests/AnpaiShellTests"
        ),
    ]
)
