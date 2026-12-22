import Foundation
import Testing
@testable import AnpaiShell

private let contractRoot = URL(fileURLWithPath: #filePath).deletingLastPathComponent()
    .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
private func fixture(_ name: String) throws -> Data {
    try Data(contentsOf: contractRoot.appendingPathComponent("contracts/\(name).json"))
}
private func eventFixtures() throws -> [AnpaiAPI.StreamEvent] {
    struct Fixtures: Decodable { let positive: [AnpaiAPI.StreamEvent] }
    return try JSONDecoder().decode(Fixtures.self, from: fixture("ws.fixtures")).positive
}
private func tokenFile() throws -> URL {
    let url = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try Data("fixture-only\n".utf8).write(to: url)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
    return url
}
private enum APIClientFixtureError: Error { case serviceClosed }

// The mock service prints its port and newline separately; wait for the complete line.
private func mockServiceReply(_ handle: FileHandle) throws -> Data {
    var line = Data()
    while true {
        let byte = handle.readData(ofLength: 1)
        if byte.isEmpty { throw APIClientFixtureError.serviceClosed }
        if byte[0] == UInt8(ascii: "\n") { return line }
        line.append(byte)
    }
}
private struct Stop: Error {}
private final class Applied: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [Int] = []
    func add(_ n: Int) { lock.lock(); defer { lock.unlock() }; values.append(n) }
    var all: [Int] { lock.lock(); defer { lock.unlock() }; return values }
}
private actor FakeSocket: APIEventSocket {
    var frames: [AnpaiAPI.StreamEvent]
    let malformedSource: MalformedSource?
    init(_ frames: [AnpaiAPI.StreamEvent], malformedSource: MalformedSource? = nil) {
        self.frames = frames; self.malformedSource = malformedSource
    }
    func receive() async throws -> Data {
        guard !frames.isEmpty else { throw URLError(.networkConnectionLost) }
        let frame = frames.removeFirst()
        if frame.seq == 7 && malformedSource == .socket {
            return try JSONSerialization.data(withJSONObject: malformed(frame))
        }
        if frame.seq == 7 && malformedSource == .invalidSocketFrame { return Data("{".utf8) }
        return try JSONEncoder().encode(frame)
    }
    nonisolated func close() {}
}
private func malformed(_ event: AnpaiAPI.StreamEvent) -> [String: Any] {
    ["version": 1, "epoch": event.epoch, "seq": event.seq, "type": "session.output",
     "data": ["session_id": "fixture", "turn_id": "turn", "offset": "invalid"]]
}
private enum MalformedSource: CaseIterable { case http, httpWithoutCheckpoint, socket, invalidSocketFrame }
/// One fixed reply for every request: the service's own error body or a stored receipt.
private actor FixedTransport: APITransport {
    let status: Int, body: String
    init(_ status: Int, _ body: String) { self.status = status; self.body = body }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        (Data(body.utf8), HTTPURLResponse(url: request.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
    }
}
private actor ReplayTransport: APITransport {
    let events: [AnpaiAPI.StreamEvent]
    var requests: [URLRequest] = []
    var connects = 0
    var expired = false
    var sparse = false
    var brokenStart: String?
    func startAtFive(broken: String? = nil) { sparse = true; brokenStart = broken }
    var sparseLastPageRead = false
    let sparseOutput = Data(#"{"version":1,"epoch":"fixture","seq":5,"type":"session.output","data":{"session_id":"fixture","turn_id":"turn","offset":0,"chunk":"tail","late":false}}"#.utf8)
    let malformedSource: MalformedSource?
    let damagedReplayReads: Int
    var replayReads = 0
    init(malformedSource: MalformedSource? = nil, damagedReplayReads: Int = 0) throws {
        events = try eventFixtures(); self.malformedSource = malformedSource
        self.damagedReplayReads = damagedReplayReads
    }
    func data(for r: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(r)
        let parts = URLComponents(url: r.url!, resolvingAgainstBaseURL: false)!
        let q = Dictionary(uniqueKeysWithValues: (parts.queryItems ?? []).map { ($0.name, $0.value!) })
        var status = 200
        var object: Any
        if r.url!.path == "/v1/snapshot" {
            let watermark = sparseLastPageRead ? 5 : damagedReplayReads > 0 ? 2 : 0
            object = ["epoch": "fixture", "high_watermark": watermark,
                      "objects": ["bots": [], "sessions": [], "tasks": [], "decisions": []]] as [String: Any]
        } else if q["epoch"] != "fixture" {
            expired = true; status = 410
            object = ["error": ["code": "CURSOR_EXPIRED", "message": "CURSOR_EXPIRED", "request_id": "mock"]]
        } else {
            let after = Int(q["after"]!)!
            let range: Range<Int>
            let next: Int?
            switch (connects, after) {
            case (0, 0) where sparse:
                range = 4..<5
                next = ["last", "sparse-last"].contains(brokenStart) ? nil : brokenStart == "mismatch" ? 6 : 5
            case (0, 5) where sparse: range = 5..<6; next = nil
            case (0, 0): range = 0..<2; next = 2
            case (0, _): range = 0..<0; next = nil
            case (1, 2): range = 2..<4; next = 4
            case (1, 4): range = 4..<5; next = nil
            case (1, 5): range = 5..<6; next = nil
            case (2, 6) where malformedSource == .invalidSocketFrame: range = 6..<8; next = nil
            default: range = 0..<0; next = nil
            }
            let encoded = try JSONEncoder().encode(Array(events[range]))
            var items = try JSONSerialization.jsonObject(with: encoded) as! [[String: Any]]
            if after == 0, sparse {
                if brokenStart == "first" { items = [[:], items[0]] }
                if brokenStart == "last" { items[0]["seq"] = 1_000_000 }
                if brokenStart == "sparse-last" {
                    sparseLastPageRead = true
                    items = [try JSONSerialization.jsonObject(with: sparseOutput) as! [String: Any]]
                }
            }
            if damagedReplayReads > 0, after == 0 {
                replayReads += 1
                if replayReads <= damagedReplayReads { items[1]["seq"] = 1_000_000 }
            }
            if range.contains(1) {
                if malformedSource == .http { items[1 - range.lowerBound] = malformed(events[1]) }
                if malformedSource == .httpWithoutCheckpoint { items[1 - range.lowerBound] = [:] }
            }
            if malformedSource == .invalidSocketFrame, range.contains(6) {
                items[6 - range.lowerBound] = malformed(events[6])
            }
            object = ["items": items, "next_after": next as Any? ?? NSNull()]
        }
        return (try JSONSerialization.data(withJSONObject: object), HTTPURLResponse(url: r.url!, statusCode: status, httpVersion: nil, headerFields: nil)!)
    }
    func socket(for r: URLRequest) async throws -> any APIEventSocket {
        requests.append(r); connects += 1
        if brokenStart == "sparse-last" {
            let duplicate = try JSONDecoder().decode(AnpaiAPI.StreamEvent.self, from: sparseOutput)
            return FakeSocket([duplicate, events[5], events[6]])
        }
        if sparse { return FakeSocket([events[5], events[6]]) }
        let frames = connects == 1 ? [events[1], events[4]]
            : malformedSource == .socket ? [events[5], events[6], events[6], events[7]]
            : [events[5], events[6], events[7]]
        return FakeSocket(frames, malformedSource: malformedSource)
    }
}

private struct SnapshotRowsTransport: APITransport {
    let body: Data
    init() throws {
        let fixtures = try JSONSerialization.jsonObject(with: fixture("http.fixtures")) as! [[String: Any]]
        var objects: [String: Any] = [:]
        for name in ["bots", "sessions", "tasks", "decisions", "events"] {
            let page = fixtures.first { $0["path"] as? String == "/v1/" + name && $0["method"] as? String == "get" }!
            let rows = (page["response"] as! [String: Any])["items"] as! [[String: Any]]
            objects[name] = [[:], rows[0]]
        }
        body = try JSONSerialization.data(withJSONObject: ["epoch": "fixture", "high_watermark": 0, "objects": objects])
    }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let data = request.url?.path == "/v1/snapshot" ? body : Data(#"{"items":[],"next_after":null}"#.utf8)
        return (data, HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw Stop() }
}

struct APIClientTests {
    @Test func connectorAvailabilityReasonDecodesWhenPresentOrAbsent() throws {
        let fixtures = try JSONSerialization.jsonObject(with: fixture("http.fixtures")) as? [[String: Any]]
        let response = try #require(fixtures?.first { $0["path"] as? String == "/v1/connectors" }?["response"])
        struct Listing: Decodable { let items: [AnpaiAPI.Connector] }
        let listing = try JSONDecoder().decode(Listing.self, from: JSONSerialization.data(withJSONObject: response))
        let available = try #require(listing.items.first { $0.id == "claude-code" })
        let unavailable = try #require(listing.items.first { $0.id == "grok" })
        #expect(available.unavailable_reason == nil)
        #expect(unavailable.unavailable_reason == "grok CLI --version exited with status 1")
    }

    @Test func tokenRequiresPrivateRegularOwnedFile() throws {
        let url = try tokenFile(); defer { try? FileManager.default.removeItem(at: url) }
        #expect(try APIClient.readToken(url) == "fixture-only")
        for mode in [0o644, 0o400, 0o700] {
            try FileManager.default.setAttributes([.posixPermissions: mode], ofItemAtPath: url.path)
            #expect(throws: APIClientError.insecureToken) { try APIClient.readToken(url) }
        }
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        let link = url.appendingPathExtension("link")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: url)
        defer { try? FileManager.default.removeItem(at: link) }
        #expect(throws: APIClientError.insecureToken) { try APIClient.readToken(link) }
        for text in ["", "x\r\nInjected: y", String(repeating: "x", count: 4097)] {
            try Data(text.utf8).write(to: url)
            #expect(throws: APIClientError.insecureToken) { try APIClient.readToken(url) }
        }
        for endpoint in ["https://127.0.0.1:80", "http://example.com:80", "http://user:secret@127.0.0.1:80", "http://127.0.0.1:80/?token=x"] {
            #expect(throws: APIClientError.invalidEndpoint) { try APIClient(baseURL: URL(string: endpoint)!, tokenFile: url) }
        }
    }
    @Test func allStreamTypesRoundTripAndRejectInvalidEnvelope() throws {
        let events = try eventFixtures()
        #expect(events.count == 19)
        for event in events {
            #expect(try JSONDecoder().decode(AnpaiAPI.StreamEvent.self, from: JSONEncoder().encode(event)) == event)
        }
        let raw = try JSONSerialization.jsonObject(with: fixture("ws.fixtures")) as! [String: Any]
        for item in raw["negative"] as! [[String: Any]] {
            #expect(throws: (any Error).self) { try JSONDecoder().decode(AnpaiAPI.StreamEvent.self, from: JSONSerialization.data(withJSONObject: item)) }
        }
        if let item = events.first(where: { if case .turn = $0.payload { true } else { false } }), case .turn(let turn) = item.payload {
            let usage = try JSONDecoder().decode(AnpaiAPI.Usage.self, from: JSONEncoder().encode(turn.payload))
            #expect(usage.input_tokens == nil && usage.context_used == 161)
        } else { Issue.record("missing turn identity") }
    }
    @Test func onlyAnswerAndSessionMessageWritesReportServicesReason() async throws {
        let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
        func client(_ status: Int, _ body: String) throws -> APIClient {
            try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: FixedTransport(status, body))
        }
        func refusal(_ status: Int, _ body: String) async throws -> APIRefusal {
            do {
                _ = try await client(status, body).answer(decisionID: "d1", body: .init(answer: "是", proof: "p"), key: "d1")
            } catch let refusal as APIRefusal { return refusal }
            throw APIClientError.invalidResponse
        }
        let expired = #"{"error":{"code":"CONFLICT","message":"决定已过期","request_id":"fixture"}}"#
        let late = try await refusal(409, expired)
        #expect(late == APIRefusal(status: 409, code: "CONFLICT", message: "决定已过期"))
        let unproven = try await refusal(403, #"{"error":{"code":"HUMAN_PROOF_REQUIRED","request_id":"fixture"}}"#)
        #expect(unproven == APIRefusal(status: 403, code: "HUMAN_PROOF_REQUIRED", message: nil))
        let broken = try await refusal(502, "not a service body")
        #expect(broken == APIRefusal(status: 502, code: "INVALID_RESPONSE", message: nil))
        let receipt = #"{"id":"d1","context":"合成问题","options":["是","否"],"recommend":"是","action":null,"action_approve_option":null,"state":"answered","answer":"是","answered_by":"owner","answered_via":"mac_signed"}"#
        let answered = try await client(201, receipt).answer(decisionID: "d1", body: .init(answer: "是", proof: "p"), key: "d1")
        #expect(answered.state == "answered")
        // Only POST to session messages opts into the service reason.
        await #expect(throws: APIClientError.remote(status: 409, code: "CONFLICT")) {
            _ = try await client(409, expired).write(["v1", "decisions", "d1", "answer"],
                                                      body: AnpaiAPI.AnswerInput(answer: "是", proof: "p"), key: "d1", as: AnpaiAPI.Decision.self)
        }
        let conflict = #"{"error":{"code":"CONFLICT","message":"岗位说明摘要已变更。请保存新 Bot 版本后重试。","request_id":"secret"},"request_id":"secret"}"#
        let messages = ["v1", "sessions", "s1", "messages"]
        let input = AnpaiAPI.MessageInput(mid: "m", thread: "s1", to: "bot", kind: "question", body_ref: nil)
        do {
            _ = try await client(409, conflict).write(messages, body: input, key: "send", as: AnpaiAPI.SessionSendReceipt.self)
            Issue.record("message write should fail")
        } catch let error as APIClientError {
            #expect(error == .remoteWithMessage(status: 409, code: "CONFLICT",
                                                message: "岗位说明摘要已变更。请保存新 Bot 版本后重试。"))
        } catch { Issue.record("unexpected error") }
        for method in [APIClient.Method.put, .patch] {
            await #expect(throws: APIClientError.remote(status: 409, code: "CONFLICT")) {
                _ = try await client(409, conflict).write(messages, method: method, body: input,
                    key: "send", version: 1, as: AnpaiAPI.SessionSendReceipt.self)
            }
        }
    }
    @Test func requiredNullsAndPlainTextSurviveCodable() throws {
        let objects = try JSONSerialization.jsonObject(with: fixture("http.fixtures")) as! [[String: Any]]
        func roundTrip<T: Codable>(_ path: String, _ type: T.Type) throws {
            let object = objects.first { $0["path"] as? String == path && $0["method"] as? String == "get" }!["response"]!
            let decoded = try JSONDecoder().decode(type, from: JSONSerialization.data(withJSONObject: object))
            let encoded = try JSONSerialization.jsonObject(with: JSONEncoder().encode(decoded))
            #expect(NSDictionary(dictionary: object as! [String: Any]).isEqual(to: encoded as! [String: Any]))
        }
        try roundTrip("/v1/status", AnpaiAPI.Status.self)
        try roundTrip("/v1/snapshot", AnpaiAPI.Snapshot.self)
        try roundTrip("/v1/sessions/{id}/lease", AnpaiAPI.LeaseView.self)
        try roundTrip("/v1/bots", AnpaiAPI.Page<AnpaiAPI.Bot>.self)
        try roundTrip("/v1/sessions", AnpaiAPI.Page<AnpaiAPI.Session>.self)
        try roundTrip("/v1/decisions", AnpaiAPI.Page<AnpaiAPI.Decision>.self)
    }
    @Test func gapDuplicateDisconnectAndExpiredCursor() async throws {
        for epoch in ["fixture", "old-backup"] {
            let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
            let transport = try ReplayTransport()
            let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
            let stream = APIStream(client: client, restoredCursor: .init(epoch: epoch, seq: 0))
            let applied = Applied()
            do {
                try await stream.run(retryDelay: .zero) { update, cursor in
                    if cursor.seq == 8 { throw Stop() }
                    if case .event = update { applied.add(cursor.seq) }
                }
                Issue.record("stream should stop on application error")
            } catch is Stop {}
            #expect(applied.all == Array(1...7))
            #expect(await stream.cursor == .init(epoch: "fixture", seq: 7))
            #expect(await transport.connects == 2)
            #expect(await transport.expired == (epoch != "fixture"))
            let requests = await transport.requests
            #expect(requests.filter { $0.url?.path == "/v1/snapshot" }.count == (epoch == "fixture" ? 0 : 1))
            #expect(requests.allSatisfy { $0.value(forHTTPHeaderField: "Authorization") == "Bearer fixture-only" })
            #expect(requests.filter { $0.url!.scheme == "ws" }.last!.url!.query!.contains("after=6"))
        }
    }
    @Test(arguments: MalformedSource.allCases) fileprivate func malformedEventDoesNotBlockLaterEvents(_ source: MalformedSource) async throws {
        let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
        let transport = try ReplayTransport(malformedSource: source)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let stream = APIStream(client: client, restoredCursor: .init(epoch: "fixture", seq: 0))
        let applied = Applied(), skipped = Applied()
        let skippedSeq = (source == .http || source == .httpWithoutCheckpoint) ? 2 : 7
        do {
            try await stream.run(retryDelay: .zero) { update, cursor in
                if case .event = update { applied.add(cursor.seq) }
                if case .skipped(let checkpoint, _, _) = update {
                    #expect(checkpoint == cursor)
                    skipped.add(cursor.seq)
                }
                if cursor.seq == 8 { throw Stop() }
            }
        } catch is Stop {}
        #expect(applied.all == (1...8).filter { $0 != skippedSeq })
        #expect(skipped.all == [skippedSeq])
        #expect(await stream.cursor?.seq == 7)
        #expect(await transport.connects == 2)
    }
    @Test func newEpochAcceptsSparseHTTPStartAndDeduplicatesSocket() async throws {
        let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
        let transport = try ReplayTransport()
        await transport.startAtFive()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let stream = APIStream(client: client, restoredCursor: .init(epoch: "old", seq: 99))
        let applied = Applied()
        await #expect(throws: Stop.self) {
            try await stream.run { _, cursor in
                applied.add(cursor.seq)
                if cursor.seq == 7 { throw Stop() }
            }
        }
        #expect(applied.all == [0, 5, 6, 7])
        #expect(await transport.requests.filter { $0.url?.path == "/v1/snapshot" }.count == 1)
    }

    @Test func newEpochVerifiesSparseLastPageAndAppliesOutputOnce() async throws {
        let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
        let transport = try ReplayTransport()
        await transport.startAtFive(broken: "sparse-last")
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let stream = APIStream(client: client, restoredCursor: .init(epoch: "old", seq: 99))
        let snapshots = Applied(), outputs = Applied()
        await #expect(throws: Stop.self) {
            try await stream.run(retryDelay: .zero) { update, cursor in
                if case .snapshot = update { snapshots.add(cursor.seq) }
                if case .event(let event) = update, case .output(let output) = event.payload {
                    #expect(output.chunk == "tail")
                    outputs.add(cursor.seq)
                }
                if cursor.seq == 7 { throw Stop() }
            }
        }
        #expect(snapshots.all == [0])
        #expect(outputs.all == [5])
        #expect(await stream.cursor == .init(epoch: "fixture", seq: 6))
        #expect(await transport.requests.filter { $0.url?.path == "/v1/snapshot" }.count == 2)
    }

    @Test(arguments: [1, 2]) func retriesDamagedReplayAndRebasesAfterTwoFailures(_ failures: Int) async throws {
        let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
        let transport = try ReplayTransport(damagedReplayReads: failures)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let stream = APIStream(client: client, restoredCursor: .init(epoch: "fixture", seq: 0))
        let snapshots = Applied(), gaps = Applied(), applied = Applied()
        await #expect(throws: Stop.self) {
            try await stream.run(retryDelay: .zero) { update, cursor in
                if cursor.seq == 6 { throw Stop() }
                switch update {
                case .snapshot: snapshots.add(cursor.seq)
                case .skipped(let gap, _, _):
                    #expect(gap == cursor)
                    gaps.add(gap.seq)
                case .event: applied.add(cursor.seq)
                }
            }
        }
        #expect(await transport.replayReads == 2)
        #expect(snapshots.all == (failures == 2 ? [2] : []))
        #expect(gaps.all == (failures == 2 ? [2] : []))
        #expect(applied.all == (failures == 2 ? Array(3...5) : Array(1...5)))
    }
    @Test(arguments: ["first", "last", "mismatch"])
    func unverifiedEpochStartRetriesSnapshotsWithoutCommitting(_ damage: String) async throws {
        let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
        let transport = try ReplayTransport()
        await transport.startAtFive(broken: damage)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let stream = APIStream(client: client)
        let applied = Applied()
        await #expect(throws: APIClientError.unverifiedStreamStart) {
            try await stream.run(retryDelay: .zero) { _, cursor in
                applied.add(cursor.seq)
                if cursor.seq > 6 { throw Stop() }
            }
        }
        #expect(applied.all.isEmpty)
        #expect(await stream.cursor == nil)
        #expect(await transport.requests.filter { $0.url?.path == "/v1/snapshot" }.count == (damage == "last" ? 6 : 3))
        #expect(await transport.connects == 0)
    }

    @Test func liveSnapshotKeepsGoodRowsInEveryCollection() async throws {
        let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
        let transport = try SnapshotRowsTransport()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let stream = APIStream(client: client)
        await #expect(throws: Stop.self) {
            try await stream.run { update, _ in
                if case .snapshot(let snapshot) = update {
                    #expect(snapshot.objects.bots.count == 1)
                    #expect(snapshot.objects.sessions.count == 1)
                    #expect(snapshot.objects.decisions.count == 1)
                    #expect(snapshot.objects.tasks.count == 1)
                    #expect(snapshot.objects.events?.count == 1)
                    #expect(snapshot.unreadableRows == 5 && snapshot.unreadableDecisions == 1 && snapshot.unreadableSessions == 1)
                } else { Issue.record("expected the initial snapshot") }
                throw Stop()
            }
        }
    }
    @Test func mockHTTPModelsWritesCookieAndPlainText() async throws {
        let process = Process(); let output = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/env")
        process.arguments = [ProcessInfo.processInfo.environment["ANPAI_CONTRACT_PYTHON"] ?? "python3.12", "-u", "-c",
            "from contracts.mock_service import Handler, ThreadingHTTPServer; s=ThreadingHTTPServer(('127.0.0.1',0),Handler); print(s.server_port,flush=True); s.serve_forever()"]
        process.currentDirectoryURL = contractRoot; process.standardOutput = output
        try process.run(); defer { process.terminate(); process.waitUntilExit() }
        let portText = String(decoding: try mockServiceReply(output.fileHandleForReading), as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)
        let port = try #require(Int(portText))
        let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
        let recorder = CookieRecorder()
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:\(port)")!, tokenFile: token, transport: recorder)
        #expect(try await client.status().contract_version == "1.0.0-draft.1")
        #expect(try await client.snapshot().epoch == "fixture")
        #expect(try await client.get(["v1", "bots"], as: AnpaiAPI.Page<AnpaiAPI.Bot>.self).items.count > 0)
        #expect(try await client.get(["v1", "sessions"], as: AnpaiAPI.Page<AnpaiAPI.Session>.self).items.count > 0)
        #expect(try await client.get(["v1", "decisions"], as: AnpaiAPI.Page<AnpaiAPI.Decision>.self).items.count > 0)
        let page = try await client.events(after: .init(epoch: "fixture", seq: 0), limit: 2)
        #expect(page.items.map(\.seq) == [1, 2] && page.next_after == 2)
        let security = try JSONSerialization.jsonObject(with: fixture("security.fixtures"))
        let text = "中文🙂\n<script>evil()</script><img src='https://invalid.test/a'>javascript:evil()\n\(security)"
        let body = AnpaiAPI.ContentInput(text: text, media_type: "text/plain")
        let ref = try await client.write(["v1", "content"], body: body, key: "upload", as: AnpaiAPI.Ref.self)
        #expect(try await client.write(["v1", "content"], body: body, key: "upload", as: AnpaiAPI.Ref.self) == ref)
        #expect(try await client.get(["v1", "content", ref.sha256], as: AnpaiAPI.Content.self).text == text)
        let lease = try await client.write(["v1", "sessions", "fixture", "lease", "acquire"], body: AnpaiAPI.LeaseRequest(holder: "window"), key: "lease", as: AnpaiAPI.LeaseView.self)
        let message = AnpaiAPI.MessageInput(mid: "swift-mid", thread: "swift-thread", to: "fixture", kind: "notice", body_ref: ref)
        let receipt = try await client.write(["v1", "sessions", "fixture", "messages"], body: message, key: "send", lease: .init(lease_id: lease.lease_id!, generation: lease.generation), as: AnpaiAPI.SessionSendReceipt.self)
        #expect(receipt.turn.state == "running")
        #expect(try await client.get(["v1", "sessions", "fixture", "messages"], as: AnpaiAPI.Page<AnpaiAPI.SessionMessage>.self).items.count == 1)
        do {
            _ = try await client.write(["v1", "content"], body: AnpaiAPI.ContentInput(text: "changed", media_type: "text/plain"), key: "upload", as: AnpaiAPI.Ref.self)
            Issue.record("same key with changed content must conflict")
        } catch let error as APIClientError { #expect(error == .remote(status: 409, code: "IDEMPOTENCY_CONFLICT")) }
        _ = try await client.subscribe(after: .init(epoch: "fixture", seq: 2), authentication: .cookie)
        let ws = try #require(await recorder.websocket)
        #expect(ws.value(forHTTPHeaderField: "Authorization") == nil)
        #expect(ws.value(forHTTPHeaderField: "Cookie") == "anpai_browser=fixture-ws-only")
        #expect(ws.url!.scheme == "ws" && !ws.url!.absoluteString.contains("fixture-ws-only"))
        #expect(try await client.status().service.isEmpty == false) // HTTP still uses bearer after cookie bootstrap.
    }
}
/// The catalog shape and the plain shape, and a service that refuses the catalog query.
private actor CatalogRefusedTransport: APITransport {
    private(set) var queries: [String] = []
    let items: [[String: Any]]
    init(items: [[String: Any]]) { self.items = items }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let parts = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)!
        queries.append((parts.queryItems ?? []).map { "\($0.name)=\($0.value ?? "")" }.joined(separator: "&"))
        let refused = request.url!.query?.contains("catalog=1") == true
        let body: Any = refused
            ? ["error": ["code": "INVALID_REQUEST", "message": "m", "request_id": "r"]]
            : ["items": items]
        return (try JSONSerialization.data(withJSONObject: body),
                HTTPURLResponse(url: request.url!, statusCode: refused ? 400 : 200, httpVersion: nil, headerFields: nil)!)
    }
}

private func plainCapabilities() -> [String: Any] {
    [
        "resume": NSNull(), "stream_json": NSNull(), "interrupt": NSNull(), "json_schema": NSNull(),
        "sandbox": "unknown", "native_resume_exclusive": NSNull(), "plan_mode_read_only": NSNull(),
        "service_lease_required": true,
    ]
}

extension APIClientTests {
    @Test func catalogItemsCarryModelsEffortsAndErrorsAndLegacyItemsStayPlain() throws {
        let catalog: [String: Any] = ["items": [[
            "id": "opencode", "version": NSNull(), "unavailable_reason": NSNull(), "capabilities": plainCapabilities(),
            "models": [["id": "jwipc/deepseek-v4.1-flash", "source": "configured", "supported_efforts": ["low", "high"]],
                       ["id": "jwipc/deepseek-v4.1-flash", "source": "bundled"],
                       ["id": "opencode/gpt-5", "source": "bundled"]],
            "supported_efforts": ["default", "low", "medium", "high"],
            "model_discovery_error": "timeout",
        ]]]
        let decoded = try JSONDecoder().decode(ConnectorList.self, from: JSONSerialization.data(withJSONObject: catalog))
        let item = try #require(decoded.items.first)
        #expect(item.supported_efforts == ["default", "low", "medium", "high"])
        #expect(item.model_discovery_error == "timeout")
        // The same id twice keeps the first spelling and its source.
        #expect(item.catalogModels?.map(\.id) == ["jwipc/deepseek-v4.1-flash", "opencode/gpt-5"])
        #expect(item.catalogModels?.first?.source == "configured")
        #expect(item.catalogModels?.first?.supported_efforts == ["low", "high"])

        let legacy: [String: Any] = ["items": [["id": "claude-code", "version": NSNull(),
                                             "unavailable_reason": NSNull(), "capabilities": plainCapabilities()]]]
        let plain = try JSONDecoder().decode(ConnectorList.self, from: JSONSerialization.data(withJSONObject: legacy))
        #expect(plain.items.first?.models == nil)
        #expect(plain.items.first?.supported_efforts == nil)
        #expect(plain.items.first?.model_discovery_error == nil)
        #expect(plain.items.first?.catalogModels == nil)
    }

    @Test func aServiceThatRefusesTheCatalogQueryFallsBackToThePlainList() async throws {
        let token = try tokenFile(); defer { try? FileManager.default.removeItem(at: token) }
        let transport = CatalogRefusedTransport(items: [["id": "codex", "version": NSNull(),
                                                         "unavailable_reason": NSNull(), "capabilities": plainCapabilities()]])
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        let items = try await client.connectorsCatalog()
        #expect(items.map(\.id) == ["codex"])
        #expect(await transport.queries == ["catalog=1", ""])
    }
}

private actor CookieRecorder: APITransport {
    let real = APILocalTransport()
    var websocket: URLRequest?
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        try await real.data(for: request)
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        websocket = request
        return FakeSocket([])
    }
}
