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
/// operator saves it, and it is discarded whole on cancel or reload.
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
/// The service contract currently has no update or delete operation, so a
/// saved plan is read-only here; `edit` only loads it for display.
struct SchedulePlanDraft: Equatable, Sendable {
    enum Mode: Equatable, Sendable { case create, edit }
    var mode: Mode
    var id: String
    var kind: String
    var schedule: String
    var timezone: String
    var baseRevision: Int?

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
        if timezone.isEmpty || timezone == "localtime" || timezone == "posixrules"
            || timezone.hasPrefix("right/") || timezone.hasPrefix("posix/") {
            return "需要显式 IANA 时区"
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

/// The only writer for plugin and schedule settings. Reads always replace the
/// window's state from the service; no value is cached across a reconnect.
@MainActor
@Observable
final class PluginSettingsModel {
    private let client: APIClient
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

    func isDirty(_ id: String) -> Bool {
        guard let draft = drafts[id], let entry = entry(id) else { return false }
        return draft.enabled != entry.enabled || draft.grantsSorted != entry.grants.sorted()
    }

    func conflict(_ id: String) -> String? { conflicts[id] }

    /// Re-read installed plugins and plans. Called on open and after a service
    /// restart or reconnect; unsaved drafts are dropped rather than trusted.
    func reload() async {
        loading = true
        defer { loading = false }
        do {
            var page = try await client.get(["v1", "plugins"],
                                            query: ["limit": "100"], as: AnpaiAPI.Page<AnpaiAPI.Plugin>.self)
            var all = page.items
            while let after = page.next_after, all.count < 500 {
                page = try await client.get(["v1", "plugins"], query: ["limit": "100", "after": String(after)],
                                            as: AnpaiAPI.Page<AnpaiAPI.Plugin>.self)
                all += page.items
            }
            plugins = all.map(PluginSettingsEntry.init)
            drafts = [:]
            conflicts = [:]
            loadFailure = nil
            if all.contains(where: { $0.id == "schedule" }) {
                plans = try await loadPlans()
            } else {
                plans = []
            }
        } catch {
            plugins = []
            plans = []
            drafts = [:]
            loadFailure = Self.message(error)
        }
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
        guard let entry = entry(id) else { return }
        let draft = drafts[id] ?? PluginSettingsDraft(enabled: entry.enabled, grants: entry.grants,
                                                      baseRevision: entry.revision)
        drafts[id] = PluginSettingsDraft(enabled: value, grants: draft.grants,
                                         baseRevision: draft.baseRevision)
        conflicts[id] = nil
    }

    /// Only a permission the plugin declared can be granted. An undeclared
    /// name is ignored; the save body is filtered the same way.
    func toggleGrant(_ id: String, _ grant: String) {
        guard let entry = entry(id), entry.permissions.contains(grant) else { return }
        var draft = drafts[id] ?? PluginSettingsDraft(enabled: entry.enabled, grants: entry.grants,
                                                      baseRevision: entry.revision)
        if let index = draft.grants.firstIndex(of: grant) {
            draft.grants.remove(at: index)
        } else {
            draft.grants.append(grant)
        }
        drafts[id] = draft
        conflicts[id] = nil
    }

    /// Cancel sends no request and leaves the service value untouched.
    func discard(_ id: String) {
        drafts[id] = nil
        conflicts[id] = nil
    }

    func save(_ id: String) async {
        guard let entry = entry(id), let draft = drafts[id], !busy.contains(id) else { return }
        let grants = draft.grants.filter(entry.permissions.contains).sorted()
        if draft.enabled == entry.enabled && grants == entry.grants.sorted() {
            // Nothing changed: cancel rather than write.
            discard(id)
            return
        }
        struct Body: Encodable, Sendable { let enabled: Bool; let grants: [String] }
        busy.insert(id)
        defer { busy.remove(id) }
        do {
            let updated = try await client.write(["v1", "plugins", id], method: .patch,
                                                 body: Body(enabled: draft.enabled, grants: grants),
                                                 key: UUID().uuidString, version: draft.baseRevision,
                                                 as: AnpaiAPI.Plugin.self)
            if let index = plugins.firstIndex(where: { $0.id == id }) {
                plugins[index] = PluginSettingsEntry(updated)
            }
            drafts[id] = nil
            conflicts[id] = nil
        } catch APIClientError.remote(let status, let code) where status == 409 {
            // Keep the user's unsaved input and say what happened. The next
            // read is explicit; a conflict never silently overwrites either side.
            conflicts[id] = PanelDisplayText.display(
                "服务端已更新（HTTP 409 · \(code)），你的改动已保留")
        } catch {
            conflicts[id] = Self.message(error)
        }
    }

    // MARK: - Schedule plans

    func startNewPlan() {
        planDraft = SchedulePlanDraft(mode: .create,
                                      id: "plan-" + UUID().uuidString.prefix(8).lowercased(),
                                      kind: "daily", schedule: "5 0 * * *",
                                      timezone: "Asia/Taipei", baseRevision: nil)
        planMessage = nil
        planConflict = false
    }

    /// Loading a saved plan into the form is local only. The service contract
    /// has no plan update operation, so the UI marks saving an existing plan
    /// unavailable instead of inventing a route.
    func beginPlanEdit(_ id: String) {
        guard let plan = plans.first(where: { $0.id == id }) else { return }
        planDraft = SchedulePlanDraft(mode: .edit, id: plan.id, kind: plan.kind,
                                      schedule: PanelDisplayText.display(plan.schedule),
                                      timezone: PanelDisplayText.display(plan.timezone),
                                      baseRevision: plan.revision)
        planMessage = "服务暂未提供计划修改接口；可取消后新建计划"
        planConflict = false
    }

    /// Cancel the plan form without a request.
    func cancelPlanDraft() {
        planDraft = nil
        planMessage = nil
        planConflict = false
    }

    func updatePlanDraft(id: String? = nil, kind: String? = nil,
                         schedule: String? = nil, timezone: String? = nil) {
        guard var draft = planDraft else { return }
        if let id { draft.id = id }
        if let kind { draft.kind = kind }
        if let schedule { draft.schedule = schedule }
        if let timezone { draft.timezone = timezone }
        planDraft = draft
        planMessage = nil
        planConflict = false
    }

    func savePlan() async {
        guard let draft = planDraft, !scheduleSaving else { return }
        guard draft.mode == .create else {
            planMessage = PanelDisplayText.display("服务暂未提供计划修改接口")
            planConflict = true
            return
        }
        if let invalid = draft.validationMessage {
            planMessage = PanelDisplayText.display(invalid)
            planConflict = false
            return
        }
        struct Body: Encodable, Sendable {
            let id: String; let kind: String; let schedule: String; let timezone: String
        }
        scheduleSaving = true
        defer { scheduleSaving = false }
        do {
            let saved = try await client.write(["v1", "plugins", "schedule", "plans"], method: .post,
                                               body: Body(id: draft.id, kind: draft.kind,
                                                          schedule: draft.schedule, timezone: draft.timezone),
                                               key: UUID().uuidString, as: SchedulePlanEntry.self)
            plans.removeAll { $0.id == saved.id }
            plans.append(saved)
            plans.sort { $0.id < $1.id }
            planDraft = nil
            planMessage = nil
            planConflict = false
        } catch APIClientError.remote(let status, let code) where status == 409 {
            planConflict = true
            planMessage = PanelDisplayText.display("服务端冲突（HTTP 409 · \(code)），表单已保留")
        } catch {
            planConflict = false
            planMessage = Self.message(error)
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
