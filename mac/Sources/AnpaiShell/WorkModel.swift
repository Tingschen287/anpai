import Foundation
import Observation

@MainActor @Observable
final class WorkModel {
    let client: APIClient
    var bots: [AnpaiAPI.Bot] = []
    var tasks: [AnpaiAPI.Task] = []
    var selectedID: String?
    var runs: [AnpaiAPI.Run] = []
    var reviews: [AnpaiAPI.Review] = []
    var reasons: [String: String] = [:]
    var handoffs: [String: [AnpaiAPI.Ref]] = [:]
    var handoffFailures: Set<String> = []
    var graphSubmissions: [String: String] = [:]
    var error: String?
    var unreadableTasks = 0
    var content: AnpaiAPI.Content?
    var contentError: String?
    var projection: Projection?
    var projectionUnavailable = false
    var projections: [String: Projection] = [:]
    var dispatchBlocks: [DispatchBlock] = []
    var dispatchBlocksUnavailable = false
    private var generation = 0
    private var loading = false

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
        let created_at: String
    }

    init(client: APIClient) { self.client = client }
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
    func update(_ task: AnpaiAPI.Task) {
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
        selectedID = id; generation += 1; runs = []; reviews = []; handoffs = [:]; handoffFailures = []; projection = nil; projectionUnavailable = false; error = nil
        dispatchBlocks = []; dispatchBlocksUnavailable = false; graphSubmissions = [:]
        await refreshDetail()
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
        loading = true; defer { loading = false }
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
            tasks = items
            unreadableTasks = failures
            var projected: [String: Projection] = [:]
            for task in tasks where task.graph_ref != nil {
                projected[task.id] = try? await client.get(["v1", "tasks", task.id, "projection"], as: Projection.self)
            }
            projections = projected
            if let selectedID, !tasks.contains(where: { $0.id == selectedID }) {
                self.selectedID = nil; runs = []; reviews = []; handoffs = [:]
                dispatchBlocks = []; dispatchBlocksUnavailable = false; graphSubmissions = [:]; generation += 1
            }
            error = nil
            if selectedID != nil { await refreshDetail() }
        } catch { self.error = "活读取失败" }
    }
    func refreshDetail() async {
        guard let id = selectedID else { return }
        generation += 1
        let current = generation
        async let newRuns = pages(["v1", "tasks", id, "runs"], as: AnpaiAPI.Run.self)
        async let newReviews = pages(["v1", "tasks", id, "reviews"], as: AnpaiAPI.Review.self)
        async let newBlocks = readDispatchBlocks(taskID: id)
        let loadedBlocks = await newBlocks
        guard selectedID == id, generation == current else { return }
        dispatchBlocks = loadedBlocks ?? []
        dispatchBlocksUnavailable = loadedBlocks == nil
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
                } catch { failedHandoffs.insert(run.id) }
            }
            guard selectedID == id, generation == current else { return }
            runs = loadedRuns; reviews = loadedReviews; handoffs = loadedHandoffs; handoffFailures = failedHandoffs; projection = projected
            graphSubmissions = loadedSubmissions
            projections[id] = projected
            projectionUnavailable = hasGraph && projected == nil; error = nil
            await loadReasons(for: loadedRuns, generation: current)
        } catch {
            if selectedID == id, generation == current { self.error = "执行或验收读取失败" }
        }
    }
    private func graphSubmissionText(_ ref: AnpaiAPI.Ref) async -> String {
        do {
            let value = try await client.get(["v1", "content", ref.sha256], as: AnpaiAPI.Content.self)
            guard value.body_ref == ref, value.media_type == "text/plain" else { throw APIClientError.invalidResponse }
            return value.text
        } catch { return "Graph 提交状态读取失败" }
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
        content = nil; contentError = nil
        do {
            let value = try await client.get(["v1", "content", ref.sha256], as: AnpaiAPI.Content.self)
            guard value.body_ref == ref else { throw APIClientError.invalidResponse }
            content = value
        } catch { contentError = "内容读取失败" }
    }
}
