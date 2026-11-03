import Foundation
import PackageDescription
let packageRoot = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
print("root=\(packageRoot.path)")
print("env=\(ProcessInfo.processInfo.environment["ANPAI_LIANG_PATH"] ?? "nil")")
print("beside=\(FileManager.default.fileExists(atPath: packageRoot.deletingLastPathComponent().appendingPathComponent("liang/Package.swift").path))")
let package = Package(name: "DebugDeps", dependencies: [.package(path: "../../liang")])
