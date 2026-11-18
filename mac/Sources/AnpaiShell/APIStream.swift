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
    /// side effects. Application failures stop the stream; only transport loss retries.
    public func run(authentication: APIClient.StreamAuthentication = .bearer,
                    retryDelay: Duration = .seconds(1),
                    apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) async throws {
        guard !running else { throw APIClientError.streamAlreadyRunning }
        running = true
        defer { running = false }
        while true {
            try Task.checkCancellation()
            do {
                if cursor == nil {
                    let snapshot = try await client.streamSnapshot()
                    let next = AnpaiAPI.Cursor(epoch: snapshot.epoch, seq: snapshot.high_watermark)
                    guard !next.epoch.isEmpty, next.seq >= 0 else { throw APIClientError.invalidResponse }
                    try commit(.snapshot(snapshot), next, apply)
                }
                try await catchUp(apply)
                let socket = try await client.subscribe(after: cursor!, authentication: authentication)
                defer { socket.close() }
                try await withTaskCancellationHandler {
                    while true {
                        try Task.checkCancellation()
                        let frame = try await socket.receive()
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
            } catch APIClientError.remote(status: 410, code: "CURSOR_EXPIRED") {
                cursor = nil
            } catch is URLError {
                try Task.checkCancellation()
                try await Task.sleep(for: retryDelay)
            }
        }
    }
    private struct ApplicationFailure: Error { let underlying: any Error }
    private func commit(_ update: Update, _ next: AnpaiAPI.Cursor,
                        _ apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) throws {
        do { try apply(update, next) } catch { throw ApplicationFailure(underlying: error) }
        cursor = next
    }
    private func checkEpoch(_ epoch: String) throws {
        guard epoch == cursor!.epoch else { throw APIClientError.remote(status: 410, code: "CURSOR_EXPIRED") }
    }
    private func consume(_ record: StreamRecord, seq: Int,
                         _ apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) throws {
        if let epoch = record.epoch { try checkEpoch(epoch) }
        if seq <= cursor!.seq { return }
        guard seq - 1 == cursor!.seq else { throw APIClientError.invalidResponse }
        let next = AnpaiAPI.Cursor(epoch: cursor!.epoch, seq: seq)
        let update = record.event.map(Update.event) ?? .skipped(next, sessionID: record.sessionID, turnID: record.turnID)
        try commit(update, next, apply)
    }
    private func catchUp(_ apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) async throws {
        while true {
            let before = cursor!
            let page = try await client.streamRecords(after: before)
            for record in page.items {
                // The unfiltered page starts immediately after the requested checkpoint.
                guard let seq = record.seq ?? (cursor!.seq < Int.max ? cursor!.seq + 1 : nil) else {
                    throw APIClientError.invalidResponse
                }
                try consume(record, seq: seq, apply)
            }
            guard let next = page.next_after else { return }
            guard next == cursor!.seq, next > before.seq else { throw APIClientError.invalidResponse }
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
}

private struct AvailableRow<Value: Decodable>: Decodable {
    let value: Value?
    init(from decoder: any Decoder) { value = try? Value(from: decoder) }
}

/// Keep the top-level snapshot and conversation state strict. A bad entry in
/// one of the sidebar collections must not prevent the stream from starting.
private struct StreamSnapshot: Decodable, Sendable {
    let value: AnpaiAPI.Snapshot
    private enum Key: String, CodingKey {
        case epoch, high_watermark, objects, bots, sessions, tasks, decisions, events
    }
    init(from decoder: any Decoder) throws {
        let header = try decoder.container(keyedBy: Key.self)
        let objects = try header.nestedContainer(keyedBy: Key.self, forKey: .objects)
        value = try AnpaiAPI.Snapshot(
            epoch: header.decode(String.self, forKey: .epoch),
            high_watermark: header.decode(Int.self, forKey: .high_watermark),
            objects: .init(
                bots: objects.decode([AvailableRow<AnpaiAPI.Bot>].self, forKey: .bots).compactMap(\.value),
                sessions: objects.decode([AnpaiAPI.Session].self, forKey: .sessions),
                tasks: objects.decode([AvailableRow<AnpaiAPI.Task>].self, forKey: .tasks).compactMap(\.value),
                decisions: objects.decode([AnpaiAPI.Decision].self, forKey: .decisions),
                events: objects.decodeIfPresent([AvailableRow<AnpaiAPI.Event>].self, forKey: .events)?.compactMap(\.value)
            )
        )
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
