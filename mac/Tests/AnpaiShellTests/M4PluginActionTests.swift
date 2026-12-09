import Foundation
import Testing
@testable import AnpaiShell

// No App window, service or socket: every request goes to a synthetic
// transport that records paths, bodies and idempotency keys. The action gate
// and real stdio are exercised by the service-side fixtures of test point 18.

private actor ActionTransport: APITransport {
    struct Reply: Sendable {
        let status: Int
        let body: Data
    }

    struct Recorded: Sendable {
        let method: String
        let path: String
        let key: String?
        let body: Data
    }

    private var replies: [String: [Reply]]
    private var records: [Recorded] = []
    private var dedupe: [String: Data] = [:]
    private var loseNextSuccess = false
    private(set) var accepted = 0

    init(_ replies: [String: [Reply]] = [:]) { self.replies = replies }

    func queue(_ path: String, _ values: [Reply]) { replies[path] = values }
    func loseSuccessResponse() { loseNextSuccess = true }

    func snapshot() -> (records: [Recorded], accepted: Int) { (records, accepted) }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        guard let url = request.url else { throw APIClientError.invalidResponse }
        let path = url.path
        let key = request.value(forHTTPHeaderField: "Idempotency-Key")
        let body = request.httpBody ?? Data()
        records.append(Recorded(method: request.httpMethod ?? "GET", path: path, key: key, body: body))
        guard let ok = HTTPURLResponse(url: url, statusCode: 201, httpVersion: "HTTP/1.1",
                                       headerFields: ["Content-Type": "application/json"]) else {
            throw APIClientError.invalidResponse
        }
        if let key, let stored = dedupe[path + "\u{0}" + key] { return (stored, ok) }
        guard var pending = replies[path], !pending.isEmpty else {
            let missing = Data(#"{"error":{"code":"NOT_FOUND"}}"#.utf8)
            guard let response = HTTPURLResponse(url: url, statusCode: 404, httpVersion: "HTTP/1.1",
                                                 headerFields: ["Content-Type": "application/json"]) else {
                throw APIClientError.invalidResponse
            }
            return (missing, response)
        }
        let reply = pending.removeFirst()
        replies[path] = pending
        if (200..<300).contains(reply.status) {
            accepted += 1
            if let key { dedupe[path + "\u{0}" + key] = reply.body }
            if loseNextSuccess {
                loseNextSuccess = false
                throw URLError(.networkConnectionLost)
            }
        }
        guard let response = HTTPURLResponse(url: url, statusCode: reply.status, httpVersion: "HTTP/1.1",
                                             headerFields: ["Content-Type": "application/json"]) else {
            throw APIClientError.invalidResponse
        }
        return (reply.body, response)
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw APIClientError.invalidRequest
    }
}

private func actionBody(id: String, effect: String = "local", outcome: String = "allow",
                        status: String = "succeeded", shadow: Bool = false, executed: Bool = true,
                        output: String? = nil) throws -> Data {
    var row: [String: Any] = [
        "id": id, "target": ["kind": "plugin", "plugin_id": "panel_a"], "action": "refresh",
        "arguments": [:], "effect": effect, "outcome": outcome, "status": status,
        "shadow": shadow, "executed": executed, "output_ref": NSNull(), "decision_id": NSNull(),
        "created_at": "2026-11-26T00:00:00Z", "event_id": "evt-fixture",
    ]
    if let output { row["output_ref"] = ["path": output, "sha256": String(repeating: "a", count: 64)] }
    return try JSONSerialization.data(withJSONObject: row)
}

private func errorBody(_ code: String) throws -> Data {
    try JSONSerialization.data(withJSONObject: ["error": ["code": code, "message": "fixture"]])
}

private func panelUpdate(pluginID: String = "panel_a", panelID: String = "actions",
                         title: String = "Actions", kind: String = "buttons",
                         data: [String: Any]) throws -> AnpaiAPI.PanelUpdate {
    let root: [String: Any] = ["plugin_id": pluginID,
                               "panel": ["id": panelID, "title": title, "slot": "right",
                                         "kind": kind, "data": data]]
    return try JSONDecoder().decode(AnpaiAPI.PanelUpdate.self,
                                    from: JSONSerialization.data(withJSONObject: root))
}

private func buttonPanel(_ buttons: [[String: String]]) throws -> PluginPanel {
    try PluginPanel(update: panelUpdate(data: ["buttons": buttons]))
}

@MainActor
private func makeClient(_ transport: ActionTransport) throws -> (APIClient, URL) {
    let directory = try TestScratch.directory(fallback: URL(fileURLWithPath: "/private/tmp", isDirectory: true))
        .appendingPathComponent("p-action-\(UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(12))",
                                isDirectory: true)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                            attributes: [.posixPermissions: 0o700])
    let token = directory.appendingPathComponent("token")
    try Data("synthetic-action-token\n".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token,
                               transport: transport)
    return (client, directory)
}

@MainActor
private func idle(_ store: PanelActionStore) async { await store.waitForIdle() }

private func jsonObject(_ data: Data) throws -> [String: Any] {
    try #require(try JSONSerialization.jsonObject(with: data) as? [String: Any])
}

private func hasControls(_ text: String) -> Bool {
    text.unicodeScalars.contains { $0.value < 32 && $0.value != 10 && $0.value != 9 }
        || text.unicodeScalars.contains { $0.value == 27 }
}

@Suite(.serialized)
struct M4PluginActionTests {
    @MainActor @Test func unsafeContent() async throws {
        // Button labels, markdown and service result text share one display
        // exit: terminal controls and credential shapes never reach the view,
        // and Markdown stays inert text with no resource load.
        let panel = try buttonPanel([
            ["id": "refresh", "action": "refresh",
             "title": "Refresh\u{1b}]0;trap\u{7} now \u{1b}[31mBearer sk-abcdefghijklmnopqrstuvwx"],
        ])
        guard case .buttons(let buttons) = panel.content else {
            Issue.record("expected buttons"); return
        }
        let title = try #require(buttons.first).title
        #expect(!hasControls(title))
        #expect(!title.contains("trap"))
        #expect(title.contains("[REDACTED]"))

        let script = "<script>alert(1)</script><img src=\"http://example.invalid/x.png\">"
        let markdown = try PluginPanel(update: panelUpdate(kind: "markdown", data: ["text": script]))
        guard case .markdown(let text) = markdown.content else {
            Issue.record("expected markdown"); return
        }
        #expect(text == script)

        let transport = ActionTransport()
        await transport.queue("/v1/plugins/panel_a/actions/refresh", [
            .init(status: 201, body: try actionBody(
                id: "a1", effect: "external", outcome: "allow\u{1b}[2J",
                status: "shadowed\u{1b}]0;x\u{7}", shadow: true, executed: false,
                output: "drafts/\u{1b}[31magent=message")),
        ])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = PanelActionStore(client: client)
        let request = PanelActionRequest.button(pluginID: "panel_a", panelID: "actions",
                                                button: try #require(buttons.first))
        store.press(request)
        await idle(store)
        guard case .succeeded(let result) = store.phase(request.key) else {
            Issue.record("expected a decoded result"); return
        }
        #expect(!hasControls(result.message))
        #expect(result.message.contains("草稿（未外发）"))
        #expect(!result.message.contains("已执行"))
        let snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 1)
        #expect(snapshot.records.allSatisfy { $0.path == "/v1/plugins/panel_a/actions/refresh" })
    }

    @MainActor @Test func localActionReplay() async throws {
        let panel = try buttonPanel([["id": "refresh", "title": "Refresh", "action": "refresh"]])
        guard case .buttons(let buttons) = panel.content else {
            Issue.record("expected buttons"); return
        }
        let button = try #require(buttons.first)
        let request = PanelActionRequest.button(pluginID: "panel_a", panelID: "actions", button: button)

        // A second press while the first submit is in flight makes no request.
        let transport = ActionTransport()
        await transport.queue(request.route, [.init(status: 201, body: try actionBody(id: "local-1")),
                                             .init(status: 201, body: try actionBody(id: "local-2"))])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = PanelActionStore(client: client)
        store.press(request)
        #expect(store.isRunning(request.key))
        store.press(request)
        await idle(store)
        var snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 1)
        #expect(snapshot.accepted == 1)
        let firstKey = try #require(snapshot.records.first?.key)
        #expect(firstKey.isEmpty == false)
        guard case .succeeded(let first) = store.phase(request.key) else {
            Issue.record("first click did not succeed"); return
        }
        #expect(first.executed && !first.shadow && first.message.contains("已执行"))

        // A later press is a new click and gets a new key.
        store.press(request)
        await idle(store)
        snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 2)
        #expect(snapshot.records[1].key != firstKey)

        // An unknown outcome is retried with the original key: the service can
        // reuse the recorded call and executes it once.
        let retry = PanelActionRequest.button(pluginID: "panel_a", panelID: "actions", button: button)
        let retryTransport = ActionTransport()
        await retryTransport.queue(retry.route, [.init(status: 503, body: try errorBody("UNAVAILABLE")),
                                                .init(status: 201, body: try actionBody(id: "local-2"))])
        let (retryClient, retryDirectory) = try makeClient(retryTransport)
        defer { try? FileManager.default.removeItem(at: retryDirectory) }
        let retryStore = PanelActionStore(client: retryClient)
        retryStore.press(retry)
        await idle(retryStore)
        guard case .failed = retryStore.phase(retry.key) else {
            Issue.record("503 must fail the click"); return
        }
        retryStore.retry(retry)
        await idle(retryStore)
        let retried = await retryTransport.snapshot()
        #expect(retried.records.count == 2)
        #expect(retried.records[0].key == retried.records[1].key)
        #expect(retried.accepted == 1)
        guard case .succeeded = retryStore.phase(retry.key) else {
            Issue.record("retry did not settle"); return
        }

        // Graph rerun is one registered plugin action with routing arguments.
        let graphTransport = ActionTransport()
        let graphPath = "/v1/plugins/graph/actions/rerun_node"
        await graphTransport.queue(graphPath, [.init(status: 201, body: try actionBody(id: "rerun-1"))])
        let (graphClient, graphDirectory) = try makeClient(graphTransport)
        defer { try? FileManager.default.removeItem(at: graphDirectory) }
        let graphStore = PanelActionStore(client: graphClient)
        let rerun = PanelActionRequest.rerun(projectID: "alpha-project", nodeID: "build", expectedAttempt: 2)
        graphStore.press(rerun)
        await idle(graphStore)
        let sent = await graphTransport.snapshot()
        #expect(sent.records.count == 1)
        #expect(sent.records[0].method == "POST")
        #expect(sent.records[0].path == graphPath)
        let body = try jsonObject(sent.records[0].body)
        #expect(body["action"] as? String == "rerun_node")
        let target = try #require(body["target"] as? [String: Any])
        #expect(target["kind"] as? String == "plugin")
        #expect(target["plugin_id"] as? String == "graph")
        let arguments = try #require(body["arguments"] as? [String: Any])
        #expect(arguments["project"] as? String == "alpha-project")
        #expect(arguments["node"] as? String == "build")
        #expect(arguments["expected_status"] as? String == "rework")
        #expect(arguments["expected_attempt"] as? Int == 2)

        // Exercise the same store against the real isolated Graph host too.
        try await assertRealPluginActionHost()
    }

    @MainActor @Test func denyAndShadow() async throws {
        let panel = try buttonPanel([["id": "refresh", "title": "Refresh", "action": "refresh"]])
        guard case .buttons(let buttons) = panel.content else {
            Issue.record("expected buttons"); return
        }
        let request = PanelActionRequest.button(pluginID: "panel_a", panelID: "actions",
                                                button: try #require(buttons.first))
        let other = PanelActionRequest.rerun(projectID: "alpha-project", nodeID: "build", expectedAttempt: 1)

        let transport = ActionTransport()
        await transport.queue(request.route, [.init(status: 201, body: try actionBody(id: "kept"))])
        await transport.queue(other.route, [
            .init(status: 403, body: try errorBody("FORBIDDEN")),
            .init(status: 404, body: try errorBody("NOT_FOUND")),
            .init(status: 409, body: try errorBody("CONFLICT")),
            .init(status: 201, body: try actionBody(
                id: "draft", effect: "external", outcome: "allow", status: "shadowed",
                shadow: true, executed: false, output: "action-drafts/draft")),
            .init(status: 201, body: try actionBody(
                id: "bad", effect: "external", outcome: "allow", status: "succeeded",
                shadow: true, executed: true)),
        ])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = PanelActionStore(client: client)

        store.press(request)
        await idle(store)
        let kept = store.phase(request.key)
        guard case .succeeded = kept else { Issue.record("baseline click failed"); return }

        for (status, code) in [(403, "FORBIDDEN"), (404, "NOT_FOUND"), (409, "CONFLICT")] {
            store.press(other)
            await idle(store)
            guard case .failed(let failure) = store.phase(other.key) else {
                Issue.record("HTTP \(status) was not a failure"); return
            }
            #expect(failure.message.contains("HTTP \(status)"))
            #expect(failure.message.contains(code))
            // The denial never turns into an executed local action and never
            // disturbs the result of another button.
            #expect(store.phase(request.key) == kept)
        }

        // An external action is a draft: no execution, no second request.
        store.press(other)
        await idle(store)
        guard case .succeeded(let draft) = store.phase(other.key) else {
            Issue.record("shadow response was not decoded"); return
        }
        #expect(draft.shadow && !draft.executed)
        #expect(draft.message.contains("草稿（未外发）"))

        // A service that claims an executed shadow is rejected as inconsistent.
        store.press(other)
        await idle(store)
        guard case .failed = store.phase(other.key) else {
            Issue.record("incoherent shadow response was accepted"); return
        }

        let snapshot = await transport.snapshot()
        #expect(snapshot.records.allSatisfy { $0.method == "POST" })
        #expect(snapshot.records.allSatisfy {
            $0.path == request.route || $0.path == other.route
        })
        // Every request was a submit; denials are never retried under another
        // key and the two shadow replies add nothing that could be an outbound
        // send. Only the first reply reports local execution.
        #expect(snapshot.records.count == 6)
        #expect(snapshot.accepted == 3)
    }

    @MainActor @Test func staleRetryAfterActionChange() async throws {
        // A panel update can change the action behind the same button ID. The
        // old failure then belongs to the old request: it must not leave a
        // "重试" that submits the new action without a user click.
        let first = PanelActionRequest.button(pluginID: "panel_a", panelID: "p",
                                              button: .init(id: "same", title: "Button", action: "first"))
        let second = PanelActionRequest.button(pluginID: "panel_a", panelID: "p",
                                               button: .init(id: "same", title: "Button", action: "second"))
        #expect(first.key == second.key)
        let transport = ActionTransport()
        await transport.queue(first.route, [.init(status: 409, body: try errorBody("CONFLICT"))])
        await transport.queue(second.route, [.init(status: 201, body: try actionBody(id: "second-once"))])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = PanelActionStore(client: client)

        store.press(first)
        await idle(store)
        guard case .failed = store.phase(for: first) else {
            Issue.record("the first action must fail"); return
        }
        // The panel now shows the new action; its button has no result yet.
        #expect(store.phase(for: second) == .idle)
        store.retry(second)
        await idle(store)
        var snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 1)
        #expect(snapshot.records.allSatisfy { $0.path == first.route })

        // Only a fresh click submits the new action, under its own key.
        store.press(second)
        await idle(store)
        snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 2)
        #expect(snapshot.records[1].path == second.route)
        #expect(snapshot.records[1].key != snapshot.records[0].key)
        guard case .succeeded = store.phase(for: second) else {
            Issue.record("a fresh click did not submit the new action"); return
        }
    }

    @MainActor @Test func staleRetryAfterAttemptChange() async throws {
        // The rerun button keeps its ID across attempts. A failure on attempt 1
        // must not be retried as attempt 2 after the node moves on.
        let first = PanelActionRequest.rerun(projectID: "project-a", nodeID: "build", expectedAttempt: 1)
        let second = PanelActionRequest.rerun(projectID: "project-a", nodeID: "build", expectedAttempt: 2)
        #expect(first.key == second.key)
        let transport = ActionTransport()
        await transport.queue(first.route, [.init(status: 409, body: try errorBody("CONFLICT")),
                                            .init(status: 201, body: try actionBody(id: "rerun-attempt-2"))])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = PanelActionStore(client: client)

        store.press(first)
        await idle(store)
        guard case .failed = store.phase(for: first) else {
            Issue.record("attempt 1 must fail"); return
        }
        #expect(store.phase(for: second) == .idle)
        store.retry(second)
        await idle(store)
        var snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 1)

        store.press(second)
        await idle(store)
        snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 2)
        let body = try jsonObject(snapshot.records[1].body)
        let arguments = try #require(body["arguments"] as? [String: Any])
        #expect(arguments["expected_attempt"] as? Int == 2)
        #expect(snapshot.records[1].key != snapshot.records[0].key)
    }

    @MainActor @Test func reopeningRightColumnKeepsSubmitsInFlight() async throws {
        // Collapsing the right column destroys its panel store. Rebuilding it
        // must reuse the shell's action store, so the still-running submit is
        // seen and the same button cannot send a second POST.
        let request = PanelActionRequest.rerun(projectID: "project-a", nodeID: "build", expectedAttempt: 1)
        let transport = ActionTransport()
        await transport.queue(request.route, [.init(status: 201, body: try actionBody(id: "opened")),
                                             .init(status: 201, body: try actionBody(id: "reopened"))])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }

        let shellActions = PanelActionStore(client: client)
        let opened = SidebarPanelStore(client: client, actions: shellActions)
        #expect(opened.actions === shellActions)
        opened.actions.press(request)
        #expect(shellActions.isRunning(request.key))

        // The second store stands for the right column rebuilt after a collapse.
        let reopened = SidebarPanelStore(client: client, actions: shellActions)
        #expect(reopened.actions === opened.actions)
        reopened.actions.press(request)
        await shellActions.waitForIdle()

        let snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 1)
        #expect(snapshot.accepted == 1)
    }

    @MainActor @Test func contextColumnUsesTheShellActionStore() throws {
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        let state = ShellState(preferences: preferences)
        let transport = ActionTransport()
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let actions = PanelActionStore(client: client)
        let column = ContextColumn(store: ProjectStore(snapshot: .fixture), state: state,
                                   actions: actions) {}
        #expect(column.panels.actions === actions)
    }

    @MainActor @Test func emptyTitleUsesFixedLabel() throws {
        #expect(!PanelDisplayText.acceptsTitle("", pluginID: "panel_a", panelID: "bulk"))
        let key = PanelKey(pluginID: "panel_a", panelID: "bulk")
        let failure = PanelFailure(key: key, title: "", error: .invalidPanel)
        #expect(failure.title == PanelFailure.fixedTitle)
    }

    @MainActor @Test func graphButtonsAreScopedToProject() async throws {
        let first = PanelActionRequest.rerun(projectID: "project-a", nodeID: "build", expectedAttempt: 1)
        let second = PanelActionRequest.rerun(projectID: "project-b", nodeID: "build", expectedAttempt: 1)
        #expect(first.key != second.key)
        let transport = ActionTransport()
        await transport.queue(first.route, [.init(status: 201, body: try actionBody(id: "first")),
                                            .init(status: 201, body: try actionBody(id: "second"))])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = PanelActionStore(client: client)
        store.press(first)
        #expect(!store.isRunning(second.key))
        store.press(second)
        await idle(store)
        #expect((await transport.snapshot()).records.count == 2)
        guard case .succeeded(let left) = store.phase(first.key),
              case .succeeded(let right) = store.phase(second.key) else {
            Issue.record("both independent projects must keep their own results"); return
        }
        #expect(left.actionID != right.actionID)
    }

    @MainActor @Test func lostResponseReplaysTheSameCommittedAction() async throws {
        let request = PanelActionRequest.rerun(projectID: "project-a", nodeID: "build", expectedAttempt: 1)
        let transport = ActionTransport()
        await transport.queue(request.route, [.init(status: 201, body: try actionBody(id: "once"))])
        await transport.loseSuccessResponse()
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = PanelActionStore(client: client)
        var callbacks = 0
        store.press(request) { callbacks += 1 }
        await idle(store)
        guard case .failed = store.phase(request.key) else {
            Issue.record("lost response must leave the result uncertain"); return
        }
        #expect(callbacks == 0)
        store.retry(request) { callbacks += 1 }
        await idle(store)
        #expect(callbacks == 1)
        let snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 2)
        #expect(snapshot.records[0].key == snapshot.records[1].key)
        #expect(snapshot.accepted == 1)
        guard case .succeeded(let result) = store.phase(request.key) else {
            Issue.record("replay did not return the original action"); return
        }
        #expect(result.actionID == "once")
    }

    @Test func shadowResultsMustDescribeTheServiceOutcome() throws {
        func result(effect: String = "external", outcome: String, status: String,
                    shadow: Bool = true, executed: Bool = false) throws -> PanelActionResult {
            let bytes = try actionBody(id: "result", effect: effect, outcome: outcome,
                                       status: status, shadow: shadow, executed: executed)
            return PanelActionResult(try JSONDecoder().decode(AnpaiAPI.Action.self, from: bytes))
        }
        let forged = try result(outcome: "allow", status: "succeeded", shadow: false, executed: true)
        #expect(!forged.isCoherent)
        let denied = try result(outcome: "deny", status: "denied")
        #expect(denied.message.contains("拒绝"))
        #expect(!denied.message.contains("草稿"))
        let pending = try result(outcome: "decision", status: "awaiting_decision")
        #expect(pending.message.contains("等待"))
        #expect(!pending.message.contains("草稿"))
        let unknown = try result(outcome: "allow", status: "unknown")
        #expect(unknown.message.contains("未知"))
        #expect(!unknown.message.contains("草稿"))
    }

    @Test func unsafeErrorCodesKeepTheHTTPStatus() {
        for code in ["FORBIDDEN\u{1b}]0;unclosed", String(repeating: "x", count: 262_145)] {
            let failure = PanelActionFailure(APIClientError.remote(status: 403, code: code))
            #expect(failure.message.contains("HTTP 403"))
            #expect(!hasControls(failure.message))
            #expect(failure.message.contains("内容无效或超出本机上限"))
        }
    }

    @MainActor @Test func graphRecoverySurvivesFreshPanelStore() async throws {
        let node = try JSONDecoder().decode(GraphNode.self, from: Data(
            #"{"id":"build","short_name":null,"status":"running","latest_attempt":2,"rerun_recoverable":true}"#.utf8))
        let oldNode = try JSONDecoder().decode(GraphNode.self, from: Data(
            #"{"id":"build","short_name":null,"status":"running","latest_attempt":2}"#.utf8))
        #expect(node.recoverableRerunAttempt == 1)
        #expect(oldNode.recoverableRerunAttempt == nil)
        let request = PanelActionRequest.rerun(projectID: "fixture-project", nodeID: node.id,
                                               expectedAttempt: try #require(node.recoverableRerunAttempt))
        #expect(request.arguments["expected_attempt"] == .integer(1))
        let transport = ActionTransport()
        await transport.queue(request.route, [.init(status: 201,
            body: try actionBody(id: "original-action", status: "succeeded"))])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let freshStore = PanelActionStore(client: client)
        freshStore.press(request)
        await idle(freshStore)
        guard case .succeeded(let result) = freshStore.phase(for: request) else {
            Issue.record("fresh panel could not recover the server action"); return
        }
        #expect(result.actionID == "original-action")
        let snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 1)
        #expect(snapshot.records[0].key != nil)
    }

    @MainActor @Test func graphDefinitiveRefusalOffersFreshClick() async throws {
        let request = PanelActionRequest.rerun(projectID: "fixture-project", nodeID: "build", expectedAttempt: 1)
        let transport = ActionTransport()
        await transport.queue(request.route, [.init(status: 409, body: try errorBody("GRAPH_RERUN_NOT_STARTED")),
                                            .init(status: 201, body: try actionBody(id: "fresh-rerun"))])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = PanelActionStore(client: client)
        store.press(request)
        await idle(store)
        guard case .failed = store.phase(for: request) else {
            Issue.record("selection refusal must remain visible"); return
        }
        #expect(store.pendingRerun(projectID: "fixture-project", nodeID: "build",
                                   status: "rework", latestAttempt: 1) == nil)
        store.press(request)
        await idle(store)
        let snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 2)
        #expect(snapshot.records[0].key != snapshot.records[1].key)
        guard case .succeeded(let result) = store.phase(for: request) else {
            Issue.record("a fresh click should start"); return
        }
        #expect(result.actionID == "fresh-rerun")
    }

    @MainActor @Test func graphUnknownKeepsOriginalRetryAfterRefresh() async throws {
        let request = PanelActionRequest.rerun(projectID: "fixture-project", nodeID: "build", expectedAttempt: 1)
        let transport = ActionTransport()
        await transport.queue(request.route, [.init(status: 201,
            body: try actionBody(id: "fixture-rerun", status: "unknown"))])
        let (client, directory) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = PanelActionStore(client: client)
        store.press(request)
        await idle(store)
        guard case .succeeded(let result) = store.phase(for: request) else {
            Issue.record("unknown outcome was not displayed"); return
        }
        #expect(result.message.contains("待核对"))
        let unconfirmed = PanelActionFailure(APIClientError.remote(status: 409, code: "GRAPH_RERUN_UNCONFIRMED"))
        #expect(unconfirmed.message.contains("待核对"))
        #expect(store.pendingRerun(projectID: "fixture-project", nodeID: "build",
                                   status: "running", latestAttempt: 2) == request)
        #expect(store.pendingRerun(projectID: "another-project", nodeID: "build",
                                   status: "running", latestAttempt: 2) == nil)
        #expect(store.pendingRerun(projectID: "fixture-project", nodeID: "build",
                                   status: "running", latestAttempt: 3) == nil)
        store.retry(request)
        await idle(store)
        let snapshot = await transport.snapshot()
        #expect(snapshot.records.count == 2)
        #expect(snapshot.records[0].key == snapshot.records[1].key)
    }

    @MainActor @Test func titleOverRemainingBudgetUsesFixedLabel() throws {
        // `panel_a/bulk` already spends 11 bytes of the 262,144-byte panel
        // budget on its identifiers; a 262,140-byte title cannot fit even
        // though the title alone is under the per-panel limit.
        let key = PanelKey(pluginID: "panel_a", panelID: "bulk")
        let tooLong = String(repeating: "a", count: PluginPanel.maxInputBytes - key.pluginID.utf8.count
                                        - key.panelID.utf8.count + 7)
        #expect(tooLong.utf8.count < PluginPanel.maxInputBytes)
        #expect(!PanelDisplayText.acceptsTitle(tooLong, pluginID: key.pluginID, panelID: key.panelID))
        let failure = PanelFailure(key: key, title: tooLong, error: .invalidData)
        #expect(failure.title == PanelFailure.fixedTitle)

        // Exactly the remaining budget is still admissible.
        let fits = String(repeating: "a", count: PluginPanel.maxInputBytes - key.pluginID.utf8.count
                                          - key.panelID.utf8.count)
        #expect(PanelDisplayText.acceptsTitle(fits, pluginID: key.pluginID, panelID: key.panelID))

        // A 262,140-byte title for panel_a/bulk is the review's counterexample.
        let reviewed = String(repeating: "a", count: 262_140)
        #expect(!PanelDisplayText.acceptsTitle(reviewed, pluginID: "panel_a", panelID: "bulk"))
    }
}
