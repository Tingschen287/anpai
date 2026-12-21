import Foundation
import Testing
@testable import AnpaiShell

/// The person's own verdict in the work detail: the buttons follow the service's own `awaiting`
/// flag, a verdict is signed for this exact task, revision, hand-back, verdict and reason, a refusal
/// leaves the buttons in place, and an answer that comes back after the person moved on is dropped.
/// No window is opened.
private actor ProofRecorder {
    struct Call: Equatable, Sendable {
        let taskID: String, revision: Int, verdict: String, reason: String, runWatermark: Int
    }
    private(set) var calls: [Call] = []
    func record(_ call: Call) { calls.append(call) }
}

private struct StubProof: HumanProofProviding {
    let proof: String
    let recorder: ProofRecorder
    func answer(decisionID: String, answer: String) async throws -> String { throw HumanProofError.unavailable }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { throw HumanProofError.unavailable }
    func ownerReview(taskID: String, revision: Int, verdict: String, reason: String,
                     runWatermark: Int) async throws -> String {
        await recorder.record(.init(taskID: taskID, revision: revision, verdict: verdict, reason: reason,
                                    runWatermark: runWatermark))
        return proof
    }
}

private actor OwnerReviewTransport: APITransport {
    struct Options: Sendable {
        var awaiting = true
        var existing = 0
        var postStatus = 201
        var postCode = "CONFLICT"
        var runWatermark = 1
        /// Keeps the write's answer back until the test lets it go.
        var holdPost = false
    }
    /// What one write carried, kept as plain values so a test can read it back.
    struct Posted: Sendable, Equatable {
        let verdict: String, reason: String, proof: String, revision: Int, runWatermark: Int
    }
    let options: Options
    private(set) var watermark: Int
    private(set) var paths: [String] = []
    private(set) var methods: [String] = []
    private(set) var keys: [String] = []
    private(set) var posted: [Posted] = []
    private var postReached = false
    private var postWaiters: [CheckedContinuation<Void, Never>] = []
    private var held: CheckedContinuation<Void, Never>?

    init(options: Options = .init()) {
        self.options = options
        self.watermark = options.runWatermark
    }
    func setWatermark(_ value: Int) { watermark = value }

    static func task(_ id: String) -> [String: Any] {
        ["id": id, "title": "合成活", "owner_bot": "bot-1", "change": true, "line_id": NSNull(),
         "graph_ref": NSNull(), "state": "waiting", "evidence": [], "external_ref": NSNull(),
         "created_by": "owner", "revision": 1]
    }
    static func run(_ id: String) -> [String: Any] {
        ["task_id": id, "executor": "bot-1", "model": "m", "effort": "low", "id": "run-" + id,
         "status": "done", "tokens_in": NSNull(), "tokens_out": NSNull(), "out_dir": "out",
         "verdict": "pending", "session_id": "session-" + id, "bot_version": 1, "task_revision": 1]
    }
    static func record(_ id: String, taskID: String, _ verdict: String, _ reason: String,
                       runWatermark: Int = 1) -> [String: Any] {
        ["id": id, "task_id": taskID, "revision": 1, "verdict": verdict, "reason": reason,
         "reviewer": "owner", "decided_by": "local", "decided_at": "2026-12-17T00:00:00Z",
         "run_watermark": runWatermark]
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    /// Ends when the write has reached the service; a write that never comes is reported, not waited on.
    func waitForPost() async throws {
        try await BoundedWait.until("the owner-review write") { await self.parkUntilPost() }
    }
    private func parkUntilPost() async {
        if postReached { return }
        await withCheckedContinuation { postWaiters.append($0) }
    }
    func releasePost() {
        held?.resume(); held = nil
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let path = request.url!.path
        paths.append(path)
        methods.append(request.httpMethod ?? "GET")
        keys.append(request.value(forHTTPHeaderField: "Idempotency-Key") ?? "")
        let second = path.contains("task-2")
        let id = second ? "task-2" : "task-1"
        var value: [String: Any]
        var status = 200
        switch path {
        case "/v1/tasks":
            value = ["items": [Self.task("task-1"), Self.task("task-2")], "next_after": NSNull()]
        case "/v1/tasks/task-1/runs", "/v1/tasks/task-2/runs":
            value = ["items": [Self.run(id)], "next_after": NSNull()]
        case "/v1/tasks/task-1/reviews", "/v1/tasks/task-2/reviews",
             "/v1/tasks/task-1/dispatch-blocks", "/v1/tasks/task-2/dispatch-blocks",
             "/v1/sessions/session-task-1/messages", "/v1/sessions/session-task-2/messages":
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/task-1/owner-reviews", "/v1/tasks/task-2/owner-reviews":
            let items = (0..<options.existing).map {
                Self.record("owner-\($0)", taskID: id, "accept", "", runWatermark: watermark)
            }
            value = ["items": items, "next_after": NSNull(), "awaiting": options.awaiting,
                     "run_watermark": watermark]
        case "/v1/tasks/task-1/owner-review", "/v1/tasks/task-2/owner-review":
            let body = try JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any] ?? [:]
            let sent = Posted(verdict: body["verdict"] as? String ?? "", reason: body["reason"] as? String ?? "",
                              proof: body["proof"] as? String ?? "", revision: body["revision"] as? Int ?? 0,
                              runWatermark: body["run_watermark"] as? Int ?? -1)
            posted.append(sent)
            postReached = true
            let waiters = postWaiters
            postWaiters = []
            waiters.forEach { $0.resume() }
            if options.holdPost { await withCheckedContinuation { held = $0 } }
            if options.postStatus != 201 {
                status = options.postStatus
                value = ["error": ["code": options.postCode, "message": options.postCode, "request_id": "req"]]
            } else {
                value = Self.record("owner-new", taskID: id, sent.verdict, sent.reason,
                                    runWatermark: watermark)
            }
        default:
            throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: value),
                HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
    }
}

@MainActor struct WorkOwnerReviewTests {
    private static let signed = String(repeating: "a", count: 64)

    private func model(_ transport: OwnerReviewTransport,
                       proof: (any HumanProofProviding)? = nil) throws -> (WorkModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data(UUID().uuidString.utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token,
                                   transport: transport)
        return (WorkModel(client: client, proof: proof), token)
    }

    private func opened(_ transport: OwnerReviewTransport,
                        proof: (any HumanProofProviding)? = nil) async throws -> (WorkModel, AnpaiAPI.Task, URL) {
        let (model, token) = try model(transport, proof: proof)
        await model.refresh()
        await model.select("task-1")
        return (model, try #require(model.selected), token)
    }

    @Test func theButtonsFollowTheServicesOwnAwaitingFlag() async throws {
        let (waiting, task, token) = try await opened(OwnerReviewTransport(options: .init(awaiting: true)))
        defer { try? FileManager.default.removeItem(at: token) }
        #expect(waiting.awaitsOwnerReview(task))
        #expect(waiting.ownerReviews.isEmpty)
        #expect(waiting.ownerReviewWatermark == 1)

        let (concluded, settled, otherToken) = try await opened(
            OwnerReviewTransport(options: .init(awaiting: false, existing: 1)))
        defer { try? FileManager.default.removeItem(at: otherToken) }
        #expect(!concluded.awaitsOwnerReview(settled))
        #expect(concluded.ownerReviews.map(\.id) == ["owner-0"])
    }

    @Test func acceptIsSignedForThisExactHandBackAndTheButtonsGoAway() async throws {
        let recorder = ProofRecorder()
        let transport = OwnerReviewTransport()
        let (model, task, token) = try await opened(
            transport, proof: StubProof(proof: Self.signed, recorder: recorder))
        defer { try? FileManager.default.removeItem(at: token) }
        let confirmation = try #require(model.confirmOwnerReview(task))
        await model.submitOwnerReview(task, verdict: "accept", reason: "", confirmation: confirmation)
        #expect(model.ownerReviews.map(\.verdict) == ["accept"])
        #expect(model.ownerReviews.first?.reviewer == "owner")
        #expect(model.ownerReviewError == nil)
        #expect(!model.awaitsOwnerReview(task))
        #expect(await recorder.calls == [.init(taskID: "task-1", revision: 1, verdict: "accept", reason: "",
                                              runWatermark: 1)])
        let posted = await transport.posted
        #expect(posted.count == 1)
        #expect(posted.first?.proof == Self.signed)
        #expect(posted.first?.revision == 1)
        #expect(posted.first?.runWatermark == 1)
        #expect(posted.first?.verdict == "accept")
        let sent = await transport.paths.enumerated().filter { $0.element == "/v1/tasks/task-1/owner-review" }
        #expect(sent.count == 1)
        #expect(await transport.methods[sent[0].offset] == "POST")
        #expect(await transport.keys[sent[0].offset].isEmpty == false)
    }

    @Test func reworkCarriesTheReasonAndARefusalKeepsTheButtons() async throws {
        let recorder = ProofRecorder()
        let transport = OwnerReviewTransport(options: .init(postStatus: 409))
        let (model, task, token) = try await opened(
            transport, proof: StubProof(proof: Self.signed, recorder: recorder))
        defer { try? FileManager.default.removeItem(at: token) }
        let confirmation = try #require(model.confirmOwnerReview(task))
        await model.submitOwnerReview(task, verdict: "rework", reason: "缺一份核对记录",
                                      confirmation: confirmation)
        #expect(model.ownerReviewError != nil)
        #expect(model.ownerReviews.isEmpty)
        #expect(model.awaitsOwnerReview(task))
        #expect(await recorder.calls == [.init(taskID: "task-1", revision: 1, verdict: "rework",
                                              reason: "缺一份核对记录", runWatermark: 1)])
        let first = await transport.posted.first
        #expect(first?.reason == "缺一份核对记录")
        #expect(first?.verdict == "rework")
    }

    @Test func withoutTheSignedBridgeNothingIsSent() async throws {
        let transport = OwnerReviewTransport()
        let (model, task, token) = try await opened(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let confirmation = try #require(model.confirmOwnerReview(task))
        await model.submitOwnerReview(task, verdict: "accept", reason: "", confirmation: confirmation)
        #expect(model.ownerReviewError != nil)
        #expect(await transport.posted.isEmpty)
        #expect(model.awaitsOwnerReview(task))
    }

    /// The confirmation fixes the hand-back it opened for: if a refresh reads a second hand-back
    /// for the same task and revision while the sheet is open, confirming it is refused without
    /// signing or writing anything, and the person is asked to look again.
    @Test func aConfirmationIsRefusedWhenANewHandBackArrivesBeforeItIsSubmitted() async throws {
        let recorder = ProofRecorder()
        let transport = OwnerReviewTransport(options: .init(runWatermark: 1))
        let (model, task, token) = try await opened(
            transport, proof: StubProof(proof: Self.signed, recorder: recorder))
        defer { try? FileManager.default.removeItem(at: token) }
        let confirmation = try #require(model.confirmOwnerReview(task))
        #expect(confirmation.runWatermark == 1)
        await transport.setWatermark(2)
        await model.refreshDetail()
        #expect(model.ownerReviewWatermark == 2)
        await model.submitOwnerReview(task, verdict: "accept", reason: "", confirmation: confirmation)
        #expect(model.ownerReviewError == "有新的交回，请重新查看后再确认")
        #expect(model.ownerReviews.isEmpty)
        #expect(model.awaitsOwnerReview(task))
        #expect(model.ownerReviewWatermark == 2)
        #expect(await recorder.calls.isEmpty)
        #expect(await transport.posted.isEmpty)
    }

    /// The answer for one task comes back after the person has moved on to another: it must not land
    /// on the task now shown, and it must not hide that task's buttons.
    @Test func aLateAnswerNeverLandsOnTheTaskNowShown() async throws {
        let recorder = ProofRecorder()
        let transport = OwnerReviewTransport(options: .init(holdPost: true))
        let (model, task, token) = try await opened(
            transport, proof: StubProof(proof: Self.signed, recorder: recorder))
        defer { try? FileManager.default.removeItem(at: token) }
        let confirmation = try #require(model.confirmOwnerReview(task))
        let submission = Task {
            await model.submitOwnerReview(task, verdict: "accept", reason: "", confirmation: confirmation)
        }
        try await transport.waitForPost()
        await model.select("task-2")
        await transport.releasePost()
        await submission.value
        #expect(model.selectedID == "task-2")
        #expect(model.ownerReviews.isEmpty)
        let other = try #require(model.selected)
        #expect(model.awaitsOwnerReview(other))
        #expect(model.ownerReviewError == nil)
    }
}
