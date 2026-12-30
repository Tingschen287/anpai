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
        enum BotNotice: Equatable, Sendable {
            case received(botID: String)
            case dispatched(botID: String)

            var peerBotID: String {
                switch self {
                case .received(let id), .dispatched(let id): id
                }
            }

            var prefix: String {
                switch self {
                case .received: "消息来自"
                case .dispatched: "已派任务给"
                }
            }
        }

        let id: String
        var text: String
        let outgoing: Bool
        var turnID: String? = nil
        var failedBody: AnpaiAPI.Ref? = nil
        var dayStart: String? = nil
        var source: AnpaiAPI.SessionMessage? = nil
        var botNotice: BotNotice? = nil
        private(set) var confirmedReply = false
        private(set) var richText: ChatRichText? = nil

        var isSystemNotice: Bool {
            !outgoing && botNotice == nil && source?.message.from == "local" && source?.message.kind == "notice"
        }
        var isReply: Bool { !outgoing && botNotice == nil && !isSystemNotice }
        var triggersTurn: Bool {
            if outgoing || isSystemNotice { return true }
            if case .received = botNotice { return true }
            return false
        }

        static func isLocalSender(_ message: AnpaiAPI.Message, knownBotIDs: Set<String>) -> Bool {
            guard message.hop == 0, message.trust == "owner", message.kind == "question" else { return false }
            if message.from == "local" { return true }
            // Legacy unit-test fixtures spell the local human sender as "human".
            return message.from == "human" && !knownBotIDs.contains("human")
        }

        // Parse once on receipt (or body retry), never on each streamed chunk or SwiftUI redraw.
        mutating func applyReceipt(_ confirmed: Set<String>) {
            confirmedReply = isReply && source?.message.mid == id && source?.turn_id == turnID
                && turnID != nil && confirmed.contains(id)
            richText = confirmedReply && failedBody == nil ? ChatRichText.parse(text) : nil
        }

        mutating func restoreBody(_ value: String) {
            text = value
            failedBody = nil
            richText = confirmedReply ? ChatRichText.parse(value) : nil
        }
    }
    /// Metadata survives a failed body read so a successful retry can supply the same preview.
    private struct ReplyStamp: Equatable {
        let botID: String
        let sessionID: String
        let seq: Int
        let createdAt: String

        init?(_ record: AnpaiAPI.SessionMessage, session: AnpaiAPI.Session, validThreads: Set<String>? = nil) {
            let message = record.message
            // The local window sends a question, or a worker hands back to its supervisor, and the
            // bot writes a handoff reply on that thread. A dispatch, a forwarded message or an echo
            // isn't a reply.
            let threadMatches = validThreads?.contains(message.thread) ?? (message.thread == session.id)
            guard record.session_id == session.id, threadMatches,
                  message.kind == "handoff", message.from == session.bot_id,
                  !message.to.isEmpty, message.from != message.to else { return nil }
            botID = session.bot_id
            sessionID = session.id
            seq = record.seq
            createdAt = record.created_at
        }
    }

    private struct Preview: Equatable {
        let stamp: ReplyStamp
        let sentence: String?
    }
    private var previews: [DraftKey: Preview] = [:]
    private var unreadPreview: (mid: String, stamp: ReplyStamp)?

    /// Never take words and time from different records. A newer unreadable reply
    /// supersedes an older preview, even if the old body is retried later.
    /// Markdown stripping only reuses `richText` already parsed for a confirmed reply;
    /// unconfirmed messages stay on the plain-text summary path without calling `ChatRichText.parse`.
    private func recordPreview(_ stamp: ReplyStamp, text: String?, richText: ChatRichText? = nil) {
        let key = DraftKey(botID: stamp.botID, sessionID: stamp.sessionID)
        if let old = previews[key], old.stamp.seq > stamp.seq { return }
        let line = richText?.lastPreviewLine ?? text.flatMap { DecisionRow.lastLine($0)?.text }
        let sentence = line.map { line in
            let first = line.range(of: #"[。！？!?]|\.(?=\s|$)"#, options: .regularExpression)
            return String(line[..<(first?.upperBound ?? line.endIndex)].prefix(120))
        }
        previews[key] = Preview(stamp: stamp, sentence: sentence)
    }

    struct PersonDetail: Equatable {
        let line: String
        let time: String?
        let answering: Bool
        /// The avatar's live mark: `running`, `unknown` or `failed`; nil at rest.
        var status: String? = nil
        /// The staff member's detected model brand logo; nil for supervisors or unrecognized models.
        var modelBrand: ModelBrand? = nil
    }

    /// The roster row of a supervisor: the reply it is writing, else the last one's first sentence.
    /// A staff member's row shows its clean model name and thinking effort (with brand logo), never
    /// its CLI name, task summary or brief path.
    func detail(for bot: AnpaiAPI.Bot) -> PersonDetail {
        if !BotAvatarStyle.supervisorTypes.contains(bot.type) {
            let activity = workerActivity(for: bot.id)
            let subtitle = StaffModelSubtitle.resolve(for: bot)
            return PersonDetail(line: subtitle.text, time: nil, answering: false,
                                status: activity.status, modelBrand: subtitle.brand)
        }
        let fallback = PersonDetail(line: DisplayText.clean(bot.brief), time: nil, answering: false)
        let id = bot.id == selectedBotID ? selectedSessionID : preferredSession(for: bot.id)?.id
        guard let session = sessions.first(where: { $0.id == id && $0.bot_id == bot.id }) else { return fallback }
        if connection == .connected, streamNotice == nil, session.state == "busy",
           calibrationPending[session.id] == nil, calibrationPending[nil] == nil {
            return PersonDetail(line: "正在回答", time: nil, answering: true, status: "running")
        }
        guard let preview = previews[.init(botID: bot.id, sessionID: session.id)],
              let sentence = preview.sentence else { return fallback }
        let raw = preview.stamp.createdAt
        let date = (try? Date(raw, strategy: .iso8601)) ?? (try? Date(raw, strategy: .iso8601.time(includingFractionalSeconds: true)))
        let time = date.map { $0.formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)) }
        return PersonDetail(line: sentence, time: time, answering: false)
    }

    struct StreamGap: Identifiable, Equatable {
        let cursor: AnpaiAPI.Cursor
        let sessionID: String, turnID: String?, anchor: String?
        var id: String { cursor.epoch + ":" + String(cursor.seq) }
    }
    /// Isolated observable buffer for a single turn's streamed output (R1/R2).
    /// Appending in-order chunks is O(1) amortized and updates only this object's `cachedText`
    /// and `textVersion`, avoiding invalidation of `ConversationModel.turns` and historical rows.
    @Observable final class TurnStreamState {
        private(set) var chunks: [Int: String] = [:]
        private(set) var cachedText = ""
        private(set) var textVersion = 0
        @ObservationIgnored private var maxOffset = Int.min

        init(chunks: [Int: String] = [:]) {
            if !chunks.isEmpty { replaceChunks(chunks) }
        }

        func append(_ chunk: String, offset: Int) {
            if chunks[offset] == chunk { return }
            let inOrder = offset > maxOffset && chunks[offset] == nil
            chunks[offset] = chunk
            if inOrder {
                cachedText.append(chunk)
                maxOffset = offset
            } else {
                rebuildCachedText()
            }
            textVersion &+= 1
        }

        func replaceChunks(_ newChunks: [Int: String]) {
            chunks = newChunks
            rebuildCachedText()
            textVersion &+= 1
        }

        func copy() -> TurnStreamState {
            let clone = TurnStreamState()
            clone.chunks = chunks
            clone.cachedText = cachedText
            clone.textVersion = textVersion
            clone.maxOffset = maxOffset
            return clone
        }

        private func rebuildCachedText() {
            let ordered = chunks.keys.sorted()
            cachedText = ordered.compactMap { chunks[$0] }.joined()
            maxOffset = ordered.last ?? Int.min
        }
    }

    struct Turn: Identifiable, Equatable {
        enum Kind { case unknown, conversation, background }

        let id: String, sessionID: String
        var stream = TurnStreamState()
        var chunks: [Int: String] {
            get { stream.chunks }
            set {
                if !isKnownUniquelyReferenced(&stream) { stream = stream.copy() }
                stream.replaceChunks(newValue)
            }
        }
        var tools: [ToolActivity] = []
        var toolEvents: [Int: AnpaiAPI.TurnEvent] = [:]
        var state = "running"
        var failureReason: String?
        var inputMID: String?
        var kind: Kind = .unknown
        var durationMS: Int? = nil
        var key: TurnKey { TurnKey(sessionID: sessionID, turnID: id) }
        var text: String { stream.cachedText }
        var textVersion: Int { stream.textVersion }

        init(id: String, sessionID: String, chunks: [Int: String] = [:], tools: [ToolActivity] = [],
             toolEvents: [Int: AnpaiAPI.TurnEvent] = [:], state: String = "running",
             failureReason: String? = nil, inputMID: String? = nil, kind: Kind = .unknown,
             durationMS: Int? = nil) {
            self.id = id
            self.sessionID = sessionID
            self.stream = TurnStreamState(chunks: chunks)
            self.tools = tools
            self.toolEvents = toolEvents
            self.state = state
            self.failureReason = failureReason
            self.inputMID = inputMID
            self.kind = kind
            self.durationMS = durationMS
        }

        static func == (lhs: Turn, rhs: Turn) -> Bool {
            lhs.id == rhs.id && lhs.sessionID == rhs.sessionID && lhs.state == rhs.state
                && lhs.failureReason == rhs.failureReason && lhs.inputMID == rhs.inputMID
                && lhs.kind == rhs.kind && lhs.durationMS == rhs.durationMS
                && lhs.tools == rhs.tools && lhs.toolEvents == rhs.toolEvents
                && (lhs.stream === rhs.stream || lhs.stream.chunks == rhs.stream.chunks)
        }
    }
    /// One message from the moment Send is pressed: its mid is its identity until the history
    /// read carries the same mid. The phase is the single record of where that message is.
    struct Echo: Identifiable, Equatable {
        enum Phase: Hashable { case sending, sent, failed, sendUnconfirmed }
        let id: String, botID: String
        var sessionID: String
        let text: String
        var phase: Phase
        var failure: String? = nil
        var failureDetail: String? = nil
        var imageRefs: [AnpaiAPI.ImageRef]? = nil
        var line: String? {
            switch phase {
            case .sending: "发送中"
            case .sent: nil
            case .failed: failure ?? "没送到"
            case .sendUnconfirmed: "送达未确认"
            }
        }
    }
    private struct DraftKey: Hashable {
        let botID: String, sessionID: String?
    }
    private struct DraftState {
        var text = ""
        var pictures = [ChatPicture]()
        var version = 0
    }
    private struct PendingSend {
        let sessionID: String, input: AnpaiAPI.MessageInput, key: String
        let draftKey: DraftKey
        let clearedVersion: Int?
    }
    private struct PendingAnswer {
        let decisionID: String, body: AnpaiAPI.AnswerInput
    }
    private struct PendingResume {
        let sessionID: String, body: AnpaiAPI.ResumeInput, key: String
        let conversationKey: DraftKey, knownSessionIDs: Set<String>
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
        let recoveryID: String, serviceGeneration: String, body: InboxResumeInput, key: String
    }
    private struct PendingStart {
        let body: AnpaiAPI.SessionInput, key: String
        let conversationKey: DraftKey, originSessionID: String?
        let replacesEmptySession: Bool
    }
    struct TurnKey: Hashable {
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
    let archivedSupervisors: ArchivedSupervisorsStore
    static weak var activeLocal: ConversationModel?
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
        guard let nativeID = selected.cli_session_id, !nativeID.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            return [selected]
        }
        return sessions.filter {
            $0.id == id || ($0.cli_session_id == nativeID
                           && $0.cli == selected.cli && $0.bot_id == selected.bot_id)
        }
    }
    private let now: () -> Date
    /// The model's own clock, for a view that shows an instant the model measured.
    var currentTime: Date { now() }
    /// Waits out a failed calibration's backoff. Tests substitute a pause they release themselves.
    private let pause: @Sendable (Duration) async throws -> Void
    /// Waits out the empty slot a newly opened conversation keeps before it writes 「正在读取…」.
    private let slotDelay: @Sendable (Duration) async throws -> Void
    private let calibrations = InFlightLoads()
    private let polls = InFlightLoads()
    private let interruptRetries = InFlightLoads()
    private let historyRereads = InFlightLoads()
    private let snapshotRereads = InFlightLoads()
    private(set) var echoes: [Echo] = []
    private var leaseChecking = false
    private var leaseReadFailures: [String: Int] = [:]
    var leaseStatus: String?
    private var pendingSends: [String: PendingSend] = [:]
    private var pendingAnswers: [String: PendingAnswer] = [:]
    private var answerIntents: [String: String] = [:]
    private var answerNotices: [String: String] = [:]
    private var answerBusy: Set<String> = []
    private var checkingAnswers: Set<String> = []
    private var lastAnswerNoticeID: String?
    private var pendingResumes: [String: PendingResume] = [:]
    private var inboxRecovery: InboxRecovery?
    private var pendingInboxResumes: [String: PendingInboxResume] = [:]
    private var inboxInFlight: Set<String> = []
    private var inboxGeneration = 0
    private var pendingStarts: [DraftKey: PendingStart] = [:]
    private var pendingInterrupts: [TurnKey: PendingInterrupt] = [:]
    private var acceptedInterrupts: [TurnKey: PendingInterrupt] = [:]
    private var interruptInFlight: Set<String> = []
    private var deferredInterruptFailures: [String: InterruptFailure] = [:]
    private var seenInterruptFailures: Set<String> = []
    private var interruptCursors: [String: AnpaiAPI.Cursor] = [:]
    private var polling: Set<String> = []
    private var historyGeneration = 0
    var chatFooter: String? {
        let stream = connection == .unavailable ? nil : streamNotice?.text
        if let notice = selectedNotice {
            if notice.category == .history { return stream }
            if notice.category == .send && currentEchoes.contains(where: { $0.phase == .failed || $0.phase == .sendUnconfirmed }) {
                return stream
            }
            if notice.category == .resume && visibleChatBanner != .interrupted { return nil }
            return notice.text
        }
        return stream
    }

    enum HistoryRead { case waiting, ready, failed }
    private(set) var historyRead: HistoryRead = .waiting

    func retryHistory() async {
        guard let id = selectedSessionID, historyRead == .failed else { return }
        if chatPage == .failed { beginReadingSlot() }
        historyRead = .waiting
        await loadHistory(id)
    }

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
    /// Decision rows the latest snapshot could not read. Only a fresh read of the snapshot brings them back.
    private(set) var unreadableDecisions = 0
    var unreadableMessages = 0
    /// Whether an automatic re-read of the messages that did not come out is still running.
    var unreadableMessagesRereading: Bool { historyRereads.count > 0 }
    /// 快照补读（首读那一次和「重新读取」）：300ms 内是空槽，超过才算在读给人看；读完收起。
    enum SnapshotReread: Equatable { case none, slot, reading }
    private(set) var snapshotReread: SnapshotReread = .none
    private var snapshotRereadToken = 0
    private var snapshotRereadSlot: Task<Void, Never>?
    /// Whether a re-read of the snapshot rows that did not come out is still running.
    var snapshotRereading: Bool { snapshotReread != .none }
    /// One automatic re-read per conversation: the first read that leaves messages out tries once more.
    private var unreadableRereadUsed = false
    /// Only the first snapshot read of a launch re-reads itself; later ones leave the entry to the reader.
    private var sawFirstSnapshot = false
    var hasLoadedSnapshot: Bool { sawFirstSnapshot }
    var canPresentStartupWizard: Bool {
        hasLoadedSnapshot && unreadableSnapshotRows == 0 && sessions.isEmpty && selectedSessionID == nil
            && history.isEmpty && turns.isEmpty && work.tasks.isEmpty && openDecisions.isEmpty
            && busyConversations.isEmpty && pendingStarts.isEmpty && imports.isEmpty
            && drafts.values.allSatisfy { $0.text.isEmpty && $0.pictures.isEmpty }
    }

    var offersWorkspaceSetup: Bool { sawFirstSnapshot && bots.isEmpty && sessions.isEmpty }
    /// Client-side arrival timestamps for decisions created live on the stream (the frozen A2
    /// contract carries no `created_at` column on `decisions`).
    private(set) var decisionCreatedAt: [String: String] = [:]
    /// 换对象后的读取槽：300ms 内不写字，超过才写「正在读取…」；读完就收起。
    enum TimelineReading: Equatable { case none, slot, reading }
    private(set) var timelineReading: TimelineReading = .none
    private var slotToken = 0
    private var slotTask: Task<Void, Never>?
    /// How long a newly opened conversation keeps an empty slot before it says it is reading.
    static let readSlotWindow = Duration.milliseconds(300)
    private var streamGaps: [StreamGap] = []
    private var streamSessionCursors: [String: AnpaiAPI.Cursor] = [:]
    private var retryingBodies: Set<String> = []
    enum ConnectionState {
        case connecting, connected, unavailable
        var displayText: String? {
            switch self {
            case .connecting, .connected: nil
            case .unavailable: "连不上本机服务，正在重连"
            }
        }
    }
    private struct Notice {
        enum Category { case stream, history, outputConflict, send, start, resume, interrupt, turnStatus }
        let category: Category, text: String
    }
    private var notices: [DraftKey: Notice] = [:]
    private var streamNotice: Notice?
    private var drafts: [DraftKey: DraftState] = [:]
    // Only the text and completed batches belong to a draft. Outstanding imports belong to
    // their original draft key so a switch or reconnect cannot silently lose a decoded picture.
    private(set) var editorID = UUID()
    private(set) var pictureIssue: String?
    private var imports: [DraftKey: Int] = [:]
    private var importTails: [DraftKey: Task<Void, Never>] = [:]
    private var capability: AnpaiAPI.ImageCapability?
    private var capabilityID = UUID()
    private(set) var pictureCapabilityFailure: String?
    private(set) var originals: [String: [ChatPicture]] = [:]
    private var deliveryByTurn: [TurnKey: AnpaiAPI.ImageDelivery] = [:]
    private var sentTurns: [TurnKey: String] = [:]
    private var retriedPictureRows: Set<String> = []
    private var restartIssue: [String: String] = [:]

    var draftPictures: [ChatPicture] { selectedDraftKey.flatMap { drafts[$0]?.pictures } ?? [] }
    var draftVersion: Int { selectedDraftKey.flatMap { drafts[$0]?.version } ?? 0 }
    var pictureAccessIssue: String? {
        guard let session = selectedSession, session.bot_id == selectedBotID else { return "先开始对话" }
        return !canType || session.state == "ended" ? "这个会话只读" : nil
    }
    private var currentImports: Int { selectedDraftKey.flatMap { imports[$0] } ?? 0 }
    var pictureBlock: String? {
        if currentImports > 0 { return "正在检查图片" }
        guard !draftPictures.isEmpty else { return nil }
        if let issue = pictureAccessIssue { return issue }
        guard let capability else { return "还不能确认能否看图" }
        return capability.block(draftPictures)
    }
    var canRetryPictureCapability: Bool {
        !draftPictures.isEmpty && capability == nil && pictureCapabilityFailure != nil &&
            pictureAccessIssue == nil && currentImports == 0
    }
    private func resetEditor() {
        editorID = UUID()
        pictureIssue = nil
        capability = nil
        capabilityID = UUID()
        pictureCapabilityFailure = nil
        slashMenuDismissed = false
        slashSelectedIndex = 0
    }

    @discardableResult
    func addPictures(_ sources: [PictureSource]) -> Task<Void, Never>? {
        guard !sources.isEmpty else { return nil }
        if let reason = pictureAccessIssue { pictureIssue = reason; return nil }
        guard let key = selectedDraftKey else { return nil }
        let editor = editorID
        let previous = importTails[key]
        imports[key, default: 0] += 1
        let task = Task { [weak self] in
            await previous?.value
            let result: Result<[ChatPicture], Error>
            do { result = .success(try await PictureSource.batch(sources)) }
            catch { result = .failure(error) }
            guard let self else { return }
            defer {
                if let count = self.imports[key], count > 1 { self.imports[key] = count - 1 }
                else { self.imports[key] = nil; self.importTails[key] = nil }
            }
            if self.selectedDraftKey == key, self.editorID == editor, let reason = self.pictureAccessIssue {
                self.pictureIssue = reason
                return
            }
            do {
                var state = self.drafts[key] ?? DraftState()
                let all = state.pictures + (try result.get())
                guard all.count <= 4 else { throw PictureError("一次最多发 4 张图片") }
                guard all.reduce(0, { $0 + $1.bytes.count }) <= 2 * ChatPicture.limit else {
                    throw PictureError("图片合计不能超过 8 MB")
                }
                state.pictures = all
                state.version += 1
                self.drafts[key] = state
                if self.selectedDraftKey == key {
                    self.pictureIssue = nil
                    await self.refreshPictures()
                }
            } catch {
                // A result for an editor the person already left is not shown on the new draft.
                // A valid picture still landed in its original draft above.
                if self.editorID == editor, self.selectedDraftKey == key {
                    self.pictureIssue = (error as? PictureError)?.reason ?? "图片读取失败，请重新选择"
                }
            }
        }
        importTails[key] = task
        return task
    }

    func waitForPictures() async {
        guard let key = selectedDraftKey else { return }
        await importTails[key]?.value
    }

    func removePicture(_ id: UUID) {
        guard let key = selectedDraftKey, var state = drafts[key], pictureAccessIssue == nil,
              let i = state.pictures.firstIndex(where: { $0.id == id }) else { return }
        state.pictures.remove(at: i)
        state.version += 1
        drafts[key] = state
        pictureIssue = nil
    }

    // A failed message may be retried while the composer contains an unrelated draft.
    // Check the actual retry batch, including after a model or launch-mode change.
    private func canRetryPictures(_ pictures: [ChatPicture], session: String) async -> Bool {
        let editor = editorID
        guard selectedSessionID == session, pictureAccessIssue == nil, connection == .connected else { return false }
        let value = try? await client.get(["v1", "sessions", session, "images", "capability"], as: AnpaiAPI.ImageCapability.self)
        guard editor == editorID, selectedSessionID == session, pictureAccessIssue == nil else { return false }
        guard let value else { pictureIssue = "还不能确认能否看图"; return false }
        if let issue = value.block(pictures) { pictureIssue = issue; return false }
        pictureIssue = nil
        return true
    }

    func refreshPictures() async {
        guard let session = selectedSessionID, !draftPictures.isEmpty else { return }
        let request = UUID()
        capabilityID = request
        capability = nil
        do {
            let value = try await client.get(["v1", "sessions", session, "images", "capability"], as: AnpaiAPI.ImageCapability.self)
            guard capabilityID == request, selectedSessionID == session else { return }
            capability = value
            pictureCapabilityFailure = nil
        } catch {
            guard capabilityID == request, selectedSessionID == session else { return }
            capability = nil
            pictureCapabilityFailure = error is URLError ? "连不上本机服务" : "看图能力读取失败"
        }
    }
    func retryPictureCapability() async {
        await refreshPictures()
    }

    private func recordDelivery(_ turn: AnpaiAPI.SessionTurn) {
        let key = TurnKey(sessionID: turn.session_id, turnID: turn.id)
        if let delivery = turn.delivery {
            let old = deliveryByTurn[key]?.state
            if old != .delivered && old != .rejected && !(old == .unconfirmed && delivery.state == .pending) {
                deliveryByTurn[key] = delivery
            }
        }
        let state = deliveryByTurn[key]?.state
        if let mid = sentTurns[key] {
            let settled = state == .delivered
                || (turn.state == "succeeded" && state != .rejected)
                || (["failed", "interrupted"].contains(turn.state) && (state == .pending || state == .unconfirmed))
            if settled {
                originals.removeValue(forKey: mid)
                sentTurns.removeValue(forKey: key)
            }
        }
    }

    func pictureDelivery(_ row: History) -> AnpaiAPI.ImageDelivery? {
        guard let record = row.source, record.message.images != nil, let turn = record.turn_id else { return nil }
        return deliveryByTurn[TurnKey(sessionID: record.session_id, turnID: turn)]
    }

    func verifyPictures(_ row: History) async {
        guard let session = selectedSessionID, row.source?.message.images != nil,
              history.contains(where: { $0.id == row.id }) else { return }
        await loadHistory(session)
    }

    func showsPictureRetry(_ row: History) -> Bool {
        row.source?.session_id == selectedSessionID && pictureDelivery(row)?.state == .rejected
            && !retriedPictureRows.contains(row.id)
    }
    func retryPictures(_ row: History) async {
        guard let session = selectedSession, showsPictureRetry(row),
              row.failedBody == nil, canSend,
              let refs = row.source?.message.images, !refs.isEmpty else { return }
        let editor = editorID
        do {
            var pictures = originals[row.id] ?? []
            if pictures.isEmpty {
                for ref in refs { pictures.append(try await client.original(ref, session: session.id)) }
            }
            guard editorID == editor, canSend, await canRetryPictures(pictures, session: session.id),
                  canSend, showsPictureRetry(row) else { return }
            let sent = await submitNew(row.text, to: session, pictures: pictures)
            if sent {
                retriedPictureRows.insert(row.id)
                originals.removeValue(forKey: row.id)
            }
        } catch {
            if editorID == editor { pictureIssue = "图片读取失败，请重新读取" }
        }
    }

    // Persist only the original identifiers and normalized digests, never a draft or an upload reference.
    private static let journalKey = "chatPendingPictures"
    private var journal: [String: [String]] = [:] {
        didSet { sessionDefaults?.set(journal, forKey: Self.journalKey) }
    }
    private static let restartIssueText = "上次图片消息未确认，请核对历史，未送达需重新添加图片"
    private func checkJournal(_ session: String, records: [AnpaiAPI.SessionMessage]) {
        guard let entry = journal[session], let mid = entry.first, pendingSends[session] == nil else { return }
        if records.contains(where: { $0.session_id == session && $0.message.mid == mid &&
            $0.turn_id != nil && $0.message.thread == session && $0.message.to == selectedBotID &&
            $0.message.kind == "question" && $0.message.trust == "owner" && $0.message.from == "local" &&
            $0.message.images?.map(\.sha256) == Array(entry.dropFirst()) }) {
            journal[session] = nil
            restartIssue[session] = nil
        } else {
            restartIssue[session] = Self.restartIssueText
            // A complete history without this mid proves the service never received it.
            // Keep the warning for this visit, but do not ask again on every restart.
            if !records.contains(where: { $0.session_id == session && $0.message.mid == mid }) {
                journal[session] = nil
            }
        }
    }
    var restartIssueNotice: String? {
        guard let session = selectedSessionID, draftPictures.isEmpty else { return nil }
        return restartIssue[session]
    }
    var canDismissRestartIssue: Bool { restartIssueNotice != nil }
    func dismissRestartIssue() {
        guard let session = selectedSessionID else { return }
        restartIssue[session] = nil
        if journal[session] != nil { journal[session] = nil }
    }

    private var selectedDraftKey: DraftKey? {
        selectedBotID.map { DraftKey(botID: $0, sessionID: selectedSessionID) }
    }
    private func draftKey(for sessionID: String) -> DraftKey? {
        guard let botID = sessions.first(where: { $0.id == sessionID })?.bot_id ?? selectedBotID else { return nil }
        return DraftKey(botID: botID, sessionID: sessionID)
    }
    private func setNotice(_ text: String?, category: Notice.Category, for key: DraftKey?) {
        guard let key else { return }
        if let text { notices[key] = Notice(category: category, text: text) }
        else if notices[key]?.category == category { notices.removeValue(forKey: key) }
    }
    /// The selected conversation's notice. The poll loop's 「正在重新查这一轮的状态…」 belongs to a
    /// turn still live: a conversation with none, at rest or settled, never shows it, even if a
    /// cancelled loop or a missed event left the notice in place.
    private var selectedNotice: Notice? {
        guard let notice = selectedDraftKey.flatMap({ notices[$0] }) else { return nil }
        if notice.category == .turnStatus, activeTurn == nil { return nil }
        return notice
    }
    var bots: [AnpaiAPI.Bot] = []
    var sessions: [AnpaiAPI.Session] = []
    var decisions: [AnpaiAPI.Decision] = []
    var focusedDecisionID: String?
    private var expandedDecisionID: String?
    /// The option picked on each open card. Picking only selects; the card's own button submits it.
    private var decisionChoices: [String: String] = [:]
    /// A decision snapshot has been applied at least once, whole or not.
    private var decisionsRead = false
    var selectedBotID: String? { didSet { if oldValue != selectedBotID { resetEditor() } } }
    var selectedSessionID: String? { didSet { if oldValue != selectedSessionID { resetEditor() } } }
    private(set) var workerReturnLeadID: String?
    var history: [History] = []
    var turns: [Turn] = []
    var draft: String {
        get { selectedDraftKey.flatMap { drafts[$0]?.text } ?? "" }
        set {
            guard let key = selectedDraftKey else { return }
            var state = drafts[key] ?? DraftState()
            guard state.text != newValue else { return }
            pictureIssue = nil
            let hadSlashQuery = SlashCommandQuery.parse(draft: state.text) != nil
            state.text = newValue; state.version += 1; drafts[key] = state
            if SlashCommandQuery.parse(draft: newValue) != nil {
                ensureSlashCommandsLoaded(refreshIfStale: !hadSlashQuery)
            }
            slashMenuDismissed = false
            slashSelectedIndex = 0
        }
    }
    private(set) var slashCommands: [SlashCommandItem] = SlashCommandCatalog.builtinItems
    private(set) var slashSelectedIndex: Int = 0
    private(set) var slashMenuDismissed: Bool = false
    @ObservationIgnored private var slashCommandsLoaded = false
    @ObservationIgnored private var slashCommandsPinned = false
    @ObservationIgnored private var lastSlashScanAt: Date?
    @ObservationIgnored var slashCommandLoader: () -> [SlashCommandItem] = { SlashCommandCatalog.load() }
    private static let slashCacheTTL: TimeInterval = 30

    func setSlashCommands(_ items: [SlashCommandItem]) {
        slashCommands = items
        slashCommandsLoaded = true
        slashCommandsPinned = true
        slashSelectedIndex = 0
    }

    func reloadSlashCommands() {
        slashCommandsPinned = false
        slashCommands = slashCommandLoader()
        slashCommandsLoaded = true
        lastSlashScanAt = now()
        let count = slashCandidates.count
        if count == 0 {
            slashSelectedIndex = 0
        } else if slashSelectedIndex >= count {
            slashSelectedIndex = count - 1
        }
    }

    func ensureSlashCommandsLoaded(refreshIfStale: Bool = false) {
        guard !slashCommandsPinned else { return }
        if !slashCommandsLoaded {
            reloadSlashCommands()
            return
        }
        if refreshIfStale,
           let last = lastSlashScanAt,
           now().timeIntervalSince(last) > Self.slashCacheTTL {
            reloadSlashCommands()
        }
    }

    var slashQuery: String? {
        canType ? SlashCommandQuery.parse(draft: draft) : nil
    }

    var slashCandidates: [SlashCommandItem] {
        guard let query = slashQuery, !slashMenuDismissed else { return [] }
        return SlashCommandCatalog.filter(items: slashCommands, query: query)
    }

    var isSlashMenuOpen: Bool { !slashCandidates.isEmpty }

    var selectedSlashCommand: SlashCommandItem? {
        let items = slashCandidates
        guard !items.isEmpty else { return nil }
        return items[min(max(0, slashSelectedIndex), items.count - 1)]
    }

    func selectSlashIndex(_ index: Int) {
        let count = slashCandidates.count
        guard count > 0 else { slashSelectedIndex = 0; return }
        slashSelectedIndex = min(max(0, index), count - 1)
    }

    func moveSlashSelection(_ step: Int) {
        let count = slashCandidates.count
        guard count > 0 else { slashSelectedIndex = 0; return }
        let current = min(max(0, slashSelectedIndex), count - 1)
        slashSelectedIndex = ((current + step) % count + count) % count
    }

    func dismissSlashMenu() {
        slashMenuDismissed = true
    }

    func completeSlashCommand(_ item: SlashCommandItem) {
        draft = "/\(item.name) "
        slashMenuDismissed = false
        slashSelectedIndex = 0
    }

    func clearDraft() {
        guard let key = selectedDraftKey else { return }
        let version = (drafts[key]?.version ?? 0) + 1
        drafts[key] = DraftState(text: "", pictures: [], version: version)
        pictureIssue = nil
        slashMenuDismissed = false
        slashSelectedIndex = 0
    }

    var canArchiveSelectedSupervisor: Bool {
        guard let bot = selectedBot else { return false }
        return BotAvatarStyle.supervisorTypes.contains(bot.type) && !archivedSupervisors.isArchived(bot.id)
    }

    func resolvedOutgoingText(_ text: String, in session: AnpaiAPI.Session) -> String {
        guard text.trimmingCharacters(in: .whitespacesAndNewlines).hasPrefix("/") else { return text }
        ensureSlashCommandsLoaded()
        let trust = selectedBot?.trust ?? "external"
        let isExternal = session.origin != "human"
        return SlashCommandExpander.resolveOutgoing(
            text: text,
            items: slashCommands,
            trust: trust,
            isExternal: isExternal
        )
    }

    @discardableResult
    func executeBuiltinSlashCommand(
        _ command: BuiltinSlashCommand,
        onStartNewSession: (() async -> Void)? = nil,
        onOpenModelSettings: (() -> Void)? = nil
    ) async -> Bool {
        clearDraft()
        switch command {
        case .new:
            if let onStartNewSession {
                await onStartNewSession()
            } else {
                await startSession(forceNew: true)
            }
            return true
        case .model:
            onOpenModelSettings?()
            return true
        case .stop:
            await interrupt()
            return true
        case .archive:
            guard canArchiveSelectedSupervisor, let botID = selectedBotID else { return false }
            archiveSupervisor(botID)
            return true
        case .clear:
            return true
        }
    }
    var connection: ConnectionState = .connecting { didSet { if oldValue != connection { resetEditor() } } }
    var conversationMessage: String? {
        selectedNotice?.text ?? streamNotice?.text
    }
    var message: String? {
        conversationMessage ?? lastAnswerNoticeID.flatMap { answerNotices[$0] }
    }
    /// The notice under the timeline, unless the message's own echo already says it in place.
    var footerMessage: String? {
        guard let notice = selectedNotice else { return streamNotice?.text }
        let shownInPlace = notice.category == .send && currentEchoes.contains { $0.phase == .failed || $0.phase == .sendUnconfirmed }
        return shownInPlace ? streamNotice?.text : notice.text
    }
    private enum InboxFeedbackCategory { case checking, recovered, readFailed, resumeRejected, resumeUnknown }
    private var inboxFeedbackCategory: InboxFeedbackCategory?
    var inboxFeedback: String?
    var inboxRecoveryConfirmation: String? {
        inboxFeedbackCategory == .recovered ? inboxFeedback : nil
    }
    var inboxReadFailed = false
    var inboxChecking = false
    private var busyConversations: Set<DraftKey> = []
    var busy: Bool {
        if let key = selectedDraftKey, busyConversations.contains(key) { return true }
        return selectedBotID.map { inboxInFlight.contains($0) } ?? false
    }
    private func beginBusy(_ key: DraftKey) -> Bool {
        guard !busyConversations.contains(key) else { return false }
        busyConversations.insert(key); return true
    }
    private func endBusy(_ key: DraftKey) { busyConversations.remove(key) }
    var leaseNeedsReacquisition: Bool {
        selectedSessionID.flatMap { leases[leaseOwner($0)]?.uncertain } ?? false
    }
    var leaseHolder: String?
    var isReadOnly = false { didSet { if oldValue != isReadOnly { resetEditor() } } }
    var retrySendAvailable: Bool { selectedSessionID.flatMap { pendingSends[$0] } != nil }
    var retryAnswerAvailable: Bool { !pendingAnswers.isEmpty || !answerIntents.isEmpty }
    func retryAnswerAvailable(for decisionID: String) -> Bool {
        pendingAnswers[decisionID] != nil || answerIntents[decisionID] != nil
    }
    func answerIsBusy(_ decisionID: String) -> Bool { answerBusy.contains(decisionID) }
    func answerMessage(_ decisionID: String) -> String? { answerNotices[decisionID] }

    enum AnswerPhase: Equatable {
        case ready, confirming, submitting, checking, needsConfirmation, unconfirmed

        var locksOptions: Bool {
            switch self {
            case .confirming, .submitting, .checking, .unconfirmed: true
            case .ready, .needsConfirmation: false
            }
        }
    }

    func answerPhase(for decisionID: String) -> AnswerPhase {
        if checkingAnswers.contains(decisionID) { return .checking }
        if answerIsBusy(decisionID) { return answerUnconfirmed(decisionID) ? .submitting : .confirming }
        if answerUnconfirmed(decisionID) { return .unconfirmed }
        return answerRequiresConfirmation(for: decisionID) ? .needsConfirmation : .ready
    }
    /// An answer was sent and its result is not confirmed: the card keeps its option until it is.
    func answerUnconfirmed(_ decisionID: String) -> Bool { pendingAnswers[decisionID] != nil }
    /// `partial`: being read again (a snapshot re-read, or a stream gap). `unreadable`: the latest snapshot
    /// left that many decisions out and nothing re-reads it; 「重新读取」 does.
    enum DecisionsReadState: Equatable { case reading, partial, unreadable(Int), complete }
    /// Counts and「都定完了」need the whole list: a complete snapshot and no stream gap left to read again.
    var decisionsReadState: DecisionsReadState {
        if unreadableDecisions > 0 { return snapshotRereading ? .partial : .unreadable(unreadableDecisions) }
        if !checkingAnswers.isEmpty { return .partial }
        if decisionSnapshotCursor != nil && decisionCalibrationPending == nil { return .complete }
        return decisionsRead ? .partial : .reading
    }
    var openDecisions: [AnpaiAPI.Decision] { decisions.filter { $0.state == "open" } }
    var settledDecisions: [AnpaiAPI.Decision] { decisions.filter { $0.state != "open" } }
    var expandedDecision: AnpaiAPI.Decision? { decisions.first { $0.id == expandedDecisionID } }

    /// Toggles the in-chat decision drawer when there is a single pending decision.
    /// Stream updates and snapshots never open a card.
    func openDecisionFromChat() -> Bool {
        if expandedDecisionID != nil {
            closeExpandedDecision()
            return false
        }
        guard pendingDecisionCount == 1, let only = openDecisions.first else {
            closeExpandedDecision()
            return false
        }
        expandedDecisionID = only.id
        return true
    }

    func closeExpandedDecision() { expandedDecisionID = nil }

    func focusDecisionFromEvent(_ id: String) {
        closeExpandedDecision()
        focusedDecisionID = id
    }
    /// How many decisions wait for an answer; nil until the list has been read whole.
    var pendingDecisionCount: Int? { decisionsReadState == .complete ? openDecisions.count : nil }
    /// The rail's dot on 对话: a readable decision waits, even before the whole list arrives.
    var showsPendingDecisionDot: Bool { !openDecisions.isEmpty }
    /// The shell's bottom line: what the snapshot left out once the automatic re-read did not bring it back.
    /// While the 要你定 page is drawn and already says decisions did not come out, it says it alone (§24.3).
    func snapshotFooterCount(decisionsPageShown: Bool) -> Int? {
        guard unreadableSnapshotRows > 0, !snapshotRereading else { return nil }
        if decisionsPageShown, case .unreadable = decisionsReadState { return nil }
        return unreadableSnapshotRows
    }
    func choice(for decisionID: String) -> String? {
        guard let decision = decisions.first(where: { $0.id == decisionID && $0.state == "open" }) else {
            return nil
        }
        if let option = decisionChoices[decisionID], decision.options.contains(option) {
            return option
        }
        return nil
    }
    /// Picking sends nothing. While an answer is being signed or its result is unconfirmed the pick stays.
    /// Picking another option drops a lapsed confirmation of the old one.
    func choose(_ option: String, for decisionID: String) {
        guard decisions.contains(where: { $0.id == decisionID && $0.state == "open" && $0.options.contains(option) }),
              !answerBusy.contains(decisionID), pendingAnswers[decisionID] == nil else { return }
        decisionChoices[decisionID] = option
        if let intent = answerIntents[decisionID], intent != option {
            answerIntents.removeValue(forKey: decisionID)
            setAnswerNotice(nil, for: decisionID)
        }
    }
    /// A card that no longer takes an answer loses its pick, and nothing waits on it any more:
    /// an unconfirmed answer the record now carries is done; any other can no longer land.
    private func pruneDecisionState() {
        let open = Set(decisions.lazy.filter { $0.state == "open" }.map(\.id))
        decisionChoices = decisionChoices.filter { open.contains($0.key) }
        for decision in decisions where decision.state != "open" {
            if let pending = pendingAnswers.removeValue(forKey: decision.id) {
                answerIntents.removeValue(forKey: decision.id)
                setAnswerNotice(decision.answer == pending.body.answer ? nil
                                : decision.state == "expired" ? "答复没成功：决定已过期" : "答复没成功：和现在的状态对不上",
                                for: decision.id)
            } else if answerIntents.removeValue(forKey: decision.id) != nil {
                setAnswerNotice(nil, for: decision.id)
            }
        }
    }
    private func setAnswerNotice(_ text: String?, for decisionID: String) {
        if let text { answerNotices[decisionID] = text; lastAnswerNoticeID = decisionID }
        else {
            answerNotices.removeValue(forKey: decisionID)
            if lastAnswerNoticeID == decisionID { lastAnswerNoticeID = nil }
        }
    }
    var retryResumeAvailable: Bool { selectedSessionID.flatMap { pendingResumes[$0] } != nil }
    var retryInboxResumeAvailable: Bool {
        selectedBotID.map { pendingInboxResumes[$0] != nil } ?? false
    }
    private func inboxDisplayName(_ bot: String) -> String {
        bots.first(where: { $0.id == bot }).map { DisplayText.clean($0.name) } ?? "主管"
    }
    private func setInboxFeedback(_ text: String?, category: InboxFeedbackCategory? = nil) {
        inboxFeedback = text; inboxFeedbackCategory = text == nil ? nil : category
    }
    var canRefreshInboxRecovery: Bool {
        inboxReadFailed || inboxFeedbackCategory == .resumeRejected
    }
    var canResumeInbox: Bool {
        guard let bot = selectedBotID, selectedSession?.bot_id == bot else { return false }
        return pendingInboxResumes[bot] != nil ||
            (inboxRecovery?.recipient_bot_id == bot && inboxRecovery?.state == "pending")
    }
    var retryStartAvailable: Bool { selectedDraftKey.flatMap { pendingStarts[$0] } != nil }
    var retryInterruptAvailable: Bool {
        guard let turn = activeTurn else { return false }
        return pendingInterrupts[.init(sessionID: turn.sessionID, turnID: turn.id)] != nil
    }
    var selectedSession: AnpaiAPI.Session? { sessions.first { $0.id == selectedSessionID } }
    var selectedBot: AnpaiAPI.Bot? { bots.first { $0.id == selectedBotID } }
    var sessionChoices: [AnpaiAPI.Session] {
        sessions.filter { $0.bot_id == selectedBotID }.sorted(by: Self.moreRecent)
    }
    private nonisolated static func moreRecent(_ a: AnpaiAPI.Session, _ b: AnpaiAPI.Session) -> Bool {
        a.started_at == b.started_at ? a.id > b.id : a.started_at > b.started_at
    }

    // Only identifiers go to the window's preferences. The body cache is in memory, per service epoch.
    private var rememberedSessions: [String: String] = [:]
    @ObservationIgnored private var sessionDefaults: UserDefaults?
    private static let memoryKey = "chatSelectedSessions"

    func prepareForLaunch(leadID: String, defaults: UserDefaults?) {
        guard !sawFirstSnapshot else { return }
        sessionDefaults = defaults
        journal = defaults?.dictionary(forKey: Self.journalKey) as? [String: [String]] ?? [:]
        rememberedSessions = defaults?.dictionary(forKey: Self.memoryKey) as? [String: String] ?? [:]
        // Resolve this before the first history request, not after briefly opening the first bot.
        selectedBotID = leadID
    }

    private func preferredSession(for botID: String) -> AnpaiAPI.Session? {
        let choices = sessions.filter { $0.bot_id == botID }
        return choices.first { $0.id == rememberedSessions[botID] } ?? choices.min(by: Self.moreRecent)
    }

    var startTitle: String? {
        guard canStartNewSession, !retryStartAvailable, !retryResumeAvailable, !retrySendAvailable,
              !retryInterruptAvailable, !retryInboxResumeAvailable else { return nil }
        if isUnresumableEmptyInterruptedSession { return isReadOnly ? nil : "开始新对话" }
        return selectedSession == nil ? "开始对话" : "新开对话"
    }
    var canStartNewSession: Bool {
        selectedBot != nil && !selectedSupervisorIsArchived
            && (selectedSession == nil || ["unknown", "ended"].contains(selectedSession!.state))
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
    private var isEmptyHumanSession: Bool {
        guard let session = selectedSession, session.bot_id == selectedBotID, session.origin == "human",
              historyRead == .ready, currentStreamGaps.isEmpty,
              calibrationPending[session.id] == nil, calibrationPending[nil] == nil,
              session.cli_session_id?.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ?? true,
              session.interrupted_turn == nil, currentTurns.isEmpty, history.isEmpty, unreadableMessages == 0,
              pendingSends[session.id] == nil, journal[session.id] == nil else { return false }
        // Rejected sends are local echoes. A sent or unconfirmed echo still belongs to this session.
        return currentEchoes.allSatisfy { $0.phase == .failed }
    }
    var isUnresumableEmptyInterruptedSession: Bool {
        selectedSession?.state == "unknown" && isEmptyHumanSession
    }
    var isOutdatedEmptySession: Bool {
        guard let session = selectedSession, let bot = selectedBot, session.bot_id == bot.id,
              session.bot_version < bot.version, ["idle", "unknown", "ended"].contains(session.state),
              !selectedSupervisorIsArchived, !isReadOnly else { return false }
        return isEmptyHumanSession
    }
    private var shouldReplaceEmptySession: Bool {
        isUnresumableEmptyInterruptedSession || isOutdatedEmptySession
    }
    var visibleChatBanner: ChatBanner? {
        let banner = chatBanner
        guard banner == .interrupted, isUnresumableEmptyInterruptedSession else { return banner }
        if leaseStatus != nil { return .lease }
        if canResumeInbox || inboxChecking || (inboxFeedback != nil && inboxRecoveryConfirmation == nil) { return .inbox }
        return nil
    }
    var canSend: Bool {
        pictureBlock == nil && canRetryEcho
    }
    var canRetryEcho: Bool {
        connection == .connected && !busy && canType && activeTurn == nil
            && selectedSessionID.flatMap({ pendingSends[$0] }) == nil
            && (selectedSession?.state == "idle" || isUnresumableEmptyInterruptedSession)
    }
    /// Echoes of the selected conversation that its history does not carry yet.
    var currentEchoes: [Echo] {
        let read = Set(history.map(\.id))
        return echoes.filter { $0.botID == selectedBotID && $0.sessionID == selectedSessionID && !read.contains($0.id) }
    }
    /// The box takes text once a conversation is open and the input is not held elsewhere; sending waits
    /// for canSend. With no conversation there is nothing to keep the text, and starting one would leave it behind.
    var canType: Bool { selectedBot != nil && selectedSession != nil && !isReadOnly && !selectedSupervisorIsArchived }
    private var answering: Bool { activeTurn != nil || selectedSession?.state == "busy" }
    /// Shown in the empty input box.
    var inputPlaceholder: String? {
        guard canType, !canSend else { return nil }
        if connection != .connected { return "连不上本机服务，可以先写着" }
        if answering { return "它还在答，可以先写下一句" }
        return "现在发不了，可以先写着"
    }
    /// Why text that is in the box cannot be sent now; the first case that holds. With no conversation,
    /// or an ended one, there is nothing to send to and the start button in the top bar is the way on.
    var sendBlockedReason: String? {
        if let issue = pictureBlock ?? pictureIssue { return issue }
        if let issue = restartIssueNotice { return issue }
        guard canType, !canSend, !draftPictures.isEmpty || !draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              let state = selectedSession?.state, state != "ended" else { return nil }
        if connection != .connected { return "连上本机服务后再发" }
        if selectedSessionID.flatMap({ pendingSends[$0] }) != nil { return "上一条还在发，等一下" }
        if answering { return "等它答完再发" }
        switch state {
        case "starting": return "它还在启动，好了再发"
        case "unknown": return "它的状态不明，暂时发不了"
        default: return busy ? "正在读取，等一下" : "现在发不了，等一下"
        }
    }
    init(client: APIClient, proof: any HumanProofProviding, now: @escaping () -> Date = Date.init,
         pause: @escaping @Sendable (Duration) async throws -> Void = { try await Task.sleep(for: $0) },
         slotDelay: @escaping @Sendable (Duration) async throws -> Void = { try await Task.sleep(for: $0) },
         archivedSupervisors: ArchivedSupervisorsStore = ArchivedSupervisorsStore(defaults: nil)) {
        self.client = client; self.proof = proof; self.now = now; self.pause = pause; self.slotDelay = slotDelay
        self.archivedSupervisors = archivedSupervisors
        self.work = WorkModel(client: client, proof: proof)
        self.events = EventModel(client: client)
    }
    private func rejected(_ status: Int) -> Bool { (400..<500).contains(status) || status == 501 }
    private func rejected(_ error: APIClientError) -> Bool {
        if let status = error.remoteStatus { return rejected(status) }
        return false
    }
    /// A compact, cleaned reason for a failed send: the service's own displayable text when
    /// it sent one, otherwise a friendly Chinese explanation. Never includes raw bodies,
    /// headers, tokens or stack traces.
    static func sendFailureDetail(_ error: any Error) -> String {
        if let api = error as? APIClientError {
            if case .remoteWithMessage(_, let code, let message) = api,
               let cleaned = cleanedServiceMessage(message, code: code) {
                return cleaned
            }
            if let status = api.remoteStatus {
                switch status {
                case 409: return "对话状态或 Bot 版本变了，请按提示处理后重试，或开一个新对话"
                case 400, 422: return "服务没接受这条消息，请检查内容后再试"
                case 401, 403: return "没有权限发这条消息，请检查权限后再试"
                case 404: return "找不到这个对话了，请返回列表重新选择"
                case 429: return "发得太频繁了，稍后再试"
                case 500...: return "本机服务出错了，稍后再试"
                default: return "服务拒绝了这条消息，请稍后再试"
                }
            }
            switch api {
            case .invalidEndpoint, .insecureToken: return "连不上本机服务，请稍后再试"
            case .invalidRequest: return "这次请求没发出去，请再试一次"
            case .invalidResponse: return "本机服务回的内容看不懂，请稍后再试"
            case .streamAlreadyRunning, .unverifiedStreamStart: return "连接出了点问题，请稍后再试"
            default: return "没送到，请稍后再试"
            }
        }
        if error is URLError { return "连不上本机服务，请检查网络后再试" }
        if error is DecodingError { return "本机服务回的内容看不懂，请稍后再试" }
        return "发送出错了，请稍后再试"
    }
    private static func cleanedServiceMessage(_ raw: String?, code: String) -> String? {
        guard let raw else { return nil }
        let clean = DisplayText.clean(raw)
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
        guard !clean.isEmpty, clean != code else { return nil }
        return String(clean.prefix(240))
    }
    /// Why the service refused an answer: its own words when it gives a reason beyond the code
    /// (a late answer is told 决定已过期), the fixed texts otherwise.
    static func refusalMessage(code: String, reason: String?) -> String {
        if let reason, !reason.isEmpty, reason != code { return "答复没成功：" + String(DisplayText.clean(reason).prefix(160)) }
        return code == "HUMAN_PROOF_REQUIRED" ? "确认失效了" : "答复没成功：服务拒绝了这次请求"
    }
    private func proofFailure(_ error: Error, action: String) -> String {
        guard let error = error as? HumanProofError else { return action + "没成功：连不上本机服务" }
        switch error {
        case .unavailable: return action + "没成功：没能确认是你本人在操作"
        case .identityMismatch: return "这份安排不是正式签名的版本，不能做这一步"
        case .expired: return "确认超时了"
        case .rejected: return action + "没成功：服务拒绝了这次请求"
        case .invalidResponse: return action + "没成功：确认出了错"
        }
    }

    static func local() -> ConversationModel {
        let env = ProcessInfo.processInfo.environment
        let configuration = LocalServiceConfiguration(resources: Bundle.main.resourceURL ?? Bundle.main.bundleURL)
        let runtime = env["ANPAI_RUNTIME_DIR"] ?? configuration.dataDirectory.appendingPathComponent("run").path
        let client = try! APIClient(baseURL: configuration.endpoint, tokenFile: configuration.tokenFile)
        let model = ConversationModel(client: client,
                                      proof: HumanProofBridge(socketPath: runtime + "/human-proof.sock"),
                                      archivedSupervisors: ArchivedSupervisorsStore(defaults: .standard))
        activeLocal = model
        return model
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
                    streamDisconnected()
                    while !Task.isCancelled, connectionGeneration == generation {
                        try? await Task.sleep(for: .seconds(1))
                    }
                } catch {
                    guard !Task.isCancelled else { return }
                    streamDisconnected()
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
            await checkConnection()
            try? await Task.sleep(for: .seconds(5))
        }
    }

    func streamDisconnected() {
        streamNotice = Notice(category: .stream, text: "实时连接失败")
    }

    private(set) var probing = false
    func checkConnection() async {
        guard !probing else { return }
        probing = true
        defer { probing = false }
        do {
            _ = try await client.status()
            guard !Task.isCancelled else { return }
            if connection == .unavailable {
                connectionGeneration += 1
                scheduleCalibration(restart: true)
            }
            connection = .connected
        } catch { if !Task.isCancelled { connection = .unavailable } }
    }

    func apply(_ update: APIStream.Update) {
        switch update {
        case .snapshot(let snapshot):
            let cursor = AnpaiAPI.Cursor(epoch: snapshot.epoch, seq: snapshot.high_watermark)
            let previousEpoch = replayCursor?.epoch ?? sessionSnapshotCursor?.epoch ?? decisionSnapshotCursor?.epoch
            if previousEpoch != snapshot.epoch {
                resetEditor()
                for i in turns.indices { turns[i].tools = []; turns[i].toolEvents = [:] }
                streamGaps.removeAll()
                seenStreamGaps.removeAll()
                historyGeneration += 1
                previews.removeAll()
                unreadPreview = nil
                sessions.removeAll(); streamSessionCursors.removeAll(); sessionSnapshotCursor = nil
                decisions.removeAll(); streamDecisionCursors.removeAll(); decisionSnapshotCursor = nil
                closeExpandedDecision()
                calibrationPending = calibrationPending.filter { $0.value.epoch == snapshot.epoch }
                if decisionCalibrationPending?.epoch != snapshot.epoch { decisionCalibrationPending = nil }
                // Another service epoch may have finished a run while the stream was away: read the
                // runs of every task a supervisor still has `running` once more, a read still in
                // flight included.
                runsReread.formUnion(runsReading)
                runsReadRevision.removeAll()
                cancelCalibration()
            }
            replayedSessions.removeAll()
            replayCursor = cursor
            bots = snapshot.objects.bots
            work.tasks = snapshot.objects.tasks
            work.bots = bots
            refreshWorkerRuns()
            mergeConversationSnapshot(snapshot, cursor: cursor)
            events.replace(snapshot.objects.events ?? [])
            // 首读有行没读出来时自己补读一次；之后的快照留给「重新读取」（X4）。
            let firstRead = !sawFirstSnapshot
            sawFirstSnapshot = true
            if firstRead, snapshot.unreadableRows > 0, !snapshotRereading, calibrationTask == nil,
               calibrationPending.isEmpty, decisionCalibrationPending == nil {
                startSnapshotReread()
            }
            if streamNotice?.category == .stream { streamNotice = nil }
            if !bots.contains(where: { $0.id == selectedBotID }) {
                selectBot(activeSupervisors.first?.id
                          ?? bots.first { BotAvatarStyle.supervisorTypes.contains($0.type) }?.id
                          ?? bots.first?.id)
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
                    ? conversationRows.last(where: { if case .echo = $0 { false } else { true } })?.id : nil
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
                // A session at rest has no turn whose status is still being looked up.
                if ["idle", "ended", "unknown"].contains(session.state) { clearTurnStatus(session.id) }
                if session.id == selectedSessionID,
                   ["idle", "ended", "unknown"].contains(session.state) || (session.state == "busy" && activeTurn == nil) {
                    Task { await loadHistory(session.id) }
                }
            case .output(let output):
                recordOutput(output, index: turnIndex(output.turn_id, sessionID: output.session_id))
                poll(output.session_id, output.turn_id)
            case .turn(let event):
                let i = turnIndex(event.turn_id, sessionID: event.session_id)
                if let duration = event.duration_ms { turns[i].durationMS = duration }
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
                // An event that ends the turn settles it: nothing is left to look up again.
                if event.duration_ms != nil || event.ended_at != nil { clearTurnStatus(event.session_id) }
                poll(event.session_id, event.turn_id)
            case .task(let task):
                work.update(task)
                if task.graph_ref != nil && task.id == work.selectedID {
                    Task { await work.refreshDetail() }
                }
                taskChanged(task)
            case .run(let run):
                work.update(run)
                recordFinishedRun(run)
            case .event(let event): events.update(event)
            case .decisionCreated(let decision):
                if decisionCreatedAt[decision.id] == nil {
                    decisionCreatedAt[decision.id] = ISO8601DateFormatter().string(from: Date())
                }
                let cursor = AnpaiAPI.Cursor(epoch: stream.epoch, seq: stream.seq)
                if !Self.covers(decisionSnapshotCursor, cursor), !Self.covers(streamDecisionCursors[decision.id], cursor) {
                    streamDecisionCursors[decision.id] = cursor
                    upsert(decision); events.decisionChanged(decision)
                }
            case .decisionAnswered(let decision), .decisionExpired(let decision):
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
                // The gap is read past. Decisions this read left out are not read again for it (X4):
                // the page says how many, and 「重新读取」 reads them.
                if decisionCovered { decisionCalibrationPending = nil }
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
                            applyTurnState(session: turn.sessionID, turn: turn.id, state: status.state, durationMS: status.duration_ms)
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
                if damagedSessions { throw APIClientError.invalidResponse }
                delay = .seconds(4)
            } catch {
                guard !Task.isCancelled else { return }
                try? await pause(delay)
                delay = min(delay * 2, .seconds(60))
            }
        }
    }
    private func mergeConversationSnapshot(_ snapshot: AnpaiAPI.Snapshot, cursor: AnpaiAPI.Cursor) {
        let freshDecisions = decisionSnapshotCursor.map { Self.covers(cursor, $0) } ?? true
        Self.mergeRows(snapshot.objects.sessions, into: &sessions, id: \.id, complete: snapshot.unreadableSessions == 0,
                       at: cursor, watermark: &sessionSnapshotCursor, rows: &streamSessionCursors)
        Self.mergeRows(snapshot.objects.decisions, into: &decisions, id: \.id, complete: snapshot.unreadableDecisions == 0,
                       at: cursor, watermark: &decisionSnapshotCursor, rows: &streamDecisionCursors)
        if freshDecisions {
            decisionsRead = true
            // Until a snapshot reads every decision the count stays hidden. Whichever read brings
            // them back clears this at once: the first read's re-read, 「重新读取」, a reconnect, a gap.
            unreadableDecisions = snapshot.unreadableDecisions
        }
        pruneDecisionState()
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
        let state = turns[index].stream
        if let existing = state.chunks[output.offset] {
            if existing != output.chunk {
                setNotice("输出片段冲突", category: .outputConflict, for: draftKey(for: output.session_id))
            }
        } else {
            state.append(output.chunk, offset: output.offset)
        }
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
        turns[index].tools = Self.rebuildTools(turns[index].toolEvents)
    }

    /// Use stream order for pairing, including when a replay supplies an earlier event.
    static func rebuildTools(_ events: [Int: AnpaiAPI.TurnEvent]) -> [ToolActivity] {
        var tools: [ToolActivity] = []
        for (key, event) in events.sorted(by: { $0.key < $1.key }) {
            ToolActivity.record(event, in: &tools, fallbackID: "seq-" + String(key))
        }
        return tools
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
                        if let duration = event.duration_ms { turns[index].durationMS = duration }
                        recordTool(event, seq: seq, index: index)
                    case .turn(let event) where event.kind == "error" && sessionIDs.contains(event.session_id):
                        if let duration = event.duration_ms {
                            turns[historyTurnIndex(event.turn_id, sessionID: event.session_id)].durationMS = duration
                        }
                        recordFailureReason(event)
                    case .turn(let event) where sessionIDs.contains(event.session_id) && event.duration_ms != nil:
                        if let duration = event.duration_ms {
                            turns[historyTurnIndex(event.turn_id, sessionID: event.session_id)].durationMS = duration
                        }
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
        if let interrupted = session.interrupted_turn, let duration = interrupted.duration_ms,
           let i = turns.firstIndex(where: { $0.id == interrupted.id && $0.sessionID == interrupted.session_id }) {
            turns[i].durationMS = duration
        }
    }
    private func upsert(_ decision: AnpaiAPI.Decision) {
        if let i = decisions.firstIndex(where: { $0.id == decision.id }) { decisions[i] = decision } else { decisions.append(decision) }
        pruneDecisionState()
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
        guard selectedBotID == bot.id, canUpgradeEmptySession, let sessionID = selectedSessionID else { return }
        Task { [weak self] in
            guard let self, self.selectedSessionID == sessionID, self.canUpgradeEmptySession else { return }
            await self.startSession(forceNew: true)
        }
    }
    private var canUpgradeEmptySession: Bool {
        connection == .connected && !busy && !retryStartAvailable && currentImports == 0 && isOutdatedEmptySession
    }
    var activeSupervisors: [AnpaiAPI.Bot] {
        bots.filter { BotAvatarStyle.supervisorTypes.contains($0.type) && !archivedSupervisors.isArchived($0.id) }
    }

    var archivedSupervisorBots: [AnpaiAPI.Bot] {
        bots.filter { BotAvatarStyle.supervisorTypes.contains($0.type) && archivedSupervisors.isArchived($0.id) }
    }

    func isSupervisorArchived(_ botID: String) -> Bool {
        archivedSupervisors.isArchived(botID)
    }

    /// Archives a supervisor locally without deleting any server ledger records.
    /// If the archived supervisor is currently selected and another unarchived supervisor exists,
    /// selection moves automatically to the first unarchived supervisor.
    func archiveSupervisor(_ botID: String) {
        let trimmed = botID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        archivedSupervisors.archive(trimmed)
        if selectedBotID == trimmed,
           let next = activeSupervisors.first(where: { $0.id != trimmed }) {
            selectBot(next.id)
        }
    }

    /// Restores an archived supervisor back into the active sidebar list.
    func unarchiveSupervisor(_ botID: String) {
        guard !botID.isEmpty else { return }
        archivedSupervisors.unarchive(botID)
    }

    func selectBot(_ id: String?) {
        if selectedBotID != id {
            inboxGeneration += 1; inboxRecovery = nil; setInboxFeedback(nil)
            inboxReadFailed = false; inboxChecking = false
        }
        if let id, isSupervisor(id) {
            workerReturnLeadID = nil
        }
        selectedBotID = id
        selectSession(id.flatMap { preferredSession(for: $0)?.id })
    }
    private func rememberSession(_ id: String, for bot: String) {
        guard rememberedSessions[bot] != id else { return }
        rememberedSessions[bot] = id
        sessionDefaults?.set(rememberedSessions, forKey: Self.memoryKey)
    }

    func selectSession(_ id: String?, load: Bool = true) {
        if let id, let bot = selectedBotID {
            guard sessions.contains(where: { $0.id == id && $0.bot_id == bot }) else { return }
            // A deferred load is provisional. Resume commits its choice with the receipt.
            if load { rememberSession(id, for: bot) }
        }
        guard selectedSessionID != id else { return }
        unreadPreview = nil
        historyGeneration += 1
        historyRead = .waiting
        selectedSessionID = id; history = []; unreadableMessages = 0; isReadOnly = false; leaseHolder = nil; leaseStatus = nil
        unreadableRereadUsed = false
        endReadingSlot()
        if let id, load {
            beginReadingSlot()
            Task {
                await loadHistory(id)
                guard selectedSessionID == id else { return }
                await checkLease(id)
                if selectedSessionID == id { await refreshInboxRecovery() }
            }
        }
    }
    /// 换了对象：先留一个空槽，300ms 内不写字；超过才写「正在读取…」。
    private func beginReadingSlot() {
        slotToken += 1
        let token = slotToken
        timelineReading = .slot
        slotTask?.cancel()
        slotTask = Task { [weak self] in
            try? await self?.slotDelay(Self.readSlotWindow)
            guard !Task.isCancelled, let self, self.slotToken == token else { return }
            self.timelineReading = .reading
        }
    }
    /// The read for the newly opened conversation has settled, or the object changed again.
    private func endReadingSlot() {
        slotToken += 1
        slotTask?.cancel(); slotTask = nil
        timelineReading = .none
    }
    func outputIsInHistory(_ turn: Turn) -> Bool {
        if history.contains(where: { $0.isReply && $0.turnID == turn.id }) { return true }
        guard !["running", "cancel_pending"].contains(turn.state), !turn.text.isEmpty,
              let mid = turn.inputMID, let start = history.firstIndex(where: { $0.id == mid }) else { return false }
        let replies = history.dropFirst(start + 1).prefix { $0.isReply }.map(\.text).joined()
        return replies == turn.text
    }
    @discardableResult
    func startSession(forceNew: Bool = false) async -> AnpaiAPI.Session? {
        guard !busy, connection == .connected, let key = selectedDraftKey else { return nil }
        let existing = pendingStarts[key]
        let allowed = forceNew
            ? (!selectedSupervisorIsArchived && !isReadOnly && activeTurn == nil
               && !retryResumeAvailable && !retrySendAvailable && !retryInterruptAvailable && !retryInboxResumeAvailable)
            : (startTitle != nil)
        let replacesEmptySession = existing?.replacesEmptySession ?? shouldReplaceEmptySession
        guard !replacesEmptySession || (shouldReplaceEmptySession && !isReadOnly && !selectedSupervisorIsArchived && currentImports == 0)
        else { return nil }
        guard existing != nil || allowed, beginBusy(key) else { return nil }
        defer { endBusy(key) }

        let pending: PendingStart
        if let existing {
            pending = existing
        } else {
            guard let bot = selectedBot else { return nil }
            pending = PendingStart(body: .init(bot_id: bot.id, workdir: bot.studio), key: UUID().uuidString,
                                   conversationKey: key, originSessionID: key.sessionID,
                                   replacesEmptySession: replacesEmptySession)
        }
        pendingStarts[key] = pending
        do {
            let session = try await client.write(["v1", "sessions"], body: pending.body, key: pending.key, as: AnpaiAPI.Session.self)
            completeStart(pending, session: session)
            return session
        } catch let error as APIClientError {
            if rejected(error) {
                pendingStarts.removeValue(forKey: pending.conversationKey)
                setNotice("开不了新对话：服务拒绝了这次请求", category: .start, for: pending.conversationKey)
            } else { await reconcileUnknownStart(pending) }
        } catch { await reconcileUnknownStart(pending) }
        return nil
    }
    private func completeStart(_ pending: PendingStart, session: AnpaiAPI.Session) {
        guard pendingStarts[pending.conversationKey]?.key == pending.key, session.bot_id == pending.body.bot_id,
              session.workdir == pending.body.workdir else { return }
        pendingStarts.removeValue(forKey: pending.conversationKey); upsert(session)
        setNotice(nil, category: .start, for: pending.conversationKey)
        if selectedBotID == session.bot_id && selectedSessionID == pending.originSessionID {
            if pending.replacesEmptySession {
                guard shouldReplaceEmptySession, !isReadOnly, !selectedSupervisorIsArchived, currentImports == 0 else { return }
                moveEmptySessionInput(from: pending.conversationKey, to: session.id)
            }
            selectSession(session.id)
        } else if pending.replacesEmptySession, selectedBotID != session.bot_id,
                  rememberedSessions[session.bot_id] == nil || rememberedSessions[session.bot_id] == pending.originSessionID {
            rememberSession(session.id, for: session.bot_id)
        }
    }
    private func moveEmptySessionInput(from oldKey: DraftKey, to sessionID: String) {
        if let draft = drafts.removeValue(forKey: oldKey) {
            drafts[DraftKey(botID: oldKey.botID, sessionID: sessionID)] = draft
        }
        for index in echoes.indices where echoes[index].sessionID == oldKey.sessionID && echoes[index].phase == .failed {
            echoes[index].sessionID = sessionID
        }
        setNotice(nil, category: .send, for: oldKey)
    }
    private func reconcileUnknownStart(_ pending: PendingStart) async {
        _ = try? await readAllPages(["v1", "sessions"], as: AnpaiAPI.Session.self)
        setNotice("还没确认对话已打开", category: .start, for: pending.conversationKey)
    }
    private func setEchoPhase(_ mid: String, _ phase: Echo.Phase) {
        if let i = echoes.firstIndex(where: { $0.id == mid }) {
            echoes[i].phase = phase
            if phase != .failed { echoes[i].failureDetail = nil }
        }
    }
    private func failEcho(_ mid: String, detail: String? = nil) {
        guard let echo = echoes.first(where: { $0.id == mid }) else { return }
        if journal[echo.sessionID]?.first == mid { journal[echo.sessionID] = nil }
        setEchoPhase(mid, .failed)
        if let i = echoes.firstIndex(where: { $0.id == mid }) {
            echoes[i].failureDetail = detail
        }
        setNotice("没送到", category: .send, for: DraftKey(botID: echo.botID, sessionID: echo.sessionID))
    }
    private func readAllPages<Value: Decodable & Sendable>(_ path: [String], as: Value.Type) async throws -> [Value] {
        var values: [Value] = [], after = 0
        while true {
            let page = try await client.get(path, query: ["after": String(after), "limit": "100"], as: AvailablePage<Value>.self)
            guard page.failures == 0 else { throw APIClientError.invalidResponse }
            values += page.values
            guard let next = page.next_after else { return values }
            guard next > after else { throw APIClientError.invalidResponse }
            after = next
        }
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
            // A history refresh can race a lost receipt. Keep the local row and
            // its recovery actions until the matching turn has been verified.
            var mids = Set<String>()
            var duplicateMIDs = Set<String>()
            records.removeAll {
                guard !mids.insert($0.message.mid).inserted else { return false }
                duplicateMIDs.insert($0.message.mid)
                return true
            }
            let bot = sessions.first { $0.id == id }?.bot_id
            var restored: [(AnpaiAPI.SessionTurn, Turn.Kind)] = []
            var seen: Set<TurnKey> = []
            for record in records {
                if let turn = record.turn_id, seen.insert(TurnKey(sessionID: record.session_id, turnID: turn)).inserted,
                   let status = try? await client.get(["v1", "sessions", record.session_id, "turns", turn], as: AnpaiAPI.SessionTurn.self),
                   status.id == turn, status.session_id == record.session_id {
                    let kind: Turn.Kind
                    switch record.message.kind {
                    case "dispatch": kind = .background
                    case "question" where record.message.to == bot: kind = .conversation
                    case "notice" where record.message.from == "local" && record.message.to == bot && record.message.trust == "owner" && record.message.hop == 0:
                        kind = .conversation
                    case "handoff" where record.message.to == bot && record.message.from != bot && record.message.trust == "owner":
                        kind = .conversation
                    default: kind = .unknown
                    }
                    restored.append((status, kind))
                }
            }
            let knownBotIDs = Set(bots.map(\.id))
            var rows: [History] = []
            var previousDay: Date?
            for record in records {
                try Task.checkCancellation()
                let ref = record.message.body_ref
                let text = try? await readHistoryBody(ref)
                let isOutgoing = History.isLocalSender(record.message, knownBotIDs: knownBotIDs)
                let notice: History.BotNotice?
                if let bot {
                    if !isOutgoing && record.message.from != "local" && record.message.from != bot {
                        notice = .received(botID: record.message.from)
                    } else if record.message.from == bot && record.message.kind == "dispatch" {
                        notice = .dispatched(botID: record.message.to)
                    } else {
                        notice = nil
                    }
                } else {
                    notice = nil
                }
                rows.append(History(id: record.message.mid, text: text ?? "",
                                    outgoing: isOutgoing, turnID: record.turn_id,
                                    failedBody: text == nil ? ref : nil, source: record,
                                    botNotice: notice))
                if let date = SessionDate.parse(record.created_at) {
                    let day = Calendar.current.startOfDay(for: date)
                    if day != previousDay { rows[rows.count - 1].dayStart = record.created_at }
                    previousDay = day
                }
            }
            if !Task.isCancelled && selectedSessionID == id && generation == historyGeneration {
                if failures == 0 { checkJournal(id, records: records) }
                else if journal[id] != nil, pendingSends[id] == nil { restartIssue[id] = Self.restartIssueText }
                for (turn, kind) in restored {
                    recordDelivery(turn)
                    applyTurnState(session: turn.session_id, turn: turn.id, state: turn.state, durationMS: turn.duration_ms)
                    let index = turnIndex(turn.id, sessionID: turn.session_id)
                    if kind == .background || turns[index].kind == .unknown {
                        turns[index].kind = kind
                    }
                    if kind == .background, ["running", "cancel_pending"].contains(turn.state) {
                        poll(turn.session_id, turn.id)
                    }
                }
                historyRead = .ready
                setNotice(nil, category: .history, for: draftKey(for: id))
                let pendingMIDs = Set(pendingSends.values.map { $0.input.mid })
                if failures == 0, selectedSession?.origin == "human", selectedBotID == bot {
                    let confirmed = Self.confirmedReplies(records, sessions: conversationSessions(id),
                                                          statuses: restored.map(\.0), turns: currentTurns,
                                                          excluded: duplicateMIDs.union(pendingMIDs))
                    for index in rows.indices where confirmed.contains(rows[index].id) {
                        rows[index].applyReceipt(confirmed)
                    }
                }
                history = rows.filter { !pendingMIDs.contains($0.id) }
                unreadPreview = nil
                if let owner = selectedSession, owner.bot_id == selectedBotID {
                    // Resumes can share the timeline. A preview belongs to the exact session only.
                    let threadIDs = Set(conversationSessions(id).map(\.id))
                    let validThreads = threadIDs.isEmpty ? Set([owner.id]) : threadIDs
                    for index in records.indices.reversed() {
                        guard let stamp = ReplyStamp(records[index], session: owner, validThreads: validThreads) else { continue }
                        let row = rows[index]
                        if row.failedBody != nil { unreadPreview = (row.id, stamp) }
                        recordPreview(stamp, text: row.failedBody == nil ? row.text : nil, richText: row.richText)
                        break
                    }
                }
                let read = Set(history.map(\.id))
                echoes.removeAll { read.contains($0.id) }
                unreadableMessages = failures
                loaded = true
            }
        } catch {
            if !Task.isCancelled && selectedSessionID == id && generation == historyGeneration {
                historyRead = .failed
                setNotice("对话历史读取失败", category: .history, for: draftKey(for: id))
                if journal[id] != nil, pendingSends[id] == nil { restartIssue[id] = Self.restartIssueText }
            }
        }
        if !Task.isCancelled, selectedSessionID == id, generation == historyGeneration {
            endReadingSlot()
            if let cursor = replayCursor { await restoreTools(id, cursor: cursor) }
        }
        // 消息没读全时先自己补读一次；补上了这一行就没有了，补不上才留给「重新读取」。
        if loaded, generation == historyGeneration, unreadableMessages > 0, !unreadableRereadUsed, !Task.isCancelled, selectedSessionID == id {
            unreadableRereadUsed = true
            historyRereads.track {
                guard self.historyGeneration == generation else { return }
                await self.loadHistory(id)
            }
        }
        return loaded
    }
    /// 「重新读取」: reads the messages that did not come out once more, as a fresh read.
    func rereadUnreadableMessages() async {
        guard let id = selectedSessionID, unreadableMessages > 0 else { return }
        _ = await loadHistory(id)
    }
    /// 「重新读取」: reads the snapshot again. Rows that come out now replace what was missing.
    func rereadSnapshot() async {
        guard unreadableSnapshotRows > 0, !snapshotRereading else { return }
        startSnapshotReread()
    }
    /// One read of the snapshot: the first read's own re-read, or 「重新读取」. It keeps an empty slot
    /// for 300ms before it counts as reading, the way a newly opened conversation does.
    private func startSnapshotReread() {
        snapshotRereadToken += 1
        let token = snapshotRereadToken
        snapshotReread = .slot
        snapshotRereadSlot?.cancel()
        snapshotRereadSlot = Task { [weak self] in
            try? await self?.slotDelay(Self.readSlotWindow)
            guard !Task.isCancelled, let self, self.snapshotRereadToken == token, self.snapshotReread == .slot else { return }
            self.snapshotReread = .reading
        }
        snapshotRereads.track { [self] in
            await performSnapshotReread()
            guard snapshotRereadToken == token else { return }
            snapshotRereadSlot?.cancel(); snapshotRereadSlot = nil
            snapshotReread = .none
        }
    }
    private func performSnapshotReread() async {
        do {
            let snapshot = try await client.streamSnapshot()
            try Task.checkCancellation()
            let cursor = AnpaiAPI.Cursor(epoch: snapshot.epoch, seq: snapshot.high_watermark)
            let applied = [replayCursor, sessionSnapshotCursor, decisionSnapshotCursor].compactMap { $0 }
            guard applied.allSatisfy({ Self.covers(cursor, $0) }) else { return }
            mergeConversationSnapshot(snapshot, cursor: cursor)
        } catch { /* 补不上：计数留着，壳层给「重新读取」。 */ }
    }
    func waitForHistoryRereads() async { await historyRereads.wait() }
    func waitForSnapshotRereads() async { await snapshotRereads.wait() }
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
        history[index].restoreBody(text)
        if let pending = unreadPreview, pending.mid == id {
            recordPreview(pending.stamp, text: text, richText: history[index].richText)
            unreadPreview = nil
        }
    }
    /// Set after the first non-empty list. Kept on the model so a rebuilt
    /// list, such as returning from 活与看板, does not restore the saved lead again.
    private(set) var rememberedLeadApplied = false

    func leadToRestore(routeLeadID: String, botIDs: [String]) -> String? {
        guard !botIDs.isEmpty else { return nil }
        defer { rememberedLeadApplied = true }
        guard !rememberedLeadApplied else { return nil }
        return ConversationList.rememberedLead(routeLeadID: routeLeadID, botIDs: botIDs, selectedBotID: selectedBotID)
    }
    func savedBot(_ bot: AnpaiAPI.Bot) {
        botChanged(bot)
        if selectedBotID != bot.id { selectBot(bot.id) }
    }
    private func expiry(_ view: AnpaiAPI.LeaseView) -> Date {
        guard let value = view.expires_at else { return .distantPast }
        let formatter = ISO8601DateFormatter()
        formatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return formatter.date(from: value) ?? ISO8601DateFormatter().date(from: value) ?? .distantPast
    }
    private func acceptLease(_ view: AnpaiAPI.LeaseView, for id: String) {
        leaseReadFailures[id] = 0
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
                leaseStatus = view.holder == "terminal" ? "终端在用这个会话，这里只读" : "另一个窗口在用这个会话，这里只读"
            } else { leaseStatus = nil }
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
            leaseReadFailures[id, default: 0] += 1
            if displaysLease(id) {
                isReadOnly = false
                leaseStatus = leaseReadFailures[id]! > 1 ? "这段对话暂时发不了消息" : nil
            }
            if leaseReadFailures[id] == 1 { Task { await checkLease(id) } }
        }
    }
    private func acquire(_ id: String) async throws -> AnpaiAPI.LeaseHandle {
        if let held = leases[leaseOwner(id)], !held.uncertain, held.expires > now() { return held.handle }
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
                leaseStatus = "这段对话暂时发不了消息"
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
                    isReadOnly = false; leaseStatus = nil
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
                    isReadOnly = false; leaseStatus = nil
                }
            }
        }
    }
    /// Send the draft: the echo appears at once and the box empties; the text stays in the echo.
    func send() async {
        if canType, draftPictures.isEmpty, let builtin = SlashCommandQuery.parseBuiltin(draft: draft) {
            _ = await executeBuiltinSlashCommand(builtin)
            return
        }
        guard canSend, let key = selectedDraftKey else { return }
        let captured = drafts[key] ?? DraftState()
        guard !captured.pictures.isEmpty || !captured.text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return }
        guard await prepareSessionForSend(), let session = selectedSession, let key = selectedDraftKey,
              captured.version == draftVersion else { return }
        if !captured.pictures.isEmpty {
            // A completed turn may have changed the connector's launch mode since the paste.
            let editor = editorID
            await refreshPictures()
            guard editor == editorID, selectedDraftKey == key, captured.version == draftVersion, canSend else { return }
        }
        let outgoingText = resolvedOutgoingText(captured.text, in: session)
        drafts[key] = DraftState(text: "", version: captured.version + 1)
        pictureIssue = nil
        slashMenuDismissed = false
        slashSelectedIndex = 0
        await submitNew(outgoingText, to: session, pictures: captured.pictures, clearedVersion: captured.version + 1)
    }
    private func prepareSessionForSend() async -> Bool {
        guard shouldReplaceEmptySession else { return true }
        guard let session = await startSession(forceNew: true) else { return false }
        return selectedSessionID == session.id && selectedSession?.state == "idle" && !shouldReplaceEmptySession
            && connection == .connected && !busy && canType && activeTurn == nil && !retrySendAvailable
    }
    /// Sends a message that was not delivered again, as a new request with a new identity.
    func retryEcho(_ mid: String) async {
        guard currentEchoes.contains(where: { $0.id == mid && $0.phase == .failed }), canRetryEcho,
              await prepareSessionForSend(), let session = selectedSession,
              let echo = currentEchoes.first(where: { $0.id == mid && $0.phase == .failed }) else { return }
        let pictures = originals[mid] ?? []
        if !pictures.isEmpty {
            guard await canRetryPictures(pictures, session: session.id), canRetryEcho,
                  currentEchoes.contains(where: { $0.id == mid && $0.phase == .failed }) else { return }
        }
        echoes.removeAll { $0.id == mid }
        originals[mid] = nil
        setNotice(nil, category: .send, for: DraftKey(botID: echo.botID, sessionID: echo.sessionID))
        _ = await submitNew(echo.text, to: session, pictures: pictures)
    }
    @discardableResult
    private func submitNew(_ text: String, to session: AnpaiAPI.Session, pictures: [ChatPicture], clearedVersion: Int? = nil) async -> Bool {
        let mid = UUID().uuidString
        if !pictures.isEmpty { originals[mid] = pictures }
        echoes.append(Echo(id: mid, botID: session.bot_id, sessionID: session.id, text: text, phase: .sending))
        return await submit(text, mid: mid, sessionID: session.id, botID: session.bot_id, clearedVersion: clearedVersion)
    }
    private static func pictureRejectionReason(_ rejection: APIImageRejection) -> String {
        let base = rejection.index.map { "第 \($0 + 1) 张图片未通过检查" } ?? "图片未通过检查"
        if let raw = rejection.reason?.trimmingCharacters(in: .whitespacesAndNewlines), !raw.isEmpty {
            return base + "：" + String(DisplayText.clean(raw).prefix(160))
        }
        return base + "，请重新添加"
    }
    /// Busy ends with the receipt; the history read that follows runs without it.
    private func submit(_ text: String, mid: String, sessionID: String, botID: String, clearedVersion: Int?) async -> Bool {
        let conversationKey = DraftKey(botID: botID, sessionID: sessionID)
        guard beginBusy(conversationKey) else { failEcho(mid); return false }
        do {
            _ = try await acquire(sessionID)
        } catch {
            if originals[mid] != nil {
                let reason = leaseStatus ?? (connection != .connected ? "连不上本机服务，请稍后再试" : "这段对话暂时发不了消息")
                await restoreRefusedPictures(mid, key: conversationKey, clearedVersion: clearedVersion, reason: reason)
            } else {
                failEcho(mid, detail: connection != .connected ? "连不上本机服务，请稍后再试" : "这段对话暂时发不了消息")
            }
            endBusy(conversationKey)
            return false
        }
        var delivered: String?
        var sent = false
        do {
            let pictures = originals[mid] ?? []
            let images = try await client.upload(pictures, session: sessionID)
            var ref: AnpaiAPI.Ref?
            if images.isEmpty || !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                ref = try await client.write(["v1", "content"], body: AnpaiAPI.ContentInput(text: text, media_type: "text/plain"), key: UUID().uuidString, as: AnpaiAPI.Ref.self)
            }
            let pending = PendingSend(sessionID: sessionID,
                                      input: .init(mid: mid, thread: sessionID, to: botID, kind: "question", body_ref: ref, images: images.isEmpty ? nil : images),
                                      key: UUID().uuidString, draftKey: conversationKey, clearedVersion: clearedVersion)
            if !images.isEmpty {
                journal[sessionID] = [mid] + images.map(\.sha256)
                restartIssue[sessionID] = nil
            }
            pendingSends[sessionID] = pending
            delivered = await performSend(pending)
            sent = delivered != nil || pendingSends[sessionID]?.input.mid == mid
        } catch let rejection as APIImageRejection {
            if originals[mid] != nil {
                let reason = Self.pictureRejectionReason(rejection)
                await restoreRefusedPictures(mid, key: conversationKey, clearedVersion: clearedVersion, reason: reason)
            } else { failEcho(mid) }
        } catch {
            // No message request exists yet, so even a lost chunk response is safe to start over.
            if originals[mid] != nil {
                let reason: String
                if let api = error as? APIClientError, api.remoteCode == "IMAGE_REJECTED" {
                    reason = "第 1 张图片未通过检查，请重新添加"
                } else if let api = error as? APIClientError, api.remoteStatus == 429 {
                    reason = "待发图片太多，稍后再试"
                } else {
                    reason = "图片没传完，请重新发送"
                }
                await restoreRefusedPictures(mid, key: conversationKey, clearedVersion: clearedVersion, reason: reason)
            } else { failEcho(mid, detail: Self.sendFailureDetail(error)) }
        }
        endBusy(conversationKey)
        if let turn = delivered { await loadHistory(sessionID); poll(sessionID, turn) }
        return sent
    }
    func copyUnconfirmed(_ mid: String, write: (String) -> Void) {
        guard let echo = currentEchoes.first(where: { $0.id == mid && $0.phase == .sendUnconfirmed }) else { return }
        write(echo.text)
    }

    func verifyDelivery(_ mid: String) async {
        guard !busy, let id = selectedSessionID, let pending = pendingSends[id],
              pending.input.mid == mid, currentEchoes.contains(where: { $0.id == mid && $0.phase == .sendUnconfirmed }),
              beginBusy(pending.draftKey) else { return }
        let delivered = await reconcileUnknownSend(pending)
        endBusy(pending.draftKey)
        if let turn = delivered { await loadHistory(id); poll(id, turn) }
    }

    func retrySend(_ mid: String? = nil) async {
        let retryLatestFailedEcho = mid == nil && shouldReplaceEmptySession
        if let failed = currentEchoes.last(where: { $0.phase == .failed && (mid == $0.id || retryLatestFailedEcho) }) {
            await retryEcho(failed.id)
            return
        }
        guard !busy, let id = selectedSessionID, let pending = pendingSends[id],
              mid == nil || pending.input.mid == mid, beginBusy(pending.draftKey) else { return }
        if pending.input.images != nil {
            guard let pictures = originals[pending.input.mid], await canRetryPictures(pictures, session: id),
                  pendingSends[id]?.key == pending.key else { endBusy(pending.draftKey); return }
        }
        setEchoPhase(pending.input.mid, .sending)
        let delivered = await performSend(pending, retry: true)
        endBusy(pending.draftKey)
        if let turn = delivered { await loadHistory(pending.sessionID); poll(pending.sessionID, turn) }
    }
    /// The turn the message started once the service confirms it; nil otherwise.
    private func performSend(_ pending: PendingSend, retry: Bool = false) async -> String? {
        guard pendingSends[pending.sessionID]?.key == pending.key else { return nil }
        let handle: AnpaiAPI.LeaseHandle
        do { handle = try await acquire(pending.sessionID) }
        catch {
            // An earlier attempt may have arrived: only the same request may follow it.
            if retry { markSendUnconfirmed(pending); return nil }
            pendingSends.removeValue(forKey: pending.sessionID)
            failEcho(pending.input.mid, detail: connection != .connected ? "连不上本机服务，请稍后再试" : "这段对话暂时发不了消息")
            return nil
        }
        do {
            var input = pending.input
            if retry, let expected = input.images {
                guard let bytes = originals[input.mid],
                      let fresh = try? await client.upload(bytes, session: pending.sessionID),
                      fresh.map(\.sha256) == expected.map(\.sha256) else {
                    markSendUnconfirmed(pending)
                    return nil
                }
                input.images = fresh
            }
            let receipt = try await client.write(["v1", "sessions", pending.sessionID, "messages"], body: input, key: pending.key, lease: handle,
                                                 reportImageRejection: pending.input.images != nil, as: AnpaiAPI.SessionSendReceipt.self)
            if completeSend(pending, message: receipt.message, turn: receipt.turn) { return receipt.turn.id }
            // A receipt for another message confirms nothing: check once, the same request stays.
            return pendingSends[pending.sessionID]?.key == pending.key ? await reconcileUnknownSend(pending) : nil
        } catch let rejection as APIImageRejection {
            if retry {
                // Refusal of a replay cannot disprove an earlier successful write.
                return await reconcileUnknownSend(pending)
            }
            if pending.input.images != nil {
                let reason = Self.pictureRejectionReason(rejection)
                await restoreRefusedPictures(pending.input.mid, key: pending.draftKey,
                                             clearedVersion: pending.clearedVersion, reason: reason)
                return nil
            }
            pendingSends.removeValue(forKey: pending.sessionID)
            await checkLease(pending.sessionID)
            failEcho(pending.input.mid)
            return nil
        } catch let error as APIClientError {
            if rejected(error) {
                if pending.input.images != nil, let code = error.remoteCode {
                    if retry {
                        // Refusal of a replay cannot disprove an earlier successful write.
                        return await reconcileUnknownSend(pending)
                    }
                    if code == "IMAGE_CAPABILITY_CHANGED" || code == "IMAGE_REJECTED" {
                        let reason = code == "IMAGE_CAPABILITY_CHANGED" ? "这个会话的看图能力变了，请重新确认" : "第 1 张图片未通过检查，请重新添加"
                        await restoreRefusedPictures(pending.input.mid, key: pending.draftKey,
                                                     clearedVersion: pending.clearedVersion, reason: reason)
                        return nil
                    }
                }
                pendingSends.removeValue(forKey: pending.sessionID)
                await checkLease(pending.sessionID)
                failEcho(pending.input.mid, detail: Self.sendFailureDetail(error))
                return nil
            }
            return await reconcileUnknownSend(pending)
        } catch { return await reconcileUnknownSend(pending) }
    }
    private func restoreRefusedPictures(_ mid: String, key: DraftKey, clearedVersion: Int?, reason: String) async {
        guard let index = echoes.firstIndex(where: { $0.id == mid }) else { return }
        let session = echoes[index].sessionID
        if pendingSends[session]?.input.mid == mid { pendingSends[session] = nil }
        if journal[session]?.first == mid { journal[session] = nil }
        guard let version = clearedVersion, drafts[key]?.version == version,
              selectedDraftKey != key || (imports[key] ?? 0) == 0, let pictures = originals.removeValue(forKey: mid) else {
            echoes[index].failure = reason
            failEcho(mid)
            return
        }
        let echo = echoes.remove(at: index)
        drafts[key] = DraftState(text: echo.text, pictures: pictures, version: version + 1)
        if selectedDraftKey == key {
            pictureIssue = reason
            await refreshPictures()
            if selectedDraftKey == key, pictureIssue == reason, pictureBlock != nil { pictureIssue = nil }
        }
    }

    private func matches(_ message: AnpaiAPI.Message, _ input: AnpaiAPI.MessageInput) -> Bool {
        guard message.mid == input.mid, message.thread == input.thread,
              message.images?.map(\.sha256) == input.images?.map(\.sha256) else { return false }
        if input.images != nil {
            guard message.to == input.to, message.kind == input.kind, message.from == "local",
                  message.trust == "owner", message.hop == 0 else { return false }
        }
        if let ref = input.body_ref { return message.body_ref == ref }
        return input.images != nil && message.body_ref.sha256 == ChatPicture.digest(Data())
    }

    @discardableResult
    private func completeSend(_ pending: PendingSend, message: AnpaiAPI.Message, turn: AnpaiAPI.SessionTurn) -> Bool {
        guard pendingSends[pending.sessionID]?.key == pending.key, matches(message, pending.input),
              turn.session_id == pending.sessionID else { return false }
        pendingSends.removeValue(forKey: pending.sessionID)
        setNotice(nil, category: .send, for: pending.draftKey)
        if pending.input.images != nil {
            journal[pending.sessionID] = nil
            if let index = echoes.firstIndex(where: { $0.id == message.mid }) {
                echoes[index].imageRefs = message.images
            }
            sentTurns[TurnKey(sessionID: turn.session_id, turnID: turn.id)] = message.mid
            recordDelivery(turn)
        }
        setEchoPhase(message.mid, .sent)
        let i = turnIndex(turn.id, sessionID: pending.sessionID)
        turns[i].state = turn.state; turns[i].inputMID = message.mid; turns[i].kind = .conversation
        return true
    }
    private func reconcileUnknownSend(_ pending: PendingSend) async -> String? {
        do {
            var after = 0
            while true {
                let page = try await client.get(["v1", "sessions", pending.sessionID, "messages"],
                                                query: ["after": String(after), "limit": "100"],
                                                as: AvailablePage<AnpaiAPI.SessionMessage>.self)
                if let record = page.values.first(where: {
                    $0.session_id == pending.sessionID && matches($0.message, pending.input)
                }), let turnID = record.turn_id {
                    let turn = try await client.get(["v1", "sessions", pending.sessionID, "turns", turnID], as: AnpaiAPI.SessionTurn.self)
                    guard turn.id == turnID, turn.session_id == pending.sessionID else { throw APIClientError.invalidResponse }
                    return completeSend(pending, message: record.message, turn: turn) ? turnID : nil
                }
                guard let next = page.next_after, next > after else { break }
                after = next
            }
        } catch { /* The original request stays available for an explicit same-key retry. */ }
        markSendUnconfirmed(pending)
        return nil
    }
    private func markSendUnconfirmed(_ pending: PendingSend) {
        setEchoPhase(pending.input.mid, .sendUnconfirmed)
        setNotice("送达未确认", category: .send, for: pending.draftKey)
    }
    func interrupt() async {
        guard let id = selectedSessionID, let key = selectedDraftKey, let turn = activeTurn,
              turn.state == "running", !busy, beginBusy(key) else { return }
        let turnKey = TurnKey(sessionID: id, turnID: turn.id)
        guard pendingInterrupts[turnKey] == nil else { endBusy(key); return }
        defer { endBusy(key) }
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
            } else {
                setNotice("停止没成功：" + (leaseStatus ?? "连不上本机服务"), category: .interrupt, for: key)
            }
        }
    }
    func retryInterrupt() async {
        guard !busy, let turn = activeTurn,
              let pending = pendingInterrupts[.init(sessionID: turn.sessionID, turnID: turn.id)],
              let key = draftKey(for: pending.sessionID), beginBusy(key) else { return }
        defer { endBusy(key) }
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
            setNotice(proofFailure(error, action: "打断"), category: .interrupt, for: draftKey(for: turn.sessionID))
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
                setInterruptMessage(pending, "停止没成功：确认不了这一轮归谁管")
            } else {
                setInterruptMessage(pending, "停止没成功：服务拒绝了这次请求")
            }
        } catch {
            setInterruptMessage(pending, "还没确认已停止")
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
                setInterruptMessage(pending, "还没确认已停止")
                poll(pending.sessionID, pending.turnID)
            } else {
                forgetInterrupt(pending); restoreRunning(pending)
                setInterruptMessage(pending, "停止没成功：" + ((displaysLease(pending.sessionID) ? leaseStatus : nil) ?? "这段对话暂时发不了消息"))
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
                        setInterruptMessage(pending, "还没确认已停止")
                        poll(pending.sessionID, pending.turnID)
                    } else {
                        forgetInterrupt(pending); restoreRunning(pending)
                        setInterruptMessage(pending, "停止没成功：查不到这一轮的状态")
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
                setInterruptMessage(pending, "还没确认已停止")
            } else if case .remote(status: 409, code: "CONFLICT") = error {
                if let retry = interruptFailed(pending, reason: "CONFLICT") { await recheckAndRetryInterrupt(retry) }
            } else if rejected(error) { _ = interruptFailed(pending, reason: nil) }
            else { acceptedInterrupts[pending.turnKey] = pending; setInterruptMessage(pending, "还没确认已停止") }
            poll(pending.sessionID, pending.turnID)
        } catch {
            interruptInFlight.remove(pending.key)
            if let failure = takeDeferredFailure(pending) {
                if let retry = interruptFailed(pending, reason: failure.reason) { await recheckAndRetryInterrupt(retry) }
            } else { acceptedInterrupts[pending.turnKey] = pending; setInterruptMessage(pending, "还没确认已停止") }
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
        setNotice(value, category: .interrupt, for: draftKey(for: pending.sessionID))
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
        setInterruptMessage(pending, "停止没成功：" + (status ?? (reason == "CONFLICT" ? "这一轮的状态变了" : "CLI 没收到")))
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
            setInterruptMessage(pending, "还没确认已停止")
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
            applyTurnState(session: pending.sessionID, turn: pending.turnID, state: turn.state, durationMS: turn.duration_ms)
            guard turn.state == "running" else {
                forgetInterrupt(pending); setInterruptMessage(pending, nil); return
            }
            // Status is authenticated with the current session's fence; acquire never bypasses it.
            await checkLease(pending.sessionID)
            guard pendingInterrupts[pending.turnKey]?.key == pending.key else { return }
            await performInterrupt(pending)
        } catch {
            if pendingInterrupts[pending.turnKey]?.key == pending.key {
                forgetInterrupt(pending); setInterruptMessage(pending, "停止没成功：查不到这一轮的状态")
            }
        }
    }
    private struct EmptyBody: Encodable, Sendable {}
    func applyTurnState(session: String, turn: String, state: String, durationMS: Int? = nil) {
        // A settled turn leaves no 「正在重新查这一轮的状态…」 behind, whichever way it settled.
        if Self.settledStates.contains(state) { clearTurnStatus(session) }
        let i = turnIndex(turn, sessionID: session)
        if let durationMS { turns[i].durationMS = durationMS }
        let previous = turns[i].state
        if Self.settledStates.contains(previous) { return }
        if previous == "cancel_pending" && state == "running" { return }
        turns[i].state = state
    }
    /// Turn states that end a turn for good; the poll loop stops at them.
    static let settledStates: Set<String> = ["succeeded", "interrupted", "failed", "unknown"]
    /// The notice the poll loop raises when one status read failed. It belongs to that loop alone
    /// and goes as soon as a read succeeds, the turn settles or the session comes to rest.
    static let turnStatusNotice = "正在重新查这一轮的状态…"
    private func clearTurnStatus(_ session: String) {
        setNotice(nil, category: .turnStatus, for: draftKey(for: session))
    }
    func waitForPolls() async { await polls.wait() }
    func waitForInterruptRetries() async { await interruptRetries.wait() }
    private func poll(_ session: String, _ turn: String) {
        let key = session + ":" + turn
        guard polling.insert(key).inserted else { return }
        polls.track { [self] in
            // A cancelled loop must not leave its notice spinning either.
            defer { polling.remove(key); clearTurnStatus(session) }
            while !Task.isCancelled {
                do {
                    let value = try await client.get(["v1", "sessions", session, "turns", turn], as: AnpaiAPI.SessionTurn.self)
                    guard value.id == turn, value.session_id == session else { throw APIClientError.invalidResponse }
                    // The read came back: the 「正在重新查…」 line has said what it had to, whatever the state is.
                    clearTurnStatus(session)
                    recordDelivery(value)
                    applyTurnState(session: session, turn: turn, state: value.state, durationMS: value.duration_ms)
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
                        clearTurnStatus(session)
                        await loadHistory(session); return
                    }
                } catch {
                    let turnKey = TurnKey(sessionID: session, turnID: turn)
                    if turnSettled(session, turn) {
                        // The stream settled this turn, or its session came to rest, while this read was
                        // away: nothing is left to look up, so the line stays down. The loop ends here
                        // unless a stop is still waiting on this turn, which the reads go on confirming.
                        clearTurnStatus(session)
                        if pendingInterrupts[turnKey] == nil, acceptedInterrupts[turnKey] == nil { return }
                    } else {
                        setNotice(Self.turnStatusNotice, category: .turnStatus, for: draftKey(for: session))
                    }
                }
                try? await Task.sleep(for: .seconds(2))
            }
        }
    }
    /// Whether nothing is left to look up for this turn: it settled, or its session is at rest.
    private func turnSettled(_ session: String, _ turn: String) -> Bool {
        if let state = turns.first(where: { $0.id == turn && $0.sessionID == session })?.state,
           Self.settledStates.contains(state) { return true }
        return ["idle", "ended", "unknown"].contains(sessions.first { $0.id == session }?.state ?? "")
    }

    // MARK: - Staff's live state

    /// Runs read per task, oldest first. Only tasks a supervisor still has `running` are read, once
    /// per revision and once per `task.updated`: a roster of many staff costs no request per bot.
    private(set) var taskRuns: [String: [AnpaiAPI.Run]] = [:]
    private var runsReadRevision: [String: Int] = [:]
    private var runsReading: Set<String> = []
    /// Tasks asked for again while a read of them was in flight: read once more when that read ends.
    private var runsReread: Set<String> = []
    private let workerRunReads = InFlightLoads()
    /// A run the stream reported as ended, and when. The live bar's 「刚完成」 lasts half an hour, and
    /// a read that began before the finish never turns that run back to `running`.
    private(set) var finishedRuns: [String: FinishedRun] = [:]
    struct FinishedRun: Equatable { let run: AnpaiAPI.Run; let at: Date }
    static let recentlyFinished: TimeInterval = 30 * 60

    private func isSupervisor(_ botID: String) -> Bool {
        bots.first { $0.id == botID }.map { BotAvatarStyle.supervisorTypes.contains($0.type) } ?? false
    }
    private func taskIsRunning(_ id: String) -> Bool {
        work.tasks.first { $0.id == id }?.state == "running"
    }

    /// What a staff member is doing now. A run still going wins; the person's latest session being
    /// busy or starting without a known run counts as work too. Then a run the service could not
    /// confirm or that failed while the supervisor still has the task `running`, the latest such; a
    /// latest session whose state is `unknown` likewise. Only the latest session speaks: an older one
    /// the service never confirmed does not hold the person once a newer one is at rest.
    /// A supervisor is never a worker here.
    func workerActivity(for botID: String) -> WorkerActivity {
        guard !isSupervisor(botID) else { return .idle }
        let runs = taskRuns.values.joined().filter { $0.executor == botID }
        func activity(_ run: AnpaiAPI.Run, phase: WorkerActivity.Phase, attention: WorkerActivity.Attention?) -> WorkerActivity {
            WorkerActivity(phase: phase, attention: attention, taskID: run.task_id,
                           taskTitle: work.tasks.first { $0.id == run.task_id }?.title,
                           runID: run.id, sessionID: run.session_id, runStatus: run.status)
        }
        if let live = runs.first(where: { ["queued", "running"].contains($0.status) }) {
            return activity(live, phase: .running, attention: nil)
        }
        let latest = sessions.filter { $0.bot_id == botID }.min(by: Self.moreRecent)
        if let latest, ["busy", "starting"].contains(latest.state) {
            return WorkerActivity(phase: .running, attention: nil, taskID: nil, taskTitle: nil,
                                  runID: nil, sessionID: nil, runStatus: nil)
        }
        let settled = runs.filter { ["unknown", "failed"].contains($0.status) && taskIsRunning($0.task_id) }
        if let latestRun = settled.max(by: { (finishedRuns[$0.id]?.at ?? .distantPast) < (finishedRuns[$1.id]?.at ?? .distantPast) }) {
            return activity(latestRun, phase: .needsAttention, attention: latestRun.status == "failed" ? .failed : .unknown)
        }
        if latest?.state == "unknown" {
            return WorkerActivity(phase: .needsAttention, attention: .unknown, taskID: nil, taskTitle: nil,
                                  runID: nil, sessionID: nil, runStatus: nil)
        }
        return .idle
    }

    /// The open supervisor's runs for the live bar: the latest run of each task it still has `running`.
    /// A run still going, one the service could not confirm or that failed, and one that ended in
    /// this window. Running first, then what waits, newest end first; then what just finished.
    func supervisorRuns() -> [SupervisorRun] {
        guard let lead = selectedBot, isSupervisor(lead.id) else { return [] }
        let now = now()
        var result: [SupervisorRun] = []
        for task in work.tasks where task.owner_bot == lead.id && task.state == "running" {
            guard let run = taskRuns[task.id]?.last else { continue }
            let kind: SupervisorRun.Kind
            switch run.status {
            case "queued", "running": kind = .running
            case "unknown": kind = .unknown
            case "failed": kind = .failed
            case "done":
                guard let ended = finishedRuns[run.id]?.at, now.timeIntervalSince(ended) < Self.recentlyFinished else { continue }
                kind = .done
            default: continue
            }
            result.append(SupervisorRun(task: task, run: run, kind: kind, finishedAt: kind == .running ? nil : finishedRuns[run.id]?.at))
        }
        return result.sorted {
            $0.rank != $1.rank ? $0.rank < $1.rank
                : ($0.finishedAt ?? .distantPast) != ($1.finishedAt ?? .distantPast)
                    ? ($0.finishedAt ?? .distantPast) > ($1.finishedAt ?? .distantPast) : $0.id < $1.id
        }
    }

    /// Reads the runs of each task a supervisor still has `running` that were not read at this
    /// revision. One read per such task; none while the service is away.
    func refreshWorkerRuns() {
        guard connection != .unavailable else { return }
        let due = work.tasks.filter { task in
            task.state == "running" && isSupervisor(task.owner_bot)
                && runsReadRevision[task.id] != task.revision && !runsReading.contains(task.id)
        }
        for task in due {
            runsReading.insert(task.id)
            workerRunReads.track { await self.readRuns(of: task) }
        }
    }
    private func readRuns(of task: AnpaiAPI.Task) async {
        var stored = false
        defer {
            runsReading.remove(task.id)
            if stored {
                // An update that came while reading (a new run under the same revision), or a revision
                // that moved, is read once more now that this read no longer holds the task. A failed
                // read waits for its own update instead of retrying in a loop.
                if runsReread.remove(task.id) != nil { runsReadRevision[task.id] = nil }
                if runsReadRevision[task.id] != work.tasks.first(where: { $0.id == task.id })?.revision { refreshWorkerRuns() }
            }
        }
        do {
            var after = 0, runs: [AnpaiAPI.Run] = []
            while true {
                let page = try await client.get(["v1", "tasks", task.id, "runs"], query: ["after": String(after), "limit": "100"],
                                                as: AnpaiAPI.Page<AnpaiAPI.Run>.self)
                runs += page.items.filter { $0.task_id == task.id }
                guard let next = page.next_after else { break }
                guard next > after else { throw APIClientError.invalidResponse }
                after = next
            }
            guard !Task.isCancelled else { return }
            // A finish the stream already carried is newer than a read that began before it.
            taskRuns[task.id] = runs.map { finishedRuns[$0.id]?.run ?? $0 }
            runsReadRevision[task.id] = task.revision
            stored = true
        } catch { /* The next task update, snapshot or reconnect reads again. */ }
    }
    /// A task under a supervisor changed. A `running` task may have got a new run under the same
    /// revision, so its runs are read again (once more after a read still in flight); a task that
    /// left `running` keeps no runs.
    private func taskChanged(_ task: AnpaiAPI.Task) {
        guard isSupervisor(task.owner_bot) else { return }
        if task.state == "running" {
            runsReadRevision[task.id] = nil
            if runsReading.contains(task.id) { runsReread.insert(task.id) }
        } else { taskRuns[task.id] = nil; runsReadRevision[task.id] = nil }
        refreshWorkerRuns()
    }
    /// The stream's own record of a run that ended: kept where the runs are known, and timed so the
    /// bar can say it just finished. A task whose runs were never read is read on the next refresh.
    private func recordFinishedRun(_ run: AnpaiAPI.Run) {
        let moment = now()
        finishedRuns = finishedRuns.filter { moment.timeIntervalSince($0.value.at) < Self.recentlyFinished }
        finishedRuns[run.id] = FinishedRun(run: run, at: moment)
        if var runs = taskRuns[run.task_id] {
            if let i = runs.firstIndex(where: { $0.id == run.id }) { runs[i] = run } else { runs.append(run) }
            taskRuns[run.task_id] = runs
        } else { runsReadRevision[run.task_id] = nil }
        refreshWorkerRuns()
    }
    /// The supervisor to return to when inspecting a staff member's live session (since staff no
    /// longer appear in the conversation sidebar).
    var returnSupervisor: AnpaiAPI.Bot? {
        guard let selected = selectedBot, !BotAvatarStyle.supervisorTypes.contains(selected.type) else { return nil }
        if let id = workerReturnLeadID,
           let lead = bots.first(where: { $0.id == id && BotAvatarStyle.supervisorTypes.contains($0.type) }) {
            return lead
        }
        if let taskID = workerActivity(for: selected.id).taskID,
           let ownerID = work.tasks.first(where: { $0.id == taskID })?.owner_bot,
           let lead = bots.first(where: { $0.id == ownerID && BotAvatarStyle.supervisorTypes.contains($0.type) }) {
            return lead
        }
        return activeSupervisors.first ?? bots.first(where: { BotAvatarStyle.supervisorTypes.contains($0.type) })
    }

    func returnToSupervisor() {
        guard let lead = returnSupervisor else { return }
        workerReturnLeadID = nil
        selectBot(lead.id)
    }

    /// Opens a staff member's conversation from the supervisor's live bar: the person, then the
    /// run's own session, so its live output is what comes into view.
    func openWorker(botID: String, sessionID: String?) {
        closeExpandedDecision()
        if let current = selectedBotID, isSupervisor(current) {
            workerReturnLeadID = current
        }
        selectBot(botID)
        if let sessionID, sessions.contains(where: { $0.id == sessionID && $0.bot_id == botID }) {
            selectSession(sessionID)
        }
    }
    func waitForWorkerRuns() async { await workerRunReads.wait() }
    func resume() async {
        if isUnresumableEmptyInterruptedSession {
            await startSession(forceNew: true)
            return
        }
        guard let session = selectedSession, let conversationKey = selectedDraftKey,
              session.state == "unknown", !busy, pendingResumes[session.id] == nil, beginBusy(conversationKey) else { return }
        defer { endBusy(conversationKey) }
        do {
            let handle = try await acquire(session.id)
            let token = try await proof.resume(sessionID: session.id, lease: handle)
            let body = AnpaiAPI.ResumeInput(lease_id: handle.lease_id, generation: handle.generation, confirm: true, proof: token)
            let pending = PendingResume(sessionID: session.id, body: body, key: UUID().uuidString,
                                        conversationKey: conversationKey, knownSessionIDs: Set(sessions.map(\.id)))
            pendingResumes[session.id] = pending
            await performResume(pending)
        } catch { setNotice(proofFailure(error, action: "续接"), category: .resume, for: conversationKey) }
    }
    func retryResume() async {
        guard !busy, let id = selectedSessionID, let pending = pendingResumes[id], beginBusy(pending.conversationKey) else { return }
        defer { endBusy(pending.conversationKey) }
        await performResume(pending)
    }
    private func performResume(_ pending: PendingResume) async {
        guard pendingResumes[pending.sessionID]?.key == pending.key else { return }
        do {
            let resumed = try await client.write(["v1", "sessions", pending.sessionID, "resume"], body: pending.body, key: pending.key, as: AnpaiAPI.Session.self)
            completeResume(pending, session: resumed)
            if selectedSessionID == resumed.id { await loadHistory(resumed.id); await checkLease(resumed.id); await refreshInboxRecovery() }
        } catch let error as APIClientError {
            if rejected(error) {
                pendingResumes.removeValue(forKey: pending.sessionID)
                setNotice("没能接着聊：服务拒绝了这次请求", category: .resume, for: pending.conversationKey)
            } else { await reconcileUnknownResume(pending) }
        } catch { await reconcileUnknownResume(pending) }
    }
    private func completeResume(_ pending: PendingResume, session resumed: AnpaiAPI.Session) {
        guard pendingResumes[pending.sessionID]?.key == pending.key else { return }
        pendingResumes.removeValue(forKey: pending.sessionID); upsert(resumed)
        transferLease(from: pending.sessionID, to: resumed.id)
        if selectedSessionID == pending.sessionID {
            selectSession(resumed.id, load: false)
            rememberSession(resumed.id, for: resumed.bot_id)
        }
        setNotice(nil, category: .resume, for: pending.conversationKey)
    }
    private func reconcileUnknownResume(_ pending: PendingResume) async {
        guard let original = sessions.first(where: { $0.id == pending.sessionID }),
              let nativeID = original.cli_session_id else {
            setNotice("还没确认接上", category: .resume, for: pending.conversationKey); return
        }
        let matches = (try? await readAllPages(["v1", "sessions"], as: AnpaiAPI.Session.self))?.filter {
            !pending.knownSessionIDs.contains($0.id) && $0.bot_id == original.bot_id
                && $0.cli == original.cli && $0.cli_session_id == nativeID
        } ?? []
        if matches.count == 1, let resumed = matches.first {
            // The list confirms identity; an already received stream update may be newer.
            let current = sessions.first(where: { $0.id == resumed.id }) ?? resumed
            completeResume(pending, session: current)
            if selectedSessionID == resumed.id { await loadHistory(resumed.id); await checkLease(resumed.id); await refreshInboxRecovery() }
            return
        }
        setNotice("还没确认接上", category: .resume, for: pending.conversationKey)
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
            if inboxReadFailed { setInboxFeedback(nil) }
            inboxReadFailed = false
            if let pending = pendingInboxResumes[bot], let record = page.recovery {
                if record.id == pending.recoveryID && record.state == "confirmed" {
                    pendingInboxResumes.removeValue(forKey: bot)
                    setInboxFeedback("已接着送。能送的消息会按顺序送给\(inboxDisplayName(bot))", category: .recovered)
                } else if record.id != pending.recoveryID {
                    pendingInboxResumes.removeValue(forKey: bot)
                }
            }
            inboxRecovery = page.recovery?.state == "pending" ? page.recovery : nil
        } catch {
            guard generation == inboxGeneration, selectedBotID == bot else { return }
            inboxRecovery = nil; inboxReadFailed = true; setInboxFeedback("没读出来有没有消息要送给\(inboxDisplayName(bot))", category: .readFailed)
        }
    }
    func resumeInbox() async {
        guard !busy, canResumeInbox, let bot = selectedBotID else { return }
        inboxInFlight.insert(bot); inboxGeneration += 1; inboxChecking = false
        inboxReadFailed = false; setInboxFeedback("正在继续送…", category: .checking)
        defer { inboxInFlight.remove(bot) }
        if pendingInboxResumes[bot] == nil {
            guard let record = inboxRecovery, record.recipient_bot_id == bot, record.state == "pending" else { return }
            do {
                let token = try await proof.resumeInbox(botID: bot, recoveryID: record.id,
                                                        serviceGeneration: record.service_generation)
                let body = InboxResumeInput(recovery_id: record.id, confirm: true, proof: token)
                pendingInboxResumes[bot] = PendingInboxResume(recoveryID: record.id, serviceGeneration: record.service_generation,
                                                               body: body, key: UUID().uuidString)
            } catch {
                if selectedBotID == bot { setInboxFeedback(proofFailure(error, action: "继续送"), category: .resumeRejected) }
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
            completeInboxResume(pending, bot: bot)
        } catch let error as APIClientError where rejected(error) {
            pendingInboxResumes.removeValue(forKey: bot)
            if selectedBotID == bot {
                inboxRecovery = nil; inboxReadFailed = true; setInboxFeedback("继续送没成功：服务拒绝了这次请求", category: .resumeRejected)
            }
        } catch {
            await reconcileUnknownInbox(pending, bot: bot)
        }
    }
    private func completeInboxResume(_ pending: PendingInboxResume, bot: String) {
        guard pendingInboxResumes[bot]?.key == pending.key else { return }
        pendingInboxResumes.removeValue(forKey: bot)
        if selectedBotID == bot {
            inboxRecovery = nil; inboxReadFailed = false
            setInboxFeedback("已接着送。能送的消息会按顺序送给\(inboxDisplayName(bot))", category: .recovered)
        }
    }
    private func reconcileUnknownInbox(_ pending: PendingInboxResume, bot: String) async {
        do {
            let page = try await client.get(["v1", "inbox", bot, "items"], query: ["limit": "1"], as: InboxPage.self)
            if let record = page.recovery {
                guard record.id == pending.recoveryID, record.recipient_bot_id == bot,
                      record.service_generation == pending.serviceGeneration,
                      ["pending", "confirmed"].contains(record.state) else { throw APIClientError.invalidResponse }
                if record.state == "confirmed" {
                    completeInboxResume(pending, bot: bot)
                    return
                }
            }
        } catch { /* Keep the original request for an explicit same-key retry. */ }
        if pendingInboxResumes[bot]?.key == pending.key, selectedBotID == bot {
            setInboxFeedback("没确认继续送", category: .resumeUnknown)
        }
    }
    func answer(_ decision: AnpaiAPI.Decision, option: String) async {
        // The caller's copy may predate an expiry the stream already applied.
        guard let live = decisions.first(where: { $0.id == decision.id }), live.state == "open",
              live.options.contains(option), !answerBusy.contains(decision.id), pendingAnswers[decision.id] == nil else { return }
        answerBusy.insert(decision.id)
        decisionChoices[decision.id] = option
        answerIntents.removeValue(forKey: decision.id)
        setAnswerNotice(nil, for: decision.id)
        defer { answerBusy.remove(decision.id) }
        do {
            let token = try await proof.answer(decisionID: decision.id, answer: option)
            guard decisions.contains(where: { $0.id == decision.id && $0.state == "open" && $0.options.contains(option) })
            else { return }
            let pending = PendingAnswer(decisionID: decision.id, body: .init(answer: option, proof: token))
            pendingAnswers[decision.id] = pending
            await performAnswer(pending)
        } catch {
            guard decisions.contains(where: { $0.id == decision.id && $0.state == "open" }) else { return }
            if canRetryProof(error) { answerIntents[decision.id] = option }
            setAnswerNotice(proofFailure(error, action: "答复"), for: decision.id)
        }
    }
    private func canRetryProof(_ error: Error) -> Bool {
        guard let error = error as? HumanProofError else { return false }
        return [.unavailable, .expired, .invalidResponse].contains(error)
    }
    func answerRequiresConfirmation(for decisionID: String) -> Bool {
        pendingAnswers[decisionID] == nil && answerIntents[decisionID] != nil
    }
    func retryAnswer(_ decisionID: String? = nil) async {
        let id = decisionID ?? lastAnswerNoticeID ?? pendingAnswers.keys.first ?? answerIntents.keys.first
        guard let id, !answerBusy.contains(id) else { return }
        if answerRequiresConfirmation(for: id) { return }
        guard let pending = pendingAnswers[id] else { return }
        answerBusy.insert(id); defer { answerBusy.remove(id) }
        guard !(await readSettledAnswer(pending)),
              decisions.contains(where: { $0.id == id && $0.state == "open" }) else { return }
        await performAnswer(pending)
    }
    private func performAnswer(_ pending: PendingAnswer) async {
        guard pendingAnswers[pending.decisionID]?.body == pending.body else { return }
        do {
            let receipt = try await client.answer(decisionID: pending.decisionID, body: pending.body, key: pending.decisionID)
            if receipt.id == pending.decisionID, receipt.answer == pending.body.answer, receipt.state != "open" {
                completeAnswer(pending, receipt: receipt)
            } else {
                await reconcileUnknownAnswer(pending)
            }
        } catch let refusal as APIRefusal {
            guard rejected(refusal.status) else { await reconcileUnknownAnswer(pending); return }
            await refuseAnswer(pending, code: refusal.code, reason: refusal.message)
        } catch let error as APIClientError {
            if case .remote(let status, let code) = error, rejected(status) {
                await refuseAnswer(pending, code: code, reason: nil)
            } else { await reconcileUnknownAnswer(pending) }
        } catch { await reconcileUnknownAnswer(pending) }
    }
    private func refuseAnswer(_ pending: PendingAnswer, code: String, reason: String?) async {
        let id = pending.decisionID
        if code == "CONFLICT" || code == "IDEMPOTENCY_CONFLICT", await readSettledAnswer(pending) { return }
        guard pendingAnswers[id]?.body == pending.body else { return }
        pendingAnswers.removeValue(forKey: id)
        if code == "HUMAN_PROOF_REQUIRED" { answerIntents[id] = pending.body.answer }
        setAnswerNotice(Self.refusalMessage(code: code, reason: reason), for: id)
    }

    private func completeAnswer(_ pending: PendingAnswer, receipt: AnpaiAPI.Decision) {
        // The stream can settle this card while the POST is in flight. The write receipt may
        // add a missing answer to an expired record, but must never replace a newer answer.
        if pendingAnswers[pending.decisionID]?.body != pending.body {
            guard let current = decisions.first(where: { $0.id == pending.decisionID }),
                  current.state == "expired", current.answer == nil else { return }
        }
        applyAnswerReceipt(receipt)
        events.decisionChanged(receipt)
        pendingAnswers.removeValue(forKey: pending.decisionID)
        answerIntents.removeValue(forKey: pending.decisionID)
        setAnswerNotice(nil, for: pending.decisionID)
    }

    /// Only a complete read can settle an ambiguous write, even if a partial page showed the card.
    /// A settled stream record wins during the read. An open snapshot from the same epoch
    /// can still be advanced by a complete read that found the decision settled.
    private func readSettledAnswer(_ pending: PendingAnswer) async -> Bool {
        let id = pending.decisionID
        guard pendingAnswers[id]?.body == pending.body else { return true }
        checkingAnswers.insert(id)
        defer { checkingAnswers.remove(id) }
        let epoch = replayCursor?.epoch ?? streamDecisionCursors[id]?.epoch
        let records = try? await readAllPages(["v1", "decisions"], as: AnpaiAPI.Decision.self)
        guard pendingAnswers[id]?.body == pending.body else { return true }
        guard epoch == (replayCursor?.epoch ?? streamDecisionCursors[id]?.epoch),
              decisions.contains(where: { $0.id == id && $0.state == "open" }),
              let records else { return false }
        mergeAnswerRead(records)
        return pendingAnswers[id]?.body != pending.body
    }

    /// The paginated read has no stream watermark. Only add newly seen open decisions and
    /// advance known open decisions to settled. Keep newer records already settled by the stream.
    private func mergeAnswerRead(_ records: [AnpaiAPI.Decision]) {
        var indices = Dictionary(decisions.enumerated().map { ($0.element.id, $0.offset) },
                                 uniquingKeysWith: { first, _ in first })
        var changed: [AnpaiAPI.Decision] = []
        for record in records {
            if let index = indices[record.id] {
                guard decisions[index].state == "open", record.state != "open" else { continue }
                decisions[index] = record
            } else {
                guard record.state == "open" else { continue }
                indices[record.id] = decisions.count
                decisions.append(record)
            }
            changed.append(record)
        }
        guard !changed.isEmpty else { return }
        pruneDecisionState()
        changed.forEach(events.decisionChanged)
    }

    private func reconcileUnknownAnswer(_ pending: PendingAnswer) async {
        guard !(await readSettledAnswer(pending)),
              pendingAnswers[pending.decisionID]?.body == pending.body else { return }
        setAnswerNotice("没确认答复送到", for: pending.decisionID)
    }
}
