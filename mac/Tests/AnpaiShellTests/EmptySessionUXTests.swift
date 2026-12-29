import Foundation
import Testing
@testable import AnpaiShell

private func emptySessionBot(_ version: Int) -> [String: Any] {
    ["id": "bot", "name": "测试主管", "avatar": "circle", "type": "lead", "mode": "resident",
     "executors": [["cli": "fake", "model": "fake", "effort": "high"]], "studio": "fixture-v\(version)", "brief": "fixture",
     "listen": ["version": 1, "rules": []], "trust": "owner", "version": version]
}

private func emptySessionRecord(_ id: String, version: Int, state: String = "idle", nativeID: String? = nil) -> [String: Any] {
    ["id": id, "bot_id": "bot", "bot_version": version, "cli": "fake", "cli_session_id": nativeID.map { $0 as Any } ?? NSNull(),
     "state": state, "origin": "human", "workdir": "fixture-v\(version)", "started_at": "2026-12-28T00:00:00Z"]
}

private func emptySessionDecode<T: Decodable>(_ type: T.Type, _ object: [String: Any]) throws -> T {
    try JSONDecoder().decode(type, from: JSONSerialization.data(withJSONObject: object))
}

private actor EmptySessionService: APITransport, HumanProofProviding {
    private var version: Int
    private(set) var writes: [String] = []
    private(set) var uploadedTexts: [String] = []
    private(set) var resumeProofCalls = 0

    init(version: Int) { self.version = version }
    func updateBot(to version: Int) { self.version = version }

    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.unsupportedURL) }
    func answer(decisionID: String, answer: String) async throws -> String { throw HumanProofError.unavailable }
    func resumeInbox(botID: String, recoveryID: String, serviceGeneration: String) async throws -> String { throw HumanProofError.unavailable }
    func interrupt(runID: String, turnID: String) async throws -> String { throw HumanProofError.unavailable }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String {
        resumeProofCalls += 1
        return String(repeating: "r", count: 32)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = try #require(request.url)
        let path = url.path
        let post = request.httpMethod == "POST"
        if post { writes.append(path) }
        let body: [String: Any]
        if let data = request.httpBody {
            body = try #require(JSONSerialization.jsonObject(with: data) as? [String: Any])
        } else { body = [:] }

        let response: [String: Any]
        let sessionID = path.split(separator: "/").dropFirst(2).first.map(String.init) ?? ""
        let stamp = "2026-12-28T00:00:00Z"
        let turn = ["id": "turn", "session_id": sessionID, "state": "succeeded", "started_at": stamp]
        switch (path, post) {
        case ("/v1/sessions", true):
            #expect(body["bot_id"] as? String == "bot")
            #expect(body["workdir"] as? String == "fixture-v\(version)")
            response = emptySessionRecord("new", version: version)
        case ("/v1/sessions/old/resume", true):
            response = emptySessionRecord("resumed", version: 1, nativeID: "native")
        case ("/v1/content", true):
            uploadedTexts.append(try #require(body["text"] as? String))
            response = ["path": "content/fixture", "sha256": String(repeating: "a", count: 64)]
        case ("/v1/sessions/old/messages", true):
            throw APIClientError.remote(status: 409, code: "CONFLICT")
        case ("/v1/sessions/new/messages", true):
            #expect(body["thread"] as? String == "new")
            let message = body.merging(["from": "local", "trust": "owner", "hop": 0]) { _, new in new }
            response = ["message": message, "turn": turn]
        case (_, true) where path.hasSuffix("/lease/acquire"):
            response = ["session_id": sessionID, "held": true, "holder": "window", "lease_id": "lease",
                        "generation": 1, "expires_at": "2099-01-01T00:00:00Z", "can_write": true]
        case (_, false) where path.hasSuffix("/messages") || path.hasSuffix("/items"):
            response = ["items": [], "next_after": NSNull()]
        case (_, false) where path.hasSuffix("/lease"):
            response = ["session_id": sessionID, "held": false, "holder": NSNull(), "lease_id": NSNull(),
                        "generation": 0, "expires_at": NSNull(), "can_write": false]
        case (_, false) where path.hasSuffix("/turns/turn"):
            response = turn
        default: throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: response),
                try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)))
    }
}

@MainActor
struct EmptySessionUXTests {
    @MainActor private struct Fixture {
        let model: ConversationModel
        let service: EmptySessionService
        let token: URL

        init(state: String = "idle", nativeID: String? = nil, version: Int = 1) throws {
            let bot = try emptySessionDecode(AnpaiAPI.Bot.self, emptySessionBot(version))
            let session = try emptySessionDecode(AnpaiAPI.Session.self, emptySessionRecord("old", version: 1, state: state, nativeID: nativeID))
            token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
            try Data("fixture-only".utf8).write(to: token)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
            service = EmptySessionService(version: version)
            let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: service)
            model = ConversationModel(client: client, proof: service)
            model.bots = [bot]
            model.sessions = [session]
            model.selectedBotID = bot.id
            model.selectedSessionID = session.id
            model.connection = .connected
        }

        func cleanUp() { try? FileManager.default.removeItem(at: token) }

        func applyUpdate(_ sequence: Int = 1) throws {
            let event = try emptySessionDecode(AnpaiAPI.StreamEvent.self, ["version": 1, "epoch": "fixture", "seq": sequence,
                                                                           "type": "bot.updated", "data": emptySessionBot(4)])
            model.apply(.event(event))
        }
    }

    @Test(arguments: [nil, " \n"] as [String?])
    func emptyInterruptedResumeStartsLatestSession(nativeID: String?) async throws {
        let fixture = try Fixture(state: "unknown", nativeID: nativeID, version: 4)
        defer { fixture.cleanUp() }
        let model = fixture.model
        #expect(model.isUnresumableEmptyInterruptedSession)
        #expect(ChatSessionPresentation(model).banner == nil)
        #expect(model.startTitle == "开始新对话" && model.canSend)

        await model.resume()

        #expect(await fixture.service.writes == ["/v1/sessions"])
        #expect(await fixture.service.resumeProofCalls == 0)
        #expect(model.selectedSessionID == "new" && model.selectedSession?.bot_version == 4)
        #expect(model.sessions.contains { $0.id == "old" && $0.state == "unknown" })
    }

    @Test func realInterruptedSessionKeepsResumeAndBanner() async throws {
        let fixture = try Fixture(state: "unknown", nativeID: "native", version: 4)
        defer { fixture.cleanUp() }
        let model = fixture.model
        #expect(!model.isUnresumableEmptyInterruptedSession && !model.canSend)
        #expect(ChatSessionPresentation(model).banner == .interrupted)

        await model.resume()

        #expect(await fixture.service.writes == ["/v1/sessions/old/lease/acquire", "/v1/sessions/old/resume"])
        #expect(await fixture.service.resumeProofCalls == 1)
        #expect(model.selectedSessionID == "resumed" && model.selectedSession?.bot_version == 1)
    }

    @Test(arguments: [false, true])
    func botUpdateReplacesEmptySessionOnceAndKeepsDraft(saveReceiptFirst: Bool) async throws {
        let fixture = try Fixture()
        defer { fixture.cleanUp() }
        let model = fixture.model
        model.draft = "草稿"
        await fixture.service.updateBot(to: 4)

        let saved = try emptySessionDecode(AnpaiAPI.Bot.self, emptySessionBot(4))
        if saveReceiptFirst { model.savedBot(saved) }
        try fixture.applyUpdate()
        try fixture.applyUpdate(2)
        if !saveReceiptFirst { model.savedBot(saved) }
        try await BoundedWait.until("the bot update to select its new session") { @MainActor in
            while model.selectedSessionID != "new" { try await Task.sleep(for: .milliseconds(10)) }
        }

        #expect(await fixture.service.writes == ["/v1/sessions"])
        #expect(model.selectedSession?.bot_version == 4 && model.draft == "草稿")
    }

    @Test func botUpdateKeepsSessionWithHistory() async throws {
        let fixture = try Fixture()
        defer { fixture.cleanUp() }
        let model = fixture.model
        let history = [ConversationModel.History(id: "prior", text: "已经聊过", outgoing: true)]
        model.history = history
        await fixture.service.updateBot(to: 4)

        try fixture.applyUpdate()

        #expect(model.selectedBot?.version == 4 && !model.isOutdatedEmptySession)
        #expect(await fixture.service.writes.isEmpty)
        #expect(model.selectedSessionID == "old" && model.selectedSession?.bot_version == 1 && model.history == history)
    }

    @Test(arguments: [false, true])
    func retryFailedTextUsesLatestSession(automaticallySwitch: Bool) async throws {
        let fixture = try Fixture()
        defer { fixture.cleanUp() }
        let model = fixture.model
        model.draft = "请读岗位说明"
        await model.send()
        let echo = try #require(model.currentEchoes.first)
        #expect(echo.phase == .failed && model.history.isEmpty && model.currentTurns.isEmpty)
        model.draft = "另一条草稿"
        await fixture.service.updateBot(to: 4)
        if !automaticallySwitch { model.connection = .unavailable }
        try fixture.applyUpdate()
        if automaticallySwitch {
            try await BoundedWait.until("the failed echo to move with the session") { @MainActor in
                while model.selectedSessionID != "new" { try await Task.sleep(for: .milliseconds(10)) }
            }
        } else {
            #expect(await fixture.service.writes.filter { $0 == "/v1/sessions" }.isEmpty)
            model.connection = .connected
            #expect(model.selectedSessionID == "old" && model.isOutdatedEmptySession)
        }

        await model.retrySend(echo.id)
        await model.waitForPolls()

        #expect(await fixture.service.writes.filter { !$0.hasSuffix("/lease/acquire") } == [
            "/v1/content", "/v1/sessions/old/messages", "/v1/sessions", "/v1/content", "/v1/sessions/new/messages",
        ])
        #expect(await fixture.service.uploadedTexts == [echo.text, echo.text])
        #expect(model.selectedSessionID == "new" && model.selectedSession?.bot_version == 4)
        #expect(model.draft == "另一条草稿" && model.currentEchoes.map(\.phase) == [.sent])
    }

    @Test(arguments: ["unknown", "idle"])
    func typingInAnEmptySessionStartsAndSendsInOneAction(state: String) async throws {
        let fixture = try Fixture(state: state, version: 4)
        defer { fixture.cleanUp() }
        let model = fixture.model
        model.draft = "第一条"

        await model.send()
        await model.waitForPolls()

        #expect(await fixture.service.writes.filter { !$0.hasSuffix("/lease/acquire") } == [
            "/v1/sessions", "/v1/content", "/v1/sessions/new/messages",
        ])
        #expect(await fixture.service.uploadedTexts == ["第一条"])
        #expect(model.selectedSession?.bot_version == 4 && model.draft.isEmpty)
    }
}
