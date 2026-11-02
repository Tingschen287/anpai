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
        .package(path: "../../liang-n079"),
    ],
    targets: [
        .target(
            name: "AnpaiShell",
            dependencies: [
                .product(name: "LiangKit", package: "liang-n079"),
                .product(name: "LiangUI", package: "liang-n079"),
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
