import Foundation
import Testing

/// Source-level guards for the boundaries the node contract fixes:
/// network only through the M1 contract adapter, no credential reads outside the embedded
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
        let banned = ["URLSession", "NWConnection", "CFNetwork", "WebSocket",
                      "WKWebView", "http://", "https://", "anthropic.com", "claude.ai"]
        for file in try swiftFiles() {
            if file.lastPathComponent == "APIClient.swift" { continue } // M1 loopback transport boundary.
            let text = try String(contentsOf: file, encoding: .utf8)
            for token in banned {
                #expect(!text.contains(token), "\(file.lastPathComponent) 出现 \(token)")
            }
            if file.lastPathComponent == "OfflineQuotaFixture.swift" {
                #expect(text.contains("throw URLError(.notConnectedToInternet)"))
            } else {
                #expect(!text.contains("URLRequest"), "\(file.lastPathComponent) 构造网络请求")
            }
        }
    }

    /// Only LiangCore may access a credential store; no shell file is exempt.
    @Test func shellSourcesReadNoCredentialStore() throws {
        let banned = ["SecItem", "import Security", "security(", "Keychain", "password"]
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            for token in banned {
                #expect(!text.contains(token), "\(file.lastPathComponent) 出现 \(token)")
            }
        }
    }

    /// Production delegates to LiangCore; only the screenshot fixture may
    /// construct its own synthetic providers and in-memory store. Only the
    /// adapter may explicitly construct the shell's persistent store.
    @Test func productionUsesSharedModelWithoutCopyingItsImplementation() throws {
        let adapterURL = sources.appendingPathComponent("AnpaiShell/LiveQuotaModel.swift")
        for file in try swiftFiles() {
            let text = try String(contentsOf: file, encoding: .utf8)
            #expect(!text.contains("ProviderFactory"), "\(file.lastPathComponent) 复制生产来源装配")
            for token in ["AttributionFingerprint", "ownerships(of", "LiangKeptQuotas", "StoredSnapshot"] {
                #expect(!text.contains(token), "\(file.lastPathComponent) 复制共享额度逻辑：\(token)")
            }
            if file.lastPathComponent != "OfflineQuotaFixture.swift" {
                #expect(!text.contains("DataSources.make("))
                #expect(!text.contains("DataSources.makeUsageLog("))
            }
            let explicitStores = text.components(separatedBy: "LastSuccessfulSnapshots(").count - 1
            #expect(explicitStores == (file == adapterURL ? 1 : 0), "\(file.lastPathComponent) 快照构造次数不符")
        }
        let adapter = try String(contentsOf: adapterURL, encoding: .utf8)
        #expect(adapter.contains("QuotaModel(snapshots: LastSuccessfulSnapshots(url: snapshotURL))"))
        let fixture = try String(contentsOf: sources.appendingPathComponent("Anpai/OfflineQuotaFixture.swift"), encoding: .utf8)
        #expect(fixture.contains("snapshots: .init(url: nil)"))
        #expect(adapter.contains("await core.refresh()"))
        #expect(adapter.contains("await core.showYear()"))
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
