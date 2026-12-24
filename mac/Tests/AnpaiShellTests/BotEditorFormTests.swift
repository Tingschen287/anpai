import Foundation
import Testing
@testable import AnpaiShell

private struct StubReply: Sendable { let status: Int; let body: Data }
private actor BotEditorTransport: APITransport {
    private(set) var requests: [URLRequest] = []
    private var writes: [Int]
    private let connectors: [(String, String?)]
    private let bots: [[String: Any]]
    init(writes: [Int] = [200], connectors: [(String, String?)] = [], bots: [[String: Any]] = []) {
        self.writes = writes; self.connectors = connectors; self.bots = bots
    }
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
    @Test func closingTracksTheDraftAndWaitsForAnUnconfirmedSave() async throws {
        let (client, token) = try client(BotEditorTransport(writes: [0]))
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: try decodedBot(bot()))
        #expect(!editor.isDirty && editor.closeDisposition == .dismiss)
        editor.name += " "
        #expect(!editor.isDirty && editor.closeDisposition == .dismiss)
        editor.brief = "新的说明"
        #expect(editor.isDirty && editor.closeDisposition == .confirmDiscard)
        editor.brief = "说明"
        #expect(!editor.isDirty && editor.closeDisposition == .dismiss)
        editor.brief = "再改一次"
        #expect(await editor.save() == nil)
        #expect(editor.isDirty && editor.closeDisposition == .blocked)
    }

    @Test func loadingChoosesAnAvailableDefaultOnlyForAnUntouchedNewDraft() async throws {
        var sample = bot()
        sample["executors"] = [["cli": "codex", "model": "local-model", "effort": "high"]]
        let transport = BotEditorTransport(connectors: [("claude-code", "不可用"), ("codex", nil)], bots: [sample])
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let fresh = BotEditorModel(client: client, bot: nil)
        await fresh.load()
        #expect(fresh.executors.first?.cli == "codex")
        #expect(fresh.executors.first?.model == "local-model")
        #expect(!fresh.isDirty && fresh.closeDisposition == .dismiss)

        let edited = BotEditorModel(client: client, bot: nil)
        edited.name = "新员工"
        await edited.load()
        #expect(edited.executors.first?.cli == "claude-code")
        #expect(edited.isDirty && edited.closeDisposition == .confirmDiscard)

        let existing = BotEditorModel(client: client, bot: try decodedBot(bot()))
        await existing.load()
        #expect(existing.executors.first?.cli == "claude-code")
        #expect(!existing.isDirty && existing.closeDisposition == .dismiss)
    }

    @Test func movingAndRemovingExecutorsKeepOrderAndProtectTheLastRow() throws {
        let (client, token) = try client(BotEditorTransport())
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        let first = try #require(editor.executors.first)
        let second = BotEditorModel.ExecutorRow(cli: "codex", model: "sample", effort: "medium")
        editor.removeExecutor(first.id)
        #expect(editor.executors.map(\.id) == [first.id] && !editor.isDirty)
        editor.executors.append(second)
        editor.moveExecutor(first.id, by: -1)
        #expect(editor.executors.map(\.id) == [first.id, second.id])
        editor.moveExecutor(first.id, by: 1)
        #expect(editor.executors.map(\.id) == [second.id, first.id] && editor.isDirty)
        editor.leftExecutorBoxes.insert(second.id)
        editor.removeExecutor(second.id)
        #expect(editor.executors.map(\.id) == [first.id] && !editor.isDirty)
        #expect(!editor.leftExecutorBoxes.contains(second.id))
    }

    @Test func pickedDirectoriesResolveRelativeToTheWorkspace() {
        let root = URL(fileURLWithPath: "/private/tmp/anpai-sample-workspace", isDirectory: true)
        let child = root.appendingPathComponent("nested")
        let outside = URL(fileURLWithPath: "/private/tmp/anpai-outside")
        #expect(WorkspacePath.displayPickedDirectory(child, workspace: root) == child.path)
        #expect(WorkspacePath.displayPickedDirectory(outside, workspace: root) == outside.path)
        #expect(WorkspacePath.relative(child.path, workspace: root) == "nested")
        #expect(WorkspacePath.relative(outside.path, workspace: root) == nil)
    }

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

    @Test func unconfirmedSaveRetriesTheSameRequestAndALaterRefusalIsShown() async throws {
        let transport = BotEditorTransport(writes: [0, 422]); let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.name = "新人"; editor.brief = "负责安排"; editor.studio = "ai"
        #expect(await editor.save() == nil && editor.error == "没确认保存" && editor.retryAvailable)
        #expect(await editor.save() == nil)
        // The refusal answers the retry: its own sentence is shown and nothing is left to retry.
        #expect(editor.error == "没保存上：提交的内容不对" && !editor.retryAvailable)
        let writes = await transport.requests.filter { $0.httpMethod == "POST" }
        #expect(writes.count == 2 && writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(writes[0].httpBody == writes[1].httpBody)
    }

    @Test func versionConflictOffersTheLatestAndDefinitiveFailuresClearThePendingSave() async throws {
        var latest = bot(); latest["name"] = "别处改的"; latest["version"] = 2
        let transport = BotEditorTransport(writes: [409, 422], connectors: [("claude-code", nil)], bots: [latest])
        let (client, token) = try client(transport); defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: try decodedBot(bot()))
        editor.name = "我的改动"
        #expect(await editor.save() == nil && editor.conflict && editor.error == "刚被别处改过" && !editor.retryAvailable && editor.isDirty)
        await editor.loadLatest()
        #expect(editor.name == "别处改的" && editor.original?.version == 2 && !editor.conflict && editor.error == nil && !editor.isDirty)
        editor.brief = "又改了"
        #expect(await editor.save() == nil && editor.error == "没保存上：提交的内容不对" && !editor.retryAvailable)
        #expect(!BotEditorModel(client: client, bot: try decodedBot(bot())).retryAvailable)
    }

    @Test func serviceRefusalKeepsTheRawCodeForTheDetailLineOnly() async throws {
        let transport = BotEditorTransport(writes: [422]); let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.name = "新人"; editor.brief = "负责安排"; editor.studio = "ai"
        #expect(await editor.save() == nil)
        #expect(editor.error == "没保存上：提交的内容不对" && editor.errorDetail == "CONFLICT · 422")
    }

    @Test func avatarPickerKeepsCircleDefaultTracksEditsAndPersistsSafeToken() async throws {
        let transport = BotEditorTransport(writes: [200])
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: try decodedBot(bot()))
        #expect(editor.avatar == BotAvatarStyle.defaultAvatar && !editor.isDirty)

        editor.selectAvatarShape(.arch)
        editor.selectAvatarTint(.emerald)
        #expect(editor.avatar == "arch:emerald" && editor.isDirty)
        #expect(editor.selectedAvatarPair?.shape == .arch && editor.selectedAvatarPair?.tint == .emerald)

        let saved = try #require(await editor.save())
        #expect(saved.avatar == "arch:emerald")

        editor.selectAvatarAuto()
        #expect(editor.avatar == "circle" && !editor.isDirty)
    }

    @Test func embeddedStaffEditorDefaultsToWorkerAppliesSavedAndDiscardsChanges() async throws {
        let transport = BotEditorTransport(writes: [200])
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }

        let creator = BotEditorModel(client: client, bot: nil, defaultRole: "worker")
        #expect(creator.role == "worker" && !creator.isDirty)

        let editor = BotEditorModel(client: client, bot: try decodedBot(bot()))
        editor.name = "临时改名"
        #expect(editor.isDirty)
        editor.discardChanges()
        #expect(!editor.isDirty && editor.name == "主管")

        editor.name = "新名称"
        let saved = try #require(await editor.save())
        editor.applySaved(saved)
        #expect(!editor.isDirty && editor.original?.version == 2 && editor.name == "新名称")
    }
}
