import AppKit
import Foundation
import Darwin
import SwiftUI
import LiangUI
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
private func card(_ context: String, options: [String] = ["是", "否"], recommend: String? = nil,
                  action: Any = NSNull(), state: String = "open", answer: Any = NSNull(), via: Any = NSNull()) throws -> AnpaiAPI.Decision {
    var object = decision(state: state)
    object["context"] = context; object["options"] = options; object["recommend"] = recommend ?? options[0]
    object["action"] = action; object["answer"] = answer; object["answered_via"] = via
    object["answered_by"] = via is NSNull ? NSNull() : "owner"
    return try decoded(AnpaiAPI.Decision.self, object)
}
/// A weekly-review candidate in the shape `core/lines_knowledge/review_proposals.py` writes it.
private func candidateCard(trust: String = "owner", path: String = "03.knowledge/memory/deploy.md",
                           diff: String? = nil, bound: Bool = true) throws -> AnpaiAPI.Decision {
    let body = diff ?? "--- /dev/null\n+++ b/\(path)\n@@ -0,0 +1,2 @@\n+第一行\n-旧的\n"
    let context = "周复盘候选 cand-1\n来源 SHA-256 \(String(repeating: "a", count: 32)) \(String(repeating: "b", count: 32)) · \(trust)\n\n" + body
    let action: [String: Any] = ["target": ["kind": "core"], "action": "accept_candidate",
                                 "arguments": ["_anpai_bound_candidate_diff": bound]]
    return try card(context, options: ["批准", "拒绝"], recommend: "拒绝", action: action)
}
private func bot() -> [String: Any] {
    ["id": "bot", "name": "主管", "avatar": "circle", "type": "lead", "mode": "resident",
     "executors": [["cli": "fake", "model": "fake", "effort": "high"]], "studio": "fixture", "brief": "fixture",
     "listen": ["version": 1, "rules": []], "trust": "owner", "version": 1]
}
private func ref(_ char: String) -> [String: String] { ["path": "content/" + char, "sha256": String(repeating: char, count: 64)] }
private let claudeLoginFailure = "检测到 CI，Claude 连接器只支持默认登录"
private func turnErrorJSON(_ seq: Int, payload: [String: String], late: Bool = false) -> [String: Any] {
    let data: [String: Any] = ["session_id": "s1", "turn_id": "t1", "kind": "error", "late": late, "payload": payload]
    return ["version": 1, "epoch": "e", "seq": seq, "type": "session.turn_event", "data": data]
}

private func msg(_ id: String, from: String, to: String, body: String) -> [String: Any] {
    ["mid": id, "thread": "s1", "from": from, "to": to, "kind": "question", "body_ref": ref(body), "trust": "owner", "hop": 0]
}
private func interruptRejectedEvent(_ seq: Int, session: String = "s1") throws -> APIStream.Update {
    let data: [String: Any] = ["session_id": session, "turn_id": "t1", "kind": "error", "late": false,
                               "payload": ["code": "INTERRUPT_NOT_DISPATCHED", "reason": "CONFLICT"]]
    return .event(try decoded(AnpaiAPI.StreamEvent.self,
                              ["version": 1, "epoch": "e", "seq": seq, "type": "session.turn_event", "data": data]))
}
private func streamEvent(_ seq: Int, _ type: String, _ data: [String: Any]) throws -> APIStream.Update {
    .event(try decoded(AnpaiAPI.StreamEvent.self, ["version": 1, "epoch": "e", "seq": seq, "type": type, "data": data]))
}
private actor ProofStub: HumanProofProviding {
    var calls: [String] = []
    var allowed: Bool
    var inboxAllowed = true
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
    func denyInbox() { inboxAllowed = false }
    func resumeInbox(botID: String, recoveryID: String, serviceGeneration: String) async throws -> String {
        calls.append("inbox:\(botID):\(recoveryID):\(serviceGeneration)")
        guard inboxAllowed else { throw HumanProofError.rejected }
        return String(repeating: "i", count: 64)
    }
    func interrupt(runID: String, turnID: String) async throws -> String {
        calls.append("interrupt:\(runID):\(turnID)")
        guard allowed else { throw HumanProofError.rejected }
        return String(repeating: "f", count: 64)
    }
}
private final class InboxProofSocket: @unchecked Sendable {
    let path: String
    private let directory: URL
    private let descriptor: Int32
    private let lock = NSLock()
    private var received: [String: String] = [:]

    init() throws {
        directory = try TestScratch.directory(fallback: URL(fileURLWithPath: "/private/tmp"))
            .appendingPathComponent("apb-\(UUID().uuidString.prefix(8))")
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        path = directory.appendingPathComponent("proof.sock").path
        descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { throw HumanProofError.unavailable }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        let bytes = Array(path.utf8)
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        let length = socklen_t(MemoryLayout<sockaddr_un>.offset(of: \.sun_path)! + bytes.count + 1)
        let fd = descriptor
        let bound = withUnsafePointer(to: &address) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(fd, $0, length) } }
        guard bound == 0, chmod(path, 0o600) == 0, listen(descriptor, 1) == 0 else { throw HumanProofError.unavailable }
    }
    func start() {
        DispatchQueue.global().async { [self] in
            let client = accept(descriptor, nil, nil)
            guard client >= 0 else { return }
            defer { Darwin.close(client) }
            var data = Data(), buffer = [UInt8](repeating: 0, count: 1024)
            while !data.contains(10) {
                let count = Darwin.read(client, &buffer, buffer.count)
                guard count > 0 else { return }
                data.append(contentsOf: buffer.prefix(count))
            }
            guard let request = (try? JSONSerialization.jsonObject(with: data)) as? [String: String],
                  let id = request["request_id"] else { return }
            lock.lock(); received = request; lock.unlock()
            let response = ["type": "issued", "request_id": id, "proof": String(repeating: "f", count: 64),
                            "expires_at": "2099-01-01T00:00:00Z"]
            guard var payload = try? JSONSerialization.data(withJSONObject: response) else { return }
            payload.append(10)
            _ = payload.withUnsafeBytes { Darwin.send(client, $0.baseAddress, $0.count, 0) }
        }
    }
    func request() -> [String: String] { lock.lock(); defer { lock.unlock() }; return received }
    func close() { Darwin.close(descriptor); try? FileManager.default.removeItem(at: directory) }
}
@MainActor private final class LeaseClock {
    var date = Date(timeIntervalSince1970: 1_800_000_000)
    func advance(_ seconds: TimeInterval) { date.addTimeInterval(seconds) }
}
private actor ConversationTransport: APITransport {
    var requests: [URLRequest] = []
    var dropAnswer = false
    var answerPersisted = false
    var answerRefusal: (status: Int, code: String, message: String?)?
    var holdAnswerResponse = false
    var answerResponse: CheckedContinuation<Void, Never>?
    var dropResume = false
    var sessionItems: [[String: Any]] = []
    var holdSessionList = false
    var sessionListResponse: CheckedContinuation<Void, Never>?
    private let sessionListParked = TestLatch()
    var hasInboxRecovery = false
    var pendingInboxRecovery = false
    var inboxDeliveries = 0
    var inboxKeys: Set<String> = []
    var dropInboxResponse = false
    var dropUnconfirmedInboxResponse = false
    var dropHeldInboxResponse = false
    var rejectInboxResume = false
    var failInboxRead = false
    var omitInboxRecovery = false
    var inboxStateOverride: String?
    var holdInboxResponse = false
    var inboxResponse: CheckedContinuation<Void, Never>?
    private let inboxParked = TestLatch()
    var rejectResume = false
    var dropStart = false
    var dropMessageResponse = false
    var holdMessageResponse = false
    var messageResponse: CheckedContinuation<Void, Never>?
    private let messageParked = TestLatch()
    var dropInterrupt = false
    var failInterruptChecks = false
    var rejectMessage = false
    var messageRejection: (status: Int, body: String)?
    var echoSent = false
    var sentRows: [[String: Any]] = []
    func rejectNextMessage() { rejectMessage = true }
    func rejectNextMessageWithServiceMessage(status: Int, code: String, message: String) {
        let error: [String: Any] = ["code": code, "message": message,
                                    "request_id": "internal-request-id-123",
                                    "debug": "secret-stack-trace", "token": "leak-me"]
        let body = try? JSONSerialization.data(withJSONObject: ["error": error, "request_id": "fixture"])
        messageRejection = (status, body.flatMap { String(data: $0, encoding: .utf8) } ?? "{}")
    }
    var answerAnotherMessage = false
    func answerWithAnotherMessage() { answerAnotherMessage = true }
    func storeSentMessages() { echoSent = true }
    private enum Arrival: Hashable { case turnQuery, snapshot, heldCalibration, heldHistory, backoff, inboxResume, answer, streamEvents }
    private struct ArrivalWaiter {
        let after: Int
        let id: UUID
        let continuation: CheckedContinuation<Void, Never>
    }
    private var arrivals: [Arrival: ArrivalWaiter] = [:]
    /// Stands in for the backoff sleep: each window is recorded, then held open until the test ends it.
    private(set) var backoffDelays: [Duration] = []
    private var backoffTime: Duration = .zero
    /// What one advance of the backoff clock did, read in the same turn as the advance itself:
    /// work that the advance resumed cannot have registered another window by then.
    struct BackoffAdvance: Equatable, Sendable {
        /// Windows the advance ended, by their position in `backoffDelays`.
        let released: [Int]
        /// Windows still open afterwards, in the same terms.
        let open: [Int]
    }
    private struct BackoffPause {
        let window: Int
        let deadline: Duration
        let continuation: CheckedContinuation<Void, Error>
    }
    /// Windows still held open. A window's number is its position in `backoffDelays`.
    private var backoffPauses: [UUID: BackoffPause] = [:]
    /// Windows still held open, by their position in `backoffDelays`.
    var openBackoffWindows: [Int] { backoffPauses.values.map(\.window).sorted() }
    private var heldCalibrations = 0
    private var heldHistories = 0
    func turnQueryCount() -> Int { requests.count { $0.url!.path.contains("/turns/") } }
    func snapshotCount() -> Int { requests.count { $0.url?.path == "/v1/snapshot" } }
    private func count(_ arrival: Arrival) -> Int {
        switch arrival {
        case .turnQuery: return turnQueryCount()
        case .snapshot: return snapshotCount()
        case .heldCalibration: return heldCalibrations
        case .heldHistory: return heldHistories
        // A cancelled or already released window cannot be released again.
        case .backoff: return backoffPauses.values.map(\.window).max().map { $0 + 1 } ?? 0
        case .inboxResume: return requests.count { $0.url?.path == "/v1/inbox/bot/resume" }
        case .answer: return requests.count { $0.url?.path == "/v1/decisions/d1/answer" }
        case .streamEvents: return requests.count { $0.url?.path == "/v1/stream/events" }
        }
    }
    private func signal(_ arrival: Arrival) {
        if let waiter = arrivals[arrival], count(arrival) > waiter.after {
            arrivals[arrival] = nil
            waiter.continuation.resume()
        }
    }
    /// Resumes once more than `before` of `arrival` have happened; never polls the clock.
    /// The wait is bounded: an arrival that never comes is reported after a minute instead of holding the run.
    private func waitFor(_ arrival: Arrival, after before: Int, parked: TestLatch? = nil) async throws {
        try await BoundedWait.until("a \(arrival) arrival") { await self.park(arrival, after: before, parked: parked) }
    }
    /// Registers the waiter and suspends until the arrival is signalled or the wait is ended early.
    private func park(_ arrival: Arrival, after before: Int, parked: TestLatch? = nil) async {
        let id = UUID()
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                guard !Task.isCancelled else { continuation.resume(); return }
                if count(arrival) > before { continuation.resume() }
                else {
                    arrivals[arrival] = ArrivalWaiter(after: before, id: id, continuation: continuation)
                    parked?.open()
                }
            }
        } onCancel: {
            Task { await self.cancelWait(arrival, id: id) }
        }
    }
    /// Ends only the cancelled wait; a wait registered later on the same arrival stays registered.
    private func cancelWait(_ arrival: Arrival, id: UUID) {
        guard let waiter = arrivals[arrival], waiter.id == id else { return }
        arrivals[arrival] = nil
        waiter.continuation.resume()
    }
    func waitForTurnQuery(after before: Int) async throws { try await waitFor(.turnQuery, after: before) }
    func waitForSnapshotRequest(after before: Int) async throws { try await waitFor(.snapshot, after: before) }
    func waitForHeldCalibration(after before: Int) async throws { try await waitFor(.heldCalibration, after: before) }
    func waitForBackoff(after before: Int, parked: TestLatch? = nil) async throws { try await waitFor(.backoff, after: before, parked: parked) }
    func waitForHeldHistory() async throws { try await waitFor(.heldHistory, after: 0) }
    func waitForInboxResume() async throws { try await waitFor(.inboxResume, after: 0) }
    func waitForAnswer() async throws { try await waitFor(.answer, after: 0) }
    func waitForStreamEvents() async throws { try await waitFor(.streamEvents, after: 0) }
    func pauseBackoff(_ delay: Duration) async throws {
        let id = UUID()
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                guard !Task.isCancelled else { continuation.resume(throwing: CancellationError()); return }
                backoffPauses[id] = BackoffPause(window: backoffDelays.count, deadline: backoffTime + delay, continuation: continuation)
                backoffDelays.append(delay)
                signal(.backoff)
            }
        } onCancel: {
            Task { await self.cancelBackoff(id) }
        }
    }
    /// Advances virtual time; only sleeps whose deadlines have arrived are resumed.
    /// The result lists what this advance ended and what it left open.
    @discardableResult
    func advanceBackoff(by duration: Duration) -> BackoffAdvance {
        precondition(duration >= .zero)
        backoffTime += duration
        let due = backoffPauses.filter { $0.value.deadline <= backoffTime }.sorted { $0.value.window < $1.value.window }
        for id in due.map(\.key) { backoffPauses.removeValue(forKey: id)?.continuation.resume() }
        return BackoffAdvance(released: due.map(\.value.window), open: backoffPauses.values.map(\.window).sorted())
    }
    /// Ends the open window with the earliest deadline; the result is that advance's.
    @discardableResult
    func releaseBackoff(reportMissing: @Sendable () -> Void = { _ = Issue.record("No backoff window is open") }) -> BackoffAdvance {
        guard let deadline = backoffPauses.values.map(\.deadline).min() else {
            reportMissing()
            return BackoffAdvance(released: [], open: [])
        }
        return advanceBackoff(by: max(.zero, deadline - backoffTime))
    }
    private func cancelBackoff(_ id: UUID) {
        backoffPauses.removeValue(forKey: id)?.continuation.resume(throwing: CancellationError())
    }
    var interruptConflicts = 0
    var expireOnInterruptConflict = false
    var transferOnInterruptConflict = false
    var holdInterruptResponse = false
    var interruptResponse: CheckedContinuation<Void, Never>?
    var snapshotWatermark = 0
    var queueInterruptFailure = false
    var interruptFailurePublished = false
    var catchupHasGap = false
    var turnState = "succeeded"
    var replayTurnFailure = false
    var historyTurnID: String?
    var customHistory: [[String: Any]]?
    var customTurnStates: [String: String] = [:]
    var customBodies: [String: (path: String, text: String)] = [:]
    var historyWithBackgroundRun = false
    var holdHistory = false
    var historyResponse: CheckedContinuation<Void, Never>?
    var historyReadFails = false
    var newHistory = false
    var failFirstBody = false
    var paginateHistory = false
    var calibrationState: String?
    var calibrationFailures = 0
    var calibrationDecisions = false
    var holdCalibration = false
    var badBot = false
    var badCollections = false
    /// Only the next snapshot has a decision row that cannot be read; its sessions read whole.
    var badDecisions = false
    func breakBot() { badBot = true }
    func breakCollections() { badCollections = true }
    func breakDecisions() { badDecisions = true }
    var calibrationResponse: CheckedContinuation<Void, Never>?
    var malformedMessage = false
    /// Only the next history read gets a row that cannot be read; a re-read after it comes out whole.
    var malformedNextPage = false
    func breakNextHistoryPage() { malformedNextPage = true; paginateHistory = true }
    func failCalibrationOnce() { failCalibration(1) }
    func failCalibration(_ count: Int) { calibrationFailures = count }
    func includeDecisions() { calibrationDecisions = true; snapshotWatermark = 4 }
    func pauseCalibration() { holdCalibration = true }
    func finishCalibration() { calibrationResponse?.resume(); calibrationResponse = nil }
    func breakMessageMetadata() { malformedMessage = true; paginateHistory = true }
    func failNextBody() { failFirstBody = true; paginateHistory = true }
    func prepareCalibration(withTurns: Bool = true) {
        calibrationState = "busy"; snapshotWatermark = 4; historyTurnID = withTurns ? "unresolved" : nil
    }
    func includeTurns(_ id: String = "unresolved") { historyTurnID = id }
    func includeBackgroundRun() { historyWithBackgroundRun = true }
    func pauseHistory() { holdHistory = true }
    func finishHistory() { historyResponse?.resume(); historyResponse = nil }
    func failHistory() { historyReadFails = true }
    func appendHistory() { newHistory = true }
    func configureHistory(_ rows: [[String: Any]], turnStates: [String: String],
                          bodies: [String: (path: String, text: String)]) {
        customHistory = rows
        customTurnStates = turnStates
        customBodies = bodies
    }
    var ownLease = false
    var leaseTime: Date?
    var expires = Date.distantPast
    var generation = 0
    var holder: String?
    var renewalFailure = false
    var retainExpired = false
    func configureLease(at date: Date, holder: String? = nil, retainExpired: Bool = false) {
        leaseTime = date; self.holder = holder; expires = date.addingTimeInterval(30)
        self.retainExpired = retainExpired
    }
    func advanceLease(to date: Date) { leaseTime = date }
    func failRenewal() { renewalFailure = true }
    private func leaseReply(_ request: URLRequest) throws -> (Data, HTTPURLResponse)? {
        guard let date = leaseTime, request.url!.path.contains("/lease") else { return nil }
        let path = request.url!.path
        var code = 200
        if path.hasSuffix("/acquire") {
            // This fixture models a service that has confirmed the old channel is closed.
            if holder != nil && (expires > date || retainExpired) { code = 409 }
            else { generation += 1; holder = "window"; expires = date.addingTimeInterval(30) }
        } else if path.hasSuffix("/renew") {
            let body = try JSONSerialization.jsonObject(with: request.httpBody!) as! [String: Any]
            guard body["lease_id"] as? String == "lease-\(generation)", body["generation"] as? Int == generation else {
                throw APIClientError.remote(status: 409, code: "CONFLICT")
            }
            if renewalFailure { renewalFailure = false; throw URLError(.networkConnectionLost) }
            if expires <= date { code = 409 } else { expires = date.addingTimeInterval(30) }
        }
        let authenticated = request.value(forHTTPHeaderField: "X-Anpai-Lease") == "lease-\(generation)"
            && request.value(forHTTPHeaderField: "X-Anpai-Fence") == String(generation)
        let writable = holder == "window" && expires > date && (authenticated || path.hasSuffix("/acquire") || path.hasSuffix("/renew"))
        let object: [String: Any] = code == 409 ? ["error": ["code": "CONFLICT"]] : [
            "session_id": "s1", "held": holder != nil, "holder": holder as Any? ?? NSNull(),
            "lease_id": writable ? "lease-\(generation)" as Any : NSNull(), "generation": generation,
            "expires_at": holder != nil ? ISO8601DateFormatter().string(from: expires) as Any : NSNull(), "can_write": writable]
        return (try JSONSerialization.data(withJSONObject: object), HTTPURLResponse(url: request.url!, statusCode: code, httpVersion: nil, headerFields: nil)!)
    }
    func loseAnswer() { dropAnswer = true }
    func loseAppliedAnswer() { dropAnswer = true; answerPersisted = true }
    func refuseAnswer(status: Int, code: String, message: String? = nil) { answerRefusal = (status, code, message) }
    func pauseAnswerResponse() { holdAnswerResponse = true }
    func finishAnswerResponse() { answerResponse?.resume(); answerResponse = nil }
    func loseResume() { dropResume = true }
    func prepareInboxRecovery() { hasInboxRecovery = true; pendingInboxRecovery = true }
    func loseInboxResponse() { dropInboxResponse = true }
    func loseUnconfirmedInboxResponse() { dropUnconfirmedInboxResponse = true }
    func loseHeldInboxResponse() { dropHeldInboxResponse = true }
    func denyInboxResume() { rejectInboxResume = true }
    func failInboxStatus(_ fail: Bool) { failInboxRead = fail }
    func omitInboxStatus(_ omit: Bool) { omitInboxRecovery = omit }
    func overrideInboxState(_ state: String?) { inboxStateOverride = state }
    func pauseInboxResponse() { holdInboxResponse = true }
    func finishInboxResponse() { inboxResponse?.resume(); inboxResponse = nil }
    func inboxResponseIsHeld() -> Bool { inboxResponse != nil }
    func waitForInboxHold() async throws { try await inboxParked.wait() }
    func denyResume() { rejectResume = true }
    func includeSessionInList(cli: String = "fake", state: String = "starting") {
        var item = session("s2", state: state); item["cli"] = cli; sessionItems = [item]
    }
    func pauseSessionList() { holdSessionList = true }
    func finishSessionList() { sessionListResponse?.resume(); sessionListResponse = nil }
    func waitForSessionListHold() async throws { try await sessionListParked.wait() }
    func loseStart() { dropStart = true }
    func loseMessageResponse() { dropMessageResponse = true }
    func pauseMessageResponse() { holdMessageResponse = true }
    func finishMessageResponse() { messageResponse?.resume(); messageResponse = nil }
    func waitForMessageHold() async throws { try await messageParked.wait() }
    func loseInterrupt() { dropInterrupt = true; turnState = "running" }
    func failInterruptQueries() { failInterruptChecks = true }
    func restoreInterruptQueries() { failInterruptChecks = false }
    func keepRunning() { turnState = "running" }
    func failTurn(replay: Bool = false) {
        turnState = "failed"
        replayTurnFailure = replay
    }
    func rejectInterrupts(_ count: Int, expireLease: Bool = false, transferLease: Bool = false) {
        interruptConflicts = count; expireOnInterruptConflict = expireLease; transferOnInterruptConflict = transferLease
    }
    func holdNextInterruptResponse() { holdInterruptResponse = true }
    func releaseInterruptResponse() { interruptResponse?.resume(); interruptResponse = nil }
    func setSnapshotWatermark(_ value: Int) { snapshotWatermark = value }
    func queueFailureForCatchup(gap: Bool = false) { queueInterruptFailure = true; catchupHasGap = gap }
    func retainLease() { ownLease = true }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        if request.url!.path.contains("/turns/") { signal(.turnQuery) }
        if request.url?.path == "/v1/snapshot" { signal(.snapshot) }
        if request.url?.path == "/v1/inbox/bot/resume" { signal(.inboxResume) }
        if request.url?.path == "/v1/decisions/d1/answer" { signal(.answer) }
        if request.url?.path == "/v1/stream/events" { signal(.streamEvents) }
        if failInterruptChecks, request.url!.path.contains("/lease") || request.url!.path.contains("/turns/") {
            throw URLError(.notConnectedToInternet)
        }
        if let reply = try leaseReply(request) { return reply }
        let path = request.url!.path
        let post = request.httpMethod == "POST"
        if post && path == "/v1/runs/t1/interrupt" {
            if dropInterrupt { dropInterrupt = false; throw URLError(.networkConnectionLost) }
            turnState = "cancel_pending"
            let body = try JSONSerialization.data(withJSONObject: [
                "run_id": "t1", "turn_id": "t1", "state": "cancel_pending",
            ])
            return (body, HTTPURLResponse(url: request.url!, statusCode: 201, httpVersion: nil, headerFields: nil)!)
        }
        if post, path.hasSuffix("/interrupt"), interruptConflicts > 0 {
            interruptConflicts -= 1
            if expireOnInterruptConflict, let date = leaseTime { expires = date.addingTimeInterval(-1) }
            if transferOnInterruptConflict, let date = leaseTime { generation += 1; expires = date.addingTimeInterval(30) }
            throw APIClientError.remote(status: 409, code: "CONFLICT")
        }
        if let date = leaseTime, post, path.hasSuffix("/interrupt") || path.hasSuffix("/messages") {
            guard holder == "window", expires > date,
                  request.value(forHTTPHeaderField: "X-Anpai-Lease") == "lease-\(generation)",
                  request.value(forHTTPHeaderField: "X-Anpai-Fence") == String(generation) else {
                throw APIClientError.remote(status: 409, code: "CONFLICT")
            }
        }
        // The service answers a signed decision with its own error body: code, message, request_id.
        if post, path.hasPrefix("/v1/decisions/"), path.hasSuffix("/answer"), let refusal = answerRefusal {
            var error: [String: Any] = ["code": refusal.code]
            if let message = refusal.message { error["message"] = message }
            let body = try JSONSerialization.data(withJSONObject: ["error": error, "request_id": "fixture"])
            return (body, HTTPURLResponse(url: request.url!, statusCode: refusal.status, httpVersion: nil, headerFields: nil)!)
        }
        var object: Any
        let lease: [String: Any] = ["session_id": "s1", "held": true, "holder": "window", "lease_id": "lease-1",
                                    "generation": 1, "expires_at": "2099-01-01T00:00:00Z", "can_write": true]
        switch (path, post) {
        case ("/v1/inbox/bot/items", false):
            if failInboxRead { throw URLError(.notConnectedToInternet) }
            if omitInboxRecovery { object = ["items": [], "next_after": NSNull()]; break }
            let recovery: Any = hasInboxRecovery
                ? ["id": "recovery-1", "recipient_bot_id": "bot", "service_generation": "generation-1",
                   "state": inboxStateOverride ?? (pendingInboxRecovery ? "pending" : "confirmed")]
                : NSNull()
            object = ["items": [], "next_after": NSNull(), "recovery": recovery]
        case ("/v1/inbox/bot/resume", true):
            if rejectInboxResume { throw APIClientError.remote(status: 403, code: "HUMAN_PROOF_REQUIRED") }
            let body = try JSONSerialization.jsonObject(with: request.httpBody!) as! [String: Any]
            guard body["recovery_id"] as? String == "recovery-1", body["confirm"] as? Bool == true,
                  body["proof"] as? String == String(repeating: "i", count: 64),
                  let key = request.value(forHTTPHeaderField: "Idempotency-Key") else { throw APIClientError.invalidRequest }
            if dropUnconfirmedInboxResponse {
                dropUnconfirmedInboxResponse = false; throw URLError(.networkConnectionLost)
            }
            if !inboxKeys.contains(key) {
                guard pendingInboxRecovery else { throw APIClientError.remote(status: 409, code: "CONFLICT") }
                inboxKeys.insert(key); pendingInboxRecovery = false; inboxDeliveries += 1
            }
            if dropInboxResponse { dropInboxResponse = false; throw URLError(.networkConnectionLost) }
            if holdInboxResponse {
                holdInboxResponse = false
                inboxParked.open()
                await withCheckedContinuation { inboxResponse = $0 }
            }
            if dropHeldInboxResponse { dropHeldInboxResponse = false; throw URLError(.networkConnectionLost) }
            object = ["id": "recovery-1", "recipient_bot_id": "bot", "service_generation": "generation-1", "state": "confirmed"]
        case ("/v1/status", false):
            object = ["service": "anpai", "contract_version": "1", "connectors": [], "plugins": [], "tripped": false]
        case ("/v1/snapshot", false):
            if calibrationFailures > 0 { calibrationFailures -= 1; throw URLError(.networkConnectionLost) }
            let sessions = calibrationState.map { [session(state: $0)] } ?? []
            let decisions = calibrationDecisions ? [decision(state: snapshotWatermark >= 4 ? "answered" : "open"), decision("d2")] : []
            object = ["epoch": "e", "high_watermark": snapshotWatermark,
                      "objects": ["bots": badBot ? [[:], bot()] : [],
                                  "sessions": badCollections ? [[:]] : sessions, "tasks": [],
                                  "decisions": badCollections || badDecisions ? [[:], decision("d2")] : decisions]]
            badCollections = false; badDecisions = false
            if holdCalibration {
                holdCalibration = false
                await withCheckedContinuation { continuation in
                    calibrationResponse = continuation
                    heldCalibrations += 1
                    signal(.heldCalibration)
                }
            }
        case ("/v1/stream/events", false):
            let after = Int(URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems?.first { $0.name == "after" }?.value ?? "0") ?? 0
            if replayTurnFailure {
                let event = turnErrorJSON(1, payload: ["code": "CLAUDE_NON_DEFAULT_LOGIN", "reason": claudeLoginFailure])
                object = ["items": after == 0 ? [event] : [], "next_after": NSNull()]
                break
            }
            let first = after == 0 && !catchupHasGap
            let target = first ? "s2" : "s1", seq = first ? 1 : 2
            let data: [String: Any] = ["session_id": target, "turn_id": "t1", "kind": "error", "late": false,
                                       "payload": ["code": "INTERRUPT_NOT_DISPATCHED", "reason": "CONFLICT"]]
            let event: [String: Any] = ["version": 1, "epoch": "e", "seq": seq, "type": "session.turn_event", "data": data]
            object = ["items": interruptFailurePublished && after < 2 ? [event] : [],
                      "next_after": interruptFailurePublished && first ? 1 as Any : NSNull()]
        case ("/v1/sessions", false):
            object = ["items": sessionItems, "next_after": NSNull()]
            if holdSessionList {
                holdSessionList = false
                sessionListParked.open()
                await withCheckedContinuation { sessionListResponse = $0 }
            }
        case ("/v1/sessions", true):
            if dropStart { dropStart = false; throw URLError(.networkConnectionLost) }
            object = session("s2", state: "starting")
        case ("/v1/sessions/s1/lease", false), ("/v1/sessions/s2/lease", false):
            object = ownLease ? lease : ["session_id": "s1", "held": false, "holder": NSNull(), "lease_id": NSNull(),
                      "generation": 0, "expires_at": NSNull(), "can_write": false] as [String: Any]
        case ("/v1/sessions/s1/lease/acquire", true), ("/v1/sessions/s2/lease/acquire", true): object = lease
        case ("/v1/content", true): object = ref("a")
        case ("/v1/sessions/s1/messages", true), ("/v1/sessions/s2/messages", true):
            if let rejection = messageRejection {
                messageRejection = nil
                let body = Data(rejection.body.utf8)
                return (body, HTTPURLResponse(url: request.url!, statusCode: rejection.status, httpVersion: nil, headerFields: nil)!)
            }
            let input = try JSONSerialization.jsonObject(with: request.httpBody!) as! [String: Any]
            var result = input; result["from"] = "human"; result["trust"] = "owner"; result["hop"] = 0
            if rejectMessage { rejectMessage = false; throw APIClientError.remote(status: 409, code: "CONFLICT") }
            if echoSent { sentRows.append(["seq": 3 + sentRows.count, "session_id": "s1", "created_at": "2026-11-09T00:00:02Z", "turn_id": "t1", "message": result]) }
            let answered = answerAnotherMessage ? result.merging(["mid": "another"]) { $1 } : result
            answerAnotherMessage = false
            let receipt: [String: Any] = ["message": answered, "turn": ["id": "t1", "session_id": path.contains("/s2/") ? "s2" : "s1", "state": "running", "started_at": "2026-11-09T00:00:00Z"]]
            if dropMessageResponse { dropMessageResponse = false; throw URLError(.networkConnectionLost) }
            if holdMessageResponse {
                holdMessageResponse = false
                messageParked.open()
                await withCheckedContinuation { messageResponse = $0 }
            }
            object = receipt
        case ("/v1/sessions/s1/messages", false):
            if historyReadFails { throw URLError(.networkConnectionLost) }
            if holdHistory {
                holdHistory = false
                await withCheckedContinuation { continuation in
                    historyResponse = continuation
                    heldHistories += 1
                    signal(.heldHistory)
                }
            }
            if let customHistory {
                object = ["items": customHistory, "next_after": NSNull()]
                break
            }
            if historyWithBackgroundRun {
                var dispatch = msg("dispatch-t1", from: "supervisor", to: "bot", body: "a")
                dispatch["kind"] = "dispatch"
                object = ["items": [["seq": 1, "session_id": "s1", "created_at": "2026-11-09T00:00:00Z",
                                     "turn_id": "t1", "message": dispatch]], "next_after": NSNull()]
                break
            }
            let rows: [[String: Any]] = [
                ["seq": 1, "session_id": "s1", "created_at": "2026-11-09T00:00:00Z", "turn_id": historyTurnID as Any? ?? NSNull(), "message": msg("m1", from: "human", to: "bot", body: "a")],
                ["seq": 2, "session_id": "s1", "created_at": "2026-11-09T00:00:01Z", "message": msg("m2", from: "bot", to: "human", body: "b")]
            ]
            let after = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems?.first { $0.name == "after" }?.value
            let firstPage = paginateHistory && after == "0"
            let malformed = malformedMessage || malformedNextPage
            malformedNextPage = false
            let items = malformed && firstPage ? [[:]] : paginateHistory ? [rows[firstPage ? 0 : 1]] : rows + sentRows
            object = ["items": items, "next_after": firstPage ? 1 as Any : NSNull()]
        case ("/v1/sessions/s2/messages", false):
            object = ["items": newHistory ? [["seq": 3, "session_id": "s2", "created_at": "2026-11-09T00:00:02Z", "message": msg("m3", from: "human", to: "bot", body: "a")]] : [], "next_after": NSNull()] as [String: Any]
        case ("/v1/content/" + String(repeating: "a", count: 64), false):
            if failFirstBody { failFirstBody = false; throw APIClientError.remote(status: 404, code: "NOT_FOUND") }
            object = ["body_ref": ref("a"), "text": "中文🙂\n第一轮", "media_type": "text/plain"]
        case ("/v1/content/" + String(repeating: "b", count: 64), false): object = ["body_ref": ref("b"), "text": "回复🙂", "media_type": "text/plain"]
        case ("/v1/sessions/s1/turns/unresolved", false):
            object = ["id": "unresolved", "session_id": "s1", "state": "unknown", "started_at": "2026-11-09T00:00:00Z"]
        case ("/v1/sessions/s1/turns/t1", false), ("/v1/sessions/s2/turns/t1", false):
            object = ["id": "t1", "session_id": path.contains("/s2/") ? "s2" : "s1", "state": turnState, "started_at": "2026-11-09T00:00:00Z"]
        case ("/v1/sessions/s1/interrupt", true), ("/v1/sessions/s2/interrupt", true):
            if dropInterrupt { dropInterrupt = false; throw URLError(.networkConnectionLost) }
            if holdInterruptResponse {
                holdInterruptResponse = false
                await withCheckedContinuation { interruptResponse = $0 }
            }
            if queueInterruptFailure && !interruptFailurePublished { interruptFailurePublished = true; snapshotWatermark = 2 }
            object = session(path.contains("/s2/") ? "s2" : "s1", state: "busy")
        case ("/v1/decisions", false):
            object = ["items": answerPersisted ? [decision(state: "answered")] : [], "next_after": NSNull()]
        case ("/v1/decisions/d1/answer", true):
            if dropAnswer { dropAnswer = false; throw URLError(.networkConnectionLost) }
            if holdAnswerResponse {
                holdAnswerResponse = false
                await withCheckedContinuation { answerResponse = $0 }
            }
            object = decision(state: "answered")
        case ("/v1/decisions/d2/answer", true):
            object = decision("d2", state: "answered")
        case ("/v1/sessions/s1/resume", true):
            if rejectResume { throw APIClientError.remote(status: 409, code: "CONFLICT") }
            if dropResume { dropResume = false; throw URLError(.networkConnectionLost) }
            object = session("s2", state: "starting")
        default:
            if !post, path.hasPrefix("/v1/content/"),
               let body = customBodies[String(path.dropFirst("/v1/content/".count))] {
                let sha = String(path.dropFirst("/v1/content/".count))
                object = ["body_ref": ["path": body.path, "sha256": sha], "text": body.text, "media_type": "text/plain"]
                break
            }
            if !post, path.hasPrefix("/v1/sessions/s1/turns/"),
               let state = customTurnStates[String(path.dropFirst("/v1/sessions/s1/turns/".count))] {
                let id = String(path.dropFirst("/v1/sessions/s1/turns/".count))
                object = ["id": id, "session_id": "s1", "state": state, "started_at": "2026-11-09T00:00:00Z"]
                break
            }
            throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: object), HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}
@MainActor private func setup(_ state: String = "idle", proof: ProofStub = ProofStub(), clock: LeaseClock? = nil,
                             gatedBackoff: Bool = false, slot: TestLatch? = nil) throws -> (ConversationModel, ConversationTransport, ProofStub, URL) {
    let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try Data("fixture-only".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let transport = ConversationTransport()
    let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
    // A given latch stands in for the 300ms reading slots: they end when the test opens it.
    let slotDelay: @Sendable (Duration) async throws -> Void = { duration in
        if let slot { try await slot.wait(limit: .seconds(5)) } else { try await Task.sleep(for: duration) }
    }
    // A gated model parks each backoff window in the transport until the test releases it.
    let model = gatedBackoff
        ? ConversationModel(client: client, proof: proof, now: { clock?.date ?? Date() },
                            pause: { try await transport.pauseBackoff($0) }, slotDelay: slotDelay)
        : ConversationModel(client: client, proof: proof, now: { clock?.date ?? Date() }, slotDelay: slotDelay)
    model.bots = [try decoded(AnpaiAPI.Bot.self, bot())]
    model.sessions = [try decoded(AnpaiAPI.Session.self, session(state: state))]
    model.decisions = [try decoded(AnpaiAPI.Decision.self, decision()), try decoded(AnpaiAPI.Decision.self, decision("d2"))]
    model.selectedBotID = "bot"; model.selectedSessionID = "s1"; model.connection = .connected
    return (model, transport, proof, token)
}

private final class BackoffIssueCapture: @unchecked Sendable {
    private let lock = NSLock()
    private var value = 0
    func record() { lock.withLock { value += 1 } }
    var count: Int { lock.withLock { value } }
}

private enum BackoffIssueScope {
    @TaskLocal static var capture: BackoffIssueCapture?
}

#if DEBUG
@MainActor private final class ConversationTimelineTransactions {
    var events: [(rows: [String], animation: Animation?)] = []
}
#endif

@MainActor struct ConversationTests {
    @Test(.compactMapIssues { issue in
        guard case .unconditional = issue.kind,
              issue.comments.contains(where: { $0.rawValue == "No backoff window is open" }),
              let capture = BackoffIssueScope.capture else { return issue }
        capture.record()
        return nil
    })
    func missingBackoffWindowRecordsTheDefaultIssue() async {
        let transport = ConversationTransport()
        let capture = BackoffIssueCapture()
        await BackoffIssueScope.$capture.withValue(capture) {
            _ = await transport.releaseBackoff()
        }
        #expect(capture.count == 1)
    }

    @Test func missingBackoffWindowReportsAnIssueWithoutCrashing() async throws {
        let transport = ConversationTransport()
        let reported = TestLatch()
        let result = await transport.releaseBackoff(reportMissing: { reported.open() })
        try await reported.wait()
        #expect(result.released == [] && result.open == [])
    }

    @Test func aClosedBackoffWindowCannotSatisfyANewWait() async throws {
        let transport = ConversationTransport()
        let first = Task { try await transport.pauseBackoff(.seconds(4)) }
        defer { first.cancel() }
        try await transport.waitForBackoff(after: 0)
        await transport.releaseBackoff()
        try await BoundedWait.until("the first backoff to finish") { try await first.value }

        let parked = TestLatch()
        let waiter = Task { try await transport.waitForBackoff(after: 0, parked: parked) }
        defer { waiter.cancel() }
        try await parked.wait()
        let second = Task { try await transport.pauseBackoff(.seconds(8)) }
        defer { second.cancel() }
        // waitForBackoff already has a bound; preserve its error without racing another timer.
        try await waiter.value
        #expect(await transport.openBackoffWindows == [1])
        await transport.releaseBackoff()
        try await BoundedWait.until("the second backoff to finish") { try await second.value }
    }

    @Test func inboxProofBridgeBindsTheBotRecoveryAndGeneration() async throws {
        let socket = try InboxProofSocket()
        defer { socket.close() }
        socket.start()
        let proof = try await HumanProofBridge(socketPath: socket.path).resumeInbox(
            botID: "bot", recoveryID: "recovery-1", serviceGeneration: "generation-1")
        #expect(proof == String(repeating: "f", count: 64))
        let request = socket.request()
        #expect(Set(request.keys) == ["type", "request_id", "bot_id", "recovery_id", "service_generation"])
        #expect(request["type"] == "issue_inbox_resume" && request["bot_id"] == "bot")
        #expect(request["recovery_id"] == "recovery-1" && request["service_generation"] == "generation-1")
        #expect(request["request_id"]?.range(of: "^[a-f0-9]{32}$", options: .regularExpression) != nil)
    }
    @Test func resumedSessionDiscoversPendingInboxRecovery() async throws {
        let (model, transport, proof, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery()
        await model.resume()
        #expect(model.selectedSessionID == "s2")
        let requests = await transport.requests
        #expect(requests.contains { $0.url?.path == "/v1/inbox/bot/items" && $0.httpMethod == "GET" })
        #expect(!requests.contains { $0.url?.path == "/v1/inbox/bot/resume" })
        #expect(model.canResumeInbox)
        #expect(await proof.calls == ["resume:s1:lease-1:1"])
    }
    @Test func confirmingInboxRecoveryRespondsAndIgnoresRepeatedClicks() async throws {
        let (model, transport, proof, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery()
        await model.resume()
        await transport.pauseInboxResponse()
        let first = Task { await model.resumeInbox() }
        try await transport.waitForInboxResume()
        #expect(model.inboxFeedback == "正在继续送…" && model.busy)
        await model.resumeInbox()
        await transport.finishInboxResponse()
        try await BoundedWait.until("inbox recovery to finish") { await first.value }
        await model.resumeInbox()
        #expect(await transport.inboxDeliveries == 1)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/inbox/bot/resume" }.count == 1)
        #expect(await proof.calls == ["resume:s1:lease-1:1", "inbox:bot:recovery-1:generation-1"])
        #expect(!model.canResumeInbox && model.inboxFeedback == "已接着送。能送的消息会按顺序送给主管")
    }
    @Test func inboxRecoveryRetriesAnUnknownResultWithTheOriginalRequest() async throws {
        let (model, transport, proof, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery()
        await model.resume()
        await transport.loseUnconfirmedInboxResponse()
        await model.resumeInbox()
        #expect(model.retryInboxResumeAvailable && model.inboxFeedback == "没确认继续送")
        await model.resumeInbox()
        let writes = await transport.requests.filter { $0.url?.path == "/v1/inbox/bot/resume" }
        try #require(writes.count == 2)
        #expect(writes[0].httpBody == writes[1].httpBody)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(await transport.inboxDeliveries == 1)
        #expect(await proof.calls.filter { $0.hasPrefix("inbox:") }.count == 1)
        #expect(!model.retryInboxResumeAvailable && !model.canResumeInbox)
    }
    @Test func inboxRecoveryFailuresStayVisibleAndCanBeRetried() async throws {
        let (model, transport, proof, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery()
        await transport.failInboxStatus(true)
        await model.resume()
        #expect(model.inboxReadFailed && model.inboxFeedback == "没读出来有没有消息要送给主管")
        await transport.failInboxStatus(false)
        await model.refreshInboxRecovery()
        #expect(model.canResumeInbox && !model.inboxReadFailed)
        await proof.denyInbox()
        await model.resumeInbox()
        #expect(model.canResumeInbox && model.inboxFeedback?.contains("没成功") == true)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/inbox/bot/resume" }.isEmpty)

        let (denied, service, _, deniedToken) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: deniedToken) }
        await service.prepareInboxRecovery(); await denied.resume()
        await service.denyInboxResume(); await denied.resumeInbox()
        #expect(denied.inboxReadFailed && denied.inboxFeedback?.contains("没成功") == true)
        #expect(await service.inboxDeliveries == 0)
    }
    @Test func recoveredReadReportsAConfirmationAfterALostResponse() async throws {
        let (model, transport, _, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery(); await model.resume()
        await transport.loseInboxResponse()
        await transport.failInboxStatus(true)
        await model.resumeInbox()
        await model.refreshInboxRecovery()
        #expect(model.inboxReadFailed && model.retryInboxResumeAvailable)
        await transport.failInboxStatus(false); await model.refreshInboxRecovery()
        #expect(!model.inboxReadFailed && !model.retryInboxResumeAvailable)
        #expect(model.inboxFeedback == "已接着送。能送的消息会按顺序送给主管")
        #expect(await transport.inboxDeliveries == 1)
    }
    @Test func malformedInboxStatusShowsAnErrorInsteadOfHidingRecovery() async throws {
        let (model, transport, _, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery(); await transport.omitInboxStatus(true)
        await model.resume()
        #expect(model.inboxReadFailed && model.inboxFeedback == "没读出来有没有消息要送给主管")
        await transport.omitInboxStatus(false); await transport.overrideInboxState("invalid")
        await model.refreshInboxRecovery()
        #expect(model.inboxReadFailed && !model.canResumeInbox)
        await transport.overrideInboxState(nil); await model.refreshInboxRecovery()
        #expect(!model.inboxReadFailed && model.canResumeInbox)
    }
    @Test func switchingBotsDoesNotShowThePreviousBotsRecovery() async throws {
        let (model, transport, proof, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery()
        await model.refreshInboxRecovery()
        await proof.denyInbox(); await model.resumeInbox()
        #expect(model.canResumeInbox && model.inboxFeedback != nil)
        var other = bot(); other["id"] = "other"
        model.bots.append(try decoded(AnpaiAPI.Bot.self, other))
        model.selectBot("other")
        #expect(!model.canResumeInbox && model.inboxFeedback == nil && !model.inboxReadFailed)
    }
    @Test func ordinaryFailedTurnKeepsServiceReason() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.failTurn()
        await transport.failHistory()
        model.draft = "问题"
        await model.send()
        #expect(model.currentTurns.first?.displayedFailureReason == nil)
        let event = turnErrorJSON(1, payload: [
            "code": "CLAUDE_NON_DEFAULT_LOGIN", "reason": claudeLoginFailure, "stderr": "fixture stderr",
        ])
        model.apply(.event(try decoded(AnpaiAPI.StreamEvent.self, event)))
        try await BoundedWait.until("turn polls to finish") { await model.waitForPolls() }
        let turn = try #require(model.currentTurns.first)
        #expect(turn.state == "failed")
        #expect(turn.failureReason == claudeLoginFailure)
        #expect(turn.displayedFailureReason == claudeLoginFailure)
    }
    @Test func conversationTimelineCarriesFailureReasonUnderItsTurn() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.failTurn(replay: true)
        await transport.includeTurns("t1")
        #expect(await model.loadHistory("s1"))
        await model.restoreTools("s1", cursor: .init(epoch: "e", seq: 1))
        #expect(model.timeline.map(\.id) == ["message-m1", "turn-t1", "message-m2"])
        guard case .turn(let row) = model.timeline.first(where: { $0.id == "turn-t1" }) else {
            Issue.record("Missing conversation turn")
            return
        }
        #expect(row.displayedFailureReason == claudeLoginFailure)
    }
    @Test func backgroundFailureHidesReasonWhileHistoryIsPending() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.includeBackgroundRun()
        await transport.failTurn()
        await transport.pauseHistory()
        let event = turnErrorJSON(1, payload: ["reason": claudeLoginFailure])
        model.apply(.event(try decoded(AnpaiAPI.StreamEvent.self, event)))
        try await transport.waitForHeldHistory()
        #expect(await transport.historyResponse != nil)
        #expect(model.currentTurns.first?.state == "failed")
        #expect(model.currentTurns.first?.failureReason == claudeLoginFailure)
        #expect(model.currentTurns.first?.displayedFailureReason == nil)
        await transport.finishHistory()
        try await BoundedWait.until("turn polls to finish") { await model.waitForPolls() }
        #expect(model.history.map(\.id) == ["dispatch-t1"])
        #expect(model.currentTurns.first?.displayedFailureReason == nil)
    }
    @Test func backgroundFailureHidesReasonWhenHistoryReadFails() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.includeBackgroundRun()
        await transport.failTurn()
        await transport.failHistory()
        let event = turnErrorJSON(1, payload: ["reason": claudeLoginFailure])
        model.apply(.event(try decoded(AnpaiAPI.StreamEvent.self, event)))
        try await BoundedWait.until("turn polls to finish") { await model.waitForPolls() }
        #expect(model.message == "对话历史读取失败")
        let turn = try #require(model.currentTurns.first)
        #expect(turn.state == "failed")
        #expect(turn.failureReason == claudeLoginFailure)
        #expect(turn.displayedFailureReason == nil)
    }
    @Test func ordinaryFailedTurnNeedsAnExplicitNonLateReason() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.failTurn()
        model.applyTurnState(session: "s1", turn: "t1", state: "failed")
        let events = [
            turnErrorJSON(1, payload: ["code": "CONNECTOR_ERROR", "stderr": "fixture stderr at /fixture/config"]),
            turnErrorJSON(2, payload: ["reason": " \n"]),
            turnErrorJSON(3, payload: ["reason": claudeLoginFailure], late: true),
        ]
        for event in events {
            model.apply(.event(try decoded(AnpaiAPI.StreamEvent.self, event)))
            #expect(model.currentTurns.first?.failureReason == nil)
            #expect(model.currentTurns.first?.displayedFailureReason == nil)
        }
    }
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
    // 链2：一条消息一个身份；回执一到就放开 busy。
    @Test func busyEndsAtTheReceiptWhileTheHistoryReadContinues() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.draft = "回执一到就能打断"
        await transport.pauseHistory()
        let sending = Task { await model.send() }
        try await transport.waitForHeldHistory()
        #expect(!model.busy && model.activeTurn?.id == "t1" && model.activeTurn?.state == "running")
        await transport.finishHistory()
        try await BoundedWait.until("the send to finish") { await sending.value }
        #expect(model.history.map(\.text) == ["中文🙂\n第一轮", "回复🙂"])
    }
    @Test func sendShowsAnEchoAtOnceThatTheStoredMessageReplacesByMid() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.storeSentMessages()
        model.draft = "立即回显"
        await transport.pauseMessageResponse()
        let sending = Task { await model.send() }
        try await transport.waitForMessageHold()
        let echo = try #require(model.currentEchoes.first)
        #expect(model.draft.isEmpty && echo.text == "立即回显" && echo.line == "发送中")
        #expect(model.timeline.map(\.id) == ["echo-" + echo.id])
        await transport.pauseHistory()
        await transport.finishMessageResponse()
        try await transport.waitForHeldHistory()
        #expect(model.currentEchoes.first?.phase == .sent && model.currentEchoes.first?.line == nil)
        #expect(model.timeline.map(\.id) == ["echo-" + echo.id, "turn-t1"])
        await transport.finishHistory()
        try await BoundedWait.until("the send to finish") { await sending.value }
        let posted = try #require(await transport.requests.first { $0.url?.path == "/v1/sessions/s1/messages" && $0.httpMethod == "POST" })
        let body = try #require(JSONSerialization.jsonObject(with: posted.httpBody!) as? [String: Any])
        #expect(body["mid"] as? String == echo.id)
        #expect(model.echoes.isEmpty)
        #expect(model.timeline.map(\.id) == ["message-m1", "message-m2", "message-" + echo.id, "turn-t1"])
        try await BoundedWait.until("turn polls to finish") { await model.waitForPolls() }
    }
    @Test func aRefusedSendStaysInPlaceAndTriesAgainAsANewRequest() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.rejectNextMessage()
        model.draft = "没送到的这句"
        await model.send()
        let failed = try #require(model.currentEchoes.first)
        #expect(failed.phase == .failed && failed.line == "没送到" && failed.text == "没送到的这句")
        #expect(model.message == "没送到" && model.footerMessage == nil && !model.retrySendAvailable && model.draft.isEmpty)
        await model.retryEcho(failed.id)
        let writes = await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/messages" && $0.httpMethod == "POST" }
        try #require(writes.count == 2)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") != writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(!model.currentEchoes.contains { $0.id == failed.id } && model.message == nil)
    }
    @Test func aRefusedSendShowsTheServicesReasonWithoutLeakingInternalFields() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.rejectNextMessageWithServiceMessage(status: 409, code: "CONFLICT",
                                                            message: "岗位说明摘要已变更。请保存新 Bot 版本后重试。")
        model.draft = "被冲突拦住的一句话"
        await model.send()
        let failed = try #require(model.currentEchoes.first)
        #expect(failed.phase == .failed && failed.line == "没送到" && failed.text == "被冲突拦住的一句话")
        let detail = try #require(failed.failureDetail)
        #expect(detail == "岗位说明摘要已变更。请保存新 Bot 版本后重试。")
        #expect(!detail.contains("internal-request-id-123"))
        #expect(!detail.contains("secret-stack-trace"))
        #expect(!detail.contains("leak-me"))
        #expect(model.message == "没送到" && model.footerMessage == nil && model.draft.isEmpty)
    }
    @Test func sendFailureDetailUsesFriendlyTextForNetworkAndPlainHTTPErrors() {
        let network = ConversationModel.sendFailureDetail(URLError(.timedOut))
        #expect(network.contains("连不上本机服务"))
        let forbidden = ConversationModel.sendFailureDetail(APIClientError.remote(status: 403, code: "FORBIDDEN"))
        #expect(forbidden.contains("没有权限"))
        let badRequest = ConversationModel.sendFailureDetail(APIClientError.remote(status: 400, code: "INVALID_REQUEST"))
        #expect(badRequest.contains("服务没接受"))
        let conflict = ConversationModel.sendFailureDetail(APIClientError.remote(status: 409, code: "CONFLICT"))
        #expect(conflict.contains("状态或 Bot 版本"))
    }
    @Test func anUnconfirmedSendIsShownOnItsEchoAndRetriedWithTheSameRequest() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.loseMessageResponse()
        model.draft = "不确定送到没有"
        await model.send()
        #expect(model.currentEchoes.first?.line == "送达未确认" && model.footerMessage == nil && model.retrySendAvailable)
        await model.retrySend()
        #expect(model.currentEchoes.first?.phase == .sent && !model.retrySendAvailable)
    }
    @Test func aReceiptForAnotherMessageIsCheckedOnceAndKeepsTheSameRequest() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.answerWithAnotherMessage()
        model.draft = "回执对不上"
        await model.send()
        #expect(model.currentEchoes.first?.line == "送达未确认" && model.retrySendAvailable)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/messages" && $0.httpMethod == "GET" }.count == 1)
        await model.retrySend()
        let writes = await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/messages" && $0.httpMethod == "POST" }
        try #require(writes.count == 2)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(model.currentEchoes.first?.phase == .sent && !model.retrySendAvailable)
        try await BoundedWait.until("turn polls to finish") { await model.waitForPolls() }
    }
    @Test func withoutAUsableConversationSendWaitsForAStart() async throws {
        let (model, transport, _, token) = try setup("ended"); defer { try? FileManager.default.removeItem(at: token) }
        model.draft = "先写着"
        #expect(model.canType && !model.canSend && model.canStartNewSession && model.sendBlockedReason == nil)
        await model.send()
        #expect(model.draft == "先写着" && model.currentEchoes.isEmpty)
        #expect(await transport.requests.filter { $0.httpMethod == "POST" }.isEmpty)
        model.selectSession(nil, load: false)
        #expect(!model.canType && !model.canSend && model.canStartNewSession && model.inputPlaceholder == nil)
    }
    @Test func theInputStaysWritableWhileItAnswersAndSaysWhySendWaits() async throws {
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.turns = [.init(id: "t1", sessionID: "s1")]
        #expect(model.canType && !model.canSend && model.inputPlaceholder == "它还在答，可以先写下一句")
        model.draft = "下一句"
        #expect(model.sendBlockedReason == "等它答完再发")
        await model.send()
        #expect(model.draft == "下一句" && model.currentEchoes.isEmpty)
        model.connection = .unavailable
        #expect(model.sendBlockedReason == "连上本机服务后再发")
        model.draft = ""
        #expect(model.inputPlaceholder == "连不上本机服务，可以先写着")
        let (unknown, _, _, other) = try setup("unknown"); defer { try? FileManager.default.removeItem(at: other) }
        unknown.draft = "先写着"
        #expect(unknown.canType && unknown.sendBlockedReason == "它的状态不明，暂时发不了")
        #expect(ComposerKeys.stopGuard == .milliseconds(500))
    }
    @Test func aStreamedReplyIsDrawnByItsTurnAndStaysThereOnceStored() throws {
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        var turn = ConversationModel.Turn(id: "t1", sessionID: "s1")
        turn.chunks[0] = "回复🙂"; turn.state = "succeeded"; turn.inputMID = "m1"
        model.turns = [turn]
        model.history = [.init(id: "m1", text: "问", outgoing: true)]
        #expect(model.repliesDrawnByTurns.isEmpty && !model.outputIsInHistory(turn))
        model.history.append(.init(id: "r1", text: "回复🙂", outgoing: false))
        #expect(model.timeline.map(\.id) == ["message-m1", "turn-t1", "message-r1"])
        #expect(model.repliesDrawnByTurns["t1"]?.map(\.id) == ["r1"])
    }
    @Test func startupWizardNeedsACompleteIdleSnapshot() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        #expect(!model.canPresentStartupWizard)
        model.apply(.snapshot(try decoded(AnpaiAPI.Snapshot.self, ["epoch": "e", "high_watermark": 1,
            "objects": ["bots": [bot()], "sessions": [], "tasks": [], "decisions": []]])))
        #expect(model.canPresentStartupWizard)
        model.unreadableSnapshotRows = 1
        #expect(!model.canPresentStartupWizard)
        model.unreadableSnapshotRows = 0
        model.draft = "草稿"
        #expect(!model.canPresentStartupWizard)
        model.draft = ""
        #expect(model.canPresentStartupWizard)
        for state in ["idle", "busy"] {
            model.sessions = [try decoded(AnpaiAPI.Session.self, session(state: state))]
            #expect(!model.canPresentStartupWizard)
        }
    }

    @Test func draftsBelongToTheirBotAndSession() async throws {
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        var second = session("s2"); second["started_at"] = "2026-11-10T00:00:00Z"
        model.sessions.append(try decoded(AnpaiAPI.Session.self, second))
        model.draft = "给第一段对话"
        model.selectSession("s2", load: false)
        #expect(model.draft.isEmpty)
        model.draft = "给第二段对话"
        model.selectSession("s1", load: false)
        #expect(model.draft == "给第一段对话")
        var other = bot(); other["id"] = "other"
        model.bots.append(try decoded(AnpaiAPI.Bot.self, other))
        model.selectBot("other")
        #expect(model.draft.isEmpty)
        model.draft = "给另一位主管"
        model.selectBot("bot")
        #expect(model.selectedSessionID == "s2" && model.draft == "给第二段对话")
        model.selectBot("other")
        #expect(model.draft == "给另一位主管")
    }

    @Test func lateSendReceiptDoesNotClearANewerDraftVersion() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.draft = "发送时的原文"
        await transport.pauseMessageResponse()
        let sending = Task { await model.send() }
        try await transport.waitForMessageHold()
        model.draft = "回执未到又写的新稿"
        await transport.finishMessageResponse()
        try await BoundedWait.until("the send to finish") { await sending.value }
        #expect(model.draft == "回执未到又写的新稿")
    }

    @Test func lateSendReceiptOnlyClearsItsOwnConversationDraft() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.sessions.append(try decoded(AnpaiAPI.Session.self, session("s2")))
        model.draft = "第一段"
        await transport.pauseMessageResponse()
        let sending = Task { await model.send() }
        try await transport.waitForMessageHold()
        model.selectSession("s2", load: false)
        model.draft = "第二段的新稿"
        #expect(model.canSend && !model.retrySendAvailable)
        await transport.finishMessageResponse()
        try await BoundedWait.until("the first send to finish") { await sending.value }
        #expect(model.selectedSessionID == "s2" && model.draft == "第二段的新稿")
        model.selectSession("s1", load: false)
        #expect(model.draft.isEmpty)
    }

    @Test func unknownSendChecksHistoryBeforeOfferingSameKeyRetry() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.draft = "不能重复发送"
        await transport.loseMessageResponse()
        await model.send()
        #expect(model.message == "送达未确认" && model.retrySendAvailable)
        var writes = await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/messages" && $0.httpMethod == "POST" }
        #expect(writes.count == 1)
        #expect(await transport.requests.contains { $0.url?.path == "/v1/sessions/s1/messages" && $0.httpMethod == "GET" })
        await model.retrySend()
        writes = await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/messages" && $0.httpMethod == "POST" }
        try #require(writes.count == 2)
        #expect(writes[0].httpBody == writes[1].httpBody)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
    }

    @Test func unknownAnswerUsesAConfirmedStatusWithoutRetryingTheWrite() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.loseAppliedAnswer()
        await model.answer(model.decisions[0], option: "是")
        #expect(model.decisions[0].state == "answered")
        #expect(!model.retryAnswerAvailable(for: "d1") && model.answerMessage("d1") == nil)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/decisions/d1/answer" }.count == 1)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/decisions" && $0.httpMethod == "GET" }.count == 1)
    }

    @Test func anUnknownAnswerOnlyLocksItsOwnDecision() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.loseAnswer()
        await model.answer(model.decisions[0], option: "是")
        #expect(model.retryAnswerAvailable(for: "d1") && model.answerMessage("d1") == "没确认答复送到")
        await model.answer(model.decisions[1], option: "是")
        #expect(model.decisions[0].state == "open" && model.decisions[1].state == "answered")
        #expect(!model.retryAnswerAvailable(for: "d2") && model.answerMessage("d2") == nil)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/decisions/d1/answer" }.count == 1)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/decisions/d2/answer" }.count == 1)
    }

    @Test func expiredAnswerRetryWaitsForConfirmationOfCurrentOption() async throws {
        let (model, transport, proof, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.refuseAnswer(status: 403, code: "HUMAN_PROOF_REQUIRED", message: "HUMAN_PROOF_REQUIRED")
        await model.answer(model.decisions[0], option: "是")
        await model.retryAnswer("d1")
        #expect(await proof.calls == ["answer:d1:是"])
        #expect(await transport.requests.filter { $0.url?.path == "/v1/decisions/d1/answer" }.count == 1)
        await model.answer(model.decisions[0], option: "否")
        #expect(await proof.calls == ["answer:d1:是", "answer:d1:否"])
    }

    @Test func unknownStartDoesNotAdoptAMatchingSessionFromTheList() async throws {
        let (model, transport, _, token) = try setup("ended"); defer { try? FileManager.default.removeItem(at: token) }
        await transport.includeSessionInList()
        await transport.loseStart()
        await model.startSession()
        #expect(model.selectedSessionID == "s1" && model.retryStartAvailable)
        #expect(model.message == "还没确认对话已打开")
        #expect(await transport.requests.filter { $0.url?.path == "/v1/sessions" && $0.httpMethod == "POST" }.count == 1)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/sessions" && $0.httpMethod == "GET" }.count == 1)
    }

    @Test func unknownResumeReadsThePaginatedSessionList() async throws {
        let (model, transport, _, token) = try setup("unknown"); defer { try? FileManager.default.removeItem(at: token) }
        await transport.includeSessionInList()
        await transport.loseResume()
        await model.resume()
        #expect(model.selectedSessionID == "s2" && !model.retryResumeAvailable)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/sessions" && $0.httpMethod == "GET" }.count == 1)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/resume" }.count == 1)
    }

    @Test func delayedResumeStatusCheckDoesNotReplaceNewerStreamState() async throws {
        let (model, transport, _, token) = try setup("unknown"); defer { try? FileManager.default.removeItem(at: token) }
        await transport.includeSessionInList(state: "idle")
        await transport.pauseSessionList()
        await transport.loseResume()
        let resuming = Task { await model.resume() }
        try await transport.waitForSessionListHold()
        model.apply(try streamEvent(10, "session.state", session("s2", state: "busy")))
        #expect(model.sessions.first { $0.id == "s2" }?.state == "busy")
        await transport.finishSessionList()
        try await BoundedWait.until("the resumed status check to finish") { await resuming.value }
        #expect(model.selectedSessionID == "s2" && !model.retryResumeAvailable)
        #expect(model.sessions.first { $0.id == "s2" }?.state == "busy")
    }

    @Test func unknownResumeRequiresBothConnectorAndNativeIDToMatch() async throws {
        let (model, transport, _, token) = try setup("unknown"); defer { try? FileManager.default.removeItem(at: token) }
        await transport.includeSessionInList(cli: "different")
        await transport.loseResume()
        await model.resume()
        #expect(model.selectedSessionID == "s1" && model.retryResumeAvailable)
        #expect(model.conversationMessage == "还没确认接上")
        #expect(await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/resume" }.count == 1)
    }

    @Test func sharedInboxFixtureDropsImmediatelyWhenBothFlagsAreSet() async throws {
        let (model, transport, _, token) = try setup("unknown"); defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery()
        await model.resume()
        await transport.pauseInboxResponse()
        await transport.loseInboxResponse()
        let continuing = Task { await model.resumeInbox() }
        try await transport.waitForInboxResume()
        let wasHeld = await transport.inboxResponseIsHeld()
        if wasHeld { await transport.finishInboxResponse() }
        try await BoundedWait.until("the dropped inbox response to finish") { await continuing.value }
        #expect(!wasHeld)
        #expect(await transport.holdInboxResponse)
        #expect(await transport.inboxDeliveries == 1)
    }

    @Test func lostInboxResponseChecksTheOriginalRecoveryAfterSwitchingBots() async throws {
        let (model, transport, _, token) = try setup("unknown"); defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery()
        await model.resume()
        var other = bot(); other["id"] = "other"
        model.bots.append(try decoded(AnpaiAPI.Bot.self, other))
        await transport.pauseInboxResponse()
        await transport.loseHeldInboxResponse()
        let continuing = Task { await model.resumeInbox() }
        try await transport.waitForInboxHold()
        model.selectBot("other")
        await transport.finishInboxResponse()
        try await BoundedWait.until("inbox recovery to finish") { await continuing.value }
        #expect(await transport.requests.contains { $0.url?.path == "/v1/inbox/other/items" } == false)
        #expect(await transport.inboxDeliveries == 1)
        model.selectBot("bot")
        #expect(!model.retryInboxResumeAvailable && !model.canResumeInbox)
    }

    @Test func unknownStartRetryStaysWithItsOriginalSession() async throws {
        let (model, transport, _, token) = try setup("ended"); defer { try? FileManager.default.removeItem(at: token) }
        model.sessions.append(try decoded(AnpaiAPI.Session.self, session("s2", state: "ended")))
        await transport.loseStart()
        await model.startSession()
        #expect(model.selectedSessionID == "s1" && model.retryStartAvailable)
        model.selectSession("s2", load: false)
        #expect(model.canStartNewSession && !model.retryStartAvailable && model.conversationMessage == nil)
        model.selectSession("s1", load: false)
        #expect(model.retryStartAvailable && model.conversationMessage == "还没确认对话已打开")
    }

    @Test func unreadableBodyKeepsHistoryOrder() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.failNextBody()
        await model.loadHistory("s1")
        #expect(model.history.map(\.id) == ["m1", "m2"])
        #expect(model.history.first?.failedBody?.sha256 == String(repeating: "a", count: 64))
        #expect(model.history.last?.text == "回复🙂")
        #expect(model.message == nil)
        let before = await transport.requests
        #expect(before.filter { $0.url?.path.hasSuffix("/messages") == true }.count == 2)
        let ids = model.timeline.map(\.id)
        await model.retryHistoryBody("m1")
        let retry = await transport.requests.dropFirst(before.count)
        #expect(retry.map { $0.url?.path } == ["/v1/content/" + String(repeating: "a", count: 64)])
        #expect(model.history.map(\.text) == ["中文🙂\n第一轮", "回复🙂"])
        #expect(model.history.allSatisfy { $0.failedBody == nil })
        #expect(model.timeline.map(\.id) == ids)
    }
    @Test func skippedEventMarksItsTurnAndCalibratesOnce() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareCalibration()
        model.history = [.init(id: "m1", text: "先", outgoing: true, turnID: "unresolved")]
        model.applyTurnState(session: "s1", turn: "unresolved", state: "running")
        let update = APIStream.Update.skipped(.init(epoch: "e", seq: 2), sessionID: "s1", turnID: "unresolved")
        model.apply(update)
        model.apply(update)
        #expect(model.timeline.map(\.id) == ["message-m1", "turn-unresolved", "gap-e:2"])
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(model.selectedSession?.state == "busy")
        #expect(model.currentTurns.first?.state == "unknown")
        #expect(model.timeline.map(\.id) == ["message-m1", "turn-unresolved", "gap-e:2", "message-m2"])
        let requests = await transport.requests
        #expect(requests.filter { $0.url?.path == "/v1/snapshot" }.count == 1)
        #expect(requests.filter { $0.url?.path == "/v1/sessions/s1/messages" }.count == 1)
        for seq in [3, 5] {
            let event = try decoded(AnpaiAPI.StreamEvent.self, ["version": 1, "epoch": "e", "seq": seq,
                "type": "session.state", "data": session(state: "starting")])
            model.apply(.event(event))
            #expect(model.selectedSession?.state == (seq == 3 ? "busy" : "starting"))
        }
    }
    // Explicit event waits have their own bounds; the suite can delay any main-actor test.
    @Test func calibrationRetriesAndCoalescesPendingGaps() async throws {
        let (model, transport, _, token) = try setup(gatedBackoff: true); defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareCalibration()
        await transport.failCalibrationOnce()
        await transport.pauseCalibration()
        model.apply(.skipped(.init(epoch: "e", seq: 1), sessionID: "s1", turnID: nil))
        try await transport.waitForBackoff(after: 0)
        await transport.releaseBackoff()
        try await transport.waitForHeldCalibration(after: 0)
        #expect(await transport.snapshotCount() == 2)
        model.apply(.skipped(.init(epoch: "e", seq: 2), sessionID: "s1", turnID: nil))
        await transport.finishCalibration()
        // A gap that arrives while a calibration is in flight is covered by it, never by a third read.
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(model.selectedSession?.state == "busy")
        #expect(model.currentStreamGaps.count == 2)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/snapshot" }.count == 2)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/messages" }.count == 1)
    }

    @Test func calibrationBacksOffWhenSnapshotReadFails() async throws {
        let (model, transport, _, token) = try setup(gatedBackoff: true)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareCalibration()
        await transport.failCalibration(6)
        model.apply(.skipped(.init(epoch: "e", seq: 1), sessionID: "s1", turnID: nil))
        let delays: [Duration] = [.seconds(4), .seconds(8), .seconds(16), .seconds(32), .seconds(60), .seconds(60)]
        for (window, delay) in delays.enumerated() {
            try await transport.waitForSnapshotRequest(after: window)
            try await transport.waitForBackoff(after: window)
            #expect(await transport.backoffDelays[window] == delay)
            if window == 0 {
                // Additional stream gaps during the same backoff must not start another calibration.
                model.apply(.skipped(.init(epoch: "e", seq: 2), sessionID: "s1", turnID: nil))
                model.apply(.skipped(.init(epoch: "e", seq: 3), sessionID: "s1", turnID: nil))
            }
            // Advance to one millisecond before the deadline. The sleep must still be registered.
            let before = await transport.advanceBackoff(by: delay - .milliseconds(1))
            #expect(before.released == [] && before.open == [window])
            #expect(await transport.snapshotCount() == window + 1)
            // The advance itself says which window it ended. A count of open windows read afterwards
            // could already include the next window, which the failed read opens as soon as this one ends.
            let atDeadline = await transport.advanceBackoff(by: .milliseconds(1))
            #expect(atDeadline.released == [window] && atDeadline.open == [])
        }
        #expect(await transport.backoffDelays == delays)
        try await transport.waitForSnapshotRequest(after: 6)
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(await transport.snapshotCount() == 7)
    }

    /// The read that a released window triggers fails at once and opens the next window. A count of
    /// open windows read after the release therefore says nothing about the release: by then the
    /// count is one again. What the advance ended is fixed when it happens, so that is what is checked.
    @Test func releasedBackoffWindowIsNotConfusedWithTheNextOne() async throws {
        let (model, transport, _, token) = try setup(gatedBackoff: true)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareCalibration()
        await transport.failCalibration(6)
        model.apply(.skipped(.init(epoch: "e", seq: 1), sessionID: "s1", turnID: nil))
        try await transport.waitForSnapshotRequest(after: 0)
        try await transport.waitForBackoff(after: 0)
        let release = await transport.advanceBackoff(by: .seconds(4))
        // Let the second read fail and register the 8s window before anything else is read.
        try await transport.waitForSnapshotRequest(after: 1)
        try await transport.waitForBackoff(after: 1)
        #expect(await transport.backoffDelays == [.seconds(4), .seconds(8)])
        #expect(await transport.openBackoffWindows == [1])
        #expect(release.released == [0] && release.open == [])
        for window in 1...5 {
            try await transport.waitForBackoff(after: window)
            let next = await transport.releaseBackoff()
            #expect(next.released == [window] && next.open == [])
        }
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(await transport.snapshotCount() == 7)
    }

    @Test func backoffAdvanceReportsTheWindowsItEndedAndThoseStillOpen() async throws {
        let transport = ConversationTransport()
        let short = Task { try await transport.pauseBackoff(.seconds(4)) }
        try await transport.waitForBackoff(after: 0)
        let middle = Task { try await transport.pauseBackoff(.seconds(6)) }
        try await transport.waitForBackoff(after: 1)
        let long = Task { try await transport.pauseBackoff(.seconds(60)) }
        try await transport.waitForBackoff(after: 2)
        #expect(await transport.openBackoffWindows == [0, 1, 2])
        let ended = await transport.advanceBackoff(by: .seconds(4))
        #expect(ended == ConversationTransport.BackoffAdvance(released: [0], open: [1, 2]))
        let endedLater = await transport.advanceBackoff(by: .seconds(2))
        #expect(endedLater == ConversationTransport.BackoffAdvance(released: [1], open: [2]))
        // A cancelled window is no longer open, and its pause ends in the cancellation.
        long.cancel()
        await #expect(throws: CancellationError.self) {
            try await BoundedWait.until("the cancelled pause to end") { try await long.value }
        }
        #expect(await transport.openBackoffWindows.isEmpty)
        try await BoundedWait.until("the released pauses to end") { try await short.value; try await middle.value }
        #expect(await transport.backoffDelays == [.seconds(4), .seconds(6), .seconds(60)])
    }

    @Test func slowCalibrationCannotReplaceNewerStreamState() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareCalibration(withTurns: false)
        await transport.includeDecisions()
        await transport.pauseCalibration()
        model.apply(.skipped(.init(epoch: "e", seq: 2), sessionID: "s1", turnID: nil))
        try await transport.waitForHeldCalibration(after: 0)
        let updates: [(String, [String: Any])] = [("session.state", session(state: "idle")),
            ("decision.answered", decision("d2", state: "answered"))]
        for (i, update) in updates.enumerated() {
            model.apply(.event(try decoded(AnpaiAPI.StreamEvent.self, ["version": 1, "epoch": "e", "seq": 5 + i,
                "type": update.0, "data": update.1])))
        }
        await transport.finishCalibration()
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(model.selectedSession?.state == "idle")
        #expect(model.decisions.first { $0.id == "d1" }?.state == "answered")
        #expect(model.decisions.first { $0.id == "d2" }?.state == "answered")
        model.apply(.snapshot(try decoded(AnpaiAPI.Snapshot.self, ["epoch": "e", "high_watermark": 3,
            "objects": ["bots": [bot()], "sessions": [session(state: "starting")],
                        "tasks": [], "decisions": [decision(), decision("d2")]]])))
        #expect(model.selectedSession?.state == "idle")
        #expect(model.decisions.allSatisfy { $0.state == "answered" })
    }

    @Test func calibrationUpdatesDecisionsWithoutSelectedSessionAndRejectsOlderEvents() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.selectSession(nil, load: false)
        model.decisions = [try decoded(AnpaiAPI.Decision.self, decision())]
        await transport.includeDecisions()
        model.apply(.skipped(.init(epoch: "e", seq: 2), sessionID: nil, turnID: nil))
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        let older = try decoded(AnpaiAPI.StreamEvent.self, ["version": 1, "epoch": "e", "seq": 3,
            "type": "decision.created", "data": decision()])
        model.apply(.event(older))
        #expect(model.decisions.map(\.state) == ["answered", "open"])
    }

    @Test func malformedMessageMetadataKeepsLaterPage() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.breakMessageMetadata()
        await model.loadHistory("s1")
        #expect(model.history.map(\.id) == ["m2"] && model.unreadableMessages == 1)
    }

    @Test func unreadableInterruptRejectionDoesNotEnableSecondRequest() async throws {
        let (model, transport, _, token) = try setup("busy"); defer { try? FileManager.default.removeItem(at: token) }
        await transport.keepRunning()
        model.applyTurnState(session: "s1", turn: "t1", state: "running")
        await model.interrupt()
        #expect(model.activeTurn?.state == "cancel_pending")
        await transport.prepareCalibration(withTurns: false)
        model.apply(.skipped(.init(epoch: "e", seq: 2), sessionID: "s1", turnID: "t1"))
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(model.activeTurn?.state == "cancel_pending")
        await model.interrupt()
        #expect(await transport.requests.filter { $0.url?.path.hasSuffix("/interrupt") == true }.count == 1)
    }

    @Test func interruptBaselineToleratesBrokenBot() async throws {
        let (model, transport, _, token) = try setup("busy"); defer { try? FileManager.default.removeItem(at: token) }
        await transport.breakBot()
        model.applyTurnState(session: "s1", turn: "t1", state: "running")
        await model.interrupt()
        let requests = await transport.requests.filter { $0.url?.path.hasSuffix("/interrupt") == true }
        let write = try #require(requests.first)
        #expect(requests.count == 1 && write.url?.path == "/v1/sessions/s1/interrupt")
        #expect(write.httpBody == Data("{}".utf8) && write.value(forHTTPHeaderField: "X-Anpai-Fence") == "1")
        #expect(write.value(forHTTPHeaderField: "X-Anpai-Lease") == "lease-1")
        #expect(write.value(forHTTPHeaderField: "Idempotency-Key") != nil)
    }

    @Test func sameWatermarkCalibrationRepairsUnreadableCollections() async throws {
        let (model, transport, _, token) = try setup(gatedBackoff: true); defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareCalibration(withTurns: false)
        await transport.includeDecisions()
        await transport.breakCollections()
        model.apply(.skipped(.init(epoch: "e", seq: 2), sessionID: "s1", turnID: nil))
        try await transport.waitForBackoff(after: 0)
        await transport.releaseBackoff()
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(model.selectedSession?.state == "busy" && model.decisions.first?.state == "answered")
        #expect(await transport.requests.filter { $0.url?.path == "/v1/snapshot" }.count == 2)
    }

    @Test func partialCalibrationOnlyCoversSuccessfullyReadRows() async throws {
        let (model, transport, _, token) = try setup(gatedBackoff: true); defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareCalibration(withTurns: false)
        await transport.includeDecisions()
        await transport.breakCollections()
        model.apply(.skipped(.init(epoch: "e", seq: 2), sessionID: "s1", turnID: nil))
        try await transport.waitForBackoff(after: 0)
        try #require(model.unreadableSnapshotRows == 2)

        let updates: [(String, [String: Any])] = [("decision.answered", decision(state: "answered")),
            ("decision.answered", decision("d2", state: "answered")), ("session.state", session(state: "starting"))]
        for (type, data) in updates {
            model.apply(.event(try decoded(AnpaiAPI.StreamEvent.self, ["version": 1, "epoch": "e", "seq": 3,
                                                                       "type": type, "data": data])))
        }
        #expect(model.decisions.first { $0.id == "d1" }?.state == "answered")
        #expect(model.decisions.first { $0.id == "d2" }?.state == "open")
        #expect(model.selectedSession?.state == "starting")
        await transport.releaseBackoff()
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
    }

    @Test func cancelledCalibrationRestartsInSameEpochAndIgnoresOldReply() async throws {
        let (model, transport, _, token) = try setup(gatedBackoff: true); defer { try? FileManager.default.removeItem(at: token) }
        await transport.setSnapshotWatermark(2)
        let first = Task { await model.run() }
        defer { first.cancel() }
        try await transport.waitForStreamEvents()
        await transport.includeDecisions()
        await transport.pauseCalibration()
        model.apply(.skipped(.init(epoch: "e", seq: 3), sessionID: nil, turnID: nil))
        try await transport.waitForHeldCalibration(after: 0)
        #expect(await transport.calibrationResponse != nil)
        first.cancel()
        try await BoundedWait.until("the first stream to finish") { await first.value }
        await transport.setSnapshotWatermark(2)
        let second = Task { await model.run() }
        defer { second.cancel() }
        // The restarted calibration reads a snapshot that does not cover the gap, then backs off.
        try await transport.waitForBackoff(after: 0)
        try await transport.waitForSnapshotRequest(after: 3)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/snapshot" }.count >= 4)
        await transport.finishCalibration()
        // The old reply lands after the restart: once its task has settled, it must have changed nothing.
        try await BoundedWait.until("calibrations to drop to one") { await model.waitForCalibrations(toDropTo: 1) }
        #expect(model.decisions.first?.state != "answered")
        await transport.setSnapshotWatermark(4)
        await transport.releaseBackoff()
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(model.decisions.first?.state == "answered")
        second.cancel()
        try await BoundedWait.until("the second stream to finish") { await second.value }
    }

    @Test func outputBelongsToItsTurnAndServerCompletionIsAuthoritative() throws {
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
        #expect(model.turns.first { $0.id == "old" }?.state == "succeeded")
        model.applyTurnState(session: "s1", turn: "old", state: "succeeded")
        #expect(model.turns.first { $0.id == "old" }?.state == "succeeded")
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
    @Test func botEventsJoinTheRailAndAnOlderVersionNeverReplacesANewerOne() throws {
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        func rail(_ id: String) -> AnpaiAPI.Bot? { model.bots.first { $0.id == id } }
        func work(_ id: String) -> AnpaiAPI.Bot? { model.work.bots.first { $0.id == id } }
        var created = bot(); created["id"] = "bot-2"; created["name"] = "新同事"
        model.apply(try streamEvent(1, "bot.created", created))
        #expect(model.bots.map(\.id) == ["bot", "bot-2"] && model.selectedBotID == "bot")
        #expect(model.work.bots.map(\.id) == ["bot", "bot-2"])
        var renamed = created; renamed["name"] = "改名后"; renamed["version"] = 2
        model.apply(try streamEvent(2, "bot.updated", renamed))
        #expect(rail("bot-2") == (try decoded(AnpaiAPI.Bot.self, renamed)) && work("bot-2")?.name == "改名后")
        model.apply(try streamEvent(3, "bot.updated", renamed))  // delivered twice: nothing new
        #expect(rail("bot-2") == (try decoded(AnpaiAPI.Bot.self, renamed)))
        var again = renamed; again["name"] = "再改名"; again["version"] = 3
        model.apply(try streamEvent(4, "bot.updated", again))
        #expect(rail("bot-2") == (try decoded(AnpaiAPI.Bot.self, again)) && work("bot-2")?.name == "再改名")
        model.apply(try streamEvent(5, "bot.updated", renamed))  // an older definition delivered later
        model.apply(try streamEvent(6, "bot.created", created))
        #expect(rail("bot-2") == (try decoded(AnpaiAPI.Bot.self, again)) && model.bots.count == 2)
        model.selectBot("bot-2")
        var fourth = again; fourth["name"] = "第四次"; fourth["version"] = 4
        model.apply(try streamEvent(7, "bot.updated", fourth))
        #expect(model.selectedBotID == "bot-2" && model.selectedBot?.name == "第四次")
    }
    @Test func lateSaveReceiptDoesNotReplaceNewerStreamBot() throws {
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        var newest = bot(); newest["id"] = "bot-2"; newest["name"] = "流更新"; newest["version"] = 3
        model.apply(try streamEvent(1, "bot.updated", newest))
        var stale = newest; stale["name"] = "旧回执"; stale["version"] = 2
        model.savedBot(try decoded(AnpaiAPI.Bot.self, stale))
        #expect(model.selectedBotID == "bot-2")
        #expect(model.bots.first { $0.id == "bot-2" }?.version == 3)
        #expect(model.bots.first { $0.id == "bot-2" }?.name == "流更新")
        #expect(model.work.bots.first { $0.id == "bot-2" }?.version == 3)
        var fresh = newest; fresh["name"] = "新回执"; fresh["version"] = 4
        model.savedBot(try decoded(AnpaiAPI.Bot.self, fresh))
        #expect(model.bots.first { $0.id == "bot-2" }?.version == 4)
        #expect(model.work.bots.first { $0.id == "bot-2" }?.name == "新回执")
    }
    @Test func anExpiredDecisionCollapsesKeepsItsAnswerAndDropsItsPick() async throws {
        let (model, transport, proof, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        let open = try decoded(AnpaiAPI.Decision.self, decision())
        model.choose("否", for: "d1"); model.choose("否", for: "d2")
        #expect(DecisionRow.showsOptions(open) && model.choice(for: "d1") == "否")
        var expired = decision(); expired["state"] = "expired"
        model.apply(try streamEvent(1, "decision.expired", expired))
        #expect(model.decisions[0] == (try decoded(AnpaiAPI.Decision.self, expired)))
        #expect(!DecisionRow.showsOptions(model.decisions[0]) && DecisionRow.status(model.decisions[0]) == "过期了，没有答复")
        #expect(model.choice(for: "d1") == nil)  // its pick goes, and with the options its submit button
        #expect(DecisionRow.showsOptions(model.decisions[1]) && model.choice(for: "d2") == "否")  // the other one stays
        // A stale open copy can no longer start an answer.
        await model.answer(open, option: "是")
        let calls = await proof.calls, requests = await transport.requests
        #expect(calls.isEmpty && requests.isEmpty)

        let answered = try decoded(AnpaiAPI.Decision.self, decision("d2", state: "answered"))
        #expect(DecisionRow.status(answered) == nil)  // its verified answer record needs no extra line
        model.apply(try streamEvent(2, "decision.answered", decision("d2", state: "answered")))
        var kept = decision("d2", state: "answered"); kept["state"] = "expired"
        model.apply(try streamEvent(3, "decision.expired", kept))
        #expect(model.decisions[1] == (try decoded(AnpaiAPI.Decision.self, kept)))
        #expect(model.decisions[1].answer == "是" && model.decisions[1].answered_by == "owner" && model.decisions[1].answered_via == "signed_app")
        #expect(DecisionRow.status(model.decisions[1]) == "已过期")
    }
    @Test func theTitleIsTheFirstLineThatSaysSomething() throws {
        let long = String(repeating: "一二三四五六七八九十", count: 4) + "多"
        let cases: [(AnpaiAPI.Decision, String)] = [
            (try candidateCard(), "新记忆：deploy.md"),
            (try card("# 要把 3 条内容写进共享记忆\n/a/b"), "要把 3 条内容写进共享记忆"),
            (try card(""), "有一件事等你定"),
            (try card("---\n***\n> -"), "有一件事等你定"),
            (try card(long), String(long.prefix(40)) + "…"),
            (try card("\n  \n  - 第二行\t才是  标题\n正文"), "第二行 才是 标题"),
        ]
        for (decision, title) in cases { #expect(DecisionRow.pinnedTitle(decision) == title) }
        #expect(DecisionRow.pinnedHelp(try card(long)) == long)
        #expect(DecisionRow.firstLine("1. 第一步")?.text == "第一步" && DecisionRow.firstLine("1.5 倍")?.text == "1.5 倍")
        #expect(DecisionRow.firstLine("> 引用 [已打码]")?.text == "引用 ［已打码］")
        #expect(DecisionRow.title(try card("标题\n\n第二段\n\t原样")) == "标题")
        #expect(DecisionRow.body(try card("标题\n\n第二段\n\t原样")) == "第二段\n\t原样")
        #expect(DecisionRow.body(try card("只有标题")) == "")
    }

    @Test func aWeeklyReviewCandidateSplitsOnlyInTheShapeTheServiceWrites() throws {
        let shown = try #require(DecisionRow.candidate(try candidateCard()))
        #expect(shown.title == "新记忆：deploy.md" && shown.source == "来源：你")
        #expect(shown.header.hasPrefix("周复盘候选 cand-1\n来源 SHA-256 ") && shown.diff.hasPrefix("--- /dev/null\n+++ b/"))
        #expect(String(DecisionRow.diffText(shown.diff).characters) == shown.diff)  // verbatim, only coloured
        #expect(DecisionRow.candidate(try candidateCard(trust: "colleague", path: "03.knowledge/lessons/a.md"))?.title == "新经验：a.md")
        #expect(DecisionRow.candidate(try candidateCard(trust: "external", path: "03.knowledge/runbooks/b.md"))?.source == "来源：外部")
        let empty = try candidateCard(diff: "diff --git a/03.knowledge/memory/e.md b/03.knowledge/memory/e.md\nnew file mode 100644\n")
        #expect(DecisionRow.candidate(empty)?.title == "新记忆：e.md")
        // Anything else stays a plain card.
        #expect(DecisionRow.candidate(try candidateCard(bound: false)) == nil)
        #expect(DecisionRow.candidate(try candidateCard(trust: "someone")) == nil)
        #expect(DecisionRow.candidate(try candidateCard(path: "03.knowledge/other/c.md")) == nil)
        #expect(DecisionRow.candidate(try card("周复盘候选 x\n来源 SHA-256 a b · owner\n\n+++ b/03.knowledge/memory/d.md")) == nil)
        // A bound diff it does not recognise keeps the verbatim rendering, markers and all.
        let odd = try candidateCard(path: "03.knowledge/other/c.md",
                                    diff: "--- /dev/null\n+++ b/03.knowledge/other/c.md\n+key [REDACTED]\n")
        #expect(DecisionRow.cardTitle(odd) == nil && String(DecisionRow.context(odd).characters) == odd.context)
        #expect(DecisionRow.cardTitle(try card("# 标题\n正文")) == "标题")
    }

    @Test func ordinaryDiffTextKeepsTheNormalConversationRendering() throws {
        let diff = "--- /dev/null\n+++ b/03.knowledge/memory/probe.md\n+[已打码]\r\n-旧文\n"
        let ordinary = try candidateCard(diff: diff, bound: false)
        #expect(DecisionRow.candidate(ordinary) == nil)
        let plain = DecisionRow.context(ordinary)
        #expect(String(plain.characters).contains("+［已打码］"))
        #expect(plain.runs.allSatisfy { $0.foregroundColor == nil })
        let bound = try candidateCard(diff: diff)
        let candidate = try #require(DecisionRow.candidate(bound))
        #expect(Data(candidate.diff.utf8) == Data(diff.utf8))
        #expect(Data(String(DecisionRow.diffText(candidate.diff).characters).utf8) == Data(diff.utf8))
    }

    @Test func optionsShowTheirDisplayNamesAndTheButtonNamesThePick() throws {
        let plain = try card("要不要继续")
        #expect(DecisionRow.submitTitle(plain, choice: nil) == "先选一项")
        #expect(DecisionRow.submitTitle(plain, choice: "否") == "按「否」办")
        let twelve = String(repeating: "长", count: 12), thirteen = twelve + "长"
        let long = try card("选一个", options: [twelve, thirteen])
        #expect(DecisionRow.submitTitle(long, choice: twelve) == "按「\(twelve)」办")
        #expect(DecisionRow.submitTitle(long, choice: thirteen) == "按这个办")
        // A notice: one option, no action. One button, 知道了; the answer stays the option itself.
        let notice = try card("外部消息：有人找你", options: ["稍后处理"])
        #expect(DecisionRow.isNotice(notice) && DecisionRow.submitTitle(notice, choice: nil) == "知道了")
        #expect(DecisionRow.displayName("稍后处理", in: notice) == "知道了")
        // The workspace check's two options.
        let check = try card("工作空间检查发现 1 个问题", options: ["已处理", "稍后处理"], recommend: "稍后处理")
        #expect(DecisionRow.displayName("已处理", in: check) == "我改好了" && DecisionRow.displayName("稍后处理", in: check) == "先不管")
        #expect(DecisionRow.submitTitle(check, choice: "已处理") == "按「我改好了」办")
        // The recommendation is an outline on cards without an action, and nothing on cards with one.
        #expect(DecisionRow.outlinesRecommend("稍后处理", in: check) && !DecisionRow.outlinesRecommend("已处理", in: check))
        let gated = try candidateCard()
        #expect(!DecisionRow.outlinesRecommend("拒绝", in: gated) && DecisionRow.displayName("拒绝", in: gated) == "拒绝")
        #expect(!DecisionRow.outlinesRecommend("稍后处理", in: notice))
    }

    @Test func aSettledCardSaysHowItEnded() throws {
        let mac = try card("x", state: "answered", answer: "是", via: "mac_signed")
        #expect(DecisionRow.answerLine(mac) == "你答：是 · 在 Mac 上确认" && DecisionRow.status(mac) == nil)
        #expect(DecisionRow.answerLine(try card("x", state: "answered", answer: "否", via: "web_passkey")) == "你答：否 · 在网页上确认")
        #expect(DecisionRow.answerLine(try card("x", state: "answered", answer: "是", via: "signed_app")) == "你答：是")
        #expect(DecisionRow.status(try card("x", state: "answered", answer: "是")) == "已答")
        #expect(DecisionRow.status(try card("x", state: "executed", answer: "是", via: "mac_signed")) == "已执行")
        #expect(DecisionRow.status(try card("x", state: "expired")) == "过期了，没有答复")
        let acting = try card("x", action: ["target": ["kind": "core"], "action": "notify", "arguments": [String: Any]()], state: "expired")
        #expect(DecisionRow.status(acting) == "过期了，没有执行")
        #expect(DecisionRow.status(try card("x", state: "archived")) == "已结束" && !DecisionRow.known.contains("archived"))
        let check = try card("x", options: ["已处理", "稍后处理"], state: "answered", answer: "已处理", via: "mac_signed")
        #expect(DecisionRow.answerLine(check) == "你答：我改好了 · 在 Mac 上确认" && DecisionRow.departedLine(check) == "已答：我改好了")
        #expect(DecisionRow.departedLine(try card("x", state: "expired")) == "过期了，没有答复")
    }

    @Test func thePendingTabKeepsItsPlacesAndNamesTheEmptyStates() throws {
        let a = try card("a"), c = try card("c")
        var b = try card("b"); b.id = "b"
        var answered = b; answered.state = "answered"; answered.answer = "是"
        var late = c; late.id = "late"
        let rows = DecisionRow.pendingRows([a, answered, late], kept: ["d1", "b", "gone"])
        #expect(rows == [.card(a), .departed(answered), .card(late)])
        #expect(DecisionRow.emptyLine(.open, state: .complete, reachable: true, waited: false) == "都定完了")
        #expect(DecisionRow.emptyLine(.settled, state: .complete, reachable: true, waited: false) == "还没有定过的事")
        #expect(DecisionRow.emptyLine(.open, state: .partial, reachable: true, waited: true) == nil)
        #expect(DecisionRow.emptyLine(.open, state: .reading, reachable: true, waited: false) == nil)
        #expect(DecisionRow.emptyLine(.settled, state: .reading, reachable: true, waited: true) == "正在读取…")
        #expect(DecisionRow.emptyLine(.open, state: .reading, reachable: false, waited: true) == nil)
        #expect(DecisionRow.pinnedSubtitle(state: .complete, first: nil, last: "旧", waited: true) == "都定完了")
        #expect(DecisionRow.pinnedSubtitle(state: .complete, first: a, last: nil, waited: false) == "a")
        #expect(DecisionRow.pinnedSubtitle(state: .partial, first: a, last: "旧", waited: true) == "旧")
        #expect(DecisionRow.pinnedSubtitle(state: .reading, first: nil, last: nil, waited: false) == nil)
        #expect(DecisionRow.pinnedSubtitle(state: .partial, first: a, last: nil, waited: true) == "正在读取…")
        // §24.2：补不上、不在读了：有上一次的标题照旧，没有就说没读出来；页签空着也不写「都定完了」。
        #expect(DecisionRow.pinnedSubtitle(state: .unreadable(2), first: a, last: "旧", waited: true) == "旧")
        #expect(DecisionRow.pinnedSubtitle(state: .unreadable(2), first: a, last: nil, waited: false) == "有决定没读出来")
        #expect(DecisionRow.emptyLine(.open, state: .unreadable(2), reachable: true, waited: true) == nil)
        #expect(DecisionRow.emptyLine(.settled, state: .unreadable(2), reachable: true, waited: true) == nil)
    }

    // §24.1、§24.2、§24.5：页里那一行。在读没过 300ms 不写，过了写在读；补不上写几个；只有流断档不出。
    @Test func theDecisionsPageSaysWhatDidNotComeOut() {
        let cases: [(ConversationModel.DecisionsReadState, ConversationModel.SnapshotReread, DecisionRow.ReadLine?)] = [
            (.partial, .slot, nil),
            (.partial, .reading, .rereading),
            (.unreadable(2), .none, .unreadable(2)),
            (.partial, .none, nil),
            (.complete, .reading, nil),
            (.reading, .none, nil),
        ]
        for (state, reread, line) in cases {
            #expect(DecisionRow.readLine(state, reread: reread) == line, "\(state) \(reread)")
        }
    }

    // X4 + §24：启动首读有决定读不出，照 X4 自动补读一次；补读又读到坏行就停下写几个，不再循环；
    // 点「重新读取」读全了，计数和小点马上就有。首读按服务发来的样子解码：坏一行决定，两个数都算上。
    @Test func theCountWaitsForAWholeReadAndAPartialReadIsReadAgain() async throws {
        let slot = TestLatch()
        let (model, transport, _, token) = try setup(gatedBackoff: true, slot: slot)
        defer { try? FileManager.default.removeItem(at: token) }
        model.selectSession(nil, load: false)
        #expect(model.decisionsReadState == .reading && model.pendingDecisionCount == nil)
        await transport.includeDecisions()
        await transport.breakCollections()
        let first = try await model.client.streamSnapshot()
        #expect(first.unreadableRows == 2 && first.unreadableDecisions == 1 && first.unreadableSessions == 1)
        await transport.breakCollections()  // the automatic re-read finds the same rows broken
        await transport.pauseCalibration()  // and is held until the test lets it answer
        model.apply(.snapshot(first))
        try await transport.waitForHeldCalibration(after: 0)
        // While it reads: nothing in the first 300ms, then the reading line; never the bottom line.
        #expect(model.snapshotReread == .slot && model.decisionsReadState == .partial && model.pendingDecisionCount == nil)
        #expect(DecisionRow.readLine(model.decisionsReadState, reread: model.snapshotReread) == nil)
        #expect(model.snapshotFooterCount(decisionsPageShown: false) == nil)
        #expect(model.snapshotFooterCount(decisionsPageShown: true) == nil)
        slot.open()
        try await BoundedWait.until("the re-read to say it is reading", limit: .seconds(5)) {
            while await model.snapshotReread != .reading { try await Task.sleep(for: .milliseconds(2)) }
        }
        #expect(DecisionRow.readLine(model.decisionsReadState, reread: model.snapshotReread) == .rereading)
        #expect(model.snapshotFooterCount(decisionsPageShown: false) == nil)
        await transport.finishCalibration()
        try await BoundedWait.until("the automatic re-read to end") { await model.waitForSnapshotRereads() }
        // Read once and stopped: no calibration loop, no backoff. The page says how many; it alone while drawn.
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(await transport.snapshotCount() == 2)
        #expect(await transport.backoffDelays.isEmpty)
        #expect(model.snapshotReread == .none && model.decisionsReadState == .unreadable(1))
        #expect(model.pendingDecisionCount == nil && model.showsPendingDecisionDot)
        #expect(DecisionRow.readLine(model.decisionsReadState, reread: model.snapshotReread) == .unreadable(1))
        #expect(model.snapshotFooterCount(decisionsPageShown: false) == 2)
        #expect(model.snapshotFooterCount(decisionsPageShown: true) == nil)
        // 「重新读取」 reads it whole: the count and the dot are there as soon as it ends.
        await model.rereadSnapshot()
        try await BoundedWait.until("the re-read to end") { await model.waitForSnapshotRereads() }
        #expect(await transport.snapshotCount() == 3)
        #expect(await transport.backoffDelays.isEmpty)
        #expect(model.decisionsReadState == .complete && model.pendingDecisionCount == 1 && model.showsPendingDecisionDot)
        #expect(model.snapshotFooterCount(decisionsPageShown: true) == nil && model.unreadableSnapshotRows == 0)
        #expect(model.openDecisions.map(\.id) == ["d2"] && model.settledDecisions.map(\.id) == ["d1"])
        // A stream gap hides the count again until the calibration reads past it.
        model.selectSession(nil, load: false)
        await transport.setSnapshotWatermark(5)
        model.apply(.skipped(.init(epoch: "e", seq: 5), sessionID: nil, turnID: nil))
        #expect(model.decisionsReadState == .partial && model.pendingDecisionCount == nil)
        #expect(DecisionRow.readLine(model.decisionsReadState, reread: model.snapshotReread) == nil)
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(model.decisionsReadState == .complete && model.pendingDecisionCount == 1)
    }

    // §24.2：断档补读读到有决定读不出的快照，这个断档算补上了；不再为决定一直重读，留给「重新读取」。
    @Test func aGapReadThatLeavesDecisionsOutIsNotReadAgainForThem() async throws {
        let (model, transport, _, token) = try setup(gatedBackoff: true); defer { try? FileManager.default.removeItem(at: token) }
        model.selectSession(nil, load: false)
        await transport.includeDecisions()
        await transport.breakDecisions()
        model.apply(.skipped(.init(epoch: "e", seq: 2), sessionID: nil, turnID: nil))
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(await transport.snapshotCount() == 1)
        #expect(await transport.backoffDelays.isEmpty)
        #expect(model.decisionsReadState == .unreadable(1) && model.unreadableSnapshotRows == 1)
        #expect(model.snapshotFooterCount(decisionsPageShown: true) == nil)
        #expect(model.snapshotFooterCount(decisionsPageShown: false) == 1)
        await model.rereadSnapshot()
        try await BoundedWait.until("the re-read to end") { await model.waitForSnapshotRereads() }
        #expect(model.decisionsReadState == .complete && model.pendingDecisionCount == 1 && model.showsPendingDecisionDot)
        #expect(await transport.snapshotCount() == 2)
        #expect(await transport.backoffDelays.isEmpty)
    }

    // X4：重连后的快照里有决定读不出，不自动补读，直接写几个；之前读全过也不再当成读全。
    @Test func aLaterSnapshotWithUnreadableDecisionsIsNotReadAgainByItself() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.selectSession(nil, load: false)
        let whole = try decoded(AnpaiAPI.Snapshot.self, ["epoch": "e", "high_watermark": 3,
            "objects": ["bots": [bot()], "sessions": [session()], "tasks": [], "decisions": [decision(), decision("d2")]]])
        model.apply(.snapshot(whole))
        #expect(model.decisionsReadState == .complete && model.pendingDecisionCount == 2 && model.showsPendingDecisionDot)
        await transport.setSnapshotWatermark(4)
        await transport.includeDecisions()
        await transport.breakDecisions()
        let later = try await model.client.streamSnapshot()
        #expect(later.unreadableRows == 1 && later.unreadableDecisions == 1)
        model.apply(.snapshot(later))
        #expect(!model.snapshotRereading && model.decisionsReadState == .unreadable(1))
        #expect(model.pendingDecisionCount == nil && model.showsPendingDecisionDot)
        try await BoundedWait.until("calibrations to finish") { await model.waitForCalibrations() }
        #expect(await transport.snapshotCount() == 1)
    }

    @Test func aReadableOpenDecisionLightsTheDotBeforeTheWholeListArrives() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.selectSession(nil, load: false)
        let whole = try decoded(AnpaiAPI.Snapshot.self, ["epoch": "e", "high_watermark": 3,
            "objects": ["bots": [bot()], "sessions": [session()], "tasks": [], "decisions": [decision(), decision("d2")]]])
        model.apply(.snapshot(whole))
        await transport.includeDecisions()
        await transport.breakDecisions()
        let partial = try await model.client.streamSnapshot()
        model.apply(.snapshot(partial))
        #expect(model.decisionsReadState == .unreadable(1))
        #expect(model.openDecisions.map(\.id).contains("d2"))
        #expect(model.pendingDecisionCount == nil)
        #expect(model.showsPendingDecisionDot)
    }

    @Test func aRefusedOrLapsedAnswerKeepsTheCardPendingWithItsPick() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        // A refusal keeps the card pending with its pick; nothing shows it as settled.
        await transport.refuseAnswer(status: 409, code: "CONFLICT", message: "决定已过期")
        model.choose("否", for: "d1")
        await model.answer(model.decisions[0], option: "否")
        #expect(model.decisions[0].state == "open" && model.choice(for: "d1") == "否" && !model.answerUnconfirmed("d1"))
        #expect(DecisionRow.pendingRows(model.decisions, kept: ["d1", "d2"]) == [.card(model.decisions[0]), .card(model.decisions[1])])
        // A lapsed confirmation: picking another option drops the old intent and its notice.
        await transport.refuseAnswer(status: 403, code: "HUMAN_PROOF_REQUIRED", message: "HUMAN_PROOF_REQUIRED")
        await model.answer(model.decisions[0], option: "否")
        #expect(model.retryAnswerAvailable(for: "d1") && model.answerMessage("d1") != nil && !model.answerUnconfirmed("d1"))
        model.choose("是", for: "d1")
        #expect(!model.retryAnswerAvailable(for: "d1") && model.answerMessage("d1") == nil && model.choice(for: "d1") == "是")
        // Picking an option that is not on the card, or on a card that is gone, does nothing.
        model.choose("也许", for: "d1"); model.choose("是", for: "missing")
        #expect(model.choice(for: "d1") == "是" && model.choice(for: "missing") == nil)
    }

    @Test func anUnconfirmedDeliveryLocksThePickUntilItsResultIsKnown() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.loseAnswer()
        model.choose("是", for: "d1")
        await model.answer(model.decisions[0], option: "是")
        #expect(model.answerUnconfirmed("d1") && model.decisions[0].state == "open" && model.answerMessage("d1") == "没确认答复送到")
        model.choose("否", for: "d1")
        #expect(model.choice(for: "d1") == "是")
        #expect(DecisionRow.pendingRows(model.decisions, kept: ["d1", "d2"]).first == .card(model.decisions[0]))
        await model.retryAnswer("d1")  // the same request again; this time it lands
        #expect(model.decisions[0].state == "answered" && !model.answerUnconfirmed("d1") && model.choice(for: "d1") == nil)
    }

    @Test func anUnconfirmedAnswerSettlesWhenItsCardLeavesThePendingTab() async throws {
        var expired = decision(); expired["state"] = "expired"
        let cases: [([String: Any], String?)] = [(decision(state: "answered"), nil), (expired, "答复没成功：决定已过期")]
        for (event, notice) in cases {
            let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
            await transport.loseAnswer()
            await model.answer(model.decisions[0], option: "是")
            #expect(model.answerUnconfirmed("d1") && model.answerMessage("d1") == "没确认答复送到")
            model.apply(try streamEvent(1, event["state"] as? String == "expired" ? "decision.expired" : "decision.answered", event))
            #expect(!model.answerUnconfirmed("d1") && !model.retryAnswerAvailable(for: "d1") && model.answerMessage("d1") == notice)
        }
    }

    @Test func aSignedAnswerRemovesTheRowWithTheSubmitButton() async throws {
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        let open = model.decisions[0]
        let kept = [open.id]
        let before = try #require(DecisionRow.pendingRows(model.decisions, kept: kept).first)
        #expect(before == .card(open))
        #expect(DecisionRow.showsOptions(open))

        model.choose("是", for: open.id)
        await model.answer(open, option: "是")

        let answered = model.decisions[0]
        #expect(answered.id == open.id && answered.state == "answered")
        #expect(!DecisionRow.showsOptions(answered))
        let rows = DecisionRow.pendingRows(model.decisions, kept: kept)
        #expect(rows.first == .departed(answered))
        #expect(!rows.contains { $0.id == before.id })
    }

    @Test func aConfirmedAnswerLeavesItsLineInPlace() async throws {
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.choose("是", for: "d1")
        await model.answer(model.decisions[0], option: "是")
        #expect(model.decisions[0].state == "answered" && model.choice(for: "d1") == nil)
        let rows = DecisionRow.pendingRows(model.decisions, kept: ["d1", "d2"])
        #expect(rows == [.departed(model.decisions[0]), .card(model.decisions[1])])
        #expect(DecisionRow.departedLine(model.decisions[0]) == "已答：是")
    }

    @Test func aRefusedAnswerShowsTheServicesReasonAndTheEventStillLands() async throws {
        let (model, transport, proof, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.refuseAnswer(status: 409, code: "CONFLICT", message: "\u{1B}[31m决定已过期")
        await model.answer(model.decisions[0], option: "是")
        #expect(model.message == "答复没成功：决定已过期")
        #expect(model.decisions[0].state == "open" && !model.retryAnswerAvailable)  // the event has not arrived yet
        #expect(await proof.calls == ["answer:d1:是"])
        #expect(await transport.requests.filter { $0.url?.path == "/v1/decisions/d1/answer" }.count == 1)
        var expired = decision(); expired["state"] = "expired"
        model.apply(try streamEvent(1, "decision.expired", expired))
        #expect(model.decisions[0].state == "expired" && model.message == "答复没成功：决定已过期")
        // The service's words are the reason; its other refusals keep their fixed text.
        await transport.refuseAnswer(status: 403, code: "HUMAN_PROOF_REQUIRED", message: "HUMAN_PROOF_REQUIRED")
        await model.answer(model.decisions[1], option: "是")
        #expect(model.message == "确认失效了" && model.decisions[1].state == "open")
        await transport.refuseAnswer(status: 503, code: "UNAVAILABLE", message: "UNAVAILABLE")
        await model.answer(model.decisions[1], option: "是")
        #expect(model.message == "没确认答复送到" && model.retryAnswerAvailable)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/decisions/d2/answer" }.count == 2)
    }
    @Test func anAnswerReceiptThatLandsAfterTheExpiryEventKeepsTheRecordExpired() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.pauseAnswerResponse()
        let answering = Task { await model.answer(model.decisions[0], option: "是") }
        try await transport.waitForAnswer()
        model.apply(try streamEvent(1, "decision.answered", decision(state: "answered")))
        var kept = decision(state: "answered"); kept["state"] = "expired"
        model.apply(try streamEvent(2, "decision.expired", kept))
        #expect(model.decisions[0].state == "expired")
        await transport.finishAnswerResponse()
        try await BoundedWait.until("the decision answer to finish") { await answering.value }
        #expect(model.decisions[0] == (try decoded(AnpaiAPI.Decision.self, kept)))
        #expect(model.message == nil && !model.retryAnswerAvailable)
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
        var requestedFocus: String?
        let focus = Binding(get: { requestedFocus }, set: { requestedFocus = $0 })
        await model.startChat(focus: focus)
        #expect(model.retryStartAvailable && model.selectedSessionID == nil)
        #expect(requestedFocus == nil)
        await model.startChat(focus: focus)
        let writes = await transport.requests.filter { $0.url!.path == "/v1/sessions" && $0.httpMethod == "POST" }
        try #require(writes.count == 2)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(model.selectedSessionID == "s2")
        #expect(requestedFocus == "s2")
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
    @Test func lostInterruptThenExpiredLeaseAndFailedQueriesKeepsPendingRequest() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup(clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date)
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await transport.loseInterrupt()
        try await BoundedWait.until("the first interrupt to finish") { await model.interrupt() }
        clock.advance(31); await transport.advanceLease(to: clock.date)
        await transport.failInterruptQueries()
        try await BoundedWait.until("the first interrupt retry to finish") { await model.retryInterrupt() }
        #expect(model.currentTurns.first?.state == "cancel_pending")
        #expect(model.retryInterruptAvailable && !model.canSend)
        #expect(model.message == "还没确认已停止")
        let before = await transport.turnQueryCount()
        try await transport.waitForTurnQuery(after: before)
        let after = await transport.turnQueryCount()
        #expect(after > before) // Status queries continue even while the lease is unavailable.
        await transport.restoreInterruptQueries()
        try await BoundedWait.until("the second interrupt retry to finish") { await model.retryInterrupt() }
        let writes = await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }
        try #require(writes.count == 2)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(model.currentTurns.first?.state == "cancel_pending")
    }
    @Test func conflictAfterLostResponseDoesNotProveFirstAttemptWasUndelivered() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await transport.loseInterrupt()
        await model.interrupt()
        await transport.rejectInterrupts(1)
        await model.retryInterrupt()
        let writes = await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }
        #expect(writes.count == 2)
        #expect(model.currentTurns.first?.state == "cancel_pending")
        #expect(model.retryInterruptAvailable && model.message == "还没确认已停止")
    }
    @Test func lateRefusalFromLostAttemptCannotClearAnAmbiguousRetry() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await transport.loseInterrupt()
        await model.interrupt()
        await transport.holdNextInterruptResponse()
        let retry = Task { await model.retryInterrupt() }
        for _ in 0..<1000 {
            if await transport.requests.filter({ $0.url!.path.hasSuffix("/interrupt") }).count == 2 { break }
            await Task.yield()
        }
        try #require(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 2)
        model.apply(try interruptRejectedEvent(1))
        #expect(model.currentTurns.first?.state == "cancel_pending")
        await transport.releaseInterruptResponse(); await retry.value
        model.apply(try interruptRejectedEvent(2))
        #expect(model.currentTurns.first?.state == "cancel_pending")
        #expect(model.retryInterruptAvailable && model.message == "还没确认已停止")
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 2)
    }
    @Test func silentBackgroundRunUsesSignedStopAndRetriesSameRequest() async throws {
        let clock = LeaseClock()
        let (model, transport, proof, token) = try setup("busy", clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date, holder: "terminal")
        await transport.loseInterrupt()
        await transport.includeBackgroundRun()
        #expect(await model.loadHistory("s1"))
        try #require(model.activeTurn?.id == "t1")
        await model.interrupt()
        #expect(model.retryInterruptAvailable)
        #expect(model.activeTurn?.state == "running")
        await model.retryInterrupt()
        let requests = await transport.requests
        let writes = requests.filter { $0.url!.path == "/v1/runs/t1/interrupt" }
        try #require(writes.count == 2)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(writes[0].httpBody == writes[1].httpBody)
        #expect(writes.allSatisfy { $0.value(forHTTPHeaderField: "X-Anpai-Lease") == nil })
        #expect(!requests.contains { $0.url!.path.contains("/lease/acquire") })
        let body = try #require(writes.last?.httpBody)
        let sent = try JSONSerialization.jsonObject(with: body) as? [String: String]
        #expect(sent == ["turn_id": "t1", "proof": String(repeating: "f", count: 64)])
        #expect(await proof.calls == ["interrupt:t1:t1"])
        #expect(!model.retryInterruptAvailable && model.activeTurn?.state == "cancel_pending")
    }
    @Test func resumedSessionRechecksAndReacquiresFenceAfterInterruptConflict() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup("unknown", clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date)
        await transport.keepRunning()
        await model.resume()
        model.sessions[model.sessions.firstIndex { $0.id == "s2" }!].state = "idle"
        model.draft = "后台任务"; await model.send()
        await transport.rejectInterrupts(1, expireLease: true)
        await model.interrupt()
        let writes = await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }
        #expect(writes.map { $0.url!.path } == ["/v1/sessions/s2/interrupt", "/v1/sessions/s2/interrupt"])
        #expect(writes.map { $0.value(forHTTPHeaderField: "X-Anpai-Fence") } == ["1", "2"])
        #expect(Set(writes.compactMap { $0.value(forHTTPHeaderField: "Idempotency-Key") }).count == 1)
        #expect(writes.allSatisfy { $0.value(forHTTPHeaderField: "X-Anpai-Lease") != nil })
        #expect(await transport.requests.contains { $0.url!.path == "/v1/sessions/s2/lease" && $0.value(forHTTPHeaderField: "X-Anpai-Fence") == "1" })
        #expect(model.currentTurns.first { $0.id == "t1" }?.state == "cancel_pending")
    }
    @Test func interruptConflictNeverBorrowsAnotherWindowsFence() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup(clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date); await transport.keepRunning()
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await transport.rejectInterrupts(1, transferLease: true)
        await model.interrupt()
        let writes = await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }
        #expect(writes.count == 1 && writes.first?.value(forHTTPHeaderField: "X-Anpai-Fence") == "1")
        #expect(model.currentTurns.first?.state == "running")
        #expect(model.message == "停止没成功：另一个窗口在用这个会话，这里只读" && model.isReadOnly)
    }
    @Test func repeatedHTTPConflictStopsAutomaticRetryAndAllowsAnotherClick() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup(clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date); await transport.keepRunning()
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await transport.rejectInterrupts(2)
        await model.interrupt()
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 2)
        #expect(model.currentTurns.first?.state == "running" && model.message == "停止没成功：这一轮的状态变了")
        await model.interrupt()
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 3)
    }
    @Test func refusedDispatchAfterTextRechecksLeaseAndRetriesOnlyOnce() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup(clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date)
        await transport.keepRunning()
        model.turns = [.init(id: "t1", sessionID: "s1", chunks: [0: "后台任务已开始"])]
        await model.interrupt()
        model.apply(try interruptRejectedEvent(1))
        for _ in 0..<1000 {
            if await transport.requests.filter({ $0.url!.path.hasSuffix("/interrupt") }).count >= 2 { break }
            await Task.yield()
        }
        let firstWrites = await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }
        #expect(firstWrites.count == 2)
        if firstWrites.count == 2 {
            #expect(firstWrites[0].value(forHTTPHeaderField: "Idempotency-Key") == firstWrites[1].value(forHTTPHeaderField: "Idempotency-Key"))
            #expect(firstWrites.allSatisfy { $0.value(forHTTPHeaderField: "X-Anpai-Lease") == "lease-1" && $0.value(forHTTPHeaderField: "X-Anpai-Fence") == "1" })
        }
        #expect(await transport.requests.contains { $0.url!.path == "/v1/sessions/s1/lease" && $0.value(forHTTPHeaderField: "X-Anpai-Fence") == "1" })
        model.apply(try interruptRejectedEvent(2))
        try await BoundedWait.until("interrupt retries to finish") { await model.waitForInterruptRetries() }
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 2)
        #expect(model.currentTurns.first?.state == "running")
        #expect(model.message == "停止没成功：这一轮的状态变了")
        await model.interrupt()
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 3)
    }
    @Test func pollRecoversPagedRejectionWhileStreamIsDisconnected() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.keepRunning(); await transport.queueFailureForCatchup()
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await model.interrupt()
        for _ in 0..<1000 {
            if await transport.requests.filter({ $0.url!.path.hasSuffix("/interrupt") }).count == 2 { break }
            await Task.yield()
        }
        let requests = await transport.requests
        let writes = requests.filter { $0.url!.path.hasSuffix("/interrupt") }
        let pages = requests.filter { $0.url!.path == "/v1/stream/events" }
        #expect(writes.count == 2)
        if writes.count == 2 { #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key")) }
        #expect(pages.count >= 2)
        #expect(pages.contains { URLComponents(url: $0.url!, resolvingAgainstBaseURL: false)?.queryItems?.contains(where: { $0.name == "after" && $0.value == "1" }) == true })
        #expect(writes.allSatisfy { $0.value(forHTTPHeaderField: "X-Anpai-Lease") == "lease-1" && $0.value(forHTTPHeaderField: "X-Anpai-Fence") == "1" })
    }
    @Test func pollRunningWithoutRejectionEvidenceDoesNotRetry() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.keepRunning()
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await model.interrupt()
        for _ in 0..<1000 {
            if await transport.requests.contains(where: { $0.url!.path == "/v1/stream/events" }) { break }
            await Task.yield()
        }
        #expect(await transport.requests.contains { $0.url!.path == "/v1/stream/events" })
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 1)
        #expect(model.currentTurns.first?.state == "cancel_pending")
    }
    @Test func catchupGapDoesNotTriggerAnInterruptRetry() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.keepRunning(); await transport.queueFailureForCatchup(gap: true)
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await model.interrupt()
        for _ in 0..<1000 {
            if await transport.requests.contains(where: { $0.url!.path == "/v1/stream/events" }) { break }
            await Task.yield()
        }
        #expect(await transport.requests.contains { $0.url!.path == "/v1/stream/events" })
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 1)
        #expect(model.currentTurns.first?.state == "cancel_pending")
    }
    @Test func dispatchRejectionBeforeHTTPResponseAndReplayedEventRetryOnce() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.keepRunning(); await transport.holdNextInterruptResponse()
        model.turns = [.init(id: "t1", sessionID: "s1")]
        let task = Task { await model.interrupt() }
        for _ in 0..<1000 {
            if await transport.requests.contains(where: { $0.url!.path.hasSuffix("/interrupt") }) { break }
            await Task.yield()
        }
        model.apply(try interruptRejectedEvent(11))
        model.apply(try interruptRejectedEvent(11))
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 1)
        await transport.releaseInterruptResponse(); await task.value
        for _ in 0..<1000 {
            if await transport.requests.filter({ $0.url!.path.hasSuffix("/interrupt") }).count >= 2 { break }
            await Task.yield()
        }
        model.apply(try interruptRejectedEvent(11))
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 2)
    }
    @Test func oldDispatchEventFirstDeliveredAfterNewClickDoesNotRetry() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.keepRunning(); await transport.setSnapshotWatermark(10)
        await transport.holdNextInterruptResponse()
        model.turns = [.init(id: "t1", sessionID: "s1")]
        let task = Task { await model.interrupt() }
        for _ in 0..<1000 {
            if await transport.requests.contains(where: { $0.url!.path.hasSuffix("/interrupt") }) { break }
            await Task.yield()
        }
        model.apply(try interruptRejectedEvent(10))
        await transport.releaseInterruptResponse(); await task.value
        try await BoundedWait.until("interrupt retries to finish") { await model.waitForInterruptRetries() }
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 1)
        #expect(model.currentTurns.first?.state == "cancel_pending")
    }
    @Test func switchingSessionsKeepsInterruptRejectionsWithTheirOwnTurn() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.keepRunning()
        model.sessions.append(try decoded(AnpaiAPI.Session.self, session("s2", state: "busy")))
        model.turns = [.init(id: "t1", sessionID: "s1"), .init(id: "t1", sessionID: "s2")]
        await model.interrupt()
        model.selectSession("s2", load: false); await model.interrupt()
        model.apply(try interruptRejectedEvent(31, session: "s1"))
        for _ in 0..<1000 {
            if await transport.requests.filter({ $0.url!.path == "/v1/sessions/s1/interrupt" }).count == 2 { break }
            await Task.yield()
        }
        model.apply(try interruptRejectedEvent(32, session: "s1"))
        for _ in 0..<1000 {
            model.selectSession("s1", load: false)
            let shown = model.message?.contains("打断失败") == true
            model.selectSession("s2", load: false)
            if shown { break }
            await Task.yield()
        }
        #expect(await transport.requests.filter { $0.url!.path == "/v1/sessions/s1/interrupt" }.count == 2)
        #expect(await transport.requests.filter { $0.url!.path == "/v1/sessions/s2/interrupt" }.count == 1)
        #expect(model.turns.first { $0.sessionID == "s2" }?.state == "cancel_pending" && model.message == nil)
        model.selectSession("s1", load: false)
        #expect(model.turns.first { $0.sessionID == "s1" }?.state == "running")
        #expect(model.message == "停止没成功：这一轮的状态变了")
        await model.interrupt()
        #expect(await transport.requests.filter { $0.url!.path == "/v1/sessions/s1/interrupt" }.count == 3)
        #expect(await transport.requests.filter { $0.url!.path == "/v1/sessions/s2/interrupt" }.count == 1)
    }
    @Test func rejectedInterruptRacingWithNaturalCompletionStaysSucceeded() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.keepRunning(); await transport.holdNextInterruptResponse()
        model.turns = [.init(id: "t1", sessionID: "s1", chunks: [0: "正在后台运行"])]
        let task = Task { await model.interrupt() }
        for _ in 0..<1000 {
            if await transport.requests.contains(where: { $0.url!.path.hasSuffix("/interrupt") }) { break }
            await Task.yield()
        }
        model.apply(try interruptRejectedEvent(21))
        model.applyTurnState(session: "s1", turn: "t1", state: "succeeded")
        await transport.releaseInterruptResponse(); await task.value
        try await BoundedWait.until("interrupt retries to finish") { await model.waitForInterruptRetries() }
        #expect(model.currentTurns.first?.state == "succeeded")
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/interrupt") }.count == 1)
    }
    @Test func renewsAtHalfTTLThenReacquiresExpiredFenceBeforeInterrupt() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup(clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date)
        await transport.loseInterrupt() // Keep connector running until an explicit stop receipt.
        model.draft = "工作"
        await model.send()
        clock.advance(9); await transport.advanceLease(to: clock.date)
        await model.maintainLease()
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/renew") }.isEmpty)
        clock.advance(1); await transport.advanceLease(to: clock.date)
        await model.maintainLease()
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/renew") }.count == 1)
        await model.checkLease("s1") // Must present the owned fence, not erase it.
        #expect(!model.isReadOnly && model.leaseStatus == nil)
        clock.advance(31); await transport.advanceLease(to: clock.date)
        await model.maintainLease()
        #expect(model.leaseStatus == nil && model.leaseNeedsReacquisition)
        await model.interrupt() // Lost response is retried using the same idempotency key.
        await model.retryInterrupt()
        let requests = await transport.requests
        let writes = requests.filter { $0.url!.path.hasSuffix("/interrupt") }
        try #require(writes.count == 2)
        #expect(writes.allSatisfy { $0.value(forHTTPHeaderField: "X-Anpai-Fence") == "2" })
        #expect(requests.filter { $0.url!.path.hasSuffix("/acquire") }.count == 2)
        #expect(model.currentTurns.first?.state == "cancel_pending")
        #expect(!model.canSend)
        model.applyTurnState(session: "s1", turn: "t1", state: "interrupted")
        #expect(model.currentTurns.first?.state == "interrupted")
        model.sessions = [try decoded(AnpaiAPI.Session.self, session())]
        #expect(model.canSend)
    }
    @Test func switchingAwayKeepsRenewingTheOwnedSession() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup(clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date)
        model.draft = "工作"; await model.send()
        model.selectSession(nil)
        clock.advance(10); await transport.advanceLease(to: clock.date)
        await model.maintainLease()
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/renew") }.count == 1)
        model.selectedSessionID = "s1"
        await model.checkLease("s1")
        #expect(model.leaseStatus == nil && !model.isReadOnly)
        let read = await transport.requests.last { $0.url!.path.hasSuffix("/lease") }
        #expect(read?.value(forHTTPHeaderField: "X-Anpai-Fence") == "1")
    }
    @Test func failedRenewalRechecksOwnedFenceBeforeSending() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup(clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date)
        model.draft = "第一轮"; await model.send()
        clock.advance(10); await transport.advanceLease(to: clock.date)
        await transport.failRenewal(); await model.maintainLease()
        #expect(model.leaseStatus == nil)
        model.turns = []; model.draft = "第二轮"
        await model.send()
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/acquire") }.count == 1)
        #expect(model.leaseStatus == nil)
    }
    @Test func terminalHolderRejectsInterruptWithSpecificReason() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup(clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date, holder: "terminal")
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await model.interrupt()
        #expect(model.message?.contains("终端") == true && model.isReadOnly)
        #expect(await transport.requests.allSatisfy { !$0.url!.path.hasSuffix("/interrupt") })
        #expect(model.currentTurns.first?.state == "running")
    }
    @Test func expiredUnreleasedChannelStaysBlockedWithReason() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup(clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date, holder: "window", retainExpired: true)
        clock.advance(31); await transport.advanceLease(to: clock.date)
        await model.checkLease("s1")
        #expect(model.leaseStatus == nil && !model.isReadOnly)
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await model.interrupt()
        #expect(model.message == "停止没成功：这段对话暂时发不了消息")
        #expect(await transport.requests.allSatisfy { !$0.url!.path.hasSuffix("/interrupt") && !$0.url!.path.hasSuffix("/release") })
    }
    @Test func resumeTransfersFenceAndRenewsOnlyTheNewSession() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup("unknown", clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date)
        await model.resume()
        model.sessions[model.sessions.firstIndex { $0.id == "s2" }!].state = "idle"
        await model.checkLease("s2")
        #expect(!model.isReadOnly && model.canSend && model.leaseStatus == nil)
        clock.advance(10); await transport.advanceLease(to: clock.date)
        await model.maintainLease()
        let renews = await transport.requests.filter { $0.url!.path.hasSuffix("/renew") }
        #expect(renews.map { $0.url!.path } == ["/v1/sessions/s2/lease/renew"])
        #expect(renews.first?.httpBody != nil)
        model.draft = "续接后的新一轮"; await model.send()
        let send = await transport.requests.first { $0.url!.path == "/v1/sessions/s2/messages" && $0.httpMethod == "POST" }
        #expect(send?.value(forHTTPHeaderField: "X-Anpai-Lease") == "lease-1")
        #expect(send?.value(forHTTPHeaderField: "X-Anpai-Fence") == "1")
        model.selectedSessionID = "s1"
        await model.checkLease("s1")
        #expect(!model.canSend && model.leaseStatus == nil)
        let read = await transport.requests.last { $0.url!.path.hasSuffix("/lease") }
        #expect(read?.value(forHTTPHeaderField: "X-Anpai-Fence") == "1")
    }
    @Test func resumedHistoryIncludesNativeConversationAndUnknownTurn() async throws {
        let (model, transport, _, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.retainLease()
        await transport.includeTurns()
        await model.resume()
        await model.loadHistory("s2")
        #expect(model.history.map(\.text) == ["中文🙂\n第一轮", "回复🙂"])
        #expect(model.currentTurns.contains { $0.id == "unresolved" && $0.state == "unknown" })
        await transport.appendHistory(); await model.loadHistory("s2")
        #expect(model.history.map(\.id) == ["m1", "m2", "m3"])
        #expect(model.turns.first { $0.id == "unresolved" }?.state == "unknown")
        #expect(await transport.requests.filter { $0.httpMethod == "POST" && $0.url!.path.hasSuffix("/messages") }.isEmpty)
    }
    @Test func anotherWindowRemainsReadOnlyAndRejectedResumeNeverBecomesWritable() async throws {
        let clock = LeaseClock()
        let (model, transport, _, token) = try setup("unknown", clock: clock)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.configureLease(at: clock.date, holder: "window")
        await model.checkLease("s1")
        #expect(model.isReadOnly && model.leaseStatus == "另一个窗口在用这个会话，这里只读")
        await model.resume()
        #expect(model.selectedSessionID == "s1" && !model.canSend)
        #expect(await transport.requests.filter { $0.url!.path.hasSuffix("/resume") }.isEmpty)
        let (denied, service, _, otherToken) = try setup("unknown", clock: clock)
        defer { try? FileManager.default.removeItem(at: otherToken) }
        await service.configureLease(at: clock.date)
        await service.denyResume(); await denied.resume()
        #expect(denied.selectedSessionID == "s1" && !denied.canSend && !denied.retryResumeAvailable)
        #expect(denied.sessions.count == 1)
    }
    // Review 3, finding 1: approved candidate diff and service display use identical bytes.
    @Test func candidateDecisionContextMatchesServiceBytes() async throws {
        // Request the reissued Decision from an isolated local service.
        let (serviceBytes, exitStatus) = try await Task.detached { () throws -> (Data, Int32) in
            let repo = URL(fileURLWithPath: #filePath)
                .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            let localPython = repo.appendingPathComponent(".venv-dev/bin/python").path
            let python = ProcessInfo.processInfo.environment["ANPAI_CONTRACT_PYTHON"] ?? localPython
            let process = Process()
            process.executableURL = URL(fileURLWithPath: python)
            process.currentDirectoryURL = repo
            process.arguments = ["-c", """
import hashlib
import json
import sys
sys.path.insert(0, 'tests/core/lines_knowledge')
from test_candidate_approval import CandidateApprovalTests, review_proposals
case = CandidateApprovalTests(methodName='runTest')
case.setUp()
try:
    digest = hashlib.sha256(b'synthetic swift fixture').hexdigest()
    candidate, original = case.bundled('swift-service', 'Checksum: ' + digest + ' 中文\\n')
    assert case.answer(original)[0] == 201
    case.settled()
    reissued = review_proposals.get(case.store, candidate['id'])
    shown = case.shown(reissued['decision_id'])
    assert shown['context'].split('\\n\\n', 1)[1] == reissued['diff']
    print(json.dumps(shown, ensure_ascii=False), end='')
finally:
    case.doCleanups()
"""]
            var environment = ProcessInfo.processInfo.environment
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            process.environment = environment
            let output = Pipe()
            process.standardOutput = output
            try process.run()
            let data = output.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            return (data, process.terminationStatus)
        }.value
        #expect(exitStatus == 0)
        let decision = try JSONDecoder().decode(AnpaiAPI.Decision.self, from: serviceBytes)
        let context = decision.context
        #expect(context.contains("[REDACTED]"))
        let rendered = String(DecisionRow.context(decision).characters)
        #expect(Data(rendered.utf8) == Data(context.utf8))
        var withOrdinaryHeader = decision
        let diff = try #require(context.components(separatedBy: "\n\n").last)
        withOrdinaryHeader.context = "说明 [已打码]\n\n" + diff
        let cleanedHeader = String(DecisionRow.context(withOrdinaryHeader).characters)
        #expect(cleanedHeader == "说明 ［已打码］\n\n" + diff)
    }
    // Review 4, finding 2: a normal Decision from the formal API still cleans forged markers.
    @Test func review4OrdinaryDecisionCleansRedactionMarker() async throws {
        let (serviceBytes, status) = try await Task.detached { () throws -> (Data, Int32) in
            let repo = URL(fileURLWithPath: #filePath)
                .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
            let process = Process()
            let python = ProcessInfo.processInfo.environment["ANPAI_CONTRACT_PYTHON"] ?? repo.appendingPathComponent(".venv-dev/bin/python").path
            process.executableURL = URL(fileURLWithPath: python)
            process.currentDirectoryURL = repo
            process.arguments = ["-c", """
import json
import sys
sys.path.insert(0, 'tests/core/lines_knowledge')
from test_candidate_approval import CandidateApprovalTests
case = CandidateApprovalTests(methodName='runTest')
case.setUp()
try:
    status, decision = case.call('/v1/decisions', {'context': '普通正文 [已打码]', 'options': ['继续'], 'recommend': '继续'}, 'ordinary-review4')
    assert status == 201
    _, proposal = case.bundled('swift-forged-marker')
    genuine = case.store.get_decision(proposal['decision_id'])
    action = {**genuine['action'], 'arguments': {**genuine['action']['arguments'], '_anpai_bound_candidate_diff': True}}
    fake_status, fake = case.call('/v1/decisions', {'context': '伪造 [已打码]\\n\\n+ [REDACTED]', 'options': ['批准', '拒绝'], 'recommend': '拒绝', 'action': action, 'action_approve_option': '批准'}, 'swift-fake')
    assert fake_status == 201
    assert '_anpai_bound_candidate_diff' not in fake['action']['arguments']
    print(json.dumps([case.shown(decision['id']), case.shown(fake['id'])], ensure_ascii=False), end='')
finally:
    case.doCleanups()
"""]
            var environment = ProcessInfo.processInfo.environment
            environment["PYTHONDONTWRITEBYTECODE"] = "1"
            process.environment = environment
            let output = Pipe()
            process.standardOutput = output
            try process.run()
            let data = output.fileHandleForReading.readDataToEndOfFile()
            process.waitUntilExit()
            return (data, process.terminationStatus)
        }.value
        #expect(status == 0)
        let decisions = try JSONDecoder().decode([AnpaiAPI.Decision].self, from: serviceBytes)
        let decision = try #require(decisions.first)
        #expect(decision.context.contains("[已打码]"))
        let rendered = String(DecisionRow.context(decision).characters)
        #expect(rendered == "普通正文 ［已打码］")
        let fake = try #require(decisions.last)
        #expect(String(DecisionRow.context(fake).characters) == "伪造 ［已打码］\n\n+ ［redacted］")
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

    @Test func toolDetailsCleanKnownTextAndIgnoreUnknownAndNonTextFields() throws {
        func event(_ kind: String, _ payload: [String: Any]) throws -> AnpaiAPI.TurnEvent {
            try decoded(AnpaiAPI.TurnEvent.self, ["session_id": "s1", "turn_id": "t1", "kind": kind,
                                                 "late": false, "payload": payload])
        }
        let unsafe = "\u{1B}[31m[已\u{200B}打码]\u{1B}[0m [附件](file:///outside/probe) https://user@example.test/result "
        let call = try event("tool_call", ["name": "WebFetch", "input": ["url": "https://user@example.test/result"]])
        let emptyUser = try event("tool_call", ["name": "WebFetch", "input": ["url": "https://:sample@example.test/result"]])
        let text = try event("tool_result", [
            "type": "tool_result", "path": "/outside/raw", "truncated": true,
            "content": [
                ["type": "image", "data": "不显示图块"],
                ["type": "text", "text": unsafe + String(repeating: "字", count: 700) + "不显示尾部"],
            ],
        ])
        let steps = ConversationModel.rebuildTools([1: call, 2: text])
        let step = try #require(steps.first)
        #expect(step.title == "打开网页")
        #expect(ConversationModel.rebuildTools([1: emptyUser]).first?.title == "打开网页")
        #expect(step.result.hasPrefix("［已打码］ [附件](file:///outside/probe) https://user@example.test/result "))
        #expect(step.result.count == 601 && step.result.hasSuffix("…"))
        #expect(!step.result.contains("\u{1B}") && !step.result.contains("\u{200B}"))
        #expect(!step.result.contains("不显示") && !step.result.contains("/outside/raw"))

        let unknown = try event("tool_result", ["type": "other", "content": "不显示未知形状", "file": "/outside/raw"])
        #expect(ConversationModel.rebuildTools([1: call, 2: unknown]).first?.result == "")
        let structured = try event("tool_result", ["content": ["text": "不回显任意对象"]])
        #expect(ConversationModel.rebuildTools([1: call, 2: structured]).first?.result == "")
    }

    @Test func unrelatedWorkEvidenceCannotCreateConversationRows() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        model.history = [.init(id: "message", text: "本轮结论", outgoing: false)]
        let originalRows = model.conversationRows
        let task: [String: Any] = [
            "id": "task-fixture", "title": "一件活", "owner_bot": "bot", "change": true, "line_id": NSNull(),
            "graph_ref": NSNull(), "state": "active", "evidence": [], "external_ref": NSNull(),
            "created_by": "owner", "revision": 1,
        ]
        model.apply(try streamEvent(1, "task.updated", task))
        #expect(model.work.tasks.map(\.id) == ["task-fixture"])
        #expect(model.conversationRows == originalRows)

        let run: [String: Any] = [
            "id": "some-run", "task_id": "task-fixture", "executor": "bot", "model": "fake", "effort": "low",
            "status": "done", "tokens_in": NSNull(), "tokens_out": NSNull(), "out_dir": "fixture",
            "verdict": "accepted", "session_id": "s1", "bot_version": 1, "task_revision": 1,
        ]
        model.work.selectedID = "task-fixture"
        model.apply(try streamEvent(2, "run.finished", run))
        #expect(model.work.runs.map(\.id) == ["some-run"])
        #expect(model.conversationRows == originalRows)

        model.work.handoffs["unrelated-run"] = [try decoded(AnpaiAPI.Ref.self, ref("a"))]
        #expect(model.conversationRows == originalRows)
        #expect(model.selectedSessionID == "s1")
    }

    // C12：一行说清这次调用做了什么（照顾问稿 §5 的对照表）。
    @Test func aToolLineSaysWhatTheCallDid() throws {
        func title(_ payload: [String: Any]) throws -> String {
            var tools: [ToolActivity] = []
            let event = try decoded(AnpaiAPI.TurnEvent.self, ["session_id": "s1", "turn_id": "t1", "kind": "tool_call",
                                                               "late": false, "payload": payload])
            ToolActivity.record(event, in: &tools)
            return try #require(tools.first).title
        }
        let cases: [([String: Any], String)] = [
            // 第 1 步：有命令；命令取第一行。
            (["name": "Bash", "input": ["command": "git status\n第二条"]], "运行 git status"),
            (["type": "command_execution", "command": ["bash", "-lc", "ls -l"]], "运行 bash -lc ls -l"),
            // 5.2 主管的五个工具：标题里不放编号。
            (["name": "mcp__anpai__status"], "查进展"),
            (["name": "mcp__anpai__ask", "input": ["input": ["context": "正文"]]], "提一件事要你定"),
            (["name": "mcp__anpai__task", "input": ["input": ["title": "核对账目", "owner_bot": "b1"]]], "记一件活：核对账目"),
            (["name": "mcp__anpai__task", "input": ["input": [:]]], "记一件活"),
            (["name": "mcp__anpai__dispatch", "input": ["task_id": "t-1"]], "派活"),
            (["name": "mcp__anpai__run", "input": ["task_id": "t-1"]], "派活"),
            // 5.3 常见的原生工具：文件名只取最后一段；取不到参数用右列。
            (["name": "Read", "input": ["file_path": "/a/b/账目.md"]], "读 账目.md"),
            (["name": "read_file", "input": ["path": "x/y.txt"]], "读 y.txt"),
            (["name": "Read", "input": [:]], "读文件"),
            (["name": "Write", "input": ["file_path": "a/b.md"]], "写 b.md"),
            (["name": "write_file", "input": ["path": "a/b.md"]], "写 b.md"),
            (["name": "Edit", "input": ["file_path": "a/b.md"]], "改 b.md"),
            (["name": "MultiEdit", "input": ["file_path": "a/b.md"]], "改 b.md"),
            (["name": "NotebookEdit", "input": ["notebook_path": "a/b.ipynb"]], "改 b.ipynb"),
            (["name": "edit_file", "input": ["path": "a/b.md"]], "改 b.md"),
            (["name": "Glob", "input": ["pattern": "**/*.md"]], "找文件 **/*.md"),
            (["name": "Glob", "input": [:]], "找文件"),
            (["name": "Grep", "input": ["pattern": "TODO"]], "搜 TODO"),
            (["name": "Grep", "input": [:]], "搜索"),
            (["name": "WebFetch", "input": ["url": "https://example.test/a/b"]], "打开网页 example.test"),
            (["name": "WebFetch", "input": [:]], "打开网页"),
            (["name": "WebSearch", "input": ["query": "天气"]], "上网搜 天气"),
            (["name": "WebSearch", "input": [:]], "上网搜索"),
            (["name": "Task", "input": ["description": "查一下账"]], "交给帮手：查一下账"),
            (["name": "Agent", "input": [:]], "交给帮手"),
            (["name": "TodoWrite", "input": ["todos": []]], "更新待办清单"),
            (["name": "Bash", "input": [:]], "运行命令"),
            // 第 4 步：外接工具。
            (["name": "mcp__github__list_issues"], "用 github 的 list_issues"),
            // 5.4 Codex 的六种项。
            (["type": "file_change"], "改文件"),
            (["type": "mcp_tool_call"], "用外接工具"),
            (["type": "web_search"], "上网搜索"),
            (["type": "collab_tool_call"], "交给帮手"),
            (["type": "todo_list"], "更新待办清单"),
            // 5.5 kind：有 locations 才带文件名；other 不算。名字在 5.3 里时先按名字取。
            (["kind": "read", "locations": [["path": "/a/b.md"]]], "读 b.md"),
            (["toolName": "read_file", "kind": "read", "rawInput": ["path": "x/y.md"], "locations": [["path": "/a/b.md"]]], "读 y.md"),
            (["kind": "edit", "locations": [["path": "/a/b.md"]]], "改 b.md"),
            (["kind": "delete", "locations": [["path": "/a/b.md"]]], "删 b.md"),
            (["kind": "read", "locations": []], "读文件"),
            (["kind": "move"], "移动文件"),
            (["kind": "search"], "搜索"),
            (["kind": "execute"], "运行命令"),
            (["kind": "think"], "在想"),
            (["kind": "fetch"], "打开网页"),
            (["kind": "switch_mode"], "换了工作方式"),
            (["kind": "other", "title": "CLI 自己写的标题"], "CLI 自己写的标题"),
            // 第 7、8 步：CLI 自己给的标题；都对不上时的兜底。
            (["title": "读三个文件"], "读三个文件"),
            (["name": "weird_tool"], "用工具 weird_tool"),
            ([:], "用了一个工具"),
            // 5.6 细则：参数那一段最多 40 个字，标题不出现完整路径。
            (["name": "Grep", "input": ["pattern": String(repeating: "字", count: 60)]], "搜 " + String(repeating: "字", count: 40)),
            (["name": "Read", "input": ["file_path": "/a/" + String(repeating: "b", count: 200)]], "读 " + String(repeating: "b", count: 40))
        ]
        for (payload, expected) in cases {
            let actual = try title(payload)
            #expect(actual == expected, "实际：\(actual)")
        }
        // 配不上调用的结果行仍是「工具结果」，结果仍写「完成」。
        var tools: [ToolActivity] = []
        let call = try decoded(AnpaiAPI.TurnEvent.self, ["session_id": "s1", "turn_id": "t1", "kind": "tool_call", "late": false,
                                                         "payload": ["id": "tool-1", "name": "Read", "input": ["file_path": "a/b.md"]]])
        let result = try decoded(AnpaiAPI.TurnEvent.self, ["session_id": "s1", "turn_id": "t1", "kind": "tool_result", "late": true,
                                                           "payload": ["tool_use_id": "tool-9", "content": "完成", "is_error": false]])
        ToolActivity.record(call, in: &tools); ToolActivity.record(result, in: &tools)
        #expect(tools.count == 2 && tools[1].title == "工具结果" && tools[1].outcome == "完成")
        #expect(tools[0].title == "读 b.md")
    }

    // C5、动效 B3：只在本来就在底部、或自己刚发消息时跟到底；不在底部出「↓ 新消息」。
    @Test func theTimelineFollowsOnlyAtTheBottomOrAfterOwnMessage() {
        var follow = TimelineFollow()
        #expect(follow.isAtBottom && !follow.hasNewBelow)
        var followed = follow.contentArrived(ownMessage: false)
        #expect(followed && !follow.hasNewBelow)
        follow.moved(distance: 400)
        #expect(!follow.isAtBottom)
        followed = follow.contentArrived(ownMessage: false)
        #expect(!followed && follow.hasNewBelow)
        followed = follow.contentArrived(ownMessage: true)
        #expect(followed && !follow.hasNewBelow)
        follow.moved(distance: 400)
        followed = follow.contentArrived(ownMessage: false)
        #expect(!followed && follow.hasNewBelow)
        follow.moved(distance: TimelineFollow.slack)
        #expect(follow.isAtBottom && !follow.hasNewBelow)
        follow.moved(distance: 400)
        follow.landed()
        #expect(follow.isAtBottom && !follow.hasNewBelow)
    }

    @Test func timelineOffersTheRightLatestActionWhileReadingEarlierMessages() {
        var follow = TimelineFollow()
        #expect(follow.latestAction == nil)

        follow.moved(distance: 400)
        #expect(!follow.hasNewBelow && follow.latestAction == .scrollToBottom)

        follow.contentArrived(ownMessage: false)
        #expect(follow.latestAction == .newMessages)

        follow.moved(distance: TimelineFollow.slack)
        #expect(follow.latestAction == nil)

        follow.moved(distance: TimelineFollow.slack + 1)
        #expect(follow.latestAction == .scrollToBottom)

        follow.moved(distance: 0)
        #expect(follow.isAtBottom && follow.latestAction == nil)
    }

    // C6、动效 D2：换对象先留空槽，300ms 内不写字，超过才写「正在读取…」；读完就收起。
    @Test func aNewConversationKeepsAnEmptySlotUntilItSaysItIsReading() async throws {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-only".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        defer { try? FileManager.default.removeItem(at: token) }
        let transport = ConversationTransport()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        // 读取槽的 300ms 由测试放行：放行之前不写字，放行之后才写「正在读取…」。
        let slot = TestLatch()
        let model = ConversationModel(client: client, proof: ProofStub(), slotDelay: { _ in try await slot.wait(limit: .seconds(5)) })
        model.bots = [try decoded(AnpaiAPI.Bot.self, bot())]
        model.sessions = [try decoded(AnpaiAPI.Session.self, session())]
        model.selectedBotID = "bot"; model.connection = .connected
        await transport.pauseHistory()
        model.selectedSessionID = nil
        model.selectSession("s1")
        try await transport.waitForHeldHistory()
        #expect(model.timelineReading == .slot && model.history.isEmpty)
        slot.open()
        try await BoundedWait.until("the slot to say it is reading", limit: .seconds(5)) {
            while await model.timelineReading != .reading { try await Task.sleep(for: .milliseconds(2)) }
        }
        await transport.finishHistory()
        try await BoundedWait.until("the read to settle", limit: .seconds(5)) {
            while await model.timelineReading != .none { try await Task.sleep(for: .milliseconds(2)) }
        }
        #expect(model.history.map(\.id) == ["m1", "m2"])
        // 同一个对象刷新不清空：再读一次，历史一直在。
        await model.loadHistory("s1")
        #expect(model.history.map(\.id) == ["m1", "m2"] && model.timelineReading == .none)
    }

    // C11：消息没读全时先自己补读一次；补上了这一行就没有了。
    @Test func unreadableMessagesAreReadAgainOnceAndThenDisappear() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.breakNextHistoryPage()
        await model.loadHistory("s1")
        #expect(model.history.map(\.id) == ["m2"] && model.unreadableMessages == 1)
        try await BoundedWait.until("the automatic re-read to clear the row", limit: .seconds(5)) {
            while await model.unreadableMessages != 0 { try await Task.sleep(for: .milliseconds(2)) }
        }
        #expect(model.history.map(\.id) == ["m1", "m2"])
        let reads = await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/messages" && $0.httpMethod == "GET" }
        // 首次两页，补读一次两页：只补一次，不循环。
        #expect(reads.count == 4)
    }

    // C11：补读一次仍补不上时留给「重新读取」，自动补读不再循环。
    @Test func unreadableMessagesThatStayUnreadableLeaveTheEntry() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.breakMessageMetadata()
        await model.loadHistory("s1")
        try await BoundedWait.until("the automatic re-read to settle", limit: .seconds(5)) {
            while await transport.requests.filter({ $0.url?.path == "/v1/sessions/s1/messages" }).count < 4 {
                try await Task.sleep(for: .milliseconds(2))
            }
        }
        try await BoundedWait.until("the automatic re-read to end", limit: .seconds(5)) { await model.waitForHistoryRereads() }
        #expect(model.unreadableMessages == 1)
        let before = await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/messages" }.count
        #expect(before == 4)
        await model.rereadUnreadableMessages()
        #expect(await transport.requests.filter { $0.url?.path == "/v1/sessions/s1/messages" }.count == 6)
        #expect(model.unreadableMessages == 1)
    }

    // X4：首读有行没读出来时自己补读一次；补上了底部这一行就没有了。
    @Test func aFirstSnapshotWithUnreadableRowsIsReadAgainOnce() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.setSnapshotWatermark(6)
        var damaged = try decoded(AnpaiAPI.Snapshot.self, ["epoch": "e", "high_watermark": 6,
            "objects": ["bots": [bot()], "sessions": [session()], "tasks": [], "decisions": [decision(), decision("d2")]]])
        damaged.unreadableRows = 2
        model.apply(.snapshot(damaged))
        #expect(model.unreadableSnapshotRows == 2)
        try await BoundedWait.until("the snapshot re-read to clear the row", limit: .seconds(5)) {
            while await model.unreadableSnapshotRows != 0 { try await Task.sleep(for: .milliseconds(2)) }
        }
        #expect(await transport.requests.filter { $0.url?.path == "/v1/snapshot" }.count == 1)
    }

    // X4：补读一次仍补不上才写这一行，并给「重新读取」；自动补读只做一次。
    @Test func aSnapshotThatStaysDamagedLeavesTheEntry() async throws {
        let (model, transport, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        await transport.setSnapshotWatermark(6)
        await transport.breakCollections()
        var damaged = try decoded(AnpaiAPI.Snapshot.self, ["epoch": "e", "high_watermark": 6,
            "objects": ["bots": [bot()], "sessions": [session()], "tasks": [], "decisions": [decision(), decision("d2")]]])
        damaged.unreadableRows = 2
        model.apply(.snapshot(damaged))
        try await BoundedWait.until("the automatic snapshot re-read to end", limit: .seconds(5)) { await model.waitForSnapshotRereads() }
        #expect(model.unreadableSnapshotRows == 2)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/snapshot" }.count == 1)
        await model.rereadSnapshot()
        try await BoundedWait.until("the entry's re-read to end", limit: .seconds(5)) { await model.waitForSnapshotRereads() }
        #expect(model.unreadableSnapshotRows == 0)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/snapshot" }.count == 2)
    }

#if DEBUG
    @Test func switchingConversationsUsesNoAnimationWhileRowChangesWithinOneDo() throws {
        let motion = MotionSwitch.shared
        let reduced = motion.override
        motion.override = false
        defer { motion.override = reduced }
        let standard = try #require(Motion.animation(.standard))
        let (model, _, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.sessions.append(try decoded(AnpaiAPI.Session.self, session("s2")))
        model.history = [.init(id: "a-row", text: "A 的时间线标记", outgoing: false)]
        let log = ConversationTimelineTransactions()
        ConversationMotion.testWrapper = { content in
            AnyView(content.transaction { transaction in
                log.events.append((model.timeline.map(\.viewID), transaction.animation))
            })
        }
        defer { ConversationMotion.testWrapper = nil }
        let host = NSHostingView(rootView: ConversationView(model: model))
        host.frame = NSRect(x: 0, y: 0, width: 800, height: 600)
        func settle() {
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
            host.layoutSubtreeIfNeeded()
        }

        settle()
        #expect(log.events.contains { $0.rows == ["msg-a-row"] })

        log.events = []
        model.selectSession("s2", load: false)
        model.history = [.init(id: "b-row", text: "B 的时间线标记", outgoing: false)]
        settle()
        #expect(log.events.contains { $0.rows == ["msg-b-row"] })
        let switched = log.events.map { "\($0.rows): \(String(describing: $0.animation))" }
        #expect(log.events.allSatisfy { $0.animation == nil }, "换会话的更新不能带动画：\(switched)")

        log.events = []
        model.history.append(.init(id: "b-second", text: "B 的新行", outgoing: false))
        settle()
        #expect(log.events.contains {
            $0.rows == ["msg-b-row", "msg-b-second"] && $0.animation != nil && $0.animation == standard
        }, "同一会话增行仍用非 nil 的标准档")
    }
#endif
}


extension ConversationTests {
    @Test func chatOfflineStartNeverWrites() async throws {
        let (model, transport, _, file) = try setup("ended")
        defer { try? FileManager.default.removeItem(at: file) }
        model.connection = .unavailable
        await model.startSession()
        #expect(await transport.requests.isEmpty)
        #expect(model.selectedSessionID == "s1")
    }

    @Test func chatManualHistorySelectionSurvivesLeavingAndReturning() throws {
        let (model, _, _, file) = try setup()
        defer { try? FileManager.default.removeItem(at: file) }
        var newer = session("newer")
        newer["started_at"] = "2026-11-12T00:00:00Z"
        model.sessions.append(try decoded(AnpaiAPI.Session.self, newer))
        model.selectSession("newer", load: false)
        model.selectSession("s1")
        model.selectBot(nil)
        model.selectBot("bot")
        #expect(model.selectedSessionID == "s1")
        model.sessions.removeAll { $0.id == "s1" }
        model.selectBot("bot")
        #expect(model.selectedSessionID == "newer")
    }
}

extension ConversationTests {
    @Test func chatRosterSearchKeepsOnlySupervisorsAndExcludesStaff() throws {
        var lead = try decoded(AnpaiAPI.Bot.self, bot())
        lead.name = "主管甲"
        var lead2 = lead
        lead2.id = "lead-2"
        lead2.name = "主管乙"
        lead2.type = "supervisor"
        var staff = lead
        staff.type = "worker"
        staff.id = "a"
        staff.name = "开发甲"
        staff.brief = "搜索职责"
        var reviewer = staff
        reviewer.id = "b"
        reviewer.name = "开发乙"
        reviewer.type = "reviewer"
        let bots = [staff, lead, reviewer, lead2]
        #expect(!ConversationList.showsBotSearch(count: 6))
        #expect(ConversationList.showsBotSearch(count: 7))
        // Staff and reviewers never appear in the conversation roster or its search results.
        #expect(ChatRoster(bots, query: "").ids == ["bot", "lead-2"])
        var search = RosterSearch()
        search.open = true
        search.query = "主管"
        let ids = ChatRoster(bots, query: search.query).ids
        #expect(ids == ["bot", "lead-2"])
        #expect(search.current(ids) == "bot")
        search.move(1, in: ids)
        #expect(search.current(ids) == "lead-2")
        search.move(-1, in: ids)
        #expect(search.current(ids) == "bot")
        search.query = "乙"
        #expect(search.current(ChatRoster(bots, query: search.query).ids) == "lead-2")
        // Searching a staff member's name yields no match in the conversation roster.
        search.query = "开发甲"
        let staffMiss = ChatRoster(bots, query: search.query)
        #expect(staffMiss.noMatch == "没找到「开发甲」" && search.current(staffMiss.ids) == nil)
        search.query = "职责"
        let none = ChatRoster(bots, query: search.query)
        #expect(none.noMatch == "没找到「职责」" && search.current(none.ids) == nil)
        search.cancel()
        #expect(!search.open && search.query.isEmpty && search.current(ids) == nil)
        #expect(ChatRoster.eventSummary(nil) == nil)
        var row: [String: Any] = ["id": "e", "sender_id": "a", "source": "fixture", "raw_ref": ref("a"),
                                  "dedupe_key": "one", "received_at": "2026-01-01T00:00:00Z",
                                  "trust": "external", "route": "escalate", "triage": NSNull()]
        let missing = try decoded(AnpaiAPI.Event.self, row)
        #expect(ChatRoster.eventSummary(missing) == nil)
        row["triage"] = ["summary": " \n\t ", "category": "test", "urgency": "normal"]
        let blankSummary = try decoded(AnpaiAPI.Event.self, row)
        #expect(ChatRoster.eventSummary(blankSummary) == nil)
        row["triage"] = ["summary": "收到试用需求", "category": "test", "urgency": "normal"]
        let received = try decoded(AnpaiAPI.Event.self, row)
        #expect(ChatRoster.eventSummary(received) == "收到试用需求")
    }

    @Test func rosterSearchDispatchesReturnAndEscapeThroughItsFieldEditor() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        let lead = try #require(model.selectedBot)
        model.bots += (1...6).map { index in
            var bot = lead
            bot.id = "lead-\(index)"
            bot.name = index < 3 ? "平台\(index)" : "业务\(index)"
            bot.type = "supervisor"
            return bot
        }
        let preferences = ShellPreferences(defaults: nil)
        let state = ShellState(preferences: preferences)
        let host = chatHost(ConversationList(store: ProjectStore(snapshot: .fixture), preferences: preferences,
                                             state: state, model: model, decisionsShown: .constant(false),
                                             eventsShown: .constant(false), railWidth: 56))
        let editor = NSTextView()
        func field() -> NSTextField? {
            func search(_ view: NSView) -> NSTextField? {
                if let field = view as? NSTextField, field.accessibilityIdentifier() == "bot-search" { return field }
                return view.subviews.lazy.compactMap(search).first
            }
            return search(host)
        }
        func openSearch(_ query: String) throws -> NSTextField {
            let open = try #require(chatElements(host)["bot-search-open"])
            try #require(open.accessibilityPerformPress?() == true)
            _ = chatElements(host)
            let control = try #require(field())
            control.stringValue = query
            control.delegate?.controlTextDidChange?(Notification(name: NSControl.textDidChangeNotification, object: control))
            _ = chatElements(host)
            return control
        }
        func command(_ action: Selector, on field: NSTextField) -> Bool {
            field.delegate?.control?(field, textView: editor, doCommandBy: action) == true
        }

        var control = try openSearch("平台")
        #expect(command(#selector(NSResponder.moveDown(_:)), on: control))
        #expect(command(#selector(NSResponder.insertNewline(_:)), on: control))
        #expect(model.selectedBotID == "lead-2" && state.route.leadID == "lead-2")

        control = try openSearch("平台")
        #expect(chatElements(host)["lead-lead-3"] == nil)
        #expect(command(#selector(NSResponder.cancelOperation(_:)), on: control))
        #expect(chatElements(host)["lead-lead-3"] != nil && field() == nil)
        #expect(model.selectedBotID == "lead-2" && state.route.leadID == "lead-2")

        control = try openSearch("没有这个名字")
        #expect(command(#selector(NSResponder.insertNewline(_:)), on: control))
        #expect(model.selectedBotID == "lead-2")
    }

    @Test func conversationSidebarRendersOnlySupervisorsAndWorkerHeaderReturnsToSupervisor() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        var lead = try #require(model.selectedBot)
        lead.name = "平台工程师 Felix"
        var worker = lead
        worker.id = "orion"
        worker.name = "Orion"
        worker.type = "worker"
        var reviewer = lead
        reviewer.id = "atlas"
        reviewer.name = "Atlas"
        reviewer.type = "reviewer"
        model.bots = [lead, worker, reviewer]
        model.sessions.append(try decoded(AnpaiAPI.Session.self, [
            "id": "s-orion", "bot_id": "orion", "bot_version": 1, "cli": "codex", "cli_session_id": "native",
            "state": "busy", "origin": "dispatch", "workdir": "fixture", "started_at": "2026-12-24T09:00:00Z",
        ]))
        let preferences = ShellPreferences(defaults: nil)
        let state = ShellState(preferences: preferences)
        let listHost = chatHost(ConversationList(store: ProjectStore(snapshot: .fixture), preferences: preferences,
                                                 state: state, model: model, decisionsShown: .constant(false),
                                                 eventsShown: .constant(false), railWidth: 56))
        let listIDs = Set(chatElements(listHost).keys)
        #expect(listIDs.contains("lead-bot"))
        #expect(!listIDs.contains("lead-orion") && !listIDs.contains("lead-atlas"))
        #expect(!listIDs.contains("bot-search-open"))

        // Clicking a running worker jumps to its session and exposes a one-click return button to Felix.
        model.openWorker(botID: "orion", sessionID: "s-orion")
        #expect(model.selectedBotID == "orion" && model.selectedSessionID == "s-orion")
        #expect(model.returnSupervisor?.id == "bot")

        let mainHost = chatHost(MainColumn(store: ProjectStore(snapshot: .fixture), state: state, showsContext: false,
                                           accent: .clear, ink: .clear, conversation: model, decisionsShown: false,
                                           toggleContext: {}))
        let back = try #require(chatElements(mainHost)["worker-return-to-supervisor"])
        #expect(back.accessibilityPerformPress?() == true)
        #expect(model.selectedBotID == "bot" && state.route.leadID == "bot")
        #expect(model.returnSupervisor == nil)
    }

    @Test func staffRailNavigationAndUnifiedConfigDirectoryWorkIndependently() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        var lead = try #require(model.selectedBot)
        lead.name = "主管"
        var orion = lead
        orion.id = "orion"
        orion.name = "Orion"
        orion.type = "worker"
        orion.executors = [AnpaiAPI.Executor(cli: "codex", model: "gpt-6.3-astra", effort: "high")]
        var atlas = orion
        atlas.id = "atlas"
        atlas.name = "Atlas"
        atlas.type = "reviewer"
        atlas.executors = [AnpaiAPI.Executor(cli: "codex", model: "gpt-6.2-sol", effort: "low")]
        model.bots = [lead, orion, atlas]

        let preferences = ShellPreferences(defaults: nil)
        let state = ShellState(preferences: preferences)
        state.showsWork = true
        state.showsBoard = true
        let rings = ShellRingState()
        let rail = chatHost(RailView(quota: SyntheticQuotaModel(), ringState: rings,
                                     ringActions: ShellRingActions(state: rings, preferences: preferences) {},
                                     preferences: preferences, state: state))
        let staffButton = try #require(chatElements(rail)["section-staff"])
        #expect(staffButton.accessibilityPerformPress?() == true)
        #expect(state.route.section == .staff && !state.showsWork && !state.showsBoard)

        // StaffDirectory excludes supervisors and filters by name or model.
        #expect(StaffDirectory(model.bots, query: "").items.map(\.id) == ["orion", "atlas"])
        #expect(StaffDirectory(model.bots, query: "主管").items.isEmpty)
        #expect(StaffDirectory(model.bots, query: "sol").items.map(\.id) == ["atlas"])

        // StaffListView renders staff rows and "+" create button, and switches selection into StaffDetailView.
        let pageState = StaffPageState(selection: .bot("orion"))
        pageState.reconcile(client: model.client, bots: model.bots)
        let staffList = chatHost(StaffListView(model: model, pageState: pageState, railWidth: 56))
        let listElements = chatElements(staffList)
        #expect(listElements["staff-orion"] != nil && listElements["staff-atlas"] != nil)
        #expect(listElements["staff-bot"] == nil)
        #expect(listElements["staff-search"] != nil && listElements["staff-add"] != nil)

        try #require(listElements["staff-atlas"]?.accessibilityPerformPress?() == true)
        #expect(pageState.selection == .bot("atlas"))

        let detailEdit = chatHost(StaffDetailView(model: model, pageState: pageState))
        let editElements = chatElements(detailEdit)
        #expect(editElements["staff-editor-title"] != nil && editElements["bot-name"] != nil
                && editElements["bot-save"] != nil && editElements["bot-avatar-auto"] != nil)

        // Clicking "+" enters create mode on the right pane without touching conversation selection.
        try #require(listElements["staff-add"]?.accessibilityPerformPress?() == true)
        guard case .creating = pageState.selection else {
            Issue.record("点击新建员工应切换到创建模式")
            return
        }
        #expect(model.selectedBotID == "bot")
        let detailCreate = chatHost(StaffDetailView(model: model, pageState: pageState))
        let createElements = chatElements(detailCreate)
        #expect(createElements["staff-editor-title"] != nil && createElements["bot-cancel"] != nil
                && createElements["bot-save"] != nil)
    }

    @Test func staffSwitchGuardProtectsUnsavedEditsInFlightSavesAndRefreshesOnSave() async throws {
        actor StaffSaveTransport: APITransport {
            enum Behavior { case holdThenNetworkError, succeed(version: Int) }
            private var behaviors: [Behavior]
            let parked = TestLatch()
            private let release = TestLatch()

            init(behaviors: [Behavior]) { self.behaviors = behaviors }
            func releaseParked() { release.open() }
            func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
            func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
                let url = request.url!
                let ok = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
                if request.httpMethod == "PUT", url.path.hasPrefix("/v1/bots/") {
                    let next = behaviors.isEmpty ? Behavior.succeed(version: 2) : behaviors.removeFirst()
                    switch next {
                    case .holdThenNetworkError:
                        parked.open()
                        try await release.wait()
                        throw URLError(.networkConnectionLost)
                    case .succeed(let version):
                        var payload = try JSONSerialization.jsonObject(with: request.httpBody!) as! [String: Any]
                        payload["id"] = url.lastPathComponent
                        payload["version"] = version
                        return (try JSONSerialization.data(withJSONObject: payload), ok)
                    }
                }
                if url.path == "/v1/connectors" {
                    return (try JSONSerialization.data(withJSONObject: ["items": []]), ok)
                }
                if url.path == "/v1/bots" {
                    return (try JSONSerialization.data(withJSONObject: ["items": []]), ok)
                }
                throw URLError(.badServerResponse)
            }
        }

        let transport = StaffSaveTransport(behaviors: [.holdThenNetworkError, .succeed(version: 2)])
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-token\n".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        defer { try? FileManager.default.removeItem(at: token) }
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let model = ConversationModel(client: client, proof: ProofStub())

        let lead = try decoded(AnpaiAPI.Bot.self, bot())
        var orion = lead
        orion.id = "orion"; orion.name = "Orion"; orion.type = "worker"; orion.studio = "ai"; orion.brief = "原说明"
        orion.executors = [AnpaiAPI.Executor(cli: "codex", model: "gpt-6.3-astra", effort: "high")]
        var atlas = orion
        atlas.id = "atlas"; atlas.name = "Atlas"; atlas.type = "reviewer"; atlas.brief = "验收说明"
        atlas.executors = [AnpaiAPI.Executor(cli: "codex", model: "gpt-6.2-sol", effort: "low")]
        model.bots = [lead, orion, atlas]

        let pageState = StaffPageState(selection: .bot("orion"))
        pageState.reconcile(client: client, bots: model.bots)
        let orionEditor = try #require(pageState.editor)

        // 1. Edit A -> try switching to B -> confirmation guard triggers and draft stays intact.
        orionEditor.name = "Orion-草稿"
        #expect(orionEditor.isDirty)
        let dirtySwitch = pageState.requestSelect(.bot("atlas"), client: client, bots: model.bots)
        #expect(dirtySwitch == .needsConfirmation(.selection(.bot("atlas"))))
        #expect(pageState.showsDiscardAlert && pageState.selection == .bot("orion"))
        #expect(pageState.editor === orionEditor && pageState.editor?.name == "Orion-草稿")

        // 2. Cancel keeps A and its unsaved draft intact.
        pageState.cancelSwitch()
        #expect(!pageState.showsDiscardAlert && pageState.selection == .bot("orion"))
        #expect(pageState.editor === orionEditor && pageState.editor?.name == "Orion-草稿")

        // 3. Trying "+" create while dirty is also guarded.
        let createToken = UUID()
        #expect(pageState.requestSelect(.creating(createToken), client: client, bots: model.bots)
                == .needsConfirmation(.selection(.creating(createToken))))
        #expect(pageState.selection == .bot("orion") && pageState.editor?.name == "Orion-草稿")

        // 4. Confirming discard switches to B cleanly.
        #expect(pageState.requestSelect(.bot("atlas"), client: client, bots: model.bots)
                == .needsConfirmation(.selection(.bot("atlas"))))
        pageState.confirmDiscardAndSwitch(client: client, bots: model.bots)
        #expect(!pageState.showsDiscardAlert && pageState.selection == .bot("atlas"))
        let atlasEditor = try #require(pageState.editor)
        #expect(atlasEditor.original?.id == "atlas" && !atlasEditor.isDirty)

        // 5. While saving (busy) -> switch is blocked with gentle notice, no discard alert.
        atlasEditor.name = "Atlas-新版"
        let saveTask = Task { await atlasEditor.save() }
        try await transport.parked.wait()
        #expect(atlasEditor.busy)
        if case .blocked(let reason) = pageState.requestSelect(.bot("orion"), client: client, bots: model.bots) {
            #expect(reason.contains("正在保存"))
        } else {
            Issue.record("保存中应阻止切换")
        }
        #expect(!pageState.showsDiscardAlert && pageState.selection == .bot("atlas"))
        #expect(pageState.blockedNotice != nil)

        // Render StaffDetailView while blocked to verify the warning notice is visible in UI.
        let blockedHost = chatHost(StaffDetailView(model: model, pageState: pageState))
        #expect(chatElements(blockedHost)["staff-switch-blocked"] != nil)

        // 6. Save fails with network error -> retryAvailable also blocks switching.
        await transport.releaseParked()
        let firstAttempt = await saveTask.value
        #expect(firstAttempt == nil && atlasEditor.retryAvailable)
        if case .blocked(let reason) = pageState.requestSelect(.bot("orion"), client: client, bots: model.bots) {
            #expect(reason.contains("尚未确认"))
        } else {
            Issue.record("待重试时应阻止切换")
        }
        #expect(!pageState.showsDiscardAlert && pageState.selection == .bot("atlas"))

        // 7. Retry save succeeds -> model.bots refreshes, dirty & notice clear, switching to A succeeds directly.
        let saved = try #require(await atlasEditor.save())
        pageState.handleSaved(saved, model: model)
        #expect(!atlasEditor.isDirty && !atlasEditor.retryAvailable && pageState.blockedNotice == nil)
        #expect(model.bots.first { $0.id == "atlas" }?.name == "Atlas-新版")
        #expect(model.bots.first { $0.id == "atlas" }?.version == 2)
        #expect(pageState.requestSelect(.bot("orion"), client: client, bots: model.bots) == .switched)
        #expect(pageState.selection == .bot("orion"))
    }

    @Test func historySelectorLeavesEscapeToTheNativeMenu() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        model.sessions.append(try decoded(AnpaiAPI.Session.self, session("s0")))
        let state = ShellState(preferences: ShellPreferences(defaults: nil))
        let host = chatHost(MainColumn(store: ProjectStore(snapshot: .fixture), state: state, showsContext: true,
                                       accent: .clear, ink: .clear, conversation: model, decisionsShown: false,
                                       toggleContext: {}))
        #expect(chatElements(host)["conversation-history"] != nil)
        #expect(host.window == nil && model.selectedSessionID == "s1")

        // A windowless host cannot track a popup. Guard the native Menu that owns Escape.
        let source = try chatSource("MainColumn")
        let menu = try #require(source.range(of: "Menu {"))
        let label = try #require(source.range(of: ".accessibilityIdentifier(\"conversation-history\")",
                                             range: menu.lowerBound..<source.endIndex))
        let body = source[menu.lowerBound..<label.lowerBound]
        #expect(body.contains("ForEach(choices, id: \\.id)") && body.contains("conversation.selectSession(session.id)"))
        #expect(!body.contains(".keyboardShortcut") && !body.contains(".onExitCommand"))
    }

    @Test func oldNodeDetailReturnsToTheRememberedConversation() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        let preferences = ShellPreferences(defaults: nil)
        let store = ProjectStore(snapshot: .fixture)
        let node = try #require(store.snapshot?.nodes.first)
        let state = ShellState(preferences: preferences) { store.selectedNode = nil }
        state.select(leadID: "bot")
        state.select(nodeID: node.id)
        store.selectedNode = node
        let host = chatHost(MainColumn(store: store, state: state, showsContext: false,
                                       accent: .clear, ink: .clear, conversation: model, decisionsShown: false,
                                       toggleContext: {}))
        let back = try #require(chatElements(host)["node-return-to-chat"])
        #expect(back.accessibilityPerformPress?() == true)
        #expect(store.selectedNode == nil && state.route.nodeID == nil)
        #expect(state.route.section == .conversation && preferences.route.leadID == "bot")
    }

    @Test func eventWorkAndSettingsRoundTripKeepsTheChatRouteAndProject() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        let name = "ChatRoute.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: name))
        defer { defaults.removePersistentDomain(forName: name) }
        let preferences = ShellPreferences(defaults: defaults)
        preferences.contextVisible = true
        let state = ShellState(preferences: preferences)
        state.select(leadID: "bot")
        state.select(nodeID: "chat-node")
        let route = state.route
        let project = GraphProjectMemory.defaults(defaults)
        project.save("example-project")

        let store = ProjectStore(snapshot: .fixture)
        var events = false
        let list = chatHost(ConversationList(store: store, preferences: preferences, state: state, model: model,
                                             decisionsShown: .constant(false),
                                             eventsShown: Binding(get: { events }, set: { events = $0 }), railWidth: 56))
        let rings = ShellRingState()
        let rail = chatHost(RailView(quota: SyntheticQuotaModel(), ringState: rings,
                                     ringActions: ShellRingActions(state: rings, preferences: preferences) {},
                                     preferences: preferences, state: state, returnToChat: { events = false }))
        func press(_ id: String, in host: NSView) throws {
            let button = try #require(chatElements(host)[id])
            try #require(button.accessibilityPerformPress?() == true)
        }
        func projectVisible() -> Bool {
            ChatLayout.showsProject(width: 1440, preference: preferences.contextVisible,
                                    events: !state.showsWork && events)
        }

        try press("event-section", in: list)
        #expect(events && !projectVisible())
        try press("work-section", in: rail)
        #expect(state.showsWork && projectVisible())
        try press("open-settings", in: rail)
        #expect(state.showsSettings && state.showsWork)
        SettingsPresentation().requestClose(state: state, model: PluginSettingsModel(client: model.client))
        #expect(!state.showsSettings && state.showsWork)
        try press("section-conversation", in: rail)
        #expect(!state.showsWork && events)
        try press("section-conversation", in: rail)
        #expect(!events && projectVisible())
        #expect(state.route == route && ShellPreferences(defaults: defaults).route == route)
        #expect(project.load() == "example-project")
    }

    @Test func chatHistoryMenuAndStartBelongToThisPerson() async throws {
        let (model, transport, _, file) = try setup()
        defer { try? FileManager.default.removeItem(at: file) }
        var second = try decoded(AnpaiAPI.Session.self, session("second"))
        second.bot_id = "other"
        model.sessions.append(second)
        #expect(model.sessionChoices.map(\.id) == ["s1"])
        model.selectSession("second")
        #expect(model.selectedSessionID == "s1")
        model.sessions.append(try decoded(AnpaiAPI.Session.self, session("s0")))
        #expect(model.sessionChoices.map(\.id) == ["s1", "s0"])
        for state in ["idle", "busy", "starting"] {
            model.sessions[0].state = state
            #expect(model.startTitle == nil)
            await model.startSession()
        }
        #expect(await transport.requests.isEmpty)
        for state in ["unknown", "ended"] {
            model.sessions[0].state = state
            #expect(model.startTitle == "新开对话")
        }
        model.selectSession(nil, load: false)
        #expect(model.startTitle == "开始对话")
        await transport.loseStart()
        await model.startSession()
        #expect(model.retryStartAvailable && model.startTitle == nil)
    }

    @Test func chatActivityNeedsPositiveEvidence() async throws {
        let (model, transport, _, file) = try setup("busy")
        defer { try? FileManager.default.removeItem(at: file) }
        let person = try #require(model.selectedBot)
        #expect(model.detail(for: person).answering && model.detail(for: person).line == "正在回答")
        model.connection = .unavailable
        #expect(!model.detail(for: person).answering)
        model.connection = .connected
        for state in ["unknown", "ended", "starting", "idle"] {
            model.sessions[0].state = state
            #expect(!model.detail(for: person).answering)
        }
        model.draft = "合成消息"
        await transport.loseMessageResponse()
        await model.send()
        #expect(model.retrySendAvailable)
        #expect(!model.detail(for: person).answering && model.detail(for: person).time == nil)
    }

    @Test func chatRestoresTheSavedSessionBeforeLoadingAnyOtherHistory() async throws {
        let (model, transport, _, file) = try setup()
        defer { try? FileManager.default.removeItem(at: file) }
        let suite = "ChatTests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        model.prepareForLaunch(leadID: "bot", defaults: defaults)
        model.selectSession("s1")
        let restored = ConversationModel(client: model.client, proof: ProofStub())
        restored.prepareForLaunch(leadID: "bot", defaults: defaults)
        var other = bot()
        other["id"] = "other"
        var otherSession = session("other-session")
        otherSession["bot_id"] = "other"
        var second = session("s2")
        second["started_at"] = "2026-11-10T00:00:00Z"
        second["cli_session_id"] = "different"
        let snapshot = try decoded(AnpaiAPI.Snapshot.self, ["epoch": "e", "high_watermark": 2,
            "objects": ["bots": [other, bot()], "sessions": [otherSession, second, session()],
                        "tasks": [], "decisions": [decision()]] as [String: Any]])
        await transport.pauseHistory()
        restored.apply(.snapshot(snapshot))
        try await transport.waitForHeldHistory()
        let paths = await transport.requests.compactMap(\.url?.path).filter { $0.hasSuffix("/messages") }
        await transport.finishHistory()
        #expect(paths == ["/v1/sessions/s1/messages"])
        #expect(restored.selectedBotID == "bot" && restored.selectedSessionID == "s1")
        #expect(restored.pendingDecisionCount == 1 && restored.focusedDecisionID == nil)
        #expect(restored.detail(for: restored.bots[0]).time == nil)
        #expect(restored.detail(for: restored.bots[0]).line == restored.bots[0].brief)
    }
}

/// Synthetic service records follow the local window's handoff format. The first page can be
/// held across a newer read without sleeping or opening a real connection.
private actor ChatHistorySource: APITransport {
    let arrived = TestLatch()
    let release = TestLatch()
    private var reads = 0
    private var failBody = false

    func failNextReply() { failBody = true }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = try #require(request.url)
        let result: [String: Any]
        if url.path.hasSuffix("/messages") {
            reads += 1
            let first = reads == 1
            let second = url.path.contains("/s2/")
            let sid = second ? "s2" : "s1"
            let sender = second ? "other" : "bot"
            func row(_ seq: Int, _ from: String, _ body: String, _ minute: String) -> [String: Any] {
                var message = msg("m\(seq)", from: from, to: "local", body: body)
                message["kind"] = "handoff"
                message["thread"] = sid
                return ["session_id": sid, "seq": seq, "created_at": "2026-01-02T03:\(minute):00Z", "message": message]
            }
            if first {
                arrived.open()
                try await release.wait()
                result = ["items": [row(40, sender, "a", "10")], "next_after": NSNull()]
            } else {
                let rows = [row(12, sender, second ? "c" : "b", "42"), row(5, sender, "a", "01"),
                            row(19, "unrelated", "a", "59")]
                result = ["items": rows, "next_after": NSNull()]
            }
        } else if url.path.contains("/content/") {
            let key = String(url.lastPathComponent.prefix(1))
            if failBody && key == "b" { failBody = false; throw APIClientError.invalidResponse }
            let text = ["a": "旧回复", "b": "### 宽表需横排。第二句。", "c": "已测完！下一句。"][key] ?? ""
            result = ["text": text, "media_type": "text/plain", "body_ref": ref(key)]
        } else { throw APIClientError.invalidRequest }
        return (try JSONSerialization.data(withJSONObject: result),
                HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}

extension ConversationTests {
    @Test func chatPreviewUsesVerifiedReplyAndTimeAndRejectsALateRead() async throws {
        let (base, _, proof, file) = try setup()
        defer { try? FileManager.default.removeItem(at: file) }
        let source = ChatHistorySource()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: file, transport: source)
        let model = ConversationModel(client: client, proof: proof)
        let one = try #require(base.selectedBot)
        var two = one
        two.id = "other"
        two.brief = "检查样表"
        var other = try decoded(AnpaiAPI.Session.self, session("s2"))
        other.bot_id = two.id
        model.bots = [one, two]
        model.sessions = base.sessions + [other]
        model.selectedBotID = one.id
        model.selectSession("s1", load: false)
        let slow = Task { await model.loadHistory("s1") }
        try await source.arrived.wait()
        #expect(model.detail(for: one).time == nil)
        #expect(await model.loadHistory("s1"))
        source.release.open()
        #expect(await slow.value == false)
        let preview = model.detail(for: one)
        #expect(preview.line == "宽表需横排。")
        let time = try Date("2026-01-02T03:42:00Z", strategy: .iso8601)
        #expect(preview.time == time.formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)))
        #expect(model.detail(for: two).time == nil && model.detail(for: two).line == two.brief)

        model.selectedBotID = two.id
        model.selectSession("s2", load: false)
        #expect(await model.loadHistory("s2"))
        #expect(model.detail(for: two).line == "已测完！")
        #expect(model.detail(for: one) == preview)
        model.selectedBotID = one.id
        var fresh = try decoded(AnpaiAPI.Session.self, session("fresh"))
        fresh.cli_session_id = nil
        model.sessions.append(fresh)
        model.selectSession("fresh", load: false)
        #expect(model.detail(for: one).time == nil && model.detail(for: one).line == one.brief)

        model.selectSession("s1", load: false)
        await source.failNextReply()
        #expect(await model.loadHistory("s1"))
        #expect(model.detail(for: one).time == nil && model.detail(for: one).line == one.brief)
        await model.retryHistoryBody("m12")
        #expect(model.detail(for: one) == preview)

        let snapshot = try decoded(AnpaiAPI.Snapshot.self, ["epoch": "next", "high_watermark": 1,
            "objects": ["bots": [bot()], "sessions": [session()], "tasks": [], "decisions": []] as [String: Any]])
        model.apply(.snapshot(snapshot))
        #expect(model.detail(for: one).time == nil)
    }
}

extension ConversationTests {
    /// Use actual SwiftUI controls but no window, no app lifecycle and no service.
    @Test func chatWindowlessRosterAndHeaderExposeTheRightActions() throws {
        let (model, _, _, file) = try setup()
        defer { try? FileManager.default.removeItem(at: file) }
        let preferences = ShellPreferences(defaults: nil)
        let state = ShellState(preferences: preferences)
        let store = ProjectStore(snapshot: .fixture)
        let lead = try #require(model.selectedBot)
        var extraLead = lead
        extraLead.type = "supervisor"
        var staff = lead
        staff.id = "worker-1"
        staff.type = "worker"
        model.bots = (1...5).map { i in
            var member = extraLead
            member.id = "lead-\(i)"
            return member
        } + [lead, staff]
        var list = ConversationList(store: store, preferences: preferences, state: state, model: model,
                                    decisionsShown: .constant(false), eventsShown: .constant(false), railWidth: 104)
        #if DEBUG
        var localFrames: [String: CGRect] = [:]
        list.measureRow = { localFrames[$0] = $1 }
        #endif
        var main = MainColumn(store: store, state: state, showsContext: true, accent: .clear, ink: .clear,
                              conversation: model, decisionsShown: false, toggleContext: {})
        #if DEBUG
        var menuSize: CGSize?
        main.measureSessionMenu = { menuSize = $0 }
        #endif
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: HStack(spacing: 0) { list.frame(width: 250); main.frame(width: 446) })
        host.frame = NSRect(x: 0, y: 0, width: 696, height: 700)
        func frames() -> [String: CGRect] {
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
            host.layoutSubtreeIfNeeded()
            var result: [String: CGRect] = [:]
            func visit(_ node: AnyObject, _ depth: Int) {
                guard depth < 50 else { return }
                if let id = node.accessibilityIdentifier?(), let frame = node.accessibilityFrame?() {
                    result[id] = frame
                }
                for child in (node.accessibilityChildren?() ?? nil) ?? [] { visit(child as AnyObject, depth + 1) }
            }
            visit(host, 0)
            return result
        }
        let six = frames()
        #expect(host.window == nil)
        for id in ["rail-logo", "decisions", "event-section", "lead-bot", "lead-lead-1", "bot-add",
                   "bot-edit", "main-title", "toggle-context", "conversation-input"] {
            #expect(six[id] != nil, "\(id)")
        }
        // Staff are excluded from the conversation roster and do not count toward the 7-supervisor search threshold.
        #expect(six["lead-worker-1"] == nil)
        #expect(six["bot-search-open"] == nil && six["conversation-history"] == nil)
        #if DEBUG
        let pinned = try #require(localFrames["decisions"])
        let person = try #require(localFrames["lead-bot"])
        let event = try #require(localFrames["event-section"])
        #expect(abs(pinned.height - 56) < 0.5 && abs(person.height - 60) < 0.5)
        #expect(abs(pinned.minX - person.minX) < 0.5 && abs(pinned.width - person.width) < 0.5)
        #expect(abs(pinned.midY - event.midY) == 56)
        #expect(abs(pinned.midY - person.midY) > abs(pinned.midY - event.midY))
        #endif
        extraLead.id = "lead-6"
        model.bots.append(extraLead)
        let leadIndex = try #require(model.bots.firstIndex { $0.id == lead.id })
        model.bots[leadIndex].name = String(repeating: "会话", count: 40)
        model.sessions.append(try decoded(AnpaiAPI.Session.self, session("s2")))
        let seven = frames()
        #expect(seven["bot-search-open"] != nil && seven["bot-add"] != nil)
        #expect(seven["conversation-history"] != nil && seven["conversation-start"] == nil)
        #if DEBUG
        // Detached native menus report a zero accessibility frame. Check SwiftUI's layout result.
        let switcher = try #require(menuSize)
        #expect(switcher.width > 0 && switcher.width < 260)
        #endif
    }
}

extension ConversationTests {
    @Test func chatOwnSendReattachesBeforeNextLayout() {
        var follow = TimelineFollow()
        follow.moved(distance: 24)
        #expect({ follow.contentArrived(ownMessage: false) }())
        follow.moved(distance: 25)
        #expect(!follow.hasNewBelow)
        #expect({ !follow.contentArrived(ownMessage: false) }())
        #expect({ follow.contentArrived(ownMessage: true) }())
        #expect({ follow.contentArrived(ownMessage: false) }())
        #expect(!follow.hasNewBelow)
    }

    @Test func timelineContentGrowthKeepsReaderPinnedToBottom() {
        var follow = TimelineFollow()
        let before = TimelineFollow.ScrollSnapshot(contentHeight: 1000, visibleMaxY: 1000)

        // New bubble / streaming line wrap / Markdown settle increases content height beyond slack.
        let afterBubble = TimelineFollow.ScrollSnapshot(contentHeight: 1080, visibleMaxY: 1000)
        let shouldScrollOnGrowth = follow.geometryChanged(from: before, to: afterBubble, userScrolling: false)
        #expect(shouldScrollOnGrowth)
        #expect(follow.isAtBottom && !follow.hasNewBelow && follow.latestAction == nil)

        // Non-finite snapshots are ignored without changing state.
        let invalid = TimelineFollow.ScrollSnapshot(contentHeight: .nan, visibleMaxY: 1000)
        let shouldScrollOnInvalid = follow.geometryChanged(from: afterBubble, to: invalid, userScrolling: false)
        #expect(!shouldScrollOnInvalid)
        #expect(follow.isAtBottom && !follow.hasNewBelow && follow.latestAction == nil)
    }

    @Test func ownMessageStaysAttachedUntilLandedUnlessUserScrolls() {
        var follow = TimelineFollow()
        let historyTop = TimelineFollow.ScrollSnapshot(contentHeight: 2000, visibleMaxY: 600)
        follow.moved(distance: historyTop.distanceFromBottom)
        #expect(!follow.isAtBottom)

        // Sending own message from history enters awaitingBottom and follows growing layout.
        let followedFirstOwn = follow.contentArrived(ownMessage: true)
        #expect(followedFirstOwn)
        #expect(follow.isAtBottom && !follow.hasNewBelow && follow.awaitingBottom)

        let grown = TimelineFollow.ScrollSnapshot(contentHeight: 2120, visibleMaxY: 600)
        let shouldKeepFollowing = follow.geometryChanged(from: historyTop, to: grown, userScrolling: false)
        #expect(shouldKeepFollowing)
        #expect(follow.isAtBottom && follow.awaitingBottom && follow.latestAction == nil)

        // Reaching bottom clears awaitingBottom.
        let landed = TimelineFollow.ScrollSnapshot(contentHeight: 2120, visibleMaxY: 2110)
        let shouldScrollAfterLanding = follow.geometryChanged(from: grown, to: landed, userScrolling: false)
        #expect(!shouldScrollAfterLanding)
        #expect(follow.isAtBottom && !follow.awaitingBottom && !follow.hasNewBelow)

        // Sending again and then scrolling as the user immediately yields control back.
        follow.moved(distance: 800)
        let followedSecondOwn = follow.contentArrived(ownMessage: true)
        #expect(followedSecondOwn)
        #expect(follow.awaitingBottom)
        let userMoved = TimelineFollow.ScrollSnapshot(contentHeight: 2200, visibleMaxY: 1200)
        let shouldScrollWhileUserScrolling = follow.geometryChanged(from: landed, to: userMoved, userScrolling: true)
        #expect(!shouldScrollWhileUserScrolling)
        #expect(!follow.isAtBottom && !follow.awaitingBottom && follow.latestAction == .scrollToBottom)
    }

    @Test func nonInteractiveViewportMoveUpDetachesAndShowsNewMessages() {
        var follow = TimelineFollow()
        let atBottom = TimelineFollow.ScrollSnapshot(contentHeight: 1500, visibleMaxY: 1500)
        let pageUp = TimelineFollow.ScrollSnapshot(contentHeight: 1500, visibleMaxY: 900)

        // Viewport moved up without content growth (e.g. Page Up / scrollbar drag).
        let shouldScrollOnPageUp = follow.geometryChanged(from: atBottom, to: pageUp, userScrolling: false)
        #expect(!shouldScrollOnPageUp)
        #expect(!follow.isAtBottom && !follow.awaitingBottom && follow.latestAction == .scrollToBottom)

        // Subsequent incoming message shows `.newMessages` instead of pulling back down.
        let shouldFollowOther = follow.contentArrived(ownMessage: false)
        #expect(!shouldFollowOther)
        #expect(follow.hasNewBelow && follow.latestAction == .newMessages)

        // Returning within slack clears `hasNewBelow` and `awaitingBottom`.
        let returned = TimelineFollow.ScrollSnapshot(contentHeight: 1500, visibleMaxY: 1500 - TimelineFollow.slack)
        let shouldScrollOnReturn = follow.geometryChanged(from: pageUp, to: returned, userScrolling: false)
        #expect(!shouldScrollOnReturn)
        #expect(follow.isAtBottom && !follow.hasNewBelow && !follow.awaitingBottom && follow.latestAction == nil)
    }
}

private func chatSource(_ name: String) throws -> String {
    let sources = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
        .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell")
    return try String(contentsOf: sources.appendingPathComponent(name + ".swift"), encoding: .utf8)
}

@MainActor private func chatHost<Content: View>(_ content: Content) -> NSHostingView<Content> {
    NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
    let host = NSHostingView(rootView: content)
    host.frame = NSRect(x: 0, y: 0, width: 1100, height: 700)
    return host
}

@MainActor private func chatElements(_ host: NSView) -> [String: AnyObject] {
    host.layoutSubtreeIfNeeded()
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
    host.layoutSubtreeIfNeeded()
    var elements: [String: AnyObject] = [:]
    func visit(_ node: AnyObject, depth: Int) {
        guard depth < 50 else { return }
        if let id = node.accessibilityIdentifier?(), !id.isEmpty { elements[id] = node }
        if node.accessibilityRole?() == .button {
            if let label = node.accessibilityLabel?(), !label.isEmpty { elements[label] = node }
            if let title = node.accessibilityTitle?(), !title.isEmpty { elements[title] = node }
        }
        for child in (node.accessibilityChildren?() ?? nil) ?? [] {
            visit(child as AnyObject, depth: depth + 1)
        }
    }
    visit(host, depth: 0)
    return elements
}

/// Only alters synthetic GET responses, including the response to a lost POST.
private actor RecoveryReads: APITransport {
    enum Fault { case unavailable, session, mid, thread, body, turn, none }
    let base: ConversationTransport
    var fault: Fault = .unavailable
    init(_ base: ConversationTransport) { self.base = base }
    func inject(_ value: Fault) { fault = value }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let result = try await base.data(for: request)
        guard request.httpMethod == "GET" else { return result }
        let path = request.url!.path
        if path.hasSuffix("/turns/t1"), fault == .turn {
            var turn = try JSONSerialization.jsonObject(with: result.0) as! [String: Any]
            turn["id"] = "other"
            return (try JSONSerialization.data(withJSONObject: turn), result.1)
        }
        guard path.hasSuffix("/messages") else { return result }
        if fault == .unavailable { throw URLError(.cannotConnectToHost) }
        var page = try JSONSerialization.jsonObject(with: result.0) as! [String: Any]
        guard var rows = page["items"] as? [[String: Any]], rows.count == 3 else { return result }
        var row = rows.removeLast()
        var message = row["message"] as! [String: Any]
        switch fault {
        case .session: row["session_id"] = "s2"
        case .mid: message["mid"] = "other"
        case .thread: message["thread"] = "other"
        case .body: message["body_ref"] = ref("b")
        default: break
        }
        row["message"] = message
        page["items"] = rows + [row, row]
        return (try JSONSerialization.data(withJSONObject: page), result.1)
    }
}

extension ConversationTests {
    private func recoveryModel(_ transport: RecoveryReads, token: URL) throws -> ConversationModel {
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let model = ConversationModel(client: client, proof: ProofStub())
        model.bots = [try decoded(AnpaiAPI.Bot.self, bot())]
        var independent = session("s2")
        independent["cli_session_id"] = "independent"
        model.sessions = [try decoded(AnpaiAPI.Session.self, session()), try decoded(AnpaiAPI.Session.self, independent)]
        model.selectedBotID = "bot"
        model.connection = .connected
        return model
    }

    @Test func chatReadOnlyVerificationRequiresTheWholeReceipt() async throws {
        let (_, base, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        let reads = RecoveryReads(base)
        let model = try recoveryModel(reads, token: token)
        model.selectSession("s1", load: false)
        await base.storeSentMessages()
        await base.loseMessageResponse()
        model.draft = "原文\n第二行"
        await model.send()
        let echo = try #require(model.currentEchoes.first)
        model.draft = "新草稿"
        var copied: [String] = []
        model.copyUnconfirmed("other") { copied.append($0) }
        model.copyUnconfirmed(echo.id) { copied.append($0) }
        #expect(copied == ["原文\n第二行"] && model.currentEchoes == [echo])
        let count = await base.requests.count
        for fault in [RecoveryReads.Fault.session, .mid, .thread, .body, .turn] {
            await reads.inject(fault)
            await model.verifyDelivery(echo.id)
            #expect(model.retrySendAvailable && !model.canSend && model.currentEchoes == [echo])
        }
        await reads.inject(.none)
        await model.loadHistory("s1")
        #expect(model.currentEchoes == [echo])
        await base.pauseHistory()
        let checking = Task { await model.verifyDelivery(echo.id) }
        try await base.waitForHeldHistory()
        #expect(model.busy)
        await model.retrySend()
        await model.verifyDelivery(echo.id)
        await base.finishHistory()
        await checking.value
        await model.waitForPolls()
        #expect(!model.retrySendAvailable && model.currentEchoes.isEmpty && model.draft == "新草稿")
        #expect(model.history.filter { $0.id == echo.id }.count == 1)
        #expect(model.currentTurns.contains { $0.id == "t1" && $0.inputMID == echo.id })
        let requests = await base.requests.dropFirst(count)
        #expect(requests.allSatisfy { $0.httpMethod == "GET" })
        #expect(requests.contains { $0.url?.path.hasSuffix("/turns/t1") == true })
    }

    @Test func chatHistoryRetryAndFirstReadAreScoped() async throws {
        let (_, base, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        let reads = RecoveryReads(base)
        let model = try recoveryModel(reads, token: token)
        #expect(model.chatPage == .unopened && !model.canType && model.startTitle == "开始对话")
        model.selectSession("s1", load: false)
        #expect(model.chatPage == .waiting)
        await model.loadHistory("s1")
        #expect(model.chatPage == .failed && model.chatFooter == nil)
        await reads.inject(.none)
        await model.retryHistory()
        #expect(model.chatPage == .messages && model.history.count == 2 && model.message == nil)
        #expect(model.history.compactMap(\.dayStart) == ["2026-11-09T00:00:00Z"])
        await base.pauseHistory()
        let late = Task { await model.loadHistory("s1") }
        try await base.waitForHeldHistory()
        model.selectSession("s2", load: false)
        await model.loadHistory("s2")
        await base.finishHistory()
        let committed = await late.value
        #expect(!committed && model.chatPage == .empty)
        model.turns = [.init(id: "t1", sessionID: "s2")]
        #expect(model.chatPage == .messages)
        model.turns = []
        await base.loseMessageResponse()
        model.draft = "待核对"
        await model.send()
        #expect(model.chatPage == .messages && !model.currentEchoes.isEmpty)
    }

    @Test func chatColumnAndInputDecisions() {
        #expect([1096, 736, 446, 690, 691].map(ChatLayout.readingWidth) == [768, 672, 406, 650, 627])
        #expect(ChatMessage.width(column: 406, measured: 30) == 62)
        #expect(ChatMessage.width(column: 406, measured: 900) == 406 * 0.72)
        func action(_ text: String, marked: Bool = false, shift: Bool = false, writable: Bool = true,
                    allowed: Bool = true) -> ChatInput.Action {
            ChatInput.action(marked: marked, shift: shift, text: text, writable: writable, canSend: allowed)
        }
        #expect(action("选词", marked: true) == .native && action("换行", shift: true) == .native)
        #expect(action(" \n") == .ignore && action("发送") == .send)
        #expect(action("草稿", writable: false) == .ignore && action("草稿", allowed: false) == .explain)
        #expect(!ChatInput.canStop(state: "running", elapsed: .milliseconds(499)))
        #expect(ChatInput.canStop(state: "running", elapsed: .milliseconds(500)))
        for state in ["cancel_pending", "unknown", "interrupted", "succeeded"] {
            #expect(!ChatInput.canStop(state: state, elapsed: .seconds(1)))
            #expect((ChatMessage.phase(state) == "已停止") == (state == "interrupted"))
        }
    }

    @Test func chatNoticesUseTheToneOfTheirState() {
        #expect([ChatBanner.offline, .missing].map(\.tone) == [.failure, .failure])
        #expect([ChatBanner.interrupted, .lease, .inbox].map(\.tone) == [.warning, .warning, .warning])
    }

    @Test func chatStateChoosesOneCurrentStatusAndKeepsTheDraft() throws {
        let (model, _, _, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        model.turns = [.init(id: "t1", sessionID: "s1", state: "unknown")]
        model.draft = "保留的草稿"
        var face = ChatSessionPresentation(model)
        #expect(face.banner == .interrupted && face.input == .editable)
        #expect(face.phase(for: model.turns[0], elapsed: nil) == nil)
        #expect(face.announcement == nil && face.sendReason == nil)
        #expect(face.placeholder.hasPrefix("发消息给"))

        model.connection = .unavailable
        face = ChatSessionPresentation(model)
        #expect(face.banner == .offline && face.sendReason == nil)
        #expect(face.phase(for: model.turns[0], elapsed: nil) == nil)
        #expect(model.draft == "保留的草稿")

        model.connection = .connected
        model.sessions[0].state = "busy"
        model.turns[0].state = "running"
        face = ChatSessionPresentation(model)
        #expect(face.banner == nil && face.fallbackPhase == nil)
        #expect(face.announcement == "正在回答" && face.sendReason == nil)
        #expect(face.showsCursor(for: model.turns[0]))
        model.turns[0].state = "cancel_pending"
        face = ChatSessionPresentation(model)
        #expect(face.announcement == "正在停止…" && !face.showsCursor(for: model.turns[0]))
        model.turns[0].state = "interrupted"
        model.sessions[0].state = "idle"
        face = ChatSessionPresentation(model)
        #expect(face.phase(for: model.turns[0], elapsed: "用时 2 秒")?.text == "已停止 · 用时 2 秒")

        model.isReadOnly = true
        model.leaseStatus = "这段对话只能查看"
        face = ChatSessionPresentation(model)
        #expect(face.banner == .lease && face.input == .readOnly)
        model.sessions[0].state = "ended"
        #expect(ChatSessionPresentation(model).input == .ended)
        model.sessions = []
        #expect(ChatSessionPresentation(model).input == .hidden)
    }

    @Test func composerMeasuresWrappedTextAndKeepsItsNormalHeight() throws {
        let measure = PictureEditorMeasure()
        let empty = measure.height(for: "", width: 700)
        #expect(empty == Metrics.chatEditorMin)
        #expect(measure.height(for: "一条消息", width: 700) == empty)
        #expect((96...104).contains(Metrics.chatComposerTop + empty + Space.xs + Metrics.chatAction + Metrics.chatComposerBottom))
        #expect(measure.height(for: "尾行\n", width: 700) > empty)
        let text = String(repeating: "一条需要换行的消息", count: 12)
        #expect(measure.height(for: text, width: 350) > measure.height(for: text, width: 700))
        #expect(measure.height(for: String(repeating: "一行\n", count: 30), width: 350) == Metrics.chatEditorMax)
        #expect(ConversationView.cursorText("第一行\n第二行\n  ") == "第一行\n第二行")
        #expect(ConversationView.cursorText("\n ") == "")
    }

    @Test func editorScrollerOnlyAppearsAtTheHeightCapWithOverflow() {
        let editor = PictureScrollView(frame: NSRect(x: 0, y: 0, width: 360, height: Metrics.chatEditorMin))
        editor.borderType = .noBorder
        editor.scrollerStyle = .overlay
        editor.autohidesScrollers = true
        let document = NSView(frame: NSRect(x: 0, y: 0, width: 360, height: Metrics.chatEditorMin))
        editor.documentView = document
        editor.reflectScrolledClipView(editor.contentView)
        #expect(!editor.hasVerticalScroller && !editor.hasHorizontalScroller)

        editor.setFrameSize(NSSize(width: 360, height: Metrics.chatEditorMax))
        editor.tile()
        document.setFrameSize(NSSize(width: 360, height: 200))
        editor.reflectScrolledClipView(editor.contentView)
        #expect(editor.hasVerticalScroller && editor.contentSize.width == 360)
        document.setFrameSize(NSSize(width: 360, height: Metrics.chatEditorMin))
        editor.reflectScrolledClipView(editor.contentView)
        #expect(!editor.hasVerticalScroller && editor.window == nil)
    }

    @Test func emptyAndReadOnlyConversationsUseDifferentControls() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        model.sessions = []
        var view = ConversationView(model: model)
        #if DEBUG
        var composerSize: CGSize?
        view.measureComposer = { composerSize = $0 }
        #endif
        let host = chatHost(view)
        var elements = chatElements(host)
        #expect(host.window == nil)
        #expect(elements["conversation-start"] != nil && elements["conversation-input"] == nil)

        model.sessions = [try decoded(AnpaiAPI.Session.self, session(state: "ended"))]
        elements = chatElements(host)
        #expect(elements["conversation-ended"] != nil && elements["conversation-start"] != nil)
        #expect(elements["conversation-input"] == nil)

        model.sessions[0].state = "idle"
        model.isReadOnly = true
        model.leaseStatus = "这段对话只能查看"
        elements = chatElements(host)
        #expect(elements["conversation-start"] == nil && elements["conversation-input"] == nil)
        model.isReadOnly = false
        model.leaseStatus = nil
        let editable = chatElements(host)
        #expect(editable["conversation-input"] != nil)
        #expect(editable["conversation-composer"] != nil)
        #if DEBUG
        let composer = try #require(composerSize)
        #expect((96...104).contains(composer.height))
        #expect(abs(composer.width - ChatLayout.readingWidth(1_100)) < 1)
        #endif
    }

    @Test func switchingSessionsClearsTheReaderAnchor() throws {
        let (model, _, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        model.sessions.append(try decoded(AnpaiAPI.Session.self, session("s2")))
        let (host, previous) = try chatHostWithReaderAwayFromBottom(model)
        model.selectSession("s2", load: false)
        _ = chatElements(host)
        let current = try #require(chatScrollView(in: host))
        #expect(current !== previous)
        #expect(current.contentView.bounds.origin.y == 0)
        #expect(chatElements(host)["conversation-new-messages"] == nil)
    }

    @Test func reconnectKeepsTheSameReadingPosition() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        let (host, scroll) = try chatHostWithReaderAwayFromBottom(model)
        let offset = scroll.contentView.bounds.origin.y
        model.connection = .unavailable
        _ = chatElements(host)
        #expect(chatScrollView(in: host) === scroll)
        #expect(abs(scroll.contentView.bounds.origin.y - offset) < 1)
        await model.checkConnection()
        await model.waitForCalibrations()
        #expect(model.connection == .connected)
        _ = chatElements(host)
        #expect(chatScrollView(in: host) === scroll)
        #expect(abs(scroll.contentView.bounds.origin.y - offset) < 1)
        #expect(await transport.requests.allSatisfy { $0.httpMethod == "GET" })
    }

    private func chatHostWithReaderAwayFromBottom(_ model: ConversationModel) throws -> (NSHostingView<ConversationView>, NSScrollView) {
        model.history = (1...35).map { .init(id: "m\($0)", text: "消息 \($0)", outgoing: true) }
        let host = chatHost(ConversationView(model: model))
        _ = chatElements(host)
        let scroll = try #require(chatScrollView(in: host))
        let document = try #require(scroll.documentView)
        // SwiftUI does not size the native document in a detached host. Give that same document
        // an extent so the clip view can hold a nonzero reading position without a window.
        if document.frame.height == 0 {
            document.setFrameSize(CGSize(width: scroll.contentSize.width, height: 2_000))
        }
        scroll.contentView.scroll(to: CGPoint(x: 0, y: 150))
        scroll.reflectScrolledClipView(scroll.contentView)
        try #require(abs(scroll.contentView.bounds.origin.y - 150) < 1)
        return (host, scroll)
    }

    private func chatScrollView(in view: NSView) -> NSScrollView? {
        if let scroll = view as? NSScrollView { return scroll }
        return view.subviews.lazy.compactMap { chatScrollView(in: $0) }.first
    }

    @Test func stopButtonAndCommandPeriodShareOneGuardedAction() async throws {
        let (model, transport, _, token) = try setup()
        defer { try? FileManager.default.removeItem(at: token) }
        model.turns = [.init(id: "t1", sessionID: "s1")]
        let host = chatHost(ConversationView(model: model))
        let id = "conversation-stop-s1-t1"
        let early = try #require(chatElements(host)[id])
        #expect(early.isAccessibilityEnabled?() == false)
        #expect(await transport.requests.allSatisfy { $0.url?.lastPathComponent != "interrupt" })

        // The shortcut belongs to the very Button whose press goes through the running-turn guard.
        let source = try chatSource("ConversationViews")
        let guardStart = try #require(source.range(of: "guard armedStop == key"))
        let action = try #require(source.range(of: ".keyboardShortcut(\".\", modifiers: .command)",
                                              range: guardStart.lowerBound..<source.endIndex))
        let control = source[guardStart.lowerBound..<action.upperBound]
        #expect(control.contains("await model.interrupt()") && control.contains("} label: {"))
        #expect(!control.contains("Button {"))

        try await BoundedWait.until("stop button armed", limit: .seconds(3)) { @MainActor in
            while chatElements(host)[id]?.isAccessibilityEnabled?() != true {
                try await Task.sleep(for: .milliseconds(10))
            }
        }
        let armed = try #require(chatElements(host)[id])
        try #require(armed.accessibilityPerformPress?() == true)
        try await BoundedWait.until("stop request") {
            while await !transport.requests.contains(where: { $0.url?.lastPathComponent == "interrupt" }) {
                try await Task.sleep(for: .milliseconds(10))
            }
        }
        #expect(await transport.requests.filter { $0.url?.lastPathComponent == "interrupt" }.count == 1)

        model.turns[0].state = "cancel_pending"
        let stopping = try #require(chatElements(host)[id])
        #expect(stopping.isAccessibilityEnabled?() == false)
        #expect(ChatSessionPresentation(model).announcement == "正在停止…")
        #expect(chatElements(host)["conversation-send"] != nil)
    }

    @Test func resumeBannerWaitsForConfirmationAndKeepsRetry() async throws {
        let (model, transport, proof, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        let host = chatHost(ConversationView(model: model))
        let resume = try #require(chatElements(host)["conversation-resume"])
        try #require(resume.accessibilityPerformPress?() == true)
        _ = chatElements(host)
        #expect(host.window == nil)
        #expect(await transport.requests.allSatisfy { $0.httpMethod == "GET" })
        #expect(await proof.calls.isEmpty)

        // SwiftUI presents the native dialog only in a window.
        let source = try chatSource("ConversationViews")
        #expect(source.contains("Button(\"接着聊\") { confirmResume = true }"))
        let dialog = try #require(source.range(of: "isPresented: $confirmResume) {"))
        let confirm = try #require(source.range(of: ".accessibilityIdentifier(\"conversation-confirm-resume\")",
                                               range: dialog.lowerBound..<source.endIndex))
        #expect(source[dialog.lowerBound..<confirm.lowerBound].contains("await model.resume()"))
        await transport.loseResume()
        await model.resume()
        #expect(model.retryResumeAvailable)
        let retryHost = chatHost(ConversationView(model: model))
        let retry = try #require(chatElements(retryHost)["再试一次"])
        try #require(retry.accessibilityPerformPress?() == true)
        try await BoundedWait.until("resume retry") {
            while await transport.requests.filter({ $0.url?.lastPathComponent == "resume" }).count < 2 {
                try await Task.sleep(for: .milliseconds(10))
            }
        }
        let writes = await transport.requests.filter { $0.url?.lastPathComponent == "resume" }
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
    }

    @Test func continuedInboxAndMissingHistoryAreBothVisible() async throws {
        let (model, transport, _, token) = try setup("unknown")
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.prepareInboxRecovery()
        await model.resume()
        model.sessions[model.sessions.count - 1].state = "idle"
        model.unreadableMessages = 1
        #expect(model.chatBanner == .inbox)

        await model.resumeInbox()

        #expect(await transport.inboxDeliveries == 1)
        #expect(model.inboxFeedback?.hasPrefix("已接着送") == true)
        #expect(model.chatBanner == .missing)
        let host = chatHost(ConversationView(model: model))
        let elements = chatElements(host)
        #expect(elements["conversation-inbox-recovered"] != nil)
        let reread = try #require(elements["conversation-history-reread"] ?? elements["重新读取"],
                                  "visible controls: \(elements.keys.sorted())")
        let previous = await transport.requests.filter { $0.url?.lastPathComponent == "messages" }.count
        try #require(reread.accessibilityPerformPress?() == true)
        try await BoundedWait.until("history reread from the missing-history notice") {
            while await transport.requests.filter({ $0.url?.lastPathComponent == "messages" }).count == previous {
                try await Task.sleep(for: .milliseconds(10))
            }
        }
    }

    @Test func chatBannersAndProbeKeepTheDraftAndHistory() async throws {
        let (model, base, _, token) = try setup("unknown"); defer { try? FileManager.default.removeItem(at: token) }
        model.unreadableMessages = 1
        model.inboxFeedback = "待送"
        model.leaseStatus = "只读"
        model.connection = .unavailable
        model.history = [.init(id: "m", text: "保留", outgoing: true)]
        model.draft = "草稿"
        #expect(model.chatBanner == .offline && model.canType)
        await model.checkConnection()
        await model.waitForCalibrations()
        #expect(await base.requests.filter { $0.url?.path == "/v1/status" }.count == 1)
        #expect(await base.requests.allSatisfy { $0.httpMethod == "GET" })
        #expect(model.draft == "草稿" && model.history.first?.text == "保留")
        model.sessions = [try decoded(AnpaiAPI.Session.self, session(state: "unknown"))]
        #expect(model.chatBanner == .interrupted)
        model.sessions = [try decoded(AnpaiAPI.Session.self, session())]
        #expect(model.chatBanner == .lease)
        model.leaseStatus = nil
        #expect(model.chatBanner == .inbox)
        model.inboxFeedback = nil
        #expect(model.chatBanner == .missing)
        model.unreadableMessages = 0
        #expect(model.chatBanner == nil)
        model.turns = [.init(id: "t1", sessionID: "s1")]
        let phase = model.chatPhase
        model.turns[0].chunks[0] = "片段"
        #expect(phase == "正在回答" && model.chatPhase == phase)
        model.turns[0].state = "cancel_pending"
        await model.interrupt()
        #expect(model.chatPhase == "正在停止" && model.turns[0].text == "片段")
        #expect(await base.requests.allSatisfy { $0.httpMethod == "GET" })
    }
}

private actor ChatReadClock {
    private let ready = TestLatch()
    private let due = TestLatch()
    private var deadline: Duration = .zero

    func sleep(_ delay: Duration) async throws {
        deadline = delay
        ready.open()
        try await due.wait(limit: .seconds(5))
    }

    func advance(to time: Duration) async throws {
        try await ready.wait(limit: .seconds(5))
        if time >= deadline { due.open() }
    }
}

extension ConversationTests {
    @Test func chatReadDelayHasAnExactBoundary() async throws {
        let (_, base, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        let clock = ChatReadClock()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: base)
        let model = ConversationModel(client: client, proof: ProofStub(), slotDelay: { try await clock.sleep($0) })
        model.selectedBotID = "bot"
        model.sessions = [try decoded(AnpaiAPI.Session.self, session())]
        await base.pauseHistory()
        model.selectSession("s1")
        try await base.waitForHeldHistory()
        try await clock.advance(to: .milliseconds(299))
        #expect(model.timelineReading == .slot)
        try await clock.advance(to: .milliseconds(300))
        try await BoundedWait.until("reading at 300 ms") {
            while await model.timelineReading != .reading { try await Task.sleep(for: .milliseconds(2)) }
        }
        await base.finishHistory()
        try await BoundedWait.until("settled") {
            while await model.timelineReading != .none { try await Task.sleep(for: .milliseconds(2)) }
        }
        #expect(model.chatPage == .messages)
    }

    @Test func chatReturnNeverStopsAndRoutesOneSend() async throws {
        let (model, base, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.draft = "下一条"
        model.turns = [.init(id: "t1", sessionID: "s1")]
        func press() async -> ChatInput.Action {
            let action = ChatInput.action(marked: false, shift: false, text: model.draft,
                                          writable: model.canType, canSend: model.canSend)
            if action == .send { await model.send() }
            return action
        }
        let waiting = await press()
        #expect(waiting == .explain && model.sendBlockedReason == "等它答完再发")
        model.connection = .unavailable
        let offline = await press()
        #expect(offline == .explain && model.sendBlockedReason == "连上本机服务后再发")
        #expect(await base.requests.isEmpty)
        model.connection = .connected
        model.turns = []
        let send = await press()
        let again = await press()
        #expect(send == .send && again == .ignore)
        await model.waitForPolls()
        #expect(await base.requests.filter { $0.httpMethod == "POST" && $0.url?.path.hasSuffix("/messages") == true }.count == 1)
    }
}

extension ConversationTests {
    @Test func chatStreamLossIsSeparateFromTheLeaseAndService() async throws {
        let (model, base, _, token) = try setup(); defer { try? FileManager.default.removeItem(at: token) }
        model.streamDisconnected()
        #expect(model.connection == .connected && model.chatBanner == nil && model.chatFooter != nil)
        model.isReadOnly = true
        model.leaseStatus = "只读"
        #expect(!model.canType && !model.canSend && model.chatBanner == .lease)
        await model.checkLease("s1")
        let paths = await base.requests.map { $0.url?.path }
        #expect(paths == ["/v1/sessions/s1/lease"])
        #expect(ChatMessage.phase("interrupted", elapsed: "用时 2 秒") == "已停止 · 用时 2 秒")
    }
}

private actor DecisionCardProof: HumanProofProviding {
    var calls: [String] = []
    private var failure: HumanProofError?
    private var gate: (started: TestLatch, release: TestLatch)?

    func failWith(_ error: HumanProofError?) { failure = error }
    func hold(started: TestLatch, release: TestLatch) { gate = (started, release) }

    func answer(decisionID: String, answer: String) async throws -> String {
        calls.append("answer:\(decisionID):\(answer)")
        if let gate {
            self.gate = nil
            gate.started.open()
            try await gate.release.wait()
        }
        if let failure { throw failure }
        return String(repeating: "p", count: 32)
    }

    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String {
        throw HumanProofError.rejected
    }
}

private actor DecisionCardService: APITransport {
    private var reply: Data
    private var readback: Data
    private var gates: [String: (started: TestLatch, release: TestLatch)] = [:]
    var requests: [URLRequest] = []

    init(reply: Data, readback: Data) {
        self.reply = reply
        self.readback = readback
    }

    func setReply(_ reply: Data) { self.reply = reply }
    func setReadback(_ readback: Data) { self.readback = readback }
    func hold(_ path: String, started: TestLatch, release: TestLatch) { gates[path] = (started, release) }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let url = try #require(request.url)
        if let gate = gates.removeValue(forKey: url.path) {
            gate.started.open()
            try await gate.release.wait()
        }
        let payload: Data
        switch url.path {
        case "/v1/decisions": payload = readback
        case "/v1/decisions/d1/answer": payload = reply
        default: throw URLError(.badServerResponse)
        }
        return (payload, try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)))
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw APIClientError.invalidRequest
    }
}

@MainActor struct DecisionCardTests {
    @Test(arguments: ["wrong-id", "wrong-answer"])
    func aMismatchedReceiptReadsBackBeforeUnlocking(_ mismatch: String) async throws {
        var receipt = decision(mismatch == "wrong-id" ? "another" : "d1", state: "answered")
        if mismatch == "wrong-answer" { receipt["answer"] = "否" }
        let transport = try DecisionCardService(reply: JSONSerialization.data(withJSONObject: receipt),
                                                readback: JSONSerialization.data(withJSONObject: [
                                                    "items": [decision()], "next_after": NSNull()
                                                ]))
        let (model, proof, fixture) = try makeDecisionModel(transport)
        defer { try? FileManager.default.removeItem(at: fixture) }
        model.choose("是", for: "d1")
        await model.answer(model.decisions[0], option: "是")
        #expect(model.openDecisions.map(\.id) == ["d1"])
        #expect(model.answerUnconfirmed("d1") && model.answerMessage("d1") == "没确认答复送到")
        model.choose("否", for: "d1")
        #expect(model.choice(for: "d1") == "是")
        let requests = await transport.requests
        #expect(requests.compactMap { $0.url?.path } == ["/v1/decisions/d1/answer", "/v1/decisions"])
        #expect(await proof.calls == ["answer:d1:是"])
    }

    @Test func onlyExplicitOpeningWithOneCompleteDecisionShowsAChatCard() async throws {
        let service = DecisionCardService(reply: Data(), readback: Data())
        let (model, proof, fixture) = try makeDecisionModel(service)
        defer { try? FileManager.default.removeItem(at: fixture) }
        #expect(!model.openDecisionFromChat() && model.expandedDecision == nil)
        readSnapshot([], into: model)
        #expect(DecisionRow.emptyLine(.open, state: model.decisionsReadState, reachable: true, waited: true) == "都定完了")
        try model.apply(streamEvent(2, "decision.created", decision()))
        #expect(model.timeline.isEmpty && model.expandedDecision == nil)
        #expect(model.openDecisionFromChat() && model.expandedDecision?.id == "d1")
        // Pressing again closes the drawer (U-13).
        #expect(!model.openDecisionFromChat() && model.expandedDecision == nil)
        #expect(model.openDecisionFromChat() && model.expandedDecision?.id == "d1")
        model.choose("否", for: "d1")
        model.closeExpandedDecision()
        #expect(model.expandedDecision == nil && model.choice(for: "d1") == "否")
        try model.apply(streamEvent(3, "decision.created", decision("d2")))
        #expect(!model.openDecisionFromChat())
        readSnapshot([model.decisions[0]], into: model, high: 4, unreadable: 1)
        #expect(model.pendingDecisionCount == nil && !model.openDecisionFromChat())
        #expect(DecisionRow.emptyLine(.open, state: model.decisionsReadState, reachable: true, waited: true) == nil)
        #expect(await proof.calls.isEmpty)
        #expect(await service.requests.isEmpty)
    }

    @Test func arrowsAndRowsChangeOnlyTheChoiceAndShortenTheButtonWhenNeeded() async throws {
        let service = DecisionCardService(reply: Data(), readback: Data())
        let (model, proof, fixture) = try makeDecisionModel(service)
        defer { try? FileManager.default.removeItem(at: fixture) }
        let open = try #require(model.decisions.first)
        #expect(model.choice(for: open.id) == nil && DecisionRow.outlinesRecommend(open.recommend, in: open))
        #expect(DecisionRow.submission(open, choice: nil, phase: .ready, inChat: true) ==
                .init(title: "先选一项", action: nil))
        #expect(DecisionRow.submission(open, choice: nil, phase: .ready, inChat: false) ==
                .init(title: "先选一项", action: nil))
        let down = try #require(DecisionRow.nextOption(for: .downArrow, from: 0, count: open.options.count))
        model.choose(open.options[down], for: open.id)
        #expect(model.choice(for: open.id) == "否")
        let up = try #require(DecisionRow.nextOption(for: .upArrow, from: down, count: open.options.count))
        model.choose(open.options[up], for: open.id)
        #expect(model.choice(for: open.id) == "是")
        #expect(DecisionRow.nextOption(for: KeyEquivalent("x"), from: up, count: open.options.count) == nil)
        #expect(DecisionRow.submission(open, choice: model.choice(for: open.id), phase: .ready, inChat: true) ==
                .init(title: "按「是」办", action: .confirm("是")))
        for option in ["第一行\n第二行", String(repeating: "一", count: 13)] {
            let long = try card("问题", options: [option, "否"])
            #expect(DecisionRow.submission(long, choice: option, phase: .ready, inChat: true) ==
                    .init(title: "按这个办", action: .confirm(option)))
        }
        #expect(await proof.calls.isEmpty)
        #expect(await service.requests.isEmpty)
    }

    @Test func waitingForProofAndSubmittingLockOnlyThatCard() async throws {
        let service = try DecisionCardService(reply: JSONSerialization.data(withJSONObject: decision(state: "answered")),
                                              readback: Data())
        let (model, proof, fixture) = try makeDecisionModel(service)
        defer { try? FileManager.default.removeItem(at: fixture) }
        let open = model.decisions[0]
        model.decisions.append(try decoded(AnpaiAPI.Decision.self, decision("d2")))
        let proofStarted = TestLatch(), proofRelease = TestLatch()
        let writeStarted = TestLatch(), writeRelease = TestLatch()
        await proof.hold(started: proofStarted, release: proofRelease)
        await service.hold("/v1/decisions/d1/answer", started: writeStarted, release: writeRelease)
        let answering = Task { await model.answer(open, option: "是") }
        defer { proofRelease.open(); writeRelease.open(); answering.cancel() }
        try await proofStarted.wait()
        #expect(model.answerPhase(for: "d1") == .confirming && model.answerPhase(for: "d2") == .ready)
        #expect(DecisionRow.submission(open, choice: "是", phase: .confirming, inChat: true) ==
                .init(title: "等待在 Mac 上确认…", action: nil))
        model.choose("否", for: "d1")
        model.choose("否", for: "d2")
        await model.answer(open, option: "否")
        #expect(model.choice(for: "d1") == "是" && model.choice(for: "d2") == "否")
        #expect(await proof.calls == ["answer:d1:是"])
        #expect(await service.requests.isEmpty)
        proofRelease.open()
        try await writeStarted.wait()
        #expect(model.answerPhase(for: "d1") == .submitting)
        #expect(DecisionRow.submission(open, choice: "是", phase: .submitting, inChat: true) ==
                .init(title: "正在提交答复…", action: nil))
        await model.answer(open, option: "否")
        writeRelease.open()
        try await BoundedWait.until("answer receipt") { await answering.value }
        #expect(await service.requests.count == 1)
        #expect(await proof.calls == ["answer:d1:是"])
        #expect(model.decisions[0].state == "answered" && model.choice(for: "d2") == "否")
    }

    @Test func aProofTimeoutAllowsAChangedChoiceButIdentityMismatchCannotRetryTheWrite() async throws {
        var receipt = decision(state: "answered"); receipt["answer"] = "否"
        let service = try DecisionCardService(reply: JSONSerialization.data(withJSONObject: receipt), readback: Data())
        let (model, proof, fixture) = try makeDecisionModel(service)
        defer { try? FileManager.default.removeItem(at: fixture) }
        let open = model.decisions[0]
        await proof.failWith(.identityMismatch)
        await model.answer(open, option: "是")
        await model.retryAnswer(open.id)
        #expect(model.answerMessage(open.id)?.contains("正式签名") == true)
        #expect(await proof.calls == ["answer:d1:是"])
        #expect(await service.requests.isEmpty)
        await proof.failWith(.expired)
        await model.answer(open, option: "是")
        await model.retryAnswer(open.id)
        #expect(model.answerPhase(for: open.id) == .needsConfirmation && model.answerMessage(open.id) == "确认超时了")
        #expect(await proof.calls == ["answer:d1:是", "answer:d1:是"])
        #expect(await service.requests.isEmpty)
        model.choose("否", for: open.id)
        #expect(model.choice(for: open.id) == "否" && model.answerPhase(for: open.id) == .ready)
        await proof.failWith(nil)
        await model.answer(open, option: "否")
        #expect(await proof.calls.last == "answer:d1:否")
        #expect(await service.requests.count == 1)
        #expect(model.decisions[0].answer == "否")
    }

    @Test func partialReadKeepsThePickAndCompleteReadAcceptsAnAnswerFromElsewhere() async throws {
        var elsewhere = decision(state: "answered")
        elsewhere["answer"] = "否"; elsewhere["answered_via"] = "web_passkey"
        let service = try DecisionCardService(reply: JSONSerialization.data(withJSONObject: decision("other", state: "answered")),
                                              readback: page([elsewhere, [:]]))
        let (model, proof, fixture) = try makeDecisionModel(service)
        defer { try? FileManager.default.removeItem(at: fixture) }
        let open = model.decisions[0]
        readSnapshot([open], into: model)
        #expect(model.openDecisionFromChat())
        let checking = TestLatch(), release = TestLatch()
        await service.hold("/v1/decisions", started: checking, release: release)
        let answering = Task { await model.answer(open, option: "是") }
        defer { release.open(); answering.cancel() }
        try await checking.wait()
        #expect(model.answerPhase(for: "d1") == .checking && model.pendingDecisionCount == nil)
        #expect(DecisionRow.emptyLine(.open, state: model.decisionsReadState, reachable: true, waited: true) == nil)
        release.open()
        try await BoundedWait.until("partial decision read") { await answering.value }
        #expect(model.decisions[0] == open && model.answerPhase(for: "d1") == .unconfirmed)
        #expect(DecisionRow.submission(open, choice: model.choice(for: "d1"), phase: .unconfirmed, inChat: true) ==
                .init(title: "再试一次", action: .retry))
        await service.setReadback(try page([elsewhere, decision("d2")]))
        let retryChecking = TestLatch(), retryRelease = TestLatch()
        await service.hold("/v1/decisions", started: retryChecking, release: retryRelease)
        let retry = Task { await model.retryAnswer("d1") }
        defer { retryRelease.open(); retry.cancel() }
        try await retryChecking.wait()
        readSnapshot([open], into: model, high: 2)
        retryRelease.open()
        try await BoundedWait.until("complete decision read") { await retry.value }
        #expect(model.expandedDecision?.answer == "否" && model.pendingDecisionCount == 1)
        #expect(model.openDecisions.map(\.id) == ["d2"])
        #expect(DecisionRow.answerSource(model.decisions[0]) == "在网页上确认")
        #expect(await service.requests.count { $0.httpMethod == "POST" } == 1)
        #expect(await proof.calls == ["answer:d1:是"])
    }

    @Test func retryUsesTheOriginalBodyAndKey() async throws {
        let service = try DecisionCardService(reply: JSONSerialization.data(withJSONObject: decision("other", state: "answered")),
                                              readback: page([decision()]))
        let (model, proof, fixture) = try makeDecisionModel(service)
        defer { try? FileManager.default.removeItem(at: fixture) }
        await model.answer(model.decisions[0], option: "是")
        model.choose("否", for: "d1")
        await service.setReply(try JSONSerialization.data(withJSONObject: decision(state: "answered")))
        await model.retryAnswer("d1")
        let writes = await service.requests.filter { $0.httpMethod == "POST" }
        try #require(writes.count == 2)
        #expect(writes[0].value(forHTTPHeaderField: "Idempotency-Key") == writes[1].value(forHTTPHeaderField: "Idempotency-Key"))
        #expect(writes[0].httpBody == writes[1].httpBody && model.decisions[0].state == "answered")
        #expect(await proof.calls == ["answer:d1:是"])
    }

    @Test func aNoticeSubmitsTheOriginalValueAndCompletedCardsShowOnlyKnownConfirmationSources() async throws {
        let notice = try card("通知", options: ["稍后处理"])
        let service = DecisionCardService(reply: Data(), readback: Data())
        let (model, proof, fixture) = try makeDecisionModel(service)
        defer { try? FileManager.default.removeItem(at: fixture) }
        model.decisions = [notice]
        let submission = DecisionRow.submission(notice, choice: nil, phase: .ready, inChat: true)
        #expect(submission == .init(title: "知道了", action: .confirm("稍后处理")))
        if case .confirm(let raw) = submission.action { await model.answer(notice, option: raw) }
        #expect(await proof.calls == ["answer:d1:稍后处理"])
        let post = await service.requests.first { $0.httpMethod == "POST" }
        let postedBody = try #require(post?.httpBody)
        #expect(try JSONDecoder().decode(AnpaiAPI.AnswerInput.self, from: postedBody).answer == "稍后处理")

        #expect(DecisionRow.evidence(try card("标题\n\t\n\u{1B}[33m")) == nil)
        let context = "问题\n\n原文 [已打码]\n\u{1B}[33m下一行"
        #expect(DecisionRow.evidence(try card(context)) == "原文 ［已打码］\n下一行")
        #expect(DecisionRow.evidence(try card("问题\r\n第一行\r\n第二行")) == "第一行\n第二行")
        let action = try card(context, options: ["批准", "拒绝"], recommend: "拒绝",
                              action: ["target": ["kind": "core"], "action": "fixture", "arguments": [:]])
        #expect(DecisionRow.evidence(action) == "原文 ［已打码］\n下一行")
        #expect(!DecisionRow.outlinesRecommend("拒绝", in: action))
        let expired = try card(context, state: "expired", answer: "是", via: "mac_signed")
        #expect(DecisionRow.answerSource(expired) == "在 Mac 上确认" && DecisionRow.status(expired) == "已过期")
        #expect(DecisionRow.evidence(expired) == "原文 ［已打码］\n下一行" && expired.options == ["是", "否"])
        #expect(DecisionRow.answerSource(try card(context, state: "answered", answer: "是", via: "new_source")) == nil)
        #expect(DecisionRow.answerSource(try card(context, state: "answered", answer: "是")) == nil)
        #expect(DecisionRow.status(try card(context, state: "executed", answer: "是", via: "mac_signed")) == "已执行")
    }

    @Test func sidebarPreviewShowsLatestLineForMultilineReplies() throws {
        // R2-01: Multi-line progress replies show the latest meaningful line, not line 1.
        #expect(DecisionRow.lastLine("第 1 行：开始\n第 2 行：继续\n第 200 行：最新进展\n\n---\n```")?.text == "第 200 行：最新进展")
        #expect(DecisionRow.lastLine("### 宽表需横排。第二句。")?.text == "宽表需横排。第二句。")
    }

    @Test func decisionMetadataReportsAskerProjectAndTime() throws {
        let (model, _, _, file) = try setup()
        defer { try? FileManager.default.removeItem(at: file) }
        let lead = try #require(model.selectedBot)
        let plain = try card("先做哪一个？", options: ["A", "B"], recommend: "A")
        let fallbackMeta = DecisionRow.meta(for: plain, bots: [lead], events: [], createdAt: [:], projectName: "安排")
        #expect(fallbackMeta.asker == DisplayText.clean(lead.name))
        #expect(fallbackMeta.project == "安排")
        #expect(fallbackMeta.time == "此前提出")

        let liveMeta = DecisionRow.meta(for: plain, bots: [lead], events: [],
                                        createdAt: [plain.id: "2026-12-17T07:30:00Z"], projectName: nil)
        #expect(liveMeta.project == "全部对话")
        #expect(liveMeta.time != "此前提出")

        let eventJSON = try JSONSerialization.data(withJSONObject: [
            "id": "e1", "source": "dingtalk", "sender_id": "u1",
            "raw_ref": ["path": "a", "sha256": String(repeating: "a", count: 64)],
            "dedupe_key": "k1", "trust": "external", "triage": NSNull(), "route": NSNull(),
            "received_at": "2026-12-17T06:00:00Z",
            "links": [["bot_id": lead.id, "decision_id": plain.id]]
        ])
        let event = try JSONDecoder().decode(AnpaiAPI.Event.self, from: eventJSON)
        let linkedMeta = DecisionRow.meta(for: plain, bots: [lead], events: [event], createdAt: [:], projectName: "周报")
        #expect(linkedMeta.asker == DisplayText.clean(lead.name))
        #expect(linkedMeta.project == "周报")
        #expect(linkedMeta.time != "此前提出")
    }

    @Test func turnDurationIsRecordedFromTurnStatusAndEvents() throws {
        // U-16: duration_ms flows from SessionTurn and TurnEvent into Turn.durationMS.
        let (model, _, _, file) = try setup()
        defer { try? FileManager.default.removeItem(at: file) }
        model.applyTurnState(session: "s1", turn: "t1", state: "succeeded", durationMS: 72_400)
        #expect(model.turns.first(where: { $0.id == "t1" })?.durationMS == 72_400)
        #expect(formatTurnDuration(model.turns.first(where: { $0.id == "t1" })?.durationMS) == "1 分 12 秒")

        let doneEvent = try JSONDecoder().decode(AnpaiAPI.StreamEvent.self, from: JSONSerialization.data(withJSONObject: [
            "version": 1, "epoch": "e1", "seq": 10, "type": "session.turn_event",
            "data": ["session_id": "s1", "turn_id": "t2", "kind": "done", "late": false, "payload": [:],
                     "duration_ms": 4_250, "duration_source": "service"]
        ]))
        model.apply(.event(doneEvent))
        #expect(model.turns.first(where: { $0.id == "t2" })?.durationMS == 4_250)
    }

    @Test(arguments: ["succeeded", "failed", "interrupted"])
    func decisionNoticeReplyConfirmsMarkdown(state: String) throws {
        // Simulates a local owner decision-answer notice ("待收答复\nDecision-ID: d1") paired with a handoff reply.
        let targetSession = AnpaiAPI.Session(
            id: "s1", bot_id: "bot", bot_version: 1, cli: "fake", cli_session_id: "native",
            state: "idle", origin: "human", workdir: "fixture", started_at: "2026-12-30T00:00:00Z"
        )
        let noticeRef = AnpaiAPI.Ref(path: "content/a", sha256: String(repeating: "a", count: 64))
        let replyRef = AnpaiAPI.Ref(path: "content/b", sha256: String(repeating: "b", count: 64))
        let notice = AnpaiAPI.SessionMessage(
            seq: 1, session_id: "s1", created_at: "2026-12-30T00:00:00Z",
            message: .init(mid: "n1", thread: "s1", to: "bot", kind: "notice",
                           body_ref: noticeRef, from: "local", trust: "owner", hop: 0),
            turn_id: "t-decision"
        )
        let reply = AnpaiAPI.SessionMessage(
            seq: 2, session_id: "s1", created_at: "2026-12-30T00:00:01Z",
            message: .init(mid: "r1", thread: "s1", to: "local", kind: "handoff",
                           body_ref: replyRef, from: "bot", trust: "owner", hop: 0),
            turn_id: "t-decision"
        )
        let status = AnpaiAPI.SessionTurn(id: "t-decision", session_id: "s1", state: state, started_at: "2026-12-30T00:00:00Z")
        let turn = ConversationModel.Turn(id: "t-decision", sessionID: "s1", state: state, inputMID: "n1", kind: .conversation)

        let confirmed = ConversationModel.confirmedReplies(
            [notice, reply], sessions: [targetSession], statuses: [status], turns: [turn], excluded: []
        )
        #expect(confirmed == ["r1"])

        var row = ConversationModel.History(
            id: "r1", text: "**已签答**\n- 执行 `pytest` 通过", outgoing: false, turnID: "t-decision", source: reply
        )
        row.applyReceipt(confirmed)
        #expect(row.confirmedReply)
        let rich = try #require(row.richText)
        #expect(rich.blocks == [
            .paragraph([.bold("已签答")]),
            .item("•", [.text("执行 "), .code("pytest"), .text(" 通过")]),
        ])
    }

    @Test func untrustedOrIndirectDecisionNoticeReplyStaysPlain() {
        let baseSession = AnpaiAPI.Session(
            id: "s1", bot_id: "bot", bot_version: 1, cli: "fake", cli_session_id: "native",
            state: "idle", origin: "human", workdir: "fixture", started_at: "2026-12-30T00:00:00Z"
        )
        let noticeRef = AnpaiAPI.Ref(path: "content/a", sha256: String(repeating: "a", count: 64))
        let replyRef = AnpaiAPI.Ref(path: "content/b", sha256: String(repeating: "b", count: 64))
        let baseNotice = AnpaiAPI.SessionMessage(
            seq: 1, session_id: "s1", created_at: "2026-12-30T00:00:00Z",
            message: .init(mid: "n1", thread: "s1", to: "bot", kind: "notice",
                           body_ref: noticeRef, from: "local", trust: "owner", hop: 0),
            turn_id: "t-decision"
        )
        let reply = AnpaiAPI.SessionMessage(
            seq: 2, session_id: "s1", created_at: "2026-12-30T00:00:01Z",
            message: .init(mid: "r1", thread: "s1", to: "local", kind: "handoff",
                           body_ref: replyRef, from: "bot", trust: "owner", hop: 0),
            turn_id: "t-decision"
        )
        let status = AnpaiAPI.SessionTurn(id: "t-decision", session_id: "s1", state: "succeeded", started_at: "2026-12-30T00:00:00Z")
        let turn = ConversationModel.Turn(id: "t-decision", sessionID: "s1", state: "succeeded", inputMID: "n1", kind: .conversation)

        func expectRejected(_ notice: AnpaiAPI.SessionMessage, session: AnpaiAPI.Session = baseSession) {
            let confirmed = ConversationModel.confirmedReplies(
                [notice, reply], sessions: [session], statuses: [status], turns: [turn], excluded: []
            )
            #expect(confirmed.isEmpty)
            var row = ConversationModel.History(
                id: "r1", text: "**不应渲染** `code`", outgoing: false, turnID: "t-decision", source: reply
            )
            row.applyReceipt(confirmed)
            #expect(!row.confirmedReply && row.richText == nil)
        }

        for trust in ["external", "colleague", "unknown", ""] {
            var bad = baseNotice
            bad.message.trust = trust
            expectRejected(bad)
        }
        var hopped = baseNotice
        hopped.message.hop = 1
        expectRejected(hopped)
        for sender in ["other", "bot", ""] {
            var bad = baseNotice
            bad.message.from = sender
            expectRejected(bad)
        }
        for origin in ["event", "dispatch", "unknown"] {
            var badSession = baseSession
            badSession.origin = origin
            expectRejected(baseNotice, session: badSession)
        }
    }

    @Test func historyReloadClassifiesOwnerNoticeForMarkdown() async throws {
        func reload(trust: String, hop: Int) async throws -> (ConversationModel, URL) {
            let (model, transport, _, token) = try setup()
            let notice: [String: Any] = [
                "mid": "n1", "thread": "s1", "from": "local", "to": "bot", "kind": "notice",
                "body_ref": ref("c"), "trust": trust, "hop": hop,
            ]
            let reply: [String: Any] = [
                "mid": "r1", "thread": "s1", "from": "bot", "to": "local", "kind": "handoff",
                "body_ref": ref("d"), "trust": "owner", "hop": 0,
            ]
            await transport.configureHistory(
                [
                    ["seq": 1, "session_id": "s1", "created_at": "2026-12-30T00:00:00Z",
                     "turn_id": "t-decision", "message": notice],
                    ["seq": 2, "session_id": "s1", "created_at": "2026-12-30T00:00:01Z",
                     "turn_id": "t-decision", "message": reply],
                ],
                turnStates: ["t-decision": "succeeded"],
                bodies: [
                    String(repeating: "c", count: 64): ("content/c", "待收答复\nDecision-ID: d1"),
                    String(repeating: "d", count: 64): ("content/d", "**已签答**\n- 执行 `pytest` 通过"),
                ]
            )
            #expect(await model.loadHistory("s1"))
            return (model, token)
        }

        let (model, token) = try await reload(trust: "owner", hop: 0)
        #expect(model.currentTurns.first { $0.id == "t-decision" }?.kind == .conversation)
        #expect(model.history.first { $0.id == "r1" }?.richText != nil)
        try? FileManager.default.removeItem(at: token)

        for (trust, hop) in [("external", 0), ("owner", 1)] {
            let (unconfirmed, token) = try await reload(trust: trust, hop: hop)
            #expect(unconfirmed.currentTurns.first { $0.id == "t-decision" }?.kind == .unknown)
            #expect(unconfirmed.history.first { $0.id == "r1" }?.richText == nil)
            try? FileManager.default.removeItem(at: token)
        }
    }

    @Test func coldStartEmptyBotsDoesNotFabricateFakeLeadRow() throws {
        // U-15: Before first snapshot arrives, roster does not show a fake lead-main button.
        let service = DecisionCardService(reply: Data(), readback: Data())
        let (model, _, fixture) = try makeDecisionModel(service)
        defer { try? FileManager.default.removeItem(at: fixture) }
        model.bots = []
        let preferences = ShellPreferences(defaults: nil)
        let state = ShellState(preferences: preferences)
        let store = ProjectStore(snapshot: .fixture)
        let list = ConversationList(store: store, preferences: preferences, state: state, model: model,
                                    decisionsShown: .constant(false), eventsShown: .constant(false),
                                    railWidth: Metrics.rail)
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: list)
        host.frame = NSRect(x: 0, y: 0, width: 260, height: 600)
        host.layoutSubtreeIfNeeded()
        func ids(_ root: Any) -> [String] {
            var found: [String] = []
            func walk(_ el: Any, _ depth: Int) {
                guard depth < 60 else { return }
                let obj = el as AnyObject
                if let id = obj.accessibilityIdentifier?(), !id.isEmpty { found.append(id) }
                for child in (obj.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
            }
            walk(root, 0)
            return found
        }
        #expect(!ids(host).contains("lead-main"))
    }

    private func page(_ items: [[String: Any]]) throws -> Data {
        try JSONSerialization.data(withJSONObject: ["items": items, "next_after": NSNull()])
    }

    private func readSnapshot(_ decisions: [AnpaiAPI.Decision], into model: ConversationModel,
                              high: Int = 1, unreadable: Int = 0) {
        var snapshot = AnpaiAPI.Snapshot(epoch: "e", high_watermark: high,
                                         objects: .init(bots: [], sessions: [], tasks: [], decisions: decisions, events: nil))
        snapshot.unreadableDecisions = unreadable
        snapshot.unreadableRows = unreadable
        model.apply(.snapshot(snapshot))
    }

    private func makeDecisionModel(_ transport: DecisionCardService) throws -> (ConversationModel, DecisionCardProof, URL) {
        let fixture = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-only".utf8).write(to: fixture)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: fixture.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: fixture, transport: transport)
        let proof = DecisionCardProof()
        let model = ConversationModel(client: client, proof: proof)
        model.decisions = [try decoded(AnpaiAPI.Decision.self, decision())]
        return (model, proof, fixture)
    }
}
