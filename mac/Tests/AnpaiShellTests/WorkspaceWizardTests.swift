import Foundation
import Testing
@testable import Anpai
@testable import AnpaiShell

private actor WizardTransport: APITransport {
    struct Record: Sendable {
        let method: String
        let path: String
        let key: String?
        let body: Data?
    }

    private let receiptSHA = String(repeating: "c", count: 64)
    private let denial: String?
    private var receipt = Data()
    private(set) var records: [Record] = []

    init(denial: String? = nil) { self.denial = denial }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let method = request.httpMethod ?? "GET"
        let path = request.url?.path ?? ""
        records.append(Record(method: method, path: path,
                              key: request.value(forHTTPHeaderField: "Idempotency-Key"), body: request.httpBody))
        if let denial {
            return try reply(403, Data(#"{"error":{"code":"\#(denial)"}}"#.utf8), request)
        }
        if method == "POST" {
            let input = try JSONDecoder().decode(AnpaiAPI.ActionInput.self, from: request.httpBody ?? Data())
            receipt = Data((input.action == "mount"
                ? #"{"id":"workspace-demo","passed":false,"issues":[{"code":"root_extra","path":"extra.tmp"}]}"#
                : #"{"id":"workspace-demo"}"#).utf8)
            let action = #"""
            {"id":"action-demo","target":{"kind":"plugin","plugin_id":"workspace"},"action":"\#(input.action)",
             "arguments":{},"effect":"local","outcome":"allow","status":"succeeded","shadow":false,
             "executed":true,"output_ref":{"path":"receipts/demo.json","sha256":"\#(receiptSHA)"},
             "decision_id":null,"created_at":"2026-11-30T00:00:00Z"}
            """#
            return try reply(201, Data(action.utf8), request)
        }
        if path == "/v1/content/" + receiptSHA {
            let content = try JSONSerialization.data(withJSONObject: [
                "body_ref": ["path": "receipts/demo.json", "sha256": receiptSHA],
                "media_type": "text/plain", "text": String(decoding: receipt, as: UTF8.self),
            ])
            return try reply(200, content, request)
        }
        throw URLError(.badServerResponse)
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.unsupportedURL)
    }

    private func reply(_ status: Int, _ data: Data, _ request: URLRequest) throws -> (Data, HTTPURLResponse) {
        let url = try #require(request.url)
        return (data, try #require(HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: nil)))
    }
}

@MainActor
private func wizardFixture(_ transport: WizardTransport) throws -> (APIClient, URL) {
    let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try Data("fixture-only\n".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let client = try APIClient(baseURL: #require(URL(string: "http://127.0.0.1:18761")),
                               tokenFile: token, transport: transport)
    return (client, token)
}

@MainActor
private final class WizardSheetFixture: WorkspaceWizardSheetWindow {
    var preventsApplicationTerminationWhenModal = true
    let model: WorkspaceWizardModel

    init(model: WorkspaceWizardModel) { self.model = model }

    func requestTermination() -> Bool {
        // Simulate AppKit's modal gate without creating a window or terminating the test process.
        !model.presented || !preventsApplicationTerminationWhenModal
    }
}

@MainActor
struct WorkspaceWizardTests {
    @Test func normalQuitIsAllowedWhileWizardIsPresented() async throws {
        let transport = WizardTransport()
        let (client, token) = try wizardFixture(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkspaceWizardModel(client: client, preferences: nil)
        let sheet = WizardSheetFixture(model: model)
        try #require(await model.presentIfNeeded(fromSettings: true))
        model.select(.mount, path: "/fixture/unconfirmed", studio: "studio", brief: "studio/brief.md")
        #expect(!sheet.requestTermination())

        WorkspaceWizardSheetTermination.allowTermination(in: sheet)

        #expect(model.presented)
        #expect(sheet.requestTermination())
        #expect(model.selection == nil)
        #expect(await transport.records.isEmpty)
    }

    @Test(.timeLimit(.minutes(1))) func sigtermRequestsQuitWhileWizardIsPresented() async throws {
        let (client, token) = try wizardFixture(WizardTransport())
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkspaceWizardModel(client: client, preferences: nil)
        let sheet = WizardSheetFixture(model: model)
        try #require(await model.presentIfNeeded(fromSettings: true))
        WorkspaceWizardSheetTermination.allowTermination(in: sheet)

        let lifecycle = AppLifecycle()
        let source = DispatchSource.makeUserDataAddSource(queue: .main)
        let (results, continuation) = AsyncStream<Bool>.makeStream()
        lifecycle.installTerminationSource(source) {
            continuation.yield(sheet.requestTermination())
            continuation.finish()
        }
        defer { source.cancel() }
        source.add(data: 1)

        var iterator = results.makeAsyncIterator()
        #expect(await iterator.next() == true)
    }

    @Test(arguments: WorkspaceWizardModel.Mode.allCases)
    func selectionUsesProductionClientAndSurvivesReload(mode: WorkspaceWizardModel.Mode) async throws {
        let transport = WizardTransport()
        let (client, token) = try wizardFixture(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let model = WorkspaceWizardModel(client: client, preferences: defaults)
        #expect(await model.presentIfNeeded(fromSettings: true))
        model.select(mode, path: "/fixture/workspace", studio: "studio", brief: "studio/brief.md")
        await model.confirm()
        #expect(model.failure == nil)
        #expect(model.selection?.mode == mode)
        #expect(model.selection?.path == "/fixture/workspace")
        #expect(model.health?.issues.first?.code == (mode == .mount ? "root_extra" : nil))

        let reloaded = WorkspaceWizardModel(client: client, preferences: defaults)
        #expect(await reloaded.presentIfNeeded() == false)
        #expect(await reloaded.presentIfNeeded(fromSettings: true) == false)
        #expect(!reloaded.presented)
        #expect(reloaded.selection == model.selection)
        await model.confirm()
        let records = await transport.records
        #expect(records.count == 2)
        #expect(records.map(\.method) == ["POST", "GET"])
        #expect(records[0].path == (mode == .mount
            ? "/v1/plugins/workspace/actions/mount" : "/v1/plugins/workspace/actions/initialize"))
        let input = try JSONDecoder().decode(AnpaiAPI.ActionInput.self, from: try #require(records[0].body))
        if mode != .mount {
            #expect(input.arguments["enabled"] == .bool(mode == .create))
            #expect(input.arguments["studio"] == .string("studio"))
            #expect(input.arguments["brief"] == .string("studio/brief.md"))
        }
    }

    @Test func failureAndCancelDoNotSaveCompletion() async throws {
        let transport = WizardTransport(denial: "permission_denied")
        let (client, token) = try wizardFixture(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let model = WorkspaceWizardModel(client: client, preferences: defaults)
        model.select(.create, path: "/fixture/workspace", studio: "studio", brief: "studio/brief.md")
        await model.confirm()
        #expect(model.failure?.code == "permission_denied")
        #expect(model.failure?.message == "没有权限使用这个目录，请另选位置。")
        #expect(model.selection == nil)
        let fresh = WorkspaceWizardModel(client: client, preferences: defaults)
        #expect(await fresh.presentIfNeeded(fromSettings: true))
        fresh.cancel()
        #expect(fresh.selection == nil)
        #expect(await transport.records.count == 1)
    }
}
