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

    /// The view that shows plugin-chosen content is a value tree and nothing else. The live check in
    /// `M4PluginActionLiveTests` counts what an unmounted body does at once and for the 50ms the
    /// original test kept; work deferred for longer would pass that check. So the source is pinned too:
    /// no rule of `ViewSourceGuard` is broken, and no name is used that is not listed here. Adding a
    /// name to this list means having checked that it schedules, defers, loads and keeps nothing.
    @Test func pluginPanelViewSchedulesAndLoadsNothing() throws {
        let path = sources.appendingPathComponent("AnpaiShell/PluginPanelView.swift")
        let text = try String(contentsOf: path, encoding: .utf8)
        #expect(try ViewSourceGuard.violations(in: text).isEmpty)
        #expect(try ViewSourceGuard.identifiers(in: text) == Self.pluginPanelViewNames)
    }

    @Test func appOwnedPluginStatusOnlyAnimatesItsVisiblePhase() throws {
        let path = sources.appendingPathComponent("AnpaiShell/ContextColumn.swift")
        let text = try String(contentsOf: path, encoding: .utf8)
        let declaration = try #require(text.range(of: "struct PluginActionStatusLine: View"))
        let view = String(text[declaration.lowerBound...])
        let message = ".animation(Motion.animation(.micro), value: message)"
        let presence = ".animation(Motion.animation(.micro), value: phase.statusMessage != nil)"
        #expect(view.components(separatedBy: message).count == 2)
        #expect(view.components(separatedBy: presence).count == 2)
        #expect(view.components(separatedBy: ".animation(Motion.animation(").count == 3)
        #expect(try ViewSourceGuard.violations(in: view) == [".animation( — animates a change"])
    }

    /// The names `PluginPanelView.swift` uses, in the order the guard lists them.
    private static let pluginPanelViewNames: [String] = [
        "Array", "Button", "CGFloat", "Environment", "Equatable", "ForEach", "Grid", "GridRow", "Int",
        "PanelActionRequest", "PanelActionStore", "PanelTreeRow", "PluginActionStatusLine", "PluginPanel",
        "PluginPanelView", "ScrollView", "Set", "ShellPalette", "Space", "String", "SwiftUI", "Text", "TreeNode",
        "VStack", "View", "ViewBuilder", "_", "actions", "alignment", "append", "body", "button", "buttons",
        "case", "child", "children", "colorScheme", "columns", "contains", "content", "continue", "dark",
        "default", "depth", "disabled", "else", "enabled", "entries", "entry", "enumerated", "expanded", "filter",
        "flatten", "font", "fontWeight", "for", "foregroundStyle", "frame", "func", "guard", "horizontal",
        "horizontalSpacing", "id", "ids", "if", "import", "in", "index", "indices", "infinity", "insert",
        "inserted", "isRunning", "isTruncated", "item", "items", "key", "kv", "label", "leading", "let", "list",
        "m", "map", "markdown", "maxWidth", "medium", "min", "node", "nodes", "offset", "padding", "panel",
        "panelID", "parent", "parentID", "phase", "pluginID", "popLast", "press", "private", "request", "result",
        "retry", "return", "reversed", "root", "roots", "row", "rows", "scheme", "semibold", "size", "soft",
        "some", "spacing", "stack", "static", "struct", "switch", "system", "table", "text", "textSelection",
        "title", "tree", "true", "value", "var", "verbatim", "verticalSpacing", "visited", "weight", "where",
        "while", "xs", "xxs",
    ]
}

extension SourceBoundaryTests {
    /// The reviewer's scenario: a body that defers a read by ten milliseconds.
    private static let deferredReadBody = #"""
        struct PanelRow: View {
            let client: APIClient
            var body: some View {
                let _ = Task { @MainActor in
                    try await Task.sleep(for: .milliseconds(10))
                    _ = try? await client.get(["v1", "plugins", "panel_safe", "panels", "text"], as: AnpaiAPI.Panel.self)
                }
                return Text(verbatim: "panel")
            }
        }
        """#

    @Test func viewSourceGuardCatchesTheReadThatADeferredBodySchedules() throws {
        let caught = try ViewSourceGuard.violations(in: Self.deferredReadBody)
        #expect(caught.contains { $0.hasPrefix("Task — starts a task") })
        #expect(caught.contains { $0.hasPrefix("sleep( — waits on the clock") })
    }

    /// A rule whose pattern never matches would look like a clean file. Each rule has to catch its own sample.
    @Test func viewSourceGuardEveryRuleCatchesItsOwnSample() throws {
        for rule in ViewSourceGuard.rules {
            let caught = try ViewSourceGuard.violations(in: rule.sample)
            #expect(caught.contains { $0.hasSuffix("— \(rule.why)") }, "\(rule.pattern) 没有拦住：\(rule.sample)")
        }
    }

    @Test func viewSourceGuardIgnoresCommentsAndStringLiterals() throws {
        let source = #"""
        // The old view did `Task { try await Task.sleep(for: .milliseconds(10)) }`; don't bring it back.
        /* Timer, DispatchQueue.main.asyncAfter, and https://example.invalid/image.png are only named here. */
        let note = "Task {} Timer.sleep( after \"a quote\" and a newline"
        struct Inert: View {
            var body: some View { Text(verbatim: "Image( the title") }
        }
        """#
        #expect(try ViewSourceGuard.violations(in: source).isEmpty)
        #expect(try ViewSourceGuard.identifiers(in: source) == ["Inert", "Text", "View", "body", "let", "note",
                                                               "some", "struct", "var", "verbatim"])
    }

    /// Code inside string interpolation runs, so it is checked like any other code.
    @Test func viewSourceGuardChecksCodeInsideStringInterpolation() throws {
        let source = #"Text("\(Task {}) and \(Timer.publish(every: 1)) and \("a nested \(DispatchQueue.main) string")")"#
        let caught = try ViewSourceGuard.violations(in: source)
        #expect(caught.contains { $0.hasPrefix("Task — ") } && caught.contains { $0.hasPrefix("Timer — ") })
        #expect(caught.contains { $0.hasPrefix("DispatchQueue — ") })
        #expect(try ViewSourceGuard.identifiers(in: source) == ["DispatchQueue", "Task", "Text", "Timer", "every", "main", "publish"])
    }
}
