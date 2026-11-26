import Foundation
import Testing
@testable import AnpaiShell

// The catalog transport answers only the two reads the sidebar store performs.
// No socket, App window or real service is involved.
private final class PanelCatalog: @unchecked Sendable {
    private let lock = NSLock()
    private var bodies: [String: Data]

    init(_ bodies: [String: Data]) { self.bodies = bodies }

    func replace(_ bodies: [String: Data]) {
        lock.lock(); self.bodies = bodies; lock.unlock()
    }

    func body(_ path: String) -> Data? {
        lock.lock(); defer { lock.unlock() }
        return bodies[path]
    }
}

private struct PanelCatalogTransport: APITransport {
    let catalog: PanelCatalog

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        guard let url = request.url else { throw APIClientError.invalidResponse }
        if let body = catalog.body(url.path),
           let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1",
                                          headerFields: ["Content-Type": "application/json"]) {
            return (body, response)
        }
        let missing = Data(#"{"error":{"code":"NOT_FOUND"}}"#.utf8)
        guard let response = HTTPURLResponse(url: url, statusCode: 404, httpVersion: "HTTP/1.1",
                                             headerFields: ["Content-Type": "application/json"]) else {
            throw APIClientError.invalidResponse
        }
        return (missing, response)
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw APIClientError.invalidRequest
    }
}

private func panelJSON(_ id: String, _ title: String, _ kind: String, _ data: [String: Any]) throws -> Data {
    try JSONSerialization.data(withJSONObject: ["id": id, "title": title, "slot": "right",
                                                "kind": kind, "data": data])
}

private func directoryJSON(_ plugins: [(String, [(String, String, String)])]) throws -> Data {
    let page: [String: Any] = [
        "items": plugins.map { plugin in
            [
                "id": plugin.0, "name": plugin.0, "version": "1",
                "manifest_hash": String(repeating: "a", count: 64), "enabled": true, "revision": 1,
                "activation": [], "events": [],
                "panels": plugin.1.map { ["id": $0.0, "title": $0.1, "slot": "right", "kind": $0.2] },
                "actions": [], "permissions": ["panels.update"], "grants": ["panels.update"],
                "subscriptions": [],
            ]
        },
        "next_after": NSNull(),
    ]
    return try JSONSerialization.data(withJSONObject: page)
}

/// 2,800 list items expand to 8,402 data values: above the Mac limit of 8,192.
private func oversizedItems() -> [[String: Any]] {
    (0..<2_800).map { ["id": "project-\($0)", "label": "Project \($0)"] }
}

@MainActor
private func markdown(_ store: SidebarPanelStore, _ plugin: String, _ panel: String) -> String? {
    guard let item = store.panels.first(where: { $0.id == PanelKey(pluginID: plugin, panelID: panel) }),
          case .markdown(let value) = item.content else { return nil }
    return value
}

@MainActor
private func isolatedStore(_ catalog: PanelCatalog) throws -> (SidebarPanelStore, URL) {
    let directory = URL(fileURLWithPath: "/private/tmp", isDirectory: true)
        .appendingPathComponent("p-limit-\(UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(12))",
                                isDirectory: true)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                            attributes: [.posixPermissions: 0o700])
    let token = directory.appendingPathComponent("token")
    try Data("synthetic-panel-token\n".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token,
                               transport: PanelCatalogTransport(catalog: catalog))
    return (SidebarPanelStore(client: client), directory)
}

@Suite(.serialized)
struct M4PanelLimitIsolationTests {
    @MainActor @Test func oneOversizedPanelKeepsTheRest() async throws {
        let graphOversized = try panelJSON("directory", "Graph", "list", ["items": oversizedItems()])
        let healthy = try panelJSON("shared", "Shared", "markdown", ["text": "B is fine"])
        let catalog = PanelCatalog([
            "/v1/plugins": try directoryJSON([("graph", [("directory", "Graph", "list")]),
                                              ("panel_b", [("shared", "Shared", "markdown")])]),
            "/v1/plugins/graph/panels/directory": graphOversized,
            "/v1/plugins/panel_b/panels/shared": healthy,
        ])
        let (store, directory) = try isolatedStore(catalog)
        defer { try? FileManager.default.removeItem(at: directory) }

        // Cold start: the Graph panel is above the limit; the other plugin's
        // panel must still arrive and the read itself must not report failure.
        await store.refresh()
        #expect(!store.hasError)
        #expect(store.panels.map(\.id) == [PanelKey(pluginID: "panel_b", panelID: "shared")])
        #expect(store.entries.map(\.id) == [PanelKey(pluginID: "graph", panelID: "directory"),
                                            PanelKey(pluginID: "panel_b", panelID: "shared")])
        guard case .failure(let graphFailure) = store.entries.first else {
            Issue.record("expected a local Graph panel error"); return
        }
        #expect(graphFailure.key == GraphPanelStore.panelKey)
        #expect(graphFailure.title == "Graph")
        #expect(!graphFailure.message.isEmpty)

        // A later read where the generic panel is the oversized one must flip
        // which block fails, prove the failure clears, and prove isolation holds
        // for the generic panel path too.
        let graphHealthy = try panelJSON("directory", "Graph", "list", ["items": [["id": "p", "label": "Project"]]])
        let genericOversized = try panelJSON("shared", "Shared", "list", ["items": oversizedItems()])
        catalog.replace([
            "/v1/plugins": try directoryJSON([("graph", [("directory", "Graph", "list")]),
                                              ("panel_b", [("shared", "Shared", "list")])]),
            "/v1/plugins/graph/panels/directory": graphHealthy,
            "/v1/plugins/panel_b/panels/shared": genericOversized,
        ])
        await store.refresh()
        #expect(!store.hasError)
        #expect(store.panels.map(\.id) == [GraphPanelStore.panelKey])
        guard case .failure(let genericFailure) = store.entries.last else {
            Issue.record("expected a local generic panel error"); return
        }
        #expect(genericFailure.key == PanelKey(pluginID: "panel_b", panelID: "shared"))
        #expect(genericFailure.title == "Shared")

        // Withdrawing the Graph panel (404) clears its error without touching the
        // still-oversized generic block.
        catalog.replace([
            "/v1/plugins": try directoryJSON([("graph", [("directory", "Graph", "list")]),
                                              ("panel_b", [("shared", "Shared", "list")])]),
            "/v1/plugins/panel_b/panels/shared": genericOversized,
        ])
        await store.refresh()
        #expect(!store.hasError)
        #expect(store.panels.isEmpty)
        #expect(store.entries.map(\.id) == [PanelKey(pluginID: "panel_b", panelID: "shared")])
    }

    @MainActor @Test func oversizedPanelDoesNotHideItsSibling() async throws {
        let healthy = try panelJSON("shared", "Shared", "markdown", ["text": "Same plugin"])
        let catalog = PanelCatalog([
            "/v1/plugins": try directoryJSON([("panel_a", [("shared", "Shared", "markdown"),
                                                           ("bulk", "Bulk", "list")])]),
            "/v1/plugins/panel_a/panels/shared": healthy,
            "/v1/plugins/panel_a/panels/bulk": try panelJSON("bulk", "Bulk", "list",
                                                             ["items": oversizedItems()]),
        ])
        let (store, directory) = try isolatedStore(catalog)
        defer { try? FileManager.default.removeItem(at: directory) }

        await store.refresh()
        #expect(!store.hasError)
        #expect(store.panels.map(\.id) == [PanelKey(pluginID: "panel_a", panelID: "shared")])
        #expect(store.entries.count == 2)
        guard case .failure(let failure) = store.entries.first(where: {
            $0.id == PanelKey(pluginID: "panel_a", panelID: "bulk")
        }) else {
            Issue.record("expected the bulk panel to fail alone"); return
        }
        #expect(failure.key == PanelKey(pluginID: "panel_a", panelID: "bulk"))
    }

    @MainActor @Test func decodeFailureStaysInItsOwnBlockOnColdStart() async throws {
        // The first block answers with a body that cannot decode: `data` must be
        // an object, not an array. The healthy block behind it still arrives.
        let malformed = Data(#"{"id":"bulk","title":"Bulk","slot":"right","kind":"list","data":[]}"#.utf8)
        let healthy = try panelJSON("shared", "Shared", "markdown", ["text": "healthy after the bad block"])
        let catalog = PanelCatalog([
            "/v1/plugins": try directoryJSON([("panel_a", [("bulk", "Bulk", "list")]),
                                              ("panel_b", [("shared", "Shared", "markdown")])]),
            "/v1/plugins/panel_a/panels/bulk": malformed,
            "/v1/plugins/panel_b/panels/shared": healthy,
        ])
        let (store, directory) = try isolatedStore(catalog)
        defer { try? FileManager.default.removeItem(at: directory) }

        await store.refresh()
        #expect(!store.hasError)
        #expect(store.entries.map(\.id) == [PanelKey(pluginID: "panel_a", panelID: "bulk"),
                                            PanelKey(pluginID: "panel_b", panelID: "shared")])
        #expect(markdown(store, "panel_b", "shared") == "healthy after the bad block")
        guard case .failure(let failure) = store.entries.first else {
            Issue.record("expected only the undecodable block to fail"); return
        }
        #expect(failure.key == PanelKey(pluginID: "panel_a", panelID: "bulk"))
        #expect(failure.title == "Bulk")
    }

    @MainActor @Test func declarationMismatchStaysInItsOwnBlockOnRefresh() async throws {
        let catalog = PanelCatalog([
            "/v1/plugins": try directoryJSON([("panel_a", [("shared", "Shared", "markdown")]),
                                              ("panel_b", [("shared", "Shared", "markdown")])]),
            "/v1/plugins/panel_a/panels/shared": try panelJSON("shared", "Shared", "markdown", ["text": "first a"]),
            "/v1/plugins/panel_b/panels/shared": try panelJSON("shared", "Shared", "markdown", ["text": "first b"]),
        ])
        let (store, directory) = try isolatedStore(catalog)
        defer { try? FileManager.default.removeItem(at: directory) }

        await store.refresh()
        #expect(markdown(store, "panel_b", "shared") == "first b")

        // panel_a now answers with a kind its directory entry never declared;
        // panel_b publishes a new value in the same round and must still update.
        catalog.replace([
            "/v1/plugins": try directoryJSON([("panel_a", [("shared", "Shared", "markdown")]),
                                              ("panel_b", [("shared", "Shared", "markdown")])]),
            "/v1/plugins/panel_a/panels/shared": try panelJSON("shared", "Shared", "table",
                                                               ["columns": ["A"], "rows": [["x"]]]),
            "/v1/plugins/panel_b/panels/shared": try panelJSON("shared", "Shared", "markdown", ["text": "second b"]),
        ])
        await store.refresh()
        #expect(!store.hasError)
        #expect(markdown(store, "panel_b", "shared") == "second b")
        guard case .failure(let failure) = store.entries.first(where: {
            $0.id == PanelKey(pluginID: "panel_a", panelID: "shared")
        }) else {
            Issue.record("expected only the mismatched block to fail"); return
        }
        #expect(failure.title == "Shared")
    }

    @MainActor @Test func rejectedOversizedTitleUsesFixedLabel() async throws {
        // One byte above the per-field budget. The block fails, but the card must
        // not re-display the rejected title's first 4,096 characters.
        let title = String(repeating: "a", count: PluginPanel.maxInputBytes + 1)
        let catalog = PanelCatalog([
            "/v1/plugins": try directoryJSON([("panel_a", [("bulk", "Bulk", "list")])]),
            "/v1/plugins/panel_a/panels/bulk": try panelJSON("bulk", title, "list",
                                                             ["items": [["id": "i", "label": "ok"]]]),
        ])
        let (store, directory) = try isolatedStore(catalog)
        defer { try? FileManager.default.removeItem(at: directory) }

        await store.refresh()
        #expect(!store.hasError)
        guard case .failure(let failure) = store.entries.first else {
            Issue.record("expected the oversized title to fail its block"); return
        }
        #expect(failure.title == PanelFailure.fixedTitle)
        #expect(failure.title.unicodeScalars.count < PluginPanel.maxFieldScalars)
    }

    @MainActor @Test func rejectedOpenControlTitleUsesFixedLabel() async throws {
        // The same unterminated OSC sequence that a normal title rejects must not
        // reach the display cleaner through the error card.
        let title = "before\u{1b}]0;" + String(repeating: "x", count: 5_000)
        let catalog = PanelCatalog([
            "/v1/plugins": try directoryJSON([("panel_a", [("bulk", "Bulk", "list")])]),
            "/v1/plugins/panel_a/panels/bulk": try panelJSON("bulk", title, "list",
                                                             ["items": [["id": "i", "label": "ok"]]]),
        ])
        let (store, directory) = try isolatedStore(catalog)
        defer { try? FileManager.default.removeItem(at: directory) }

        await store.refresh()
        #expect(!store.hasError)
        guard case .failure(let failure) = store.entries.first else {
            Issue.record("expected the open control title to fail its block"); return
        }
        #expect(failure.title == PanelFailure.fixedTitle)
        #expect(!failure.title.contains("before"))
    }
}
