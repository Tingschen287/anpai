import Foundation
import Observation

/// Built-in plugins ship with the product and can be configured but never
/// removed. The window has no uninstall path for them in any state.
enum BundledPlugins {
    static let identifiers: Set<String> = ["graph", "schedule", "workspace"]
    static func contains(_ id: String) -> Bool { identifiers.contains(id) }
}

enum PluginPermissionDisplay {
    static func name(_ permission: String) -> String {
        switch permission {
        case "events.emit": return "发事件"
        case "tasks.project": return "同步活的状态"
        case "panels.update": return "更新面板"
        case "actions.invoke": return "执行动作"
        case "lifecycle.read": return "接收变化通知"
        default: return PanelDisplayText.display(permission)
        }
    }

    static func toggleHelp(_ permission: String, granted: Bool) -> String {
        granted ? "不再允许它\(name(permission))" : "允许它\(name(permission))"
    }
}

enum PluginServiceErrorText {
    static func code(_ raw: String) -> String {
        let cleaned = PanelDisplayText.display(raw)
        return cleaned == "内容无效或超出本机上限" ? cleaned : String(cleaned.prefix(64))
    }

    private static let unknownReason = "出了点问题，暂时没法判断原因"

    static func reason(status: Int, code: String) -> String {
        if status == 405 || code == "NOT_IMPLEMENTED" { return "这件事现在还做不了" }
        switch status {
        case 400, 422: return "提交的内容不对"
        case 401, 403: return "没被允许"
        case 404: return "找不到了，可能已经被删掉"
        case 409: return "和现在的状态对不上"
        case 429: return "太频繁了，过一会儿再试"
        case 500...: return "本机服务出错了"
        default: return unknownReason
        }
    }

    static func reason(_ error: any Error) -> String {
        switch error {
        case APIClientError.remote(let status, let code), APIClientError.remoteWithMessage(let status, let code, _):
            return reason(status: status, code: code)
        case APIClientError.invalidResponse: return "本机服务回的内容看不懂"
        case APIClientError.invalidRequest: return "这次请求没发出去"
        case APIClientError.invalidEndpoint, APIClientError.insecureToken: return "连不上本机服务"
        case is URLError: return "连不上本机服务"
        default: return unknownReason
        }
    }

    static func action(_ error: any Error) -> String {
        if case APIClientError.remote(let status, let rawCode) = error {
            return "没成功：\(reason(status: status, code: rawCode))（HTTP \(status) · \(code(rawCode))）"
        }
        return "没成功：\(reason(error))"
    }
}

struct PluginSettingsIssue: Equatable {
    let message: String
    let detail: String?

    init(_ message: String) {
        self.message = message
        detail = nil
    }

    init(_ error: any Error, read: Bool = false, message: String? = nil) {
        let reason = PluginServiceErrorText.reason(error)
        self.message = message ?? (read ? "读取失败。\(reason)。" : "保存失败。\(reason)。")
        if case APIClientError.remote(let status, let code) = error {
            detail = "HTTP \(status) · \(PluginServiceErrorText.code(code))"
        } else {
            detail = nil
        }
    }
}

/// One installed plugin as the service reports it. Every service-supplied
/// string is displayed through the single panel display exit; identifiers stay
/// raw so requests keep using them.
struct PluginSettingsEntry: Identifiable, Equatable, Sendable {
    let id: String
    let name: String
    let version: String
    let enabled: Bool
    let permissions: [String]
    let grants: [String]
    let revision: Int
    let runtimeState: String?
    let runtimeReason: String?

    init(_ plugin: AnpaiAPI.Plugin) {
        id = plugin.id
        name = plugin.name
        version = plugin.version
        enabled = plugin.enabled
        permissions = plugin.permissions
        grants = plugin.grants
        revision = plugin.revision
        runtimeState = plugin.runtime?.state
        runtimeReason = plugin.runtime?.reason
    }

    var bundled: Bool { BundledPlugins.contains(id) }
    /// Only a plugin that did not ship with the product may be removed.
    var canUninstall: Bool { !bundled }
    var isSyntheticSource: Bool { id == "dingtalk" }

    var displayName: String {
        switch id {
        case "graph": return "项目"
        case "schedule": return "定时"
        case "workspace": return "工作空间"
        case "dingtalk": return "钉钉测试来源（合成数据）"
        default: return PanelDisplayText.display(name.isEmpty ? id : name)
        }
    }
    var displayVersion: String { PanelDisplayText.display(version) }
    var displayGrants: [String] { grants.map(PluginPermissionDisplay.name) }
    var displayPermissions: [String] { permissions.map(PluginPermissionDisplay.name) }

    var runtimeLabel: String {
        switch runtimeState {
        case "running": "运行中"
        case "disconnected": "未连接"
        case "crashed": "已崩溃"
        case "timed_out": "无响应"
        case "quarantined": "已隔离"
        default: "未就绪"
        }
    }

    var displayRuntime: String {
        guard let reason = runtimeReason, !reason.isEmpty else { return runtimeLabel }
        return runtimeLabel + " · " + PanelDisplayText.display(reason)
    }
}

/// A pending change for one plugin. It is never written anywhere until the
/// operator saves it, and it is discarded whole only on cancel or save.
struct PluginSettingsDraft: Equatable, Sendable {
    var enabled: Bool
    var grants: [String]
    var baseRevision: Int

    var grantsSorted: [String] { grants.sorted() }
}

enum SchedulePlanFrequency: String, Equatable, Sendable { case daily, weekly, custom }

struct SchedulePlanForm: Equatable, Sendable {
    var frequency: SchedulePlanFrequency
    var weekday: Int
    var hour: Int
    var minute: Int

    static func parse(_ schedule: String) -> SchedulePlanForm {
        var form = SchedulePlanForm(frequency: .custom, weekday: 1, hour: 8, minute: 0)
        let fields = schedule.split(whereSeparator: \.isWhitespace)
        guard fields.count == 5, let minute = Int(fields[0]), let hour = Int(fields[1]),
              (0...59).contains(minute), (0...23).contains(hour) else { return form }
        form.minute = minute
        form.hour = hour
        guard fields[2] == "*", fields[3] == "*" else { return form }
        if fields[4] == "*" {
            form.frequency = .daily
        } else if let weekday = Int(fields[4]), (0...7).contains(weekday) {
            form.frequency = .weekly
            form.weekday = weekday % 7
        }
        return form
    }

    var generatedSchedule: String {
        switch frequency {
        case .daily: return "\(minute) \(hour) * * *"
        case .weekly: return "\(minute) \(hour) * * \(weekday)"
        case .custom: return ""
        }
    }

    var timeText: String { String(format: "%02d:%02d", hour, minute) }
    var weekdayText: String { ["日", "一", "二", "三", "四", "五", "六"][weekday] }
}

enum SchedulePlanPresentation {
    static func kind(_ raw: String) -> String {
        switch raw {
        case "daily": return "日常事件"
        case "weekly": return "复盘"
        case "health": return "检查工作空间"
        case "pull": return "补拉事件"
        default: return PanelDisplayText.display(raw)
        }
    }

    static func detail(_ raw: String) -> String? {
        switch raw {
        case "daily": return "到点记一条事件。它的去向在「事件」页能看到。"
        case "weekly": return "把攒下还没定的新知识整理成一张卡，放进「要你定」。"
        case "health": return "到点检查一次，有问题才放一张卡进「要你定」。"
        case "pull": return "和日常事件一样，只是事件上标的是「补拉」。"
        default: return nil
        }
    }

    static func schedule(_ raw: String) -> String {
        let form = SchedulePlanForm.parse(raw)
        switch form.frequency {
        case .daily: return "每天 \(form.timeText)"
        case .weekly: return "每周\(form.weekdayText) \(form.timeText)"
        case .custom: return PanelDisplayText.display(raw)
        }
    }
}

/// A decoded schedule plan. The service owns the revision and confirmation
/// watermark; the window never invents either.
struct SchedulePlanEntry: Codable, Equatable, Identifiable, Sendable {
    let id: String
    let kind: String
    let schedule: String
    let timezone: String
    let revision: Int
    let last_confirmed_nominal_utc: String?

    var displayKind: String { SchedulePlanPresentation.kind(kind) }
    var displaySchedule: String { SchedulePlanPresentation.schedule(schedule) }
    var displayTimezone: String { PanelDisplayText.display(timezone) }
    var displayScheduleAndTimezone: String { displaySchedule + "（" + displayTimezone + "）" }

    func scheduleLabel(localTimezone: String = TimeZone.current.identifier) -> String {
        timezone == localTimezone ? displaySchedule : displayScheduleAndTimezone
    }

    var displayConfirmedLabel: String {
        guard let displayConfirmed else {
            return last_confirmed_nominal_utc == nil ? "尚未运行" : "上次运行时间读不到"
        }
        // A catch-up run reports its scheduled slot, not the actual start time.
        return "上次运行：\(displayConfirmed)（计划时间）"
    }
    var displayConfirmed: String? {
        guard let raw = last_confirmed_nominal_utc else { return nil }
        guard let date = ISO8601DateFormatter().date(from: raw) else { return nil }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "zh_CN")
        let planZone = TimeZone(identifier: timezone)
        formatter.timeZone = planZone ?? .current
        formatter.dateFormat = "M月d日 HH:mm"
        let text = formatter.string(from: date)
        return planZone == nil ? text + "（本机时间）" : text
    }
}

enum SchedulePlanValidationField: Equatable, Sendable { case id, kind, schedule, timezone }

/// A plan form. New plans are created through `POST /v1/plugins/schedule/plans`.
/// `edit` loads a saved plan read-only; `reschedule` loads it so its time can be
/// changed through `PATCH /v1/plugins/schedule/plans/{id}` under its revision.
struct SchedulePlanDraft: Equatable, Sendable {
    enum Mode: Equatable, Sendable { case create, edit, reschedule }
    var mode: Mode
    var id: String
    var kind: String
    var schedule: String
    var timezone: String
    var baseRevision: Int?
    var form: SchedulePlanForm

    init(mode: Mode, id: String, kind: String, schedule: String, timezone: String, baseRevision: Int?) {
        self.mode = mode
        self.id = id
        self.kind = kind
        self.schedule = schedule
        self.timezone = timezone
        self.baseRevision = baseRevision
        form = SchedulePlanForm.parse(schedule)
    }

    var displayID: String { mode == .create ? id : PanelDisplayText.display(id) }
    var displayTimezone: String { PanelDisplayText.display(timezone) }

    static let kinds = ["daily", "weekly", "health", "pull"]

    var validationIssue: SchedulePlanValidationField? {
        if !Self.validID(id) { return .id }
        if !Self.kinds.contains(kind) { return .kind }
        let fields = schedule.split(whereSeparator: \.isWhitespace)
        if fields.count != 5 || fields.contains(where: { $0.isEmpty }) { return .schedule }
        return timezoneValidationMessage == nil ? nil : .timezone
    }

    /// The service validates the same fields; this only stops obvious bad
    /// writes before they leave the window.
    var validationMessage: String? {
        switch validationIssue {
        case .id: return "计划 ID 只能包含字母、数字、点、下划线和连字符"
        case .kind: return "计划类别无效"
        case .schedule: return "要写五段，例如 0 8 * * *"
        case .timezone: return timezoneValidationMessage
        case nil: return nil
        }
    }

    /// Match the service's explicit IANA names, including aliases. Foundation
    /// also accepts invented GMT offsets, so check the installed zone files
    /// with case-sensitive component names before allowing the write.
    var timezoneValidationMessage: String? {
        let error = "需要有效的 IANA 时区"
        let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_+-")
        let components = timezone.split(separator: "/", omittingEmptySubsequences: false)
        guard !timezone.isEmpty, timezone.utf8.count <= 128,
              timezone != "localtime", timezone != "posixrules",
              !timezone.hasPrefix("right/"), !timezone.hasPrefix("posix/"),
              components.allSatisfy({ !$0.isEmpty && $0.unicodeScalars.allSatisfy(allowed.contains) }),
              TimeZone(identifier: timezone) != nil else { return error }
        var path = "/usr/share/zoneinfo"
        for component in components {
            guard let entries = try? FileManager.default.contentsOfDirectory(atPath: path),
                  entries.contains(String(component)) else { return error }
            path += "/" + component
        }
        return nil
    }

    private static func validID(_ value: String) -> Bool {
        guard let first = value.utf8.first, value.utf8.count <= 64 else { return false }
        let allowed = CharacterSet(charactersIn: "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._-")
        guard let scalar = UnicodeScalar(Int(first)), allowed.contains(scalar),
              value.unicodeScalars.allSatisfy({ allowed.contains($0) }) else { return false }
        return true
    }
}

/// The only writer for plugin and schedule settings. Server snapshots are
/// re-read on connection, independently of uncommitted user drafts.
@MainActor
@Observable
final class PluginSettingsModel {
    private struct PluginBody: Encodable, Sendable { let enabled: Bool; let grants: [String] }
    private struct PendingPluginWrite: Sendable {
        let draft: PluginSettingsDraft
        let body: PluginBody
        let key: String
    }
    private struct PlanBody: Encodable, Sendable {
        let id: String; let kind: String; let schedule: String; let timezone: String
    }
    /// The body of a saved plan's change: the id is the path, the revision is If-Match.
    private struct PlanUpdateBody: Encodable, Sendable {
        let kind: String; let schedule: String; let timezone: String
    }
    private enum PlanWrite: Sendable {
        case create(PlanBody)
        case update(id: String, body: PlanUpdateBody)
    }
    private struct PendingPlanWrite: Sendable {
        let draft: SchedulePlanDraft
        let write: PlanWrite
        let key: String
    }

    private enum PlanDestination {
        case create
        case saved(id: String, mode: SchedulePlanDraft.Mode)
    }

    private let client: APIClient
    private var pendingPlugins: [String: PendingPluginWrite] = [:]
    private var pendingPlan: PendingPlanWrite?
    private var pendingPlanSwitch: PlanDestination?
    private var reloadAgain = false
    private var snapshotGeneration = 0
    private(set) var plugins: [PluginSettingsEntry] = []
    var settingsPlugins: [PluginSettingsEntry] { plugins.filter { !$0.isSyntheticSource } }
    var diagnosticPlugins: [PluginSettingsEntry] { plugins.filter(\.isSyntheticSource) }
    private(set) var plans: [SchedulePlanEntry] = []
    private(set) var drafts: [String: PluginSettingsDraft] = [:]
    private(set) var conflicts: [String: PluginSettingsIssue] = [:]
    private(set) var busy: Set<String> = []
    private(set) var loading = false
    private(set) var loadIssue: PluginSettingsIssue?
    var loadFailure: String? { loadIssue?.message }
    private(set) var planDraft: SchedulePlanDraft?
    private(set) var planMoreExpanded = false
    private(set) var planIssue: PluginSettingsIssue?
    var planMessage: String? { planIssue?.message }
    private(set) var planValidationIssue: SchedulePlanValidationField?
    private(set) var planConflict = false
    private(set) var scheduleSaving = false
    private(set) var savingPluginChanges = false
    var showsPlanSwitchAlert: Bool { pendingPlanSwitch != nil }
    var planAwaitingConfirmation: Bool { pendingPlan != nil }

    /// Distribution sync and health repair are not ready in M4. The window
    /// must not call them, so the model refuses before any request is built.
    enum UnavailableModule: String, Sendable {
        case distribution = "分发同步"
        case healthRepair = "体检修复"
    }

    init(client: APIClient) { self.client = client }

    static func local() -> PluginSettingsModel {
        let configuration = LocalServiceConfiguration(resources: Bundle.main.resourceURL ?? Bundle.main.bundleURL)
        return PluginSettingsModel(client: try! APIClient(baseURL: configuration.endpoint,
                                                          tokenFile: configuration.tokenFile))
    }

    func entry(_ id: String) -> PluginSettingsEntry? { plugins.first { $0.id == id } }

    /// A draft is shown only while it is unsaved; once saved or cancelled the
    /// service value is the only truth.
    func draft(for id: String) -> PluginSettingsDraft? { drafts[id] }

    func grantIsEnabled(_ id: String, _ grant: String) -> Bool {
        (drafts[id]?.grants ?? entry(id)?.grants ?? []).contains(grant)
    }

    /// The settings sheet owns this task. APIStream's existing connected event
    /// covers the first connection and every reconnect without polling.
    func observeWhileOpen() async {
        let (connections, continuation) = AsyncStream<Void>.makeStream(bufferingPolicy: .bufferingNewest(1))
        let stream = APIStream(client: client)
        let watcher = Task {
            defer { continuation.finish() }
            while !Task.isCancelled {
                do {
                    try await stream.run(onConnected: { _ = continuation.yield(()) }) { _, _ in }
                } catch is CancellationError {
                    return
                } catch {
                    try? await Task.sleep(for: .seconds(1))
                }
            }
        }
        defer { watcher.cancel(); continuation.finish() }
        await reload()
        for await _ in connections {
            guard !Task.isCancelled else { return }
            await reload()
        }
    }

    func isDirty(_ id: String) -> Bool {
        guard let draft = drafts[id] else { return false }
        guard let entry = entry(id) else { return true }
        return pendingPlugins[id] != nil || conflicts[id] != nil || draft.baseRevision != entry.revision
            || draft.enabled != entry.enabled || draft.grantsSorted != entry.grants.sorted()
    }

    func conflict(_ id: String) -> String? { conflicts[id]?.message }
    func saveTitle(for id: String) -> String { pendingPlugins[id] == nil ? "保存" : "再试一次" }
    var planSaveTitle: String { pendingPlan == nil ? "保存计划" : "再试一次" }

    var dirtyPluginIDs: [String] {
        let installed = plugins.map(\.id)
        let missing = Set(drafts.keys).subtracting(installed).sorted()
        return (installed + missing).filter { isDirty($0) }
    }

    var pluginSaveTitle: String {
        dirtyPluginIDs.contains(where: { pendingPlugins[$0] != nil }) ? "再试一次" : "保存改动"
    }

    func savePluginChanges() async {
        guard !savingPluginChanges, busy.isEmpty else { return }
        savingPluginChanges = true
        defer { savingPluginChanges = false }
        for id in dirtyPluginIDs {
            if Task.isCancelled { break }
            await save(id)
        }
    }

    @discardableResult
    func discardPluginChanges() -> Bool {
        guard !savingPluginChanges, busy.isEmpty else { return false }
        for id in dirtyPluginIDs { discard(id) }
        return true
    }

    var hasUnsavedPlanChanges: Bool {
        if pendingPlan != nil { return true }
        guard let draft = planDraft, draft.mode != .edit else { return false }
        if draft.mode == .create { return true }
        guard let saved = plans.first(where: { $0.id == draft.id }) else { return true }
        return draft.kind != saved.kind || draft.schedule != saved.schedule || draft.timezone != saved.timezone
    }
    var hasUnsavedChanges: Bool { !dirtyPluginIDs.isEmpty || hasUnsavedPlanChanges }

    func discardUnsavedChanges() -> Bool {
        guard !scheduleSaving, discardPluginChanges() else { return false }
        cancelPlanDraft()
        return !hasUnsavedChanges
    }

    /// Re-read installed plugins and plans. Called on open and after a service
    /// restart or reconnect; unsaved drafts and their original revisions stay.
    func reload() async {
        if loading { reloadAgain = true; return }
        loading = true
        defer { loading = false }
        repeat {
            reloadAgain = false
            let generation = snapshotGeneration
            do {
                var page = try await client.get(["v1", "plugins"],
                                            query: ["limit": "100"], as: AnpaiAPI.Page<AnpaiAPI.Plugin>.self)
                var all = page.items
                while let after = page.next_after, all.count < 500 {
                    page = try await client.get(["v1", "plugins"], query: ["limit": "100", "after": String(after)],
                                            as: AnpaiAPI.Page<AnpaiAPI.Plugin>.self)
                    all += page.items
                }
                let newPlans = try await all.contains(where: { $0.id == "schedule" }) ? loadPlans() : []
                try Task.checkCancellation()
                guard generation == snapshotGeneration else { reloadAgain = true; continue }
                plugins = all.map(PluginSettingsEntry.init)
                plans = newPlans
                loadIssue = nil
            } catch is CancellationError {
                return
            } catch {
                loadIssue = PluginSettingsIssue(error, read: true)
            }
        } while reloadAgain && !Task.isCancelled
    }

    private func loadPlans() async throws -> [SchedulePlanEntry] {
        var page = try await client.get(["v1", "plugins", "schedule", "plans"],
                                        query: ["limit": "100"], as: AnpaiAPI.Page<SchedulePlanEntry>.self)
        var all = page.items
        while let after = page.next_after, all.count < 500 {
            page = try await client.get(["v1", "plugins", "schedule", "plans"],
                                        query: ["limit": "100", "after": String(after)],
                                        as: AnpaiAPI.Page<SchedulePlanEntry>.self)
            all += page.items
        }
        return all
    }

    func setEnabled(_ id: String, _ value: Bool) {
        guard !busy.contains(id), let entry = entry(id) else { return }
        let draft = drafts[id] ?? PluginSettingsDraft(enabled: entry.enabled, grants: entry.grants,
                                                      baseRevision: entry.revision)
        drafts[id] = PluginSettingsDraft(enabled: value, grants: draft.grants,
                                         baseRevision: draft.baseRevision)
        if pendingPlugins[id] == nil { conflicts[id] = nil }
    }

    /// Only a permission the plugin declared can be granted. An undeclared
    /// name is ignored; the save body is filtered the same way.
    func toggleGrant(_ id: String, _ grant: String) {
        guard !busy.contains(id), let entry = entry(id), entry.permissions.contains(grant) else { return }
        var draft = drafts[id] ?? PluginSettingsDraft(enabled: entry.enabled, grants: entry.grants,
                                                      baseRevision: entry.revision)
        if let index = draft.grants.firstIndex(of: grant) {
            draft.grants.remove(at: index)
        } else {
            draft.grants.append(grant)
        }
        drafts[id] = draft
        if pendingPlugins[id] == nil { conflicts[id] = nil }
    }

    /// Cancel sends no request and leaves the service value untouched.
    func discard(_ id: String) {
        guard !busy.contains(id) else { return }
        drafts[id] = nil
        conflicts[id] = nil
        pendingPlugins[id] = nil
    }

    func save(_ id: String) async {
        guard let draft = drafts[id], !busy.contains(id) else { return }
        let pending: PendingPluginWrite
        if let existing = pendingPlugins[id] {
            pending = existing
        } else {
            guard let entry = entry(id) else {
                conflicts[id] = PluginSettingsIssue("这个插件找不到了，改动还留着。")
                return
            }
            let grants = draft.grants.filter(entry.permissions.contains).sorted()
            if draft.baseRevision == entry.revision && draft.enabled == entry.enabled && grants == entry.grants.sorted() {
                discard(id)
                return
            }
            pending = PendingPluginWrite(draft: draft, body: PluginBody(enabled: draft.enabled, grants: grants),
                                         key: UUID().uuidString)
            pendingPlugins[id] = pending
        }
        busy.insert(id)
        defer { busy.remove(id) }
        do {
            let updated = try await client.write(["v1", "plugins", id], method: .patch,
                                                 body: pending.body, key: pending.key,
                                                 version: pending.draft.baseRevision,
                                                 as: AnpaiAPI.Plugin.self)
            if let index = plugins.firstIndex(where: { $0.id == id }), plugins[index].revision <= updated.revision {
                plugins[index] = PluginSettingsEntry(updated)
            }
            snapshotGeneration += 1
            pendingPlugins[id] = nil
            if drafts[id] == pending.draft {
                drafts[id] = nil
            } else if var later = drafts[id], later.baseRevision == pending.draft.baseRevision,
                      entry(id)?.revision == updated.revision {
                // The later edit was made on top of this exact confirmed write.
                later.baseRevision = updated.revision
                drafts[id] = later
            }
            conflicts[id] = nil
        } catch APIClientError.remote(let status, let code) where status == 409 {
            // Keep the user's unsaved input and say what happened. The next
            // read is explicit; a conflict never silently overwrites either side.
            pendingPlugins[id] = nil
            conflicts[id] = PluginSettingsIssue(APIClientError.remote(status: status, code: code),
                                               message: "设置在别处改过，你的改动还留着。")
        } catch APIClientError.remote(let status, let code) where (400..<500).contains(status) && status != 408 && status != 429 {
            pendingPlugins[id] = nil
            conflicts[id] = PluginSettingsIssue(APIClientError.remote(status: status, code: code))
        } catch {
            conflicts[id] = PluginSettingsIssue(error, message: "没确认保存。可以再试一次。")
        }
    }

    // MARK: - Schedule plans

    func planWarning(for draft: SchedulePlanDraft) -> String? {
        guard let schedule = entry("schedule"), schedule.enabled, schedule.grants.contains("events.emit") else {
            return "定时插件还没开，计划到点不会跑"
        }
        if draft.kind == "health" {
            guard let workspace = entry("workspace"), workspace.enabled,
                  workspace.grants.contains("actions.invoke") else {
                return "工作空间插件还没开，到点不会检查"
            }
        }
        return nil
    }

    func startNewPlan() {
        openPlan(.create)
    }

    /// Loading a saved plan into the form is local only: `edit` is the read-only
    /// view and saving it sends nothing. `beginPlanReschedule` is the form that
    /// changes a saved plan.
    func beginPlanEdit(_ id: String) {
        openPlan(.saved(id: id, mode: .edit))
    }

    /// Load a saved plan so its time can be changed and saved under the
    /// revision it was loaded from. The id and kind stay as saved.
    func beginPlanReschedule(_ id: String) {
        openPlan(.saved(id: id, mode: .reschedule))
    }

    func cancelPlanSwitch() {
        pendingPlanSwitch = nil
    }

    func discardAndSwitchPlan() {
        guard let destination = pendingPlanSwitch else { return }
        pendingPlanSwitch = nil
        openPlan(destination, discardingChanges: true)
    }

    private func openPlan(_ destination: PlanDestination, discardingChanges: Bool = false) {
        guard !scheduleSaving, pendingPlan == nil else { return }
        if !discardingChanges && (hasUnsavedPlanChanges || planConflict) {
            pendingPlanSwitch = destination
            return
        }

        // Resolve the target again after confirmation in case a reload changed it.
        switch destination {
        case .create:
            planDraft = SchedulePlanDraft(mode: .create,
                                          id: "plan-" + UUID().uuidString.prefix(8).lowercased(),
                                          kind: "daily", schedule: "5 0 * * *",
                                          timezone: TimeZone.current.identifier, baseRevision: nil)
        case let .saved(id, mode):
            guard let plan = plans.first(where: { $0.id == id }) else { return }
            planDraft = SchedulePlanDraft(mode: mode, id: plan.id, kind: plan.kind,
                                          schedule: PanelDisplayText.display(plan.schedule),
                                          timezone: PanelDisplayText.display(plan.timezone),
                                          baseRevision: plan.revision)
        }
        planMoreExpanded = planDraft?.form.frequency == .custom
        planIssue = nil
        planValidationIssue = nil
        planConflict = false
    }

    /// Cancel the plan form without a request.
    func cancelPlanDraft() {
        guard !scheduleSaving else { return }
        pendingPlanSwitch = nil
        planDraft = nil
        planMoreExpanded = false
        pendingPlan = nil
        planIssue = nil
        planValidationIssue = nil
        planConflict = false
    }

    func updatePlanDraft(id: String? = nil, kind: String? = nil,
                         schedule: String? = nil, timezone: String? = nil) {
        guard !scheduleSaving, var draft = planDraft else { return }
        if let id { draft.id = id }
        if let kind { draft.kind = kind }
        if let schedule {
            draft.schedule = schedule
            draft.form = SchedulePlanForm.parse(schedule)
        }
        if let timezone { draft.timezone = timezone }
        planDraft = draft
        if pendingPlan == nil {
            planIssue = nil
            planValidationIssue = nil
        }
        planConflict = false
    }

    func setPlanMoreExpanded(_ expanded: Bool) {
        planMoreExpanded = expanded
    }

    func useSimplePlanSchedule() {
        guard let draft = planDraft, draft.form.frequency == .custom else { return }
        let parsed = SchedulePlanForm.parse(draft.schedule)
        if parsed.frequency == .weekly {
            updatePlanSchedule(frequency: .weekly, weekday: parsed.weekday)
        } else {
            updatePlanSchedule(frequency: .daily)
        }
    }

    func updatePlanSchedule(frequency: SchedulePlanFrequency? = nil, weekday: Int? = nil, time: Date? = nil) {
        guard !scheduleSaving, var draft = planDraft else { return }
        if let frequency {
            draft.form.frequency = frequency
            planMoreExpanded = frequency == .custom
        }
        if let weekday, (0...6).contains(weekday) { draft.form.weekday = weekday }
        if let time {
            let components = Calendar.current.dateComponents([.hour, .minute], from: time)
            draft.form.hour = components.hour ?? draft.form.hour
            draft.form.minute = components.minute ?? draft.form.minute
        }
        if draft.form.frequency != .custom { draft.schedule = draft.form.generatedSchedule }
        planDraft = draft
        if pendingPlan == nil {
            planIssue = nil
            planValidationIssue = nil
        }
        planConflict = false
    }

    func updateCustomPlanSchedule(_ schedule: String) {
        guard !scheduleSaving, var draft = planDraft else { return }
        let parsed = SchedulePlanForm.parse(schedule)
        draft.schedule = schedule
        draft.form.frequency = .custom
        draft.form.hour = parsed.hour
        draft.form.minute = parsed.minute
        planMoreExpanded = true
        planDraft = draft
        if pendingPlan == nil {
            planIssue = nil
            planValidationIssue = nil
        }
        planConflict = false
    }

    func savePlan() async {
        guard let draft = planDraft, !scheduleSaving else { return }
        // The read-only view of a saved plan never writes; it has no pending write either.
        guard draft.mode != .edit else { return }
        let pending: PendingPlanWrite
        if let existing = pendingPlan {
            pending = existing
        } else {
            if let invalid = draft.validationMessage {
                planIssue = PluginSettingsIssue(PanelDisplayText.display(invalid))
                planValidationIssue = draft.validationIssue
                planConflict = false
                return
            }
            let write: PlanWrite
            switch draft.mode {
            case .create:
                write = .create(PlanBody(id: draft.id, kind: draft.kind,
                                         schedule: draft.schedule, timezone: draft.timezone))
            case .reschedule:
                // A saved plan is changed under the revision it was loaded from.
                guard draft.baseRevision != nil else { return }
                write = .update(id: draft.id, body: PlanUpdateBody(kind: draft.kind, schedule: draft.schedule,
                                                                   timezone: draft.timezone))
            case .edit:
                return
            }
            pending = PendingPlanWrite(draft: draft, write: write, key: UUID().uuidString)
            pendingPlan = pending
        }
        scheduleSaving = true
        defer { scheduleSaving = false }
        do {
            let saved: SchedulePlanEntry
            switch pending.write {
            case .create(let body):
                saved = try await client.write(["v1", "plugins", "schedule", "plans"],
                                               body: body, key: pending.key, as: SchedulePlanEntry.self)
            case .update(let id, let body):
                saved = try await client.write(["v1", "plugins", "schedule", "plans", id], method: .patch,
                                               body: body, key: pending.key,
                                               version: pending.draft.baseRevision, as: SchedulePlanEntry.self)
            }
            if let index = plans.firstIndex(where: { $0.id == saved.id }) {
                if plans[index].revision <= saved.revision { plans[index] = saved }
            } else {
                plans.append(saved)
            }
            plans.sort { $0.id < $1.id }
            snapshotGeneration += 1
            pendingPlan = nil
            if planDraft == pending.draft { planDraft = nil }
            planIssue = nil
            planValidationIssue = nil
            planConflict = false
        } catch APIClientError.remote(let status, let code) where status == 409 {
            pendingPlan = nil
            planConflict = true
            planValidationIssue = nil
            planIssue = PluginSettingsIssue(APIClientError.remote(status: status, code: code),
                                            message: "计划在别处改过，你填的还留着。")
        } catch APIClientError.remote(let status, let code) where (400..<500).contains(status) && status != 408 && status != 429 {
            pendingPlan = nil
            planConflict = false
            planValidationIssue = nil
            planIssue = PluginSettingsIssue(APIClientError.remote(status: status, code: code))
        } catch {
            planConflict = false
            planValidationIssue = nil
            planIssue = PluginSettingsIssue(error, message: "没确认保存。可以再试一次。")
        }
    }

    /// The M4 settings window has no action for these modules until they are
    /// ready. Refusing here keeps a disabled control from reaching the network.
    func run(_ module: UnavailableModule) -> Bool { false }
}
