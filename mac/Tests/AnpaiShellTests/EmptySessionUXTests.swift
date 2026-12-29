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

private struct RequestGate {
    let arrived = TestLatch()
    let release = TestLatch()

    func hold() async throws {
        arrived.open()
        try await release.wait()
    }
}

private actor EmptySessionService: APITransport, HumanProofProviding {
    private var version: Int
    private(set) var writes: [String] = []
    private(set) var uploadedTexts: [String] = []
    private(set) var resumeProofCalls = 0
    private(set) var startKeys: [String] = []
    private(set) var sentImageHashes: [String] = []
    private var historyFails = false
    private var startFails = false
    private var startGate: RequestGate?
    private var messageGate: RequestGate?
    private var snapshotGate: RequestGate?
    private var acceptOldMessages = false

    init(version: Int) { self.version = version }
    func updateBot(to version: Int) { self.version = version }
    func failHistory(_ fail: Bool) { historyFails = fail }
    func loseStartReceipt(_ lose: Bool) { startFails = lose }
    func holdStart(_ gate: RequestGate) { startGate = gate }
    func loseMessageReceipt(after gate: RequestGate) { messageGate = gate }
    func holdSnapshot(_ gate: RequestGate) { snapshotGate = gate }
    func allowOldMessages() { acceptOldMessages = true }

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
            startKeys.append(try #require(request.value(forHTTPHeaderField: "Idempotency-Key")))
            try await startGate?.hold()
            if startFails { throw URLError(.networkConnectionLost) }
            response = emptySessionRecord("new", version: version)
        case ("/v1/snapshot", false):
            try await snapshotGate?.hold()
            response = ["epoch": "fixture", "high_watermark": 1,
                        "objects": ["bots": [emptySessionBot(version)],
                                    "sessions": [emptySessionRecord("old", version: 1, state: "unknown")],
                                    "tasks": [], "decisions": []]]
        case ("/v1/sessions/old/resume", true):
            response = emptySessionRecord("resumed", version: 1, nativeID: "native")
        case ("/v1/content", true):
            uploadedTexts.append(try #require(body["text"] as? String))
            response = ["path": "content/fixture", "sha256": String(repeating: "a", count: 64)]
        case ("/v1/sessions/old/images/capability", false):
            response = ["state": "available", "max_images": 1, "formats": ["image/png"]]
        case ("/v1/sessions/old/images", true):
            response = ["upload_id": "upload", "chunk_max_bytes": 524288]
        case ("/v1/sessions/old/images/upload/chunks/0", false) where request.httpMethod == "PUT":
            response = ["upload_id": "upload", "index": 0]
        case ("/v1/sessions/old/images/upload/complete", true):
            response = ["upload_id": "upload", "image": ["id": "image", "sha256": try #require(body["sha256"] as? String)]]
        case ("/v1/sessions/old/messages", true) where acceptOldMessages:
            sentImageHashes = try #require(body["images"] as? [[String: String]]).compactMap { $0["sha256"] }
            let message = body.merging(["from": "local", "trust": "owner", "hop": 0]) { _, new in new }
            response = ["message": message, "turn": turn]
        case ("/v1/sessions/old/messages", true):
            if let messageGate {
                try await messageGate.hold()
                throw URLError(.networkConnectionLost)
            }
            throw APIClientError.remote(status: 409, code: "CONFLICT")
        case ("/v1/sessions/new/messages", true):
            #expect(body["thread"] as? String == "new")
            let message = body.merging(["from": "local", "trust": "owner", "hop": 0]) { _, new in new }
            response = ["message": message, "turn": turn]
        case (_, true) where path.hasSuffix("/lease/acquire"):
            response = ["session_id": sessionID, "held": true, "holder": "window", "lease_id": "lease",
                        "generation": 1, "expires_at": "2099-01-01T00:00:00Z", "can_write": true]
        case (_, false) where path.hasSuffix("/messages") || path.hasSuffix("/items"):
            if historyFails && path.hasSuffix("/messages") { throw URLError(.networkConnectionLost) }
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

        init(state: String = "idle", nativeID: String? = nil, version: Int = 1, readsHistory: Bool = true) async throws {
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
            if readsHistory { try #require(await model.loadHistory(session.id)) }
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
        let fixture = try await Fixture(state: "unknown", nativeID: nativeID, version: 4)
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
        let fixture = try await Fixture(state: "unknown", nativeID: "native", version: 4)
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
        let fixture = try await Fixture()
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
        let fixture = try await Fixture()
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
        let fixture = try await Fixture()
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
        let fixture = try await Fixture(state: state, version: 4)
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

    @Test func unreadHistoryKeepsInterruptedSession() async throws {
        let fixture = try await Fixture(state: "unknown", version: 4, readsHistory: false)
        defer { fixture.cleanUp() }
        let model = fixture.model
        #expect(model.historyRead == .waiting && model.chatPage == .waiting)
        #expect(!model.isUnresumableEmptyInterruptedSession && !model.isOutdatedEmptySession)
        #expect(model.visibleChatBanner == .interrupted)

        await fixture.service.failHistory(true)
        #expect(await !model.loadHistory("old"))

        #expect(model.historyRead == .failed && model.chatPage == .failed)
        #expect(!model.isUnresumableEmptyInterruptedSession && !model.isOutdatedEmptySession)
        #expect(model.visibleChatBanner == .interrupted)
        #expect(await fixture.service.writes.isEmpty)
    }

    @Test(arguments: [false, true])
    func streamGapPreventsEmptyClassification(global: Bool) async throws {
        let fixture = try await Fixture(state: "unknown", version: 4)
        defer { fixture.cleanUp() }
        let model = fixture.model
        let gate = RequestGate()
        await fixture.service.holdSnapshot(gate)
        defer { gate.release.open() }
        if global { model.selectSession(nil, load: false) }
        model.apply(.skipped(.init(epoch: "fixture", seq: 1), sessionID: global ? nil : "old", turnID: nil))
        if global {
            model.selectSession("old", load: false)
            try #require(await model.loadHistory("old"))
        }
        try await gate.arrived.wait()

        #expect(model.historyRead == .ready && model.currentStreamGaps.isEmpty == global)
        #expect(!model.isUnresumableEmptyInterruptedSession && !model.isOutdatedEmptySession)
        #expect(model.visibleChatBanner == .interrupted)

        gate.release.open()
        try await BoundedWait.until("the stream gap to calibrate") { await model.waitForCalibrations() }
        #expect(model.isUnresumableEmptyInterruptedSession == global)
    }

    @Test func startRetryWaitsForKnownEmptyHistory() async throws {
        let fixture = try await Fixture(state: "unknown", version: 4)
        defer { fixture.cleanUp() }
        let model = fixture.model
        await fixture.service.loseStartReceipt(true)

        #expect(await model.startSession(forceNew: true) == nil)
        #expect(model.retryStartAvailable)
        await fixture.service.failHistory(true)
        #expect(await !model.loadHistory("old"))
        await fixture.service.loseStartReceipt(false)

        #expect(await model.startSession(forceNew: true) == nil)
        #expect(await fixture.service.startKeys.count == 1)
        #expect(model.selectedSessionID == "old" && model.retryStartAvailable)

        await fixture.service.failHistory(false)
        await model.retryHistory()
        #expect(await model.startSession(forceNew: true)?.id == "new")
        let keys = await fixture.service.startKeys
        #expect(keys.count == 2 && Set(keys).count == 1)
        #expect(model.selectedSessionID == "new")
    }

    @Test func interruptedTurnPreventsEmptyReplacement() async throws {
        let fixture = try await Fixture(state: "unknown")
        defer { fixture.cleanUp() }
        let model = fixture.model
        model.sessions[0].interrupted_turn = try emptySessionDecode(AnpaiAPI.SessionTurn.self, [
            "id": "turn", "session_id": "old", "state": "interrupted", "started_at": "2026-12-28T00:00:00Z",
        ])
        await fixture.service.updateBot(to: 4)
        try fixture.applyUpdate()

        #expect(!model.isUnresumableEmptyInterruptedSession && !model.isOutdatedEmptySession)
        #expect(model.visibleChatBanner == .interrupted)
        model.draft = "下一条"
        await model.send()
        #expect(await fixture.service.writes.isEmpty)
        #expect(model.selectedSessionID == "old" && model.draft == "下一条")
    }

    @Test func sendingAndUnconfirmedEchoesPreventEmptyReplacement() async throws {
        let fixture = try await Fixture()
        defer { fixture.cleanUp() }
        let model = fixture.model
        let gate = RequestGate()
        await fixture.service.loseMessageReceipt(after: gate)
        model.draft = "第一条"
        let sending = Task { await model.send() }
        defer { gate.release.open() }
        try await gate.arrived.wait()

        model.sessions[0].state = "unknown"
        await fixture.service.updateBot(to: 4)
        try fixture.applyUpdate()
        #expect(model.currentEchoes.map(\.phase) == [.sending])
        #expect(!model.isUnresumableEmptyInterruptedSession && !model.isOutdatedEmptySession)

        gate.release.open()
        await sending.value
        #expect(model.currentEchoes.map(\.phase) == [.sendUnconfirmed])
        #expect(!model.isUnresumableEmptyInterruptedSession && !model.isOutdatedEmptySession)
        #expect(await fixture.service.startKeys.isEmpty)
        #expect(model.selectedSessionID == "old")
    }

    enum UnwritableSession: CaseIterable { case archived, readOnly, disconnected }

    @Test(arguments: UnwritableSession.allCases)
    func unwritableSessionDoesNotGetReplaced(_ state: UnwritableSession) async throws {
        let fixture = try await Fixture(state: "unknown")
        defer { fixture.cleanUp() }
        let model = fixture.model
        model.draft = "留在原会话"
        switch state {
        case .archived: model.archiveSupervisor("bot")
        case .readOnly: model.isReadOnly = true
        case .disconnected: model.connection = .unavailable
        }
        await fixture.service.updateBot(to: 4)
        try fixture.applyUpdate()
        await model.send()
        await model.resume()

        #expect(await fixture.service.writes.isEmpty)
        #expect(model.selectedSessionID == "old" && model.draft == "留在原会话")
    }

    @Test(arguments: [nil, "old"] as [String?])
    func replacementReceiptRemembersNewSessionAfterSwitch(remembered: String?) async throws {
        let fixture = try await Fixture(state: "unknown", version: 4)
        defer { fixture.cleanUp() }
        let model = fixture.model
        let suite = "EmptySessionUXTests.\(UUID())"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        if let remembered { defaults.set(["bot": remembered], forKey: "chatSelectedSessions") }
        model.prepareForLaunch(leadID: "bot", defaults: defaults)
        var other = try #require(model.selectedBot)
        other.id = "other"
        model.bots.append(other)

        let gate = RequestGate()
        await fixture.service.holdStart(gate)
        let starting = Task { await model.resume() }
        defer { gate.release.open() }
        try await gate.arrived.wait()
        model.selectBot(other.id)
        gate.release.open()
        await starting.value

        #expect(model.selectedBotID == other.id && model.selectedSessionID == nil)
        #expect(defaults.dictionary(forKey: "chatSelectedSessions")?["bot"] as? String == "new")
        model.selectBot("bot")
        #expect(model.selectedSessionID == "new")
    }

    @Test func failedPictureEchoRetriesWithBlockedDraftPictures() async throws {
        let fixture = try await Fixture()
        defer { fixture.cleanUp() }
        let model = fixture.model
        let red = try #require(Data(base64Encoded: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"))
        let blue = try #require(Data(base64Encoded: "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGNgYPgPAAEDAQAIicLsAAAAAElFTkSuQmCC"))
        await model.addPictures([PictureSource { try ChatPicture.decode(red) }])?.value
        model.draft = "请看这张图"
        await model.send()
        let echo = try #require(model.currentEchoes.first)
        try #require(echo.phase == .failed && model.originals[echo.id]?.map(\.bytes) == [red])

        let draftPicture = PictureSource { try ChatPicture.decode(blue) }
        await model.addPictures([draftPicture, draftPicture])?.value
        model.draft = "下一条草稿"
        let draftPictures = model.draftPictures
        try #require(draftPictures.map(\.bytes) == [blue, blue])
        #expect(model.pictureBlock != nil && !model.canSend && model.canRetryEcho)
        await fixture.service.allowOldMessages()

        await model.retrySend(echo.id)
        await model.waitForPolls()

        #expect(await fixture.service.sentImageHashes == [ChatPicture.digest(red)])
        #expect(await fixture.service.uploadedTexts == [echo.text, echo.text])
        #expect(model.currentEchoes.map(\.phase) == [.sent] && model.currentEchoes.first?.id != echo.id)
        #expect(model.draftPictures == draftPictures && model.draft == "下一条草稿")
    }
}
