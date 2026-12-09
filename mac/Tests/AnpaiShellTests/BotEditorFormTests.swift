import Foundation
import Testing
@testable import AnpaiShell

private struct StubReply: Sendable { let status: Int; let body: Data }
private actor BotEditorTransport: APITransport {
    private(set) var requests: [URLRequest] = []
    private var writes: [Int]
    private let connectors: [(String, String?)]
    private let bots: [[String: Any]]
    private let holdWrites: Bool
    private var held: [CheckedContinuation<Void, Never>] = []
    init(writes: [Int] = [200], connectors: [(String, String?)] = [], bots: [[String: Any]] = [], holdWrites: Bool = false) {
        self.writes = writes; self.connectors = connectors; self.bots = bots; self.holdWrites = holdWrites
    }
    var writeCount: Int { requests.filter { $0.httpMethod == "POST" || $0.httpMethod == "PUT" }.count }
    func releaseWrites() { held.forEach { $0.resume() }; held = [] }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let path = request.url!.path
        func reply(_ value: Any, _ status: Int = 200) throws -> (Data, HTTPURLResponse) {
            (try JSONSerialization.data(withJSONObject: value), HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
        }
        if path == "/v1/connectors" {
            let caps: [String: Any] = ["resume": NSNull(), "stream_json": NSNull(), "interrupt": NSNull(), "json_schema": NSNull(),
                "sandbox": "unknown", "native_resume_exclusive": NSNull(), "plan_mode_read_only": NSNull(), "service_lease_required": true]
            return try reply(["items": connectors.map { ["id": $0.0, "version": NSNull(), "capabilities": caps,
                                                         "unavailable_reason": $0.1 as Any? ?? NSNull()] as [String: Any] }])
        }
        if request.httpMethod == "GET" && path == "/v1/bots" { return try reply(["items": bots]) }
        if request.httpMethod == "GET" && path.hasPrefix("/v1/bots/") { return try reply(bots[0]) }
        if holdWrites { await withCheckedContinuation { held.append($0) } }
        let status = writes.isEmpty ? 200 : writes.removeFirst()
        if status == 0 { throw URLError(.networkConnectionLost) }
        if status != 200 { return try reply(["error": ["code": "CONFLICT", "message": "m", "request_id": "r"]], status) }
        var bot = try JSONSerialization.jsonObject(with: request.httpBody!) as! [String: Any]
        bot["id"] = "b9"; bot["version"] = 2
        return try reply(bot)
    }
}
private func client(_ transport: BotEditorTransport) throws -> (APIClient, URL) {
    let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try Data("test-token".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    return (try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport), token)
}
private func bot(model: String = "sonnet", effort: String = "high") -> [String: Any] {
    ["id": "b9", "name": "主管", "avatar": "circle", "type": "worker", "mode": "oneshot", "version": 1,
     "executors": [["cli": "claude-code", "model": model, "effort": effort]], "studio": "ai", "brief": "说明",
     "listen": ["version": 1, "rules": []], "trust": "owner"]
}
private func decodedBot(_ value: [String: Any]) throws -> AnpaiAPI.Bot {
    try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: value))
}

@MainActor struct BotEditorFormTests {
    @Test func effortLevelsKeepStoredValuesAndShowChineseNames() {
        #expect(EffortLevel.allCases.map(\.rawValue) == ["low", "medium", "high", "xhigh", "max"])
        #expect(EffortLevel.allCases.map(\.label) == ["低", "中", "高", "更高", "最高"])
    }

    @Test func missingBoxesGetTheirOwnHintAfterSaveAndNoRequestIsSent() async throws {
        let transport = BotEditorTransport(); let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        #expect(editor.problems.isEmpty)
        #expect(await editor.save() == nil)
        let row = try #require(editor.executors.first)
        editor.executors[0].model = ""
        #expect(editor.problems[.name] == "起个名字" && editor.problems[.brief] == "写几句这位员工负责什么")
        #expect(editor.problems[.model(row.id)] == "填一个模型" && editor.error == nil && editor.focusRequest == .name)
        #expect(await transport.requests.isEmpty)
        editor.name = "新人"
        #expect(editor.problems[.name] == nil && editor.problems[.brief] != nil)
        editor.studio = "/outside/the/workspace"
        #expect(editor.problems[.studio] == "工作目录要在工作空间里面")
        editor.studio = ""
        #expect(editor.problems[.studio] == "选一个工作目录")
    }

    @Test func unregisteredExecutorIsFlaggedOnceTheListIsKnown() async throws {
        let transport = BotEditorTransport(connectors: [("claude-code", nil), ("grok", "grok CLI executable not found or not executable")])
        let (client, token) = try client(transport); defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.executors[0].cli = "nope"; editor.leftExecutorBoxes.insert(editor.executors[0].id)
        #expect(editor.problems.isEmpty)
        await editor.load()
        #expect(editor.problems[.cli(editor.executors[0].id)] == "执行者 nope 未注册")
        #expect(editor.executorChoices.map(\.title) == ["claude-code", "grok（找不到可执行的 CLI）"])
        #expect(editor.executorChoices.map(\.available) == [true, false])
    }

    @Test func modelCandidatesComeFromEmployeesUsingTheSameExecutor() async throws {
        let transport = BotEditorTransport(bots: [bot(model: "a"), bot(model: "b"), bot(model: "b")])
        let (client, token) = try client(transport); defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        await editor.load()
        #expect(editor.modelChoices(for: "claude-code") == ["b", "a"] && editor.modelChoices(for: "other").isEmpty)
        #expect(editor.unlistedEffort(.init(cli: "x", model: "y", effort: "default")) == "default")
        #expect(editor.unlistedEffort(.init(cli: "x", model: "y", effort: "xhigh")) == nil)
    }

    @Test func unconfirmedSaveSurvivesClosingAndRetriesWithTheSameKey() async throws {
        let transport = BotEditorTransport(writes: [0, 200]); let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let store = PendingBotWriteStore()
        let first = BotEditorModel(client: client, bot: nil, store: store)
        first.name = "新人"; first.brief = "负责安排"; first.studio = "ai"
        #expect(await first.save() == nil && first.error == "没确认保存" && first.retryAvailable)
        let reopened = BotEditorModel(client: client, bot: nil, store: store)
        #expect(reopened.retryAvailable && reopened.error == "上次没确认保存成功" && reopened.name == "新人" && reopened.studio.hasSuffix("ai"))
        #expect(await reopened.save() != nil && !reopened.retryAvailable && reopened.error == nil)
        let writes = await transport.requests.filter { $0.httpMethod == "POST" }
        #expect(writes.count == 2 && writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(writes[0].httpBody == writes[1].httpBody)
        #expect(!BotEditorModel(client: client, bot: nil, store: store).retryAvailable)
    }

    @Test func versionConflictOffersTheLatestAndDefinitiveFailuresClearThePendingSave() async throws {
        var latest = bot(); latest["name"] = "别处改的"; latest["version"] = 2
        let transport = BotEditorTransport(writes: [409, 422], connectors: [("claude-code", nil)], bots: [latest])
        let (client, token) = try client(transport); defer { try? FileManager.default.removeItem(at: token) }
        let store = PendingBotWriteStore()
        let editor = BotEditorModel(client: client, bot: try decodedBot(bot()), store: store)
        editor.name = "我的改动"
        #expect(await editor.save() == nil && editor.conflict && editor.error == "刚被别处改过" && !editor.retryAvailable && editor.isDirty)
        await editor.loadLatest()
        #expect(editor.name == "别处改的" && editor.original?.version == 2 && !editor.conflict && editor.error == nil && !editor.isDirty)
        editor.brief = "又改了"
        #expect(await editor.save() == nil && editor.error == "没保存上：提交的内容不对" && !editor.retryAvailable)
        #expect(!BotEditorModel(client: client, bot: try decodedBot(bot()), store: store).retryAvailable)
    }

    @Test func reopenedEditorCannotResendWhileTheClosedOnesSaveIsStillOnTheWire() async throws {
        let transport = BotEditorTransport(writes: [200], holdWrites: true); let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let store = PendingBotWriteStore()
        let first = BotEditorModel(client: client, bot: nil, store: store)
        first.name = "新人"; first.brief = "负责安排"; first.studio = "ai"
        let sending = Task { await first.save() }
        for _ in 0..<200 where await transport.writeCount == 0 { await Task.yield() }
        #expect(await transport.writeCount == 1)
        first.closed = true
        // Reopened while the first request is unanswered: it shows the same save and must not send it again.
        let reopened = BotEditorModel(client: client, bot: nil, store: store)
        #expect(reopened.retryAvailable && reopened.isBusy && reopened.shownError == "上次没确认保存成功")
        #expect(await reopened.save() == nil)
        #expect(await transport.writeCount == 1)
        await transport.releaseWrites()
        #expect(await sending.value != nil)
        #expect(!reopened.isBusy && !reopened.retryAvailable && reopened.shownError == nil)
        #expect(await transport.writeCount == 1)
    }

    @Test func aLateReceiptCannotClearANewerSavesRecord() throws {
        let store = PendingBotWriteStore()
        let input = AnpaiAPI.BotInput(name: "n", avatar: "circle", type: "worker", mode: "oneshot", executors: [],
                                      studio: "ai", brief: "b", listen: .init(version: 1, rules: []), trust: "owner")
        let older = BotEditorModel.PendingWrite(input: input, key: "A", botID: nil, version: nil)
        let newer = BotEditorModel.PendingWrite(input: input, key: "B", botID: nil, version: nil)
        store.set(older, for: "new"); store.begin("new", key: "A")
        store.set(newer, for: "new"); store.begin("new", key: "B")
        store.clear("new", ifKey: "A"); store.end("new", key: "A")
        #expect(store.pending("new") == newer && store.isSending("new"))
        store.clear("new", ifKey: "B"); store.end("new", key: "B")
        #expect(store.pending("new") == nil && !store.isSending("new"))
    }

    @Test func aSaveFinishingAfterTheSheetClosedDoesNotReachTheSheetsOwner() async throws {
        let transport = BotEditorTransport(writes: [200, 200]); let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        var foreground = 0, background = 0
        let closed = BotEditorModel(client: client, bot: nil)
        closed.name = "新人"; closed.brief = "负责安排"; closed.studio = "ai"; closed.closed = true
        #expect(await closed.saveAndDeliver(foreground: { _ in foreground += 1 }, background: { _ in background += 1 }) == false)
        #expect(foreground == 0 && background == 1)
        let open = BotEditorModel(client: client, bot: nil)
        open.name = "新人"; open.brief = "负责安排"; open.studio = "ai"
        #expect(await open.saveAndDeliver(foreground: { _ in foreground += 1 }, background: { _ in background += 1 }))
        #expect(foreground == 1 && background == 1)
    }

    @Test func serviceRefusalKeepsTheRawCodeForTheDetailLineOnly() async throws {
        let transport = BotEditorTransport(writes: [422]); let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.name = "新人"; editor.brief = "负责安排"; editor.studio = "ai"
        #expect(await editor.save() == nil)
        #expect(editor.error == "没保存上：提交的内容不对" && editor.errorDetail == "CONFLICT · 422")
    }
}
