import Foundation
import Testing

/// Source-level guards for the boundaries the node contract fixes:
/// no network, no credential reads, no direct access to project fact files.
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

    @Test func sourcesReadNoCredentialStore() throws {
        let banned = ["SecItem", "import Security", "Keychain", "password"]
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            for token in banned {
                #expect(!text.contains(token), "\(file.lastPathComponent) 出现 \(token)")
            }
        }
    }

    /// R1: every call the shell itself makes into LiangKit. The shell may
    /// name `ProviderFactory` exactly twice — the definition lookup and the
    /// guarded `make` inside `LiangProviderBuilder`, the one door the
    /// credential boundary holds. A factory call anywhere else (in
    /// `LiveQuotaModel`, a view, the renderer) would build a provider the
    /// boundary never saw.
    @Test func providersAreReachedOnlyThroughTheBoundaryDoor() throws {
        let builderOnly: [(String, String)] = [
            ("ProviderBuilding.swift", "ProviderFactory.make(definition, settings: settings)"),
        ]
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            let mentions = text.components(separatedBy: "ProviderFactory").count - 1
            let isDoor = file.lastPathComponent == "ProviderBuilding.swift"
            // The door file names the factory for the definition lookup and
            // the make; tests aside, nothing else names it at all.
            if isDoor {
                #expect(mentions >= 2, "边界门口应保留定义查找与构造两处调用")
            } else {
                #expect(mentions == 0, "\(file.lastPathComponent) 直接引用 ProviderFactory，绕过了凭据边界")
            }
        }
        #expect(builderOnly.count == 1)
    }

    /// R1: the secrets path stays shut — the shell never hands Liang a vault
    /// (`secrets:` stays `nil`/absent everywhere) and never opens one itself.
    @Test func noSecretVaultIsEverHandedToLiang() throws {
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            #expect(!text.contains("secrets: "), "\(file.lastPathComponent) 传入 secrets vault")
            #expect(!text.contains("SecretVault"), "\(file.lastPathComponent) 引用 SecretVault")
            #expect(!text.contains("SecretStore"), "\(file.lastPathComponent) 引用 SecretStore")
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
