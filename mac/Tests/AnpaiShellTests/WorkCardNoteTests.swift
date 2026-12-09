import Foundation
import Testing
@testable import AnpaiShell

/// The card note is the one line under a card's title. It is computed separately
/// from the column (`WorkModel.state`, which the frozen tests pin) so the board,
/// the detail and the project panel can use the same words.
@MainActor struct WorkCardNoteTests {
    private func model() throws -> (WorkModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data(UUID().uuidString.utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token)
        return (WorkModel(client: client), token)
    }

    private func task(graph: Bool = true, revision: Int = 1) throws -> AnpaiAPI.Task {
        try JSONDecoder().decode(AnpaiAPI.Task.self, from: JSONSerialization.data(withJSONObject: [
            "id": "t1", "title": "一件活", "owner_bot": "b1", "change": true, "line_id": NSNull(),
            "graph_ref": graph ? ["project": "p", "node": "n"] : NSNull(), "state": "new",
            "evidence": [], "external_ref": NSNull(), "created_by": "owner", "revision": revision,
        ]))
    }

    private func projection(_ state: String, applied: Bool = true,
                            blocked: String? = nil) throws -> WorkModel.Projection {
        try JSONDecoder().decode(WorkModel.Projection.self, from: JSONSerialization.data(withJSONObject: [
            "source_state": state, "applied": applied, "blocked_reason": (blocked as Any?) ?? NSNull(),
        ]))
    }

    private func block(revision: Int = 1, reason: String? = "NO_ELIGIBLE_EXECUTOR") -> WorkModel.DispatchBlock {
        .init(id: "b", task_id: "t1", task_revision: revision, role: "code",
              summary: "没有可派出的合格执行者。", next_action: "请登记该岗位的执行者。",
              reason_code: reason, created_at: "2026-11-30T10:00:00Z")
    }

    private func run(_ id: String, version: Int) throws -> AnpaiAPI.Run {
        try JSONDecoder().decode(AnpaiAPI.Run.self, from: JSONSerialization.data(withJSONObject: [
            "id": id, "task_id": "t1", "executor": "b1", "model": "m", "effort": "low",
            "status": "done", "tokens_in": NSNull(), "tokens_out": NSNull(), "out_dir": "o",
            "verdict": "pending", "session_id": "s", "bot_version": version, "task_revision": 1,
        ]))
    }

    @Test func waitingCardsSayWhatHappened() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        model.projections["t1"] = try projection("submitted")
        #expect(model.note(work) == .init(word: "待验收", sentence: nil))
        model.projections["t1"] = try projection("rework")
        #expect(model.note(work) == .init(word: "要返工", sentence: nil))
        model.projections["t1"] = try projection("blocked")
        #expect(model.note(work) == .init(word: "卡住了", sentence: "点开看卡在哪"))
        model.projections["t1"] = try projection("failed")
        #expect(model.note(work) == .init(word: "失败", sentence: "这一轮没做成，点开看原因"))
    }

    @Test func columnsThatAlreadySayItGetNoExtraWord() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        for state in ["planned", "running", "accepted"] {
            model.projections["t1"] = try projection(state)
            #expect(model.note(work) == .empty)
        }
        let standalone = try task(graph: false)
        #expect(model.note(standalone) == .empty)
    }

    @Test func aReadyCardOnlySaysItCannotDispatchForTheCurrentRevision() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task(revision: 2)
        model.projections["t1"] = try projection("ready")
        #expect(model.note(work) == .init(word: "可以开工", sentence: nil))
        model.boardBlocks["t1"] = [block(revision: 1)]
        #expect(model.note(work) == .init(word: "可以开工", sentence: nil))
        model.boardBlocks["t1"] = [block(revision: 2)]
        #expect(model.note(work) == .init(word: "派不出去", sentence: "没有能接这件活的员工"))
    }

    @Test func aDispatchReasonIsTranslatedFromItsCode() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        #expect(model.blockSentence(block(reason: "QUOTA_UNAVAILABLE")) == "额度用完了，恢复后再派")
        #expect(model.blockSentence(block(reason: "GRAPH_START_UNCONFIRMED")) == "没确认项目里是不是已经开工")
        #expect(model.blockSentence(block(reason: "SESSION_UNAVAILABLE")) == "没能为这位员工开好对话")
        #expect(model.blockSentence(block(reason: "SOMETHING_NEW")) == "原因没认出来")
        // Old records have no code: only "派不出去", never the server's own sentence.
        #expect(model.blockSentence(block(reason: nil)) == nil)
        let work = try task()
        model.projections["t1"] = try projection("ready")
        model.boardBlocks["t1"] = [block(reason: nil)]
        #expect(model.note(work) == .init(word: "派不出去", sentence: nil))
    }

    @Test func theVersionLabelOnlyAppearsWhenTwoRunsDiffer() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        model.runs = [try run("r1", version: 1), try run("r2", version: 1)]
        #expect(model.runVersionLabel(at: 0) == nil)
        #expect(model.runVersionLabel(at: 1) == nil)
        model.runs = [try run("r1", version: 1), try run("r2", version: 2)]
        #expect(model.runVersionLabel(at: 1) == "v2")
    }

    @Test func unreachedProjectStateKeepsTheAwaitingReviewWord() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        model.projections["t1"] = try projection("accepted", applied: false, blocked: "REVIEW_REQUIRED")
        #expect(model.note(work) == .init(word: "待验收", sentence: "项目里已通过，这里还缺一次验收"))
        model.projections["t1"] = try projection("superseded", applied: false, blocked: "REVIEW_REQUIRED")
        #expect(model.note(work) == .init(word: "待验收", sentence: "项目里已被取代，这里还缺一次验收"))
    }

    @Test func anUnreadProjectStateSaysSoAndStaysOffTheBoard() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        #expect(model.note(work) == .init(word: "项目状态暂不可用", sentence: nil))
        #expect(!model.isPlaceable(work))
        model.projections["t1"] = try projection("planned")
        #expect(model.isPlaceable(work))
    }

    @Test func aFailedProjectionReadKeepsTheLastKnownColumn() async throws {
        let transport = FlakyTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        await model.refresh()
        #expect(model.state(work) == "waiting")
        await transport.breakProjection()
        await model.refresh()
        #expect(model.state(work) == "waiting")
        #expect(model.note(work).word == "待验收")
    }

    @Test func aFailedDetailReadAdmitsItAndARetryRecovers() async throws {
        let transport = FlakyTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.breakRuns(true)
        await model.select("t1")
        // Not loaded and nothing read: the view may not write "还没有执行记录".
        #expect(model.detailPhase == .failed)
        #expect(model.runs.isEmpty && model.reviews.isEmpty)
        await transport.breakRuns(false)
        await model.refreshDetail()
        #expect(model.detailPhase == .loaded)
        #expect(model.runs.isEmpty)
    }

    @Test func aFirstProjectionFailureKeepsTheCardOnTheBoard() async throws {
        let transport = FlakyTransport()
        await transport.breakProjection()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        await model.refresh()
        #expect(model.projectionFailures.contains("t1"))
        #expect(model.isPlaceable(work))
        #expect(model.state(work) == "unknown")
        #expect(model.note(work) == .init(word: "项目状态暂不可用", sentence: nil))
    }

    @Test func aFailedBlockReadKeepsTheLastDispatchRecord() async throws {
        let transport = FlakyTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        await model.select("t1")
        #expect(model.dispatchBlocks.map(\.id) == ["block-1"])
        await transport.breakBlocks(true)
        await model.refreshDetail()
        #expect(model.dispatchBlocks.map(\.id) == ["block-1"])
        #expect(model.dispatchBlocksUnavailable)
    }

    @Test func aLiveTaskUpdateIsNotOverwrittenByTheListRead() async throws {
        let transport = GatedProjectionTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let refresh = Task { await model.refresh() }
        try await transport.entered.wait()
        model.update(try task(revision: 2))
        await transport.releaseProjection()
        await refresh.value
        #expect(model.tasks.map(\.revision) == [2])
    }

    @Test func aLiveTaskDoesNotLeaveTheFirstListReadUnfinished() async throws {
        let transport = FlakyTransport()
        await transport.breakTasks(true)
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.update(try task())
        await model.refresh()
        #expect(model.listPhase == .failed)
    }

    @Test func aLiveRunDoesNotLeaveTheFirstDetailReadUnfinished() async throws {
        let transport = FlakyTransport()
        await transport.breakRuns(true)
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.beginSelecting("t1")
        model.update(try run("live", version: 1))
        await model.refreshDetail()
        #expect(model.detailPhase == .failed)
        #expect(model.runs.map(\.id) == ["live"])
    }

    private func model(transport: some APITransport) throws -> (WorkModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data(UUID().uuidString.utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        return (WorkModel(client: client), token)
    }
}

private actor FlakyTransport: APITransport {
    private var projectionBroken = false
    private var runsBroken = false
    private var tasksBroken = false
    private var blocksBroken = false
    func breakProjection() { projectionBroken = true }
    func breakRuns(_ value: Bool) { runsBroken = value }
    func breakTasks(_ value: Bool) { tasksBroken = value }
    func breakBlocks(_ value: Bool) { blocksBroken = value }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let path = request.url!.path
        let value: Any
        switch path {
        case "/v1/tasks":
            if tasksBroken { throw URLError(.notConnectedToInternet) }
            value = ["items": [[
                "id": "t1", "title": "一件活", "owner_bot": "b1", "change": true, "line_id": NSNull(),
                "graph_ref": ["project": "p", "node": "n"], "state": "waiting", "evidence": [],
                "external_ref": NSNull(), "created_by": "owner", "revision": 1,
            ]], "next_after": NSNull()]
        case "/v1/tasks/t1/projection":
            if projectionBroken { throw URLError(.notConnectedToInternet) }
            value = ["source_state": "submitted", "applied": true, "blocked_reason": NSNull()]
        case "/v1/tasks/t1/runs":
            if runsBroken { throw URLError(.notConnectedToInternet) }
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/t1/reviews":
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/t1/dispatch-blocks":
            if blocksBroken { throw URLError(.notConnectedToInternet) }
            value = ["items": [[
                "id": "block-1", "task_id": "t1", "task_revision": 1, "role": "code",
                "stage": "selection", "reason_code": "NO_ELIGIBLE_EXECUTOR",
                "summary": "没有可派出的合格执行者。", "next_action": "请登记该岗位的执行者。",
                "evidence_refs": [], "created_at": "2026-11-30T10:00:00Z", "request_id": "r1",
            ]], "next_after": NSNull()]
        default:
            throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: value),
                HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}

/// Holds the projection read open so a live task update can land in the window
/// between the list response and the list being applied.
private actor GatedProjectionTransport: APITransport {
    let entered = TestLatch()
    private let gate: AsyncStream<Void>
    private let release: AsyncStream<Void>.Continuation
    init() {
        (gate, release) = AsyncStream<Void>.makeStream()
    }
    func releaseProjection() { release.finish() }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let path = request.url!.path
        let value: Any
        switch path {
        case "/v1/tasks":
            value = ["items": [[
                "id": "t1", "title": "一件活", "owner_bot": "b1", "change": true, "line_id": NSNull(),
                "graph_ref": ["project": "p", "node": "n"], "state": "waiting", "evidence": [],
                "external_ref": NSNull(), "created_by": "owner", "revision": 1,
            ]], "next_after": NSNull()]
        case "/v1/tasks/t1/projection":
            entered.open()
            // The test releases this stream explicitly; it has no competing deadline.
            for await _ in gate {}
            value = ["source_state": "submitted", "applied": true, "blocked_reason": NSNull()]
        case "/v1/tasks/t1/runs", "/v1/tasks/t1/reviews", "/v1/tasks/t1/dispatch-blocks":
            value = ["items": [], "next_after": NSNull()]
        default:
            throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: value),
                HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}
