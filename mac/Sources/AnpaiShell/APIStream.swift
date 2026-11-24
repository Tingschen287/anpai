import Foundation

/// One serialized consumer owns application and cursor advancement. Persist a cursor
/// only together with the corresponding applied state; otherwise start with a snapshot.
public actor APIStream {
    public enum Update: Sendable {
        case snapshot(AnpaiAPI.Snapshot)
        case event(AnpaiAPI.StreamEvent)
        case skipped(AnpaiAPI.Cursor, sessionID: String?, turnID: String?)
    }
    public private(set) var cursor: AnpaiAPI.Cursor?
    private let client: APIClient
    private var running = false
    public init(client: APIClient, restoredCursor: AnpaiAPI.Cursor? = nil) {
        self.client = client; cursor = restoredCursor
    }
    /// `apply` must atomically commit the update and its checkpoint, or throw without
    /// side effects. Application failures stop the stream.
    public func run(authentication: APIClient.StreamAuthentication = .bearer,
                    retryDelay: Duration = .seconds(1),
                    onReconnect: @Sendable () -> Void = {},
                    onConnected: @Sendable () -> Void = {},
                    apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) async throws {
        guard !running else { throw APIClientError.streamAlreadyRunning }
        running = true
        defer { running = false }
        var failedStarts = 0
        var recoveringPage = false
        var reconnecting = false
        var notifiedReconnect = false
        while true {
            try Task.checkCancellation()
            do {
                if recoveringPage, let previous = cursor {
                    let snapshot = try await client.streamSnapshot()
                    let next = AnpaiAPI.Cursor(epoch: snapshot.epoch, seq: snapshot.high_watermark)
                    guard next.epoch != previous.epoch || next.seq >= previous.seq else {
                        throw APIClientError.invalidResponse
                    }
                    try commit(.snapshot(snapshot), next, apply)
                    try commit(.skipped(next, sessionID: nil, turnID: nil), next, apply)
                    recoveringPage = false
                } else if cursor == nil {
                    let snapshot = try await client.streamSnapshot()
                    let next = AnpaiAPI.Cursor(epoch: snapshot.epoch, seq: snapshot.high_watermark)
                    let page = try await client.streamRecords(after: next)
                    var startWatermark: Int?
                    if next.seq == 0, page.next_after == nil,
                       let first = page.items.first, first.epoch == next.epoch, let seq = first.seq, seq > 1 {
                        let latest = try await client.streamSnapshot()
                        guard latest.epoch == next.epoch else { throw APIClientError.invalidResponse }
                        startWatermark = latest.high_watermark
                    }
                    let checkpoints = try page.checkpoints(after: next, verifyingStart: true, startWatermark: startWatermark)
                    try commit(.snapshot(snapshot), next, apply)
                    try consume(page, checkpoints: checkpoints, apply)
                    if page.next_after != nil { try await catchUp(apply) }
                    failedStarts = 0
                } else {
                    try await catchUp(apply)
                }
                let socket = try await client.subscribe(after: cursor!, authentication: authentication)
                defer { socket.close() }
                onConnected()
                if reconnecting && !notifiedReconnect {
                    onReconnect()
                    notifiedReconnect = true
                }
                try await withTaskCancellationHandler {
                    while true {
                        try Task.checkCancellation()
                        let frame = try await socket.receive()
                        try Task.checkCancellation()
                        reconnecting = false
                        notifiedReconnect = false
                        guard let record = try? JSONDecoder().decode(StreamRecord.self, from: frame),
                              let epoch = record.epoch, let seq = record.seq else {
                            // Only ordered HTTP replay can locate a frame without a checkpoint.
                            try await catchUp(apply)
                            continue
                        }
                        try checkEpoch(epoch)
                        if seq - 1 > cursor!.seq { try await catchUp(apply) }
                        try consume(record, seq: seq, apply)
                    }
                } onCancel: { socket.close() }
            } catch let error as ApplicationFailure {
                throw error.underlying
            } catch is DamagedReplayPage {
                recoveringPage = true
                reconnecting = true
            } catch let error where cursor == nil && !(error is CancellationError) {
                try Task.checkCancellation()
                failedStarts += 1
                guard failedStarts < 3 else { throw APIClientError.unverifiedStreamStart }
                try await Task.sleep(for: retryDelay * failedStarts)
            } catch APIClientError.remote(status: 410, code: "CURSOR_EXPIRED") {
                cursor = nil
                recoveringPage = false
                reconnecting = true
            } catch is URLError {
                reconnecting = true
                try Task.checkCancellation()
                try await Task.sleep(for: retryDelay)
            }
        }
    }
    private struct ApplicationFailure: Error { let underlying: any Error }
    private struct DamagedReplayPage: Error {}
    private func commit(_ update: Update, _ next: AnpaiAPI.Cursor,
                        _ apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) throws {
        try Task.checkCancellation()
        do { try apply(update, next) } catch { throw ApplicationFailure(underlying: error) }
        cursor = next
    }
    private func checkEpoch(_ epoch: String) throws {
        guard epoch == cursor!.epoch else { throw APIClientError.remote(status: 410, code: "CURSOR_EXPIRED") }
    }
    private func consume(_ record: StreamRecord, seq: Int, http: Bool = false,
                         _ apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) throws {
        if let epoch = record.epoch { try checkEpoch(epoch) }
        if seq <= cursor!.seq { return }
        guard http || seq - 1 == cursor!.seq else { throw APIClientError.invalidResponse }
        let next = AnpaiAPI.Cursor(epoch: cursor!.epoch, seq: seq)
        let update = record.event.map(Update.event) ?? .skipped(
            next, sessionID: record.sessionID, turnID: record.turnID)
        try commit(update, next, apply)
    }
    private func consume(_ page: StreamPage, checkpoints: [Int],
                         _ apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) throws {
        for (record, seq) in zip(page.items, checkpoints) {
            try consume(record, seq: seq, http: true, apply)
        }
    }
    private func catchUp(_ apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) async throws {
        var failedPage: AnpaiAPI.Cursor?
        while true {
            try Task.checkCancellation()
            let before = cursor!
            let page = try await client.streamRecords(after: before)
            let checkpoints: [Int]
            do {
                checkpoints = try page.checkpoints(after: before)
            } catch APIClientError.invalidResponse {
                if failedPage == before { throw DamagedReplayPage() }
                failedPage = before
                continue
            }
            failedPage = nil
            try consume(page, checkpoints: checkpoints, apply)
            guard page.next_after != nil else { return }
        }
    }
}

/// Read the checkpoint independently so a broken payload still occupies its slot.
struct StreamRecord: Decodable, Sendable {
    let event: AnpaiAPI.StreamEvent?
    let epoch: String?
    let seq: Int?
    let sessionID: String?
    let turnID: String?

    private enum Key: String, CodingKey { case epoch, seq, type, data, session_id, turn_id, id }
    init(from decoder: any Decoder) {
        event = try? AnpaiAPI.StreamEvent(from: decoder)
        let header = try? decoder.container(keyedBy: Key.self)
        let rawEpoch = try? header?.decode(String.self, forKey: .epoch)
        let rawSeq = try? header?.decode(Int.self, forKey: .seq)
        epoch = rawEpoch.flatMap { $0.isEmpty ? nil : $0 }
        seq = rawSeq.flatMap { $0 > 0 ? $0 : nil }
        let data = try? header?.nestedContainer(keyedBy: Key.self, forKey: .data)
        let type = try? header?.decode(String.self, forKey: .type)
        let rawSession = try? data?.decode(String.self, forKey: type == "session.state" ? .id : .session_id)
        sessionID = rawSession.flatMap { $0.isEmpty ? nil : $0 }
        turnID = try? data?.decode(String.self, forKey: .turn_id)
    }
}

struct StreamPage: Decodable, Sendable {
    let items: [StreamRecord]
    @AnpaiAPI.Null var next_after: Int?

    func checkpoints(after cursor: AnpaiAPI.Cursor, verifyingStart: Bool = false,
                     startWatermark: Int? = nil) throws -> [Int] {
        if verifyingStart, let first = items.first, first.seq == nil { throw APIClientError.invalidResponse }
        var last = cursor.seq
        let checkpoints = try items.map { record in
            if let epoch = record.epoch, epoch != cursor.epoch {
                throw APIClientError.remote(status: 410, code: "CURSOR_EXPIRED")
            }
            guard last < Int.max else { throw APIClientError.invalidResponse }
            let seq = record.seq ?? last + 1
            // A page checkpoint or later snapshot corroborates a sparse start.
            let anchoredStart = last == 0 && record.epoch == cursor.epoch && (next_after != nil || startWatermark != nil)
            guard seq == last + 1 || anchoredStart else {
                throw APIClientError.invalidResponse
            }
            last = seq
            return seq
        }
        if let next_after, next_after != last || last <= cursor.seq { throw APIClientError.invalidResponse }
        if let startWatermark, last > startWatermark { throw APIClientError.invalidResponse }
        return checkpoints
    }
}

struct AvailableRow<Value: Decodable & Sendable>: Decodable, Sendable {
    let value: Value?
    init(from decoder: any Decoder) { value = try? Value(from: decoder) }
}

struct AvailablePage<Value: Decodable & Sendable>: Decodable, Sendable {
    let items: [AvailableRow<Value>]
    @AnpaiAPI.Null var next_after: Int?
    var values: [Value] { items.compactMap(\.value) }
    var failures: Int { items.count { $0.value == nil } }
}

/// Validate the snapshot envelope and count unreadable entries without retaining their contents.
private struct StreamSnapshot: Decodable, Sendable {
    let value: AnpaiAPI.Snapshot
    private enum Key: String, CodingKey {
        case epoch, high_watermark, objects, bots, sessions, tasks, decisions, events
    }
    init(from decoder: any Decoder) throws {
        let header = try decoder.container(keyedBy: Key.self)
        let objects = try header.nestedContainer(keyedBy: Key.self, forKey: .objects)
        var failures = 0
        func rows<T: Decodable & Sendable>(_ key: Key, as: T.Type, optional: Bool = false) throws -> [T]? {
            let rows = optional ? try objects.decodeIfPresent([AvailableRow<T>].self, forKey: key)
                : try objects.decode([AvailableRow<T>].self, forKey: key)
            let values = rows?.compactMap(\.value)
            failures += (rows?.count ?? 0) - (values?.count ?? 0)
            return values
        }
        let decisions = try rows(.decisions, as: AnpaiAPI.Decision.self) ?? []
        let unreadableDecisions = failures
        let sessions = try rows(.sessions, as: AnpaiAPI.Session.self) ?? []
        let epoch = try header.decode(String.self, forKey: .epoch)
        let watermark = try header.decode(Int.self, forKey: .high_watermark)
        guard !epoch.isEmpty, watermark >= 0 else { throw APIClientError.invalidResponse }
        let unreadableSessions = failures - unreadableDecisions
        var snapshot = try AnpaiAPI.Snapshot(
            epoch: epoch, high_watermark: watermark,
            objects: .init(
                bots: rows(.bots, as: AnpaiAPI.Bot.self) ?? [],
                sessions: sessions,
                tasks: rows(.tasks, as: AnpaiAPI.Task.self) ?? [],
                decisions: decisions,
                events: rows(.events, as: AnpaiAPI.Event.self, optional: true)
            )
        )
        snapshot.unreadableRows = failures
        snapshot.unreadableDecisions = unreadableDecisions
        snapshot.unreadableSessions = unreadableSessions
        value = snapshot
    }
}

extension APIClient {
    func streamRecords(after cursor: AnpaiAPI.Cursor, limit: Int = 50) async throws -> StreamPage {
        try await get(["v1", "stream", "events"],
                      query: ["epoch": cursor.epoch, "after": String(cursor.seq), "limit": String(limit)],
                      as: StreamPage.self)
    }
    func streamSnapshot() async throws -> AnpaiAPI.Snapshot {
        try await get(["v1", "snapshot"], as: StreamSnapshot.self).value
    }
}
