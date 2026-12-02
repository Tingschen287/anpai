import Foundation
import Testing
@testable import AnpaiShell

private func decode<T: Decodable>(_ type: T.Type, _ object: Any) throws -> T {
    try JSONDecoder().decode(type, from: JSONSerialization.data(withJSONObject: object))
}
private let reference: [String: String] = ["path": "content/note", "sha256": String(repeating: "a", count: 64)]
private let failureRef = ["path": "content/graph-failure", "sha256": String(repeating: "b", count: 64)]
private let recoveryRef = ["path": "content/graph-recovery", "sha256": String(repeating: "c", count: 64)]
private func botFixture() -> [String: Any] {
    ["id": "b1", "name": "主管", "avatar": "circle", "type": "lead", "mode": "resident", "version": 3,
     "executors": [["cli": "claude-code", "model": "sonnet", "effort": "high"]], "studio": "ai", "brief": "说明",
     "listen": ["version": 1, "rules": []], "trust": "owner"]
}
private actor M2Transport: APITransport {
    var requests: [URLRequest] = []
    var loseFirstWrite = true
    var badTask = false
    var retainedOnly = false
    var graphWork = false
    var graphRecovered = false
    let unavailableConnector: Bool
    init(unavailableConnector: Bool = false) { self.unavailableConnector = unavailableConnector }
    func breakTaskRow() { badTask = true }
    func pruneStream() { retainedOnly = true }
    func showGraphWork() { graphWork = true }
    func recoverGraphWork() { graphRecovered = true }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let path = request.url!.path
        var status = 200
        var value: Any
        if unavailableConnector && request.httpMethod == "POST" {
            status = 409
            value = ["error": ["code": "CONFLICT", "message": "synthetic private detail", "request_id": "r"]]
        } else if path == "/v1/connectors" {
            let caps: [String: Any] = ["resume": NSNull(), "stream_json": NSNull(), "interrupt": NSNull(),
                "json_schema": NSNull(), "sandbox": "unknown", "native_resume_exclusive": NSNull(),
                "plan_mode_read_only": NSNull(), "service_lease_required": true]
            value = ["items": [["id": "grok", "version": NSNull(), "capabilities": caps,
                                "unavailable_reason": "grok CLI executable not found or not executable"]]]
        } else if request.httpMethod == "POST" || request.httpMethod == "PUT" {
            if loseFirstWrite { loseFirstWrite = false; throw URLError(.networkConnectionLost) }
            var bot = try JSONSerialization.jsonObject(with: request.httpBody!) as! [String: Any]
            bot["id"] = "b1"; bot["version"] = 4; value = bot
        } else if path == "/v1/tasks" {
            let task: [String: Any] = ["id": "t1", "title": "一件活", "owner_bot": "b1", "change": true,
                "line_id": NSNull(), "graph_ref": graphWork ? ["project": "demo", "node": "build"] : NSNull(),
                "state": "waiting", "evidence": [reference],
                "external_ref": NSNull(), "created_by": "owner", "revision": 1]
            value = ["items": badTask ? [[:], task] : [task], "next_after": NSNull()]
        } else if path == "/v1/tasks/t1/runs" {
            let run: [String: Any] = ["id": "r1", "task_id": "t1", "executor": "b1", "model": "sonnet", "effort": "high",
                "status": "done", "tokens_in": NSNull(), "tokens_out": NSNull(), "out_dir": "output", "verdict": "pending",
                "session_id": "s1", "bot_version": 3, "task_revision": 1]
            value = ["items": [run], "next_after": NSNull()]
        } else if path == "/v1/tasks/t1/reviews" {
            value = ["items": [["id": "v1", "task_id": "t1", "revision": 1, "verdict": "rework", "notes_ref": reference,
                               "reviewer_bot": "b2", "run_watermark": 1]], "next_after": NSNull()]
        } else if path == "/v1/sessions/s1/messages" {
            let message: [String: Any] = ["mid": "m1", "thread": "t1", "to": "b1", "kind": "handoff", "body_ref": reference,
                                           "from": "b1", "trust": "owner", "hop": 0]
            var rows: [[String: Any]] = [
                ["seq": 1, "session_id": "s1", "created_at": "2026-11-10T10:31:00Z", "turn_id": "r1", "message": message]
            ]
            if graphWork {
                let notices = [("r1", "t1", "@anpai-graph-handoff", failureRef)]
                    + (graphRecovered ? [("r1", "t1", "@anpai-graph-handoff", recoveryRef)] : [])
                    + [("old-turn", "t1", "@anpai-graph-handoff", reference),
                       ("r1", "t2", "@anpai-graph-handoff", reference), ("r1", "t1", "b1", reference)]
                for (turn, thread, sender, ref) in notices {
                    let id = rows.count + 1
                    let notice: [String: Any] = ["mid": "notice-\(id)", "thread": thread, "to": "b1",
                        "kind": "notice", "body_ref": ref, "from": sender, "trust": "owner", "hop": 0]
                    rows.append(["seq": id, "session_id": "s1", "created_at": "2026-11-10T10:31:00Z",
                                 "turn_id": turn, "message": notice])
                }
            }
            value = ["items": rows, "next_after": NSNull()]
        } else if path == "/v1/sessions/s1/turns/r1" {
            value = ["id": "r1", "session_id": "s1", "state": "succeeded", "started_at": "2026-11-10T10:31:00Z"]
        } else if path == "/v1/stream/events" {
            let after = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems?.first(where: { $0.name == "after" })?.value
            if retainedOnly {
                let cursor = Int(after ?? "") ?? -1
                if cursor < 3 { throw APIClientError.remote(status: 410, code: "CURSOR_EXPIRED") }
                let rows: [[String: Any]] = [
                    ["seq": 4, "type": "session.output",
                     "data": ["session_id": "s1", "turn_id": "old", "offset": 0, "chunk": "保留", "late": false]],
                    ["seq": 5, "type": "session.turn_event",
                     "data": ["session_id": "s1", "turn_id": "old", "kind": "tool_call", "late": false,
                              "payload": ["id": "tool", "name": "Bash"]]],
                    ["seq": 6, "type": "session.turn_event",
                     "data": ["session_id": "s1", "turn_id": "old", "kind": "tool_result", "late": false,
                              "payload": ["tool_use_id": "tool"]]],
                    ["seq": 7, "type": "session.output",
                     "data": ["session_id": "s1", "turn_id": "old", "offset": 6, "chunk": "实时", "late": false]]
                ]
                value = ["items": rows.filter { ($0["seq"] as! Int) > cursor }.map {
                    $0.merging(["epoch": "e", "version": 1]) { first, _ in first }
                }, "next_after": NSNull()]
                return (try JSONSerialization.data(withJSONObject: value),
                        HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
            }
            let isCall = after == "0"
            let payload: [String: Any] = isCall ? ["id": "tool", "name": "Bash", "input": ["command": "anpai ask"]]
                : ["tool_use_id": "tool", "content": "完成", "is_error": false]
            let event: [String: Any] = ["version": 1, "epoch": "e", "seq": isCall ? 1 : 2, "type": "session.turn_event",
                "data": ["session_id": "s1", "turn_id": "old", "kind": isCall ? "tool_call" : "tool_result", "late": false, "payload": payload]]
            let output: [String: Any] = ["version": 1, "epoch": "e", "seq": 3, "type": "session.output",
                "data": ["session_id": "s1", "turn_id": "old", "offset": 0, "chunk": "保留", "late": false]]
            let later: [String: Any] = ["version": 1, "epoch": "e", "seq": 4, "type": "session.output",
                "data": ["session_id": "s1", "turn_id": "old", "offset": 6, "chunk": "实时", "late": false]]
            value = ["items": isCall ? [event] : [event, output, later], "next_after": isCall ? 1 : NSNull()] as [String: Any]
        } else if path == "/v1/content/\(failureRef["sha256"]!)" {
            value = ["body_ref": failureRef, "text": "Graph 第 3 次尝试提交失败。", "media_type": "text/plain"]
        } else if path == "/v1/content/\(recoveryRef["sha256"]!)" {
            value = ["body_ref": recoveryRef, "text": "Graph 第 3 次尝试提交已确认。", "media_type": "text/plain"]
        } else if path.hasPrefix("/v1/content/") {
            value = ["body_ref": reference, "text": "验收内容", "media_type": "text/plain"]
        } else { throw URLError(.badServerResponse) }
        return (try JSONSerialization.data(withJSONObject: value), HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
    }
}
private func client(unavailableConnector: Bool = false) throws -> (APIClient, M2Transport, URL) {
    let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try Data("test-token".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let transport = M2Transport(unavailableConnector: unavailableConnector)
    return (try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport), transport, token)
}

@MainActor struct M2InterfaceTests {
    private func savingCodexExecutors(_ edit: (BotEditorModel) -> Void) async throws -> [[String: Any]] {
        let (client, transport, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        var fixture = botFixture()
        fixture["executors"] = [
            ["cli": "codex", "model": "gpt-6-luna", "effort": "high",
             "reasoning": ["default": "高", "min": "低", "max": "最高"]],
            ["cli": "grok", "model": "fixture", "effort": "low",
             "reasoning": ["default": "中", "min": "中", "max": "更高"]],
            ["cli": "remove", "model": "fixture", "effort": "low"]
        ]
        let editor = BotEditorModel(client: client, bot: try decode(AnpaiAPI.Bot.self, fixture))
        edit(editor)
        _ = await editor.save()
        let request = try #require(await transport.requests.first)
        #expect(request.httpMethod == "PUT")
        let data = try #require(request.httpBody)
        let body = try #require(JSONSerialization.jsonObject(with: data) as? [String: Any])
        return try #require(body["executors"] as? [[String: Any]])
    }

    @Test func changingCodexToACPDoesNotSendOldReasoning() async throws {
        let executors = try await savingCodexExecutors { editor in
            editor.executors[0].cli = "acp"
            editor.executors[0].effort = "default"
        }
        let executor = try #require(executors.first)
        #expect(executor["cli"] as? String == "acp")
        #expect(executor["model"] as? String == "gpt-6-luna")
        #expect(executor["effort"] as? String == "default")
        #expect(executor["reasoning"] == nil)
    }

    @Test func changingModelDoesNotSendOldReasoning() async throws {
        let executors = try await savingCodexExecutors { editor in
            editor.executors[0].model = "different-model"
        }
        let executor = try #require(executors.first)
        #expect(executor["cli"] as? String == "codex")
        #expect(executor["model"] as? String == "different-model")
        #expect(executor["reasoning"] == nil)
    }

    @Test func changingOnlyEffortPreservesReasoning() async throws {
        let executors = try await savingCodexExecutors { editor in
            editor.executors[0].effort = "low"
        }
        let executor = try #require(executors.first)
        #expect(executor["effort"] as? String == "low")
        #expect(executor["reasoning"] as? [String: String] == ["default": "高", "min": "低", "max": "最高"])
    }

    @Test func restoringOriginalCLIPreservesReasoning() async throws {
        let executors = try await savingCodexExecutors { editor in
            editor.executors[0].cli = "acp"
            editor.executors[0].cli = "codex"
        }
        let executor = try #require(executors.first)
        #expect(executor["cli"] as? String == "codex")
        #expect(executor["reasoning"] as? [String: String] == ["default": "高", "min": "低", "max": "最高"])
    }

    @Test func changingOneExecutorAfterReorderingKeepsOtherRowsReasoning() async throws {
        let executors = try await savingCodexExecutors { editor in
            editor.executors.swapAt(0, 1)
            editor.executors[1].cli = "acp"
            editor.executors[1].effort = "default"
            editor.executors.remove(at: 2)
            editor.executors.append(.init(cli: "new", model: "fixture", effort: "low"))
        }
        #expect(executors.map { $0["cli"] as? String } == ["grok", "acp", "new"])
        #expect(executors[0]["reasoning"] as? [String: String] == ["default": "中", "min": "中", "max": "更高"])
        #expect(executors[1]["reasoning"] == nil)
        #expect(executors[2]["reasoning"] == nil)
    }

    @Test func editingNamePreservesReasoningAndUneditedContractFields() async throws {
        let (client, transport, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        let reasoning = ["default": "高", "min": "低", "max": "最高"]
        var fixture = botFixture()
        fixture["executors"] = [["cli": "claude-code", "model": "sonnet", "effort": "high", "reasoning": reasoning]]
        fixture["avatar"] = "diamond"; fixture["trust"] = "external"
        fixture["listen"] = ["version": 1, "rules": [["match": ["source": "test", "sender_id": "s", "text_contains": "hello"], "route": "list"]]]
        let editor = BotEditorModel(client: client, bot: try decode(AnpaiAPI.Bot.self, fixture))
        editor.name = "改名"
        _ = await editor.save()
        let request = try #require(await transport.requests.first)
        let data = try #require(request.httpBody)
        let body = try #require(JSONSerialization.jsonObject(with: data) as? [String: Any])
        let executors = try #require(body["executors"] as? [[String: Any]])
        #expect(request.httpMethod == "PUT" && body["name"] as? String == "改名")
        #expect(executors.first?["reasoning"] as? [String: String] == reasoning)
        for key in ["avatar", "type", "mode", "studio", "brief", "listen", "trust"] {
            let actual = try #require(body[key]), expected = try #require(fixture[key])
            #expect(NSDictionary(dictionary: [key: actual]).isEqual(to: [key: expected]))
        }
    }

    @Test func reorderingExecutorsKeepsEachReasoningWithItsRow() async throws {
        let (client, transport, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        let first = ["default": "高", "min": "低", "max": "最高"]
        let second = ["default": "中", "min": "中", "max": "更高"]
        var fixture = botFixture()
        fixture["executors"] = [
            ["cli": "first", "model": "a", "effort": "high", "reasoning": first],
            ["cli": "second", "model": "b", "effort": "medium", "reasoning": second],
            ["cli": "third", "model": "c", "effort": "low"]
        ]
        let editor = BotEditorModel(client: client, bot: try decode(AnpaiAPI.Bot.self, fixture))
        editor.executors.swapAt(0, 1)
        _ = await editor.save()
        let request = try #require(await transport.requests.first)
        let data = try #require(request.httpBody)
        let body = try #require(JSONSerialization.jsonObject(with: data) as? [String: Any])
        let executors = try #require(body["executors"] as? [[String: Any]])
        #expect(executors.map { $0["cli"] as? String } == ["second", "first", "third"])
        #expect(executors[0]["reasoning"] as? [String: String] == second)
        #expect(executors[1]["reasoning"] as? [String: String] == first)
        #expect(executors[2]["reasoning"] == nil)
    }

    @Test func creatingSupervisorUsesServiceRole() async throws {
        let (client, transport, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.name = "主管"; editor.brief = "负责安排"; editor.studio = "ai"
        _ = await editor.save()
        let request = try #require(await transport.requests.first)
        let data = try #require(request.httpBody)
        let body = try #require(JSONSerialization.jsonObject(with: data) as? [String: Any])
        #expect(request.httpMethod == "POST")
        #expect(body["type"] as? String == "supervisor")
        #expect(body["mode"] as? String == "resident")
    }

    @Test func unavailableExecutorShowsItsReasonAtSave() async throws {
        let (client, transport, token) = try client(unavailableConnector: true)
        defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.name = "执行"; editor.brief = "负责执行"; editor.studio = "ai"
        editor.executors = [.init(cli: "grok", model: "fixture", effort: "default")]
        #expect(await editor.save() == nil && !editor.retryAvailable)
        #expect(editor.error == "执行者 grok 不可用：找不到可执行的 CLI")
        let requests = await transport.requests
        #expect(requests.map { $0.url?.path } == ["/v1/bots", "/v1/connectors"])
    }

    @Test func creatingRetriesTheSameRequestWithoutCreatingAnotherBot() async throws {
        let (client, transport, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: nil)
        editor.name = "主管"; editor.brief = "负责安排"; editor.studio = "ai"
        #expect(await editor.save() == nil && editor.retryAvailable)
        let saved = try #require(await editor.save())
        #expect(saved.name == "主管" && saved.studio == "ai" && saved.executors.first?.cli == "claude-code")
        let requests = await transport.requests
        #expect(requests.count == 2 && requests[0].httpMethod == "POST")
        #expect(requests[0].httpBody == requests[1].httpBody)
        #expect(requests[0].value(forHTTPHeaderField: "Idempotency-Key") == requests[1].value(forHTTPHeaderField: "Idempotency-Key"))
    }
    @Test func editingPreservesFieldsAndRetriesIdenticalVersionedWrite() async throws {
        let (client, transport, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        let editor = BotEditorModel(client: client, bot: try decode(AnpaiAPI.Bot.self, botFixture()))
        editor.name = "改名"
        #expect(await editor.save() == nil && editor.retryAvailable)
        editor.name = "不可改变待重试请求"
        let saved = try #require(await editor.save())
        #expect(saved.name == "改名" && saved.studio == "ai" && saved.brief == "说明" && saved.version == 4)
        let requests = await transport.requests
        #expect(requests.count == 2 && requests[0].httpBody == requests[1].httpBody)
        #expect(requests[0].value(forHTTPHeaderField: "If-Match") == "\"3\"")
        #expect(requests[0].value(forHTTPHeaderField: "Idempotency-Key") == requests[1].value(forHTTPHeaderField: "Idempotency-Key"))
    }
    @Test func workspacePathsRejectEscapeAndAllowRelative() {
        let root = URL(fileURLWithPath: "/workspace", isDirectory: true)
        #expect(WorkspacePath.relative("/workspace/ai", workspace: root) == "ai")
        #expect(WorkspacePath.relative("ai/sub", workspace: root) == "ai/sub")
        #expect(WorkspacePath.relative("../other", workspace: root) == nil)
        #expect(WorkspacePath.relative("/other", workspace: root) == nil)
    }
    @Test func taskDetailReadsRunsReviewsHandoffsAndEvidence() async throws {
        let (client, _, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        await model.refresh(); await model.select("t1")
        #expect(model.selected?.state == "waiting")
        #expect(model.runs.first?.status == "done" && model.runs.first?.verdict == "pending")
        #expect(model.reviews.first?.reviewer_bot == "b2" && model.reviews.first?.verdict == "rework")
        let handoff = try #require(model.handoffs["r1"]?.first)
        #expect(handoff == model.selected?.evidence.first)
        await model.open(handoff)
        #expect(model.content?.text == "验收内容")
        let failure = try decode(AnpaiAPI.TurnEvent.self, ["session_id": "s1", "turn_id": "r1", "kind": "error", "late": false, "payload": ["code": "QUOTA_EXHAUSTED"]])
        model.recordReason(failure)
        #expect(model.reason("r1") == "额度用尽" && model.reason("missing") == "未提供")
    }
    @Test func graphSubmissionFollowsTheSelectedRunAndLatestReceipt() async throws {
        let (client, transport, token) = try client()
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.showGraphWork()
        let model = WorkModel(client: client)
        await model.refresh()
        await model.select("t1")
        #expect(model.graphSubmissions == ["r1": "Graph 第 3 次尝试提交失败。"])
        await transport.recoverGraphWork()
        await model.refreshDetail()
        #expect(model.graphSubmissions == ["r1": "Graph 第 3 次尝试提交已确认。"])
        #expect(model.handoffs["r1"]?.count == 1)
    }
    @Test func graphProjectionCannotMisrepresentAnUnappliedOrMissingState() throws {
        let (client, _, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        let task = try decode(AnpaiAPI.Task.self, ["id": "t", "title": "活", "owner_bot": "b", "change": true,
            "line_id": NSNull(), "graph_ref": ["project": "p", "node": "n"], "state": "done", "evidence": [],
            "external_ref": NSNull(), "created_by": "owner", "revision": 1])
        #expect(model.state(task) == "unknown")
        model.projections["t"] = try decode(WorkModel.Projection.self, ["source_state": "accepted", "applied": false, "blocked_reason": "REVIEW_REQUIRED"])
        #expect(model.state(task) == "waiting")
        model.projections["t"] = try decode(WorkModel.Projection.self, ["source_state": "rework", "applied": true, "blocked_reason": NSNull()])
        #expect(model.state(task) == "waiting")
    }
    @Test func oldTurnStaysWithItsOwnMessageAndToolEventsArePaired() throws {
        let (client, _, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        struct Proof: HumanProofProviding {
            func answer(decisionID: String, answer: String) async throws -> String { "" }
            func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { "" }
        }
        let model = ConversationModel(client: client, proof: Proof())
        model.selectedSessionID = "s1"
        model.history = [.init(id: "m1", text: "先", outgoing: true, turnID: "old"),
                         .init(id: "r1", text: "旧回复", outgoing: false, turnID: "old"),
                         .init(id: "m2", text: "后", outgoing: true, turnID: "new")]
        var old = ConversationModel.Turn(id: "old", sessionID: "s1")
        let call = try decode(AnpaiAPI.TurnEvent.self, ["session_id": "s1", "turn_id": "old", "kind": "tool_call", "late": false,
                         "payload": ["id": "tool-1", "name": "Bash", "input": ["command": "anpai ask"]]])
        let result = try decode(AnpaiAPI.TurnEvent.self, ["session_id": "s1", "turn_id": "old", "kind": "tool_result", "late": true,
                         "payload": ["tool_use_id": "tool-1", "content": "完成", "is_error": false]])
        ToolActivity.record(call, in: &old.tools); ToolActivity.record(result, in: &old.tools)
        model.turns = [ConversationModel.Turn(id: "new", sessionID: "s1"), old]
        #expect(old.tools.count == 1 && old.tools[0].title == "运行 anpai ask" && old.tools[0].outcome == "完成")
        #expect(model.timeline.map(\.id) == ["message-m1", "turn-old", "message-r1", "message-m2", "turn-new"])
        #expect(model.outputIsInHistory(old))
    }
    @Test func manualRefreshKeepsGoodTasks() async throws {
        let (client, transport, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.breakTaskRow()
        let model = WorkModel(client: client)
        await model.refresh()
        #expect(model.tasks.map(\.id) == ["t1"] && model.unreadableTasks == 1)
    }

    @Test func expiredHistoryDoesNotSearchForRetainedTools() async throws {
        let (client, transport, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.pruneStream()
        struct Proof: HumanProofProviding {
            func answer(decisionID: String, answer: String) async throws -> String { "" }
            func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { "" }
        }
        let model = ConversationModel(client: client, proof: Proof())
        model.selectedSessionID = "s1"
        #expect(await model.loadHistory("s1"))
        let cursor = AnpaiAPI.Cursor(epoch: "e", seq: 6)
        await model.restoreTools("s1", cursor: cursor)
        await model.restoreTools("s1", cursor: cursor)
        #expect(model.history.map(\.text) == ["验收内容"])
        #expect(model.turns.map(\.state) == ["succeeded"] && model.turns.first?.tools.isEmpty == true)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/stream/events" }.count == 1)
    }

    @Test func reopeningRestoresRetainedToolsWithoutRepeatingThem() async throws {
        let (client, _, token) = try client(); defer { try? FileManager.default.removeItem(at: token) }
        struct Proof: HumanProofProviding {
            func answer(decisionID: String, answer: String) async throws -> String { "" }
            func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { "" }
        }
        let model = ConversationModel(client: client, proof: Proof())
        model.selectedSessionID = "s1"
        model.history = [.init(id: "m1", text: "先", outgoing: true, turnID: "old"),
                         .init(id: "m2", text: "后", outgoing: true, turnID: "new")]
        let cursor = AnpaiAPI.Cursor(epoch: "e", seq: 3)
        await model.restoreTools("s1", cursor: cursor)
        await model.restoreTools("s1", cursor: cursor)
        #expect(model.timeline.map(\.id) == ["message-m1", "turn-old", "message-m2"])
        #expect(model.turns.first?.tools.count == 1 && model.turns.first?.tools.first?.outcome == "完成")
        #expect(model.turns.first?.text == "保留" && model.activeTurn == nil)
    }
    @Test func labelsAndLinksAreHumanReadableAndOnlyBareHTTPS() {
        var calendar = Calendar(identifier: .gregorian); calendar.timeZone = TimeZone(secondsFromGMT: 8 * 3600)!
        let now = ISO8601DateFormatter().date(from: "2026-11-10T12:00:00Z")!
        #expect(SessionDate.label("2026-11-10T10:31:00Z", now: now, calendar: calendar) == "今天 18:31")
        let text = "<img src='https://a.test/x' alt=\"https://b.test/y\"> [x](https://c.test/) https://d.test/ http://e.test/"
        let links = DisplayText.attributed(text).runs.compactMap(\.link)
        #expect(links.map(\.absoluteString) == ["https://d.test/"])
    }
}
