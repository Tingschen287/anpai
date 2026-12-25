import AppKit
import Foundation
import Observation
import SwiftUI

enum WorkspacePath {
    static func relative(_ text: String, workspace: URL = root()) -> String? {
        let raw = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !raw.isEmpty, !raw.contains("\\") else { return nil }
        let home = FileManager.default.homeDirectoryForCurrentUser
        let expanded = raw == "~" ? home.path : (raw.hasPrefix("~/") ? home.appendingPathComponent(String(raw.dropFirst(2))).path : raw)
        let root = workspace.standardizedFileURL.path
        let path: String
        if expanded.hasPrefix("/") {
            let full = URL(fileURLWithPath: expanded).standardizedFileURL.path
            guard full == root || full.hasPrefix(root + "/") else { return nil }
            path = full == root ? "." : String(full.dropFirst(root.count + 1))
        } else { path = expanded }
        guard !path.split(separator: "/", omittingEmptySubsequences: false).contains("..") else { return nil }
        return path
    }
    static func root() -> URL {
        let value = ProcessInfo.processInfo.environment["ANPAI_WORKSPACE"]
        return value.flatMap { $0.isEmpty ? nil : URL(fileURLWithPath: $0, isDirectory: true) }
            ?? FileManager.default.homeDirectoryForCurrentUser
    }
    static func displayPickedDirectory(_ directory: URL, workspace: URL = root()) -> String {
        let selected = directory.resolvingSymlinksInPath()
        let resolvedWorkspace = workspace.resolvingSymlinksInPath()
        guard let relative = relative(selected.path, workspace: resolvedWorkspace) else { return selected.path }
        return display(relative, workspace: workspace)
    }

    static func display(_ path: String, workspace: URL = root()) -> String {
        if path.hasPrefix("/") || path.hasPrefix("~") { return path }
        let url = workspace.appendingPathComponent(path).standardizedFileURL
        let home = FileManager.default.homeDirectoryForCurrentUser.standardizedFileURL.path
        if url.path == home { return "~" }
        if url.path.hasPrefix(home + "/") { return "~/" + url.path.dropFirst(home.count + 1) }
        return url.path
    }
}

enum EffortLevel: String, CaseIterable {
    case low, medium, high, xhigh, max
    /// Stored values stay low…max (contracts/README.md); only the label is Chinese.
    var label: String {
        switch self {
        case .low: "低"
        case .medium: "中"
        case .high: "高"
        case .xhigh: "更高"
        case .max: "最高"
        }
    }
}

/// What one connector's read-only catalog answered with the last time it was read.
struct ConnectorCatalog: Equatable {
    var models: [AnpaiAPI.ConnectorModel] = []
    /// The connector's own upper bound of thinking levels; nil when the service said nothing.
    var efforts: [String]?
    var error: String?
    /// The last read failed, so what is shown is the list from before.
    var stale = false
    var loaded = false
}

/// One row of the model picker: the id exactly as the service spelled it, and where it comes from.
struct ModelChoice: Identifiable, Equatable {
    enum Origin: Equatable { case current, history, suggested, configured, bundled }

    let id: String
    let origin: Origin

    var sourceLabel: String {
        switch origin {
        case .current: "当前值"
        case .history, .suggested: "常用"
        case .configured: "本机已配置"
        case .bundled: "CLI 自带"
        }
    }
}

struct ModelSection: Identifiable, Equatable {
    let id: String
    let title: String
    let models: [ModelChoice]
}

/// How the picker groups and filters what a connector offers. Pure, so every rule can be checked without
/// a window: one spelling per id, the first slash splits a provider group, and the value already chosen
/// stays visible even when the catalog no longer lists it.
enum ModelCatalog {
    static let commonTitle = "常用 / 推荐"
    static let othersTitle = "其他模型"
    static let currentTitle = "当前模型"

    /// A few safe defaults, one per connector that publishes no catalog of its own.
    static func suggestions(for cli: String) -> [String] {
        switch cli {
        case "claude-code": ["sonnet"]
        case "acp": ["kimi-code/kimi-for-coding"]
        case "grok": ["grok-4.7"]
        default: []
        }
    }

    /// The group heading for a provider prefix. Known prefixes keep their own spelling.
    static func providerTitle(_ prefix: String) -> String {
        switch prefix.lowercased() {
        case "jwipc": "JWIPC"
        case "opencode": "OpenCode"
        case "opencode-go", "opencode go": "OpenCode Go"
        default:
            prefix.split(separator: "-").map { $0.prefix(1).uppercased() + $0.dropFirst() }.joined(separator: " ")
        }
    }

    static func matches(_ id: String, query: String) -> Bool {
        let wanted = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !wanted.isEmpty else { return true }
        let provider = id.split(separator: "/", maxSplits: 1).first.map(String.init) ?? id
        return id.lowercased().contains(wanted) || providerTitle(provider).lowercased().contains(wanted)
    }

    static func sections(current: String, query: String, cli: String,
                         history: [String], catalog: ConnectorCatalog?) -> [ModelSection] {
        var seen = Set<String>()
        var sections: [ModelSection] = []

        var common: [ModelChoice] = []
        for id in history where seen.insert(id).inserted && matches(id, query: query) {
            common.append(ModelChoice(id: id, origin: .history))
        }
        for id in suggestions(for: cli) where seen.insert(id).inserted && matches(id, query: query) {
            common.append(ModelChoice(id: id, origin: .suggested))
        }

        var groups: [String: [ModelChoice]] = [:]
        var others: [ModelChoice] = []
        for model in catalog?.models ?? [] where seen.insert(model.id).inserted && matches(model.id, query: query) {
            let choice = ModelChoice(id: model.id, origin: model.source == "bundled" ? .bundled : .configured)
            if let slash = model.id.firstIndex(of: "/") {
                groups[String(model.id[model.id.startIndex..<slash]), default: []].append(choice)
            } else {
                others.append(choice)
            }
        }

        if !common.isEmpty { sections.append(ModelSection(id: "common", title: commonTitle, models: common)) }
        for prefix in groups.keys.sorted(by: { providerTitle($0) < providerTitle($1) }) {
            sections.append(ModelSection(id: "provider:" + prefix, title: providerTitle(prefix),
                                         models: groups[prefix]!.sorted { $0.id < $1.id }))
        }
        if !others.isEmpty {
            sections.append(ModelSection(id: "others", title: othersTitle, models: others.sorted { $0.id < $1.id }))
        }

        let picked = current.trimmingCharacters(in: .whitespacesAndNewlines)
        if !picked.isEmpty, !seen.contains(picked), matches(picked, query: query) {
            sections.insert(ModelSection(id: "current", title: currentTitle,
                                         models: [ModelChoice(id: picked, origin: .current)]), at: 0)
        }
        return sections
    }
}

/// Which thinking levels this connector and this model prove, and in which order the track shows them.
struct EffortSupport: Equatable {
    let levels: [String]
    /// The catalog proved these levels for this exact combination.
    let proven: Bool

    static let known = ["default", "low", "medium", "high", "xhigh", "max"]

    static func orderedLevels(_ values: [String]) -> [String] {
        var seen = Set<String>()
        let ranked = known.filter { values.contains($0) }
        return (ranked + values.filter { !known.contains($0) }).filter { seen.insert($0).inserted }
    }

    /// The intersection of what the connector can pass and what the model is known to accept. A model
    /// without levels says nothing, so the connector's own list stands; a model with an empty list has
    /// nothing proven, and the connector's list is shown as unconfirmed rather than as an empty track.
    static func resolve(connector: [String]?, model: [String]?) -> EffortSupport {
        guard let connector, !connector.isEmpty else {
            return EffortSupport(levels: EffortLevel.allCases.map { $0.rawValue }, proven: false)
        }
        let ordered = orderedLevels(connector)
        guard let model else { return EffortSupport(levels: ordered, proven: true) }
        let allowed = Set(model)
        let intersection = ordered.filter { allowed.contains($0) }
        return EffortSupport(levels: intersection.isEmpty ? ordered : intersection, proven: !intersection.isEmpty)
    }

    /// What a brand new row starts from, when the catalog proves a level for it.
    static func recommended(_ levels: [String]) -> String? {
        levels.contains("high") ? "high" : levels.first
    }

    static func label(_ value: String) -> String {
        if value == "default" { return "默认" }
        return EffortLevel(rawValue: value)?.label ?? DisplayText.clean(value)
    }
}

@MainActor @Observable
final class BotEditorModel {
    enum Field: Hashable { case name, studio, brief, executors, cli(UUID), model(UUID), effort(UUID) }
    enum CloseDisposition { case dismiss, confirmDiscard, blocked }
    enum ArchiveDisposition: Equatable { case perform, confirmDiscard, blocked }

    struct ExecutorRow: Identifiable {
        var id = UUID()
        var cli: String
        var model: String
        var effort: String
        var source: AnpaiAPI.Executor? = nil
        var reasoning: AnpaiAPI.Reasoning? {
            guard let source, cli == source.cli, model == source.model else { return nil }
            return source.reasoning
        }
    }
    private struct Draft: Equatable {
        let name: String
        let avatar: String
        let role: String
        let studio: String
        let brief: String
        let executors: [[String]]
    }
    private static let defaultCLI = "claude-code"
    private var baseline: Draft?
    private struct Pending {
        let input: AnpaiAPI.BotInput, key: String, botID: String?, version: Int?
    }
    private struct ConnectorList: Decodable, Sendable {
        let items: [AnpaiAPI.Connector]
    }
    private struct BotList: Decodable, Sendable {
        let items: [AnpaiAPI.Bot]
    }
    let client: APIClient
    private(set) var original: AnpaiAPI.Bot?
    var name: String
    var avatar: String
    var role: String
    var studio: String
    var brief: String
    var executors: [ExecutorRow]
    /// One message for what no single box owns (service outcomes). Box-level hints come from `problems`.
    var error: String?
    var errorDetail: String?
    var busy = false
    /// True only while 保存 is on its way; `busy` also covers 载入最新.
    private(set) var saving = false
    /// The service says someone else changed this employee first.
    var conflict = false
    private(set) var connectors: [AnpaiAPI.Connector] = []
    private(set) var connectorsLoaded = false
    /// What each connector's catalog last answered, keyed by connector id.
    private(set) var catalogs: [String: ConnectorCatalog] = [:]
    private(set) var catalogLoading: Set<String> = []
    /// Rows whose executor or model the person changed and whose stored level the new combination does
    /// not prove: the old value stays in the draft and the row asks for a level.
    private(set) var effortNeedsChoice: Set<UUID> = []
    private var catalogTickets: [UUID: Int] = [:]
    private var catalogClock = 0
    private var existingBots: [AnpaiAPI.Bot] = []
    /// Hints stay hidden until the first press of 保存.
    private(set) var submitted = false
    var leftExecutorBoxes: Set<UUID> = []
    private(set) var focusRequest: Field?
    private(set) var focusTick = 0
    private var rowNotice: (row: UUID, cli: String, text: String)?
    /// The service named a particular executor row; its sentence is shown under that row, not at the bottom.
    var errorShownInRow: Bool { rowNotice != nil }
    /// Same as mainline: kept in memory, and the sheet cannot be closed while it is set.
    private var pending: Pending?
    var retryAvailable: Bool { pending != nil }

    init(client: APIClient, bot: AnpaiAPI.Bot?, defaultRole: String = "supervisor") {
        self.client = client; original = bot
        name = bot?.name ?? ""; avatar = bot?.avatar ?? BotAvatarStyle.defaultAvatar
        role = bot?.type ?? defaultRole
        studio = bot.map { WorkspacePath.display($0.studio) } ?? "~/ai"
        brief = bot?.brief ?? ""
        executors = bot?.executors.map { ExecutorRow(cli: $0.cli, model: $0.model, effort: $0.effort, source: $0) }
            ?? [ExecutorRow(cli: Self.defaultCLI, model: "sonnet", effort: "high")]
        baseline = draft
    }

    func applySaved(_ bot: AnpaiAPI.Bot) {
        original = bot
        name = bot.name
        avatar = bot.avatar
        role = bot.type
        brief = bot.brief
        studio = WorkspacePath.display(bot.studio)
        executors = bot.executors.map { ExecutorRow(cli: $0.cli, model: $0.model, effort: $0.effort, source: $0) }
        baseline = draft
        submitted = false
        leftExecutorBoxes = []
        rowNotice = nil
        error = nil
        errorDetail = nil
        conflict = false
    }

    func discardChanges() {
        guard let bot = original else { return }
        applySaved(bot)
    }

    var selectedAvatarPair: (shape: AvatarShape, tint: AvatarStyle.Tint)? {
        BotAvatarStyle.parseExplicit(avatar)
    }

    func selectAvatarAuto() {
        avatar = BotAvatarStyle.defaultAvatar
    }

    func selectAvatarShape(_ shape: AvatarShape) {
        guard AvatarShape.staff.contains(shape) else { return }
        let tint = selectedAvatarPair?.tint ?? resolvedDefaultTint
        avatar = BotAvatarStyle.token(shape: shape, tint: tint)
    }

    func selectAvatarTint(_ tint: AvatarStyle.Tint) {
        let shape = selectedAvatarPair?.shape ?? resolvedDefaultShape
        avatar = BotAvatarStyle.token(shape: shape, tint: tint)
    }

    private var resolvedDefaultStyle: AvatarStyle {
        AvatarStyle.staff(id: original?.id ?? (Self.trimmed(name).isEmpty ? "preview" : Self.trimmed(name)))
    }

    private var resolvedDefaultShape: AvatarShape {
        let candidate = resolvedDefaultStyle.shape
        return AvatarShape.staff.contains(candidate) ? candidate : .circle
    }

    private var resolvedDefaultTint: AvatarStyle.Tint {
        AvatarStyle.Tint.allCases.first { $0.hex == resolvedDefaultStyle.fill } ?? .violet
    }

    // MARK: choices

    func load() async {
        async let list = try? client.get(["v1", "connectors"], as: ConnectorList.self)
        async let bots = try? client.get(["v1", "bots"], as: BotList.self)
        let (loadedList, loadedBots) = await (list, bots)
        if let loadedBots { existingBots = loadedBots.items }
        if let loadedList {
            connectors = loadedList.items
            connectorsLoaded = true
            selectAvailableDefault()
        }
    }

    private func selectAvailableDefault() {
        guard original == nil, !submitted, closeDisposition == .dismiss else { return }
        let available = executorChoices.filter(\.available)
        guard !available.contains(where: { $0.id == Self.defaultCLI }),
              let alternative = available.first,
              let first = executors.first, first.cli == Self.defaultCLI else { return }
        executors[0].cli = alternative.id
        executors[0].model = modelChoices(for: alternative.id).first ?? ""
        baseline = draft
    }

    struct ExecutorChoice: Identifiable {
        let id: String
        let title: String
        let available: Bool
    }
    var executorChoices: [ExecutorChoice] {
        connectors.map { connector in
            if let reason = connector.unavailable_reason {
                return ExecutorChoice(id: connector.id, title: "\(DisplayText.clean(connector.id))（\(Self.unavailableDetail(reason))）", available: false)
            }
            return ExecutorChoice(id: connector.id, title: DisplayText.clean(connector.id), available: true)
        }
    }
    /// Models other employees already use with this executor, most used first. Nothing is hard-coded: model names change.
    func modelChoices(for cli: String) -> [String] {
        let wanted = cli.trimmingCharacters(in: .whitespacesAndNewlines)
        var counts: [String: Int] = [:]
        for executor in existingBots.flatMap(\.executors) where executor.cli == wanted && !executor.model.isEmpty {
            counts[executor.model, default: 0] += 1
        }
        return counts.sorted { $0.value != $1.value ? $0.value > $1.value : $0.key < $1.key }.map(\.key)
    }

    // MARK: model catalog

    /// Reads one connector's catalog for one row. A late answer for a row that has since changed its
    /// connector is dropped, so a slow read never overwrites what the person is looking at now.
    func loadCatalog(row id: UUID, refresh: Bool = false) async {
        guard let row = executors.first(where: { $0.id == id }) else { return }
        let cli = Self.trimmed(row.cli)
        guard !cli.isEmpty else { return }
        catalogClock += 1
        let ticket = catalogClock
        catalogTickets[id] = ticket
        catalogLoading.insert(cli)
        defer { catalogLoading.remove(cli) }
        do {
            let items = try await client.connectorsCatalog(refresh: refresh)
            guard catalogTickets[id] == ticket,
                  let now = executors.first(where: { $0.id == id }), Self.trimmed(now.cli) == cli else { return }
            applyCatalog(items, cli: cli, refresh: refresh)
        } catch {
            guard catalogTickets[id] == ticket else { return }
            markCatalogStale(cli)
        }
    }

    func loadCatalogs() async {
        for row in executors { await loadCatalog(row: row.id) }
    }

    private func applyCatalog(_ items: [AnpaiAPI.Connector], cli: String, refresh: Bool) {
        guard let item = items.first(where: { $0.id == cli }) else { markCatalogStale(cli); return }
        let models = item.catalogModels ?? []
        if refresh, let previous = catalogs[cli], previous.loaded, !previous.models.isEmpty,
           item.model_discovery_error != nil || models.isEmpty {
            catalogs[cli] = ConnectorCatalog(models: previous.models, efforts: previous.efforts,
                                              error: item.model_discovery_error, stale: true, loaded: true)
            return
        }
        catalogs[cli] = ConnectorCatalog(models: models, efforts: item.supported_efforts,
                                         error: item.model_discovery_error, stale: false, loaded: true)
    }

    private func markCatalogStale(_ cli: String) {
        guard var previous = catalogs[cli], previous.loaded, !previous.models.isEmpty else { return }
        previous.stale = true
        catalogs[cli] = previous
    }

    func catalog(for row: ExecutorRow) -> ConnectorCatalog? { catalogs[Self.trimmed(row.cli)] }

    func isLoadingCatalog(for row: ExecutorRow) -> Bool { catalogLoading.contains(Self.trimmed(row.cli)) }

    func modelSections(row id: UUID, query: String) -> [ModelSection] {
        guard let row = executors.first(where: { $0.id == id }) else { return [] }
        let cli = Self.trimmed(row.cli)
        return ModelCatalog.sections(current: row.model, query: query, cli: cli,
                                     history: modelChoices(for: row.cli), catalog: catalogs[cli])
    }

    // MARK: thinking levels

    func effortSupport(for row: ExecutorRow) -> EffortSupport {
        let catalog = catalogs[Self.trimmed(row.cli)]
        let model = catalog?.models.first { $0.id == row.model }?.supported_efforts
        return EffortSupport.resolve(connector: catalog?.efforts, model: model)
    }

    /// The sentence under the level control. Nothing here blocks a save: a level the new combination
    /// does not prove is kept exactly as it is.
    func effortNotice(for row: ExecutorRow) -> String? {
        let value = Self.trimmed(row.effort)
        guard !value.isEmpty else { return nil }
        let support = effortSupport(for: row)
        if support.levels.contains(value) { return nil }
        if let stored = unlistedEffort(row) { return "现在是 \(stored)，选一档会换掉它" }
        guard support.proven else { return nil }
        if effortNeedsChoice.contains(row.id) {
            let names = support.levels.map(EffortSupport.label).joined(separator: "、")
            return "这个组合没有证实 \(EffortSupport.label(value))，请从 \(names) 里选一档；没选之前仍按原样保存"
        }
        return "这个组合没有证实 \(EffortSupport.label(value)) 这一档，仍按原样保存"
    }

    func chooseEffort(_ value: String, row id: UUID) {
        guard let index = executors.firstIndex(where: { $0.id == id }) else { return }
        executors[index].effort = value
        effortNeedsChoice.remove(id)
    }

    /// Picks a model for one row. The level stays when the new combination proves it, and is left as it
    /// is with a request to choose one when it does not.
    func chooseModel(_ model: String, row id: UUID) {
        guard let index = executors.firstIndex(where: { $0.id == id }) else { return }
        executors[index].model = model
        noteCombination(row: id)
    }

    func chooseExecutor(_ cli: String, row id: UUID) {
        guard let index = executors.firstIndex(where: { $0.id == id }) else { return }
        executors[index].cli = cli
        noteCombination(row: id)
        prefillEffort(row: id)
    }

    func noteCombination(row id: UUID) {
        guard let row = executors.first(where: { $0.id == id }) else { return }
        let support = effortSupport(for: row)
        let value = Self.trimmed(row.effort)
        if support.proven, !value.isEmpty, !support.levels.contains(value) { effortNeedsChoice.insert(id) }
        else { effortNeedsChoice.remove(id) }
    }

    /// A row that has never been saved may start from the level this combination proves.
    func prefillEffort(row id: UUID) {
        guard let index = executors.firstIndex(where: { $0.id == id }), executors[index].source == nil else { return }
        let support = effortSupport(for: executors[index])
        guard support.proven, let level = EffortSupport.recommended(support.levels) else { return }
        executors[index].effort = level
        effortNeedsChoice.remove(id)
    }

    var roleTitle: String {
        switch role {
        case "supervisor": "主管"
        case "worker": "执行员"
        case "reviewer": "验收员"
        default: DisplayText.clean(role)
        }
    }

    // MARK: validation

    private static func trimmed(_ text: String) -> String { text.trimmingCharacters(in: .whitespacesAndNewlines) }
    /// Box-level hints. Computed from the current form, so a hint disappears as soon as its box is right.
    var problems: [Field: String] {
        var result: [Field: String] = [:]
        if submitted {
            if Self.trimmed(name).isEmpty { result[.name] = "起个名字" }
            if Self.trimmed(brief).isEmpty { result[.brief] = "写几句这位员工负责什么" }
            if Self.trimmed(studio).isEmpty { result[.studio] = "选一个工作目录" }
            else if WorkspacePath.relative(studio) == nil { result[.studio] = "工作目录要在工作空间里面" }
            if executors.isEmpty { result[.executors] = "至少加一个执行者" }
        }
        for row in executors {
            let cli = Self.trimmed(row.cli)
            if cli.isEmpty {
                if submitted { result[.cli(row.id)] = "选一个执行者" }
            } else if (submitted || leftExecutorBoxes.contains(row.id)), connectorsLoaded, !connectors.contains(where: { $0.id == cli }) {
                result[.cli(row.id)] = "执行者 \(DisplayText.clean(cli)) 未注册"
            } else if let notice = rowNotice, notice.row == row.id, notice.cli == row.cli {
                result[.cli(row.id)] = notice.text
            }
            if submitted {
                if Self.trimmed(row.model).isEmpty { result[.model(row.id)] = "填一个模型" }
                if Self.trimmed(row.effort).isEmpty { result[.effort(row.id)] = "选一档思考程度" }
            }
        }
        return result
    }
    private var firstProblem: Field? {
        let found = problems
        let order: [Field] = [.name, .studio, .brief, .executors]
            + executors.flatMap { [Field.cli($0.id), .model($0.id), .effort($0.id)] }
        return order.first { found[$0] != nil }
    }
    /// Stored value outside the five levels: nothing is selected and the form says what is stored.
    func unlistedEffort(_ row: ExecutorRow) -> String? {
        let value = Self.trimmed(row.effort)
        return value.isEmpty || EffortLevel(rawValue: value) != nil ? nil : DisplayText.clean(value)
    }
    private var draft: Draft {
        Draft(name: Self.trimmed(name), avatar: avatar, role: role, studio: WorkspacePath.relative(studio) ?? Self.trimmed(studio),
              brief: Self.trimmed(brief),
              executors: executors.map { [Self.trimmed($0.cli), Self.trimmed($0.model), Self.trimmed($0.effort)] })
    }

    var isDirty: Bool { draft != baseline }

    var closeDisposition: CloseDisposition {
        if busy || retryAvailable { return .blocked }
        return isDirty ? .confirmDiscard : .dismiss
    }

    var canOfferSupervisorArchive: Bool {
        guard let original else { return false }
        return BotAvatarStyle.supervisorTypes.contains(original.type)
            && BotAvatarStyle.supervisorTypes.contains(role)
    }

    var archiveDisposition: ArchiveDisposition {
        if busy || retryAvailable { return .blocked }
        return isDirty ? .confirmDiscard : .perform
    }

    func moveExecutor(_ id: UUID, by offset: Int) {
        guard let index = executors.firstIndex(where: { $0.id == id }),
              executors.indices.contains(index + offset) else { return }
        executors.swapAt(index, index + offset)
    }

    func removeExecutor(_ id: UUID) {
        guard executors.count > 1, let index = executors.firstIndex(where: { $0.id == id }) else { return }
        executors.remove(at: index)
        leftExecutorBoxes.remove(id)
    }

    // MARK: saving

    func save() async -> AnpaiAPI.Bot? {
        guard !busy else { return nil }
        if pending == nil {
            submitted = true
            error = nil; errorDetail = nil; conflict = false; rowNotice = nil
            if let first = firstProblem {
                focusRequest = first; focusTick += 1
                return nil
            }
            let directory = WorkspacePath.relative(studio) ?? studio
            let values = executors.map { AnpaiAPI.Executor(cli: Self.trimmed($0.cli), model: Self.trimmed($0.model), effort: Self.trimmed($0.effort), reasoning: $0.reasoning) }
            let input = AnpaiAPI.BotInput(name: Self.trimmed(name), avatar: avatar, type: role,
                                         mode: original?.mode ?? (role == "supervisor" ? "resident" : "oneshot"), executors: values,
                                         studio: directory, brief: Self.trimmed(brief),
                                         listen: original?.listen ?? .init(version: 1, rules: []), trust: original?.trust ?? "owner")
            pending = Pending(input: input, key: UUID().uuidString, botID: original?.id, version: original?.version)
        }
        guard let request = pending else { return nil }
        busy = true; saving = true
        defer { busy = false; saving = false }
        do {
            let bot = try await client.write(request.botID.map { ["v1", "bots", $0] } ?? ["v1", "bots"],
                method: request.botID == nil ? .post : .put, body: request.input, key: request.key,
                version: request.version, as: AnpaiAPI.Bot.self)
            pending = nil; error = nil; errorDetail = nil; conflict = false; return bot
        } catch let failure as APIClientError {
            if case .remote(let status, _) = failure, (400..<500).contains(status) || status == 501 {
                pending = nil
                let detail = EventModel.errorDetail(failure)
                errorDetail = detail.detail
                if status == 409, let problem = await connectorProblem(request.input.executors) {
                    error = problem.text
                    if executors.indices.contains(problem.index) {
                        let row = executors[problem.index]
                        rowNotice = (row.id, row.cli, problem.text)
                    }
                } else if status == 409, request.botID != nil {
                    error = "刚被别处改过"; conflict = true
                } else {
                    error = "没保存上：\(detail.reason)"
                }
            } else { error = "没确认保存" }
        } catch { self.error = "没确认保存" }
        return nil
    }

    /// Loads what is stored now, dropping this form's edits.
    func loadLatest() async {
        guard let id = original?.id, !busy else { return }
        busy = true; defer { busy = false }
        do {
            let bot = try await client.get(["v1", "bots", id], as: AnpaiAPI.Bot.self)
            original = bot
            name = bot.name; avatar = bot.avatar; role = bot.type; brief = bot.brief; studio = WorkspacePath.display(bot.studio)
            executors = bot.executors.map { ExecutorRow(cli: $0.cli, model: $0.model, effort: $0.effort, source: $0) }
            baseline = draft
            submitted = false; leftExecutorBoxes = []; rowNotice = nil
            error = nil; errorDetail = nil; conflict = false
        } catch {
            let detail = EventModel.errorDetail(error)
            self.error = "没读出来：\(detail.reason)"; errorDetail = detail.detail
        }
    }

    static func unavailableDetail(_ reason: String) -> String {
        switch reason {
        case let value where value.hasSuffix("CLI executable not found or not executable"): "找不到可执行的 CLI"
        case let value where value.hasSuffix("CLI --version timed out"): "CLI 探测超时"
        case let value where value.contains("CLI --version exited with status "): "CLI 探测异常退出"
        case let value where value.hasSuffix("CLI --version produced no version output"): "CLI 未返回版本信息"
        case let value where value.hasSuffix("CLI --version could not start"): "CLI 无法启动"
        default: "CLI 探测失败"
        }
    }

    private func connectorProblem(_ executors: [AnpaiAPI.Executor]) async -> (index: Int, text: String)? {
        guard let list = try? await client.get(["v1", "connectors"], as: ConnectorList.self) else { return nil }
        for (index, executor) in executors.enumerated() {
            let cli = DisplayText.clean(executor.cli)
            guard let connector = list.items.first(where: { $0.id == executor.cli }) else {
                return (index, "执行者 \(cli) 未注册")
            }
            if let reason = connector.unavailable_reason {
                return (index, "执行者 \(cli) 不可用：\(Self.unavailableDetail(reason))")
            }
        }
        return nil
    }
}

/// The model layer: a title with a refresh button, a search box that takes the keyboard at once, the
/// models grouped by where they come from, and the way to type an id by hand. Choosing only changes this
/// row's draft; nothing is saved, no session starts and no model is called.
struct ModelPickerContent: View {
    let editor: BotEditorModel
    let rowID: UUID
    let index: Int
    let onPick: (String) -> Void
    let onClose: () -> Void
    @State private var query = ""
    @State private var highlight = 0
    @FocusState private var searching: Bool
    @Environment(\.colorScheme) private var scheme

    private var row: BotEditorModel.ExecutorRow? { editor.executors.first { $0.id == rowID } }
    private var sections: [ModelSection] { editor.modelSections(row: rowID, query: query) }
    private var flat: [ModelChoice] { sections.flatMap { $0.models } }
    private var typed: String { query.trimmingCharacters(in: .whitespacesAndNewlines) }
    private var typedIsID: Bool { AnpaiAPI.ConnectorModel.isValidID(typed) }
    private var loading: Bool { row.map { editor.isLoadingCatalog(for: $0) } ?? false }

    var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: Space.xs) {
            HStack(spacing: Space.xs) {
                Text("选择模型").font(.system(size: Metrics.chatBody, weight: .semibold))
                Spacer(minLength: Space.xs)
                Button { Task { await editor.loadCatalog(row: rowID, refresh: true) } } label: {
                    ZStack {
                        Image(systemName: "arrow.clockwise").font(.system(size: 12, weight: .medium))
                            .opacity(loading ? 0 : 1)
                        if loading { ProgressView().controlSize(.small) }
                    }
                    .frame(width: Metrics.headerControl, height: Metrics.headerControl)
                }
                .buttonStyle(ChatButtonStyle())
                .help("重新读取模型目录")
                .accessibilityLabel("重新读取模型目录")
                .accessibilityIdentifier("bot-executor-\(index)-model-refresh")
            }

            ChatFieldBox(focused: searching) {
                TextField("搜索或输入模型 ID", text: $query)
                    .textFieldStyle(.plain)
                    .focused($searching)
                    .accessibilityIdentifier("bot-executor-\(index)-model-search")
            }
            .onKeyPress(keys: [.upArrow, .downArrow, .return, .escape]) { press in
                guard !ComposerKeys.composing() else { return .ignored }
                switch press.key {
                case .upArrow:
                    highlight = max(0, min(highlight, flat.count - 1) - 1)
                    return .handled
                case .downArrow:
                    highlight = min(max(flat.count - 1, 0), highlight + 1)
                    return .handled
                case .return:
                    submit()
                    return .handled
                case .escape:
                    onClose()
                    return .handled
                default:
                    return .ignored
                }
            }

            if let row, editor.catalog(for: row)?.stale == true {
                HStack(spacing: Space.xs) {
                    Text("刷新失败，仍显示上次列表")
                        .font(.system(size: Metrics.chatCaption))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    Spacer(minLength: 0)
                    Button("重试") { Task { await editor.loadCatalog(row: rowID, refresh: true) } }
                        .buttonStyle(TextButtonStyle())
                        .accessibilityIdentifier("bot-executor-\(index)-model-retry")
                }
            }

            list
            manualEntry(dark: dark)
        }
        .padding(Space.s)
        .onAppear { searching = true }
    }

    private var list: some View {
        let dark = scheme == .dark
        return ScrollView {
            VStack(alignment: .leading, spacing: 0) {
                ForEach(sections) { section in
                    Text(section.title)
                        .font(.system(size: Metrics.chatCaption))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .padding(.horizontal, Space.s).padding(.top, Space.xs)
                    ForEach(section.models) { model in
                        ChoiceRow(title: DisplayText.clean(model.id), detail: model.sourceLabel,
                                  selected: model.id == row?.model) { pick(model.id) }
                            .accessibilityIdentifier("bot-executor-\(index)-model-option-\(model.id)")
                    }
                }
                if sections.isEmpty {
                    Text("这个连接器没有给出模型，可以手填")
                        .font(.system(size: Metrics.chatNote))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .padding(.horizontal, Space.s).padding(.vertical, Space.xs)
                }
            }
            .padding(.bottom, Space.xs)
        }
        .frame(maxHeight: FormMetrics.popoverListHeight)
        .scrollIndicators(.never, axes: .vertical)
    }

    private func manualEntry(dark: Bool) -> some View {
        let emphasized = !flat.contains { $0.id == typed }
        return VStack(alignment: .leading, spacing: Space.xxs) {
            Hairline()
            Button { if typedIsID { pick(typed) } } label: {
                HStack(spacing: Space.xs) {
                    Image(systemName: "pencil").font(.system(size: 12, weight: .medium))
                    Text(typed.isEmpty ? "使用手填模型 ID" : "使用手填模型 ID「\(DisplayText.clean(typed))」")
                        .lineLimit(1)
                    Spacer(minLength: 0)
                }
                .font(.system(size: Metrics.chatNote, weight: emphasized ? .semibold : .regular))
                .foregroundStyle(typedIsID ? ChatPalette.focus(dark) : ChatPalette.ink(.disabled, dark: dark))
                .padding(.horizontal, Space.s)
                .frame(maxWidth: .infinity, minHeight: FormMetrics.popoverRow, alignment: .leading)
                .contentShape(Rectangle())
            }
            .buttonStyle(ChatRowButtonStyle())
            .disabled(!typedIsID)
            .accessibilityIdentifier("bot-executor-\(index)-model-manual")
            if !typed.isEmpty, !typedIsID {
                Text("模型 ID 不能有空格或控制字符，也不能以 - 开头")
                    .font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ShellPalette.blockedText(dark))
            }
        }
    }

    private func pick(_ id: String) {
        onPick(id)
        onClose()
    }

    private func submit() {
        if flat.indices.contains(highlight) { pick(flat[highlight].id) }
        else if typedIsID { pick(typed) }
    }
}

/// The thinking-level layer: the current level and model on top, the blue track in the middle, and the
/// way into the model page without leaving the layer.
struct EffortPickerContent: View {
    let editor: BotEditorModel
    let rowID: UUID
    let index: Int
    let onClose: () -> Void
    @State private var showsModels = false
    @Environment(\.colorScheme) private var scheme

    private var row: BotEditorModel.ExecutorRow? { editor.executors.first { $0.id == rowID } }

    var body: some View {
        VStack(spacing: 0) {
            if showsModels {
                ModelPickerContent(editor: editor, rowID: rowID, index: index,
                                   onPick: { editor.chooseModel($0, row: rowID) }, onClose: onClose)
                    .transition(Motion.popover)
            } else if let row {
                effortPage(row)
                    .transition(Motion.popover)
            }
        }
    }

    private func effortPage(_ row: BotEditorModel.ExecutorRow) -> some View {
        let dark = scheme == .dark
        let support = editor.effortSupport(for: row)
        let value = row.effort.trimmingCharacters(in: .whitespacesAndNewlines)
        let recommended = support.proven ? EffortSupport.recommended(support.levels) : nil
        let lowest = support.levels.first
        return VStack(spacing: Space.s) {
            HStack(spacing: Space.xs) {
                if let lowest, lowest != value, support.levels.count > 1 {
                    Button { editor.chooseEffort(lowest, row: rowID) } label: {
                        Image(systemName: "bolt").frame(width: Metrics.headerControl, height: Metrics.headerControl)
                    }
                    .buttonStyle(ChatButtonStyle())
                    .help("跳到最低一档")
                    .accessibilityLabel("跳到最低一档")
                }
                Spacer(minLength: 0)
                VStack(spacing: Space.xxs) {
                    Text("思考程度 · \(EffortSupport.label(value))")
                        .font(.system(size: Metrics.chatBody, weight: .semibold))
                    Button { withAnimation(Motion.animation(.quick)) { showsModels = true } } label: {
                        HStack(spacing: Space.xxs) {
                            Text(DisplayText.clean(row.model.isEmpty ? "还没有选模型" : row.model))
                                .font(.system(size: Metrics.chatNote))
                                .lineLimit(1)
                            Image(systemName: "chevron.right").font(.system(size: 10, weight: .medium))
                        }
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .padding(.horizontal, Space.s)
                        .frame(minHeight: 26)
                        .background(ChatPalette.surface(.selected, dark: dark), in: Capsule())
                    }
                    .buttonStyle(ChatButtonStyle(radius: 13))
                    .accessibilityLabel("换一个模型")
                    .accessibilityIdentifier("bot-executor-\(index)-effort-model")
                }
                Spacer(minLength: 0)
                if let recommended, recommended != value {
                    Button { editor.chooseEffort(recommended, row: rowID) } label: {
                        Image(systemName: "arrow.counterclockwise")
                            .frame(width: Metrics.headerControl, height: Metrics.headerControl)
                    }
                    .buttonStyle(ChatButtonStyle())
                    .help("回到推荐档")
                    .accessibilityLabel("回到推荐档")
                }
            }

            if support.levels.count > 1 {
                EffortTrack(levels: support.levels, value: value,
                            identifier: "bot-executor-\(index)-effort-track") { editor.chooseEffort($0, row: rowID) }
            } else {
                Text(EffortSupport.label(support.levels.first ?? "default"))
                    .font(.system(size: Metrics.chatNote, weight: .medium))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .padding(.horizontal, Space.s)
                    .frame(minHeight: 28)
                    .background(ChatPalette.surface(.selected, dark: dark), in: Capsule())
                    .accessibilityIdentifier("bot-executor-\(index)-effort-single")
            }

            if let notice = editor.effortNotice(for: row) {
                Text(notice)
                    .font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    .fixedSize(horizontal: false, vertical: true)
                    .accessibilityIdentifier("bot-executor-\(index)-effort-notice")
            }
        }
        .padding(Space.s)
    }
}

/// The blue track: one point per level this connector and model prove, evenly spaced. Click a point, drag
/// to snap, or use the left and right arrows; VoiceOver reads the level and can adjust it.
struct EffortTrack: View {
    let levels: [String]
    let value: String
    let identifier: String
    let onPick: (String) -> Void
    @Environment(\.colorScheme) private var scheme
    @State private var dragging: String?

    private var current: Int { levels.firstIndex(of: value) ?? 0 }
    private var shown: Int { dragging.flatMap { levels.firstIndex(of: $0) } ?? current }

    var body: some View {
        let dark = scheme == .dark
        let inset: CGFloat = 12
        VStack(spacing: Space.xs) {
            GeometryReader { geometry in
                let step = levels.count > 1 ? (geometry.size.width - 2 * inset) / CGFloat(levels.count - 1) : 0
                ZStack(alignment: .leading) {
                    Capsule().fill(ChatPalette.surface(.selected, dark: dark)).frame(height: 24)
                    Capsule().fill(ChatPalette.focus(dark))
                        .frame(width: inset + step * CGFloat(shown), height: 24)
                    ForEach(Array(levels.enumerated()), id: \.offset) { offset, _ in
                        Circle()
                            .fill(offset <= shown ? Color.white : ChatPalette.ink(.mute, dark: dark))
                            .frame(width: offset == shown ? 20 : 8, height: offset == shown ? 20 : 8)
                            .overlay {
                                if offset == shown { Circle().strokeBorder(ChatPalette.focus(dark), lineWidth: 2) }
                            }
                            .position(x: inset + step * CGFloat(offset), y: 12)
                    }
                }
                .frame(width: geometry.size.width, height: 24)
                .contentShape(Rectangle())
                .gesture(DragGesture(minimumDistance: 0)
                    .onChanged { pick(at: $0.location.x, step: step, inset: inset) }
                    .onEnded { _ in
                        if let dragging { onPick(dragging) }
                        dragging = nil
                    })
            }
            .frame(height: 24)

            HStack(spacing: 0) {
                ForEach(Array(levels.enumerated()), id: \.offset) { offset, level in
                    Text(EffortSupport.label(level))
                        .font(.system(size: Metrics.chatCaption, weight: offset == shown ? .semibold : .regular))
                        .foregroundStyle(offset == shown ? ChatPalette.focus(dark) : ChatPalette.ink(.secondary, dark: dark))
                        .frame(maxWidth: .infinity)
                }
            }
        }
        .focusable()
        .onKeyPress(keys: [.leftArrow, .rightArrow]) { press in
            let next = press.key == .leftArrow ? max(0, shown - 1) : min(levels.count - 1, shown + 1)
            guard levels.indices.contains(next), next != shown else { return .ignored }
            onPick(levels[next])
            return .handled
        }
        .accessibilityElement(children: .ignore)
        .accessibilityLabel("思考程度")
        .accessibilityValue(EffortSupport.label(levels[shown]))
        .accessibilityAdjustableAction { direction in
            let next = direction == .increment ? min(levels.count - 1, shown + 1) : max(0, shown - 1)
            if levels.indices.contains(next), next != shown { onPick(levels[next]) }
        }
        .accessibilityIdentifier(identifier)
        .animation(Motion.animation(.micro), value: shown)
    }

    private func pick(at x: CGFloat, step: CGFloat, inset: CGFloat) {
        guard step > 0, !levels.isEmpty else { return }
        let index = min(levels.count - 1, max(0, Int(((x - inset) / step).rounded())))
        dragging = levels[index]
    }
}

/// 保存's words, swapped for a small spinner while a save takes long (H4). Same timing as every loading
/// line: `LoadingSlotRule`.
struct BotSaveLabel: View {
    let title: String
    let saving: Bool
    @State private var rule = LoadingSlotRule(.reading, input: false, at: .now)

    var body: some View {
        BotSaveFace(title: title, spinning: rule.phase(saving, at: .now) == .shown)
            .task(id: saving) {
                rule.note(saving, at: .now)
                guard let wake = rule.wake(saving) else { return }
                do { try await Task.sleep(until: wake, clock: .continuous) } catch { return }
                rule.tick(saving, at: .now)
            }
    }
}

/// Both titles keep their room, the one not said hidden, and the spinner stands in for the words: the
/// button never changes width, though a save renames it to 再试一次 and a refusal renames it back.
struct BotSaveFace: View {
    static let save = "保存", retry = "再试一次"
    let title: String
    let spinning: Bool
    @Environment(\.colorScheme) private var scheme
    @Environment(\.isEnabled) private var enabled

    var body: some View {
        ZStack {
            Text(Self.save).hidden()
            Text(Self.retry).hidden()
            Text(title)
                .contentTransition(Motion.content(.text))
                .opacity(spinning ? 0 : 1)
            if spinning {
                ProgressView()
                    .controlSize(.small)
                    .tint(enabled ? ChatPalette.inverse(scheme == .dark) : ChatPalette.ink(.secondary, dark: scheme == .dark))
                    .transition(Motion.fade)
            }
        }
        .animation(Motion.animation(.micro), value: title)
        .animation(Motion.animation(.micro), value: spinning)
    }
}

struct BotEditor: View {
    private struct ArchiveSupport {
        let isArchived: Bool
        let toggle: () -> Void
    }

    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var scheme
    @State private var ownedEditor: BotEditorModel?
    private let externalEditor: BotEditorModel?
    @State private var confirmsDiscard = false
    @State private var confirmsArchiveDiscard = false
    /// Which floating layer is open, so two never show at once.
    @State private var openPicker: String?
    @FocusState private var focus: BotEditorModel.Field?
    let embedded: Bool
    let blockedNotice: String?
    private let explicitIsArchived: Bool?
    private let onToggleArchive: (() -> Void)?
    let onCancel: (() -> Void)?
    let onSave: (AnpaiAPI.Bot) -> Void

    private var editor: BotEditorModel { externalEditor ?? ownedEditor! }

    init(client: APIClient, bot: AnpaiAPI.Bot?, defaultRole: String = "supervisor",
         embedded: Bool = false, blockedNotice: String? = nil,
         isArchived: Bool? = nil,
         onToggleArchive: (() -> Void)? = nil,
         onCancel: (() -> Void)? = nil,
         onSave: @escaping (AnpaiAPI.Bot) -> Void) {
        _ownedEditor = State(initialValue: BotEditorModel(client: client, bot: bot, defaultRole: defaultRole))
        self.externalEditor = nil
        self.embedded = embedded
        self.blockedNotice = blockedNotice
        self.explicitIsArchived = isArchived
        self.onToggleArchive = onToggleArchive
        self.onCancel = onCancel
        self.onSave = onSave
    }

    init(editor: BotEditorModel, embedded: Bool = true, blockedNotice: String? = nil,
         isArchived: Bool? = nil,
         onToggleArchive: (() -> Void)? = nil,
         onCancel: (() -> Void)? = nil, onSave: @escaping (AnpaiAPI.Bot) -> Void) {
        _ownedEditor = State(initialValue: nil)
        self.externalEditor = editor
        self.embedded = embedded
        self.blockedNotice = blockedNotice
        self.explicitIsArchived = isArchived
        self.onToggleArchive = onToggleArchive
        self.onCancel = onCancel
        self.onSave = onSave
    }

    private var resolvedArchiveSupport: ArchiveSupport? {
        guard !embedded, editor.canOfferSupervisorArchive, let original = editor.original else { return nil }
        if let onToggleArchive {
            return ArchiveSupport(isArchived: explicitIsArchived ?? false, toggle: onToggleArchive)
        }
        if let localModel = ConversationModel.activeLocal,
           localModel.bots.contains(where: { $0.id == original.id }) {
            let archived = localModel.isSupervisorArchived(original.id)
            return ArchiveSupport(isArchived: archived) {
                if archived {
                    localModel.unarchiveSupervisor(original.id)
                } else {
                    localModel.archiveSupervisor(original.id)
                }
            }
        }
        return nil
    }

    private var dark: Bool { scheme == .dark }

    var body: some View {
        Group {
            if embedded {
                embeddedBody
            } else {
                sheetBody
            }
        }
        .task { await editor.load() }
        .task { await editor.loadCatalogs() }
        .onChange(of: focus) { old, _ in
            if case .cli(let id)? = old { editor.leftExecutorBoxes.insert(id) }
        }
        .onChange(of: editor.role) { old, new in
            guard editor.original == nil else { return }
            if old == "supervisor" && editor.studio == "~/ai" { editor.studio = "" }
            if new == "supervisor" && editor.studio.isEmpty { editor.studio = "~/ai" }
        }
    }

    private var sheetBody: some View {
        VStack(alignment: .leading, spacing: 0) {
            Text(editor.original.map { "员工设定 · \(DisplayText.clean($0.name))" } ?? "招人")
                .font(.system(size: 17, weight: .semibold))
                .padding(.horizontal, Space.l).padding(.vertical, Space.m)
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: Space.m) {
                        form.disabled(editor.busy || editor.retryAvailable)
                        feedback
                    }
                    .padding(.horizontal, Space.l).padding(.vertical, Space.xxs)
                }
                .onChange(of: editor.focusTick) { _, _ in
                    guard let field = editor.focusRequest else { return }
                    focus = field
                    proxy.scrollTo(field)
                }
            }
            Hairline().padding(.top, Space.s)
            footer.padding(.horizontal, Space.l).padding(.vertical, Space.m)
        }
        .frame(width: 580)
        .frame(idealHeight: 590, maxHeight: 680)
        .motionSheetLanding()
        .interactiveDismissDisabled(editor.closeDisposition != .dismiss)
        .onExitCommand(perform: requestClose)
        .alert("改动还没保存", isPresented: $confirmsDiscard) {
            Button("不保存，关掉", role: .destructive) { dismiss() }
                .accessibilityIdentifier("bot-discard")
            Button("留在这里", role: .cancel) {}
                .accessibilityIdentifier("bot-keep-editing")
        }
        .alert("改动还没保存", isPresented: $confirmsArchiveDiscard) {
            let archived = resolvedArchiveSupport?.isArchived == true
            Button(archived ? "放弃改动并取消归档" : "放弃改动并归档", role: .destructive) {
                resolvedArchiveSupport?.toggle()
                dismiss()
            }
            .accessibilityIdentifier("bot-archive-discard")
            Button("留在这里", role: .cancel) {}
                .accessibilityIdentifier("bot-archive-keep-editing")
        } message: {
            let archived = resolvedArchiveSupport?.isArchived == true
            Text(archived ? "取消归档并关闭后，表单里未保存的改动会丢掉。" : "归档并关闭后，表单里未保存的改动会丢掉。")
        }
    }

    private var embeddedBody: some View {
        let previewStyle = BotAvatarStyle.resolve(
            id: editor.original?.id ?? (editor.name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? "preview" : editor.name),
            type: editor.role,
            avatar: editor.avatar,
            dark: dark
        )
        return VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: Space.s) {
                if editor.original != nil {
                    BotAvatar(style: previewStyle, size: Metrics.rowIcon)
                } else {
                    Image(systemName: "person.badge.plus")
                        .font(.system(size: 16, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                        .background(ChatPalette.surface(.hover, dark: dark),
                                    in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
                }
                Text(editor.original.map { DisplayText.clean($0.name) } ?? "新建员工")
                    .font(.system(size: Metrics.chatTitle, weight: .semibold))
                    .lineLimit(1).truncationMode(.tail)
                    .accessibilityIdentifier("staff-editor-title")
                Spacer(minLength: 0)
            }
            .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
            .padding(.leading, Space.l).padding(.trailing, Space.m)
            .chatTitleBar()
            .overlay(alignment: .bottom) { Hairline() }

            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: Space.m) {
                        form.disabled(editor.busy || editor.retryAvailable)
                        feedback
                        if let blockedNotice {
                            Text(blockedNotice)
                                .font(.caption)
                                .foregroundStyle(ChatTone.warning.text(dark: dark))
                                .padding(Space.xs)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .background(ChatTone.warning.hint(dark: dark) ?? .clear,
                                            in: RoundedRectangle(cornerRadius: 9))
                                .accessibilityIdentifier("staff-switch-blocked")
                                .transition(Motion.insert(.micro))
                        }
                    }
                    .frame(maxWidth: 720, alignment: .leading)
                    .padding(.horizontal, Space.l).padding(.vertical, Space.m)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .animation(Motion.animation(.standard), value: blockedNotice)
                }
                .onChange(of: editor.focusTick) { _, _ in
                    guard let field = editor.focusRequest else { return }
                    focus = field
                    proxy.scrollTo(field)
                }
            }
            Hairline()
            embeddedFooter.padding(.horizontal, Space.l).padding(.vertical, Space.s)
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(ChatPalette.surface(.paper, dark: dark))
    }

    private var embeddedFooter: some View {
        let saveTitle = editor.retryAvailable ? BotSaveFace.retry : BotSaveFace.save
        return HStack(spacing: Space.xs) {
            Spacer()
            if editor.original == nil {
                if let onCancel {
                    Button("取消", action: onCancel)
                        .buttonStyle(ChatSecondaryButtonStyle())
                        .disabled(editor.closeDisposition == .blocked)
                        .accessibilityIdentifier("bot-cancel")
                }
            } else {
                Button("还原") { editor.discardChanges() }
                    .buttonStyle(ChatSecondaryButtonStyle())
                    .disabled(!editor.isDirty || editor.busy || editor.retryAvailable)
                    .accessibilityIdentifier("bot-reset")
            }
            if editor.conflict {
                Button("载入最新") { Task { await editor.loadLatest() } }
                    .buttonStyle(ChatSecondaryButtonStyle())
                    .disabled(editor.busy)
                    .accessibilityIdentifier("bot-reload")
                    .transition(Motion.insert(.micro))
            }
            Button {
                Task {
                    if let bot = await editor.save() {
                        editor.applySaved(bot)
                        onSave(bot)
                    }
                }
            } label: {
                BotSaveLabel(title: saveTitle, saving: editor.saving)
            }
            .buttonStyle(ChatPrimaryButtonStyle())
            .disabled(editor.busy)
            .accessibilityLabel(saveTitle)
            .accessibilityIdentifier("bot-save")
        }
        .frame(maxWidth: 720, alignment: .trailing)
        .frame(maxWidth: .infinity, alignment: .leading)
        .animation(Motion.animation(.standard), value: editor.conflict)
    }

    private var form: some View {
        @Bindable var editor = self.editor
        return VStack(alignment: .leading, spacing: Space.s) {
            HStack(alignment: .top, spacing: Space.s) {
                field("名称") {
                    input(focused: focus == .name) {
                        HStack(spacing: Space.xxs) {
                            TextField("员工名称", text: $editor.name, prompt: Text("员工名称"))
                                .focused($focus, equals: .name)
                                .accessibilityIdentifier("bot-name")
                            ChatFieldClearButton(visible: !editor.name.isEmpty, help: "清空名称") { editor.name = "" }
                        }
                    }
                    hint(.name, id: "bot-name-error")
                }
                .frame(maxWidth: .infinity)
                .id(BotEditorModel.Field.name)

                field("类型") {
                    ChoicePopover(title: "类型", identifier: "bot-role", text: editor.roleTitle,
                                  placeholder: "选一个类型", isOpen: pickerBinding("role")) {
                        VStack(spacing: 0) {
                            ChoiceRow(title: "主管", selected: editor.role == "supervisor") { editor.role = "supervisor" }
                                .accessibilityIdentifier("bot-role-lead")
                            ChoiceRow(title: "执行员", selected: editor.role == "worker") { editor.role = "worker" }
                                .accessibilityIdentifier("bot-role-worker")
                            ChoiceRow(title: "验收员", selected: editor.role == "reviewer") { editor.role = "reviewer" }
                                .accessibilityIdentifier("bot-role-reviewer")
                            if !["supervisor", "worker", "reviewer"].contains(editor.role) {
                                ChoiceRow(title: DisplayText.clean(editor.role), selected: true) {}
                                    .accessibilityIdentifier("bot-role-\(editor.role)")
                            }
                        }
                        .padding(Space.xs)
                    }
                }
                .frame(width: 134)
            }

            if !BotAvatarStyle.supervisorTypes.contains(editor.role) {
                avatarPicker
            }

            field("工作目录") {
                HStack(spacing: Space.xs) {
                    input(focused: focus == .studio) {
                        HStack(spacing: Space.xxs) {
                            TextField("工作目录", text: $editor.studio, prompt: Text("工作区内的目录"))
                                .focused($focus, equals: .studio)
                                .accessibilityIdentifier("bot-studio")
                            ChatFieldClearButton(visible: !editor.studio.isEmpty, help: "清空工作目录") { editor.studio = "" }
                        }
                    }
                    Button("选择…", action: chooseDirectory)
                        .buttonStyle(ChatSecondaryButtonStyle())
                        .accessibilityIdentifier("bot-studio-choose")
                }
                hint(.studio, id: "bot-studio-error")
            }
            .id(BotEditorModel.Field.studio)

            field("说明") {
                input(focused: focus == .brief, minHeight: 76) {
                    TextField("说明", text: $editor.brief, prompt: Text("说明文件的相对路径"), axis: .vertical)
                        .lineLimit(3...6)
                        .padding(.vertical, Space.xs)
                        .focused($focus, equals: .brief)
                        .accessibilityIdentifier("bot-brief")
                }
                hint(.brief, id: "bot-brief-error")
            }
            .id(BotEditorModel.Field.brief)

            VStack(alignment: .leading, spacing: Space.xs) {
                Text("执行者顺序").font(.system(size: Metrics.chatNote, weight: .semibold))
                ForEach($editor.executors) { $row in
                    let index = editor.executors.firstIndex(where: { $0.id == row.id }) ?? 0
                    executorCard($row, id: row.id, index: index)
                        // The next row takes the removed row's positional accessibility identifiers.
                        .transition(Motion.appear)
                }
                hint(.executors, id: "bot-executors-error")
                Button {
                    withAnimation(Motion.animation(.standard)) {
                        editor.executors.append(.init(cli: "", model: "", effort: "high"))
                    }
                } label: {
                    Label("添加执行者", systemImage: "plus")
                }
                .buttonStyle(ChatSecondaryButtonStyle())
                .accessibilityIdentifier("bot-executor-add")
            }
            .id(BotEditorModel.Field.executors)
        }
    }

    private func executorCard(_ binding: Binding<BotEditorModel.ExecutorRow>, id: UUID, index: Int) -> some View {
        let row = binding.wrappedValue
        return VStack(alignment: .leading, spacing: Space.xs) {
            HStack(alignment: .bottom, spacing: Space.s) {
                field("执行者") {
                    HStack(spacing: Space.xs) {
                        input(focused: focus == .cli(id)) {
                            HStack(spacing: Space.xxs) {
                                TextField("执行者", text: binding.cli, prompt: Text("选一个执行者"))
                                    .focused($focus, equals: .cli(id))
                                    .accessibilityIdentifier("bot-executor-\(index)-cli")
                                ChatFieldClearButton(visible: !row.cli.isEmpty, help: "清空执行者") {
                                    binding.cli.wrappedValue = ""
                                }
                            }
                        }
                        ChoicePopover(title: "执行者", identifier: "bot-executor-\(index)-cli-menu",
                                      text: "", placeholder: "选择执行者",
                                      isOpen: pickerBinding("cli-\(id.uuidString)")) {
                            VStack(spacing: 0) {
                                if editor.connectors.isEmpty {
                                    Text("读不到执行者列表")
                                        .font(.system(size: Metrics.chatNote))
                                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                                        .padding(.horizontal, Space.s).padding(.vertical, Space.xs)
                                }
                                ForEach(editor.executorChoices) { choice in
                                    ChoiceRow(title: choice.title, selected: choice.id == row.cli,
                                              enabled: choice.available) {
                                        editor.chooseExecutor(choice.id, row: id)
                                        Task { await editor.loadCatalog(row: id) }
                                    }
                                    .accessibilityIdentifier("bot-executor-\(index)-cli-option-\(choice.id)")
                                }
                            }
                            .padding(Space.xs)
                        }
                        .frame(width: 116)
                    }
                }
                .frame(maxWidth: .infinity)
                .id(BotEditorModel.Field.cli(id))
                field("模型") {
                    HStack(spacing: Space.xs) {
                        input(focused: focus == .model(id)) {
                            HStack(spacing: Space.xxs) {
                                TextField("模型", text: binding.model, prompt: Text("填一个模型"))
                                    .focused($focus, equals: .model(id))
                                    .accessibilityIdentifier("bot-executor-\(index)-model")
                                ChatFieldClearButton(visible: !row.model.isEmpty, help: "清空模型") {
                                    binding.model.wrappedValue = ""
                                }
                            }
                        }
                        ChoicePopover(title: "模型", identifier: "bot-executor-\(index)-model-menu",
                                      text: "", placeholder: "选择模型",
                                      isOpen: pickerBinding("model-\(id.uuidString)")) {
                            ModelPickerContent(editor: editor, rowID: id, index: index,
                                               onPick: { editor.chooseModel($0, row: id) },
                                               onClose: { openPicker = nil })
                        }
                        .frame(width: 116)
                    }
                    .onChange(of: row.model) { _, _ in editor.noteCombination(row: id) }
                }
                .frame(maxWidth: .infinity)
                .id(BotEditorModel.Field.model(id))
                if editor.executors.count > 1 {
                    HStack(spacing: Space.xxs) {
                        executorAction("上移", symbol: "arrow.up", id: "bot-executor-\(index)-up") {
                            editor.moveExecutor(id, by: -1)
                        }
                        .disabled(index == 0)
                        executorAction("下移", symbol: "arrow.down", id: "bot-executor-\(index)-down") {
                            editor.moveExecutor(id, by: 1)
                        }
                        .disabled(index == editor.executors.count - 1)
                        executorAction("移除", symbol: "minus.circle", id: "bot-executor-\(index)-remove") {
                            editor.removeExecutor(id)
                        }
                    }
                    .frame(height: 34)
                }
            }
            hint(.cli(id), id: "bot-executor-\(index)-error")
            hint(.model(id), id: "bot-executor-\(index)-model-error")

            field("思考程度") {
                ChoicePopover(title: "思考程度", identifier: "bot-executor-\(index)-effort",
                              text: effortTitle(row), placeholder: "选一档思考程度",
                              isOpen: pickerBinding("effort-\(id.uuidString)")) {
                    EffortPickerContent(editor: editor, rowID: id, index: index) { openPicker = nil }
                }
                hint(.effort(id), id: "bot-executor-\(index)-effort-error")
                if let notice = editor.effortNotice(for: row) {
                    Text(notice).font(.caption)
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .accessibilityIdentifier("bot-executor-\(index)-effort-note")
                }
            }
            .id(BotEditorModel.Field.effort(id))
        }
        .accessibilityElement(children: .contain)
        .padding(Space.s)
        .background(ChatPalette.surface(.card, dark: dark), in: RoundedRectangle(cornerRadius: 12))
        .overlay {
            RoundedRectangle(cornerRadius: 12).strokeBorder(ChatPalette.edge(dark))
                .allowsHitTesting(false).accessibilityHidden(true)
        }
    }

    private var feedback: some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            if let error = editor.error, !editor.errorShownInRow {
                VStack(alignment: .leading, spacing: Space.xxs) {
                    Text(error).font(.caption).foregroundStyle(ShellPalette.blockedText(dark))
                    if editor.conflict && editor.isDirty {
                        Text("载入最新会丢掉你这次的改动").font(.caption).foregroundStyle(.secondary)
                    }
                }
                .padding(Space.xs)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(ChatTone.failure.hint(dark: dark) ?? .clear, in: RoundedRectangle(cornerRadius: 9))
                .transition(Motion.insert(.micro))
            }
            if let detail = editor.errorDetail {
                DisclosureGroup("详细") { Text(detail).font(.caption).textSelection(.enabled) }
                    .font(.caption).accessibilityIdentifier("bot-error-detail")
            }
        }
        .animation(Motion.animation(.standard), value: editor.error)
    }

    private var footer: some View {
        let saveTitle = editor.retryAvailable ? BotSaveFace.retry : BotSaveFace.save
        let archive = resolvedArchiveSupport
        return HStack(spacing: Space.xs) {
            if let archive {
                Button {
                    requestArchiveToggle(archive)
                } label: {
                    Label(archive.isArchived ? "取消归档" : "归档主管",
                          systemImage: archive.isArchived ? "arrow.uturn.backward" : "archivebox")
                }
                .buttonStyle(ChatSecondaryButtonStyle())
                .disabled(editor.archiveDisposition == .blocked)
                .accessibilityIdentifier("bot-archive-toggle")
            }
            Spacer()
            Button("取消", action: requestClose)
                .buttonStyle(ChatSecondaryButtonStyle())
                .keyboardShortcut(.cancelAction)
                .disabled(editor.closeDisposition == .blocked)
                .accessibilityIdentifier("bot-cancel")
            if editor.conflict {
                Button("载入最新") { Task { await editor.loadLatest() } }
                    .buttonStyle(ChatSecondaryButtonStyle())
                    .disabled(editor.busy)
                    .accessibilityIdentifier("bot-reload")
                    .transition(Motion.insert(.micro))
            }
            Button {
                Task { if let bot = await editor.save() { onSave(bot); dismiss() } }
            } label: {
                BotSaveLabel(title: saveTitle, saving: editor.saving)
            }
            .buttonStyle(ChatPrimaryButtonStyle())
            .disabled(editor.busy)
            .keyboardShortcut(.defaultAction)
            .accessibilityLabel(saveTitle)
            .accessibilityIdentifier("bot-save")
        }
        .animation(Motion.animation(.standard), value: editor.conflict)
    }

    private func field<Content: View>(_ title: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            Text(title).font(.system(size: Metrics.chatCaption))
                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                .accessibilityHidden(true)
            content()
        }
    }

    private var avatarPicker: some View {
        let previewStyle = BotAvatarStyle.resolve(
            id: editor.original?.id ?? (editor.name.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? "preview" : editor.name),
            type: editor.role,
            avatar: editor.avatar,
            dark: dark
        )
        let activePair = editor.selectedAvatarPair
        let isAuto = editor.avatar == BotAvatarStyle.defaultAvatar
        return field("头像") {
            VStack(alignment: .leading, spacing: Space.xs) {
                HStack(spacing: Space.s) {
                    BotAvatar(style: previewStyle, size: 36)
                    Button {
                        editor.selectAvatarAuto()
                    } label: {
                        Text("自动")
                            .font(.system(size: Metrics.chatCaption, weight: isAuto ? .semibold : .regular))
                            .padding(.horizontal, Space.xs)
                            .frame(height: 26)
                    }
                    .buttonStyle(ChatButtonStyle(selected: isAuto, radius: 7))
                    .accessibilityIdentifier("bot-avatar-auto")

                    HStack(spacing: 4) {
                        ForEach(AvatarShape.staff, id: \.rawValue) { shape in
                            let chosen = activePair?.shape == shape
                            Button {
                                editor.selectAvatarShape(shape)
                            } label: {
                                BotAvatar(style: AvatarStyle(shape: shape, fill: previewStyle.fill, eyes: AvatarStyle.white), size: 22)
                                    .frame(width: 28, height: 28)
                            }
                            .buttonStyle(ChatButtonStyle(selected: chosen, radius: 7))
                            .accessibilityIdentifier("bot-avatar-shape-\(shape.rawValue)")
                        }
                    }
                    Spacer(minLength: 0)
                }

                HStack(spacing: 6) {
                    ForEach(AvatarStyle.Tint.allCases, id: \.rawValue) { tint in
                        let chosen = activePair?.tint == tint
                        Button {
                            editor.selectAvatarTint(tint)
                        } label: {
                            Circle()
                                .fill(Color(hex: tint.hex))
                                .frame(width: 18, height: 18)
                                .overlay {
                                    if chosen {
                                        Circle()
                                            .strokeBorder(ChatPalette.surface(.paper, dark: dark), lineWidth: 2)
                                            .padding(1)
                                    }
                                }
                                .padding(2)
                                .overlay {
                                    if chosen {
                                        Circle()
                                            .strokeBorder(ChatPalette.control(dark), lineWidth: 1.5)
                                    }
                                }
                        }
                        .buttonStyle(ChatButtonStyle(radius: 12))
                        .accessibilityLabel(tint.rawValue)
                        .accessibilityIdentifier("bot-avatar-tint-\(tint.rawValue)")
                    }
                    Spacer(minLength: 0)
                }
            }
            .padding(Space.s)
            .background(ChatPalette.surface(.card, dark: dark), in: RoundedRectangle(cornerRadius: 12))
            .overlay {
                RoundedRectangle(cornerRadius: 12).strokeBorder(ChatPalette.edge(dark))
                    .allowsHitTesting(false).accessibilityHidden(true)
            }
        }
    }

    private func input<Content: View>(focused: Bool = false, minHeight: CGFloat = FormMetrics.fieldHeight,
                                      @ViewBuilder content: @escaping () -> Content) -> some View {
        ChatFieldBox(focused: focused, minHeight: minHeight) {
            content().textFieldStyle(.plain)
        }
    }

    private func executorAction(_ title: String, symbol: String, id: String, action: @escaping () -> Void) -> some View {
        Button {
            withAnimation(Motion.animation(.standard)) { action() }
        } label: {
            Image(systemName: symbol).frame(width: Metrics.headerControl, height: Metrics.headerControl)
        }
        .buttonStyle(RowButtonStyle())
        .help(title)
        .accessibilityLabel(title)
        .accessibilityIdentifier(id)
    }

    private func hint(_ field: BotEditorModel.Field, id: String) -> some View {
        let problem = editor.problems[field]
        return Group {
            if let problem {
                Text(problem).font(.caption).foregroundStyle(ShellPalette.blockedText(dark))
                    .accessibilityIdentifier(id)
                    .transition(Motion.insert(.micro))
            }
        }
        .animation(Motion.animation(.standard), value: problem)
    }

    /// One floating layer at a time: the key names which control is open.
    private func pickerBinding(_ key: String) -> Binding<Bool> {
        Binding(get: { openPicker == key }, set: { openPicker = $0 ? key : nil })
    }

    private func effortTitle(_ row: BotEditorModel.ExecutorRow) -> String {
        let value = row.effort.trimmingCharacters(in: .whitespacesAndNewlines)
        return value.isEmpty ? "" : "思考 · \(EffortSupport.label(value))"
    }

    private func chooseDirectory() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        let root = WorkspacePath.root()
        if let relative = WorkspacePath.relative(editor.studio, workspace: root) {
            panel.directoryURL = root.appendingPathComponent(relative, isDirectory: true)
        } else {
            panel.directoryURL = root
        }
        guard panel.runModal() == .OK, let url = panel.url else { return }
        editor.studio = WorkspacePath.displayPickedDirectory(url, workspace: root)
    }

    private func requestClose() {
        switch editor.closeDisposition {
        case .dismiss: dismiss()
        case .confirmDiscard: confirmsDiscard = true
        case .blocked: break
        }
    }

    private func requestArchiveToggle(_ archive: ArchiveSupport) {
        switch editor.archiveDisposition {
        case .perform:
            archive.toggle()
            dismiss()
        case .confirmDiscard:
            confirmsArchiveDiscard = true
        case .blocked:
            break
        }
    }
}
