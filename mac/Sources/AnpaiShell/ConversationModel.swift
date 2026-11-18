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
        let id: String, sessionID: String
        var chunks: [Int: String] = [:]
        var tools: [ToolActivity] = []
        var toolEvents: [Int: AnpaiAPI.TurnEvent] = [:]
        var state = "running"
        var inputMID: String?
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
        var turnKey: TurnKey { .init(sessionID: sessionID, turnID: turnID) }
    }
    private struct InterruptFailure { let reason: String? }
    let client: APIClient
    let work: WorkModel
    let events: EventModel
    private let proof: any HumanProofProviding
    private let mailbox = StreamMailbox()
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
    private var leaseChecking = false
    var leaseStatus: String?
    private var pendingSend: PendingSend?
    private var pendingAnswer: PendingAnswer?
    private var pendingResume: PendingResume?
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
    var busy = false
    var leaseHolder: String?
    var isReadOnly = false
    var retrySendAvailable: Bool { pendingSend != nil }
    var retryAnswerAvailable: Bool { pendingAnswer != nil }
    var retryResumeAvailable: Bool { pendingResume != nil }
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
    init(client: APIClient, proof: any HumanProofProviding, now: @escaping () -> Date = Date.init) {
        self.client = client; self.proof = proof; self.now = now; self.work = WorkModel(client: client)
        self.events = EventModel(client: client)
    }
    private func rejected(_ error: APIClientError) -> Bool {
        if case .remote(let status, _) = error { return (400..<500).contains(status) || status == 501 }
        return false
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
        let client = client, mailbox = mailbox
        let streamTask = Task {
            let stream = APIStream(client: client)
            while !Task.isCancelled {
                do {
                    try await stream.run { [weak self] update, _ in
                        mailbox.put(update)
                        Task { @MainActor [weak self] in self?.drain() }
                    }
                } catch is CancellationError { return }
                catch { message = "实时连接失败"; try? await Task.sleep(for: .seconds(3)) }
            }
        }
        let leaseTask = Task {
            while !Task.isCancelled {
                await maintainLease()
                try? await Task.sleep(for: .seconds(1))
            }
        }
        defer { streamTask.cancel(); leaseTask.cancel() }
        while !Task.isCancelled {
            do { _ = try await client.status(); connection = "已连接" }
            catch { connection = "服务不可用" }
            try? await Task.sleep(for: .seconds(5))
        }
    }
    private func drain() { for update in mailbox.take() { apply(update) } }
    func apply(_ update: APIStream.Update) {
        switch update {
        case .snapshot(let snapshot):
            if replayCursor?.epoch != snapshot.epoch {
                for i in turns.indices { turns[i].tools = []; turns[i].toolEvents = [:] }
                streamGaps.removeAll()
                streamSessionCursors.removeAll()
            }
            replayedSessions.removeAll()
            replayCursor = .init(epoch: snapshot.epoch, seq: snapshot.high_watermark)
            bots = snapshot.objects.bots
            work.tasks = snapshot.objects.tasks
            work.bots = bots
            sessions = snapshot.objects.sessions
            decisions = snapshot.objects.decisions
            events.replace(snapshot.objects.events ?? [])
            if !bots.contains(where: { $0.id == selectedBotID }) { selectedBotID = bots.first?.id }
            if !sessions.contains(where: { $0.id == selectedSessionID && $0.bot_id == selectedBotID }) {
                selectBot(selectedBotID)
            } else if let id = selectedSessionID { Task { await loadHistory(id) } }
        case .skipped(let cursor, let sessionID, let turnID):
            guard let id = sessionID ?? selectedSessionID,
                  !streamGaps.contains(where: { $0.cursor == cursor }) else { return }
            let selection = selectedSessionID ?? ""
            let anchor = id == selection || conversationSessions(selection).contains(where: { $0.id == id })
                ? conversationRows.last?.id : nil
            streamGaps.append(.init(cursor: cursor, sessionID: id, turnID: turnID, anchor: anchor))
            Task { await reconcileConversation(id, after: cursor) }
        case .event(let stream):
            switch stream.payload {
            case .session(let session):
                let checkpoint = streamSessionCursors[session.id]
                if checkpoint?.epoch != stream.epoch || (checkpoint?.seq ?? 0) < stream.seq {
                    streamSessionCursors[session.id] = .init(epoch: stream.epoch, seq: stream.seq)
                    upsert(session)
                }
                if session.state == "unknown" { leases[session.id]?.uncertain = true }
                if session.id == selectedSessionID, ["idle", "ended", "unknown"].contains(session.state) {
                    Task { await loadHistory(session.id) }
                }
            case .output(let output):
                let i = turnIndex(output.turn_id, sessionID: output.session_id)
                if let existing = turns[i].chunks[output.offset], existing != output.chunk { message = "输出片段冲突" }
                else { turns[i].chunks[output.offset] = output.chunk }
                poll(output.session_id, output.turn_id)
            case .turn(let event):
                let i = turnIndex(event.turn_id, sessionID: event.session_id)
                if event.kind == "tool_call" || event.kind == "tool_result" {
                    recordTool(event, seq: stream.seq, index: i)
                } else if event.kind == "error" {
                    if event.payload["code"] == .string("INTERRUPT_NOT_DISPATCHED") {
                        interruptNotDispatched(event, epoch: stream.epoch, seq: stream.seq)
                    } else { work.recordReason(event) }
                }
                poll(event.session_id, event.turn_id)
            case .task(let task): work.update(task)
            case .run(let run): work.update(run)
            case .event(let event): events.update(event)
            case .decisionCreated(let decision), .decisionAnswered(let decision):
                upsert(decision); events.decisionChanged(decision)
            default: break
            }
        }
    }
    private func reconcileConversation(_ id: String, after gap: AnpaiAPI.Cursor) async {
        let before = sessions.first { $0.id == id }
        if let snapshot = try? await client.streamSnapshot(), snapshot.epoch == gap.epoch,
           let session = snapshot.objects.sessions.first(where: { $0.id == id }),
           sessions.first(where: { $0.id == id }) == before {
            let checkpoints = [gap, replayCursor, streamSessionCursors[id]].compactMap { $0 }
            if checkpoints.allSatisfy({ $0.epoch == snapshot.epoch && $0.seq <= snapshot.high_watermark }) {
                // Later arrivals from this snapshot's replay must not regress its session state.
                streamSessionCursors[id] = .init(epoch: snapshot.epoch, seq: snapshot.high_watermark)
                upsert(session)
            }
        }
        guard let selected = selectedSessionID,
              selected == id || conversationSessions(selected).contains(where: { $0.id == id }) else { return }
        await loadHistory(selected)
    }
    private func turnIndex(_ id: String, sessionID: String) -> Int {
        if let i = turns.firstIndex(where: { $0.id == id && $0.sessionID == sessionID }) { return i }
        turns.append(Turn(id: id, sessionID: sessionID)); return turns.count - 1
    }
    private func recordTool(_ event: AnpaiAPI.TurnEvent, seq: Int, index: Int) {
        turns[index].toolEvents[seq] = event
        var tools: [ToolActivity] = []
        for key in turns[index].toolEvents.keys.sorted() {
            if let item = turns[index].toolEvents[key] { ToolActivity.record(item, in: &tools) }
        }
        turns[index].tools = tools
    }
    func restoreTools(_ session: String, cursor high: AnpaiAPI.Cursor) async {
        let key = high.epoch + ":" + session
        guard replayedSessions.insert(key).inserted else { return }
        do {
            var cursor = AnpaiAPI.Cursor(epoch: high.epoch, seq: 0)
            while cursor.seq < high.seq {
                let page = try await client.streamRecords(after: cursor, limit: 100)
                guard selectedSessionID == session, replayCursor == nil || replayCursor?.epoch == high.epoch else {
                    replayedSessions.remove(key); return
                }
                guard !page.items.isEmpty else { break }
                let sessionIDs = Set([session] + conversationSessions(session).map(\.id))
                for item in page.items {
                    guard item.epoch == high.epoch, let seq = item.seq, seq <= high.seq else { continue }
                    if case .turn(let event)? = item.event?.payload, sessionIDs.contains(event.session_id),
                       ["tool_call", "tool_result"].contains(event.kind),
                       history.contains(where: { $0.turnID == event.turn_id }) {
                        let exists = turns.contains { $0.id == event.turn_id && $0.sessionID == event.session_id }
                        let index = turnIndex(event.turn_id, sessionID: event.session_id)
                        if !exists { turns[index].state = "history" }
                        recordTool(event, seq: seq, index: index)
                    }
                }
                guard let next = page.next_after, next > cursor.seq else { break }
                cursor.seq = next
            }
        } catch { replayedSessions.remove(key) }
    }
    private func upsert(_ session: AnpaiAPI.Session) {
        if let i = sessions.firstIndex(where: { $0.id == session.id }) { sessions[i] = session } else { sessions.append(session) }
    }
    private func upsert(_ decision: AnpaiAPI.Decision) {
        if let i = decisions.firstIndex(where: { $0.id == decision.id }) { decisions[i] = decision } else { decisions.append(decision) }
    }
    func selectBot(_ id: String?) {
        selectedBotID = id
        let latest = sessions.filter { $0.bot_id == id }.sorted { $0.started_at > $1.started_at }.first
        selectSession(latest?.id)
    }
    func selectSession(_ id: String?, load: Bool = true) {
        guard selectedSessionID != id else { return }
        historyGeneration += 1
        selectedSessionID = id; history = []; isReadOnly = false; leaseHolder = nil; leaseStatus = nil
        if let turn = activeTurn, let saved = interruptMessages[.init(sessionID: turn.sessionID, turnID: turn.id)] {
            message = saved; displayedInterruptMessage = .init(sessionID: turn.sessionID, turnID: turn.id)
        } else if displayedInterruptMessage != nil { message = nil; displayedInterruptMessage = nil }
        if let id, load { Task { await loadHistory(id); await checkLease(id) } }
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
    func loadHistory(_ id: String) async {
        guard selectedSessionID == id else { return }
        historyGeneration += 1
        let generation = historyGeneration
        do {
            var records: [AnpaiAPI.SessionMessage] = []
            let ids = conversationSessions(id).map(\.id)
            for sessionID in ids.isEmpty ? [id] : ids {
                var after = 0
                while true {
                    let page = try await client.get(["v1", "sessions", sessionID, "messages"], query: ["after": String(after), "limit": "100"], as: AnpaiAPI.Page<AnpaiAPI.SessionMessage>.self)
                    records += page.items
                    guard let next = page.next_after else { break }
                    guard next > after else { throw APIClientError.invalidResponse }; after = next
                }
            }
            // Message seq is global and persistent, including across resumed Sessions.
            records.sort { $0.seq < $1.seq }
            var restored: [AnpaiAPI.SessionTurn] = []
            var seen: Set<String> = []
            for record in records {
                if let turn = record.turn_id, seen.insert(turn).inserted,
                   let status = try? await client.get(["v1", "sessions", record.session_id, "turns", turn], as: AnpaiAPI.SessionTurn.self),
                   status.id == turn, status.session_id == record.session_id {
                    restored.append(status)
                }
            }
            var rows: [History] = []
            let bot = sessions.first { $0.id == id }?.bot_id
            for record in records {
                try Task.checkCancellation()
                let ref = record.message.body_ref
                let text = try? await readHistoryBody(ref)
                rows.append(History(id: record.message.mid, text: text ?? "",
                                    outgoing: record.message.to == bot, turnID: record.turn_id,
                                    failedBody: text == nil ? ref : nil))
            }
            if !Task.isCancelled && selectedSessionID == id && generation == historyGeneration {
                for turn in restored {
                    applyTurnState(session: turn.session_id, turn: turn.id, state: turn.state)
                }
                history = rows
                if let cursor = replayCursor { await restoreTools(id, cursor: cursor) }
            }
        } catch { if !Task.isCancelled && selectedSessionID == id && generation == historyGeneration { message = "对话历史读取失败" } }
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
        if let index = bots.firstIndex(where: { $0.id == bot.id }) { bots[index] = bot }
        else { bots.append(bot) }
        work.bots = bots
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
        do {
            _ = try await acquire(id)
            guard turns.first(where: { $0.id == turn.id && $0.sessionID == id })?.state == "running" else { return }
            let pending = PendingInterrupt(sessionID: id, turnID: turn.id, key: UUID().uuidString)
            pendingInterrupts[turnKey] = pending; setInterruptMessage(pending, nil)
            applyTurnState(session: id, turn: turn.id, state: "cancel_pending")
            await performInterrupt(pending)
        } catch { if selectedSessionID == id { message = "打断失败 · " + (leaseStatus ?? "服务不可达") } }
    }
    func retryInterrupt() async {
        guard !busy, let turn = activeTurn,
              let pending = pendingInterrupts[.init(sessionID: turn.sessionID, turnID: turn.id)] else { return }
        busy = true; defer { busy = false }
        await performInterrupt(pending)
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
                let snapshot = try await client.snapshot()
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
            Task { await recheckAndRetryInterrupt(retry) }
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
    private func poll(_ session: String, _ turn: String) {
        let key = session + ":" + turn
        guard polling.insert(key).inserted else { return }
        Task {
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
        } catch let error as APIClientError {
            if rejected(error) { pendingResume = nil; message = "续接失败 · 服务拒绝请求" }
            else { message = "续接结果未知 · 可重试原请求" }
        } catch { message = "续接结果未知 · 可重试原请求" }
    }
    func answer(_ decision: AnpaiAPI.Decision, option: String) async {
        guard decision.state == "open", decision.options.contains(option), !busy, pendingAnswer == nil else { return }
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
            let decision = try await client.write(["v1", "decisions", pending.decisionID, "answer"], body: pending.body, key: pending.decisionID, as: AnpaiAPI.Decision.self)
            upsert(decision); pendingAnswer = nil; message = nil
        } catch let error as APIClientError {
            if rejected(error) {
                pendingAnswer = nil
                if case .remote(_, "HUMAN_PROOF_REQUIRED") = error { message = "答复失败 · 证明过期或无效" }
                else { message = "答复失败 · 服务拒绝请求" }
            } else { message = "答复结果未知 · 可重试原请求" }
        } catch { message = "答复结果未知 · 可重试原请求" }
    }
}
