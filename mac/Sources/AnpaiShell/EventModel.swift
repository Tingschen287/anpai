import Foundation
import Observation

/// The server filters before persistence; this is only a display-side safeguard.
enum EventText {
    static func clean(_ input: String) -> String {
        // Remove terminal/format controls before matching so they cannot hide a label.
        var value = DisplayText.clean(input)
        let patterns = [
            "(?is)-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?(?:-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----|$)",
            "(?i)\\b(?:pass" + "word|passwd|api[_-]?key|secret|token)\\s*[=:]\\s*[^\\s;,&]+",
            "(?i)\\bbearer\\s+[\\w.~+/-]+=*",
            "(?<![A-Za-z0-9])sk-(?:ant-)?[A-Za-z0-9_-]{20,}",
            "(?<![A-Za-z0-9_])ghp_[A-Za-z0-9]{36}(?![A-Za-z0-9])",
            "(?<![A-Za-z0-9_])github_pat_[A-Za-z0-9]{22}_[A-Za-z0-9]{59}(?![A-Za-z0-9])",
            "(?<![A-Za-z0-9])xox[bpa]-[0-9]{10,13}-[0-9A-Za-z-]{10,}(?![A-Za-z0-9-])",
            "(?<![A-Z0-9])AKIA[0-9A-Z]{16}(?![A-Z0-9])",
            "(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\\.[A-Za-z0-9_-]{10,}\\.[A-Za-z0-9_-]{10,}(?![A-Za-z0-9_-])"
        ]
        for pattern in patterns {
            value = value.replacingOccurrences(of: pattern, with: "[REDACTED]", options: .regularExpression)
        }
        return value
    }
}

@MainActor @Observable
final class EventModel {
    let client: APIClient
    var items: [AnpaiAPI.Event] = []
    var selectedID: String?
    var raw: String?
    var rawError = false
    var actions: [AnpaiAPI.Action] = []
    var drafts: [String: String] = [:]
    var draftFailures: Set<String> = []
    var actionsError = false
    var unreadableActions = 0
    var loading = false
    private(set) var retrying: Set<String> = []
    private(set) var retryFailures: Set<String> = []
    private var retryKeys: [String: String] = [:]
    private var retrySuperseded: Set<String> = []
    private var generation = 0
    private let loads = InFlightLoads()

    init(client: APIClient) { self.client = client }
    var selected: AnpaiAPI.Event? { items.first { $0.id == selectedID } }
    var ordered: [AnpaiAPI.Event] {
        items.sorted { $0.received_at == $1.received_at ? $0.id < $1.id : $0.received_at > $1.received_at }
    }
    func replace(_ events: [AnpaiAPI.Event]) {
        // A snapshot is the complete authorized set at its high watermark.
        var byID: [String: AnpaiAPI.Event] = [:]
        for event in events { byID[event.id] = event }
        for id in retrying where byID[id] != items.first(where: { $0.id == id }) {
            retrySuperseded.insert(id)
        }
        let eligible = Set(byID.values.filter(canRetry).map(\.id))
        retryKeys = retryKeys.filter { eligible.contains($0.key) }
        retryFailures.formIntersection(eligible)
        items = Array(byID.values)
        if let id = selectedID {
            if byID[id] != nil { select(id) } else { clear() }
        }
    }
    func update(_ event: AnpaiAPI.Event) {
        if retrying.contains(event.id) { retrySuperseded.insert(event.id) }
        if !canRetry(event) {
            retryKeys[event.id] = nil
            retryFailures.remove(event.id)
        }
        if let index = items.firstIndex(where: { $0.id == event.id }) {
            items[index] = event
        } else { items.append(event) }
        if selectedID == event.id { select(event.id) }
    }
    func canRetry(_ event: AnpaiAPI.Event) -> Bool {
        let reasons: Set = ["PROCESSING_FAILED", "PROCESSING_INTERRUPTED", "RECOVERY_REQUIRED", "TRIAGE_NOT_CONFIGURED"]
        guard event.triage == nil, event.route == nil, event.processing?.stage == "received",
              event.processing?.status == "failed", let reason = event.processing?.reason,
              reasons.contains(reason), let links = event.links, let botID = links.first?.bot_id else { return false }
        return links.allSatisfy {
            $0.bot_id == botID && $0.session_id == nil && $0.message_id == nil
                && $0.action_id == nil && $0.decision_id == nil
        }
    }

    private struct RetryBody: Encodable, Sendable {}

    func retry(_ id: String) async {
        guard let event = items.first(where: { $0.id == id }), canRetry(event),
              retrying.insert(id).inserted else { return }
        defer {
            retrying.remove(id)
            retrySuperseded.remove(id)
        }
        retryFailures.remove(id)
        let key = retryKeys[id] ?? UUID().uuidString
        retryKeys[id] = key
        do {
            let queued = try await client.write(["v1", "events", id, "retry"], body: RetryBody(), key: key,
                                                as: AnpaiAPI.Event.self)
            guard queued.id == id, queued.processing?.reason == "TRIAGE_RETRY_REQUESTED" else {
                throw APIClientError.invalidResponse
            }
            retryKeys[id] = nil
            // The stream can publish processing and the final state before the HTTP receipt arrives.
            if !retrySuperseded.contains(id) { update(queued) }
        } catch {
            if !retrySuperseded.contains(id) { retryFailures.insert(id) }
            if case APIClientError.remote(let status, _) = error, status < 500 { retryKeys[id] = nil }
        }
    }

    func clear() {
        generation += 1; selectedID = nil; raw = nil; actions = []; drafts = [:]
        rawError = false; actionsError = false; unreadableActions = 0; draftFailures = []; loading = false
    }
    func select(_ id: String) {
        guard let event = items.first(where: { $0.id == id }) else { return }
        generation += 1; let current = generation
        selectedID = id; raw = nil; actions = []; drafts = [:]
        rawError = false; actionsError = false; unreadableActions = 0; draftFailures = []; loading = true
        loads.track { await self.load(event, generation: current) }
    }
    /// Resumes once every detail load has finished, including one that a newer selection superseded.
    func waitForIdle() async { await loads.wait() }
    func waitForLoads(toDropTo count: Int) async { await loads.wait(untilCountIs: count) }
    private func content(_ ref: AnpaiAPI.Ref) async throws -> String {
        let result = try await client.get(["v1", "content", ref.sha256], as: AnpaiAPI.Content.self)
        guard result.body_ref == ref, result.media_type == "text/plain" else { throw APIClientError.invalidResponse }
        return result.text
    }
    private func history(_ event: AnpaiAPI.Event) async throws -> (actions: [AnpaiAPI.Action], failures: Int) {
        let linked = Set((event.links ?? []).compactMap(\.action_id))
        var byID: [String: AnpaiAPI.Action] = [:]
        var after = 0, failures = 0
        while true {
            let page = try await client.get(["v1", "action-invocations"],
                query: ["event_id": event.id, "after": String(after), "limit": "100"], as: AvailablePage<AnpaiAPI.Action>.self)
            failures += page.failures
            for action in page.values {
                guard action.event_id == event.id || (action.event_id == nil && linked.contains(action.id)) else {
                    failures += 1
                    continue
                }
                byID[action.id] = action
            }
            guard let next = page.next_after else { break }
            guard next > after else { throw APIClientError.invalidResponse }
            after = next
        }
        // Older actions may have the forward link but no optional event_id.
        for id in linked where byID[id] == nil {
            guard let action = try? await client.get(["v1", "actions", id], as: AnpaiAPI.Action.self),
                  action.id == id, action.event_id == nil || action.event_id == event.id else {
                failures += 1
                continue
            }
            byID[id] = action
        }
        let actions = byID.values.sorted { $0.created_at == $1.created_at ? $0.id < $1.id : $0.created_at < $1.created_at }
        return (actions, failures)
    }
    private func load(_ event: AnpaiAPI.Event, generation current: Int) async {
        async let rawResult = Result(catching: { try await content(event.raw_ref) })
        async let actionResult = Result(catching: { try await history(event) })
        let (body, actionHistory) = await (rawResult, actionResult)
        guard generation == current, selectedID == event.id else { return }
        switch body { case .success(let value): raw = value; case .failure: rawError = true }
        switch actionHistory {
        case .failure: actionsError = true
        case .success(let result):
            actions = result.actions
            unreadableActions = result.failures
            for action in actions where action.effect == "external" && action.shadow && !action.executed {
                guard let ref = action.output_ref else { continue }
                let value = try? await content(ref)
                guard generation == current, selectedID == event.id else { return }
                if let value { drafts[action.id] = value } else { draftFailures.insert(action.id) }
            }
        }
        guard generation == current else { return }
        loading = false
    }
    func decisionIDs(_ decisions: [AnpaiAPI.Decision]) -> [String] {
        guard let event = selected else { return [] }
        let ids = (event.links ?? []).compactMap(\.decision_id) + actions.compactMap(\.decision_id)
            + decisions.filter { $0.event_id == event.id }.map(\.id)
        var seen: Set<String> = []
        return ids.filter { seen.insert($0).inserted }
    }
    func decisionChanged(_ decision: AnpaiAPI.Decision) {
        guard let id = selectedID else { return }
        if decision.event_id == id || decisionIDs([]).contains(decision.id) { select(id) }
    }
    static func status(_ event: AnpaiAPI.Event) -> (String, String) {
        switch event.processing?.status {
        case "failed": return ("失败", "xmark.circle.fill")
        case "limited": return ("受限", "hand.raised.fill")
        default: break
        }
        if event.route == "ignore" { return ("已忽略", "minus.circle") }
        switch event.processing?.status {
        case "pending": return ("待处理", "clock")
        case "processing": return ("处理中", "arrow.triangle.2.circlepath")
        case "recovered": return ("已恢复", "checkmark.circle")
        default: return event.route == nil ? ("未分诊", "circle") : ("已路由", "arrow.branch")
        }
    }
    // 待 owner 确认：来源上下文与 thread 的映射；这里只显示契约中的 route 和显式 links。
    static func route(_ value: String?) -> String {
        switch value { case "ignore": "忽略"; case "list": "列表"; case "wake": "唤醒"; case "escalate": "升级"; default: "未路由" }
    }
}

private extension Result where Failure == Error {
    init(catching operation: () async throws -> Success) async {
        do { self = .success(try await operation()) } catch { self = .failure(error) }
    }
}
