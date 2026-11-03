import Foundation
import Testing

/// Source-level guards for the boundaries the node contract fixes:
/// no network from the shell itself, no credential reads outside the embedded
/// 量 module, no direct access to project fact files.
struct SourceBoundaryTests {
    private var sources: URL {
        URL(fileURLWithPath: #filePath)          // Tests/AnpaiShellTests/SourceBoundaryTests.swift
            .deletingLastPathComponent()         // Tests/AnpaiShellTests
            .deletingLastPathComponent()         // Tests
            .deletingLastPathComponent()         // mac
            .appendingPathComponent("Sources")
    }

    private func swiftFiles() throws -> [URL] {
        let walker = FileManager.default.enumerator(at: sources, includingPropertiesForKeys: nil)
        var files: [URL] = []
        while let entry = walker?.nextObject() as? URL {
            if entry.pathExtension == "swift" { files.append(entry) }
        }
        return files
    }

    @Test func sourcesAddNoNetworkRequests() throws {
        let banned = ["URLSession", "URLRequest", "NWConnection", "CFNetwork", "WebSocket",
                      "WKWebView", "http://", "https://", "anthropic.com", "claude.ai"]
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            for token in banned {
                #expect(!text.contains(token), "\(file.lastPathComponent) 出现 \(token)")
            }
        }
    }

    /// 方案 C 之后的外壳钥匙串边界：只有内嵌量模块（`ProviderBuilding.swift`
    /// 的构造门与 `LiveQuotaModel.swift` 的驱动层）经量包读钥匙串；这两处
    /// 以外的外壳代码不出现钥匙串 API，也不自己碰任何凭据存储。
    @Test func sourcesOutsideTheEmbeddedModuleReadNoCredentialStore() throws {
        let embeddedModule: Set<String> = ["ProviderBuilding.swift", "LiveQuotaModel.swift", "QuotaSnapshots.swift"]
        let banned = ["SecItem", "import Security", "security(", "Keychain", "password"]
        for file in try swiftFiles() {
            guard !embeddedModule.contains(file.lastPathComponent) else { continue }
            let text = try String(contentsOf: file, encoding: .utf8)
            for token in banned {
                #expect(!text.contains(token), "\(file.lastPathComponent) 出现 \(token)")
            }
        }
    }

    /// provider 的构造只发生在内嵌量模块的构造门（`ProviderBuilding.swift`）；
    /// 外壳其他部分（列表、读取服务、设置、渲染）不引用量包的工厂。
    @Test func providersAreReachedOnlyThroughTheEmbeddedModule() throws {
        let gate = "ProviderBuilding.swift"
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            let mentions = text.components(separatedBy: "ProviderFactory").count - 1
            if file.lastPathComponent == gate {
                #expect(mentions >= 1, "构造门应保留 ProviderFactory 调用")
            } else {
                #expect(mentions == 0, "\(file.lastPathComponent) 直接引用 ProviderFactory，绕过了内嵌量模块的构造门")
            }
        }
    }

    /// 凭据库（`secrets:`）从不注入：内嵌量模块与量 App 一样不给 vault，
    /// `setting` 类查找自然读不到 key。
    @Test func noSecretVaultIsEverHandedToLiang() throws {
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            #expect(!text.contains("secrets: "), "\(file.lastPathComponent) 传入 secrets vault")
        }
    }

    @Test func sourcesDoNotTellThePersonToLookElsewhere() throws {
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            #expect(!text.contains("在量里查看"), "\(file.lastPathComponent) 还有额外说明")
        }
    }

    @Test func sourcesNeverOpenProjectFactFiles() throws {
        let banned = ["work-graph", "events.jsonl", "results.jsonl", "projectctl", "owner-inbox"]
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            for token in banned {
                #expect(!text.contains(token), "\(file.lastPathComponent) 出现 \(token)")
            }
        }
    }
}
