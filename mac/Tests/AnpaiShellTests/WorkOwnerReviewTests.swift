import Foundation
import Testing
@testable import AnpaiShell

/// The person's own verdict in the work detail: the buttons follow the service's own `awaiting`
/// flag, a verdict is signed for this exact task, revision, verdict and reason, and a refusal
/// leaves the buttons in place. No window is opened.
private actor ProofRecorder {
    struct Call: Equatable, Sendable { let taskID: String, revision: Int, verdict: String, reason: String }
    private(set) var calls: [Call] = []
    func record(_ call: Call) { calls.append(call) }
}

private struct StubProof: HumanProofProviding {
    let proof: String
    let recorder: ProofRecorder
    func answer(decisionID: String, answer: String) async throws -> String { throw HumanProofError.unavailable }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { throw HumanProofError.unavailable }
    func ownerReview(taskID: String, revision: Int, verdict: String, reason: String) async throws -> String {
        await recorder.record(.init(taskID: taskID, revision: revision, verdict: verdict, reason: reason))
        return proof
    }
}

private actor OwnerReviewTransport: APITransport {
    struct Options: Sendable {
        var awaiting = true
        var existing = 0
        var postStatus = 201
        var postCode = "CONFLICT"
    }
    let options: Options
    private(set) var paths: [String] = []
    private(set) var methods: [String] = []
    private(set) var keys: [String] = []
    private(set) var posted: [[String: Any]] = []

    init(options: Options = .init()) { self.options = options }

    static var task: [String: Any] {
        ["id": "task-1", "title": "合成活", "owner_bot": "bot-1", "change": true, "line_id": NSNull(),
         "graph_ref": NSNull(), "state": "waiting", "evidence": [], "external_ref": NSNull(),
         "created_by": "owner", "revision": 1]
    }
    static var run: [String: Any] {
        ["task_id": "task-1", "executor": "bot-1", "model": "m", "effort": "low", "id": "run-1",
         "status": "done", "tokens_in": NSNull(), "tokens_out": NSNull(), "out_dir": "out",
         "verdict": "pending", "session_id": "session-1", "bot_version": 1, "task_revision": 1]
    }
    static func record(_ id: String, _ verdict: String, _ reason: String) -> [String: Any] {
        ["id": id, "task_id": "task-1", "revision": 1, "verdict": verdict, "reason": reason,
         "reviewer": "owner", "decided_by": "local", "decided_at": "2026-12-17T00:00:00Z", "run_watermark": 1]
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let path = request.url!.path
        paths.append(path)
        methods.append(request.httpMethod ?? "GET")
        keys.append(request.value(forHTTPHeaderField: "Idempotency-Key") ?? "")
        var value: [String: Any]
        var status = 200
        switch path {
        case "/v1/tasks":
            value = ["items": [Self.task], "next_after": NSNull()]
        case "/v1/tasks/task-1/runs":
            value = ["items": [Self.run], "next_after": NSNull()]
        case "/v1/tasks/task-1/reviews", "/v1/tasks/task-1/dispatch-blocks",
             "/v1/sessions/session-1/messages":
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/task-1/owner-reviews":
            let items = (0..<options.existing).map { Self.record("owner-\($0)", "accept", "") }
            value = ["items": items, "next_after": NSNull(), "awaiting": options.awaiting]
        case "/v1/tasks/task-1/owner-review":
            let body = try JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any] ?? [:]
            posted.append(body)
            if options.postStatus != 201 {
                status = options.postStatus
                value = ["error": ["code": options.postCode, "message": options.postCode, "request_id": "req"]]
            } else {
                value = Self.record("owner-new", body["verdict"] as? String ?? "", body["reason"] as? String ?? "")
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

        let (concluded, settled, otherToken) = try await opened(
            OwnerReviewTransport(options: .init(awaiting: false, existing: 1)))
        defer { try? FileManager.default.removeItem(at: otherToken) }
        #expect(!concluded.awaitsOwnerReview(settled))
        #expect(concluded.ownerReviews.map(\.id) == ["owner-0"])
    }

    @Test func acceptIsSignedForThisExactTaskAndTheButtonsGoAway() async throws {
        let recorder = ProofRecorder()
        let transport = OwnerReviewTransport()
        let (model, task, token) = try await opened(
            transport, proof: StubProof(proof: Self.signed, recorder: recorder))
        defer { try? FileManager.default.removeItem(at: token) }
        await model.submitOwnerReview(task, verdict: "accept", reason: "")
        #expect(model.ownerReviews.map(\.verdict) == ["accept"])
        #expect(model.ownerReviews.first?.reviewer == "owner")
        #expect(model.ownerReviewError == nil)
        #expect(!model.awaitsOwnerReview(task))
        #expect(await recorder.calls == [.init(taskID: "task-1", revision: 1, verdict: "accept", reason: "")])
        let posted = await transport.posted
        #expect(posted.count == 1)
        #expect(posted[0]["proof"] as? String == Self.signed)
        #expect(posted[0]["revision"] as? Int == 1)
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
        await model.submitOwnerReview(task, verdict: "rework", reason: "缺一份核对记录")
        #expect(model.ownerReviewError != nil)
        #expect(model.ownerReviews.isEmpty)
        #expect(model.awaitsOwnerReview(task))
        #expect(await recorder.calls == [.init(taskID: "task-1", revision: 1, verdict: "rework",
                                              reason: "缺一份核对记录")])
        let first = await transport.posted.first ?? [:]
        #expect(first["reason"] as? String == "缺一份核对记录")
    }

    @Test func withoutTheSignedBridgeNothingIsSent() async throws {
        let transport = OwnerReviewTransport()
        let (model, task, token) = try await opened(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        await model.submitOwnerReview(task, verdict: "accept", reason: "")
        #expect(model.ownerReviewError != nil)
        #expect(await transport.posted.isEmpty)
        #expect(model.awaitsOwnerReview(task))
    }
}
