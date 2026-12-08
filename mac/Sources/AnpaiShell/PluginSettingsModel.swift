import Foundation
import Observation

/// Built-in plugins ship with the product and can be configured but never
/// removed. The window has no uninstall path for them in any state.
enum BundledPlugins {
    static let identifiers: Set<String> = ["graph", "schedule"]
    static func contains(_ id: String) -> Bool { identifiers.contains(id) }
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

    var displayName: String { PanelDisplayText.display(name.isEmpty ? id : name) }
    var displayVersion: String { PanelDisplayText.display(version) }
    var displayGrants: [String] { grants.map(PanelDisplayText.display) }
    var displayPermissions: [String] { permissions.map(PanelDisplayText.display) }

    var displayRuntime: String {
        let label: String
        switch runtimeState {
        case "running": label = "运行中"
        case "disconnected": label = "未连接"
        case "crashed": label = "已崩溃"
        case "timed_out": label = "无响应"
        case "quarantined": label = "已隔离"
        default: label = "未就绪"
        }
        guard let reason = runtimeReason, !reason.isEmpty else { return label }
        return label + " · " + PanelDisplayText.display(reason)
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

/// A decoded schedule plan. The service owns the revision and confirmation
/// watermark; the window never invents either.
struct SchedulePlanEntry: Codable, Equatable, Identifiable, Sendable {
    let id: String
    let kind: String
    let schedule: String
    let timezone: String
    let revision: Int
    let last_confirmed_nominal_utc: String?

    var displayKind: String { PanelDisplayText.display(kind) }
    var displaySchedule: String { PanelDisplayText.display(schedule) }
    var displayTimezone: String { PanelDisplayText.display(timezone) }
    var displayConfirmed: String? { last_confirmed_nominal_utc.map(PanelDisplayText.display) }
}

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

    var displayID: String { mode == .create ? id : PanelDisplayText.display(id) }

    static let kinds = ["daily", "weekly", "health", "pull"]

    /// The service validates the same fields; this only stops obvious bad
    /// writes before they leave the window.
    var validationMessage: String? {
        if !Self.validID(id) { return "计划 ID 只能包含字母、数字、点、下划线和连字符" }
        if !Self.kinds.contains(kind) { return "计划类别无效" }
        let fields = schedule.split(whereSeparator: \.isWhitespace)
        if fields.count != 5 || fields.contains(where: { $0.isEmpty }) {
            return "定时表达式需要五段"
        }
        return timezoneValidationMessage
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

    private let client: APIClient
    private var pendingPlugins: [String: PendingPluginWrite] = [:]
    private var pendingPlan: PendingPlanWrite?
    private var reloadAgain = false
    private var snapshotGeneration = 0
    private(set) var plugins: [PluginSettingsEntry] = []
    private(set) var plans: [SchedulePlanEntry] = []
    private(set) var drafts: [String: PluginSettingsDraft] = [:]
    private(set) var conflicts: [String: String] = [:]
    private(set) var busy: Set<String> = []
    private(set) var loading = false
    private(set) var loadFailure: String?
    private(set) var planDraft: SchedulePlanDraft?
    private(set) var planMessage: String?
    private(set) var planConflict = false
    private(set) var scheduleSaving = false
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

    func conflict(_ id: String) -> String? { conflicts[id] }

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
                loadFailure = nil
            } catch is CancellationError {
                return
            } catch {
                loadFailure = Self.message(error)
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
            guard let entry = entry(id) else { return }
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
            conflicts[id] = PanelDisplayText.display(
                "服务端已更新（HTTP 409 · \(code)），你的改动已保留")
        } catch APIClientError.remote(let status, let code) where (400..<500).contains(status) && status != 408 && status != 429 {
            pendingPlugins[id] = nil
            conflicts[id] = Self.message(APIClientError.remote(status: status, code: code))
        } catch {
            conflicts[id] = "上次保存结果待确认，再次保存会先确认原改动"
        }
    }

    // MARK: - Schedule plans

    func startNewPlan() {
        guard !scheduleSaving, pendingPlan == nil else { return }
        planDraft = SchedulePlanDraft(mode: .create,
                                      id: "plan-" + UUID().uuidString.prefix(8).lowercased(),
                                      kind: "daily", schedule: "5 0 * * *",
                                      timezone: "Asia/Taipei", baseRevision: nil)
        planMessage = nil
        planConflict = false
    }

    /// Loading a saved plan into the form is local only: `edit` is the read-only
    /// view and saving it sends nothing. `beginPlanReschedule` is the form that
    /// changes a saved plan.
    func beginPlanEdit(_ id: String) {
        guard !scheduleSaving, pendingPlan == nil, let plan = plans.first(where: { $0.id == id }) else { return }
        planDraft = SchedulePlanDraft(mode: .edit, id: plan.id, kind: plan.kind,
                                      schedule: PanelDisplayText.display(plan.schedule),
                                      timezone: PanelDisplayText.display(plan.timezone),
                                      baseRevision: plan.revision)
        planMessage = nil
        planConflict = false
    }

    /// Load a saved plan so its time can be changed and saved under the
    /// revision it was loaded from. The id and kind stay as saved.
    func beginPlanReschedule(_ id: String) {
        guard !scheduleSaving, pendingPlan == nil, let plan = plans.first(where: { $0.id == id }) else { return }
        planDraft = SchedulePlanDraft(mode: .reschedule, id: plan.id, kind: plan.kind,
                                      schedule: PanelDisplayText.display(plan.schedule),
                                      timezone: PanelDisplayText.display(plan.timezone),
                                      baseRevision: plan.revision)
        planMessage = nil
        planConflict = false
    }

    /// Cancel the plan form without a request.
    func cancelPlanDraft() {
        guard !scheduleSaving else { return }
        planDraft = nil
        pendingPlan = nil
        planMessage = nil
        planConflict = false
    }

    func updatePlanDraft(id: String? = nil, kind: String? = nil,
                         schedule: String? = nil, timezone: String? = nil) {
        guard !scheduleSaving, var draft = planDraft else { return }
        if let id { draft.id = id }
        if let kind { draft.kind = kind }
        if let schedule { draft.schedule = schedule }
        if let timezone { draft.timezone = timezone }
        planDraft = draft
        if pendingPlan == nil { planMessage = nil }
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
                planMessage = PanelDisplayText.display(invalid)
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
            plans.removeAll { $0.id == saved.id }
            plans.append(saved)
            plans.sort { $0.id < $1.id }
            snapshotGeneration += 1
            pendingPlan = nil
            if planDraft == pending.draft { planDraft = nil }
            planMessage = nil
            planConflict = false
        } catch APIClientError.remote(let status, let code) where status == 409 {
            pendingPlan = nil
            planConflict = true
            planMessage = PanelDisplayText.display("服务端冲突（HTTP 409 · \(code)），表单已保留")
        } catch APIClientError.remote(let status, let code) where (400..<500).contains(status) && status != 408 && status != 429 {
            pendingPlan = nil
            planConflict = false
            planMessage = Self.message(APIClientError.remote(status: status, code: code))
        } catch {
            planConflict = false
            planMessage = "上次保存结果待确认，再次保存会先确认原计划"
        }
    }

    /// The M4 settings window has no action for these modules until they are
    /// ready. Refusing here keeps a disabled control from reaching the network.
    func run(_ module: UnavailableModule) -> Bool { false }

    private static func message(_ error: any Error) -> String {
        let text: String
        switch error {
        case APIClientError.remote(let status, let code):
            text = "服务拒绝 · HTTP \(status) · \(PanelDisplayText.display(code))"
        case APIClientError.invalidResponse:
            text = "服务响应无效"
        case APIClientError.invalidRequest:
            text = "设置请求无效"
        case APIClientError.invalidEndpoint, APIClientError.insecureToken:
            text = "本地服务不可用"
        default:
            text = "设置读取失败"
        }
        return PanelDisplayText.display(text)
    }
}
