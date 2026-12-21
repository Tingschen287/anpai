import Foundation
import Testing
@testable import AnpaiShell

private let root = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
    .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
private let rawHash = String(repeating: "a", count: 64)
private let draftHash = String(repeating: "b", count: 64)

private func json(_ value: Any) throws -> Data { try JSONSerialization.data(withJSONObject: value) }
private func decode<T: Decodable>(_ type: T.Type, _ value: Any) throws -> T {
    try JSONDecoder().decode(type, from: json(value))
}
private func token() throws -> URL {
    let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try Data("fixture-only".utf8).write(to: file)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
    return file
}
private func event(_ id: String, status: String = "pending", route: String? = nil, links: [[String: String]] = []) -> [String: Any] {
    ["id": id, "source": "synthetic", "sender_id": "sender", "raw_ref": ["path": "fixture/raw", "sha256": rawHash],
     "dedupe_key": id, "trust": "external", "triage": ["category": "message", "urgency": "normal", "summary": "summary \(id)"],
     "route": route as Any? ?? NSNull(), "received_at": "2026-11-10T00:00:00Z",
     "processing": ["stage": "routed", "status": status], "links": links]
}
private func action(_ id: String, eventID: String? = "e1", draft: Bool = false) -> [String: Any] {
    var value: [String: Any] = ["id": id, "target": ["kind": "plugin", "plugin_id": "synthetic"], "action": "draft",
        "arguments": [:], "effect": "external", "outcome": "allow", "status": "shadowed", "shadow": true,
        "executed": false, "output_ref": draft ? ["path": "fixture/draft", "sha256": draftHash] : NSNull(),
        "decision_id": NSNull(), "created_at": "2026-11-10T00:00:00Z"]
    if let eventID { value["event_id"] = eventID }
    return value
}
private func frame(_ seq: Int, _ event: [String: Any], epoch: String = "fixture") throws -> Data {
    try json(["version": 1, "epoch": epoch, "seq": seq, "type": "event.received", "data": event])
}
private func snapshot(epoch: String = "fixture", high: Int, events: [[String: Any]]) -> [String: Any] {
    ["epoch": epoch, "high_watermark": high, "objects": ["bots": [], "sessions": [], "tasks": [], "decisions": [], "events": events]]
}
private struct StopReplay: Error {}
private final class Updates: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [APIStream.Update] = []
    func add(_ update: APIStream.Update) { lock.lock(); defer { lock.unlock() }; values.append(update) }
    func all() -> [APIStream.Update] { lock.lock(); defer { lock.unlock() }; return values }
}
private actor FixtureSocket: APIEventSocket {
    var frames: [Data]
    init(_ frames: [Data]) { self.frames = frames }
    func receive() async throws -> Data {
        guard !frames.isEmpty else { throw URLError(.networkConnectionLost) }
        return frames.removeFirst()
    }
    nonisolated func close() {}
}
private actor Replay: APITransport {
    let expired: Bool
    var connections = 0
    var requests: [URLRequest] = []
    init(expired: Bool = false) { self.expired = expired }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let query = Dictionary(uniqueKeysWithValues: (URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems ?? []).map { ($0.name, $0.value ?? "") })
        var status = 200
        var result: Any
        if request.url!.path == "/v1/snapshot" {
            result = expired ? snapshot(high: 6, events: [event("e1", status: "recovered", route: "wake"), event("e2", status: "limited", route: "list")])
                             : snapshot(high: 1, events: [event("e1")])
        } else if query["epoch"] == "old" {
            status = 410; result = ["error": ["code": "CURSOR_EXPIRED"]]
        } else {
            let after = Int(query["after"] ?? "0")!
            var frames: [[String: Any]] = []
            var next: Int?
            if !expired && connections == 1 && after == 2 {
                frames = [try object(3, event("e2", status: "limited", route: "list"))]; next = 3
            } else if !expired && connections == 1 && after == 3 {
                frames = [try object(4, event("e1", status: "recovered", route: "wake", links: [["bot_id": "bot", "session_id": "session"]]))]
            } else if !expired && connections == 2 && after == 4 {
                frames = [try object(5, event("e2", status: "failed", route: "list")), try object(6, event("e2", status: "limited", route: "list"))]
            }
            result = ["items": frames, "next_after": next as Any? ?? NSNull()]
        }
        return (try json(result), HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
    }
    private func object(_ seq: Int, _ value: [String: Any]) throws -> [String: Any] {
        try JSONSerialization.jsonObject(with: frame(seq, value)) as! [String: Any]
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        requests.append(request); connections += 1
        if expired { return FixtureSocket([try frame(7, event("e1"))]) }
        if connections == 1 { return FixtureSocket([try frame(2, event("e1", status: "processing")), try frame(2, event("e1", status: "processing"))]) }
        return FixtureSocket([try frame(4, event("e1", status: "recovered", route: "wake")), try frame(6, event("e2", status: "limited", route: "list")), try frame(7, event("e1"))])
    }
}
private actor DetailTransport: APITransport {
    var brokenActions = false
    func breakActions() { brokenActions = true }
    var requests: [URLRequest] = []
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let url = request.url!
        let query = Dictionary(uniqueKeysWithValues: (URLComponents(url: url, resolvingAgainstBaseURL: false)?.queryItems ?? []).map { ($0.name, $0.value ?? "") })
        let value: Any
        switch url.path {
        case "/v1/action-invocations":
            if query["event_id"] != "e1" { throw APIClientError.invalidRequest }
            if brokenActions, query["after"] == "0" {
                value = ["items": [action("a1", draft: true), [:], action("other", eventID: "e2")], "next_after": 2]
                break
            }
            value = query["after"] == "0" ? ["items": [action("a1", draft: true)], "next_after": 2]
                                             : ["items": [action("a3")], "next_after": NSNull()]
        case "/v1/actions/a2": value = action("a2", eventID: nil)
        case "/v1/content/\(rawHash)": value = ["body_ref": ["path": "fixture/raw", "sha256": rawHash], "media_type": "text/plain", "text": "<script>raw</script>"]
        case "/v1/content/\(draftHash)": value = ["body_ref": ["path": "fixture/draft", "sha256": draftHash], "media_type": "text/plain", "text": "draft password=synthetic-secret"]
        default: throw APIClientError.invalidRequest
        }
        return (try json(value), HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}
private actor RacingTransport: APITransport {
    var firstResponse: CheckedContinuation<Void, Never>?
    private var firstResponseReleased = false
    private struct FirstResponseWaiter { let id: UUID; let continuation: CheckedContinuation<Void, Never> }
    private var firstResponseWaiter: FirstResponseWaiter?
    /// Resumes once the first raw response is parked. Bounded: a response that never comes is reported
    /// after a minute instead of holding the run.
    func waitForFirstResponse() async throws {
        try await BoundedWait.until("the first raw response to be parked") { await self.parkUntilFirstResponse() }
    }
    private func parkUntilFirstResponse() async {
        let id = UUID()
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                guard !Task.isCancelled else { continuation.resume(); return }
                if firstResponse != nil { continuation.resume() }
                else { firstResponseWaiter = FirstResponseWaiter(id: id, continuation: continuation) }
            }
        } onCancel: {
            Task { await self.cancelFirstResponseWait(id: id) }
        }
    }
    private func cancelFirstResponseWait(id: UUID) {
        guard let waiter = firstResponseWaiter, waiter.id == id else { return }
        firstResponseWaiter = nil
        waiter.continuation.resume()
    }
    /// Lets the parked first reply through, and remembers that. A first reply that arrives afterwards, which is
    /// what a first wait ended before the reply was parked leaves behind, is served at once instead of being
    /// parked with nobody left to release it.
    func releaseFirstResponse() {
        firstResponseReleased = true
        firstResponse?.resume(); firstResponse = nil
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = request.url!
        let result: Any
        if url.path == "/v1/action-invocations" { result = ["items": [], "next_after": NSNull()] }
        else {
            let first = url.lastPathComponent == rawHash
            if first && !firstResponseReleased {
                await withCheckedContinuation { continuation in
                    firstResponse = continuation
                    firstResponseWaiter?.continuation.resume(); firstResponseWaiter = nil
                }
            }
            result = ["body_ref": ["path": first ? "fixture/raw" : "fixture/second", "sha256": url.lastPathComponent],
                      "media_type": "text/plain", "text": first ? "first" : "second"]
        }
        return (try json(result), HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}

private actor TriageRetryTransport: APITransport {
    let queued: Data
    private(set) var requests: [URLRequest] = []
    init(queued: Data) { self.queued = queued }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        if requests.count == 1 { throw URLError(.networkConnectionLost) }
        return (queued, HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}

private actor ScriptedRetryTransport: APITransport {
    enum Outcome: Sendable {
        case networkError
        case invalidRequest
        case remoteError(Int, String)
        case success(Data)
    }
    private var outcomes: [Outcome]
    private(set) var requests: [URLRequest] = []
    init(_ outcomes: [Outcome]) { self.outcomes = outcomes }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let next = outcomes.removeFirst()
        switch next {
        case .networkError:
            throw URLError(.networkConnectionLost)
        case .invalidRequest:
            throw APIClientError.invalidRequest
        case .remoteError(let status, let code):
            let payload = try json(["error": ["code": code, "message": code, "request_id": "req-1"]])
            return (payload, HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
        case .success(let data):
            return (data, HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
        }
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}

private actor ParkedRetryTransport: APITransport {
    enum Resolution: Sendable {
        case timeout
        case success(Data)
    }
    private var parked: CheckedContinuation<Resolution, Never>?
    private var waiter: (id: UUID, continuation: CheckedContinuation<Void, Never>)?
    private var pendingResolution: Resolution?
    private(set) var requests: [URLRequest] = []

    func waitUntilParked() async throws {
        try await BoundedWait.until("retry request to be parked") { await self.parkedWait() }
    }
    private func parkedWait() async {
        let id = UUID()
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                if Task.isCancelled || parked != nil {
                    continuation.resume()
                } else {
                    waiter = (id, continuation)
                }
            }
        } onCancel: {
            Task { await self.cancelWaiter(id: id) }
        }
    }
    private func cancelWaiter(id: UUID) {
        guard waiter?.id == id else { return }
        let current = waiter?.continuation
        waiter = nil
        current?.resume()
    }
    func resolveNext(_ resolution: Resolution) {
        if let continuation = parked {
            parked = nil
            continuation.resume(returning: resolution)
        } else {
            pendingResolution = resolution
        }
    }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let resolution: Resolution
        if let queued = pendingResolution {
            pendingResolution = nil
            resolution = queued
        } else {
            resolution = await withCheckedContinuation { continuation in
                parked = continuation
                let current = waiter?.continuation
                waiter = nil
                current?.resume()
            }
        }
        switch resolution {
        case .timeout:
            throw URLError(.timedOut)
        case .success(let data):
            return (data, HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
        }
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}

private actor ParkedRefreshTransport: APITransport {
    private var parkActions = false
    private var actionPayload: Data
    private var parked: CheckedContinuation<Void, Never>?
    private var waiter: (id: UUID, continuation: CheckedContinuation<Void, Never>)?

    init() throws {
        actionPayload = try json(["items": [action("a1", draft: true)], "next_after": NSNull()])
    }
    func setActionsPayload(_ data: Data) {
        actionPayload = data
    }
    func armPark(nextActionsPayload data: Data) {
        parkActions = true
        actionPayload = data
    }
    func waitUntilParked() async throws {
        try await BoundedWait.until("refresh action request to be parked") { await self.parkedWait() }
    }
    private func parkedWait() async {
        let id = UUID()
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                if Task.isCancelled || parked != nil {
                    continuation.resume()
                } else {
                    waiter = (id, continuation)
                }
            }
        } onCancel: {
            Task { await self.cancelWaiter(id: id) }
        }
    }
    private func cancelWaiter(id: UUID) {
        guard waiter?.id == id else { return }
        let current = waiter?.continuation
        waiter = nil
        current?.resume()
    }
    func releaseParked() {
        parkActions = false
        parked?.resume()
        parked = nil
    }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = request.url!
        let value: Any
        switch url.path {
        case "/v1/action-invocations":
            if parkActions {
                await withCheckedContinuation { continuation in
                    parked = continuation
                    let current = waiter?.continuation
                    waiter = nil
                    current?.resume()
                }
            }
            return (actionPayload, HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
        case "/v1/content/\(rawHash)":
            value = ["body_ref": ["path": "fixture/raw", "sha256": rawHash], "media_type": "text/plain", "text": "raw-v1"]
        case "/v1/content/\(draftHash)":
            value = ["body_ref": ["path": "fixture/draft", "sha256": draftHash], "media_type": "text/plain", "text": "draft-v1"]
        default:
            let hash = url.lastPathComponent
            value = ["body_ref": ["path": "fixture/other", "sha256": hash], "media_type": "text/plain", "text": "other-raw"]
        }
        return (try json(value), HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}

struct M3EventTests {
    @MainActor @Test func anEventJumpUsesTheSameChoiceAndClosesTheChatCard() async throws {
        struct Proof: HumanProofProviding {
            func answer(decisionID: String, answer: String) async throws -> String {
                Issue.record("Opening or selecting must not ask for proof")
                throw HumanProofError.unavailable
            }

            func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String {
                throw HumanProofError.unavailable
            }
        }

        let fixture = try token()
        defer { try? FileManager.default.removeItem(at: fixture) }
        let transport = DetailTransport()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: fixture, transport: transport)
        let model = ConversationModel(client: client, proof: Proof())
        let decision = try decode(AnpaiAPI.Decision.self, [
            "id": "d1", "event_id": "e1", "context": "下一步怎么处理？", "options": ["是", "否"],
            "recommend": "是", "state": "open", "action": NSNull(), "action_approve_option": NSNull(),
            "answer": NSNull(), "answered_by": NSNull(), "answered_via": NSNull()
        ])
        let linkedEvent = try decode(AnpaiAPI.Event.self, event("e1", links: [["decision_id": "d1"]]))
        model.apply(.snapshot(.init(epoch: "fixture", high_watermark: 1,
                                    objects: .init(bots: [], sessions: [], tasks: [], decisions: [decision], events: [linkedEvent]))))
        #expect(model.openDecisionFromChat())
        model.choose("否", for: decision.id)
        model.events.select(linkedEvent.id)
        try await BoundedWait.until("related event detail") { await model.events.waitForIdle() }
        let linked = try #require(model.events.decisionIDs(model.decisions).first)
        model.focusDecisionFromEvent(linked)
        #expect(model.focusedDecisionID == decision.id && model.expandedDecision == nil)
        #expect(model.choice(for: linked) == "否")
        #expect(await transport.requests.allSatisfy { $0.httpMethod == "GET" })
    }

    @Test func eventDetailsWireManualTriageRetry() throws {
        let source = root.appendingPathComponent("mac/Sources/AnpaiShell/EventViews.swift")
        let view = try String(contentsOf: source, encoding: .utf8)
        let guardsRetry = view.contains("model.canRetry(event)")
        let invokesRetry = view.contains("await model.retry(event.id)")
        #expect(guardsRetry)
        #expect(invokesRetry)
    }

    @MainActor @Test func retriesOnlyFailedTriageAndReusesKeyAfterUnknownResponse() async throws {
        let fixtureToken = try token()
        defer { try? FileManager.default.removeItem(at: fixtureToken) }
        var failed = event("e1", status: "failed", links: [["bot_id": "bot"]])
        failed["triage"] = NSNull()
        failed["processing"] = ["stage": "received", "status": "failed", "reason": "PROCESSING_FAILED"]
        var queued = failed
        queued["processing"] = ["stage": "received", "status": "pending", "reason": "TRIAGE_RETRY_REQUESTED"]

        let transport = try TriageRetryTransport(queued: json(queued))
        let model = try EventModel(client: APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!,
                                                   tokenFile: fixtureToken, transport: transport))
        let failure = try decode(AnpaiAPI.Event.self, failed)
        let disallowed: [[String: Any]] = [
            ["id": "delivered", "links": [["bot_id": "bot", "message_id": "message"]]],
            ["id": "ambiguous", "links": [["bot_id": "bot"], ["bot_id": "other"]]],
            ["id": "unlinked", "links": []],
            ["id": "routed", "route": "wake"],
            ["id": "triaged", "triage": ["category": "notice", "urgency": "normal", "summary": "fixture"]],
            ["id": "other-failure", "processing": ["stage": "received", "status": "failed", "reason": "OTHER"]]
        ]
        let other = try disallowed.map { override in
            try decode(AnpaiAPI.Event.self, failed.merging(override) { _, new in new })
        }
        model.replace([failure] + other)
        #expect(model.canRetry(failure))
        #expect(EventModel.status(failure).0 == "失败")
        for ineligible in other {
            #expect(!model.canRetry(ineligible))
            await model.retry(ineligible.id)
        }
        let noRequests = await transport.requests.isEmpty
        #expect(noRequests)

        await model.retry(failure.id)
        #expect(model.retryFailures == [failure.id])
        await model.retry(failure.id)
        let pending = try #require(model.items.first { $0.id == failure.id })
        #expect(pending.processing?.status == "pending")
        #expect(!model.canRetry(pending))
        #expect(model.retryFailures.isEmpty)
        await model.retry(failure.id)  // Pending state cannot start another request.
        model.update(failure)  // The second classifier attempt failed, and the person can retry again.
        await model.retry(failure.id)

        let requests = await transport.requests
        #expect(requests.count == 3)
        for request in requests {
            #expect(request.url?.path == "/v1/events/e1/retry")
            #expect(request.httpMethod == "POST")
            #expect(request.httpBody == Data("{}".utf8))
        }
        let keys = requests.compactMap { $0.value(forHTTPHeaderField: "Idempotency-Key") }
        #expect(keys.count == 3)
        if keys.count == 3 {
            #expect(keys[0] == keys[1])
            #expect(keys[1] != keys[2])
        }
    }

    @Test func contractModelsDecodeOldAndM3Fixtures() throws {
        let fixtures = try JSONSerialization.jsonObject(with: Data(contentsOf: root.appendingPathComponent("contracts/http.fixtures.json"))) as! [[String: Any]]
        func response(_ path: String) -> [String: Any] {
            fixtures.first { $0["path"] as? String == path && $0["method"] as? String == "get" }!["response"] as! [String: Any]
        }
        let old = try decode(AnpaiAPI.Snapshot.self, response("/v1/snapshot"))
        #expect(old.objects.events == nil)
        let sample = try decode(AnpaiAPI.Event.self, event("e1", status: "limited", route: "wake", links: [["decision_id": "d1"]]))
        #expect(sample.processing?.status == "limited" && sample.links?.first?.decision_id == "d1")
        #expect(try JSONDecoder().decode(AnpaiAPI.Event.self, from: JSONEncoder().encode(sample)) == sample)
        var plugins = response("/v1/plugins")["items"] as! [[String: Any]]
        plugins[0]["runtime"] = ["state": "quarantined", "reason": "fixture"]
        plugins[0]["capabilities_v1"] = ["activation": [["when": "event", "event": "fixture"]], "event_sources": ["fixture"], "permissions": ["event.emit"]]
        let plugin = try decode(AnpaiAPI.Plugin.self, plugins[0])
        #expect(plugin.runtime?.state == "quarantined" && plugin.capabilities_v1?.activation?.first?.event == "fixture")
        let m3 = try JSONSerialization.jsonObject(with: Data(contentsOf: root.appendingPathComponent("contracts/m3.fixtures.json"))) as! [String: [String: [[String: Any]]]]
        for kind in ["Event", "Plugin"] {
            for patch in m3[kind]!["positive"]! {
                var base = kind == "Event" ? event("fixture") : plugins[0]
                base.merge(patch) { _, new in new }
                if kind == "Event" {
                    let decoded = try decode(AnpaiAPI.Event.self, base)
                    #expect(decoded.group_id == (base["group_id"] as? String))
                    #expect(decoded.thread_id == (base["thread_id"] as? String))
                    #expect(try JSONDecoder().decode(AnpaiAPI.Event.self, from: JSONEncoder().encode(decoded)) == decoded)
                } else { _ = try decode(AnpaiAPI.Plugin.self, base) }
            }
            for patch in m3[kind]!["negative"]! {
                var base = kind == "Event" ? event("fixture") : plugins[0]
                base.merge(patch) { _, new in new }
                if kind == "Event" { #expect(throws: (any Error).self) { try decode(AnpaiAPI.Event.self, base) } }
                else { #expect(throws: (any Error).self) { try decode(AnpaiAPI.Plugin.self, base) } }
            }
        }
        let invocation = try decode(AnpaiAPI.Action.self, action("a1"))
        #expect(invocation.event_id == "e1" && invocation.shadow && !invocation.executed)
        var decisions = response("/v1/decisions")["items"] as! [[String: Any]]
        decisions[0]["event_id"] = "e1"
        #expect(try decode(AnpaiAPI.Decision.self, decisions[0]).event_id == "e1")
        for kind in ["Action", "Decision"] {
            for patch in m3[kind]!["negative"]! {
                var base = kind == "Action" ? action("fixture") : decisions[0]
                base.merge(patch) { _, new in new }
                if kind == "Action" { #expect(throws: (any Error).self) { try decode(AnpaiAPI.Action.self, base) } }
                else { #expect(throws: (any Error).self) { try decode(AnpaiAPI.Decision.self, base) } }
            }
        }
    }
    @Test func conversationIdentifiersValidateUnicodeAndRoundTrip() throws {
        let legacy = try decode(AnpaiAPI.Event.self, event("legacy"))
        #expect(legacy.group_id == nil && legacy.thread_id == nil)
        let encodedLegacy = try JSONSerialization.jsonObject(with: JSONEncoder().encode(legacy)) as! [String: Any]
        #expect(encodedLegacy["group_id"] == nil && encodedLegacy["thread_id"] == nil)

        let composed = String(repeating: "e\u{301}", count: 128)
        for key in ["group_id", "thread_id"] {
            for value in ["x", "😀", String(repeating: "😀", count: 256), composed] {
                var input = event("valid")
                input[key] = value
                let decoded = try decode(AnpaiAPI.Event.self, input)
                #expect((key == "group_id" ? decoded.group_id : decoded.thread_id) == value)
                let encoded = try JSONSerialization.jsonObject(with: JSONEncoder().encode(decoded)) as! [String: Any]
                #expect(encoded[key] as? String == value)
            }
            for value in [NSNull(), "", true, 42, String(repeating: "x", count: 257), composed + "x"] as [Any] {
                var input = event("invalid")
                input[key] = value
                #expect(throws: (any Error).self) { try decode(AnpaiAPI.Event.self, input) }
            }
        }
        var context = event("stream")
        context["group_id"] = "https://example.invalid/group"
        context["thread_id"] = "<script>plain</script>"
        let decoded = try decode(AnpaiAPI.Event.self, context)
        let streamed = try JSONDecoder().decode(AnpaiAPI.StreamEvent.self, from: frame(1, context))
        if case .event(let streamedEvent) = streamed.payload {
            #expect(streamedEvent == decoded)
        } else { Issue.record("missing event payload") }
        let snap = try decode(AnpaiAPI.Snapshot.self, snapshot(high: 1, events: [context]))
        #expect(snap.objects.events == [decoded])

        var invalid = decoded
        invalid.group_id = String(repeating: "x", count: 257)
        #expect(throws: (any Error).self) { try JSONEncoder().encode(invalid) }
        invalid.group_id = nil
        invalid.thread_id = ""
        #expect(throws: (any Error).self) { try JSONEncoder().encode(invalid) }
    }
    @Test @MainActor func reconnectGapAndExpiredSnapshotProduceUniqueCurrentProjection() async throws {
        for expired in [false, true] {
            let file = try token(); defer { try? FileManager.default.removeItem(at: file) }
            let transport = Replay(expired: expired)
            let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: file, transport: transport)
            let stream = APIStream(client: client, restoredCursor: expired ? .init(epoch: "old", seq: 0) : nil)
            let updates = Updates()
            do {
                try await stream.run(retryDelay: .zero) { update, cursor in
                    if cursor.seq == 7 { throw StopReplay() }; updates.add(update)
                }
                Issue.record("expected stop")
            } catch is StopReplay {}
            struct Proof: HumanProofProviding {
                func answer(decisionID: String, answer: String) async throws -> String { "fixture" }
                func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { "fixture" }
            }
            let model = ConversationModel(client: client, proof: Proof())
            for update in updates.all() { model.apply(update) }
            #expect(await stream.cursor == .init(epoch: "fixture", seq: 6))
            #expect(model.events.items.count == 2 && Set(model.events.items.map(\.id)) == ["e1", "e2"])
            #expect(model.events.items.first(where: { $0.id == "e1" })?.route == "wake")
            #expect(model.events.items.first(where: { $0.id == "e2" })?.processing?.status == "limited")
            if !expired {
                #expect(await transport.connections == 2)
                #expect(model.events.items.first(where: { $0.id == "e1" })?.links?.first?.session_id == "session")
            }
        }
    }
    @Test @MainActor func detailUsesAuthorizedPagedHistoryAndReadOnlyDraft() async throws {
        let file = try token(); defer { try? FileManager.default.removeItem(at: file) }
        let transport = DetailTransport()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: file, transport: transport)
        let model = EventModel(client: client)
        model.replace([try decode(AnpaiAPI.Event.self, event("e1", route: "escalate", links: [["action_id": "a2", "decision_id": "d1"]]))])
        model.select("e1")
        try await BoundedWait.until("the events panel to go idle") { await model.waitForIdle() }
        #expect(!model.loading && !model.actionsError && !model.rawError)
        #expect(model.raw == "<script>raw</script>" && model.actions.map(\.id) == ["a1", "a2", "a3"])
        #expect(model.drafts["a1"]?.contains("synthetic-secret") == true)
        #expect(!EventText.clean(model.drafts["a1"]!).contains("synthetic-secret"))
        #expect(model.decisionIDs([]) == ["d1"])
        let requests = await transport.requests
        #expect(requests.filter { $0.url?.path == "/v1/action-invocations" }.count == 2)
        #expect(requests.allSatisfy { $0.httpMethod == "GET" && $0.url?.host == "127.0.0.1" })
        model.update(model.selected!) // A new sequence can announce a changed action with the same Event payload.
        try await BoundedWait.until("the events panel to go idle") { await model.waitForIdle() }
        #expect(await transport.requests.filter { $0.url?.path == "/v1/action-invocations" }.count == 4)
        #expect(model.items.count == 1 && model.drafts["a1"] != nil)
    }
    @Test @MainActor func damagedActionsKeepAuthorizedRowsAndRawContent() async throws {
        let file = try token(); defer { try? FileManager.default.removeItem(at: file) }
        let transport = DetailTransport()
        await transport.breakActions()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: file, transport: transport)
        let model = EventModel(client: client)
        model.replace([try decode(AnpaiAPI.Event.self, event("e1", links: [["action_id": "a2"]]))])
        model.select("e1")
        try await BoundedWait.until("the events panel to go idle") { await model.waitForIdle() }
        #expect(model.unreadableActions == 2 && model.actions.map(\.id) == ["a1", "a2", "a3"])
        #expect(model.raw == "<script>raw</script>")
    }
    @Test @MainActor func lateDetailCannotReplaceNewSelection() async throws {
        let file = try token(); defer { try? FileManager.default.removeItem(at: file) }
        let transport = RacingTransport()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: file, transport: transport)
        var second = event("e2")
        second["raw_ref"] = ["path": "fixture/second", "sha256": String(repeating: "c", count: 64)]
        let model = EventModel(client: client)
        model.replace([try decode(AnpaiAPI.Event.self, event("e1")), try decode(AnpaiAPI.Event.self, second)])
        // Also when a wait below fails: a reply left parked would keep its load task pending for good.
        defer { Task { await transport.releaseFirstResponse() } }
        model.select("e1")
        try await transport.waitForFirstResponse()
        try #require(await transport.firstResponse != nil)
        model.select("e2")
        try await BoundedWait.until("one load to be superseded") { await model.waitForLoads(toDropTo: 1) }
        await transport.releaseFirstResponse()
        // The superseded e1 detail lands now; it must have changed nothing once its load has settled.
        try await BoundedWait.until("the events panel to go idle") { await model.waitForIdle() }
        #expect(model.selectedID == "e2" && model.raw == "second" && !model.loading)
    }
    /// `lateDetailCannotReplaceNewSelection` cleans up by releasing the first reply. When the first wait ends
    /// before that reply is parked there is nothing to release, so the release has to be remembered: a reply
    /// that arrives after it is served at once, and no load stays pending on it. Here the release comes first
    /// by construction; the limit only matters if a later reply is parked again.
    @Test @MainActor func releaseBeforeTheFirstReplyIsParkedHoldsNoLaterReply() async throws {
        let file = try token(); defer { try? FileManager.default.removeItem(at: file) }
        let transport = RacingTransport()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: file, transport: transport)
        let model = EventModel(client: client)
        model.replace([try decode(AnpaiAPI.Event.self, event("e1"))])
        await transport.releaseFirstResponse()
        model.select("e1")
        try await BoundedWait.until("the events panel to go idle", limit: .seconds(5)) { await model.waitForIdle() }
        #expect(await transport.firstResponse == nil)
        #expect(model.raw == "first" && !model.loading)
    }
    @Test @MainActor func statusAndExternalTextAreInert() throws {
        let ignored = try decode(AnpaiAPI.Event.self, event("e1", status: "pending", route: "ignore"))
        #expect(EventModel.status(ignored).0 == "已忽略")
        for (status, label) in [("pending", "待处理"), ("failed", "失败"), ("limited", "受限")] {
            #expect(EventModel.status(try decode(AnpaiAPI.Event.self, event("e", status: status))).0 == label)
        }
        let text = "password=synthetic-secret <script>alert(1)</script> <img src='https://example.invalid/x'> ![x](https://example.invalid/a) javascript:alert(1) data:text/html,x file:///x //example.invalid/a https://example.invalid/plain"
        let safe = EventText.clean(text)
        #expect(!safe.contains("synthetic-secret") && safe.contains("<script>alert(1)</script>"))
        #expect(!EventText.clean("pass\u{200B}word=hidden-secret").contains("hidden-secret"))
        #expect(DisplayText.attributed(safe).runs.compactMap(\.link).map(\.absoluteString) == ["https://example.invalid/plain"])
        for url in ["javascript:alert(1)", "data:text/html,x", "file:///x", "//example.invalid/a"] {
            #expect(!DisplayText.safeLink(URL(string: url)!))
        }
    }

    @Test @MainActor func triageNotConfiguredRedirectsToSettingsAndCannotRetry() async throws {
        let fixtureToken = try token()
        defer { try? FileManager.default.removeItem(at: fixtureToken) }
        var unconfigured = event("e-unconfigured", status: "failed", links: [["bot_id": "bot"]])
        unconfigured["triage"] = NSNull()
        unconfigured["processing"] = ["stage": "received", "status": "failed", "reason": "TRIAGE_NOT_CONFIGURED"]
        let decoded = try decode(AnpaiAPI.Event.self, unconfigured)
        let transport = try TriageRetryTransport(queued: json(unconfigured))
        let model = try EventModel(client: APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!,
                                                   tokenFile: fixtureToken, transport: transport))
        model.replace([decoded])
        #expect(!model.canRetry(decoded))
        #expect(model.needsSettings(decoded))
        await model.retry(decoded.id)
        #expect(await transport.requests.isEmpty)

        for reason in ["PROCESSING_FAILED", "PROCESSING_INTERRUPTED", "RECOVERY_REQUIRED"] {
            var retryable = unconfigured
            retryable["id"] = "e-\(reason)"
            retryable["processing"] = ["stage": "received", "status": "failed", "reason": reason]
            let item = try decode(AnpaiAPI.Event.self, retryable)
            #expect(model.canRetry(item))
            #expect(!model.needsSettings(item))
        }

        let source = root.appendingPathComponent("mac/Sources/AnpaiShell/EventViews.swift")
        let view = try String(contentsOf: source, encoding: .utf8)
        #expect(view.contains("model.needsSettings(event)"))
        #expect(view.contains("Button(\"去设置\") { triggerOpenSettings(for: event) }"))
        #expect(view.contains("\"再试一次\""))
        #expect(!view.contains("\"重试\""))
        #expect(!view.contains("\"重试中\""))
        #expect(!view.contains("\"正在处理…\""))
        #expect(!view.contains("\"状态不明\""))

        // Windowless behavioral test: pressing「去设置」opens Settings targeting SettingsSection.plugins,
        // dismissing clears the targeted section, and non-unconfigured events do not trigger settings navigation.
        let preferences = ShellPreferences(defaults: nil)
        let shellState = ShellState(preferences: preferences)
        let presentation = SettingsPresentation()
        let eventView = EventCenterView(
            model: model, decisions: [], bots: [],
            openSettings: { presentation.open($0, state: shellState) },
            openDecision: { _ in }
        )
        var retryableEvent = unconfigured
        retryableEvent["id"] = "e-retryable"
        retryableEvent["processing"] = ["stage": "received", "status": "failed", "reason": "PROCESSING_FAILED"]
        eventView.triggerOpenSettings(for: try decode(AnpaiAPI.Event.self, retryableEvent))
        #expect(!shellState.showsSettings)
        #expect(presentation.section == nil)

        eventView.triggerOpenSettings(for: decoded)
        #expect(shellState.showsSettings)
        #expect(presentation.section == .plugins)
        let settingsView = SettingsView(
            preferences: preferences,
            pluginSettings: PluginSettingsModel(client: model.client),
            initialSection: presentation.section
        )
        #expect(settingsView.initialSection == .plugins)

        presentation.setPresented(false, state: shellState)
        #expect(!shellState.showsSettings)
        #expect(presentation.section == nil)

        let shellSource = root.appendingPathComponent("mac/Sources/AnpaiShell/ShellView.swift")
        let shell = try String(contentsOf: shellSource, encoding: .utf8)
        #expect(shell.contains("openSettings: { settingsPresentation.open($0, state: state) }"))
        #expect(shell.contains("initialSection: settingsPresentation.section"))
        let settingsSource = root.appendingPathComponent("mac/Sources/AnpaiShell/SettingsView.swift")
        let settingsText = try String(contentsOf: settingsSource, encoding: .utf8)
        #expect(settingsText.contains(".id(SettingsSection.plugins)"))
        #expect(settingsText.contains("proxy.scrollTo(section, anchor: .top)"))
    }

    @Test @MainActor func processingReasonsAndErrorFallbackUseHumanCopyAndTruncateRawCodes() throws {
        let expectedReasons: [(String, String, String, String)] = [
            ("TRIAGE_NOT_CONFIGURED", "failed", "原因", "还没设置怎么处理这类消息"),
            ("NO_LISTENER", "recovered", "进展", "没有监听这类消息的员工，已记在列表里"),
            ("MULTIPLE_BOTS_OWNER_CONFIRMATION", "recovered", "进展", "有多位员工可能负责，已放入列表等你分派"),
            ("未配置分诊，已放入列表", "limited", "原因", "还没设置怎么分诊这类消息，已放入列表"),
            ("ADMISSION_NOT_CONFIGURED", "limited", "原因", "还没设置准入规则，暂不自动派发"),
            ("DELIVERY_NOT_STARTED", "failed", "原因", "还没能开始投递"),
            ("REVIEW_REQUIRED", "pending", "进展", "需要你确认后再继续"),
            ("PROCESSING_FAILED", "failed", "原因", "处理出错了"),
            ("PROCESSING_INTERRUPTED", "failed", "原因", "处理到一半被打断了"),
            ("RECOVERY_REQUIRED", "failed", "原因", "服务重启后没处理完"),
            ("WAKE_LIMIT", "limited", "原因", "叫醒次数到上限了"),
            ("RATE_LIMITED", "limited", "原因", "太频繁，稍后自动再处理"),
            ("QUEUED", "pending", "进展", "在排队，轮到了就送过去"),
            ("DELIVERED", "recovered", "进展", "已经送到了"),
            ("TRIAGE_RETRY_REQUESTED", "pending", "进展", "已经要求重新处理，在排队"),
            ("DELIVERY_UNCONFIRMED", "processing", "进展", "正在送，还没确认送到"),
            ("DELIVERY_UNCONFIRMED", "failed", "原因", "没确认送到"),
            ("等待未结清用量入账", "pending", "进展", "前面有一笔用量还没记上，记上后再送"),
            ("等待处理结果不明的上一轮", "pending", "进展", "上一轮的结果还不明，弄清后再送"),
            ("等待额度熔断处理", "limited", "原因", "额度到上限了，先停着"),
            ("等待全局运行名额结算", "pending", "进展", "在等前面的活结算完，再送"),
        ]
        for (code, status, expectedLabel, text) in expectedReasons {
            let mapped = try #require(EventModel.processingReason(code, status: status))
            #expect(mapped.label == expectedLabel)
            #expect(mapped.text == text)
            #expect(mapped.rawCode == code)
        }
        let longCode = String(repeating: "X", count: 80)
        let unknown = try #require(EventModel.processingReason(longCode, status: "failed"))
        #expect(unknown.label == "原因")
        #expect(unknown.text == "出了点问题，暂时没法判断原因")
        #expect(unknown.rawCode.count == 64)
        #expect(unknown.rawCode.hasSuffix("…"))

        func makeAction(effect: String, status: String, shadow: Bool, executed: Bool,
                        outcome: String = "allow", decisionID: String? = nil) throws -> AnpaiAPI.Action {
            var dict = action("act-\(effect)-\(status)")
            dict["effect"] = effect
            dict["outcome"] = outcome
            dict["status"] = status
            dict["shadow"] = shadow
            dict["executed"] = executed
            dict["decision_id"] = decisionID as Any? ?? NSNull()
            return try decode(AnpaiAPI.Action.self, dict)
        }
        // External shadow actions (contracts/openapi.json: effect=external => shadow=true, executed=false).
        #expect(EventModel.actionStatus(try makeAction(effect: "external", status: "shadowed", shadow: true, executed: false)) == ("草稿（未发出）", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "external", status: "awaiting_decision", shadow: true, executed: false, outcome: "decision", decisionID: "d1")) == ("等待决定", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "external", status: "denied", shadow: true, executed: false, outcome: "deny")) == ("已拒绝", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "external", status: "unknown", shadow: true, executed: false)) == ("结果不明", nil))
        // Local actions (contracts/openapi.json: running/succeeded/failed => effect=local, shadow=false, executed=true).
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "queued", shadow: false, executed: false)) == ("还没开始", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "running", shadow: false, executed: true)) == ("进行中", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "succeeded", shadow: false, executed: true)) == ("已完成", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "failed", shadow: false, executed: true)) == ("失败", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "awaiting_decision", shadow: false, executed: false, outcome: "decision", decisionID: "d1")) == ("等待决定", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "denied", shadow: false, executed: false, outcome: "deny")) == ("已拒绝", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "unknown", shadow: false, executed: false)) == ("结果不明", nil))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "unknown", shadow: false, executed: true)) == ("结果不明", nil))
        // Contract-mismatched flags or unrecognized status fall back to「出了点问题，暂时没法判断原因」with raw code for「详细」.
        #expect(EventModel.actionStatus(try makeAction(effect: "external", status: "shadowed", shadow: true, executed: true)) == ("出了点问题，暂时没法判断原因", "shadowed"))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "running", shadow: false, executed: false)) == ("出了点问题，暂时没法判断原因", "running"))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "succeeded", shadow: false, executed: false)) == ("出了点问题，暂时没法判断原因", "succeeded"))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "failed", shadow: false, executed: false)) == ("出了点问题，暂时没法判断原因", "failed"))
        #expect(EventModel.actionStatus(try makeAction(effect: "local", status: "mystery", shadow: false, executed: false)) == ("出了点问题，暂时没法判断原因", "mystery"))

        let errorCases: [(any Error, String, String?)] = [
            (APIClientError.remote(status: 400, code: "INVALID_REQUEST"), "提交的内容不对", "INVALID_REQUEST · 400"),
            (APIClientError.remote(status: 422, code: "BAD_DATA"), "提交的内容不对", "BAD_DATA · 422"),
            (APIClientError.remote(status: 403, code: "FORBIDDEN"), "没被允许", "FORBIDDEN · 403"),
            (APIClientError.remote(status: 404, code: "NOT_FOUND"), "找不到了，可能已经被删掉", "NOT_FOUND · 404"),
            (APIClientError.remote(status: 405, code: "METHOD"), "这件事现在还做不了", "METHOD · 405"),
            (APIClientError.remote(status: 500, code: "NOT_IMPLEMENTED"), "这件事现在还做不了", "NOT_IMPLEMENTED · 500"),
            (APIClientError.remote(status: 409, code: "CONFLICT"), "和现在的状态对不上", "CONFLICT · 409"),
            (APIClientError.remote(status: 429, code: "RATE_LIMITED"), "太频繁了，过一会儿再试", "RATE_LIMITED · 429"),
            (APIClientError.remote(status: 503, code: "DOWN"), "本机服务出错了", "DOWN · 503"),
            (APIClientError.remote(status: 418, code: "TEAPOT"), "出了点问题，暂时没法判断原因", "TEAPOT · 418"),
            (APIClientError.invalidEndpoint, "连不上本机服务", nil),
            (APIClientError.insecureToken, "连不上本机服务", nil),
            (URLError(.cannotConnectToHost), "连不上本机服务", nil),
            (APIClientError.invalidResponse, "本机服务回的内容看不懂", nil),
            (APIClientError.invalidRequest, "这次请求没发出去", nil),
        ]
        for (err, expectedReason, expectedDetail) in errorCases {
            let detail = EventModel.errorDetail(err)
            #expect(detail.reason == expectedReason)
            #expect(detail.detail == expectedDetail)
        }

        let source = root.appendingPathComponent("mac/Sources/AnpaiShell/EventViews.swift")
        let view = try String(contentsOf: source, encoding: .utf8)
        #expect(view.contains("\"去要你定\""))
        #expect(view.contains("Text(\"详细\")"))
        #expect(view.contains("if detailsExpanded {"))
        #expect(view.contains(".accessibilityValue(detailsExpanded ? \"已展开\" : \"已收起\")"))
        #expect(view.contains("field(\"员工\""))
        #expect(view.contains("\"还没有事件\""))
        #expect(!view.contains("\"选一个事件\""))
        #expect(!view.contains("\"还没有摘要\""))
        for detailLabel in ["\"群编号\"", "\"来源对话编号\"", "\"处理代码\"", "\"再试一次时的错误\"",
                            "\"读原文时的错误\"", "\"读动作记录时的错误\"", "\"动作代码\"", "\"插件编号\"",
                            "\"动作状态\"", "\"读草稿时的错误\""] {
            #expect(view.contains(detailLabel), "EventViews 缺少定稿详细栏名 \(detailLabel)")
        }
        #expect(!view.contains("\"暂无事件\""))
        #expect(!view.contains("\"暂无摘要\""))
        #expect(!view.contains("field(\"bot\""))
        #expect(!view.contains("\"状态未知\""))
        #expect(!view.contains("\"状态不明\""))
    }

    @Test @MainActor func defaultSelectionOpensTheNewestAndKeepsAChosenEvent() async throws {
        let fixtureToken = try token()
        defer { try? FileManager.default.removeItem(at: fixtureToken) }
        let transport = DetailTransport()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!,
                                   tokenFile: fixtureToken, transport: transport)
        let model = EventModel(client: client)
        var latest = event("newest")
        latest["received_at"] = "2026-11-11T00:00:00Z"
        let older = try decode(AnpaiAPI.Event.self, event("older"))
        let newest = try decode(AnpaiAPI.Event.self, latest)
        model.replace([older, newest])
        model.selectNewestIfNeeded()
        #expect(model.selectedID == newest.id)
        model.select(older.id)
        model.selectNewestIfNeeded()
        #expect(model.selectedID == older.id)
        model.replace([newest])
        model.selectNewestIfNeeded()
        #expect(model.selectedID == newest.id)
        await model.waitForIdle()
    }

    @Test @MainActor func eventLabelsUseKnownSourcesAndTheRecoveredDestination() throws {
        #expect(EventModel.sourceLabel("schedule") == "定时")
        #expect(EventModel.sourceLabel("workspace") == "工作空间")
        #expect(EventModel.sourceLabel("dingtalk") == "钉钉")
        #expect(EventModel.sourceLabel("synthetic") == "synthetic")
        var blank = event("e1", status: "recovered", route: "list")
        blank["triage"] = ["category": "message", "urgency": "normal", "summary": " \n "]
        let recovered = try decode(AnpaiAPI.Event.self, blank)
        #expect(EventModel.summary(recovered) == nil)
        #expect(EventModel.status(recovered).0 == "记下了")
    }

    @Test @MainActor func routeAndStatusLabelsFollowPolishTerminology() throws {
        let bot = try decode(AnpaiAPI.Bot.self, [
            "id": "b-lead", "version": 1, "name": "小安", "avatar": "A", "type": "lead", "mode": "interactive",
            "executors": [], "studio": "studio", "brief": "studio/brief.md",
            "listen": ["version": 1, "rules": []], "trust": "owner"
        ])
        let link = try decode(AnpaiAPI.Event.Link.self, ["bot_id": "b-lead"])
        #expect(EventModel.route("ignore") == "不用管")
        #expect(EventModel.route("list") == "记下了")
        #expect(EventModel.route("wake", bots: [bot], links: [link]) == "叫醒了小安")
        #expect(EventModel.route("wake") == "叫醒了员工")
        #expect(EventModel.route("escalate") == "交给你定")
        #expect(EventModel.route(nil) == "还没分")

        var unrouted = event("e-unrouted", route: nil)
        unrouted.removeValue(forKey: "processing")
        #expect(EventModel.status(try decode(AnpaiAPI.Event.self, unrouted), bots: [bot]).0 == "还没分")

        var routedWake = event("e-wake", route: "wake", links: [["bot_id": "b-lead"]])
        routedWake.removeValue(forKey: "processing")
        #expect(EventModel.status(try decode(AnpaiAPI.Event.self, routedWake), bots: [bot]).0 == "叫醒了小安")

        var routedList = event("e-list", route: "list")
        routedList.removeValue(forKey: "processing")
        #expect(EventModel.status(try decode(AnpaiAPI.Event.self, routedList), bots: [bot]).0 == "记下了")

        var routedEscalate = event("e-escalate", route: "escalate")
        routedEscalate.removeValue(forKey: "processing")
        #expect(EventModel.status(try decode(AnpaiAPI.Event.self, routedEscalate), bots: [bot]).0 == "交给你定")
    }

    @Test @MainActor func sameEventRefreshKeepsDetailVisibleAndUpdatesInPlace() async throws {
        let fixtureToken = try token()
        defer { try? FileManager.default.removeItem(at: fixtureToken) }
        let transport = try ParkedRefreshTransport()
        defer { Task { await transport.releaseParked() } }
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: fixtureToken, transport: transport)
        let model = EventModel(client: client, loadingIndicatorDelay: .milliseconds(10))

        let e1 = try decode(AnpaiAPI.Event.self, event("e1", status: "processing", route: "list"))
        var e2Dict = event("e2", status: "pending", route: nil)
        e2Dict["raw_ref"] = ["path": "fixture/other", "sha256": String(repeating: "d", count: 64)]
        let e2 = try decode(AnpaiAPI.Event.self, e2Dict)

        #expect(!model.hasLoadedList)
        model.replace([e1, e2])
        #expect(model.hasLoadedList)
        model.select("e1")
        try await BoundedWait.until("initial e1 detail load") { await model.waitForIdle() }
        #expect(model.raw == "raw-v1")
        #expect(model.actions.map(\.id) == ["a1"])
        #expect(model.drafts["a1"] == "draft-v1")
        #expect(model.hasLoadedDetail && !model.loading && !model.showsLoadingIndicator)

        let twoActions = try json(["items": [action("a1", draft: true), action("a2", eventID: "e1", draft: false)], "next_after": NSNull()])
        let noActions = try json(["items": [], "next_after": NSNull()])

        // Update same event: detail must NOT collapse while refresh is in flight.
        await transport.armPark(nextActionsPayload: twoActions)
        let e1Updated = try decode(AnpaiAPI.Event.self, event("e1", status: "recovered", route: "list"))
        model.update(e1Updated)
        try await transport.waitUntilParked()
        #expect(model.raw == "raw-v1")
        #expect(model.actions.map(\.id) == ["a1"])
        #expect(model.drafts["a1"] == "draft-v1")
        #expect(!model.loading && !model.showsLoadingIndicator)
        await transport.releaseParked()
        try await BoundedWait.until("refresh e1 detail load") { await model.waitForIdle() }
        #expect(model.actions.map(\.id) == ["a1", "a2"])
        #expect(model.drafts["a1"] == "draft-v1")

        // Snapshot replace containing same event must also preserve detail while refreshing.
        await transport.armPark(nextActionsPayload: twoActions)
        model.replace([e1Updated, e2])
        try await transport.waitUntilParked()
        #expect(model.raw == "raw-v1" && model.actions.map(\.id) == ["a1", "a2"] && model.drafts["a1"] == "draft-v1")
        #expect(!model.loading && !model.showsLoadingIndicator)
        await transport.releaseParked()
        try await BoundedWait.until("snapshot refresh e1 detail load") { await model.waitForIdle() }

        // Decision update linked to same event must also preserve detail while refreshing.
        let decision = try decode(AnpaiAPI.Decision.self, [
            "id": "d-1", "context": "fixture", "options": ["批准", "拒绝"], "recommend": "拒绝",
            "action": NSNull(), "state": "open", "answer": NSNull(), "answered_by": NSNull(),
            "answered_via": NSNull(), "action_approve_option": NSNull(), "event_id": "e1",
        ])
        await transport.armPark(nextActionsPayload: twoActions)
        model.decisionChanged(decision)
        try await transport.waitUntilParked()
        #expect(model.raw == "raw-v1" && model.actions.map(\.id) == ["a1", "a2"] && model.drafts["a1"] == "draft-v1")
        #expect(!model.loading && !model.showsLoadingIndicator)
        await transport.releaseParked()
        try await BoundedWait.until("decisionChanged refresh e1 detail load") { await model.waitForIdle() }

        // Switching to a different event clears the previous event's detail immediately.
        await transport.armPark(nextActionsPayload: noActions)
        model.select("e2")
        #expect(model.selectedID == "e2")
        #expect(model.raw == nil && model.actions.isEmpty && model.drafts.isEmpty)
        #expect(model.loading && !model.hasLoadedDetail && !model.showsLoadingIndicator)
        try await transport.waitUntilParked()
        try await BoundedWait.until("delayed loading indicator to appear", limit: .seconds(2)) {
            while await !MainActor.run(body: { model.showsLoadingIndicator }) {
                try await Task.sleep(for: .milliseconds(5))
            }
        }
        #expect(model.showsLoadingIndicator)
        await transport.releaseParked()
        try await BoundedWait.until("e2 detail load") { await model.waitForIdle() }
        #expect(model.raw == "other-raw" && !model.loading && !model.showsLoadingIndicator && model.hasLoadedDetail)
    }

    @Test @MainActor func partialActionRefreshPreservesExistingActionsAndDraftsUntilComplete() async throws {
        let fixtureToken = try token()
        defer { try? FileManager.default.removeItem(at: fixtureToken) }
        let transport = try ParkedRefreshTransport()
        let initialPayload = try json(["items": [action("a1", draft: true), action("a2", eventID: "e1", draft: false)], "next_after": NSNull()])
        await transport.setActionsPayload(initialPayload)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: fixtureToken, transport: transport)
        let model = EventModel(client: client)

        let e1 = try decode(AnpaiAPI.Event.self, event("e1", status: "processing", route: "list"))
        model.replace([e1])
        model.select("e1")
        try await BoundedWait.until("initial e1 load with two actions") { await model.waitForIdle() }
        #expect(model.actions.map(\.id) == ["a1", "a2"])
        #expect(model.drafts["a1"] == "draft-v1")
        #expect(model.unreadableActions == 0)

        // Partial refresh failure: a1 is unreadable/missing while a2 succeeds; previously shown a1 and draft must remain.
        var a2Running = action("a2", eventID: "e1", draft: false)
        a2Running["effect"] = "local"
        a2Running["shadow"] = false
        a2Running["executed"] = true
        a2Running["status"] = "running"
        let partialPayload = try json(["items": [[:], a2Running], "next_after": NSNull()])
        await transport.setActionsPayload(partialPayload)
        model.update(e1)
        try await BoundedWait.until("partial e1 refresh") { await model.waitForIdle() }
        #expect(model.unreadableActions == 1)
        #expect(model.actions.map(\.id) == ["a1", "a2"])
        let refreshedA2 = try #require(model.actions.first(where: { $0.id == "a2" }))
        #expect(refreshedA2.status == "running" && refreshedA2.executed)
        #expect(EventModel.actionStatus(refreshedA2) == ("进行中", nil))
        #expect(model.drafts["a1"] == "draft-v1")

        // Complete refresh succeeds without unreadable rows: authoritative list replaces cleanly.
        let completePayload = try json(["items": [a2Running], "next_after": NSNull()])
        await transport.setActionsPayload(completePayload)
        model.update(e1)
        try await BoundedWait.until("complete e1 refresh") { await model.waitForIdle() }
        #expect(model.unreadableActions == 0)
        #expect(model.actions.map(\.id) == ["a2"])
        #expect(model.drafts["a1"] == nil)
    }

    @Test @MainActor func retryClearsKeyOnClientRefusalAndProvidesHumanFeedback() async throws {
        let fixtureToken = try token()
        defer { try? FileManager.default.removeItem(at: fixtureToken) }
        var failed = event("e1", status: "failed", links: [["bot_id": "bot"]])
        failed["triage"] = NSNull()
        failed["processing"] = ["stage": "received", "status": "failed", "reason": "PROCESSING_FAILED"]
        var queued = failed
        queued["processing"] = ["stage": "received", "status": "pending", "reason": "TRIAGE_RETRY_REQUESTED"]

        let transport = ScriptedRetryTransport([
            .remoteError(403, "FORBIDDEN"),
            .invalidRequest,
            .remoteError(503, "SERVICE_DOWN"),
            .networkError,
            .success(try json(queued)),
        ])
        let model = try EventModel(client: APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!,
                                                   tokenFile: fixtureToken, transport: transport))
        model.replace([try decode(AnpaiAPI.Event.self, failed)])

        // 4xx refusal: definitive failure -> human reason + detail, key discarded.
        await model.retry("e1")
        let refusal = try #require(model.retryFeedback(for: "e1"))
        #expect(refusal.message == "没成功：没被允许")
        #expect(refusal.detail == "FORBIDDEN · 403")
        #expect(model.retryFailures == ["e1"])

        // Request never sent (invalidRequest): definitive failure -> key discarded.
        await model.retry("e1")
        let notSent = try #require(model.retryFeedback(for: "e1"))
        #expect(notSent.message == "没成功：这次请求没发出去")
        #expect(notSent.detail == nil)

        // 5xx: unconfirmed ->「没确认重新处理」+ detail, key retained.
        await model.retry("e1")
        let serverUnconfirmed = try #require(model.retryFeedback(for: "e1"))
        #expect(serverUnconfirmed.message == "没确认重新处理")
        #expect(serverUnconfirmed.detail == "SERVICE_DOWN · 503")

        // Network error: unconfirmed ->「没确认重新处理」, still reuses the 5xx key.
        await model.retry("e1")
        let networkUnconfirmed = try #require(model.retryFeedback(for: "e1"))
        #expect(networkUnconfirmed.message == "没确认重新处理")
        #expect(networkUnconfirmed.detail == nil)

        // Retry succeeds reusing the same unconfirmed key and clears retry state.
        await model.retry("e1")
        #expect(model.retryFailures.isEmpty)
        #expect(model.retryFeedback(for: "e1") == nil)

        let keys = await transport.requests.compactMap { $0.value(forHTTPHeaderField: "Idempotency-Key") }
        #expect(keys.count == 5)
        if keys.count == 5 {
            #expect(keys[0] != keys[1])
            #expect(keys[1] != keys[2])
            #expect(keys[2] == keys[3])
            #expect(keys[3] == keys[4])
        }
    }

    @Test @MainActor func retryTimeoutAfterEligibleUpdateKeepsOriginalKeyAndReportsUnconfirmed() async throws {
        let fixtureToken = try token()
        defer { try? FileManager.default.removeItem(at: fixtureToken) }
        var failed = event("e1", status: "failed", links: [["bot_id": "bot"]])
        failed["triage"] = NSNull()
        failed["processing"] = ["stage": "received", "status": "failed", "reason": "PROCESSING_FAILED"]
        var updatedStillFailed = failed
        updatedStillFailed["processing"] = ["stage": "received", "status": "failed", "reason": "RECOVERY_REQUIRED"]
        var queued = failed
        queued["processing"] = ["stage": "received", "status": "pending", "reason": "TRIAGE_RETRY_REQUESTED"]

        let transport = ParkedRetryTransport()
        defer { Task { await transport.resolveNext(.timeout) } }
        let model = try EventModel(client: APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!,
                                                   tokenFile: fixtureToken, transport: transport))
        model.replace([try decode(AnpaiAPI.Event.self, failed)])

        // Start retry and park it; deliver an update that keeps the event retryable, then time out.
        let firstRetry = Task { @MainActor in await model.retry("e1") }
        try await transport.waitUntilParked()
        model.update(try decode(AnpaiAPI.Event.self, updatedStillFailed))
        await transport.resolveNext(.timeout)
        await firstRetry.value

        #expect(model.retryFailures == ["e1"])
        let feedback = try #require(model.retryFeedback(for: "e1"))
        #expect(feedback.message == "没确认重新处理")

        // Next retry MUST reuse the original idempotency key from the timed-out request.
        await transport.resolveNext(.success(try json(queued)))
        await model.retry("e1")
        #expect(model.retryFailures.isEmpty)
        #expect(model.retryFeedback(for: "e1") == nil)

        let keys = await transport.requests.compactMap { $0.value(forHTTPHeaderField: "Idempotency-Key") }
        #expect(keys.count == 2)
        if keys.count == 2 {
            #expect(keys[0] == keys[1])
        }

        // If an update transitions the event out of retryable state while in flight, timeout clears retry state.
        model.update(try decode(AnpaiAPI.Event.self, failed))
        let secondRetry = Task { @MainActor in await model.retry("e1") }
        try await transport.waitUntilParked()
        model.update(try decode(AnpaiAPI.Event.self, queued))
        await transport.resolveNext(.timeout)
        await secondRetry.value
        #expect(model.retryFailures.isEmpty)
        #expect(model.retryFeedback(for: "e1") == nil)
    }
}
