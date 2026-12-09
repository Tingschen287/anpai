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

    private func block(revision: Int = 1) -> WorkModel.DispatchBlock {
        .init(id: "b", task_id: "t1", task_revision: revision, role: "code",
              summary: "没有可派出的合格执行者。", next_action: "请登记该岗位的执行者。",
              created_at: "2026-11-30T10:00:00Z")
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
        #expect(model.note(work) == .init(word: "派不出去", sentence: "请登记该岗位的执行者。"))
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
    func breakProjection() { projectionBroken = true }
    func breakRuns(_ value: Bool) { runsBroken = value }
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
            if projectionBroken { throw URLError(.notConnectedToInternet) }
            value = ["source_state": "submitted", "applied": true, "blocked_reason": NSNull()]
        case "/v1/tasks/t1/runs":
            if runsBroken { throw URLError(.notConnectedToInternet) }
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/t1/reviews", "/v1/tasks/t1/dispatch-blocks":
            value = ["items": [], "next_after": NSNull()]
        default:
            throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: value),
                HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}
