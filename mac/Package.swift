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
        // 量 main 8a224dd（保留最后成功额度）。用本机 clone 的路径，离线可构建。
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
