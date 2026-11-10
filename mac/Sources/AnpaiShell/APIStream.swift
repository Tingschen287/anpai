import Foundation

/// One serialized consumer owns application and cursor advancement. Persist a cursor
/// only together with the corresponding applied state; otherwise start with a snapshot.
public actor APIStream {
    public enum Update: Sendable { case snapshot(AnpaiAPI.Snapshot), event(AnpaiAPI.StreamEvent) }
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
                    let snapshot = try await client.snapshot()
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
                        let event = try JSONDecoder().decode(AnpaiAPI.StreamEvent.self, from: await socket.receive())
                        if event.epoch != cursor!.epoch { throw APIClientError.remote(status: 410, code: "CURSOR_EXPIRED") }
                        if event.seq > cursor!.seq + 1 { try await catchUp(apply) }
                        try consume(event, apply)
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
    private func consume(_ event: AnpaiAPI.StreamEvent,
                         _ apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) throws {
        guard event.epoch == cursor!.epoch else { throw APIClientError.remote(status: 410, code: "CURSOR_EXPIRED") }
        if event.seq <= cursor!.seq { return }
        guard event.seq == cursor!.seq + 1 else { throw APIClientError.invalidResponse }
        try commit(.event(event), .init(epoch: event.epoch, seq: event.seq), apply)
    }
    private func catchUp(_ apply: @Sendable (Update, AnpaiAPI.Cursor) throws -> Void) async throws {
        while true {
            let before = cursor!
            let page = try await client.events(after: before)
            for event in page.items { try consume(event, apply) }
            guard let next = page.next_after else { return }
            guard next == cursor!.seq, next > before.seq else { throw APIClientError.invalidResponse }
        }
    }
}
