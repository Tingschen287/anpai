import Foundation
import Testing
@testable import AnpaiShell

private let healthJSON = #"{"id":"workspace-demo","passed":false,"issues":[{"code":"root_extra","path":"extra.tmp"}]}"#
private let receiptSHA = String(repeating: "a", count: 64)

private actor WorkspaceTransport: APITransport {
    var requests: [URLRequest] = []
    var responses: [(Int, Data)]

    init(_ responses: [(Int, Data)]) { self.responses = responses }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        guard !responses.isEmpty else { throw URLError(.badServerResponse) }
        let (status, data) = responses.removeFirst()
        let url = try #require(request.url)
        let response = try #require(HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: nil))
        return (data, response)
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.unsupportedURL)
    }
}

private func action(_ name: String, _ status: String, withOutput: Bool = false) throws -> Data {
    let ref = withOutput ? #"{"path":"receipts/demo.json","sha256":"\#(receiptSHA)"}"# : "null"
    return Data(#"""
    {"id":"action-demo","target":{"kind":"plugin","plugin_id":"workspace"},"action":"\#(name)",
     "arguments":{},"effect":"local","outcome":"allow","status":"\#(status)","shadow":false,
     "executed":\#(status != "queued"),"output_ref":\#(ref),"decision_id":null,"created_at":"2026-11-30T00:00:00Z"}
    """#.utf8)
}

private func content(_ json: String, path: String = "receipts/demo.json") throws -> Data {
    try JSONSerialization.data(withJSONObject: [
        "body_ref": ["path": path, "sha256": receiptSHA], "media_type": "text/plain", "text": json
    ])
}

struct WorkspaceAPITests {
    private func withClient(_ transport: WorkspaceTransport, _ test: (APIClient) async throws -> Void) async throws {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-only\n".utf8).write(to: token)
        defer { try? FileManager.default.removeItem(at: token) }
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let url = try #require(URL(string: "http://127.0.0.1:18761"))
        try await test(APIClient(baseURL: url, tokenFile: token, transport: transport))
    }

    @Test(arguments: [true, false]) func initializesWithCallerKey(enabled: Bool) async throws {
        let transport = WorkspaceTransport([
            (201, try action("initialize", "queued")),
            (200, try action("initialize", "succeeded", withOutput: true)),
            (200, try content(#"{"id":"workspace-demo"}"#)),
        ])
        try await withClient(transport) { client in
            let result = try await client.initializeWorkspace(path: "/fixture/workspace", studio: "studio",
                                                              brief: "brief", enabled: enabled, key: "fixture-key")
            #expect(result.id == "workspace-demo")
        }
        let requests = await transport.requests
        #expect(requests.map(\.httpMethod) == ["POST", "GET", "GET"])
        #expect(requests.map { $0.url?.path } == [
            "/v1/plugins/workspace/actions/initialize", "/v1/actions/action-demo", "/v1/content/" + receiptSHA
        ])
        let first = try #require(requests.first)
        #expect(first.value(forHTTPHeaderField: "Idempotency-Key") == "fixture-key")
        let body = try JSONDecoder().decode(AnpaiAPI.ActionInput.self, from: try #require(first.httpBody))
        #expect(body.target == .init(kind: "plugin", plugin_id: "workspace"))
        #expect(body.action == "initialize")
        #expect(body.arguments == ["path": .string("/fixture/workspace"), "studio": .string("studio"),
                                   "brief": .string("brief"), "enabled": .bool(enabled)])
    }

    @Test func checksAndMountPreserveResults() async throws {
        let transport = WorkspaceTransport([
            (201, try action("mount", "succeeded", withOutput: true)), (200, try content(healthJSON)),
            (201, try action("check", "succeeded", withOutput: true)), (200, try content(healthJSON)),
            (200, Data(healthJSON.utf8)),
            (200, Data(#"{"id":"dist","passed":false,"issues":["hash_mismatch:fixture"]}"#.utf8)),
        ])
        try await withClient(transport) { client in
            let mounted = try await client.mountWorkspace(path: "/fixture/workspace", key: "mount-key")
            let checked = try await client.checkWorkspace(path: "/fixture/workspace", key: "check-key")
            let health = try await client.workspaceHealth()
            #expect(mounted == checked && mounted == health)
            #expect(mounted.issues.first?.code == "root_extra")
            #expect(mounted.issues.first?.path == "extra.tmp")
            #expect(try await client.distributionCheck().issues == ["hash_mismatch:fixture"])
        }
        let requests = await transport.requests
        #expect(requests.map { $0.url?.path } == [
            "/v1/plugins/workspace/actions/mount", "/v1/content/" + receiptSHA,
            "/v1/plugins/workspace/actions/check", "/v1/content/" + receiptSHA,
            "/v1/workspace/check", "/v1/distribution/check"
        ])
        #expect(requests.suffix(2).allSatisfy { $0.httpMethod == "GET" })
    }

    @Test func healthPreservesDefaultProject() async throws {
        let wire = #"{"id":"workspace-demo","passed":false,"issues":[{"code":"root_extra","path":"extra.tmp"}],"default_project":"fixture-project"}"#
        let transport = WorkspaceTransport([(200, Data(wire.utf8))])
        try await withClient(transport) { client in
            let health = try await client.workspaceHealth()
            let encoded = try #require(JSONSerialization.jsonObject(with: JSONEncoder().encode(health)) as? NSDictionary)
            let expected = try #require(JSONSerialization.jsonObject(with: Data(wire.utf8)) as? NSDictionary)
            #expect(encoded.isEqual(expected))
        }
    }

    @Test func stopsOnDenialOrWrongContentRef() async throws {
        let transport = WorkspaceTransport([
            (403, Data(#"{"error":{"code":"permission_denied"}}"#.utf8)),
            (201, try action("mount", "failed", withOutput: true)),
            (200, try content(#"{"error":{"code":"path_conflict"}}"#)),
            (201, try action("mount", "succeeded", withOutput: true)),
            (200, try content(healthJSON, path: "other.json")),
        ])
        try await withClient(transport) { client in
            await #expect(throws: APIClientError.remote(status: 403, code: "permission_denied")) {
                try await client.mountWorkspace(path: "/fixture/workspace", key: "first")
            }
            await #expect(throws: WorkspaceActionError(id: "action-demo", status: "failed", code: "path_conflict")) {
                try await client.mountWorkspace(path: "/fixture/workspace", key: "second")
            }
            await #expect(throws: APIClientError.invalidResponse) {
                try await client.mountWorkspace(path: "/fixture/workspace", key: "third")
            }
        }
        #expect(await transport.requests.map(\.httpMethod) == ["POST", "POST", "GET", "POST", "GET"])
    }
}
