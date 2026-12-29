import AppKit
import Foundation
import LiangUI
import Observation
import SwiftUI
import UniformTypeIdentifiers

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

    static func displayPickedFile(_ file: URL, workspace: URL = root()) -> String {
        let selected = file.resolvingSymlinksInPath()
        let resolvedWorkspace = workspace.resolvingSymlinksInPath()
        if let relative = relative(selected.path, workspace: resolvedWorkspace) {
            return relative
        }
        return selected.path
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
        case "antigravity": ["gemini-4-neon-high", "gemini-helium-high", "gemini-4-hydrogen-high"]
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

    /// Returns the trimmed query as a custom model candidate when it is a valid model ID and not
    /// already present as an exact match in `sections`.
    static func customCandidate(query: String, sections: [ModelSection]) -> String? {
        let trimmed = query.trimmingCharacters(in: .whitespacesAndNewlines)
        guard AnpaiAPI.ConnectorModel.isValidID(trimmed) else { return nil }
        let exists = sections.contains { section in
            section.models.contains { $0.id == trimmed }
        }
        return exists ? nil : trimmed
    }
}

/// Which thinking levels this connector and this model prove, and in which order the track shows them.
struct EffortSupport: Equatable {
    let levels: [String]
    /// The catalog proved these levels for this exact combination.
    let proven: Bool

    /// Whether the executor/model combination exposes more than one selectable level.
    var isAdjustable: Bool { levels.count > 1 }

    static let known = ["default", "low", "medium", "high", "xhigh", "max"]

    /// Known connector-level thinking levels used as fallback before the live catalog arrives.
    static func defaultConnectorLevels(for cli: String) -> [String]? {
        switch cli.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "codex": ["low", "medium", "high", "xhigh", "max"]
        case "opencode": ["default", "low", "medium", "high"]
        case "claude-code", "claude": ["default", "low", "medium", "high", "xhigh", "max"]
        case "antigravity", "agy": ["default", "low", "medium", "high", "xhigh", "max"]
        case "acp", "kimi-acp", "kimi", "grok": ["default"]
        default: nil
        }
    }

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

/// Visual brand mark for an executor CLI: reuses `ModelBrand` from `Brand.swift` and Liang `SourceLogo`
/// wherever possible, with a dedicated geometric mark for OpenCode and a clean terminal fallback for custom CLIs.
enum ExecutorBrand: Equatable, Sendable {
    case model(ModelBrand)
    case liang(sourceID: String)
    case opencode
    case generic
}

/// Pure presentation model for one executor CLI choice or current row value.
/// Preserves unknown/custom CLI identifiers cleanly so the trigger never appears blank.
struct ExecutorPresentation: Equatable, Sendable {
    let id: String
    let displayName: String
    let cliTag: String?
    let brand: ExecutorBrand
    let available: Bool
    let unavailableDetail: String?
    let isRegistered: Bool

    static func friendlyName(for cli: String) -> String {
        let trimmed = cli.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return "" }
        switch trimmed.lowercased() {
        case "claude-code", "claude": return "Claude Code"
        case "codex": return "Codex"
        case "opencode": return "OpenCode"
        case "acp", "kimi-acp", "kimi": return "Kimi Code"
        case "grok": return "Grok"
        case "antigravity", "agy": return "Antigravity"
        default: return DisplayText.clean(trimmed)
        }
    }

    static func brand(for cli: String) -> ExecutorBrand {
        let trimmed = cli.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch trimmed {
        case "claude-code", "claude": return .model(.claude)
        case "codex": return .model(.openai)
        case "opencode": return .opencode
        case "acp", "kimi-acp", "kimi": return .model(.kimi)
        case "grok": return .model(.grok)
        case "antigravity", "agy": return .liang(sourceID: "antigravity")
        default:
            if let detected = ModelBrand.detect(model: "", cli: trimmed) {
                return .model(detected)
            }
            return .generic
        }
    }

    static func resolve(cli: String, connectors: [AnpaiAPI.Connector],
                        connectorsLoaded: Bool) -> ExecutorPresentation {
        let trimmed = cli.trimmingCharacters(in: .whitespacesAndNewlines)
        let cleanID = DisplayText.clean(trimmed)
        let name = friendlyName(for: trimmed)
        let tag = (!cleanID.isEmpty && name != cleanID) ? cleanID : nil
        let resolvedBrand = brand(for: trimmed)

        if let connector = connectors.first(where: { $0.id == trimmed }) {
            let detail = connector.unavailable_reason.map(BotEditorModel.unavailableDetail)
            return ExecutorPresentation(
                id: trimmed,
                displayName: name,
                cliTag: tag,
                brand: resolvedBrand,
                available: detail == nil,
                unavailableDetail: detail,
                isRegistered: true
            )
        }

        let unregistered = connectorsLoaded && !trimmed.isEmpty
        return ExecutorPresentation(
            id: trimmed,
            displayName: name,
            cliTag: tag,
            brand: resolvedBrand,
            available: !unregistered,
            unavailableDetail: unregistered ? "未注册" : nil,
            isRegistered: !unregistered
        )
    }
}

/// Renders the vector mark for a CLI executor without loading external assets.
struct ExecutorBrandIcon: View {
    let brand: ExecutorBrand
    var size: CGFloat = 14
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        switch brand {
        case .model(let modelBrand):
            ModelBrandIcon(brand: modelBrand, size: size)
        case .liang(let sourceID):
            SourceLogo(id: sourceID, size: size)
                .accessibilityHidden(true)
        case .opencode:
            Canvas { context, canvasSize in
                let scale = min(canvasSize.width, canvasSize.height) / 16
                let move = CGAffineTransform(translationX: canvasSize.width / 2 - 8 * scale,
                                             y: canvasSize.height / 2 - 8 * scale)
                let transform = CGAffineTransform(scaleX: scale, y: scale).concatenating(move)
                let outer = Path(roundedRect: CGRect(x: 2.2, y: 2.2, width: 11.6, height: 11.6),
                                 cornerRadius: 2.8).applying(transform)
                let inner = Path(roundedRect: CGRect(x: 5.4, y: 5.4, width: 5.2, height: 5.2),
                                 cornerRadius: 1.2).applying(transform)
                let ink = Color(hex: dark ? 0xE4E4E7 : 0x18181B)
                context.stroke(outer, with: .color(ink),
                               style: StrokeStyle(lineWidth: max(1.2, 1.5 * scale), lineCap: .round, lineJoin: .round))
                context.fill(inner, with: .color(ink.opacity(0.85)))
            }
            .frame(width: size, height: size)
            .accessibilityHidden(true)
        case .generic:
            Image(systemName: "terminal")
                .font(.system(size: size * 0.85, weight: .medium))
                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                .frame(width: size, height: size)
                .accessibilityHidden(true)
        }
    }
}

/// One row in the owner supervisor's local MCP whitelist section.
struct LocalMCPChoice: Identifiable, Equatable, Sendable {
    let name: String
    let sources: [String]
    let transport: String
    let detectedLocally: Bool
    var id: String { name }

    static func sourceLabel(_ source: String) -> String {
        switch sourceKey(forCLI: source) {
        case "claude": return "Claude"
        case "opencode": return "OpenCode"
        case "antigravity": return "Antigravity"
        case "codex": return "Codex"
        default: return DisplayText.clean(source)
        }
    }

    var riskWarning: String? {
        guard name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "playwright" else { return nil }
        return "旧 playwright 可能抢桌面焦点且含代码执行风险，网页操作请优先改选 qiaoshou"
    }

    func missingSourceNotice(forCLI cli: String) -> String? {
        guard detectedLocally, let source = Self.sourceKey(forCLI: cli),
              !sources.contains(where: { $0.lowercased() == source }) else { return nil }
        return "当前 \(Self.sourceLabel(source)) 配置中未检测到此 MCP"
    }

    private static func sourceKey(forCLI cli: String) -> String? {
        let normalized = cli.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        switch normalized {
        case "claude-code", "claude": return "claude"
        case "agy", "antigravity": return "antigravity"
        case "opencode", "codex": return normalized
        default: return nil
        }
    }

    var transportLabel: String? {
        switch transport.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "stdio": return "stdio"
        case "http": return "http"
        default: return nil
        }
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
        let allowedMCPs: [String]
        let allowSlashCommands: Bool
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
    var allowedMCPs: Set<String>
    var allowSlashCommands: Bool
    private(set) var localMCPs: [AnpaiAPI.LocalMCPItem] = []
    private(set) var localMCPsLoaded = false
    private(set) var localMCPsLoading = false
    private(set) var localMCPsError: String?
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
    /// Rows whose CLI was explicitly switched and should re-sync effort once their catalog arrives.
    private var pendingEffortSync: Set<UUID> = []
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
        allowedMCPs = Set(bot?.allowed_mcps ?? [])
        allowSlashCommands = bot?.allow_slash_commands ?? false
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
        allowedMCPs = Set(bot.allowed_mcps ?? [])
        allowSlashCommands = bot.allow_slash_commands ?? false
        baseline = draft
        submitted = false
        leftExecutorBoxes = []
        effortNeedsChoice = []
        pendingEffortSync = []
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
        syncEffortAfterExecutorSwitch(row: first.id)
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

    func executorPresentation(for cli: String) -> ExecutorPresentation {
        ExecutorPresentation.resolve(cli: cli, connectors: connectors, connectorsLoaded: connectorsLoaded)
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
            if pendingEffortSync.remove(id) != nil {
                syncEffortAfterExecutorSwitch(row: id)
            }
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
        let cli = Self.trimmed(row.cli)
        let catalog = catalogs[cli]
        let model = catalog?.models.first { $0.id == row.model }?.supported_efforts
        if let connectorEfforts = catalog?.efforts {
            return EffortSupport.resolve(connector: connectorEfforts, model: model)
        }
        if let fallback = EffortSupport.defaultConnectorLevels(for: cli) {
            return EffortSupport(levels: fallback, proven: false)
        }
        return EffortSupport.resolve(connector: nil, model: model)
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
        pendingEffortSync.insert(id)
        syncEffortAfterExecutorSwitch(row: id)
    }

    private func syncEffortAfterExecutorSwitch(row id: UUID) {
        guard let index = executors.firstIndex(where: { $0.id == id }) else { return }
        let support = effortSupport(for: executors[index])
        let value = Self.trimmed(executors[index].effort)
        if !support.isAdjustable {
            if let only = support.levels.first {
                executors[index].effort = only
            }
            effortNeedsChoice.remove(id)
            return
        }
        if value.isEmpty || !support.levels.contains(value) {
            if let fallback = EffortSupport.recommended(support.levels) ?? support.levels.first {
                executors[index].effort = fallback
            }
            effortNeedsChoice.remove(id)
            return
        }
        noteCombination(row: id)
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
    var trust: String { original?.trust ?? "owner" }

    /// Only local `owner` human supervisors may configure local MCP whitelists or slash commands.
    var supportsSupervisorToolsPolicy: Bool {
        BotAvatarStyle.supervisorTypes.contains(role) && trust == "owner"
    }

    private var effectiveAllowedMCPs: [String] {
        supportsSupervisorToolsPolicy ? allowedMCPs.sorted() : []
    }

    private var effectiveAllowSlashCommands: Bool {
        supportsSupervisorToolsPolicy && allowSlashCommands
    }

    var mcpChoices: [LocalMCPChoice] {
        var byName: [String: LocalMCPChoice] = [:]
        for item in localMCPs {
            byName[item.name] = LocalMCPChoice(
                name: item.name,
                sources: item.sources,
                transport: item.transport,
                detectedLocally: true
            )
        }
        let retained = allowedMCPs.union(original?.allowed_mcps ?? [])
        for name in retained where byName[name] == nil {
            byName[name] = LocalMCPChoice(
                name: name,
                sources: [],
                transport: "unknown",
                detectedLocally: false
            )
        }
        return byName.values.sorted { $0.name < $1.name }
    }

    func isMCPAllowed(_ name: String) -> Bool {
        allowedMCPs.contains(name)
    }

    func toggleAllowedMCP(_ name: String) {
        if allowedMCPs.contains(name) {
            allowedMCPs.remove(name)
        } else {
            allowedMCPs.insert(name)
        }
    }

    func loadLocalMCPs() async {
        localMCPsLoading = true
        defer { localMCPsLoading = false }
        do {
            localMCPs = try await client.localMCPs()
            localMCPsLoaded = true
            localMCPsError = nil
        } catch {
            localMCPsLoaded = true
            localMCPsError = "暂时读不到本机 MCP 目录，仍可正常保存当前设置"
        }
    }

    private var draft: Draft {
        Draft(name: Self.trimmed(name), avatar: avatar, role: role, studio: WorkspacePath.relative(studio) ?? Self.trimmed(studio),
              brief: Self.trimmed(brief),
              executors: executors.map { [Self.trimmed($0.cli), Self.trimmed($0.model), Self.trimmed($0.effort)] },
              allowedMCPs: effectiveAllowedMCPs,
              allowSlashCommands: effectiveAllowSlashCommands)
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
        effortNeedsChoice.remove(id)
        pendingEffortSync.remove(id)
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
            let policyMCPs: [String]? = supportsSupervisorToolsPolicy && !effectiveAllowedMCPs.isEmpty ? effectiveAllowedMCPs : nil
            let policySlash: Bool? = supportsSupervisorToolsPolicy && effectiveAllowSlashCommands ? true : nil
            let input = AnpaiAPI.BotInput(name: Self.trimmed(name), avatar: avatar, type: role,
                                         mode: original?.mode ?? (role == "supervisor" ? "resident" : "oneshot"), executors: values,
                                         studio: directory, brief: Self.trimmed(brief),
                                         listen: original?.listen ?? .init(version: 1, rules: []), trust: trust,
                                         allowed_mcps: policyMCPs, allow_slash_commands: policySlash,
                                         workspace: original?.workspace)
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
            allowedMCPs = Set(bot.allowed_mcps ?? [])
            allowSlashCommands = bot.allow_slash_commands ?? false
            baseline = draft
            submitted = false; leftExecutorBoxes = []; effortNeedsChoice = []; pendingEffortSync = []; rowNotice = nil
            error = nil; errorDetail = nil; conflict = false
        } catch {
            let detail = EventModel.errorDetail(error)
            self.error = "没读出来：\(detail.reason)"; errorDetail = detail.detail
        }
    }

    nonisolated static func unavailableDetail(_ reason: String) -> String {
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

/// A refined text-field container for the bot editor: paper surface with a subtle border that shifts
/// to a crisp neutral edge on focus instead of drawing a heavy system blue focus rectangle.
private struct EditorFieldBox<Content: View>: View {
    let focused: Bool
    var minHeight: CGFloat = FormMetrics.fieldHeight
    var cornerRadius: CGFloat = FormMetrics.fieldRadius
    @ViewBuilder let content: () -> Content
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let shape = RoundedRectangle(cornerRadius: cornerRadius, style: .continuous)
        content()
            .font(.system(size: Metrics.chatNote))
            .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
            .focusEffectDisabled()
            .padding(.horizontal, Space.xs)
            .frame(maxWidth: .infinity, minHeight: minHeight, alignment: .leading)
            .background(ChatPalette.surface(.paper, dark: dark), in: shape)
            .overlay {
                shape.strokeBorder(
                    ChatPalette.composerEdge(focused: focused, dark: dark),
                    lineWidth: focused ? 1.25 : 1
                )
                .allowsHitTesting(false).accessibilityHidden(true)
            }
            .animation(Motion.animation(.micro), value: focused)
    }
}

/// Unified CLI executor picker popover: lists all connectors with brand marks, friendly names,
/// availability dots/reasons, preserves any unknown current value, and includes a quiet collapsible
/// custom CLI entry at the bottom for rare or unregistered runners.
struct ExecutorPickerContent: View {
    let editor: BotEditorModel
    let rowID: UUID
    let index: Int
    let onSelect: (String) -> Void
    let onClose: () -> Void
    @State private var showsCustom = false
    @State private var customCLI = ""
    @FocusState private var customFocused: Bool
    @Environment(\.colorScheme) private var scheme

    private var row: BotEditorModel.ExecutorRow? { editor.executors.first { $0.id == rowID } }
    private var currentCLI: String { row?.cli.trimmingCharacters(in: .whitespacesAndNewlines) ?? "" }
    private var currentIsListed: Bool {
        !currentCLI.isEmpty && editor.executorChoices.contains { $0.id == currentCLI }
    }
    private var trimmedCustom: String { customCLI.trimmingCharacters(in: .whitespacesAndNewlines) }

    var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: Space.xs) {
            Text("选择执行者")
                .font(.system(size: Metrics.chatBody, weight: .semibold))
                .padding(.horizontal, Space.xxs)

            ScrollView {
                VStack(alignment: .leading, spacing: 2) {
                    if !currentCLI.isEmpty, !currentIsListed {
                        let current = editor.executorPresentation(for: currentCLI)
                        Text("当前值")
                            .font(.system(size: Metrics.chatCaption))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .padding(.horizontal, Space.s).padding(.top, Space.xxs)
                        executorOptionRow(presentation: current, selected: true, enabled: true) {
                            onClose()
                        }
                    }

                    if editor.executorChoices.isEmpty {
                        Text("读不到执行者列表")
                            .font(.system(size: Metrics.chatNote))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .padding(.horizontal, Space.s).padding(.vertical, Space.xs)
                    } else {
                        ForEach(editor.executorChoices) { choice in
                            let presentation = editor.executorPresentation(for: choice.id)
                            executorOptionRow(
                                presentation: presentation,
                                selected: choice.id == currentCLI,
                                enabled: choice.available
                            ) {
                                onSelect(choice.id)
                                onClose()
                            }
                            .accessibilityIdentifier("bot-executor-\(index)-cli-option-\(choice.id)")
                        }
                    }
                }
            }
            .frame(maxHeight: FormMetrics.popoverListHeight)
            .scrollIndicators(.never, axes: .vertical)

            Hairline()

            VStack(alignment: .leading, spacing: Space.xs) {
                Button {
                    withAnimation(Motion.animation(.micro)) {
                        showsCustom.toggle()
                        if showsCustom {
                            customCLI = currentCLI
                            customFocused = true
                        }
                    }
                } label: {
                    HStack(spacing: Space.xs) {
                        Image(systemName: showsCustom ? "chevron.down" : "terminal")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .frame(width: 16)
                        Text("自定义 CLI…")
                            .font(.system(size: Metrics.chatNote))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        Spacer(minLength: 0)
                    }
                    .padding(.horizontal, Space.s)
                    .frame(maxWidth: .infinity, minHeight: 32, alignment: .leading)
                    .contentShape(Rectangle())
                }
                .buttonStyle(ChatRowButtonStyle())
                .focusEffectDisabled()
                .accessibilityIdentifier("bot-executor-\(index)-cli-custom-toggle")

                if showsCustom {
                    HStack(spacing: Space.xs) {
                        EditorFieldBox(focused: customFocused, minHeight: 32) {
                            TextField("输入 CLI 标识", text: $customCLI)
                                .textFieldStyle(.plain)
                                .focused($customFocused)
                                .onSubmit { applyCustom() }
                                .accessibilityIdentifier("bot-executor-\(index)-cli")
                        }
                        Button("使用") { applyCustom() }
                            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                            .focusEffectDisabled()
                            .disabled(trimmedCustom.isEmpty)
                            .accessibilityIdentifier("bot-executor-\(index)-cli-custom-apply")
                    }
                    .padding(.horizontal, Space.xxs)
                    .transition(Motion.insert(.micro))
                }
            }
        }
        .padding(Space.s)
    }

    private func executorOptionRow(
        presentation: ExecutorPresentation,
        selected: Bool,
        enabled: Bool,
        action: @escaping () -> Void
    ) -> some View {
        let dark = scheme == .dark
        return Button(action: action) {
            HStack(spacing: Space.xs) {
                ExecutorBrandIcon(brand: presentation.brand, size: 15)
                    .frame(width: 20, height: 20)
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: Space.xs) {
                        Text(presentation.displayName)
                            .font(.system(size: Metrics.chatNote, weight: selected ? .semibold : .medium))
                            .foregroundStyle(ChatPalette.ink(enabled ? .primary : .secondary, dark: dark))
                            .lineLimit(1)
                        if let tag = presentation.cliTag {
                            Text(tag)
                                .font(.system(size: 11, design: .monospaced))
                                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                .lineLimit(1)
                        }
                    }
                    if let detail = presentation.unavailableDetail {
                        Text(detail)
                            .font(.system(size: 11))
                            .foregroundStyle(ShellPalette.blockedText(dark))
                            .lineLimit(1)
                    }
                }
                Spacer(minLength: Space.xs)
                Circle()
                    .fill(presentation.available ? ShellPalette.running : ShellPalette.muted(dark))
                    .frame(width: 6, height: 6)
                    .accessibilityHidden(true)
                Image(systemName: "checkmark")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .opacity(selected ? 1 : 0)
            }
            .padding(.horizontal, Space.s)
            .frame(maxWidth: .infinity, minHeight: FormMetrics.popoverRow, alignment: .leading)
            .contentShape(Rectangle())
        }
        .buttonStyle(ChatRowButtonStyle(selected: selected))
        .focusEffectDisabled()
        .disabled(!enabled)
        .accessibilityAddTraits(selected ? [.isSelected] : [])
    }

    private func applyCustom() {
        guard !trimmedCustom.isEmpty else { return }
        editor.leftExecutorBoxes.insert(rowID)
        onSelect(trimmedCustom)
        onClose()
    }
}

/// The model layer: a title with a refresh button, a clean search/custom box that takes focus at once,
/// a top-row custom model action when typing an unlisted valid ID, and the models grouped by provider.
/// Choosing only changes this row's draft; nothing is saved, no session starts and no model is called.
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
    private var customCandidate: String? { ModelCatalog.customCandidate(query: query, sections: sections) }
    private var loading: Bool { row.map { editor.isLoadingCatalog(for: $0) } ?? false }

    var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: Space.xs) {
            HStack(spacing: Space.xs) {
                Text("选择模型")
                    .font(.system(size: Metrics.chatBody, weight: .semibold))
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
                .focusEffectDisabled()
                .help("重新读取模型目录")
                .accessibilityLabel("重新读取模型目录")
                .accessibilityIdentifier("bot-executor-\(index)-model-refresh")
            }

            EditorFieldBox(focused: searching) {
                HStack(spacing: Space.xxs) {
                    Image(systemName: "magnifyingglass")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                        .accessibilityHidden(true)
                    TextField("搜索或输入自定义模型 ID", text: $query)
                        .textFieldStyle(.plain)
                        .focused($searching)
                        .accessibilityIdentifier("bot-executor-\(index)-model-search")
                    ChatFieldClearButton(visible: !query.isEmpty, help: "清空搜索") { query = "" }
                        .focusEffectDisabled()
                }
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

            if !typed.isEmpty, !typedIsID {
                Text("模型 ID 不能有空格或控制字符，也不能以 - 开头")
                    .font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ShellPalette.blockedText(dark))
                    .padding(.horizontal, Space.xxs)
            }

            if let row, editor.catalog(for: row)?.stale == true {
                HStack(spacing: Space.xs) {
                    Text("刷新失败，仍显示上次列表")
                        .font(.system(size: Metrics.chatCaption))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    Spacer(minLength: 0)
                    Button("重试") { Task { await editor.loadCatalog(row: rowID, refresh: true) } }
                        .buttonStyle(TextButtonStyle())
                        .focusEffectDisabled()
                        .accessibilityIdentifier("bot-executor-\(index)-model-retry")
                }
            }

            list(dark: dark)
        }
        .padding(Space.s)
        .onAppear { searching = true }
    }

    private func list(dark: Bool) -> some View {
        let cli = row?.cli ?? ""
        return ScrollView {
            VStack(alignment: .leading, spacing: 2) {
                if let custom = customCandidate {
                    Button { pick(custom) } label: {
                        HStack(spacing: Space.xs) {
                            Image(systemName: "plus.circle.fill")
                                .font(.system(size: 13, weight: .medium))
                                .foregroundStyle(ChatPalette.focus(dark))
                            Text("使用自定义模型：\(DisplayText.clean(custom))")
                                .font(.system(size: Metrics.chatNote, weight: .semibold))
                                .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                                .lineLimit(1)
                                .truncationMode(.middle)
                            Spacer(minLength: 0)
                        }
                        .padding(.horizontal, Space.s)
                        .frame(maxWidth: .infinity, minHeight: FormMetrics.popoverRow, alignment: .leading)
                        .contentShape(Rectangle())
                    }
                    .buttonStyle(ChatRowButtonStyle())
                    .focusEffectDisabled()
                    .accessibilityIdentifier("bot-executor-\(index)-model-manual")

                    if !sections.isEmpty {
                        Hairline().padding(.vertical, Space.xxs)
                    }
                }

                ForEach(sections) { section in
                    Text(section.title)
                        .font(.system(size: Metrics.chatCaption))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .padding(.horizontal, Space.s).padding(.top, Space.xs).padding(.bottom, 2)
                    ForEach(section.models) { model in
                        modelOptionRow(model: model, cli: cli, selected: model.id == row?.model, dark: dark)
                            .accessibilityIdentifier("bot-executor-\(index)-model-option-\(model.id)")
                    }
                }

                if sections.isEmpty, customCandidate == nil {
                    Text(typed.isEmpty ? "这个连接器没有给出模型，可以直接在上方输入自定义 ID" : "没有匹配的模型")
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

    private func modelOptionRow(model: ModelChoice, cli: String, selected: Bool, dark: Bool) -> some View {
        let brand = ModelBrand.detect(model: model.id, cli: cli)
        return Button { pick(model.id) } label: {
            HStack(spacing: Space.xs) {
                if let brand {
                    ModelBrandIcon(brand: brand, size: 13)
                        .frame(width: 16, height: 16)
                }
                Text(DisplayText.clean(model.id))
                    .font(.system(size: Metrics.chatNote, weight: selected ? .semibold : .regular))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .lineLimit(1)
                    .truncationMode(.middle)
                Spacer(minLength: Space.xs)
                Text(model.sourceLabel)
                    .font(.system(size: 11))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .lineLimit(1)
                Image(systemName: "checkmark")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .opacity(selected ? 1 : 0)
            }
            .padding(.horizontal, Space.s)
            .frame(maxWidth: .infinity, minHeight: 36, alignment: .leading)
            .contentShape(Rectangle())
        }
        .buttonStyle(ChatRowButtonStyle(selected: selected))
        .focusEffectDisabled()
        .accessibilityAddTraits(selected ? [.isSelected] : [])
    }

    private func pick(_ id: String) {
        onPick(id)
        onClose()
    }

    private func submit() {
        if flat.indices.contains(highlight) { pick(flat[highlight].id) }
        else if let custom = customCandidate { pick(custom) }
        else if typedIsID { pick(typed) }
    }
}

/// Inline single-row horizontal segmented pill bar for thinking effort levels.
/// Renders only the levels supported by the current CLI/model, with zero popovers and zero blue focus rings.
struct EffortSegmentedBar: View {
    let support: EffortSupport
    let selected: String
    let index: Int
    let onSelect: (String) -> Void
    @Environment(\.colorScheme) private var scheme

    private var normalized: String { selected.trimmingCharacters(in: .whitespacesAndNewlines) }

    var body: some View {
        let dark = scheme == .dark
        Group {
            if support.isAdjustable {
                HStack(spacing: 3) {
                    ForEach(support.levels, id: \.self) { level in
                        let chosen = level == normalized
                        Button { onSelect(level) } label: {
                            Text(EffortSupport.label(level))
                                .font(.system(size: Metrics.chatCaption, weight: chosen ? .semibold : .regular))
                                .foregroundStyle(ChatPalette.ink(chosen ? .primary : .secondary, dark: dark))
                                .lineLimit(1)
                                .frame(maxWidth: .infinity, minHeight: 28)
                                .background {
                                    if chosen {
                                        Capsule()
                                            .fill(dark ? ChatPalette.surface(.selected, dark: true) : ChatPalette.surface(.paper, dark: false))
                                            .overlay {
                                                Capsule()
                                                    .strokeBorder(dark ? Color.white.opacity(0.08) : ChatPalette.edge(false).opacity(0.6), lineWidth: 0.75)
                                            }
                                            .shadow(color: .black.opacity(dark ? 0.18 : 0.07), radius: 2, y: 1)
                                    }
                                }
                                .contentShape(Capsule())
                        }
                        .buttonStyle(ChatButtonStyle(radius: 14))
                        .focusEffectDisabled()
                        .accessibilityAddTraits(chosen ? [.isSelected] : [])
                        .accessibilityIdentifier("bot-executor-\(index)-effort-\(level)")
                    }
                }
                .padding(3)
                .background(
                    Capsule()
                        .fill(dark ? ChatPalette.surface(.paper, dark: true) : ChatPalette.surface(.bubble, dark: false))
                )
                .overlay {
                    Capsule()
                        .strokeBorder(ChatPalette.line(dark), lineWidth: 1)
                        .allowsHitTesting(false).accessibilityHidden(true)
                }
                .animation(Motion.animation(.micro), value: normalized)
            } else {
                HStack(spacing: Space.xs) {
                    Text(EffortSupport.label(support.levels.first ?? "default"))
                        .font(.system(size: Metrics.chatCaption, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .padding(.horizontal, Space.s)
                        .frame(height: 26)
                        .background(
                            Capsule()
                                .fill(dark ? ChatPalette.surface(.paper, dark: true) : ChatPalette.surface(.bubble, dark: false))
                        )
                        .overlay {
                            Capsule()
                                .strokeBorder(ChatPalette.line(dark), lineWidth: 1)
                                .allowsHitTesting(false).accessibilityHidden(true)
                        }
                    Text("默认（该执行者不支持调整思考程度）")
                        .font(.system(size: Metrics.chatCaption))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                        .lineLimit(1)
                    Spacer(minLength: 0)
                }
                .frame(minHeight: 32)
                .accessibilityElement(children: .combine)
                .accessibilityIdentifier("bot-executor-\(index)-effort-readonly")
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("bot-executor-\(index)-effort")
    }
}

/// Kept for compatibility with tests or callers referencing the popover effort picker directly.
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
                    .focusEffectDisabled()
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
                    .focusEffectDisabled()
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
                    .focusEffectDisabled()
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

/// Compatibility track control (with system blue focus box disabled).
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
        .focusEffectDisabled()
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

    private var previewAvatarStyle: AvatarStyle {
        let trimmed = editor.name.trimmingCharacters(in: .whitespacesAndNewlines)
        return BotAvatarStyle.resolve(
            id: editor.original?.id ?? (trimmed.isEmpty ? "preview" : trimmed),
            type: editor.role,
            avatar: editor.avatar,
            dark: dark
        )
    }

    private var sheetTitle: String {
        if let original = editor.original {
            let prefix = BotAvatarStyle.supervisorTypes.contains(original.type) ? "主管设定" : "员工设定"
            return "\(prefix) · \(DisplayText.clean(original.name))"
        }
        return BotAvatarStyle.supervisorTypes.contains(editor.role) ? "新建主管" : "新建员工"
    }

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
        .task(id: editor.supportsSupervisorToolsPolicy) {
            if editor.supportsSupervisorToolsPolicy, (!editor.localMCPsLoaded || editor.localMCPsError != nil) {
                await editor.loadLocalMCPs()
            }
        }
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
            HStack(spacing: Space.s) {
                Text(sheetTitle)
                    .font(.system(size: 16, weight: .semibold))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .lineLimit(1)
                    .truncationMode(.tail)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, Space.l)
            .padding(.top, Space.m)
            .padding(.bottom, Space.s)

            Hairline()

            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: Space.m) {
                        form.disabled(editor.busy || editor.retryAvailable)
                        feedback
                    }
                    .padding(.horizontal, Space.l)
                    .padding(.vertical, Space.m)
                }
                .onChange(of: editor.focusTick) { _, _ in
                    guard let field = editor.focusRequest else { return }
                    focus = field
                    proxy.scrollTo(field)
                }
            }

            Hairline()
            footer.padding(.horizontal, Space.l).padding(.vertical, Space.s)
        }
        .frame(width: 580)
        .frame(idealHeight: 610, maxHeight: 700)
        .background(ChatPalette.surface(.paper, dark: dark))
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
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: Space.s) {
                if editor.original != nil {
                    BotAvatar(style: previewAvatarStyle, size: Metrics.rowIcon)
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
                        .focusEffectDisabled()
                        .disabled(editor.closeDisposition == .blocked)
                        .accessibilityIdentifier("bot-cancel")
                }
            } else {
                Button("还原") { editor.discardChanges() }
                    .buttonStyle(ChatSecondaryButtonStyle())
                    .focusEffectDisabled()
                    .disabled(!editor.isDirty || editor.busy || editor.retryAvailable)
                    .accessibilityIdentifier("bot-reset")
            }
            if editor.conflict {
                Button("载入最新") { Task { await editor.loadLatest() } }
                    .buttonStyle(ChatSecondaryButtonStyle())
                    .focusEffectDisabled()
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
            .focusEffectDisabled()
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
        return VStack(alignment: .leading, spacing: Space.m) {
            // MARK: Basic info
            VStack(alignment: .leading, spacing: Space.s) {
                HStack(alignment: .bottom, spacing: Space.s) {
                    BotAvatar(style: previewAvatarStyle, size: 38)
                        .padding(.bottom, 1)
                        .accessibilityHidden(true)

                    field("名称") {
                        input(focused: focus == .name) {
                            HStack(spacing: Space.xxs) {
                                TextField("员工名称", text: $editor.name, prompt: Text("起个容易辨认的名字"))
                                    .focused($focus, equals: .name)
                                    .accessibilityIdentifier("bot-name")
                                ChatFieldClearButton(visible: !editor.name.isEmpty, help: "清空名称") { editor.name = "" }
                                    .focusEffectDisabled()
                            }
                        }
                    }
                    .frame(maxWidth: .infinity)
                    .id(BotEditorModel.Field.name)

                    field("类型") {
                        rolePicker
                    }
                    .frame(width: 120)
                }
                hint(.name, id: "bot-name-error")

                if !BotAvatarStyle.supervisorTypes.contains(editor.role) {
                    avatarPicker
                }
            }

            // MARK: Workspace & Brief
            VStack(alignment: .leading, spacing: Space.s) {
                field("工作目录") {
                    HStack(spacing: Space.xs) {
                        input(focused: focus == .studio) {
                            HStack(spacing: Space.xxs) {
                                TextField("工作目录", text: $editor.studio, prompt: Text("工作区内的目录"))
                                    .focused($focus, equals: .studio)
                                    .accessibilityIdentifier("bot-studio")
                                ChatFieldClearButton(visible: !editor.studio.isEmpty, help: "清空工作目录") { editor.studio = "" }
                                    .focusEffectDisabled()
                            }
                        }
                        Button("选择…", action: chooseDirectory)
                            .buttonStyle(ChatSecondaryButtonStyle())
                            .focusEffectDisabled()
                            .accessibilityIdentifier("bot-studio-choose")
                    }
                    hint(.studio, id: "bot-studio-error")
                }
                .id(BotEditorModel.Field.studio)

                VStack(alignment: .leading, spacing: Space.xxs) {
                    HStack(spacing: Space.xs) {
                        Text("说明")
                            .font(.system(size: Metrics.chatCaption))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .accessibilityHidden(true)
                        Spacer(minLength: 0)
                        Button(action: chooseBriefFile) {
                            HStack(spacing: 3) {
                                Image(systemName: "doc.text")
                                    .font(.system(size: 10.5, weight: .medium))
                                Text("选择文件…")
                                    .font(.system(size: 11.5, weight: .medium))
                            }
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .padding(.horizontal, Space.xs)
                            .frame(height: 22)
                            .overlay {
                                RoundedRectangle(cornerRadius: 6, style: .continuous)
                                    .strokeBorder(ChatPalette.line(dark))
                                    .allowsHitTesting(false).accessibilityHidden(true)
                            }
                        }
                        .buttonStyle(ChatButtonStyle(radius: 6))
                        .focusEffectDisabled()
                        .help("选择本地 Markdown 或文本说明文件")
                        .accessibilityIdentifier("bot-brief-choose")
                    }
                    input(focused: focus == .brief, minHeight: 54) {
                        TextField("说明", text: $editor.brief, prompt: Text("简述职责，或选择本地 .md 相对路径"), axis: .vertical)
                            .lineLimit(2...4)
                            .padding(.vertical, 6)
                            .focused($focus, equals: .brief)
                            .accessibilityIdentifier("bot-brief")
                    }
                    hint(.brief, id: "bot-brief-error")
                }
                .id(BotEditorModel.Field.brief)
            }

            // MARK: Executors
            VStack(alignment: .leading, spacing: Space.xs) {
                HStack(spacing: Space.xs) {
                    Text(editor.executors.count > 1 ? "执行者顺序" : "执行者")
                        .font(.system(size: Metrics.chatNote, weight: .semibold))
                        .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    if editor.executors.count > 1 {
                        Text("\(editor.executors.count) 项")
                            .font(.system(size: 11))
                            .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    }
                    Spacer(minLength: 0)
                }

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
                    HStack(spacing: Space.xxs) {
                        Image(systemName: "plus")
                            .font(.system(size: 11, weight: .semibold))
                        Text("添加备用执行者")
                            .font(.system(size: Metrics.chatCaption, weight: .medium))
                    }
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    .padding(.horizontal, Space.s)
                    .frame(height: 30)
                    .overlay {
                        RoundedRectangle(cornerRadius: 8, style: .continuous)
                            .strokeBorder(ChatPalette.edge(dark), style: StrokeStyle(lineWidth: 1, dash: [4, 3]))
                            .allowsHitTesting(false).accessibilityHidden(true)
                    }
                }
                .buttonStyle(ChatButtonStyle(radius: 8))
                .focusEffectDisabled()
                .accessibilityIdentifier("bot-executor-add")
            }
            .id(BotEditorModel.Field.executors)

            // MARK: Supervisor tools & MCP whitelist (owner human supervisor only)
            if editor.supportsSupervisorToolsPolicy {
                supervisorToolsSection
            }
        }
    }

    private var supervisorToolsSection: some View {
        @Bindable var editor = self.editor
        return VStack(alignment: .leading, spacing: Space.xs) {
            Text("权限与工具")
                .font(.system(size: Metrics.chatNote, weight: .semibold))
                .foregroundStyle(ChatPalette.ink(.primary, dark: dark))

            VStack(alignment: .leading, spacing: Space.s) {
                HStack(alignment: .top, spacing: Space.s) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text("允许 / 指令与本机 Skills")
                            .font(.system(size: Metrics.chatNote, weight: .medium))
                            .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                        Text("仅对本机 owner 人类主管生效，外部事件会话始终强隔离")
                            .font(.system(size: Metrics.chatCaption))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .fixedSize(horizontal: false, vertical: true)
                    }
                    Spacer(minLength: Space.s)
                    Toggle("", isOn: $editor.allowSlashCommands)
                        .labelsHidden()
                        .toggleStyle(.switch)
                        .controlSize(.small)
                        .accessibilityLabel("允许 / 指令与本机 Skills")
                        .accessibilityIdentifier("bot-allow-slash-commands")
                }

                Hairline()

                VStack(alignment: .leading, spacing: Space.xs) {
                    HStack(spacing: Space.xs) {
                        Text("本机 MCP 白名单")
                            .font(.system(size: Metrics.chatCaption, weight: .medium))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        if !editor.allowedMCPs.isEmpty {
                            Text("已选 \(editor.allowedMCPs.count) 项")
                                .font(.system(size: 11))
                                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                        }
                        Spacer(minLength: 0)
                        if editor.localMCPsLoading {
                            ProgressView().controlSize(.small)
                        } else if editor.localMCPsError != nil {
                            Button("重试") { Task { await editor.loadLocalMCPs() } }
                                .buttonStyle(TextButtonStyle())
                                .focusEffectDisabled()
                                .accessibilityIdentifier("bot-mcp-retry")
                        }
                    }

                    if let mcpError = editor.localMCPsError {
                        Text(mcpError)
                            .font(.system(size: Metrics.chatCaption))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("bot-mcp-error")
                    }

                    if editor.mcpChoices.isEmpty {
                        if editor.localMCPsLoaded && editor.localMCPsError == nil {
                            Text("本机暂未扫描到可用 MCP 服务")
                                .font(.system(size: Metrics.chatCaption))
                                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                .accessibilityIdentifier("bot-mcp-empty")
                        }
                    } else {
                        let primaryCLI = editor.executors.first?.cli ?? ""
                        VStack(alignment: .leading, spacing: 4) {
                            ForEach(editor.mcpChoices) { item in
                                mcpOptionRow(item, primaryCLI: primaryCLI)
                            }
                        }
                    }
                }
            }
            .padding(Space.s)
            .background(ChatPalette.surface(.card, dark: dark),
                        in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .strokeBorder(ChatPalette.edge(dark))
                    .allowsHitTesting(false).accessibilityHidden(true)
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("bot-supervisor-tools-section")
    }

    private func mcpOptionRow(_ item: LocalMCPChoice, primaryCLI: String) -> some View {
        let checked = editor.isMCPAllowed(item.name)
        let riskWarning = item.riskWarning
        let sourceNotice = item.missingSourceNotice(forCLI: primaryCLI)
        return Button {
            editor.toggleAllowedMCP(item.name)
        } label: {
            VStack(alignment: .leading, spacing: 0) {
                HStack(spacing: Space.xs) {
                    Image(systemName: checked ? "checkmark.square.fill" : "square")
                        .font(.system(size: 13.5, weight: .medium))
                        .foregroundStyle(checked ? ChatPalette.focus(dark) : ChatPalette.ink(.mute, dark: dark))
                        .frame(width: 16, height: 16)
                        .accessibilityHidden(true)

                    Text(DisplayText.clean(item.name))
                        .font(.system(size: Metrics.chatNote, weight: checked ? .semibold : .regular, design: .monospaced))
                        .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                        .lineLimit(1)
                        .truncationMode(.middle)

                    Spacer(minLength: Space.xs)

                    if !item.detectedLocally {
                        Text("未在本机检出")
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundStyle(ShellPalette.blockedText(dark))
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(ChatTone.warning.hint(dark: dark) ?? .clear, in: Capsule())
                            .lineLimit(1)
                    }

                    ForEach(item.sources, id: \.self) { source in
                        Text(LocalMCPChoice.sourceLabel(source))
                            .font(.system(size: 10.5, weight: .medium))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .padding(.horizontal, 6)
                            .padding(.vertical, 2)
                            .background(ChatPalette.surface(.bubble, dark: dark), in: Capsule())
                            .overlay {
                                Capsule()
                                    .strokeBorder(ChatPalette.line(dark), lineWidth: 0.75)
                                    .allowsHitTesting(false).accessibilityHidden(true)
                            }
                            .lineLimit(1)
                    }

                    if let transport = item.transportLabel {
                        Text(transport)
                            .font(.system(size: 10.5, design: .monospaced))
                            .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                            .lineLimit(1)
                    }
                }
                .frame(minHeight: 30)

                if riskWarning != nil || sourceNotice != nil {
                    VStack(alignment: .leading, spacing: 2) {
                        if let riskWarning {
                            Text(riskWarning)
                                .font(.system(size: Metrics.chatCaption))
                                .foregroundStyle(ShellPalette.warningText(dark))
                                .fixedSize(horizontal: false, vertical: true)
                        }
                        if let sourceNotice {
                            Text(sourceNotice)
                                .font(.system(size: Metrics.chatCaption, weight: checked ? .medium : .regular))
                                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                    .padding(.leading, 16 + Space.xs)
                    .padding(.bottom, Space.xs)
                }
            }
            .padding(.horizontal, Space.xs)
            .frame(maxWidth: .infinity, alignment: .leading)
            .contentShape(Rectangle())
        }
        .buttonStyle(ChatRowButtonStyle(selected: checked))
        .focusEffectDisabled()
        .accessibilityLabel(item.name)
        .accessibilityValue(checked ? "已启用" : "未启用")
        .accessibilityHint([riskWarning, sourceNotice].compactMap { $0 }.joined(separator: "。"))
        .accessibilityAddTraits(checked ? [.isSelected] : [])
        .accessibilityIdentifier("bot-mcp-option-\(item.name)")
    }

    private var rolePicker: some View {
        let isOpen = pickerBinding("role")
        return Button { isOpen.wrappedValue.toggle() } label: {
            HStack(spacing: Space.xxs) {
                Text(editor.roleTitle.isEmpty ? "选一个类型" : editor.roleTitle)
                    .font(.system(size: Metrics.chatNote))
                    .foregroundStyle(editor.roleTitle.isEmpty ? ChatPalette.ink(.mute, dark: dark) : ChatPalette.ink(.primary, dark: dark))
                    .lineLimit(1)
                Spacer(minLength: Space.xxs)
                Image(systemName: "chevron.down")
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
            }
            .padding(.horizontal, Space.xs)
            .frame(maxWidth: .infinity, minHeight: FormMetrics.fieldHeight)
            .background(ChatPalette.surface(.paper, dark: dark),
                        in: RoundedRectangle(cornerRadius: FormMetrics.fieldRadius, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: FormMetrics.fieldRadius, style: .continuous)
                    .strokeBorder(ChatPalette.composerEdge(focused: isOpen.wrappedValue, dark: dark),
                                  lineWidth: isOpen.wrappedValue ? 1.25 : 1)
                    .allowsHitTesting(false).accessibilityHidden(true)
            }
        }
        .buttonStyle(ChatButtonStyle(radius: FormMetrics.fieldRadius))
        .focusEffectDisabled()
        .popover(isPresented: isOpen, arrowEdge: .bottom) {
            VStack(spacing: 0) {
                ChoiceRow(title: "主管", selected: editor.role == "supervisor") {
                    editor.role = "supervisor"
                    openPicker = nil
                }
                .focusEffectDisabled()
                .accessibilityIdentifier("bot-role-lead")
                ChoiceRow(title: "执行员", selected: editor.role == "worker") {
                    editor.role = "worker"
                    openPicker = nil
                }
                .focusEffectDisabled()
                .accessibilityIdentifier("bot-role-worker")
                ChoiceRow(title: "验收员", selected: editor.role == "reviewer") {
                    editor.role = "reviewer"
                    openPicker = nil
                }
                .focusEffectDisabled()
                .accessibilityIdentifier("bot-role-reviewer")
                if !["supervisor", "worker", "reviewer"].contains(editor.role) {
                    ChoiceRow(title: DisplayText.clean(editor.role), selected: true) {
                        openPicker = nil
                    }
                    .focusEffectDisabled()
                    .accessibilityIdentifier("bot-role-\(editor.role)")
                }
            }
            .padding(Space.xs)
            .frame(width: 180)
            .choicePopoverSurface()
        }
        .accessibilityLabel("类型")
        .accessibilityIdentifier("bot-role")
    }

    private func executorCard(_ binding: Binding<BotEditorModel.ExecutorRow>, id: UUID, index: Int) -> some View {
        let row = binding.wrappedValue
        let presentation = editor.executorPresentation(for: row.cli)
        let support = editor.effortSupport(for: row)
        let cliOpen = pickerBinding("cli-\(id.uuidString)")
        let modelOpen = pickerBinding("model-\(id.uuidString)")
        let modelText = row.model.trimmingCharacters(in: .whitespacesAndNewlines)
        let modelBrand = modelText.isEmpty ? nil : ModelBrand.detect(model: modelText, cli: row.cli)

        return VStack(alignment: .leading, spacing: Space.s) {
            // Row 1: Unified CLI selector + optional multi-row order actions
            VStack(alignment: .leading, spacing: Space.xxs) {
                HStack(spacing: Space.xs) {
                    Text(editor.executors.count > 1 ? "执行者 #\(index + 1)\(index == 0 ? " · 主" : " · 备")" : "执行者（CLI）")
                        .font(.system(size: Metrics.chatCaption))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    Spacer(minLength: 0)
                    if editor.executors.count > 1 {
                        HStack(spacing: 2) {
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
                    }
                }

                Button { cliOpen.wrappedValue.toggle() } label: {
                    HStack(spacing: Space.xs) {
                        if !presentation.id.isEmpty {
                            ExecutorBrandIcon(brand: presentation.brand, size: 14)
                                .frame(width: 18, height: 18)
                            Text(presentation.displayName)
                                .font(.system(size: Metrics.chatNote, weight: .medium))
                                .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                                .lineLimit(1)
                            if let tag = presentation.cliTag {
                                Text(tag)
                                    .font(.system(size: 11, design: .monospaced))
                                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                    .lineLimit(1)
                            }
                            if let detail = presentation.unavailableDetail {
                                Text(detail)
                                    .font(.system(size: 11))
                                    .foregroundStyle(ShellPalette.blockedText(dark))
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 1.5)
                                    .background(ChatTone.failure.hint(dark: dark) ?? .clear, in: Capsule())
                                    .lineLimit(1)
                            } else if editor.connectorsLoaded {
                                Circle()
                                    .fill(ShellPalette.running)
                                    .frame(width: 6, height: 6)
                                    .accessibilityHidden(true)
                            }
                        } else {
                            Text("选择执行者")
                                .font(.system(size: Metrics.chatNote))
                                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                .lineLimit(1)
                        }
                        Spacer(minLength: Space.xs)
                        Image(systemName: "chevron.down")
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    }
                    .padding(.horizontal, Space.xs)
                    .frame(maxWidth: .infinity, minHeight: FormMetrics.fieldHeight)
                    .background(ChatPalette.surface(.paper, dark: dark),
                                in: RoundedRectangle(cornerRadius: FormMetrics.fieldRadius, style: .continuous))
                    .overlay {
                        RoundedRectangle(cornerRadius: FormMetrics.fieldRadius, style: .continuous)
                            .strokeBorder(ChatPalette.composerEdge(focused: cliOpen.wrappedValue, dark: dark),
                                          lineWidth: cliOpen.wrappedValue ? 1.25 : 1)
                            .allowsHitTesting(false).accessibilityHidden(true)
                    }
                }
                .buttonStyle(ChatButtonStyle(radius: FormMetrics.fieldRadius))
                .focusEffectDisabled()
                .popover(isPresented: cliOpen, arrowEdge: .bottom) {
                    ExecutorPickerContent(
                        editor: editor,
                        rowID: id,
                        index: index,
                        onSelect: { chosen in
                            editor.chooseExecutor(chosen, row: id)
                            Task { await editor.loadCatalog(row: id) }
                        },
                        onClose: { openPicker = nil }
                    )
                    .frame(width: FormMetrics.popoverWidth)
                    .choicePopoverSurface()
                }
                .accessibilityLabel("执行者")
                .accessibilityValue(presentation.id.isEmpty ? "未选择" : presentation.displayName)
                .accessibilityIdentifier("bot-executor-\(index)-cli-menu")

                hint(.cli(id), id: "bot-executor-\(index)-error")
            }
            .id(BotEditorModel.Field.cli(id))

            // Row 2: Full-width unified model combobox
            field("模型") {
                ZStack(alignment: .trailing) {
                    Button { modelOpen.wrappedValue.toggle() } label: {
                        HStack(spacing: Space.xs) {
                            if let modelBrand {
                                ModelBrandIcon(brand: modelBrand, size: 13)
                                    .frame(width: 16, height: 16)
                            }
                            Text(modelText.isEmpty ? "选择或输入模型" : DisplayText.clean(modelText))
                                .font(.system(size: Metrics.chatNote))
                                .foregroundStyle(modelText.isEmpty ? ChatPalette.ink(.mute, dark: dark) : ChatPalette.ink(.primary, dark: dark))
                                .lineLimit(1)
                                .truncationMode(.middle)
                            Spacer(minLength: Space.xs)
                            if !modelText.isEmpty {
                                Color.clear.frame(width: 22, height: 1)
                            }
                            Image(systemName: "chevron.down")
                                .font(.system(size: 11, weight: .medium))
                                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        }
                        .padding(.horizontal, Space.xs)
                        .frame(maxWidth: .infinity, minHeight: FormMetrics.fieldHeight)
                        .background(ChatPalette.surface(.paper, dark: dark),
                                    in: RoundedRectangle(cornerRadius: FormMetrics.fieldRadius, style: .continuous))
                        .overlay {
                            RoundedRectangle(cornerRadius: FormMetrics.fieldRadius, style: .continuous)
                                .strokeBorder(ChatPalette.composerEdge(focused: modelOpen.wrappedValue, dark: dark),
                                              lineWidth: modelOpen.wrappedValue ? 1.25 : 1)
                                .allowsHitTesting(false).accessibilityHidden(true)
                        }
                    }
                    .buttonStyle(ChatButtonStyle(radius: FormMetrics.fieldRadius))
                    .focusEffectDisabled()
                    .popover(isPresented: modelOpen, arrowEdge: .bottom) {
                        ModelPickerContent(
                            editor: editor,
                            rowID: id,
                            index: index,
                            onPick: { editor.chooseModel($0, row: id) },
                            onClose: { openPicker = nil }
                        )
                        .frame(width: 400)
                        .choicePopoverSurface()
                    }
                    .accessibilityLabel("模型")
                    .accessibilityValue(modelText)
                    .accessibilityIdentifier("bot-executor-\(index)-model-menu")

                    if !modelText.isEmpty {
                        ChatFieldClearButton(visible: true, help: "清空模型") {
                            editor.chooseModel("", row: id)
                        }
                        .focusEffectDisabled()
                        .padding(.trailing, 26)
                        .accessibilityIdentifier("bot-executor-\(index)-model-clear")
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityValue(row.model)
                .accessibilityIdentifier("bot-executor-\(index)-model")

                hint(.model(id), id: "bot-executor-\(index)-model-error")
            }
            .id(BotEditorModel.Field.model(id))

            // Row 3: Inline horizontal segmented thinking-effort pill bar (zero popovers, zero blue focus box)
            field("思考程度") {
                EffortSegmentedBar(support: support, selected: row.effort, index: index) { level in
                    editor.chooseEffort(level, row: id)
                }
                hint(.effort(id), id: "bot-executor-\(index)-effort-error")
                if let notice = editor.effortNotice(for: row) {
                    Text(notice)
                        .font(.caption)
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .fixedSize(horizontal: false, vertical: true)
                        .accessibilityIdentifier("bot-executor-\(index)-effort-note")
                }
            }
            .id(BotEditorModel.Field.effort(id))
        }
        .accessibilityElement(children: .contain)
        .padding(Space.s)
        .background(ChatPalette.surface(.card, dark: dark),
                    in: RoundedRectangle(cornerRadius: 12, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(ChatPalette.edge(dark))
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
                .focusEffectDisabled()
                .disabled(editor.archiveDisposition == .blocked)
                .accessibilityIdentifier("bot-archive-toggle")
            }
            Spacer()
            Button("取消", action: requestClose)
                .buttonStyle(ChatSecondaryButtonStyle())
                .focusEffectDisabled()
                .keyboardShortcut(.cancelAction)
                .disabled(editor.closeDisposition == .blocked)
                .accessibilityIdentifier("bot-cancel")
            if editor.conflict {
                Button("载入最新") { Task { await editor.loadLatest() } }
                    .buttonStyle(ChatSecondaryButtonStyle())
                    .focusEffectDisabled()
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
            .focusEffectDisabled()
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
        let previewStyle = previewAvatarStyle
        let activePair = editor.selectedAvatarPair
        let isAuto = editor.avatar == BotAvatarStyle.defaultAvatar
        return field("头像样式") {
            VStack(alignment: .leading, spacing: Space.xs) {
                HStack(spacing: Space.xs) {
                    Button {
                        editor.selectAvatarAuto()
                    } label: {
                        Text("自动")
                            .font(.system(size: Metrics.chatCaption, weight: isAuto ? .semibold : .regular))
                            .padding(.horizontal, Space.xs)
                            .frame(height: 26)
                    }
                    .buttonStyle(ChatButtonStyle(selected: isAuto, radius: 7))
                    .focusEffectDisabled()
                    .accessibilityIdentifier("bot-avatar-auto")

                    HStack(spacing: 4) {
                        ForEach(AvatarShape.staff, id: \.rawValue) { shape in
                            let chosen = activePair?.shape == shape
                            Button {
                                editor.selectAvatarShape(shape)
                            } label: {
                                BotAvatar(style: AvatarStyle(shape: shape, fill: previewStyle.fill, eyes: AvatarStyle.white), size: 20)
                                    .frame(width: 26, height: 26)
                            }
                            .buttonStyle(ChatButtonStyle(selected: chosen, radius: 7))
                            .focusEffectDisabled()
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
                                .frame(width: 16, height: 16)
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
                        .focusEffectDisabled()
                        .accessibilityLabel(tint.rawValue)
                        .accessibilityIdentifier("bot-avatar-tint-\(tint.rawValue)")
                    }
                    Spacer(minLength: 0)
                }
            }
            .padding(Space.s)
            .background(ChatPalette.surface(.card, dark: dark),
                        in: RoundedRectangle(cornerRadius: 12, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: 12, style: .continuous)
                    .strokeBorder(ChatPalette.edge(dark))
                    .allowsHitTesting(false).accessibilityHidden(true)
            }
        }
    }

    private func input<Content: View>(focused: Bool = false, minHeight: CGFloat = FormMetrics.fieldHeight,
                                      @ViewBuilder content: @escaping () -> Content) -> some View {
        EditorFieldBox(focused: focused, minHeight: minHeight) {
            content().textFieldStyle(.plain)
        }
    }

    private func executorAction(_ title: String, symbol: String, id: String, action: @escaping () -> Void) -> some View {
        Button {
            withAnimation(Motion.animation(.standard)) { action() }
        } label: {
            Image(systemName: symbol)
                .font(.system(size: 11.5, weight: .medium))
                .frame(width: 24, height: 24)
        }
        .buttonStyle(RowButtonStyle())
        .focusEffectDisabled()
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

    private func chooseBriefFile() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = false
        panel.canChooseFiles = true
        panel.allowsMultipleSelection = false
        var types: [UTType] = [.plainText]
        if let markdown = UTType(filenameExtension: "md") {
            types.insert(markdown, at: 0)
        }
        panel.allowedContentTypes = types
        let root = WorkspacePath.root()
        if let relative = WorkspacePath.relative(editor.studio, workspace: root) {
            panel.directoryURL = root.appendingPathComponent(relative, isDirectory: true)
        } else {
            panel.directoryURL = root
        }
        guard panel.runModal() == .OK, let url = panel.url else { return }
        editor.brief = WorkspacePath.displayPickedFile(url, workspace: root)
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
