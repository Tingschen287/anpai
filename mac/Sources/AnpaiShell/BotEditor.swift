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

@MainActor @Observable
final class BotEditorModel {
    enum Field: Hashable { case name, studio, brief, executors, cli(UUID), model(UUID), effort(UUID) }
    enum CloseDisposition { case dismiss, confirmDiscard, blocked }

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

    init(client: APIClient, bot: AnpaiAPI.Bot?) {
        self.client = client; original = bot
        name = bot?.name ?? ""; role = bot?.type ?? "supervisor"
        studio = bot.map { WorkspacePath.display($0.studio) } ?? "~/ai"
        brief = bot?.brief ?? ""
        executors = bot?.executors.map { ExecutorRow(cli: $0.cli, model: $0.model, effort: $0.effort, source: $0) }
            ?? [ExecutorRow(cli: Self.defaultCLI, model: "sonnet", effort: "high")]
        baseline = draft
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
        Draft(name: Self.trimmed(name), role: role, studio: WorkspacePath.relative(studio) ?? Self.trimmed(studio),
              brief: Self.trimmed(brief),
              executors: executors.map { [Self.trimmed($0.cli), Self.trimmed($0.model), Self.trimmed($0.effort)] })
    }

    var isDirty: Bool { draft != baseline }

    var closeDisposition: CloseDisposition {
        if busy || retryAvailable { return .blocked }
        return isDirty ? .confirmDiscard : .dismiss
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
            let input = AnpaiAPI.BotInput(name: Self.trimmed(name), avatar: original?.avatar ?? "circle", type: role,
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
            name = bot.name; role = bot.type; brief = bot.brief; studio = WorkspacePath.display(bot.studio)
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

/// Five labelled steps in one row. Each step is its own button so it can be pressed by id.
private struct EffortPicker: View {
    let index: Int
    @Binding var value: String
    @Environment(\.colorScheme) private var scheme
    @Namespace private var selection

    var body: some View {
        let dark = scheme == .dark
        let selected = EffortLevel(rawValue: value)
        HStack(spacing: 0) {
            ForEach(EffortLevel.allCases, id: \.self) { level in
                Button { value = level.rawValue } label: {
                    Text(level.label)
                        .font(.system(size: Metrics.chatNote, weight: level == selected ? .semibold : .regular))
                        .lineLimit(1).fixedSize()
                        .frame(width: 46, height: 28)
                        .background {
                            if level == selected {
                                RoundedRectangle(cornerRadius: 6)
                                    .fill(ChatPalette.surface(.selected, dark: dark))
                                    .motionMatched(id: "effort-selection", in: selection)
                                    .transition(Motion.still)
                            }
                        }
                        .contentShape(Rectangle())
                }
                .buttonStyle(ChatButtonStyle(radius: 6))
                .accessibilityLabel(level.label)
                .accessibilityAddTraits(level == selected ? .isSelected : [])
                .accessibilityIdentifier("bot-executor-\(index)-effort-\(level.rawValue)")
            }
        }
        .padding(3)
        .background(ChatPalette.surface(.hover, dark: dark), in: RoundedRectangle(cornerRadius: 9))
        .animation(Motion.animation(.quick), value: selected)
        .accessibilityElement(children: .contain)
        .accessibilityLabel(Text(selected?.label ?? ""))
        .accessibilityValue(selected?.label ?? "")
        .accessibilityIdentifier("bot-executor-\(index)-effort")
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

    var body: some View {
        ZStack {
            Text(Self.save).hidden()
            Text(Self.retry).hidden()
            Text(title)
                .contentTransition(Motion.content(.text))
                .opacity(spinning ? 0 : 1)
            if spinning {
                ProgressView().controlSize(.small).tint(ChatPalette.inverse(scheme == .dark)).transition(Motion.fade)
            }
        }
        .animation(Motion.animation(.micro), value: title)
        .animation(Motion.animation(.micro), value: spinning)
    }
}

struct BotEditor: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var scheme
    @State private var editor: BotEditorModel
    @State private var confirmsDiscard = false
    @FocusState private var focus: BotEditorModel.Field?
    let onSave: (AnpaiAPI.Bot) -> Void

    init(client: APIClient, bot: AnpaiAPI.Bot?, onSave: @escaping (AnpaiAPI.Bot) -> Void) {
        _editor = State(initialValue: BotEditorModel(client: client, bot: bot)); self.onSave = onSave
    }

    private var dark: Bool { scheme == .dark }

    var body: some View {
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
        .task { await editor.load() }
        .onChange(of: focus) { old, _ in
            if case .cli(let id)? = old { editor.leftExecutorBoxes.insert(id) }
        }
        .onChange(of: editor.role) { old, new in
            guard editor.original == nil else { return }
            if old == "supervisor" && editor.studio == "~/ai" { editor.studio = "" }
            if new == "supervisor" && editor.studio.isEmpty { editor.studio = "~/ai" }
        }
        .interactiveDismissDisabled(editor.closeDisposition != .dismiss)
        .onExitCommand(perform: requestClose)
        .alert("改动还没保存", isPresented: $confirmsDiscard) {
            Button("不保存，关掉", role: .destructive) { dismiss() }
                .accessibilityIdentifier("bot-discard")
            Button("留在这里", role: .cancel) {}
                .accessibilityIdentifier("bot-keep-editing")
        }
    }

    private var form: some View {
        @Bindable var editor = editor
        return VStack(alignment: .leading, spacing: Space.s) {
            HStack(alignment: .top, spacing: Space.s) {
                field("名称") {
                    input {
                        TextField("名称", text: $editor.name, prompt: Text(""))
                            .focused($focus, equals: .name)
                            .accessibilityIdentifier("bot-name")
                    }
                    hint(.name, id: "bot-name-error")
                }
                .frame(maxWidth: .infinity)
                .id(BotEditorModel.Field.name)

                field("类型") {
                    input {
                        Picker("类型", selection: $editor.role) {
                            Text("主管").tag("supervisor").accessibilityIdentifier("bot-role-lead")
                            Text("执行员").tag("worker").accessibilityIdentifier("bot-role-worker")
                            Text("验收员").tag("reviewer").accessibilityIdentifier("bot-role-reviewer")
                            if !["supervisor", "worker", "reviewer"].contains(editor.role) {
                                Text(DisplayText.clean(editor.role)).tag(editor.role).accessibilityIdentifier("bot-role-\(editor.role)")
                            }
                        }
                        .pickerStyle(.menu)
                        .labelsHidden()
                        .buttonStyle(.borderless)
                        .accessibilityIdentifier("bot-role")
                    }
                }
                .frame(width: 134)
            }

            field("工作目录") {
                HStack(spacing: Space.xs) {
                    input {
                        TextField("工作目录", text: $editor.studio, prompt: Text(""))
                            .focused($focus, equals: .studio)
                            .accessibilityIdentifier("bot-studio")
                    }
                    Button("选择…", action: chooseDirectory)
                        .buttonStyle(BotEditorButtonStyle())
                        .accessibilityIdentifier("bot-studio-choose")
                }
                hint(.studio, id: "bot-studio-error")
            }
            .id(BotEditorModel.Field.studio)

            field("说明") {
                input {
                    TextField("说明", text: $editor.brief, prompt: Text(""), axis: .vertical)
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
                .buttonStyle(BotEditorButtonStyle())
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
                    input {
                        HStack(spacing: Space.xxs) {
                            TextField("执行者", text: binding.cli, prompt: Text(""))
                                .focused($focus, equals: .cli(id))
                                .accessibilityIdentifier("bot-executor-\(index)-cli")
                            choiceMenu("执行者", id: "bot-executor-\(index)-cli-menu") {
                                if editor.connectors.isEmpty {
                                    Button("读不到执行者列表") {}.disabled(true)
                                }
                                ForEach(editor.executorChoices) { choice in
                                    Button(choice.title) { binding.cli.wrappedValue = choice.id }
                                        .disabled(!choice.available)
                                }
                            }
                        }
                    }
                }
                .frame(maxWidth: .infinity)
                .id(BotEditorModel.Field.cli(id))
                field("模型") {
                    input {
                        HStack(spacing: Space.xxs) {
                            TextField("模型", text: binding.model, prompt: Text(""))
                                .focused($focus, equals: .model(id))
                                .accessibilityIdentifier("bot-executor-\(index)-model")
                            choiceMenu("模型", id: "bot-executor-\(index)-model-menu") {
                                let models = editor.modelChoices(for: row.cli)
                                if models.isEmpty { Button("还没有用过的模型，直接填") {}.disabled(true) }
                                ForEach(models, id: \.self) { model in
                                    Button(DisplayText.clean(model)) { binding.model.wrappedValue = model }
                                }
                            }
                        }
                    }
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
                EffortPicker(index: index, value: binding.effort)
                hint(.effort(id), id: "bot-executor-\(index)-effort-error")
                if let stored = editor.unlistedEffort(row) {
                    Text("现在是 \(stored)，选一档会换掉它").font(.caption).foregroundStyle(.secondary)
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
        return HStack(spacing: Space.xs) {
            Spacer()
            Button("取消", action: requestClose)
                .buttonStyle(BotEditorButtonStyle())
                .keyboardShortcut(.cancelAction)
                .disabled(editor.closeDisposition == .blocked)
                .accessibilityIdentifier("bot-cancel")
            if editor.conflict {
                Button("载入最新") { Task { await editor.loadLatest() } }
                    .buttonStyle(BotEditorButtonStyle())
                    .disabled(editor.busy)
                    .accessibilityIdentifier("bot-reload")
                    .transition(Motion.insert(.micro))
            }
            Button {
                Task { if let bot = await editor.save() { onSave(bot); dismiss() } }
            } label: {
                BotSaveLabel(title: saveTitle, saving: editor.saving)
            }
            .buttonStyle(BotEditorButtonStyle(primary: true))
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

    private func input<Content: View>(@ViewBuilder content: () -> Content) -> some View {
        content()
            .textFieldStyle(.plain)
            .font(.system(size: Metrics.chatNote))
            .padding(.horizontal, Space.xs)
            .frame(maxWidth: .infinity, minHeight: 34, alignment: .leading)
            .background(ChatPalette.surface(.paper, dark: dark), in: RoundedRectangle(cornerRadius: 9))
            .overlay {
                RoundedRectangle(cornerRadius: 9).strokeBorder(ChatPalette.edge(dark))
                    .allowsHitTesting(false).accessibilityHidden(true)
            }
    }

    private func choiceMenu<Content: View>(_ title: String, id: String, @ViewBuilder content: () -> Content) -> some View {
        Menu(content: content) {
            Image(systemName: "chevron.down").font(.system(size: 11, weight: .medium))
                .frame(width: 20, height: Metrics.headerControl)
        }
        .menuStyle(.borderlessButton)
        .menuIndicator(.hidden)
        .fixedSize()
        .accessibilityLabel(title)
        .accessibilityIdentifier(id)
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
}

private struct BotEditorButtonStyle: ButtonStyle {
    var primary = false
    @Environment(\.colorScheme) private var scheme
    @Environment(\.isEnabled) private var enabled

    func makeBody(configuration: Configuration) -> some View {
        let dark = scheme == .dark
        let shape = RoundedRectangle(cornerRadius: 9)
        configuration.label
            .font(.system(size: Metrics.chatNote, weight: primary ? .semibold : .regular))
            .foregroundStyle(primary ? ChatPalette.inverse(dark) : ChatPalette.ink(.primary, dark: dark))
            .padding(.horizontal, Space.m)
            .frame(minHeight: 34)
            .background(primary ? ChatPalette.control(dark) : ChatPalette.surface(.hover, dark: dark), in: shape)
            .overlay { if !primary { shape.strokeBorder(ChatPalette.edge(dark)).allowsHitTesting(false) } }
            .opacity(enabled ? (configuration.isPressed ? 0.76 : 1) : 0.48)
            .contentShape(shape)
    }
}
