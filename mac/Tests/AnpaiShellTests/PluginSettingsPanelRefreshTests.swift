import Foundation
import Testing
@testable import AnpaiShell

private actor RefreshTransport: APITransport {
    private var enabled = true
    private var revision = 1
    private var rejectNext = false
    private var writes = 0

    func reject() { rejectNext = true }
    func writeCount() -> Int { writes }

    private func plugin() -> [String: Any] {
        ["id": "demo", "name": "Demo", "version": "1", "enabled": enabled, "revision": revision,
         "manifest_hash": String(repeating: "a", count: 64), "activation": [], "events": [],
         "panels": [["id": "summary", "title": "Summary", "slot": "right", "kind": "markdown"]],
         "actions": [], "permissions": [], "grants": [], "subscriptions": []]
    }

    private func otherPlugin() -> [String: Any] {
        ["id": "other", "name": "Other", "version": "1", "enabled": true, "revision": 1,
         "manifest_hash": String(repeating: "b", count: 64), "activation": [], "events": [],
         "panels": [["id": "summary", "title": "Other", "slot": "right", "kind": "markdown"]],
         "actions": [], "permissions": [], "grants": [], "subscriptions": []]
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        guard let url = request.url else { throw APIClientError.invalidResponse }
        let method = request.httpMethod ?? "GET"
        var status = 200
        var body: [String: Any]
        switch (method, url.path) {
        case ("GET", "/v1/plugins"):
            body = ["items": [plugin(), otherPlugin()], "next_after": NSNull()]
        case ("GET", "/v1/plugins/demo/panels/summary"):
            body = ["id": "summary", "title": "Summary", "slot": "right", "kind": "markdown",
                    "data": ["text": "visible"]]
        case ("GET", "/v1/plugins/other/panels/summary"):
            body = ["id": "summary", "title": "Other", "slot": "right", "kind": "markdown",
                    "data": ["text": "other stays"]]
        case ("PATCH", "/v1/plugins/demo"):
            writes += 1
            if rejectNext {
                rejectNext = false
                status = 409
                body = ["error": ["code": "CONFLICT"]]
            } else {
                let value = try JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any]
                guard let next = value?["enabled"] as? Bool else { throw APIClientError.invalidResponse }
                enabled = next
                revision += 1
                body = plugin()
            }
        default:
            status = 404
            body = ["error": ["code": "NOT_FOUND"]]
        }
        let data = try JSONSerialization.data(withJSONObject: body)
        guard let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1",
                                             headerFields: ["Content-Type": "application/json"]) else {
            throw APIClientError.invalidResponse
        }
        return (data, response)
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw APIClientError.invalidRequest
    }
}

@MainActor
private func eventually(_ predicate: @MainActor () -> Bool) async -> Bool {
    for _ in 0..<200 {
        if predicate() { return true }
        try? await Task.sleep(for: .milliseconds(10))
    }
    return predicate()
}

@Suite(.serialized)
struct PluginSettingsPanelRefreshTests {
    @MainActor @Test func savedPluginChangesRefreshSidebarWithoutEvents() async throws {
        let dir = URL(fileURLWithPath: NSTemporaryDirectory()).appendingPathComponent(UUID().uuidString)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: false)
        defer { try? FileManager.default.removeItem(at: dir) }
        let token = dir.appendingPathComponent("token")
        try Data("synthetic-token\n".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let transport = RefreshTransport()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18760")!, tokenFile: token,
                                   transport: transport)
        let settings = PluginSettingsModel(client: client)
        let panels = SidebarPanelStore(client: client)
        await settings.reload()
        await panels.refresh()
        #expect(panels.entries.map(\.id) == [PanelKey(pluginID: "demo", panelID: "summary"),
                                             PanelKey(pluginID: "other", panelID: "summary")])

        let observer = Task { await panels.observeSettings(settings) }
        defer { observer.cancel() }
        await Task.yield()
        settings.setEnabled("demo", false)
        #expect(panels.entries.count == 2) // A draft alone changes nothing.
        await settings.save("demo")
        #expect(await eventually { panels.entries.map(\.id) == [PanelKey(pluginID: "other", panelID: "summary")] })
        #expect(await transport.writeCount() == 1)

        settings.setEnabled("demo", true)
        await settings.save("demo")
        #expect(await eventually { panels.entries.count == 2 })
        #expect(await transport.writeCount() == 2)

        await transport.reject()
        settings.setEnabled("demo", false)
        await settings.save("demo")
        #expect(settings.conflict("demo") != nil)
        #expect(panels.entries.count == 2) // A rejected save must not hide the panel.
    }
}
