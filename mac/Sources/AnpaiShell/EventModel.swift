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
    struct ErrorDetail: Equatable {
        let reason: String
        let detail: String?
    }

    enum RetryPhase: Equatable {
        case submitting(key: String, superseded: Bool)
        case unconfirmed(key: String, error: ErrorDetail)
        case failed(error: ErrorDetail)
    }

    let client: APIClient
    private let loadingIndicatorDelay: Duration
    var items: [AnpaiAPI.Event] = []
    private(set) var hasLoadedList = false
    var selectedID: String?
    var raw: String?
    var rawError = false
    private(set) var rawErrorDetail: ErrorDetail?
    var actions: [AnpaiAPI.Action] = []
    var drafts: [String: String] = [:]
    var draftFailures: Set<String> = []
    private(set) var draftErrorDetails: [String: ErrorDetail] = [:]
    var actionsError = false
    private(set) var actionsErrorDetail: ErrorDetail?
    var unreadableActions = 0
    var loading = false
    private(set) var hasLoadedDetail = false
    private(set) var showsLoadingIndicator = false
    private var retryStates: [String: RetryPhase] = [:]
    private var loadedRawRef: AnpaiAPI.Ref?
    private var loadedDraftRefs: [String: AnpaiAPI.Ref] = [:]
    private var generation = 0
    private var loadingDelayTask: Task<Void, Never>?
    private let loads = InFlightLoads()

    init(client: APIClient, loadingIndicatorDelay: Duration = .milliseconds(300)) {
        self.client = client
        self.loadingIndicatorDelay = loadingIndicatorDelay
    }

    var retrying: Set<String> {
        Set(retryStates.compactMap { id, phase in
            if case .submitting = phase { return id }
            return nil
        })
    }

    var retryFailures: Set<String> {
        Set(retryStates.compactMap { id, phase in
            switch phase {
            case .unconfirmed, .failed: return id
            case .submitting: return nil
            }
        })
    }

    func retryFeedback(for id: String) -> (message: String, detail: String?)? {
        switch retryStates[id] {
        case .unconfirmed(_, let error):
            return ("没确认重新处理", error.detail)
        case .failed(let error):
            return ("没成功：\(error.reason)", error.detail)
        case .submitting, .none:
            return nil
        }
    }

    var rawErrorMessage: String {
        "原文没读出来：\(rawErrorDetail?.reason ?? "出了点问题，暂时没法判断原因")"
    }

    var actionsErrorMessage: String {
        "动作记录没读出来：\(actionsErrorDetail?.reason ?? "出了点问题，暂时没法判断原因")"
    }

    func draftErrorMessage(for actionID: String) -> String {
        "草稿没读出来：\(draftErrorDetails[actionID]?.reason ?? "出了点问题，暂时没法判断原因")"
    }

    var selected: AnpaiAPI.Event? { items.first { $0.id == selectedID } }
    var ordered: [AnpaiAPI.Event] {
        items.sorted { $0.received_at == $1.received_at ? $0.id < $1.id : $0.received_at > $1.received_at }
    }
    func selectNewestIfNeeded() {
        guard selected == nil, let first = ordered.first else { return }
        select(first.id)
    }

    static func sourceLabel(_ source: String) -> String {
        let label = EventText.clean(source).trimmingCharacters(in: .whitespacesAndNewlines)
        switch label.lowercased() {
        case "schedule": return "定时"
        case "workspace": return "工作空间"
        case "dingtalk": return "钉钉"
        default: return label
        }
    }

    static func summary(_ event: AnpaiAPI.Event) -> String? {
        guard let raw = event.triage?.summary else { return nil }
        let label = EventText.clean(raw).trimmingCharacters(in: .whitespacesAndNewlines)
        return label.isEmpty ? nil : label
    }

    func replace(_ events: [AnpaiAPI.Event]) {
        hasLoadedList = true
        // A snapshot is the complete authorized set at its high watermark.
        var byID: [String: AnpaiAPI.Event] = [:]
        for event in events { byID[event.id] = event }
        let eligible = Set(byID.values.filter(canRetry).map(\.id))
        var nextRetryStates: [String: RetryPhase] = [:]
        for (id, phase) in retryStates {
            switch phase {
            case .submitting(let key, let superseded):
                let changed = byID[id] != items.first(where: { $0.id == id })
                nextRetryStates[id] = .submitting(key: key, superseded: superseded || changed || !eligible.contains(id))
            case .unconfirmed, .failed:
                if eligible.contains(id) { nextRetryStates[id] = phase }
            }
        }
        retryStates = nextRetryStates
        items = Array(byID.values)
        if let id = selectedID {
            if let currentEvent = byID[id] { refresh(currentEvent) } else { clear() }
        }
    }
    func update(_ event: AnpaiAPI.Event) {
        hasLoadedList = true
        if case .submitting(let key, _) = retryStates[event.id] {
            retryStates[event.id] = .submitting(key: key, superseded: true)
        } else if !canRetry(event) {
            retryStates[event.id] = nil
        }
        if let index = items.firstIndex(where: { $0.id == event.id }) {
            items[index] = event
        } else { items.append(event) }
        if selectedID == event.id { refresh(event) }
    }
    func needsSettings(_ event: AnpaiAPI.Event) -> Bool {
        event.processing?.status == "failed" && event.processing?.reason == "TRIAGE_NOT_CONFIGURED"
    }
    func canRetry(_ event: AnpaiAPI.Event) -> Bool {
        let reasons: Set = ["PROCESSING_FAILED", "PROCESSING_INTERRUPTED", "RECOVERY_REQUIRED"]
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
        guard let event = items.first(where: { $0.id == id }), canRetry(event) else { return }
        let key: String
        switch retryStates[id] {
        case .submitting:
            return
        case .unconfirmed(let existingKey, _):
            key = existingKey
        case .failed, .none:
            key = UUID().uuidString
        }
        retryStates[id] = .submitting(key: key, superseded: false)
        do {
            let queued = try await client.write(["v1", "events", id, "retry"], body: RetryBody(), key: key,
                                                as: AnpaiAPI.Event.self)
            guard queued.id == id, queued.processing?.reason == "TRIAGE_RETRY_REQUESTED" else {
                throw APIClientError.invalidResponse
            }
            let superseded: Bool = if case .submitting(_, let flag) = retryStates[id] { flag } else { true }
            retryStates[id] = nil
            // The stream can publish processing and the final state before the HTTP receipt arrives.
            if !superseded { update(queued) }
        } catch {
            let superseded: Bool = if case .submitting(_, let flag) = retryStates[id] { flag } else { true }
            let stillEligible = items.first(where: { $0.id == id }).map(canRetry) ?? false
            guard stillEligible else {
                retryStates[id] = nil
                return
            }
            let detail = Self.errorDetail(error)
            if Self.isDefinitiveRetryFailure(error) {
                retryStates[id] = superseded ? nil : .failed(error: detail)
            } else {
                retryStates[id] = .unconfirmed(key: key, error: detail)
            }
        }
    }

    private static func isDefinitiveRetryFailure(_ error: any Error) -> Bool {
        guard let apiError = error as? APIClientError else { return false }
        switch apiError {
        case .remote(let status, _), .remoteWithMessage(let status, _, _):
            return (400..<500).contains(status)
        case .invalidEndpoint, .insecureToken, .invalidRequest:
            return true
        case .invalidResponse, .streamAlreadyRunning, .unverifiedStreamStart:
            return false
        }
    }

    func clear() {
        loadingDelayTask?.cancel()
        loadingDelayTask = nil
        generation += 1; selectedID = nil
        raw = nil; rawError = false; rawErrorDetail = nil; loadedRawRef = nil
        actions = []; drafts = [:]; draftFailures = []; draftErrorDetails = [:]; loadedDraftRefs = [:]
        actionsError = false; actionsErrorDetail = nil; unreadableActions = 0
        loading = false; hasLoadedDetail = false; showsLoadingIndicator = false
    }
    func select(_ id: String) {
        guard let event = items.first(where: { $0.id == id }) else { return }
        if selectedID == id {
            refresh(event)
            return
        }
        loadingDelayTask?.cancel()
        loadingDelayTask = nil
        generation += 1; let current = generation
        selectedID = id
        raw = nil; rawError = false; rawErrorDetail = nil; loadedRawRef = nil
        actions = []; drafts = [:]; draftFailures = []; draftErrorDetails = [:]; loadedDraftRefs = [:]
        actionsError = false; actionsErrorDetail = nil; unreadableActions = 0
        loading = true; hasLoadedDetail = false; showsLoadingIndicator = false
        scheduleLoadingIndicator(for: current)
        loads.track { await self.load(event, generation: current, preserveExisting: false) }
    }
    func reloadSelected() {
        guard let event = selected else { return }
        refresh(event)
    }
    private func refresh(_ event: AnpaiAPI.Event) {
        generation += 1; let current = generation
        let preserve = hasLoadedDetail
        if !preserve {
            loading = true
            if !showsLoadingIndicator {
                loadingDelayTask?.cancel()
                scheduleLoadingIndicator(for: current)
            }
        }
        loads.track { await self.load(event, generation: current, preserveExisting: preserve) }
    }
    private func scheduleLoadingIndicator(for current: Int) {
        let delay = loadingIndicatorDelay
        loadingDelayTask = Task { @MainActor [weak self] in
            if delay > .zero {
                try? await Task.sleep(for: delay)
            }
            guard !Task.isCancelled, let self, self.generation == current,
                  self.loading, !self.hasLoadedDetail else { return }
            self.showsLoadingIndicator = true
        }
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
    private func load(_ event: AnpaiAPI.Event, generation current: Int, preserveExisting: Bool) async {
        let existingRaw = preserveExisting && loadedRawRef == event.raw_ref ? raw : nil
        async let rawResult = Result(catching: { try await content(event.raw_ref) })
        async let actionResult = Result(catching: { try await history(event) })
        let (body, actionHistory) = await (rawResult, actionResult)
        guard generation == current, selectedID == event.id else { return }

        var nextDrafts: [String: String] = [:]
        var nextDraftRefs: [String: AnpaiAPI.Ref] = [:]
        var nextDraftFailures: Set<String> = []
        var nextDraftErrorDetails: [String: ErrorDetail] = [:]
        if case .success(let result) = actionHistory {
            for action in result.actions where action.effect == "external" && action.shadow && !action.executed {
                guard let ref = action.output_ref else { continue }
                let draftResult: Result<String, any Error>
                do {
                    draftResult = .success(try await content(ref))
                } catch {
                    draftResult = .failure(error)
                }
                guard generation == current, selectedID == event.id else { return }
                switch draftResult {
                case .success(let value):
                    nextDrafts[action.id] = value
                    nextDraftRefs[action.id] = ref
                case .failure(let error):
                    if preserveExisting, loadedDraftRefs[action.id] == ref, let cached = drafts[action.id] {
                        nextDrafts[action.id] = cached
                        nextDraftRefs[action.id] = ref
                    } else {
                        nextDraftFailures.insert(action.id)
                        nextDraftErrorDetails[action.id] = Self.errorDetail(error)
                    }
                }
            }
        }
        guard generation == current, selectedID == event.id else { return }

        switch body {
        case .success(let value):
            if raw != value { raw = value }
            loadedRawRef = event.raw_ref
            rawError = false
            rawErrorDetail = nil
        case .failure(let error):
            if existingRaw == nil {
                rawError = true
                rawErrorDetail = Self.errorDetail(error)
            }
        }

        switch actionHistory {
        case .failure(let error):
            actionsError = true
            actionsErrorDetail = Self.errorDetail(error)
        case .success(let result):
            actionsError = false
            actionsErrorDetail = nil
            if preserveExisting && result.failures > 0 {
                // Partial refresh: keep previously loaded actions and drafts that failed to read this round,
                // while updating every action that was read successfully.
                let fetchedIDs = Set(result.actions.map(\.id))
                var mergedByID = Dictionary(uniqueKeysWithValues: actions.map { ($0.id, $0) })
                for action in result.actions {
                    mergedByID[action.id] = action
                }
                let mergedActions = mergedByID.values.sorted {
                    $0.created_at == $1.created_at ? $0.id < $1.id : $0.created_at < $1.created_at
                }
                var mergedDrafts = nextDrafts
                var mergedDraftRefs = nextDraftRefs
                var mergedDraftFailures = nextDraftFailures
                var mergedDraftErrorDetails = nextDraftErrorDetails
                for previous in actions where !fetchedIDs.contains(previous.id) {
                    if let cached = drafts[previous.id] { mergedDrafts[previous.id] = cached }
                    if let cachedRef = loadedDraftRefs[previous.id] { mergedDraftRefs[previous.id] = cachedRef }
                    if draftFailures.contains(previous.id) { mergedDraftFailures.insert(previous.id) }
                    if let detail = draftErrorDetails[previous.id] { mergedDraftErrorDetails[previous.id] = detail }
                }
                if actions != mergedActions { actions = mergedActions }
                if unreadableActions != result.failures { unreadableActions = result.failures }
                if drafts != mergedDrafts { drafts = mergedDrafts }
                loadedDraftRefs = mergedDraftRefs
                if draftFailures != mergedDraftFailures { draftFailures = mergedDraftFailures }
                if draftErrorDetails != mergedDraftErrorDetails { draftErrorDetails = mergedDraftErrorDetails }
            } else {
                if actions != result.actions { actions = result.actions }
                if unreadableActions != result.failures { unreadableActions = result.failures }
                if drafts != nextDrafts { drafts = nextDrafts }
                loadedDraftRefs = nextDraftRefs
                if draftFailures != nextDraftFailures { draftFailures = nextDraftFailures }
                if draftErrorDetails != nextDraftErrorDetails { draftErrorDetails = nextDraftErrorDetails }
            }
        }

        loadingDelayTask?.cancel()
        loadingDelayTask = nil
        loading = false
        showsLoadingIndicator = false
        hasLoadedDetail = true
    }
    func decisionIDs(_ decisions: [AnpaiAPI.Decision]) -> [String] {
        guard let event = selected else { return [] }
        let ids = (event.links ?? []).compactMap(\.decision_id) + actions.compactMap(\.decision_id)
            + decisions.filter { $0.event_id == event.id }.map(\.id)
        var seen: Set<String> = []
        return ids.filter { seen.insert($0).inserted }
    }
    func decisionChanged(_ decision: AnpaiAPI.Decision) {
        guard let event = selected else { return }
        if decision.event_id == event.id || decisionIDs([]).contains(decision.id) { refresh(event) }
    }
    static func cleanCode(_ raw: String, limit: Int = 64) -> String {
        let cleaned = EventText.clean(raw).trimmingCharacters(in: .whitespacesAndNewlines)
        guard cleaned.count > limit else { return cleaned }
        guard limit > 1 else { return String(cleaned.prefix(limit)) }
        return String(cleaned.prefix(limit - 1)) + "…"
    }
    static func errorDetail(_ error: any Error) -> ErrorDetail {
        if let apiError = error as? APIClientError {
            switch apiError {
            case .remote(let status, let code), .remoteWithMessage(let status, let code, _):
                let cleaned = cleanCode(code)
                let detail = cleaned.isEmpty ? "\(status)" : "\(cleaned) · \(status)"
                if code == "NOT_IMPLEMENTED" || status == 405 {
                    return ErrorDetail(reason: "这件事现在还做不了", detail: detail)
                }
                switch status {
                case 400, 422: return ErrorDetail(reason: "提交的内容不对", detail: detail)
                case 401, 403: return ErrorDetail(reason: "没被允许", detail: detail)
                case 404: return ErrorDetail(reason: "找不到了，可能已经被删掉", detail: detail)
                case 409: return ErrorDetail(reason: "和现在的状态对不上", detail: detail)
                case 429: return ErrorDetail(reason: "太频繁了，过一会儿再试", detail: detail)
                case 500...: return ErrorDetail(reason: "本机服务出错了", detail: detail)
                default: return ErrorDetail(reason: "出了点问题，暂时没法判断原因", detail: detail)
                }
            case .invalidEndpoint, .insecureToken:
                return ErrorDetail(reason: "连不上本机服务", detail: nil)
            case .invalidResponse:
                return ErrorDetail(reason: "本机服务回的内容看不懂", detail: nil)
            case .invalidRequest:
                return ErrorDetail(reason: "这次请求没发出去", detail: nil)
            case .streamAlreadyRunning, .unverifiedStreamStart:
                return ErrorDetail(reason: "出了点问题，暂时没法判断原因", detail: nil)
            }
        }
        if error is URLError {
            return ErrorDetail(reason: "连不上本机服务", detail: nil)
        }
        if error is DecodingError {
            return ErrorDetail(reason: "本机服务回的内容看不懂", detail: nil)
        }
        return ErrorDetail(reason: "出了点问题，暂时没法判断原因", detail: nil)
    }
    static func processingReason(_ code: String?, status: String? = nil) -> (label: String, text: String, rawCode: String)? {
        guard let code else { return nil }
        let cleaned = cleanCode(code)
        guard !cleaned.isEmpty else { return nil }
        let label = (status == "failed" || status == "limited") ? "原因" : "进展"
        let text: String
        switch code {
        case "TRIAGE_NOT_CONFIGURED": text = "还没设置怎么处理这类消息"
        case "NO_LISTENER": text = "没有监听这类消息的员工，已记在列表里"
        case "MULTIPLE_BOTS_OWNER_CONFIRMATION": text = "有多位员工可能负责，已放入列表等你分派"
        case "未配置分诊，已放入列表": text = "还没设置怎么分诊这类消息，已放入列表"
        case "ADMISSION_NOT_CONFIGURED": text = "还没设置准入规则，暂不自动派发"
        case "DELIVERY_NOT_STARTED": text = "还没能开始投递"
        case "REVIEW_REQUIRED": text = "需要你确认后再继续"
        case "PROCESSING_FAILED": text = "处理出错了"
        case "PROCESSING_INTERRUPTED": text = "处理到一半被打断了"
        case "RECOVERY_REQUIRED": text = "服务重启后没处理完"
        case "WAKE_LIMIT": text = "叫醒次数到上限了"
        case "RATE_LIMITED": text = "太频繁，稍后自动再处理"
        case "QUEUED": text = "在排队，轮到了就送过去"
        case "DELIVERED": text = "已经送到了"
        case "TRIAGE_RETRY_REQUESTED": text = "已经要求重新处理，在排队"
        case "DELIVERY_UNCONFIRMED":
            switch status {
            case "processing": text = "正在送，还没确认送到"
            case "failed": text = "没确认送到"
            default: text = "出了点问题，暂时没法判断原因"
            }
        case "等待未结清用量入账": text = "前面有一笔用量还没记上，记上后再送"
        case "等待处理结果不明的上一轮": text = "上一轮的结果还不明，弄清后再送"
        case "等待额度熔断处理": text = "额度到上限了，先停着"
        case "等待全局运行名额结算": text = "在等前面的活结算完，再送"
        default: text = "出了点问题，暂时没法判断原因"
        }
        return (label, text, cleaned)
    }
    static func actionStatus(_ action: AnpaiAPI.Action) -> (text: String, unrecognizedRaw: String?) {
        let raw = cleanCode(action.status)
        if action.effect == "external" {
            guard action.shadow && !action.executed else {
                return ("出了点问题，暂时没法判断原因", raw)
            }
            switch action.status {
            case "shadowed": return ("草稿（未发出）", nil)
            case "awaiting_decision": return ("等待决定", nil)
            case "denied": return ("已拒绝", nil)
            case "unknown": return ("结果不明", nil)
            default: return ("出了点问题，暂时没法判断原因", raw)
            }
        }
        guard action.effect == "local", !action.shadow else {
            return ("出了点问题，暂时没法判断原因", raw)
        }
        switch action.status {
        case "queued": return action.executed ? ("出了点问题，暂时没法判断原因", raw) : ("还没开始", nil)
        case "running": return action.executed ? ("进行中", nil) : ("出了点问题，暂时没法判断原因", raw)
        case "succeeded": return action.executed ? ("已完成", nil) : ("出了点问题，暂时没法判断原因", raw)
        case "failed": return action.executed ? ("失败", nil) : ("出了点问题，暂时没法判断原因", raw)
        case "awaiting_decision": return action.executed ? ("出了点问题，暂时没法判断原因", raw) : ("等待决定", nil)
        case "denied": return action.executed ? ("出了点问题，暂时没法判断原因", raw) : ("已拒绝", nil)
        case "unknown": return ("结果不明", nil)
        default: return ("出了点问题，暂时没法判断原因", raw)
        }
    }
    static func botName(for id: String, bots: [AnpaiAPI.Bot]) -> String? {
        guard let name = bots.first(where: { $0.id == id })?.name else { return nil }
        let cleaned = EventText.clean(name).trimmingCharacters(in: .whitespacesAndNewlines)
        return cleaned.isEmpty ? nil : cleaned
    }
    static func status(_ event: AnpaiAPI.Event, bots: [AnpaiAPI.Bot] = []) -> (String, String) {
        switch event.processing?.status {
        case "failed": return ("失败", "xmark.circle.fill")
        case "limited": return ("受限", "hand.raised.fill")
        default: break
        }
        if event.route == "ignore" { return ("已忽略", "minus.circle") }
        switch event.processing?.status {
        case "pending": return ("待处理", "clock")
        case "processing": return ("处理中", "arrow.triangle.2.circlepath")
        case "recovered":
            if let routeValue = event.route {
                return (route(routeValue, bots: bots, links: event.links), "checkmark.circle")
            }
            return ("已处理", "checkmark.circle")
        default:
            if let routeValue = event.route {
                return (route(routeValue, bots: bots, links: event.links), "arrow.branch")
            }
            return ("还没分", "circle")
        }
    }
    // 待 owner 确认：来源上下文与 thread 的映射；这里只显示契约中的 route 和显式 links。
    static func route(_ value: String?, bots: [AnpaiAPI.Bot] = [], links: [AnpaiAPI.Event.Link]? = nil) -> String {
        switch value {
        case "ignore": return "不用管"
        case "list": return "记下了"
        case "wake":
            let names = botNames(for: links, bots: bots)
            return names.isEmpty ? "叫醒了员工" : "叫醒了\(names.joined(separator: "、"))"
        case "escalate": return "交给你定"
        default: return "还没分"
        }
    }
    private static func botNames(for links: [AnpaiAPI.Event.Link]?, bots: [AnpaiAPI.Bot]) -> [String] {
        var seen: Set<String> = []
        var names: [String] = []
        for id in (links ?? []).compactMap(\.bot_id) {
            guard seen.insert(id).inserted, let name = botName(for: id, bots: bots) else { continue }
            names.append(name)
        }
        return names
    }
}

private extension Result where Failure == Error {
    init(catching operation: () async throws -> Success) async {
        do { self = .success(try await operation()) } catch { self = .failure(error) }
    }
}
