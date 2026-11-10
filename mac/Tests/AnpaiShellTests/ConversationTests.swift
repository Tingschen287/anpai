import Foundation
import Testing
@testable import AnpaiShell

private func decoded<T: Decodable>(_ type: T.Type, _ object: Any) throws -> T {
    try JSONDecoder().decode(type, from: JSONSerialization.data(withJSONObject: object))
}
private func session(_ id: String = "s1", state: String = "idle") -> [String: Any] {
    ["id": id, "bot_id": "bot", "bot_version": 1, "cli": "fake", "cli_session_id": "native",
     "state": state, "origin": "human", "workdir": "fixture", "started_at": "2026-11-09T00:00:00Z"]
}
private func decision(_ id: String = "d1", state: String = "open") -> [String: Any] {
    ["id": id, "context": "背景 <script>恶意</script>", "options": ["是", "否"], "recommend": "是",
     "action": NSNull(), "action_approve_option": NSNull(), "state": state,
     "answer": state == "open" ? NSNull() : "是", "answered_by": state == "open" ? NSNull() : "owner",
     "answered_via": state == "open" ? NSNull() : "signed_app"] as [String: Any]
}
private func bot() -> [String: Any] {
    ["id": "bot", "name": "主管", "avatar": "circle", "type": "lead", "mode": "resident",
     "executors": [["cli": "fake", "model": "fake", "effort": "high"]], "studio": "fixture", "brief": "fixture",
     "listen": ["version": 1, "rules": []], "trust": "owner", "version": 1]
}
private func ref(_ char: String) -> [String: String] { ["path": "content/" + char, "sha256": String(repeating: char, count: 64)] }
private func msg(_ id: String, from: String, to: String, body: String) -> [String: Any] {
    ["mid": id, "thread": "s1", "from": from, "to": to, "kind": "question", "body_ref": ref(body), "trust": "owner", "hop": 0]
}
private actor ProofStub: HumanProofProviding {
    var calls: [String] = []
    var allowed: Bool
    init(_ allowed: Bool = true) { self.allowed = allowed }
    func answer(decisionID: String, answer: String) async throws -> String {
        calls.append("answer:\(decisionID):\(answer)")
        guard allowed else { throw HumanProofError.rejected }
        return String(repeating: "p", count: 32)
    }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String {
        calls.append("resume:\(sessionID):\(lease.lease_id):\(lease.generation)")
        guard allowed else { throw HumanProofError.rejected }
        return String(repeating: "r", count: 32)
    }
}
private actor ConversationTransport: APITransport {
    var requests: [URLRequest] = []
    var dropAnswer = false
    var dropResume = false
    var dropStart = false
    var dropInterrupt = false
    var turnState = "succeeded"
    var ownLease = false
    func loseAnswer() { dropAnswer = true }
    func loseResume() { dropResume = true }
    func loseStart() { dropStart = true }
    func loseInterrupt() { dropInterrupt = true; turnState = "running" }
    func retainLease() { ownLease = true }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let path = request.url!.path
        let post = request.httpMethod == "POST"
        var object: Any
        let lease: [String: Any] = ["session_id": "s1", "held": true, "holder": "window", "lease_id": "lease-1",
                                    "generation": 1, "expires_at": "2099-01-01T00:00:00Z", "can_write": true]
        switch (path, post) {
        case ("/v1/sessions", true):
            if dropStart { dropStart = false; throw URLError(.networkConnectionLost) }
            object = session("s2", state: "starting")
        case ("/v1/sessions/s1/lease", false):
            object = ownLease ? lease : ["session_id": "s1", "held": false, "holder": NSNull(), "lease_id": NSNull(),
                      "generation": 0, "expires_at": NSNull(), "can_write": false] as [String: Any]
        case ("/v1/sessions/s1/lease/acquire", true): object = lease
        case ("/v1/content", true): object = ref("a")
        case ("/v1/sessions/s1/messages", true):
            let input = try JSONSerialization.jsonObject(with: request.httpBody!) as! [String: Any]
            var result = input; result["from"] = "human"; result["trust"] = "owner"; result["hop"] = 0
            object = ["message": result, "turn": ["id": "t1", "session_id": "s1", "state": "running", "started_at": "2026-11-09T00:00:00Z"]]
        case ("/v1/sessions/s1/messages", false):
            object = ["items": [["seq": 1, "session_id": "s1", "created_at": "2026-11-09T00:00:00Z", "message": msg("m1", from: "human", to: "bot", body: "a")],
                                ["seq": 2, "session_id": "s1", "created_at": "2026-11-09T00:00:01Z", "message": msg("m2", from: "bot", to: "human", body: "b")]], "next_after": NSNull()] as [String: Any]
        case ("/v1/content/" + String(repeating: "a", count: 64), false): object = ["body_ref": ref("a"), "text": "中文🙂\n第一轮", "media_type": "text/plain"]
        case ("/v1/content/" + String(repeating: "b", count: 64), false): object = ["body_ref": ref("b"), "text": "回复🙂", "media_type": "text/plain"]
        case ("/v1/sessions/s1/turns/t1", false): object = ["id": "t1", "session_id": "s1", "state": turnState, "started_at": "2026-11-09T00:00:00Z"]
        case ("/v1/sessions/s1/interrupt", true):
            if dropInterrupt { dropInterrupt = false; throw URLError(.networkConnectionLost) }
            object = session(state: "busy")
        case ("/v1/decisions/d1/answer", true):
            if dropAnswer { dropAnswer = false; throw URLError(.networkConnectionLost) }
            object = decision(state: "answered")
        case ("/v1/sessions/s1/resume", true):
            if dropResume { dropResume = false; throw URLError(.networkConnectionLost) }
            object = session("s2", state: "starting")
        default: throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: object), HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}
@MainActor private func setup(_ state: String = "idle", proof: ProofStub = ProofStub()) throws -> (ConversationModel, ConversationTransport, ProofStub, URL) {
    let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try Data("fixture-only".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let transport = ConversationTransport()
    let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
    let model = ConversationModel(client: client, proof: proof)
    model.bots = [try decoded(AnpaiAPI.Bot.self, bot())]
    model.sessions = [try decoded(AnpaiAPI.Session.self, session(state: state))]
    model.decisions = [try decoded(AnpaiAPI.Decision.self, decision()), try decoded(AnpaiAPI.Decision.self, decision("d2"))]
    model.selectedBotID = "bot"; model.selectedSessionID = "s1"; model.connection = "已连接"
    return (model, transport, proof, token)
}

@MainActor struct ConversationTests {
    @Test func sendUsesServiceContentAndFenceAndRestoresHistory() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.draft = "中文🙂\n第一轮"
        await model.send()
        let requests = await transport.requests
        let content = try #require(requests.first { $0.url!.path == "/v1/content" })
        let upload = try #require(JSONSerialization.jsonObject(with: content.httpBody!) as? [String: String])
        #expect(upload["text"] == "中文🙂\n第一轮" && upload["media_type"] == "text/plain")
        let send = try #require(requests.first { $0.url!.path == "/v1/sessions/s1/messages" && $0.httpMethod == "POST" })
        #expect(send.value(forHTTPHeaderField: "X-Anpai-Lease") == "lease-1")
        #expect(send.value(forHTTPHeaderField: "X-Anpai-Fence") == "1")
        #expect(send.value(forHTTPHeaderField: "Idempotency-Key") != nil)
        #expect(model.history.map(\.text) == ["中文🙂\n第一轮", "回复🙂"])
        #expect(model.history.map(\.outgoing) == [true, false])
    }
    @Test func outputBelongsToItsTurnAndCancelCannotBecomeSuccess() throws {
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        func output(_ turn: String, _ offset: Int, _ chunk: String, _ late: Bool) throws -> APIStream.Update {
            let object: [String: Any] = ["version": 1, "epoch": "e", "seq": offset + 1, "type": "session.output",
                                          "data": ["session_id": "s1", "turn_id": turn, "offset": offset, "chunk": chunk, "late": late]]
            return .event(try decoded(AnpaiAPI.StreamEvent.self, object))
        }
        model.apply(try output("old", 0, "中", false))
        model.apply(try output("new", 3, "新", false))
        model.apply(try output("old", 6, "迟到🙂", true))
        model.apply(try output("old", 6, "迟到🙂", true))
        #expect(model.turns.first { $0.id == "old" }?.text == "中迟到🙂")
        #expect(model.turns.first { $0.id == "new" }?.text == "新")
        model.applyTurnState(session: "s1", turn: "old", state: "cancel_pending")
        model.applyTurnState(session: "s1", turn: "old", state: "running")
        #expect(model.turns.first { $0.id == "old" }?.state == "cancel_pending")
        model.applyTurnState(session: "s1", turn: "old", state: "succeeded")
        #expect(model.turns.first { $0.id == "old" }?.state == "unknown")
        model.applyTurnState(session: "s1", turn: "old", state: "succeeded")
        #expect(model.turns.first { $0.id == "old" }?.state == "unknown")
    }
    @Test func repeatedAnswersAreMatchedOnlyAfterTheirOwnInput() throws {
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.history = [.init(id: "first", text: "一", outgoing: true), .init(id: "a1", text: "重复", outgoing: false),
                         .init(id: "second", text: "二", outgoing: true)]
        var turn = ConversationModel.Turn(id: "t2", sessionID: "s1")
        turn.state = "succeeded"; turn.inputMID = "second"; turn.chunks = [0: "重复"]
        #expect(!model.outputIsInHistory(turn))
        model.history.append(.init(id: "a2", text: "重复", outgoing: false))
        #expect(model.outputIsInHistory(turn))
    }
    @Test func answerNeedsBoundProofAndRetriesIdenticalRequest() async throws {
        let (model, transport, proof, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.loseAnswer()
        await model.answer(model.decisions[0], option: "是")
        #expect(model.decisions[0].state == "open" && model.retryAnswerAvailable)
        await model.retryAnswer()
        let calls = await proof.calls
        #expect(calls == ["answer:d1:是"])
        let writes = await transport.requests.filter { $0.url!.path == "/v1/decisions/d1/answer" }
        try #require(writes.count == 2)
        let firstData = try #require(writes.first?.httpBody)
        let secondData = try #require(writes.last?.httpBody)
        let firstBody = try #require(JSONSerialization.jsonObject(with: firstData) as? NSDictionary)
        let secondBody = try #require(JSONSerialization.jsonObject(with: secondData) as? NSDictionary)
        #expect(firstBody == secondBody)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == "d1")
        #expect(model.decisions[0].state == "answered" && model.decisions[1].state == "open")
        let (denied, deniedTransport, _, deniedToken) = try setup(proof: ProofStub(false)); defer { try? FileManager.default.removeItem(at: deniedToken) }
        await denied.answer(denied.decisions[0], option: "是")
        #expect(await deniedTransport.requests.isEmpty)
        #expect(denied.decisions[0].state == "open")
    }
    @Test func unknownNeverResumesUntilExplicitCallAndRetainsOldRecord() async throws {
        let (model, transport, proof, token) = try setup("unknown"); defer { try? FileManager.default.removeItem(at: token) }
        let initialCalls = await proof.calls
        #expect(!model.canSend && initialCalls.isEmpty)
        await transport.loseResume()
        await model.resume()
        #expect(model.retryResumeAvailable && model.selectedSessionID == "s1")
        await model.retryResume()
        let calls = await proof.calls
        #expect(calls == ["resume:s1:lease-1:1"])
        let writes = await transport.requests.filter { $0.url!.path == "/v1/sessions/s1/resume" }
        try #require(writes.count == 2)
        let firstData = try #require(writes.first?.httpBody)
        let secondData = try #require(writes.last?.httpBody)
        let firstBody = try #require(JSONSerialization.jsonObject(with: firstData) as? NSDictionary)
        let secondBody = try #require(JSONSerialization.jsonObject(with: secondData) as? NSDictionary)
        #expect(firstBody == secondBody)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(model.sessions.first { $0.id == "s1" }?.state == "unknown" && model.selectedSessionID == "s2")
    }
    @Test func unknownAndEndedSessionsKeepHistoryAndAllowANewSession() async throws {
        for state in ["unknown", "ended"] {
            let (model, transport, _, token) = try setup(state); defer { try? FileManager.default.removeItem(at: token) }
            #expect(model.canStartNewSession && !model.canSend)
            await model.startSession()
            let writes = await transport.requests.filter { $0.url!.path == "/v1/sessions" && $0.httpMethod == "POST" }
            #expect(writes.count == 1)
            #expect(model.sessions.first { $0.id == "s1" }?.state == state)
            #expect(model.selectedSessionID == "s2")
        }
    }
    @Test func startingAnEmptySessionRetriesTheOriginalKey() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.selectedSessionID = nil
        await transport.loseStart()
        await model.startSession()
        #expect(model.retryStartAvailable && model.selectedSessionID == nil)
        await model.startSession()
        let writes = await transport.requests.filter { $0.url!.path == "/v1/sessions" && $0.httpMethod == "POST" }
        try #require(writes.count == 2)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(model.selectedSessionID == "s2")
    }
    @Test func returningToAWindowLeaseReusesItsFence() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.retainLease()
        await model.checkLease("s1")
        model.draft = "继续"
        await model.send()
        let requests = await transport.requests
        #expect(!requests.contains { $0.url!.path.hasSuffix("/lease/acquire") })
        #expect(requests.first { $0.url!.path == "/v1/sessions/s1/messages" && $0.httpMethod == "POST" }?.value(forHTTPHeaderField: "X-Anpai-Lease") == "lease-1")
    }
    @Test func interruptWithLostResponseRetriesTheSameRequest() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await transport.loseInterrupt()
        await model.interrupt()
        #expect(model.retryInterruptAvailable)
        await model.retryInterrupt()
        let writes = await transport.requests.filter { $0.url!.path == "/v1/sessions/s1/interrupt" }
        try #require(writes.count == 2)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(model.turns.first?.state == "cancel_pending")
    }
    @Test func externalTextStaysInertAndOnlyExplicitHTTPSLinksAreEnabled() throws {
        let input = "<script>alert(1)</script> <img src='https://example.test/x'> https://example.test/plain javascript:evil() [re\u{200B}dacted] \u{1B}[31m红\u{1B}[0m"
        let cleaned = DisplayText.clean(input)
        #expect(cleaned.contains("<script>alert(1)</script>"))
        #expect(cleaned.contains("［redacted］") && !cleaned.contains("\u{1B}"))
        let linked = DisplayText.attributed(input)
        let links = linked.runs.compactMap(\.link)
        #expect(links.count == 1 && links[0].absoluteString == "https://example.test/plain")
        #expect(!DisplayText.safeLink(URL(string: "javascript:alert(1)")!))
        #expect(!DisplayText.safeLink(URL(string: "https://user@example.test/")!))
    }
}
