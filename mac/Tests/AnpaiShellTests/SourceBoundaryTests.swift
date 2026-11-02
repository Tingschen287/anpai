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
