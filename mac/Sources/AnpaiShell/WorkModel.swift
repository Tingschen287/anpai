import Foundation
import Observation

@MainActor @Observable
final class WorkModel {
    let client: APIClient
    /// The signed bridge; without it the window can read verdicts but never record one.
    private let proof: (any HumanProofProviding)?
    private let listSleep: @Sendable (Duration) async throws -> Void
    var bots: [AnpaiAPI.Bot] = []
    var tasks: [AnpaiAPI.Task] = []
    var selectedID: String?
    private(set) var selectionRequest = 0
    var runs: [AnpaiAPI.Run] = []
    var reviews: [AnpaiAPI.Review] = []
    /// The person's own verdicts on this task, and whether the service still waits for one.
    var ownerReviews: [AnpaiAPI.OwnerReview] = []
    private(set) var ownerReviewAwaiting = false
    /// The hand-back the service named; the confirmation and the proof are bound to it.
    private(set) var ownerReviewWatermark: Int?
    private(set) var ownerReviewError: String?
    private(set) var ownerReviewSubmitting = false
    var reasons: [String: String] = [:]
    var handoffs: [String: [AnpaiAPI.Ref]] = [:]
    var handoffFailures: Set<String> = []
    var graphSubmissions: [String: String] = [:]
    var error: String? { detailError ?? (listReadFailed ? "活读取失败" : nil) }
    private(set) var listReadFailed = false
    private(set) var detailError: String?
    var unreadableTasks = 0
    var content: AnpaiAPI.Content?
    private(set) var contentReference: AnpaiAPI.Ref?
    var contentError: String?
    private var contentGeneration = 0
    var projection: Projection?
    var projectionUnavailable = false
    var projections: [String: Projection] = [:]
    /// Graph tasks whose project state has never been read successfully. They stay
    /// on the board in "状态不明" with "项目状态暂不可用" instead of disappearing.
    var projectionFailures: Set<String> = []
    var dispatchBlocks: [DispatchBlock] = []
    var dispatchBlocksUnavailable = false
    /// Dispatch blocks for board cards that are waiting to be dispatched. The detail
    /// view keeps its own copy in `dispatchBlocks`; this is only read for card notes.
    var boardBlocks: [String: [DispatchBlock]] = [:]

    /// How far a read has got. The view shows a progress line in place of an empty
    /// state only after `progressDelay`, so a quick read does not flash.
    enum LoadPhase: Equatable, Sendable { case none, loading, loaded, failed }
    var listPhase: LoadPhase = .none
    var listShowsProgress = false
    var detailPhase: LoadPhase = .none
    var detailShowsProgress = false

    private var generation = 0
    private var loading = false
    var listIsRefreshing: Bool { loading }
    private var liveUpdatesDuringListRead: [String: AnpaiAPI.Task] = [:]
    private var listSlowTask: Task<Void, Never>?
    private var detailSlowTask: Task<Void, Never>?
    private static let progressDelay: Duration = .milliseconds(300)

    struct Projection: Decodable, Sendable {
        let source_state: String
        let applied: Bool
        let blocked_reason: String?
    }

    struct DispatchBlock: Codable, Sendable, Identifiable {
        let id: String
        let task_id: String
        let task_revision: Int
        let role: String
        let summary: String
        let next_action: String
        /// Old records may not have one; the card then says only "派不出去".
        let reason_code: String?
        let created_at: String
    }

    init(client: APIClient, proof: (any HumanProofProviding)? = nil,
         listSleep: @escaping @Sendable (Duration) async throws -> Void = {
        try await Task.sleep(for: $0)
    }) {
        self.client = client
        self.proof = proof
        self.listSleep = listSleep
    }
    var selected: AnpaiAPI.Task? { tasks.first { $0.id == selectedID } }
    func name(_ id: String) -> String { bots.first { $0.id == id }?.name ?? id }
    func reason(_ id: String) -> String {
        guard let reason = reasons[id] else { return "未提供" }
        switch reason.uppercased() {
        case "QUOTA_EXHAUSTED", "QUOTA": return "额度用尽"
        case "RATE_LIMIT", "RATE_LIMITED": return "限流"
        default: return reason
        }
    }
    func state(_ task: AnpaiAPI.Task) -> String {
        guard task.graph_ref != nil else { return task.state }
        guard let value = projections[task.id] else { return "unknown" }
        guard value.applied else { return "waiting" }
        switch value.source_state {
        case "planned", "ready": return "new"
        case "running": return "running"
        case "submitted", "rework", "blocked", "failed": return "waiting"
        case "accepted": return "done"
        case "superseded": return "dropped"
        default: return "unknown"
        }
    }

    /// The project's submitted state is explicit. Keep generic waiting tasks
    /// in their ledger state until a review phase is available to the list.
    func boardState(_ task: AnpaiAPI.Task) -> String {
        if task.graph_ref != nil, let projection = projections[task.id],
           projection.source_state == "submitted" || (!projection.applied && projection.blocked_reason == "REVIEW_REQUIRED") {
            return "pending"
        }
        return state(task)
    }

    /// One state word for a card, plus the single sentence that explains it when
    /// the state alone would make someone open the card. The words follow the
    /// project panel's vocabulary; the column already carries the coarser state.
    struct Note: Equatable, Sendable {
        let word: String?
        let sentence: String?
        static let empty = Note(word: nil, sentence: nil)
    }

    func note(_ task: AnpaiAPI.Task) -> Note {
        guard task.graph_ref != nil else { return .empty }
        guard let projection = projections[task.id] else {
            return Note(word: "项目状态暂不可用", sentence: nil)
        }
        guard projection.applied else {
            let sentence: String
            switch projection.source_state {
            case "accepted": sentence = "项目里已通过，这里还缺一次验收"
            case "superseded": sentence = "项目里已被取代，这里还缺一次验收"
            default: sentence = "项目里的状态变了，这里还没跟上"
            }
            return Note(word: "待验收", sentence: sentence)
        }
        switch projection.source_state {
        case "planned", "running", "accepted":
            return .empty
        case "ready":
            guard let block = latestBlock(for: task) else { return Note(word: "可以开工", sentence: nil) }
            return Note(word: "派不出去", sentence: blockSentence(block))
        case "submitted":
            return Note(word: "待验收", sentence: nil)
        case "rework":
            return Note(word: "要返工", sentence: nil)
        case "blocked":
            return Note(word: "卡住了", sentence: "点开看卡在哪")
        case "failed":
            return Note(word: "失败", sentence: "这一轮没做成，点开看原因")
        case "superseded":
            return Note(word: "已被取代", sentence: nil)
        default:
            return Note(word: "项目状态暂不可用", sentence: nil)
        }
    }

    /// A task without its project state read yet stays off the board instead of
    /// appearing in the "unknown" column and then jumping. A failed first read is
    /// different: the card belongs in "状态不明" with the unavailable sentence.
    func isPlaceable(_ task: AnpaiAPI.Task) -> Bool {
        task.graph_ref == nil || projections[task.id] != nil || projectionFailures.contains(task.id)
    }

    /// The dispatch block's reason is a code; the sentences that used to come
    /// from `summary`/`next_action` name Bot, Run and the task revision.
    func blockSentence(_ block: DispatchBlock) -> String? {
        guard let code = block.reason_code else { return nil }
        switch code {
        case "NO_ELIGIBLE_EXECUTOR": return "没有能接这件活的员工"
        case "QUOTA_UNAVAILABLE": return "额度用完了，恢复后再派"
        case "CONNECTOR_NOT_CONFIGURED": return "这位员工要用的工具还没装好"
        case "BRIEF_UNAVAILABLE": return "读不到这位员工的说明"
        case "WORKDIR_UNCONFIRMED": return "工作目录还没确认"
        case "TASK_REVISION_CONFLICT": return "这件活刚被改过，要重新派"
        case "TASK_RUN_ACTIVE": return "这件活已经有人在做"
        case "WORKDIR_BUSY": return "工作目录正被别的活占着"
        case "GRAPH_START_UNCONFIRMED": return "没确认项目里是不是已经开工"
        case "SESSION_UNAVAILABLE": return "没能为这位员工开好对话"
        default: return "出了点问题，暂时没法判断原因"
        }
    }

    /// The version number only matters when it changed between two runs.
    func runVersionLabel(at index: Int) -> String? {
        guard index > 0, index < runs.count else { return nil }
        return runs[index - 1].bot_version == runs[index].bot_version ? nil : "v\(runs[index].bot_version)"
    }

    private func latestBlock(for task: AnpaiAPI.Task) -> DispatchBlock? {
        let blocks = task.id == selectedID ? dispatchBlocks : (boardBlocks[task.id] ?? [])
        return blocks.last { $0.task_id == task.id && $0.task_revision == task.revision }
    }

    func update(_ task: AnpaiAPI.Task) {
        if loading, task.revision >= (liveUpdatesDuringListRead[task.id]?.revision ?? 0) {
            liveUpdatesDuringListRead[task.id] = task
        }
        if let i = tasks.firstIndex(where: { $0.id == task.id }) { tasks[i] = task } else { tasks.append(task) }
    }
    func update(_ run: AnpaiAPI.Run) {
        guard run.task_id == selectedID else { return }
        if let i = runs.firstIndex(where: { $0.id == run.id }) { runs[i] = run } else { runs.append(run) }
    }
    func recordReason(_ event: AnpaiAPI.TurnEvent) {
        guard event.kind == "error" else { return }
        for key in ["reason", "code"] {
            if case .string(let reason) = event.payload[key], !reason.isEmpty { reasons[event.turn_id] = reason; return }
        }
    }
    func select(_ id: String) async {
        beginSelecting(id)
        await refreshDetail()
    }
    /// Switches to a task at once, before the read starts, so the header and the
    /// blank read slot appear in the same frame as the click.
    func beginSelecting(_ id: String) {
        selectionRequest += 1
        if selectedID == id, detailPhase == .loaded { return }
        selectedID = id; generation += 1; runs = []; reviews = []; handoffs = [:]; handoffFailures = []; projection = nil; projectionUnavailable = false; detailError = nil
        ownerReviews = []; ownerReviewAwaiting = false; ownerReviewError = nil; ownerReviewWatermark = nil
        dispatchBlocks = []; dispatchBlocksUnavailable = false; graphSubmissions = [:]
        beginDetailLoad()
    }
    /// Starts the blank slot that only turns into a progress line after the delay.
    private func beginDetailLoad() {
        detailPhase = .loading; detailShowsProgress = false
        detailSlowTask?.cancel()
        detailSlowTask = Task { @MainActor [weak self] in
            try? await Task.sleep(for: Self.progressDelay)
            guard !Task.isCancelled else { return }
            self?.detailShowsProgress = true
        }
    }
    private func beginListLoad() {
        listPhase = .loading; listShowsProgress = false
        listSlowTask?.cancel()
        let sleep = listSleep
        listSlowTask = Task { @MainActor [weak self] in
            do { try await sleep(Self.progressDelay) } catch { return }
            guard !Task.isCancelled else { return }
            self?.listShowsProgress = true
        }
    }
    private func finishList(_ result: LoadPhase) {
        listSlowTask?.cancel(); listSlowTask = nil
        listPhase = result; listShowsProgress = false
    }
    private func finishDetail(_ result: LoadPhase) {
        detailSlowTask?.cancel(); detailSlowTask = nil
        detailPhase = result; detailShowsProgress = false
    }
    private func pages<T: Codable & Sendable>(_ path: [String], as: T.Type) async throws -> [T] {
        var after = 0, result: [T] = []
        while true {
            let page = try await client.get(path, query: ["after": String(after), "limit": "100"], as: AnpaiAPI.Page<T>.self)
            result += page.items
            guard let next = page.next_after else { return result }
            guard next > after else { throw APIClientError.invalidResponse }; after = next
        }
    }
    func refresh() async {
        guard !loading else { return }
        loading = true
        let tasksBeforeRead = tasks
        let phaseBeforeRead = listPhase
        liveUpdatesDuringListRead.removeAll()
        defer { loading = false; liveUpdatesDuringListRead.removeAll() }
        if listPhase == .none || listPhase == .failed ||
            (!tasks.isEmpty && !tasks.contains(where: isPlaceable)) { beginListLoad() }
        do {
            var after = 0, items: [AnpaiAPI.Task] = [], failures = 0
            while true {
                let page = try await client.get(["v1", "tasks"], query: ["after": String(after), "limit": "100"],
                                                as: AvailablePage<AnpaiAPI.Task>.self)
                items += page.values
                failures += page.failures
                guard let next = page.next_after else { break }
                guard next > after else { throw APIClientError.invalidResponse }
                after = next
            }
            unreadableTasks = failures
            // Keep the last state we read. A failed projection read must not move a card
            // to the "unknown" column and then back on the next poll. A task whose first
            // read fails still belongs on the board, marked unavailable.
            var projected = projections.filter { id, _ in items.contains { $0.id == id } }
            var failedProjections: Set<String> = []
            for task in items where task.graph_ref != nil {
                if let value = try? await client.get(["v1", "tasks", task.id, "projection"], as: Projection.self) {
                    projected[task.id] = value
                } else if projected[task.id] == nil {
                    failedProjections.insert(task.id)
                }
            }
            // A live update that arrived while the projections were read must win over
            // the older list snapshot; a task created in that window stays too.
            tasks = mergeReadTasks(items, beforeRead: tasksBeforeRead)
            projections = projected
            projectionFailures = failedProjections
            await loadBoardBlocks()
            if let selectedID, !tasks.contains(where: { $0.id == selectedID }) {
                self.selectedID = nil; runs = []; reviews = []; handoffs = [:]
                ownerReviews = []; ownerReviewAwaiting = false; ownerReviewError = nil
                ownerReviewWatermark = nil
                dispatchBlocks = []; dispatchBlocksUnavailable = false; graphSubmissions = [:]; generation += 1
                detailError = nil
                detailPhase = .none; detailShowsProgress = false; detailSlowTask?.cancel(); detailSlowTask = nil
            }
            listReadFailed = false
            finishList(.loaded)
            if selectedID != nil { await refreshDetail() }
        } catch {
            if Task.isCancelled {
                finishList(phaseBeforeRead)
                return
            }
            listReadFailed = true
            // A live update may have filled the list before this read failed; do not
            // leave the first read looking unfinished. Loaded content is kept as is.
            if listPhase != .loaded { finishList(.failed) }
        }
    }

    /// A higher revision always wins. At the same revision, an event received
    /// after this read began wins over the snapshot; an earlier event does not.
    private func mergeReadTasks(_ snapshot: [AnpaiAPI.Task], beforeRead: [AnpaiAPI.Task]) -> [AnpaiAPI.Task] {
        var merged = snapshot
        for index in merged.indices {
            if let previous = beforeRead.first(where: { $0.id == merged[index].id }),
               previous.revision > merged[index].revision {
                merged[index] = previous
            }
            if let current = tasks.first(where: { $0.id == merged[index].id }),
               current.revision > merged[index].revision {
                merged[index] = current
            }
            if let live = liveUpdatesDuringListRead[merged[index].id], live.revision >= merged[index].revision {
                merged[index] = live
            }
        }
        for current in tasks where !snapshot.contains(where: { $0.id == current.id }) {
            if let live = liveUpdatesDuringListRead[current.id], live.revision >= current.revision {
                merged.append(live)
            } else {
                merged.append(current)
            }
        }
        for live in liveUpdatesDuringListRead.values where !merged.contains(where: { $0.id == live.id }) {
            merged.append(live)
        }
        return merged
    }

    /// Reads the blocked-dispatch record that decides whether a ready card says
    /// "派不出去". Only ready cards on the board need it; a failed read keeps the
    /// previous record instead of inventing a different state.
    private func loadBoardBlocks() async {
        var next = boardBlocks.filter { id, _ in tasks.contains { $0.id == id } }
        for task in tasks where task.graph_ref != nil {
            guard let projection = projections[task.id], projection.applied,
                  projection.source_state == "ready" else { continue }
            if let blocks = await readDispatchBlocks(taskID: task.id) { next[task.id] = blocks }
        }
        boardBlocks = next
    }
    func refreshDetail() async {
        guard let id = selectedID else { return }
        generation += 1
        let current = generation
        if detailPhase == .none || detailPhase == .failed { beginDetailLoad() }
        async let newRuns = pages(["v1", "tasks", id, "runs"], as: AnpaiAPI.Run.self)
        async let newReviews = pages(["v1", "tasks", id, "reviews"], as: AnpaiAPI.Review.self)
        async let newBlocks = readDispatchBlocks(taskID: id)
        async let newOwner = readOwnerReviews(taskID: id)
        let loadedBlocks = await newBlocks
        let loadedOwner = await newOwner
        guard selectedID == id, generation == current else { return }
        // A failed read keeps the last known state instead of inventing one.
        if let loadedOwner {
            ownerReviews = loadedOwner.items
            ownerReviewAwaiting = loadedOwner.awaiting
            ownerReviewWatermark = loadedOwner.run_watermark
        }
        // A failed re-read keeps the last record; only a successful read replaces it.
        if let loadedBlocks {
            dispatchBlocks = loadedBlocks
            dispatchBlocksUnavailable = false
        } else {
            dispatchBlocksUnavailable = true
        }
        do {
            let (loadedRuns, loadedReviews) = try await (newRuns, newReviews)
            let hasGraph = selected?.graph_ref != nil
            let projected = hasGraph ? try? await client.get(["v1", "tasks", id, "projection"], as: Projection.self) : nil
            var loadedHandoffs: [String: [AnpaiAPI.Ref]] = [:]
            var failedHandoffs: Set<String> = []
            var loadedSubmissions: [String: String] = [:]
            for run in loadedRuns {
                do {
                    let messages = try await pages(["v1", "sessions", run.session_id, "messages"], as: AnpaiAPI.SessionMessage.self)
                    let runMessages = messages.filter { $0.turn_id == run.id }
                    loadedHandoffs[run.id] = runMessages.filter { $0.message.kind == "handoff" }.map(\.message.body_ref)
                    if hasGraph, let notice = runMessages.last(where: {
                        $0.message.kind == "notice" && $0.message.from == "@anpai-graph-handoff" && $0.message.thread == id
                    }) {
                        loadedSubmissions[run.id] = await graphSubmissionText(notice.message.body_ref)
                    }
                } catch {
                    failedHandoffs.insert(run.id)
                    // Keep what was read last time for this run instead of clearing it.
                    if let previous = handoffs[run.id] { loadedHandoffs[run.id] = previous }
                }
            }
            guard selectedID == id, generation == current else { return }
            runs = loadedRuns; reviews = loadedReviews; handoffs = loadedHandoffs; handoffFailures = failedHandoffs
            graphSubmissions = loadedSubmissions
            if let projected {
                projection = projected
                projections[id] = projected
                projectionFailures.remove(id)
                projectionUnavailable = false
            } else if hasGraph {
                // Keep the last known state; a first read that failed is unavailable.
                if projection == nil { projectionUnavailable = true }
                if projections[id] == nil { projectionFailures.insert(id) }
            }
            detailError = nil
            finishDetail(.loaded)
            await loadReasons(for: loadedRuns, generation: current)
        } catch {
            if selectedID == id, generation == current {
                detailError = "执行或验收读取失败"
                // A live message may have filled a run before this first read failed.
                if detailPhase != .loaded { finishDetail(.failed) }
            }
        }
    }
    private func graphSubmissionText(_ ref: AnpaiAPI.Ref) async -> String {
        do {
            let value = try await client.get(["v1", "content", ref.sha256], as: AnpaiAPI.Content.self)
            guard value.body_ref == ref, value.media_type == "text/plain" else { throw APIClientError.invalidResponse }
            return value.text
        } catch { return "读不到提交到项目的情况" }
    }
    private func readOwnerReviews(taskID: String) async -> AnpaiAPI.OwnerReviewPage? {
        do {
            let page = try await client.ownerReviews(taskID: taskID)
            guard page.items.allSatisfy({ $0.task_id == taskID }) else { return nil }
            return page
        } catch { return nil }
    }

    /// The two buttons belong to a task whose hand-back still waits for the owner's verdict.
    func awaitsOwnerReview(_ task: AnpaiAPI.Task) -> Bool {
        task.id == selectedID && detailPhase == .loaded && ownerReviewAwaiting && !ownerReviewSubmitting
    }

    /// The hand-back a confirmation was opened for. The confirmation, its proof and its write all
    /// stay bound to this fixed watermark even if a refresh reads a newer hand-back meanwhile.
    struct OwnerReviewConfirmation: Equatable, Sendable {
        let taskID: String
        let revision: Int
        let runWatermark: Int
    }

    /// Fixes the task, revision and run watermark when the confirmation opens.
    func confirmOwnerReview(_ task: AnpaiAPI.Task) -> OwnerReviewConfirmation? {
        guard task.id == selectedID, let watermark = ownerReviewWatermark else {
            ownerReviewError = "读不到这次交回，请重新读取后再验收"
            return nil
        }
        return OwnerReviewConfirmation(taskID: task.id, revision: task.revision, runWatermark: watermark)
    }

    /// Records the person's own verdict. The proof is signed for this exact task, revision, verdict,
    /// reason and the hand-back fixed when the confirmation opened; a refusal leaves the buttons in
    /// place and says so.
    func submitOwnerReview(_ task: AnpaiAPI.Task, verdict: String, reason: String,
                           confirmation: OwnerReviewConfirmation) async {
        guard !ownerReviewSubmitting else { return }
        guard let proof else { ownerReviewError = "这台窗口没有签名身份"; return }
        guard task.id == selectedID, confirmation.taskID == task.id,
              confirmation.revision == task.revision,
              ownerReviewWatermark == confirmation.runWatermark else {
            ownerReviewError = "有新的交回，请重新查看后再确认"
            return
        }
        let watermark = confirmation.runWatermark
        let current = generation
        ownerReviewSubmitting = true
        ownerReviewError = nil
        defer { ownerReviewSubmitting = false }
        do {
            let signed = try await proof.ownerReview(taskID: confirmation.taskID,
                                                     revision: confirmation.revision, verdict: verdict,
                                                     reason: reason, runWatermark: watermark)
            let record = try await client.ownerReview(
                taskID: confirmation.taskID,
                body: .init(revision: confirmation.revision, verdict: verdict, reason: reason, proof: signed,
                            run_watermark: watermark),
                key: UUID().uuidString)
            guard record.task_id == task.id, record.reviewer == "owner", record.verdict == verdict,
                  record.run_watermark == watermark else {
                throw APIClientError.invalidResponse
            }
            // The person may have moved on while this was in flight: a late answer belongs neither to
            // the task now shown nor to the read that replaced it.
            guard selectedID == task.id, generation == current else { return }
            ownerReviews.append(record)
            ownerReviewAwaiting = false
            ownerReviewWatermark = nil
        } catch {
            guard selectedID == task.id, generation == current else { return }
            ownerReviewError = "验收没有提交成功，可以再试一次"
        }
    }

    private func readDispatchBlocks(taskID: String) async -> [DispatchBlock]? {
        do {
            let items = try await pages(["v1", "tasks", taskID, "dispatch-blocks"], as: DispatchBlock.self)
            guard items.allSatisfy({ $0.task_id == taskID }) else { return nil }
            return items
        } catch { return nil }
    }
    private func loadReasons(for runs: [AnpaiAPI.Run], generation: Int) async {
        guard runs.contains(where: { $0.status == "failed" && reasons[$0.id] == nil }) else { return }
        do {
            let snapshot = try await client.snapshot()
            var cursor = AnpaiAPI.Cursor(epoch: snapshot.epoch, seq: 0)
            while cursor.seq < snapshot.high_watermark {
                let page = try await client.events(after: cursor, limit: 100)
                guard self.generation == generation else { return }
                guard !page.items.isEmpty else { break }
                for event in page.items where event.seq <= snapshot.high_watermark {
                    if case .turn(let turn) = event.payload, runs.contains(where: { $0.id == turn.turn_id }) { recordReason(turn) }
                    cursor.seq = event.seq
                }
                guard let next = page.next_after, next > 0, next == cursor.seq else { break }
            }
        } catch { /* Expired history has no reliable reason; the view says it is unavailable. */ }
    }
    func open(_ ref: AnpaiAPI.Ref) async {
        contentGeneration += 1
        let current = contentGeneration
        contentReference = ref
        content = nil
        contentError = nil
        do {
            let value = try await client.get(["v1", "content", ref.sha256], as: AnpaiAPI.Content.self)
            guard value.body_ref == ref else { throw APIClientError.invalidResponse }
            if current == contentGeneration { content = value }
        } catch {
            if current == contentGeneration { contentError = "读不到这份内容" }
        }
    }
}
