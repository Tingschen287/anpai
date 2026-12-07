import Foundation
import Observation

/// APIStream's synchronous checkpoint first enters this ordered mailbox.
private final class StreamMailbox: @unchecked Sendable {
    private let lock = NSLock()
    private var updates: [APIStream.Update] = []
    func put(_ update: APIStream.Update) { lock.lock(); updates.append(update); lock.unlock() }
    func take() -> [APIStream.Update] {
        lock.lock(); defer { lock.unlock() }
        let result = updates; updates.removeAll(); return result
    }
}

@MainActor @Observable
final class ConversationModel {
    struct History: Identifiable, Equatable {
        let id: String
        var text: String
        let outgoing: Bool
        var turnID: String? = nil
        var failedBody: AnpaiAPI.Ref? = nil
    }
    struct StreamGap: Identifiable, Equatable {
        let cursor: AnpaiAPI.Cursor
        let sessionID: String, turnID: String?, anchor: String?
        var id: String { cursor.epoch + ":" + String(cursor.seq) }
    }
    struct Turn: Identifiable, Equatable {
        enum Kind { case unknown, conversation, background }

        let id: String, sessionID: String
        var chunks: [Int: String] = [:]
        var tools: [ToolActivity] = []
        var toolEvents: [Int: AnpaiAPI.TurnEvent] = [:]
        var state = "running"
        var failureReason: String?
        var inputMID: String?
        var kind: Kind = .unknown
        var text: String { chunks.keys.sorted().compactMap { chunks[$0] }.joined() }
    }
    private struct PendingSend {
        let sessionID: String, input: AnpaiAPI.MessageInput, key: String
    }
    private struct PendingAnswer {
        let decisionID: String, body: AnpaiAPI.AnswerInput
    }
    private struct PendingResume {
        let sessionID: String, body: AnpaiAPI.ResumeInput, key: String
    }
    private struct InboxRecovery: Decodable, Sendable {
        let id: String, recipient_bot_id: String, service_generation: String, state: String
    }
    private struct InboxPage: Decodable, Sendable {
        let recovery: InboxRecovery?
        private enum CodingKeys: String, CodingKey { case recovery }
        init(from decoder: Decoder) throws {
            let values = try decoder.container(keyedBy: CodingKeys.self)
            recovery = try values.decode(InboxRecovery?.self, forKey: .recovery)
        }
    }
    private struct InboxResumeInput: Encodable, Sendable {
        let recovery_id: String, confirm: Bool, proof: String
    }
    private struct PendingInboxResume {
        let recoveryID: String, body: InboxResumeInput, key: String
    }
    private struct PendingStart {
        let body: AnpaiAPI.SessionInput, key: String
    }
    private struct TurnKey: Hashable {
        let sessionID: String, turnID: String
    }
    private struct PendingInterrupt {
        let sessionID: String, turnID: String, key: String
        var conflicts = 0
        var baseline: AnpaiAPI.Cursor?
        var mayHaveBeenDispatched = false
        var ambiguousRetry = false
        var runProof: String?
        var turnKey: TurnKey { .init(sessionID: sessionID, turnID: turnID) }
    }
    private struct InterruptFailure { let reason: String? }
    let client: APIClient
    let work: WorkModel
    let events: EventModel
    private let proof: any HumanProofProviding
    private var streamMailbox: StreamMailbox?
    private var connectionGeneration = 0
    private struct HeldLease {
        var handle: AnpaiAPI.LeaseHandle
        var expires: Date
        var renewAt: Date
        var uncertain = false
    }
    private var leases: [String: HeldLease] = [:]
    // Resume changes the ledger Session, not the input resource. Only the newest
    // Session owns renewal; older IDs authenticate status reads with that fence.
    private var leaseOwners: [String: String] = [:]
    private func leaseOwner(_ id: String) -> String { leaseOwners[id] ?? id }
    private func displaysLease(_ id: String) -> Bool {
        selectedSessionID.map { leaseOwner($0) == leaseOwner(id) } ?? false
    }
    private func transferLease(from old: String, to new: String) {
        guard old != new else { return }
        let owner = leaseOwner(old)
        if let held = leases.removeValue(forKey: owner) { leases[new] = held }
        for alias in Array(leaseOwners.keys) where leaseOwners[alias] == owner { leaseOwners[alias] = new }
        leaseOwners[owner] = new; leaseOwners[old] = new
    }
    private func conversationSessions(_ id: String) -> [AnpaiAPI.Session] {
        guard let selected = sessions.first(where: { $0.id == id }) else { return [] }
        return sessions.filter {
            $0.id == id || (selected.cli_session_id != nil && $0.cli_session_id == selected.cli_session_id
                           && $0.cli == selected.cli && $0.bot_id == selected.bot_id)
        }
    }
    private let now: () -> Date
    /// Waits out a failed calibration's backoff. Tests substitute a pause they release themselves.
    private let pause: @Sendable (Duration) async throws -> Void
    private let calibrations = InFlightLoads()
    private let polls = InFlightLoads()
    private let interruptRetries = InFlightLoads()
    private var leaseChecking = false
    var leaseStatus: String?
    private var pendingSend: PendingSend?
    private var pendingAnswer: PendingAnswer?
    private var pendingResume: PendingResume?
    private var inboxRecovery: InboxRecovery?
    private var pendingInboxResumes: [String: PendingInboxResume] = [:]
    private var inboxInFlight: Set<String> = []
    private var inboxGeneration = 0
    private var pendingStart: PendingStart?
    private var pendingInterrupts: [TurnKey: PendingInterrupt] = [:]
    private var acceptedInterrupts: [TurnKey: PendingInterrupt] = [:]
    private var interruptInFlight: Set<String> = []
    private var deferredInterruptFailures: [String: InterruptFailure] = [:]
    private var seenInterruptFailures: Set<String> = []
    private var interruptCursors: [String: AnpaiAPI.Cursor] = [:]
    private var interruptMessages: [TurnKey: String] = [:]
    private var displayedInterruptMessage: TurnKey?
    private var polling: Set<String> = []
    private var historyGeneration = 0
    private var replayCursor: AnpaiAPI.Cursor?
    private var replayedSessions: Set<String> = []
    private var seenStreamGaps: Set<String> = []
    private var calibrationPending: [String?: AnpaiAPI.Cursor] = [:]
    private var decisionCalibrationPending: AnpaiAPI.Cursor?
    private var calibrationTask: Task<Void, Never>?
    private var sessionSnapshotCursor: AnpaiAPI.Cursor?
    private var decisionSnapshotCursor: AnpaiAPI.Cursor?
    private var streamDecisionCursors: [String: AnpaiAPI.Cursor] = [:]
    var unreadableSnapshotRows = 0
    var unreadableMessages = 0
    private var streamGaps: [StreamGap] = []
    private var streamSessionCursors: [String: AnpaiAPI.Cursor] = [:]
    private var retryingBodies: Set<String> = []
    var bots: [AnpaiAPI.Bot] = []
    var sessions: [AnpaiAPI.Session] = []
    var decisions: [AnpaiAPI.Decision] = []
    var focusedDecisionID: String?
    var selectedBotID: String?
    var selectedSessionID: String?
    var history: [History] = []
    var turns: [Turn] = []
    var draft = ""
    var connection = "连接中"
    var message: String?
    var inboxFeedback: String?
    var inboxReadFailed = false
    var inboxChecking = false
    var busy = false
    var leaseHolder: String?
    var isReadOnly = false
    var retrySendAvailable: Bool { pendingSend != nil }
    var retryAnswerAvailable: Bool { pendingAnswer != nil }
    var retryResumeAvailable: Bool { pendingResume != nil }
    var retryInboxResumeAvailable: Bool {
        selectedBotID.map { pendingInboxResumes[$0] != nil } ?? false
    }
    var canRefreshInboxRecovery: Bool {
        inboxReadFailed || (inboxFeedback?.hasPrefix("恢复待送失败") ?? false)
    }
    var canResumeInbox: Bool {
        guard let bot = selectedBotID, selectedSession?.bot_id == bot else { return false }
        return pendingInboxResumes[bot] != nil ||
            (inboxRecovery?.recipient_bot_id == bot && inboxRecovery?.state == "pending")
    }
    var retryStartAvailable: Bool { pendingStart != nil }
    var retryInterruptAvailable: Bool {
        guard let turn = activeTurn else { return false }
        return pendingInterrupts[.init(sessionID: turn.sessionID, turnID: turn.id)] != nil
    }
    var selectedSession: AnpaiAPI.Session? { sessions.first { $0.id == selectedSessionID } }
    var selectedBot: AnpaiAPI.Bot? { bots.first { $0.id == selectedBotID } }
    var canStartNewSession: Bool {
        selectedBot != nil && (selectedSession == nil || ["unknown", "ended"].contains(selectedSession!.state))
    }
    var currentTurns: [Turn] {
        let ids = Set(selectedSessionID.map { [$0] + conversationSessions($0).map(\.id) } ?? [])
        return turns.filter { ids.contains($0.sessionID) }
    }
    var currentStreamGaps: [StreamGap] {
        guard let id = selectedSessionID else { return [] }
        let ids = Set([id] + conversationSessions(id).map(\.id))
        return streamGaps.filter { ids.contains($0.sessionID) }
    }
    var activeTurn: Turn? { currentTurns.last { $0.sessionID == selectedSessionID && ["running", "cancel_pending", "unknown"].contains($0.state) } }
    var canSend: Bool {
        connection == "已连接" && selectedSession?.state == "idle" && !busy && !isReadOnly && activeTurn == nil && pendingSend == nil
    }
    init(client: APIClient, proof: any HumanProofProviding, now: @escaping () -> Date = Date.init,
         pause: @escaping @Sendable (Duration) async throws -> Void = { try await Task.sleep(for: $0) }) {
        self.client = client; self.proof = proof; self.now = now; self.pause = pause
        self.work = WorkModel(client: client)
        self.events = EventModel(client: client)
    }
    private func rejected(_ status: Int) -> Bool { (400..<500).contains(status) || status == 501 }
    private func rejected(_ error: APIClientError) -> Bool {
        if case .remote(let status, _) = error { return rejected(status) }
        return false
    }
    /// Why the service refused an answer: its own words when it gives a reason beyond the code
    /// (a late answer is told 决定已过期), the fixed texts otherwise.
    static func refusalMessage(code: String, reason: String?) -> String {
        if let reason, !reason.isEmpty, reason != code { return "答复失败 · " + String(DisplayText.clean(reason).prefix(160)) }
        return code == "HUMAN_PROOF_REQUIRED" ? "答复失败 · 证明过期或无效" : "答复失败 · 服务拒绝请求"
    }
    private func proofFailure(_ error: Error, action: String) -> String {
        guard let error = error as? HumanProofError else { return action + "失败 · 输入权或服务不可用" }
        switch error {
        case .unavailable: return action + "失败 · 连不上签名桥"
        case .identityMismatch: return action + "失败 · 身份不符"
        case .expired: return action + "失败 · 证明过期"
        case .rejected: return action + "失败 · 服务拒绝"
        case .invalidResponse: return action + "失败 · 签名桥响应无效"
        }
    }

    static func local() -> ConversationModel {
        let env = ProcessInfo.processInfo.environment
        let configuration = LocalServiceConfiguration(resources: Bundle.main.resourceURL ?? Bundle.main.bundleURL)
        let runtime = env["ANPAI_RUNTIME_DIR"] ?? configuration.dataDirectory.appendingPathComponent("run").path
        let client = try! APIClient(baseURL: configuration.endpoint, tokenFile: configuration.tokenFile)
        return ConversationModel(client: client, proof: HumanProofBridge(socketPath: runtime + "/human-proof.sock"))
    }
    func run() async {
        let client = client, mailbox = StreamMailbox()
        streamMailbox = mailbox
        scheduleCalibration()
        let streamTask = Task {
            let stream = APIStream(client: client)
            while !Task.isCancelled {
                let generation = connectionGeneration
                do {
                    try await stream.run(onReconnect: { [weak self] in
                        Task { @MainActor [weak self] in
                            guard self?.streamMailbox === mailbox else { return }
                            self?.scheduleCalibration(restart: true)
                        }
                    }) { [weak self] update, _ in
                        mailbox.put(update)
                        Task { @MainActor [weak self] in
                            guard self?.streamMailbox === mailbox else { return }
                            for update in mailbox.take() { self?.apply(update) }
                        }
                    }
                } catch is CancellationError { return }
                catch APIClientError.unverifiedStreamStart {
                    guard !Task.isCancelled else { return }
                    message = "实时连接失败"
                    while !Task.isCancelled, connectionGeneration == generation {
                        try? await Task.sleep(for: .seconds(1))
                    }
                } catch {
                    guard !Task.isCancelled else { return }
                    message = "实时连接失败"
                    try? await Task.sleep(for: .seconds(3))
                }
            }
        }
        let leaseTask = Task {
            while !Task.isCancelled {
                await maintainLease()
                try? await Task.sleep(for: .seconds(1))
            }
        }
        defer {
            streamTask.cancel(); leaseTask.cancel()
            if streamMailbox === mailbox {
                streamMailbox = nil
                cancelCalibration()
            }
        }
        while !Task.isCancelled {
            do {
                _ = try await client.status()
                guard !Task.isCancelled else { return }
                if connection == "服务不可用" {
                    connectionGeneration += 1
                    scheduleCalibration(restart: true)
                }
                connection = "已连接"
            } catch { if !Task.isCancelled { connection = "服务不可用" } }
            try? await Task.sleep(for: .seconds(5))
        }
    }
    func apply(_ update: APIStream.Update) {
        switch update {
        case .snapshot(let snapshot):
            let cursor = AnpaiAPI.Cursor(epoch: snapshot.epoch, seq: snapshot.high_watermark)
            let previousEpoch = replayCursor?.epoch ?? sessionSnapshotCursor?.epoch ?? decisionSnapshotCursor?.epoch
            if previousEpoch != snapshot.epoch {
                for i in turns.indices { turns[i].tools = []; turns[i].toolEvents = [:] }
                streamGaps.removeAll()
                seenStreamGaps.removeAll()
                sessions.removeAll(); streamSessionCursors.removeAll(); sessionSnapshotCursor = nil
                decisions.removeAll(); streamDecisionCursors.removeAll(); decisionSnapshotCursor = nil
                calibrationPending = calibrationPending.filter { $0.value.epoch == snapshot.epoch }
                if decisionCalibrationPending?.epoch != snapshot.epoch { decisionCalibrationPending = nil }
                cancelCalibration()
            }
            replayedSessions.removeAll()
            replayCursor = cursor
            bots = snapshot.objects.bots
            work.tasks = snapshot.objects.tasks
            work.bots = bots
            mergeConversationSnapshot(snapshot, cursor: cursor)
            events.replace(snapshot.objects.events ?? [])
            if message == "实时连接失败" { message = nil }
            if !bots.contains(where: { $0.id == selectedBotID }) {
                selectBot(bots.first?.id)
            } else if !sessions.contains(where: { $0.id == selectedSessionID && $0.bot_id == selectedBotID }) {
                selectBot(selectedBotID)
            } else if let id = selectedSessionID {
                Task { await loadHistory(id); await refreshInboxRecovery() }
            }
            scheduleCalibration()
        case .skipped(let cursor, let sessionID, let turnID):
            let gapID = cursor.epoch + ":" + String(cursor.seq)
            guard seenStreamGaps.insert(gapID).inserted else { return }
            if let id = sessionID ?? selectedSessionID {
                let selection = selectedSessionID ?? ""
                let anchor = id == selection || conversationSessions(selection).contains(where: { $0.id == id })
                    ? conversationRows.last?.id : nil
                streamGaps.append(.init(cursor: cursor, sessionID: id, turnID: turnID, anchor: anchor))
            }
            if !Self.covers(calibrationPending[sessionID], cursor) { calibrationPending[sessionID] = cursor }
            if !Self.covers(decisionCalibrationPending, cursor) { decisionCalibrationPending = cursor }
            scheduleCalibration()
        case .event(let stream):
            switch stream.payload {
            case .session(let session):
                let cursor = AnpaiAPI.Cursor(epoch: stream.epoch, seq: stream.seq)
                if !Self.covers(sessionSnapshotCursor, cursor), !Self.covers(streamSessionCursors[session.id], cursor) {
                    streamSessionCursors[session.id] = cursor
                    upsert(session)
                }
                if session.state == "unknown" { leases[session.id]?.uncertain = true }
                if session.id == selectedSessionID,
                   ["idle", "ended", "unknown"].contains(session.state) || (session.state == "busy" && activeTurn == nil) {
                    Task { await loadHistory(session.id) }
                }
            case .output(let output):
                recordOutput(output, index: turnIndex(output.turn_id, sessionID: output.session_id))
                poll(output.session_id, output.turn_id)
            case .turn(let event):
                let i = turnIndex(event.turn_id, sessionID: event.session_id)
                if event.kind == "tool_call" || event.kind == "tool_result" {
                    recordTool(event, seq: stream.seq, index: i)
                } else if event.kind == "error" {
                    if event.payload["code"] == .string("INTERRUPT_NOT_DISPATCHED") {
                        interruptNotDispatched(event, epoch: stream.epoch, seq: stream.seq)
                    } else {
                        recordFailureReason(event, index: i)
                        work.recordReason(event)
                    }
                }
                poll(event.session_id, event.turn_id)
            case .task(let task):
                work.update(task)
                if task.graph_ref != nil && task.id == work.selectedID {
                    Task { await work.refreshDetail() }
                }
            case .run(let run): work.update(run)
            case .event(let event): events.update(event)
            case .decisionCreated(let decision), .decisionAnswered(let decision), .decisionExpired(let decision):
                let cursor = AnpaiAPI.Cursor(epoch: stream.epoch, seq: stream.seq)
                if !Self.covers(decisionSnapshotCursor, cursor), !Self.covers(streamDecisionCursors[decision.id], cursor) {
                    streamDecisionCursors[decision.id] = cursor
                    upsert(decision); events.decisionChanged(decision)
                }
            case .botCreated(let bot), .botUpdated(let bot): botChanged(bot)
            default: break
            }
        }
    }
    private static func covers(_ newer: AnpaiAPI.Cursor?, _ older: AnpaiAPI.Cursor) -> Bool {
        newer?.epoch == older.epoch && (newer?.seq ?? -1) >= older.seq
    }
    private func cancelCalibration() {
        calibrationTask?.cancel()
        calibrationTask = nil
    }
    /// Resumes once no calibration is running, including one that a restart superseded.
    func waitForCalibrations(toDropTo value: Int = 0) async { await calibrations.wait(untilCountIs: value) }
    private func scheduleCalibration(restart: Bool = false) {
        if restart { cancelCalibration() }
        guard calibrationTask == nil, !calibrationPending.isEmpty || decisionCalibrationPending != nil else { return }
        calibrationTask = calibrations.track { await self.reconcileConversations() }
    }
    private func reconcileConversations() async {
        defer { if !Task.isCancelled { calibrationTask = nil } }
        var delay = Duration.seconds(4)
        while !Task.isCancelled, let epoch = (calibrationPending.values.first ?? decisionCalibrationPending)?.epoch {
            do {
                let snapshot = try await client.streamSnapshot()
                try Task.checkCancellation()
                let cursor = AnpaiAPI.Cursor(epoch: snapshot.epoch, seq: snapshot.high_watermark)
                let applied = [replayCursor, sessionSnapshotCursor, decisionSnapshotCursor].compactMap { $0 }
                guard cursor.epoch == epoch, applied.allSatisfy({ Self.covers(cursor, $0) }) else {
                    throw APIClientError.invalidResponse
                }
                let covered = calibrationPending.filter { Self.covers(cursor, $0.value) }
                let decisionCovered = decisionCalibrationPending.map { Self.covers(cursor, $0) } ?? false
                guard !covered.isEmpty || decisionCovered else { throw APIClientError.invalidResponse }
                let previousDecisions = decisions
                mergeConversationSnapshot(snapshot, cursor: cursor)
                for decision in decisions where !previousDecisions.contains(decision) {
                    events.decisionChanged(decision)
                }
                let damagedDecisions = decisionCovered && snapshot.unreadableDecisions > 0
                if decisionCovered && !damagedDecisions { decisionCalibrationPending = nil }
                let damagedSessions = !covered.isEmpty && snapshot.unreadableSessions > 0
                if !covered.isEmpty && !damagedSessions {
                    let all = covered.keys.contains(nil)
                    for turn in turns where turn.state == "running" && (all || covered.keys.contains(turn.sessionID)) {
                        let status = try await client.get(["v1", "sessions", turn.sessionID, "turns", turn.id],
                                                          as: AnpaiAPI.SessionTurn.self)
                        try Task.checkCancellation()
                        guard status.id == turn.id, status.session_id == turn.sessionID,
                              replayCursor.map({ Self.covers(cursor, $0) }) ?? true else {
                            throw APIClientError.invalidResponse
                        }
                        if turns.first(where: { $0.id == turn.id && $0.sessionID == turn.sessionID })?.state == "running" {
                            applyTurnState(session: turn.sessionID, turn: turn.id, state: status.state)
                        }
                    }
                    if let selected = selectedSessionID,
                       all || ([selected] + conversationSessions(selected).map(\.id)).contains(where: { covered.keys.contains($0) }) {
                        let loaded = await loadHistory(selected)
                        try Task.checkCancellation()
                        if !loaded, selected == selectedSessionID { throw APIClientError.invalidResponse }
                    }
                    for (id, gap) in covered where calibrationPending[id] == gap {
                        calibrationPending.removeValue(forKey: id)
                    }
                }
                if damagedDecisions || damagedSessions { throw APIClientError.invalidResponse }
                delay = .seconds(4)
            } catch {
                guard !Task.isCancelled else { return }
                try? await pause(delay)
                delay = min(delay * 2, .seconds(60))
            }
        }
    }
    private func mergeConversationSnapshot(_ snapshot: AnpaiAPI.Snapshot, cursor: AnpaiAPI.Cursor) {
        Self.mergeRows(snapshot.objects.sessions, into: &sessions, id: \.id, complete: snapshot.unreadableSessions == 0,
                       at: cursor, watermark: &sessionSnapshotCursor, rows: &streamSessionCursors)
        Self.mergeRows(snapshot.objects.decisions, into: &decisions, id: \.id, complete: snapshot.unreadableDecisions == 0,
                       at: cursor, watermark: &decisionSnapshotCursor, rows: &streamDecisionCursors)
        unreadableSnapshotRows = snapshot.unreadableRows
    }
    private static func mergeRows<Row>(_ incoming: [Row], into values: inout [Row], id: KeyPath<Row, String>,
                                       complete: Bool, at cursor: AnpaiAPI.Cursor, watermark: inout AnpaiAPI.Cursor?,
                                       rows: inout [String: AnpaiAPI.Cursor]) {
        if let watermark, !covers(cursor, watermark) { return }
        if complete {
            let ids = Set(incoming.map { $0[keyPath: id] })
            values.removeAll { !ids.contains($0[keyPath: id]) && !covers(rows[$0[keyPath: id]], cursor) }
        }
        for row in incoming {
            let key = row[keyPath: id]
            guard !covers(rows[key], cursor) else { continue }
            if let index = values.firstIndex(where: { $0[keyPath: id] == key }) {
                values[index] = row
            } else { values.append(row) }
            rows[key] = cursor
        }
        if complete { watermark = cursor }
    }
    private func turnIndex(_ id: String, sessionID: String) -> Int {
        if let i = turns.firstIndex(where: { $0.id == id && $0.sessionID == sessionID }) { return i }
        turns.append(Turn(id: id, sessionID: sessionID)); return turns.count - 1
    }
    private func recordOutput(_ output: AnpaiAPI.Output, index: Int) {
        if let existing = turns[index].chunks[output.offset] {
            if existing != output.chunk { message = "输出片段冲突" }
        } else { turns[index].chunks[output.offset] = output.chunk }
    }
    private func recordFailureReason(_ event: AnpaiAPI.TurnEvent, index: Int? = nil) {
        guard !event.late, event.payload["code"] != .string("INTERRUPT_NOT_DISPATCHED"),
              case .string(let reason) = event.payload["reason"],
              !reason.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        let i = index ?? historyTurnIndex(event.turn_id, sessionID: event.session_id)
        if turns[i].failureReason == nil { turns[i].failureReason = reason }
    }
    private func recordTool(_ event: AnpaiAPI.TurnEvent, seq: Int, index: Int) {
        guard turns[index].toolEvents[seq] == nil else { return }
        turns[index].toolEvents[seq] = event
        var tools: [ToolActivity] = []
        for key in turns[index].toolEvents.keys.sorted() {
            if let item = turns[index].toolEvents[key] { ToolActivity.record(item, in: &tools) }
        }
        turns[index].tools = tools
    }
    func restoreTools(_ session: String, cursor high: AnpaiAPI.Cursor) async {
        let key = high.epoch + ":" + String(high.seq) + ":" + session
        guard replayedSessions.insert(key).inserted else { return }
        var complete = false
        defer { if !complete { replayedSessions.remove(key) } }
        do {
            var cursor = AnpaiAPI.Cursor(epoch: high.epoch, seq: 0)
            while cursor.seq < high.seq {
                let page = try await client.streamRecords(after: cursor, limit: 100)
                guard !Task.isCancelled, selectedSessionID == session,
                      replayCursor == nil || replayCursor == high else { return }
                let sessionIDs = Set([session] + conversationSessions(session).map(\.id))
                for (item, seq) in zip(page.items, try page.checkpoints(after: cursor)) where seq <= high.seq {
                    switch item.event?.payload {
                    case .output(let output) where sessionIDs.contains(output.session_id):
                        recordOutput(output, index: historyTurnIndex(output.turn_id, sessionID: output.session_id))
                    case .turn(let event) where sessionIDs.contains(event.session_id)
                        && ["tool_call", "tool_result"].contains(event.kind):
                        let index = historyTurnIndex(event.turn_id, sessionID: event.session_id)
                        recordTool(event, seq: seq, index: index)
                    case .turn(let event) where event.kind == "error" && sessionIDs.contains(event.session_id):
                        recordFailureReason(event)
                    default: break
                    }
                }
                guard let next = page.next_after else { break }
                cursor.seq = next
            }
            complete = true
        } catch APIClientError.remote(status: 410, code: "CURSOR_EXPIRED") {
            // The service supplies no replay start in a 410. Durable history is already loaded.
            complete = true
        } catch { /* A later history refresh can retry. */ }
    }
    private func historyTurnIndex(_ id: String, sessionID: String) -> Int {
        if let i = turns.firstIndex(where: { $0.id == id && $0.sessionID == sessionID }) { return i }
        let i = turnIndex(id, sessionID: sessionID)
        turns[i].state = "history"
        return i
    }
    private func upsert(_ session: AnpaiAPI.Session) {
        if let i = sessions.firstIndex(where: { $0.id == session.id }) { sessions[i] = session } else { sessions.append(session) }
    }
    private func upsert(_ decision: AnpaiAPI.Decision) {
        if let i = decisions.firstIndex(where: { $0.id == decision.id }) { decisions[i] = decision } else { decisions.append(decision) }
    }
    /// The service's answer receipt. It can land after the stream already carried the expiry:
    /// the record then keeps state expired and takes only what the receipt adds.
    private func applyAnswerReceipt(_ receipt: AnpaiAPI.Decision) {
        var merged = receipt
        if let current = decisions.first(where: { $0.id == receipt.id }), current.state == "expired", receipt.state != "expired" {
            merged.state = "expired"
        }
        upsert(merged)
    }
    /// A bot event carries the whole definition. A version the rail already has, or an older
    /// one, changes nothing; a bot added elsewhere joins the rail without taking the selection.
    func botChanged(_ bot: AnpaiAPI.Bot) {
        if let index = bots.firstIndex(where: { $0.id == bot.id }) {
            guard bot.version > bots[index].version else { return }
            bots[index] = bot
        } else { bots.append(bot) }
        work.bots = bots
    }
    func selectBot(_ id: String?) {
        if selectedBotID != id {
            inboxGeneration += 1; inboxRecovery = nil; inboxFeedback = nil
            inboxReadFailed = false; inboxChecking = false
        }
        selectedBotID = id
        let latest = sessions.filter { $0.bot_id == id }.sorted { $0.started_at > $1.started_at }.first
        selectSession(latest?.id)
    }
    func selectSession(_ id: String?, load: Bool = true) {
        guard selectedSessionID != id else { return }
        historyGeneration += 1
        selectedSessionID = id; history = []; unreadableMessages = 0; isReadOnly = false; leaseHolder = nil; leaseStatus = nil
        if let turn = activeTurn, let saved = interruptMessages[.init(sessionID: turn.sessionID, turnID: turn.id)] {
            message = saved; displayedInterruptMessage = .init(sessionID: turn.sessionID, turnID: turn.id)
        } else if displayedInterruptMessage != nil { message = nil; displayedInterruptMessage = nil }
        if let id, load { Task { await loadHistory(id); await checkLease(id); await refreshInboxRecovery() } }
    }
    func outputIsInHistory(_ turn: Turn) -> Bool {
        if history.contains(where: { !$0.outgoing && $0.turnID == turn.id }) { return true }
        guard !["running", "cancel_pending"].contains(turn.state), !turn.text.isEmpty,
              let mid = turn.inputMID, let start = history.firstIndex(where: { $0.id == mid }) else { return false }
        let replies = history.dropFirst(start + 1).prefix { !$0.outgoing }.map(\.text).joined()
        return replies == turn.text
    }
    func startSession() async {
        guard !busy else { return }
        busy = true; defer { busy = false }
        if pendingStart == nil {
            guard canStartNewSession, let bot = selectedBot else { return }
            pendingStart = PendingStart(body: .init(bot_id: bot.id, workdir: bot.studio), key: UUID().uuidString)
        }
        guard let pending = pendingStart else { return }
        do {
            let session = try await client.write(["v1", "sessions"], body: pending.body, key: pending.key, as: AnpaiAPI.Session.self)
            pendingStart = nil; upsert(session)
            if selectedBotID == session.bot_id { selectSession(session.id) }
            message = nil
        } catch let error as APIClientError {
            if rejected(error) { pendingStart = nil; message = "启动失败 · 服务拒绝请求" }
            else { message = "启动结果未知 · 可重试原请求" }
        } catch { message = "启动结果未知 · 可重试原请求" }
    }
    @discardableResult
    func loadHistory(_ id: String) async -> Bool {
        guard selectedSessionID == id else { return false }
        historyGeneration += 1
        let generation = historyGeneration
        var loaded = false
        do {
            var records: [AnpaiAPI.SessionMessage] = []
            var failures = 0
            let ids = conversationSessions(id).map(\.id)
            for sessionID in ids.isEmpty ? [id] : ids {
                var after = 0
                while true {
                    let page = try await client.get(["v1", "sessions", sessionID, "messages"], query: ["after": String(after), "limit": "100"], as: AvailablePage<AnpaiAPI.SessionMessage>.self)
                    let matching = page.values.filter { $0.session_id == sessionID }
                    records += matching
                    failures += page.items.count - matching.count
                    guard let next = page.next_after else { break }
                    guard next > after else { throw APIClientError.invalidResponse }; after = next
                }
            }
            // Message seq is global and persistent, including across resumed Sessions.
            records.sort { $0.seq < $1.seq }
            let bot = sessions.first { $0.id == id }?.bot_id
            var restored: [(AnpaiAPI.SessionTurn, Turn.Kind)] = []
            var seen: Set<String> = []
            for record in records {
                if let turn = record.turn_id, seen.insert(turn).inserted,
                   let status = try? await client.get(["v1", "sessions", record.session_id, "turns", turn], as: AnpaiAPI.SessionTurn.self),
                   status.id == turn, status.session_id == record.session_id {
                    let kind: Turn.Kind
                    switch record.message.kind {
                    case "dispatch": kind = .background
                    case "question" where record.message.to == bot: kind = .conversation
                    default: kind = .unknown
                    }
                    restored.append((status, kind))
                }
            }
            var rows: [History] = []
            for record in records {
                try Task.checkCancellation()
                let ref = record.message.body_ref
                let text = try? await readHistoryBody(ref)
                rows.append(History(id: record.message.mid, text: text ?? "",
                                    outgoing: record.message.to == bot, turnID: record.turn_id,
                                    failedBody: text == nil ? ref : nil))
            }
            if !Task.isCancelled && selectedSessionID == id && generation == historyGeneration {
                for (turn, kind) in restored {
                    applyTurnState(session: turn.session_id, turn: turn.id, state: turn.state)
                    let index = turnIndex(turn.id, sessionID: turn.session_id)
                    if kind == .background || turns[index].kind == .unknown {
                        turns[index].kind = kind
                    }
                    if kind == .background, ["running", "cancel_pending"].contains(turn.state) {
                        poll(turn.session_id, turn.id)
                    }
                }
                history = rows
                unreadableMessages = failures
                loaded = true
            }
        } catch { if !Task.isCancelled && selectedSessionID == id && generation == historyGeneration { message = "对话历史读取失败" } }
        if !Task.isCancelled, selectedSessionID == id, generation == historyGeneration, let cursor = replayCursor {
            await restoreTools(id, cursor: cursor)
        }
        return loaded
    }
    private func readHistoryBody(_ ref: AnpaiAPI.Ref) async throws -> String {
        let content = try await client.get(["v1", "content", ref.sha256], as: AnpaiAPI.Content.self)
        guard content.body_ref == ref, content.media_type == "text/plain" else { throw APIClientError.invalidResponse }
        return content.text
    }
    func retryHistoryBody(_ id: String) async {
        guard let ref = history.first(where: { $0.id == id })?.failedBody,
              retryingBodies.insert(id).inserted else { return }
        defer { retryingBodies.remove(id) }
        let generation = historyGeneration, session = selectedSessionID
        guard let text = try? await readHistoryBody(ref), !Task.isCancelled,
              generation == historyGeneration, session == selectedSessionID,
              let index = history.firstIndex(where: { $0.id == id && $0.failedBody == ref }) else { return }
        history[index].text = text
        history[index].failedBody = nil
    }
    func savedBot(_ bot: AnpaiAPI.Bot) {
        botChanged(bot)
        selectBot(bot.id)
    }
    private func expiry(_ view: AnpaiAPI.LeaseView) -> Date {
        guard let value = view.expires_at else { return .distantPast }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter.date(from: value) ?? ISO8601DateFormatter().date(from: value) ?? .distantPast
    }
    private func acceptLease(_ view: AnpaiAPI.LeaseView, for id: String) {
        let expires = expiry(view)
        if view.can_write, view.holder == "window", let value = view.lease_id, view.generation > 0, expires > now() {
            // Use the server's remaining TTL, capped at the contract's recommended 10 s.
            let renewAt = now().addingTimeInterval(min(10, expires.timeIntervalSince(now()) / 2))
            leases[leaseOwner(id)] = HeldLease(handle: .init(lease_id: value, generation: view.generation), expires: expires, renewAt: renewAt)
            if displaysLease(id) { isReadOnly = false; leaseStatus = nil; leaseHolder = view.holder }
        } else {
            // Retain our handle for authenticated status reads, but never use it to write.
            leases[leaseOwner(id)]?.uncertain = true
            guard displaysLease(id) else { return }
            leaseHolder = view.holder
            isReadOnly = view.held && expires > now()
            if isReadOnly {
                leaseStatus = "输入权由" + (view.holder == "terminal" ? "终端" : "其他窗口") + "占用 · 只读"
            } else { leaseStatus = view.held ? "输入权已过期 · 操作前重新申请" : nil }
        }
    }
    func checkLease(_ id: String) async {
        let handle = leases[leaseOwner(id)]?.handle
        do {
            let view = try await client.get(["v1", "sessions", id, "lease"], lease: handle, as: AnpaiAPI.LeaseView.self)
            guard leases[leaseOwner(id)]?.handle == handle else { return }
            acceptLease(view, for: id)
        } catch {
            leases[leaseOwner(id)]?.uncertain = true
            if displaysLease(id) {
                isReadOnly = false
                leaseStatus = "输入权查询失败 · 操作前重新申请"
            }
        }
    }
    private func acquire(_ id: String) async throws -> AnpaiAPI.LeaseHandle {
        if let held = leases[leaseOwner(id)], !held.uncertain, held.expires > now() { return held.handle }
        if displaysLease(id) { leaseStatus = "输入权已失效 · 正在重新申请" }
        // A failed renewal may only have lost its response. Check our fence before acquiring.
        if leases[leaseOwner(id)] != nil { await checkLease(id) }
        if let held = leases[leaseOwner(id)], !held.uncertain, held.expires > now() { return held.handle }
        do {
            let view = try await client.write(["v1", "sessions", id, "lease", "acquire"], body: AnpaiAPI.LeaseRequest(holder: "window"), key: UUID().uuidString, as: AnpaiAPI.LeaseView.self)
            guard view.can_write, let value = view.lease_id, view.generation > 0, expiry(view) > now() else { throw APIClientError.invalidResponse }
            acceptLease(view, for: id)
            return .init(lease_id: value, generation: view.generation)
        } catch {
            await checkLease(id)
            if displaysLease(id), !isReadOnly {
                leaseStatus = "输入权重取失败 · 旧输入通道尚未释放或服务不可达"
            }
            throw error
        }
    }
    /// Separate from the service status probe so a slow status request cannot starve renewal.
    func maintainLease() async {
        guard !leaseChecking else { return }
        leaseChecking = true; defer { leaseChecking = false }
        for (id, held) in leases where !held.uncertain && now() >= held.renewAt {
            if held.expires <= now() {
                leases[id]?.uncertain = true
                if selectedSessionID == id {
                    isReadOnly = false; leaseStatus = "输入权已过期 · 操作前重新申请"
                }
                continue
            }
            do {
                let view = try await client.write(["v1", "sessions", id, "lease", "renew"], body: held.handle, key: UUID().uuidString, as: AnpaiAPI.LeaseView.self)
                guard leases[id]?.handle == held.handle else { continue }
                acceptLease(view, for: id)
            } catch {
                guard leases[id]?.handle == held.handle else { continue }
                leases[id]?.uncertain = true
                if selectedSessionID == id {
                    isReadOnly = false; leaseStatus = "输入权续期失败 · 操作前重新申请"
                }
            }
        }
    }
    func send() async {
        guard canSend, let session = selectedSession, !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        busy = true; defer { busy = false }
        do {
            _ = try await acquire(session.id)
            let ref = try await client.write(["v1", "content"], body: AnpaiAPI.ContentInput(text: draft, media_type: "text/plain"), key: UUID().uuidString, as: AnpaiAPI.Ref.self)
            pendingSend = PendingSend(sessionID: session.id, input: .init(mid: UUID().uuidString, thread: session.id, to: session.bot_id, kind: "question", body_ref: ref), key: UUID().uuidString)
            await performSend()
        } catch { message = "发送失败 · " + (leaseStatus ?? "服务不可达") }
    }
    func retrySend() async {
        guard !busy else { return }
        busy = true; defer { busy = false }
        await performSend()
    }
    private func performSend() async {
        guard let pending = pendingSend else { return }
        let handle: AnpaiAPI.LeaseHandle
        do { handle = try await acquire(pending.sessionID) }
        catch { message = "发送失败 · " + (leaseStatus ?? "输入权重取失败"); return }
        do {
            let receipt = try await client.write(["v1", "sessions", pending.sessionID, "messages"], body: pending.input, key: pending.key, lease: handle, as: AnpaiAPI.SessionSendReceipt.self)
            pendingSend = nil; draft = ""; message = nil
            let i = turnIndex(receipt.turn.id, sessionID: pending.sessionID)
            turns[i].state = receipt.turn.state; turns[i].inputMID = receipt.message.mid
            turns[i].kind = .conversation
            await loadHistory(pending.sessionID); poll(pending.sessionID, receipt.turn.id)
        } catch let error as APIClientError {
            if rejected(error) {
                pendingSend = nil
                await checkLease(pending.sessionID)
                message = "发送失败 · " + (leaseStatus ?? "服务拒绝请求")
            }
            else { message = "发送结果未知 · 可重试原请求" }
        } catch { message = "发送结果未知 · 可重试原请求" }
    }
    func interrupt() async {
        guard let id = selectedSessionID, let turn = activeTurn, turn.state == "running", !busy else { return }
        let turnKey = TurnKey(sessionID: id, turnID: turn.id)
        guard pendingInterrupts[turnKey] == nil else { return }
        busy = true; defer { busy = false }
        if turn.kind == .background {
            await requestRunInterrupt(turn)
            return
        }
        do {
            _ = try await acquire(id)
            guard turns.first(where: { $0.id == turn.id && $0.sessionID == id })?.state == "running" else { return }
            let pending = PendingInterrupt(sessionID: id, turnID: turn.id, key: UUID().uuidString)
            pendingInterrupts[turnKey] = pending; setInterruptMessage(pending, nil)
            applyTurnState(session: id, turn: turn.id, state: "cancel_pending")
            await performInterrupt(pending)
        } catch {
            guard selectedSessionID == id else { return }
            if leaseHolder == "terminal",
               let run = try? await client.get(["v1", "runs", turn.id], as: AnpaiAPI.Run.self),
               run.id == turn.id, run.session_id == id, run.status == "running" {
                await requestRunInterrupt(turn)
            } else if selectedSessionID == id {
                message = "打断失败 · " + (leaseStatus ?? "服务不可达")
            }
        }
    }
    func retryInterrupt() async {
        guard !busy, let turn = activeTurn,
              let pending = pendingInterrupts[.init(sessionID: turn.sessionID, turnID: turn.id)] else { return }
        busy = true; defer { busy = false }
        if pending.runProof != nil { await performRunInterrupt(pending) }
        else { await performInterrupt(pending) }
    }
    private struct RunInterruptInput: Encodable, Sendable {
        let turn_id: String, proof: String
    }
    private struct RunInterruptReceipt: Decodable, Sendable {
        let run_id: String, turn_id: String, state: String
    }
    private func requestRunInterrupt(_ turn: Turn) async {
        guard selectedSessionID == turn.sessionID, activeTurn?.id == turn.id, activeTurn?.state == "running" else { return }
        do {
            let token = try await proof.interrupt(runID: turn.id, turnID: turn.id)
            guard activeTurn?.id == turn.id, selectedSessionID == turn.sessionID, activeTurn?.state == "running" else { return }
            let pending = PendingInterrupt(sessionID: turn.sessionID, turnID: turn.id, key: UUID().uuidString, runProof: token)
            pendingInterrupts[pending.turnKey] = pending; setInterruptMessage(pending, nil)
            await performRunInterrupt(pending)
        } catch {
            if selectedSessionID == turn.sessionID { message = proofFailure(error, action: "打断") }
        }
    }
    private func performRunInterrupt(_ pending: PendingInterrupt) async {
        guard let token = pending.runProof else { return }
        interruptInFlight.insert(pending.key)
        defer { interruptInFlight.remove(pending.key); poll(pending.sessionID, pending.turnID) }
        do {
            let input = RunInterruptInput(turn_id: pending.turnID, proof: token)
            let result = try await client.write(["v1", "runs", pending.turnID, "interrupt"],
                                                body: input, key: pending.key, as: RunInterruptReceipt.self)
            guard result.run_id == pending.turnID, result.turn_id == pending.turnID,
                  result.state == "cancel_pending" else { throw APIClientError.invalidResponse }
            forgetInterrupt(pending)
            applyTurnState(session: pending.sessionID, turn: pending.turnID, state: "cancel_pending")
            setInterruptMessage(pending, nil)
        } catch let error as APIClientError where rejected(error) {
            forgetInterrupt(pending)
            if case .remote(_, "TURN_STOP_UNCONFIRMED") = error {
                setInterruptMessage(pending, "打断失败 · 无法确认后台活的控制权")
            } else {
                setInterruptMessage(pending, "打断失败 · 服务拒绝请求")
            }
        } catch {
            setInterruptMessage(pending, "打断结果未知 · 可重试原请求")
        }
    }
    private func performInterrupt(_ requested: PendingInterrupt) async {
        guard var pending = pendingInterrupts[requested.turnKey], pending.key == requested.key else { return }
        guard let turn = turns.first(where: { $0.id == pending.turnID && $0.sessionID == pending.sessionID }),
              ["running", "cancel_pending"].contains(turn.state) else {
            forgetInterrupt(pending); return
        }
        let handle: AnpaiAPI.LeaseHandle
        do { handle = try await acquire(pending.sessionID) }
        catch {
            if pending.mayHaveBeenDispatched {
                setInterruptMessage(pending, "打断结果未知 · 可查询或重试原请求")
                poll(pending.sessionID, pending.turnID)
            } else {
                forgetInterrupt(pending); restoreRunning(pending)
                setInterruptMessage(pending, "打断失败 · " + ((displaysLease(pending.sessionID) ? leaseStatus : nil) ?? "输入权重取失败"))
            }
            return
        }
        guard pendingInterrupts[pending.turnKey]?.key == pending.key else { return }
        guard let current = turns.first(where: { $0.id == pending.turnID && $0.sessionID == pending.sessionID }),
              ["running", "cancel_pending"].contains(current.state) else {
            forgetInterrupt(pending); return
        }
        if pending.baseline == nil {
            do {
                let snapshot = try await client.streamSnapshot()
                guard pendingInterrupts[pending.turnKey]?.key == pending.key else { return }
                pending.baseline = .init(epoch: snapshot.epoch, seq: snapshot.high_watermark)
                pendingInterrupts[pending.turnKey] = pending
            } catch {
                if pendingInterrupts[pending.turnKey]?.key == pending.key {
                    if pending.mayHaveBeenDispatched {
                        setInterruptMessage(pending, "打断结果未知 · 可查询或重试原请求")
                        poll(pending.sessionID, pending.turnID)
                    } else {
                        forgetInterrupt(pending); restoreRunning(pending)
                        setInterruptMessage(pending, "打断失败 · 无法核对事件状态")
                    }
                }
                return
            }
        }
        guard let current = turns.first(where: { $0.id == pending.turnID && $0.sessionID == pending.sessionID }),
              ["running", "cancel_pending"].contains(current.state) else {
            forgetInterrupt(pending); return
        }
        let previouslyUncertain = pending.mayHaveBeenDispatched
        pending.ambiguousRetry = pending.ambiguousRetry || previouslyUncertain
        pending.mayHaveBeenDispatched = true
        pendingInterrupts[pending.turnKey] = pending
        applyTurnState(session: pending.sessionID, turn: pending.turnID, state: "cancel_pending")
        interruptInFlight.insert(pending.key)
        do {
            let session = try await client.write(["v1", "sessions", pending.sessionID, "interrupt"], body: EmptyBody(), key: pending.key, lease: handle, as: AnpaiAPI.Session.self)
            interruptInFlight.remove(pending.key)
            if let failure = takeDeferredFailure(pending) {
                if let retry = interruptFailed(pending, reason: failure.reason) { await recheckAndRetryInterrupt(retry) }
                return
            }
            guard pendingInterrupts[pending.turnKey]?.key == pending.key else { return }
            if !pending.ambiguousRetry { pendingInterrupts.removeValue(forKey: pending.turnKey) }
            if let current = turns.first(where: { $0.id == pending.turnID && $0.sessionID == pending.sessionID }),
               ["running", "cancel_pending"].contains(current.state) {
                acceptedInterrupts[pending.turnKey] = pending; upsert(session)
                applyTurnState(session: pending.sessionID, turn: pending.turnID, state: "cancel_pending")
                setInterruptMessage(pending, nil); poll(pending.sessionID, pending.turnID)
            } else { forgetInterrupt(pending) }
        } catch let error as APIClientError {
            interruptInFlight.remove(pending.key)
            if let failure = takeDeferredFailure(pending) {
                if let retry = interruptFailed(pending, reason: failure.reason) { await recheckAndRetryInterrupt(retry) }
            } else if previouslyUncertain && rejected(error) {
                acceptedInterrupts[pending.turnKey] = pending
                setInterruptMessage(pending, "打断结果未知 · 可查询或重试原请求")
            } else if case .remote(status: 409, code: "CONFLICT") = error {
                if let retry = interruptFailed(pending, reason: "CONFLICT") { await recheckAndRetryInterrupt(retry) }
            } else if rejected(error) { _ = interruptFailed(pending, reason: nil) }
            else { acceptedInterrupts[pending.turnKey] = pending; setInterruptMessage(pending, "打断结果未知 · 可重试原请求") }
            poll(pending.sessionID, pending.turnID)
        } catch {
            interruptInFlight.remove(pending.key)
            if let failure = takeDeferredFailure(pending) {
                if let retry = interruptFailed(pending, reason: failure.reason) { await recheckAndRetryInterrupt(retry) }
            } else { acceptedInterrupts[pending.turnKey] = pending; setInterruptMessage(pending, "打断结果未知 · 可重试原请求") }
            poll(pending.sessionID, pending.turnID)
        }
    }
    private func takeDeferredFailure(_ pending: PendingInterrupt) -> InterruptFailure? {
        deferredInterruptFailures.removeValue(forKey: pending.key)
    }
    private func forgetInterrupt(_ pending: PendingInterrupt) {
        if pendingInterrupts[pending.turnKey]?.key == pending.key { pendingInterrupts.removeValue(forKey: pending.turnKey) }
        if acceptedInterrupts[pending.turnKey]?.key == pending.key { acceptedInterrupts.removeValue(forKey: pending.turnKey) }
        interruptCursors.removeValue(forKey: pending.key)
    }
    private func setInterruptMessage(_ pending: PendingInterrupt, _ value: String?) {
        interruptMessages[pending.turnKey] = value
        if selectedSessionID == pending.sessionID {
            message = value; displayedInterruptMessage = value == nil ? nil : pending.turnKey
        }
    }
    private func restoreRunning(_ pending: PendingInterrupt) {
        if let i = turns.firstIndex(where: { $0.id == pending.turnID && $0.sessionID == pending.sessionID }),
           turns[i].state == "cancel_pending" { turns[i].state = "running" }
    }
    private func interruptFailed(_ pending: PendingInterrupt, reason: String?) -> PendingInterrupt? {
        forgetInterrupt(pending)
        restoreRunning(pending)
        guard turns.first(where: { $0.id == pending.turnID && $0.sessionID == pending.sessionID })?.state == "running" else { return nil }
        if reason == "CONFLICT", pending.conflicts == 0 {
            let retry = PendingInterrupt(sessionID: pending.sessionID, turnID: pending.turnID, key: pending.key, conflicts: 1)
            pendingInterrupts[pending.turnKey] = retry
            return retry
        }
        let status = displaysLease(pending.sessionID) ? leaseStatus : nil
        setInterruptMessage(pending, "打断失败 · " + (status ?? (reason == "CONFLICT" ? "输入权或回合状态冲突" : "连接器未接收请求")))
        return nil
    }
    private func interruptNotDispatched(_ event: AnpaiAPI.TurnEvent, epoch: String, seq: Int) {
        guard seenInterruptFailures.insert(epoch + ":" + String(seq)).inserted else { return }
        let key = TurnKey(sessionID: event.session_id, turnID: event.turn_id)
        guard let pending = pendingInterrupts[key] ?? acceptedInterrupts[key] else { return }
        guard let baseline = pending.baseline, epoch == baseline.epoch, seq > baseline.seq else { return }
        // A rejection from an earlier lost response may arrive after a retry was
        // dispatched. It is not evidence that the later attempt was undelivered.
        if pending.ambiguousRetry {
            setInterruptMessage(pending, "打断结果未知 · 可查询或重试原请求")
            poll(pending.sessionID, pending.turnID)
            return
        }
        let reason: String?
        if case .string(let value)? = event.payload["reason"] { reason = value } else { reason = nil }
        restoreRunning(pending)
        if interruptInFlight.contains(pending.key) {
            deferredInterruptFailures[pending.key] = .init(reason: reason)
        } else if let retry = interruptFailed(pending, reason: reason) {
            interruptRetries.track { await self.recheckAndRetryInterrupt(retry) }
        }
    }
    private func recoverInterruptFailure(_ pending: PendingInterrupt) async {
        guard var cursor = interruptCursors[pending.key] ?? pending.baseline else { return }
        do {
            while acceptedInterrupts[pending.turnKey]?.key == pending.key {
                let before = cursor.seq
                let page = try await client.events(after: cursor, limit: 100)
                guard acceptedInterrupts[pending.turnKey]?.key == pending.key else { return }
                for item in page.items {
                    guard item.epoch == cursor.epoch, item.seq == cursor.seq + 1 else { return }
                    cursor.seq = item.seq
                    if case .turn(let event) = item.payload, event.session_id == pending.sessionID,
                       event.turn_id == pending.turnID, event.kind == "error",
                       event.payload["code"] == .string("INTERRUPT_NOT_DISPATCHED") {
                        interruptCursors[pending.key] = cursor
                        interruptNotDispatched(event, epoch: item.epoch, seq: item.seq)
                        return
                    }
                }
                interruptCursors[pending.key] = cursor
                guard let next = page.next_after else { return }
                guard next == cursor.seq, next > before else { return }
            }
        } catch { /* No evidence: keep waiting for the stream or a later poll. */ }
    }
    private func recheckAndRetryInterrupt(_ pending: PendingInterrupt) async {
        do {
            let turn = try await client.get(["v1", "sessions", pending.sessionID, "turns", pending.turnID], as: AnpaiAPI.SessionTurn.self)
            guard pendingInterrupts[pending.turnKey]?.key == pending.key else { return }
            applyTurnState(session: pending.sessionID, turn: pending.turnID, state: turn.state)
            guard turn.state == "running" else {
                forgetInterrupt(pending); setInterruptMessage(pending, nil); return
            }
            // Status is authenticated with the current session's fence; acquire never bypasses it.
            await checkLease(pending.sessionID)
            guard pendingInterrupts[pending.turnKey]?.key == pending.key else { return }
            await performInterrupt(pending)
        } catch {
            if pendingInterrupts[pending.turnKey]?.key == pending.key {
                forgetInterrupt(pending); setInterruptMessage(pending, "打断失败 · 回合状态查询失败")
            }
        }
    }
    private struct EmptyBody: Encodable, Sendable {}
    func applyTurnState(session: String, turn: String, state: String) {
        let i = turnIndex(turn, sessionID: session)
        let previous = turns[i].state
        if ["succeeded", "interrupted", "failed", "unknown"].contains(previous) { return }
        if previous == "cancel_pending" && state == "running" { return }
        turns[i].state = state
    }
    func waitForPolls() async { await polls.wait() }
    func waitForInterruptRetries() async { await interruptRetries.wait() }
    private func poll(_ session: String, _ turn: String) {
        let key = session + ":" + turn
        guard polling.insert(key).inserted else { return }
        polls.track { [self] in
            defer { polling.remove(key) }
            while !Task.isCancelled {
                do {
                    let value = try await client.get(["v1", "sessions", session, "turns", turn], as: AnpaiAPI.SessionTurn.self)
                    applyTurnState(session: session, turn: turn, state: value.state)
                    let turnKey = TurnKey(sessionID: session, turnID: turn)
                    if value.state == "running", let pending = acceptedInterrupts[turnKey] {
                        await recoverInterruptFailure(pending)
                    }
                    if !["running", "cancel_pending"].contains(value.state), let pending = pendingInterrupts[turnKey],
                       !interruptInFlight.contains(pending.key) {
                        pendingInterrupts.removeValue(forKey: turnKey); setInterruptMessage(pending, nil)
                    }
                    if !["running", "cancel_pending"].contains(value.state) {
                        if let accepted = acceptedInterrupts[turnKey] { forgetInterrupt(accepted) }
                        await loadHistory(session); return
                    }
                } catch { if selectedSessionID == session { message = "回合状态未知" } }
                try? await Task.sleep(for: .seconds(2))
            }
        }
    }
    func resume() async {
        guard let session = selectedSession, session.state == "unknown", !busy, pendingResume == nil else { return }
        busy = true; defer { busy = false }
        do {
            let handle = try await acquire(session.id)
            let token = try await proof.resume(sessionID: session.id, lease: handle)
            let body = AnpaiAPI.ResumeInput(lease_id: handle.lease_id, generation: handle.generation, confirm: true, proof: token)
            pendingResume = PendingResume(sessionID: session.id, body: body, key: UUID().uuidString)
            await performResume()
        } catch { message = proofFailure(error, action: "续接") }
    }
    func retryResume() async {
        guard !busy else { return }
        busy = true; defer { busy = false }
        await performResume()
    }
    private func performResume() async {
        guard let pending = pendingResume else { return }
        do {
            let resumed = try await client.write(["v1", "sessions", pending.sessionID, "resume"], body: pending.body, key: pending.key, as: AnpaiAPI.Session.self)
            pendingResume = nil; upsert(resumed)
            transferLease(from: pending.sessionID, to: resumed.id)
            if selectedSessionID == pending.sessionID {
                selectSession(resumed.id, load: false)
                await loadHistory(resumed.id); await checkLease(resumed.id)
            }
            message = nil
            if selectedSessionID == resumed.id { await refreshInboxRecovery() }
        } catch let error as APIClientError {
            if rejected(error) { pendingResume = nil; message = "续接失败 · 服务拒绝请求" }
            else { message = "续接结果未知 · 可重试原请求" }
        } catch { message = "续接结果未知 · 可重试原请求" }
    }
    func refreshInboxRecovery() async {
        guard let bot = selectedBotID, selectedSession?.bot_id == bot, !inboxInFlight.contains(bot) else { return }
        inboxGeneration += 1
        let generation = inboxGeneration
        inboxChecking = true
        defer { if generation == inboxGeneration { inboxChecking = false } }
        do {
            let page = try await client.get(["v1", "inbox", bot, "items"], query: ["limit": "1"], as: InboxPage.self)
            guard generation == inboxGeneration, selectedBotID == bot else { return }
            if let record = page.recovery {
                guard record.recipient_bot_id == bot, !record.id.isEmpty, !record.service_generation.isEmpty,
                      ["pending", "confirmed"].contains(record.state) else { throw APIClientError.invalidResponse }
            }
            if inboxReadFailed { inboxFeedback = nil }
            inboxReadFailed = false
            if let pending = pendingInboxResumes[bot], let record = page.recovery {
                if record.id == pending.recoveryID && record.state == "confirmed" {
                    pendingInboxResumes.removeValue(forKey: bot)
                    inboxFeedback = "已恢复，符合条件的待送项将按顺序处理"
                } else if record.id != pending.recoveryID {
                    pendingInboxResumes.removeValue(forKey: bot)
                }
            }
            inboxRecovery = page.recovery?.state == "pending" ? page.recovery : nil
        } catch {
            guard generation == inboxGeneration, selectedBotID == bot else { return }
            inboxRecovery = nil; inboxReadFailed = true; inboxFeedback = "待送状态读取失败"
        }
    }
    func resumeInbox() async {
        guard !busy, canResumeInbox, let bot = selectedBotID else { return }
        busy = true; inboxInFlight.insert(bot); inboxGeneration += 1; inboxChecking = false
        inboxReadFailed = false; inboxFeedback = "正在恢复待送项…"
        defer { busy = false; inboxInFlight.remove(bot) }
        if pendingInboxResumes[bot] == nil {
            guard let record = inboxRecovery, record.recipient_bot_id == bot, record.state == "pending" else { return }
            do {
                let token = try await proof.resumeInbox(botID: bot, recoveryID: record.id,
                                                        serviceGeneration: record.service_generation)
                let body = InboxResumeInput(recovery_id: record.id, confirm: true, proof: token)
                pendingInboxResumes[bot] = PendingInboxResume(recoveryID: record.id, body: body, key: UUID().uuidString)
            } catch {
                if selectedBotID == bot { inboxFeedback = proofFailure(error, action: "恢复待送") }
                return
            }
        }
        guard let pending = pendingInboxResumes[bot] else { return }
        do {
            let result = try await client.write(["v1", "inbox", bot, "resume"], body: pending.body,
                                                key: pending.key, as: InboxRecovery.self)
            guard result.id == pending.recoveryID, result.recipient_bot_id == bot, result.state == "confirmed" else {
                throw APIClientError.invalidResponse
            }
            pendingInboxResumes.removeValue(forKey: bot)
            if selectedBotID == bot {
                inboxRecovery = nil; inboxFeedback = "已恢复，符合条件的待送项将按顺序处理"
            }
        } catch let error as APIClientError where rejected(error) {
            pendingInboxResumes.removeValue(forKey: bot)
            if selectedBotID == bot {
                inboxRecovery = nil; inboxReadFailed = true; inboxFeedback = "恢复待送失败 · 服务拒绝请求"
            }
        } catch {
            if selectedBotID == bot { inboxFeedback = "恢复结果未知 · 可重试原请求" }
        }
    }
    func answer(_ decision: AnpaiAPI.Decision, option: String) async {
        // The caller's copy may predate an expiry the stream already applied.
        guard let live = decisions.first(where: { $0.id == decision.id }), live.state == "open",
              live.options.contains(option), !busy, pendingAnswer == nil else { return }
        busy = true; defer { busy = false }
        do {
            let token = try await proof.answer(decisionID: decision.id, answer: option)
            pendingAnswer = PendingAnswer(decisionID: decision.id, body: .init(answer: option, proof: token))
            await performAnswer()
        } catch { message = proofFailure(error, action: "答复") }
    }
    func retryAnswer() async {
        guard !busy else { return }
        busy = true; defer { busy = false }
        await performAnswer()
    }
    private func performAnswer() async {
        guard let pending = pendingAnswer else { return }
        do {
            applyAnswerReceipt(try await client.answer(decisionID: pending.decisionID, body: pending.body, key: pending.decisionID))
            pendingAnswer = nil; message = nil
        } catch let refusal as APIRefusal {
            guard rejected(refusal.status) else { message = "答复结果未知 · 可重试原请求"; return }
            pendingAnswer = nil
            message = Self.refusalMessage(code: refusal.code, reason: refusal.message)
        } catch let error as APIClientError {
            if rejected(error) {
                pendingAnswer = nil
                if case .remote(_, "HUMAN_PROOF_REQUIRED") = error { message = "答复失败 · 证明过期或无效" }
                else { message = "答复失败 · 服务拒绝请求" }
            } else { message = "答复结果未知 · 可重试原请求" }
        } catch { message = "答复结果未知 · 可重试原请求" }
    }
}
