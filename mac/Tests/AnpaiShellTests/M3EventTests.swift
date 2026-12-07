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

struct M3EventTests {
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
}
