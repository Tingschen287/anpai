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

/// Unconfirmed saves outlive the sheet: the same key and body are retried, so a
/// lost reply never creates a second bot. One slot per bot ("new" for creation).
@MainActor @Observable
final class PendingBotWriteStore {
    static let shared = PendingBotWriteStore(defaults: .standard)
    private static let storageKey = "anpai.bot-editor.unconfirmed-saves"
    @ObservationIgnored private let defaults: UserDefaults?
    private var slots: [String: BotEditorModel.PendingWrite]
    /// Which request key is on the wire right now, per slot. Not persisted: a restart has nothing in flight.
    private var sending: [String: String] = [:]
    init(defaults: UserDefaults? = nil) {
        self.defaults = defaults
        slots = defaults?.data(forKey: Self.storageKey)
            .flatMap { try? JSONDecoder().decode([String: BotEditorModel.PendingWrite].self, from: $0) } ?? [:]
    }
    func pending(_ slot: String) -> BotEditorModel.PendingWrite? { slots[slot] }
    func set(_ value: BotEditorModel.PendingWrite?, for slot: String) {
        slots[slot] = value
        persist()
    }
    /// Clears the slot only if it still holds this request: a late receipt must not drop a newer save's record.
    func clear(_ slot: String, ifKey key: String) {
        guard slots[slot]?.key == key else { return }
        slots[slot] = nil
        persist()
    }
    func isSending(_ slot: String) -> Bool { sending[slot] != nil }
    func begin(_ slot: String, key: String) { sending[slot] = key }
    func end(_ slot: String, key: String) { if sending[slot] == key { sending[slot] = nil } }
    private func persist() {
        guard let defaults else { return }
        if let data = try? JSONEncoder().encode(slots) { defaults.set(data, forKey: Self.storageKey) }
    }
}

@MainActor @Observable
final class BotEditorModel {
    enum Field: Hashable { case name, studio, brief, executors, cli(UUID), model(UUID), effort(UUID) }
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
    struct PendingWrite: Codable, Equatable {
        let input: AnpaiAPI.BotInput, key: String, botID: String?, version: Int?
    }
    private struct ConnectorList: Decodable, Sendable {
        let items: [AnpaiAPI.Connector]
    }
    private struct BotList: Decodable, Sendable {
        let items: [AnpaiAPI.Bot]
    }
    let client: APIClient
    private let store: PendingBotWriteStore
    private(set) var original: AnpaiAPI.Bot?
    var name: String
    var role: String
    var studio: String
    var brief: String
    var executors: [ExecutorRow]
    /// One message for what no single box owns (service outcomes). Box-level hints come from `problems`.
    var error: String?
    var errorDetail: String?
    var busy = false
    /// The service says someone else changed this employee first.
    var conflict = false
    private(set) var connectors: [AnpaiAPI.Connector] = []
    private(set) var connectorsLoaded = false
    private var existingBots: [AnpaiAPI.Bot] = []
    /// Hints stay hidden until the first press of 保存.
    private(set) var submitted = false
    var leftExecutorBoxes: Set<UUID> = []
    private(set) var focusRequest: Field?
    private(set) var focusTick = 0
    private var rowNotice: (row: UUID, cli: String, text: String)?
    /// The service named a particular executor row; its sentence is shown under that row, not at the bottom.
    var errorShownInRow: Bool { rowNotice != nil }
    private var slot: String { original?.id ?? "new" }
    /// The unconfirmed save lives in the store only, so every editor of this employee sees the same one.
    private var pending: PendingWrite? { store.pending(slot) }
    var retryAvailable: Bool { pending != nil }
    /// This editor, or an earlier one of the same employee that was closed, still has a request on the wire.
    var isBusy: Bool { busy || store.isSending(slot) }

    init(client: APIClient, bot: AnpaiAPI.Bot?, store: PendingBotWriteStore = PendingBotWriteStore()) {
        self.client = client; self.store = store; original = bot
        name = bot?.name ?? ""; role = bot?.type ?? "supervisor"
        studio = bot.map { WorkspacePath.display($0.studio) } ?? "~/ai"
        brief = bot?.brief ?? ""
        executors = bot?.executors.map { ExecutorRow(cli: $0.cli, model: $0.model, effort: $0.effort, source: $0) }
            ?? [ExecutorRow(cli: "claude-code", model: "sonnet", effort: "high")]
        if let saved = store.pending(bot?.id ?? "new") {
            // An earlier save never got an answer. Show what it carried; 再试一次 sends it again unchanged.
            name = saved.input.name; role = saved.input.type; brief = saved.input.brief
            studio = WorkspacePath.display(saved.input.studio)
            executors = saved.input.executors.map { ExecutorRow(cli: $0.cli, model: $0.model, effort: $0.effort, source: $0) }
            error = "上次没确认保存成功"; reopenedNotice = true
        }
    }

    // MARK: choices

    func load() async {
        async let list = try? client.get(["v1", "connectors"], as: ConnectorList.self)
        async let bots = try? client.get(["v1", "bots"], as: BotList.self)
        let (loadedList, loadedBots) = await (list, bots)
        if let loadedList { connectors = loadedList.items; connectorsLoaded = true }
        if let loadedBots { existingBots = loadedBots.items }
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
    var isDirty: Bool {
        guard let original else { return true }
        return name != original.name || role != original.type || studio != WorkspacePath.display(original.studio)
            || brief != original.brief
            || executors.map({ [$0.cli, $0.model, $0.effort] }) != original.executors.map({ [$0.cli, $0.model, $0.effort] })
    }

    // MARK: saving

    func save() async -> AnpaiAPI.Bot? {
        guard !isBusy else { return nil }
        if pending == nil {
            submitted = true
            error = nil; errorDetail = nil; conflict = false; rowNotice = nil
            if let first = firstProblem {
                focusRequest = first; focusTick += 1
                return nil
            }
            let directory = WorkspacePath.relative(studio) ?? studio
            let values = executors.map { AnpaiAPI.Executor(cli: Self.trimmed($0.cli), model: Self.trimmed($0.model), effort: Self.trimmed($0.effort), reasoning: $0.reasoning) }
            let input = AnpaiAPI.BotInput(name: Self.trimmed(name), avatar: original?.avatar ?? "circle", type: role,
                                         mode: original?.mode ?? (role == "supervisor" ? "resident" : "oneshot"), executors: values,
                                         studio: directory, brief: Self.trimmed(brief),
                                         listen: original?.listen ?? .init(version: 1, rules: []), trust: original?.trust ?? "owner")
            store.set(PendingWrite(input: input, key: UUID().uuidString, botID: original?.id, version: original?.version), for: slot)
        }
        guard let request = pending else { return nil }
        let slot = self.slot
        busy = true; store.begin(slot, key: request.key)
        defer { busy = false; store.end(slot, key: request.key) }
        do {
            let bot = try await client.write(request.botID.map { ["v1", "bots", $0] } ?? ["v1", "bots"],
                method: request.botID == nil ? .post : .put, body: request.input, key: request.key,
                version: request.version, as: AnpaiAPI.Bot.self)
            store.clear(slot, ifKey: request.key); error = nil; errorDetail = nil; conflict = false; return bot
        } catch let failure as APIClientError {
            if case .remote(let status, _) = failure, (400..<500).contains(status) || status == 501 {
                store.clear(slot, ifKey: request.key)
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

    /// The sheet was closed (cancel, Esc). A save still in flight finishes in the background.
    var closed = false
    /// Hands a saved employee to the open sheet's owner, or, if the sheet was closed meanwhile, only to the
    /// background callback: a closed sheet must not pull the selection to the employee.
    /// Returns true when the open sheet got it, so the view should dismiss.
    func saveAndDeliver(foreground: (AnpaiAPI.Bot) -> Void, background: ((AnpaiAPI.Bot) -> Void)?) async -> Bool {
        guard let bot = await save() else { return false }
        if closed { background?(bot); return false }
        foreground(bot); return true
    }
    /// The 上次没确认 notice only makes sense while that unconfirmed save is still there.
    var shownError: String? { reopenedNotice && !retryAvailable ? nil : error }
    private var reopenedNotice = false

    /// Loads what is stored now, dropping this form's edits.
    func loadLatest() async {
        guard let id = original?.id, !isBusy else { return }
        busy = true; defer { busy = false }
        do {
            let bot = try await client.get(["v1", "bots", id], as: AnpaiAPI.Bot.self)
            original = bot
            name = bot.name; role = bot.type; brief = bot.brief; studio = WorkspacePath.display(bot.studio)
            executors = bot.executors.map { ExecutorRow(cli: $0.cli, model: $0.model, effort: $0.effort, source: $0) }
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

/// Five labelled steps in one row. Each step is its own button so it can be pressed by id.
private struct EffortPicker: View {
    let index: Int
    @Binding var value: String
    var body: some View {
        let selected = EffortLevel(rawValue: value)
        HStack(spacing: 0) {
            ForEach(EffortLevel.allCases, id: \.self) { level in
                Button { value = level.rawValue } label: {
                    Text(level.label).padding(.horizontal, Space.xs).padding(.vertical, Space.xxs)
                        .frame(minWidth: 34)
                        .background(level == selected ? Color.accentColor.opacity(0.28) : Color.clear)
                        .contentShape(Rectangle())
                }
                .buttonStyle(.plain)
                .accessibilityLabel(level.label)
                .accessibilityAddTraits(level == selected ? .isSelected : [])
                .accessibilityIdentifier("bot-executor-\(index)-effort-\(level.rawValue)")
            }
        }
        .overlay(RoundedRectangle(cornerRadius: 5).stroke(Color.secondary.opacity(0.4)))
        .accessibilityElement(children: .contain)
        .accessibilityValue(selected?.label ?? "")
        .accessibilityIdentifier("bot-executor-\(index)-effort")
    }
}

struct BotEditor: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var scheme
    @State private var editor: BotEditorModel
    @FocusState private var focus: BotEditorModel.Field?
    let onSave: (AnpaiAPI.Bot) -> Void
    /// Called instead of `onSave` when the sheet was closed before the save finished. Must not change the selection.
    let onSavedAfterClose: ((AnpaiAPI.Bot) -> Void)?
    init(client: APIClient, bot: AnpaiAPI.Bot?, onSave: @escaping (AnpaiAPI.Bot) -> Void,
         onSavedAfterClose: ((AnpaiAPI.Bot) -> Void)? = nil) {
        _editor = State(initialValue: BotEditorModel(client: client, bot: bot, store: .shared))
        self.onSave = onSave; self.onSavedAfterClose = onSavedAfterClose
    }
    private func hint(_ field: BotEditorModel.Field, id: String) -> some View {
        Group {
            if let text = editor.problems[field] {
                Text(text).font(.caption).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                    .accessibilityIdentifier(id)
            }
        }
    }
    var body: some View {
        @Bindable var editor = editor
        VStack(alignment: .leading, spacing: Space.m) {
            Text(editor.original.map { "修改\(DisplayText.clean($0.name))" } ?? "招人").font(.headline)
            Form {
                VStack(alignment: .leading, spacing: Space.xxs) {
                    TextField("名称", text: $editor.name).focused($focus, equals: .name)
                        .accessibilityIdentifier("bot-name")
                    hint(.name, id: "bot-name-error")
                }
                Picker("类型", selection: $editor.role) {
                    Text("主管").tag("supervisor").accessibilityIdentifier("bot-role-lead")
                    Text("执行").tag("worker").accessibilityIdentifier("bot-role-worker")
                    Text("验收").tag("reviewer").accessibilityIdentifier("bot-role-reviewer")
                    if !["supervisor", "worker", "reviewer"].contains(editor.role) {
                        Text(DisplayText.clean(editor.role)).tag(editor.role).accessibilityIdentifier("bot-role-\(editor.role)")
                    }
                }
                .accessibilityIdentifier("bot-role")
                VStack(alignment: .leading, spacing: Space.xxs) {
                    TextField("工作目录", text: $editor.studio).focused($focus, equals: .studio)
                        .accessibilityIdentifier("bot-studio")
                    hint(.studio, id: "bot-studio-error")
                }
                VStack(alignment: .leading, spacing: Space.xxs) {
                    TextField("说明", text: $editor.brief, axis: .vertical).lineLimit(3...6).focused($focus, equals: .brief)
                        .accessibilityIdentifier("bot-brief")
                    hint(.brief, id: "bot-brief-error")
                }
                Section("执行者顺序") {
                    ForEach($editor.executors) { $row in
                        let index = editor.executors.firstIndex(where: { $0.id == row.id }) ?? 0
                        VStack(alignment: .leading, spacing: Space.xxs) {
                            HStack {
                                HStack(spacing: 0) {
                                    TextField("执行者", text: $row.cli).frame(minWidth: 100)
                                        .focused($focus, equals: .cli(row.id))
                                        .accessibilityIdentifier("bot-executor-\(index)-cli")
                                    Menu {
                                        if editor.connectors.isEmpty {
                                            Button("读不到执行者列表") {}.disabled(true)
                                        }
                                        ForEach(editor.executorChoices) { choice in
                                            Button(choice.title) { row.cli = choice.id }.disabled(!choice.available)
                                        }
                                    } label: { Image(systemName: "chevron.down") }
                                        .menuStyle(.borderlessButton).fixedSize()
                                        .accessibilityLabel("执行者")
                                        .accessibilityIdentifier("bot-executor-\(index)-cli-menu")
                                }
                                HStack(spacing: 0) {
                                    TextField("模型", text: $row.model).frame(minWidth: 100)
                                        .focused($focus, equals: .model(row.id))
                                        .accessibilityIdentifier("bot-executor-\(index)-model")
                                    Menu {
                                        let models = editor.modelChoices(for: row.cli)
                                        if models.isEmpty { Button("还没有用过的模型，直接填") {}.disabled(true) }
                                        ForEach(models, id: \.self) { model in Button(DisplayText.clean(model)) { row.model = model } }
                                    } label: { Image(systemName: "chevron.down") }
                                        .menuStyle(.borderlessButton).fixedSize()
                                        .accessibilityLabel("模型")
                                        .accessibilityIdentifier("bot-executor-\(index)-model-menu")
                                }
                                EffortPicker(index: index, value: $row.effort)
                                if let i = editor.executors.firstIndex(where: { $0.id == row.id }) {
                                    Button { editor.executors.swapAt(i, i - 1) } label: { Image(systemName: "arrow.up") }.disabled(i == 0)
                                        .accessibilityIdentifier("bot-executor-\(i)-up")
                                    Button { editor.executors.swapAt(i, i + 1) } label: { Image(systemName: "arrow.down") }.disabled(i == editor.executors.count - 1)
                                        .accessibilityIdentifier("bot-executor-\(i)-down")
                                    Button { editor.executors.remove(at: i) } label: { Image(systemName: "minus.circle") }.disabled(editor.executors.count == 1)
                                        .accessibilityIdentifier("bot-executor-\(i)-remove")
                                }
                            }
                            hint(.cli(row.id), id: "bot-executor-\(index)-error")
                            hint(.model(row.id), id: "bot-executor-\(index)-model-error")
                            hint(.effort(row.id), id: "bot-executor-\(index)-effort-error")
                            if let stored = editor.unlistedEffort(row) {
                                Text("现在是 \(stored)，选一档会换掉它").font(.caption).foregroundStyle(.secondary)
                            }
                        }
                    }
                    hint(.executors, id: "bot-executors-error")
                    Button { editor.executors.append(.init(cli: "", model: "", effort: "high")) } label: { Label("添加执行者", systemImage: "plus") }
                        .accessibilityIdentifier("bot-executor-add")
                }
            }.disabled(editor.isBusy || editor.retryAvailable)
            if let error = editor.shownError, !editor.errorShownInRow {
                VStack(alignment: .leading, spacing: Space.xxs) {
                    Text(error).foregroundStyle(ShellPalette.blockedText(scheme == .dark)).font(.caption)
                    if editor.conflict && editor.isDirty {
                        Text("载入最新会丢掉你这次的改动").font(.caption).foregroundStyle(.secondary)
                    }
                }
            }
            if let detail = editor.errorDetail {
                // Raw code and status: only after opening 详细 (consult §10.1, second tier).
                DisclosureGroup("详细") { Text(detail).font(.caption).textSelection(.enabled) }
                    .font(.caption).accessibilityIdentifier("bot-error-detail")
            }
            HStack {
                Spacer()
                // Closing never stops a save in flight; an unconfirmed one is kept and offered again next time.
                Button("取消") { editor.closed = true; dismiss() }
                    .accessibilityIdentifier("bot-cancel")
                if editor.conflict {
                    Button("载入最新") { Task { await editor.loadLatest() } }.disabled(editor.isBusy)
                        .accessibilityIdentifier("bot-reload")
                }
                Button(editor.retryAvailable ? "再试一次" : "保存") {
                    Task {
                        if await editor.saveAndDeliver(foreground: onSave, background: onSavedAfterClose) { dismiss() }
                    }
                }.disabled(editor.isBusy).keyboardShortcut(.defaultAction)
                    .accessibilityIdentifier("bot-save")
            }
        }.padding(Space.l).frame(minWidth: 720, minHeight: 420)
            .task { await editor.load() }
            .onDisappear { editor.closed = true }
            .onChange(of: editor.focusTick) { _, _ in focus = editor.focusRequest }
            .onChange(of: focus) { old, _ in
                if case .cli(let id)? = old { editor.leftExecutorBoxes.insert(id) }
            }
            .onChange(of: editor.role) { old, new in
                guard editor.original == nil else { return }
                if old == "supervisor" && editor.studio == "~/ai" { editor.studio = "" }
                if new == "supervisor" && editor.studio.isEmpty { editor.studio = "~/ai" }
            }
    }
}
