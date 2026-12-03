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

@MainActor @Observable
final class BotEditorModel {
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
    private struct Pending {
        let input: AnpaiAPI.BotInput, key: String, botID: String?, version: Int?
    }
    private struct ConnectorList: Decodable, Sendable {
        let items: [AnpaiAPI.Connector]
    }
    let client: APIClient
    let original: AnpaiAPI.Bot?
    var name: String
    var role: String
    var studio: String
    var brief: String
    var executors: [ExecutorRow]
    var error: String?
    var busy = false
    private var pending: Pending?
    var retryAvailable: Bool { pending != nil }

    init(client: APIClient, bot: AnpaiAPI.Bot?) {
        self.client = client; original = bot
        name = bot?.name ?? ""; role = bot?.type ?? "supervisor"
        studio = bot.map { WorkspacePath.display($0.studio) } ?? "~/ai"
        brief = bot?.brief ?? ""
        executors = bot?.executors.map { ExecutorRow(cli: $0.cli, model: $0.model, effort: $0.effort, source: $0) }
            ?? [ExecutorRow(cli: "claude-code", model: "sonnet", effort: "high")]
    }
    func save() async -> AnpaiAPI.Bot? {
        guard !busy else { return nil }
        busy = true; defer { busy = false }
        if pending == nil {
            let trimmedName = name.trimmingCharacters(in: .whitespacesAndNewlines)
            let trimmedBrief = brief.trimmingCharacters(in: .whitespacesAndNewlines)
            guard let directory = WorkspacePath.relative(studio), !trimmedName.isEmpty, !trimmedBrief.isEmpty,
                  !executors.isEmpty, executors.allSatisfy({ !$0.cli.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !$0.model.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && !$0.effort.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }) else {
                error = "请填写名称、说明、工作目录和执行者；目录须在服务工作区内"; return nil
            }
            let values = executors.map { AnpaiAPI.Executor(cli: $0.cli.trimmingCharacters(in: .whitespacesAndNewlines), model: $0.model.trimmingCharacters(in: .whitespacesAndNewlines), effort: $0.effort.trimmingCharacters(in: .whitespacesAndNewlines), reasoning: $0.reasoning) }
            let input = AnpaiAPI.BotInput(name: trimmedName, avatar: original?.avatar ?? "circle", type: role,
                                         mode: original?.mode ?? (role == "supervisor" ? "resident" : "oneshot"), executors: values,
                                         studio: directory, brief: trimmedBrief,
                                         listen: original?.listen ?? .init(version: 1, rules: []), trust: original?.trust ?? "owner")
            pending = Pending(input: input, key: UUID().uuidString, botID: original?.id, version: original?.version)
        }
        guard let request = pending else { return nil }
        do {
            let bot = try await client.write(request.botID.map { ["v1", "bots", $0] } ?? ["v1", "bots"],
                method: request.botID == nil ? .post : .put, body: request.input, key: request.key,
                version: request.version, as: AnpaiAPI.Bot.self)
            pending = nil; error = nil; return bot
        } catch let failure as APIClientError {
            if case .remote(let status, let code) = failure, (400..<500).contains(status) || status == 501 {
                pending = nil
                if status == 409 {
                    error = await connectorProblem(request.input.executors)
                        ?? (request.botID == nil ? "保存失败 · \(DisplayText.clean(code))" : "版本冲突，请关闭后重新打开")
                } else {
                    error = "保存失败 · \(DisplayText.clean(code))"
                }
            } else { error = "保存结果未知，请重试原请求" }
        } catch { self.error = "保存结果未知，请重试原请求" }
        return nil
    }

    private func connectorProblem(_ executors: [AnpaiAPI.Executor]) async -> String? {
        guard let list = try? await client.get(["v1", "connectors"], as: ConnectorList.self) else { return nil }
        for executor in executors {
            let cli = DisplayText.clean(executor.cli)
            guard let connector = list.items.first(where: { $0.id == executor.cli }) else {
                return "执行者 \(cli) 未注册"
            }
            if let reason = connector.unavailable_reason {
                let detail: String
                switch reason {
                case let value where value.hasSuffix("CLI executable not found or not executable"):
                    detail = "找不到可执行的 CLI"
                case let value where value.hasSuffix("CLI --version timed out"):
                    detail = "CLI 探测超时"
                case let value where value.contains("CLI --version exited with status "):
                    detail = "CLI 探测异常退出"
                case let value where value.hasSuffix("CLI --version produced no version output"):
                    detail = "CLI 未返回版本信息"
                case let value where value.hasSuffix("CLI --version could not start"):
                    detail = "CLI 无法启动"
                default:
                    detail = "CLI 探测失败"
                }
                return "执行者 \(cli) 不可用：\(detail)"
            }
        }
        return nil
    }
}

struct BotEditor: View {
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var scheme
    @State private var editor: BotEditorModel
    let onSave: (AnpaiAPI.Bot) -> Void
    init(client: APIClient, bot: AnpaiAPI.Bot?, onSave: @escaping (AnpaiAPI.Bot) -> Void) {
        _editor = State(initialValue: BotEditorModel(client: client, bot: bot)); self.onSave = onSave
    }
    var body: some View {
        @Bindable var editor = editor
        VStack(alignment: .leading, spacing: Space.m) {
            Text(editor.original == nil ? "新建 bot" : "修改 bot · v\(editor.original!.version)").font(.headline)
            Form {
                TextField("名称", text: $editor.name)
                    .accessibilityIdentifier("bot-name")
                Picker("类型", selection: $editor.role) {
                    Text("主管").tag("supervisor").accessibilityIdentifier("bot-role-lead")
                    Text("执行").tag("worker").accessibilityIdentifier("bot-role-worker")
                    Text("验收").tag("reviewer").accessibilityIdentifier("bot-role-reviewer")
                    if !["supervisor", "worker", "reviewer"].contains(editor.role) {
                        Text(DisplayText.clean(editor.role)).tag(editor.role).accessibilityIdentifier("bot-role-\(editor.role)")
                    }
                }
                .accessibilityIdentifier("bot-role")
                TextField("工作目录", text: $editor.studio)
                    .accessibilityIdentifier("bot-studio")
                TextField("说明", text: $editor.brief, axis: .vertical).lineLimit(3...6)
                    .accessibilityIdentifier("bot-brief")
                Section("执行者顺序") {
                    ForEach($editor.executors) { $row in
                        let index = editor.executors.firstIndex(where: { $0.id == row.id }) ?? 0
                        HStack {
                            TextField("执行者", text: $row.cli).frame(minWidth: 100)
                                .accessibilityIdentifier("bot-executor-\(index)-cli")
                            TextField("模型", text: $row.model).frame(minWidth: 100)
                                .accessibilityIdentifier("bot-executor-\(index)-model")
                            TextField("思考程度", text: $row.effort).frame(width: 80)
                                .accessibilityIdentifier("bot-executor-\(index)-effort")
                            if let i = editor.executors.firstIndex(where: { $0.id == row.id }) {
                                Button { editor.executors.swapAt(i, i - 1) } label: { Image(systemName: "arrow.up") }.disabled(i == 0)
                                    .accessibilityIdentifier("bot-executor-\(i)-up")
                                Button { editor.executors.swapAt(i, i + 1) } label: { Image(systemName: "arrow.down") }.disabled(i == editor.executors.count - 1)
                                    .accessibilityIdentifier("bot-executor-\(i)-down")
                                Button { editor.executors.remove(at: i) } label: { Image(systemName: "minus.circle") }.disabled(editor.executors.count == 1)
                                    .accessibilityIdentifier("bot-executor-\(i)-remove")
                            }
                        }
                    }
                    Button { editor.executors.append(.init(cli: "", model: "", effort: "high")) } label: { Label("添加执行者", systemImage: "plus") }
                        .accessibilityIdentifier("bot-executor-add")
                }
            }.disabled(editor.busy || editor.retryAvailable)
            if let error = editor.error { Text(error).foregroundStyle(ShellPalette.blockedText(scheme == .dark)).font(.caption) }
            HStack {
                Spacer()
                Button("取消") { dismiss() }.disabled(editor.busy || editor.retryAvailable)
                    .accessibilityIdentifier("bot-cancel")
                Button(editor.retryAvailable ? "重试原请求" : "保存") {
                    Task { if let bot = await editor.save() { onSave(bot); dismiss() } }
                }.disabled(editor.busy).keyboardShortcut(.defaultAction)
                    .accessibilityIdentifier("bot-save")
            }
        }.padding(Space.l).frame(minWidth: 600, minHeight: 420)
            .onChange(of: editor.role) { old, new in
                guard editor.original == nil else { return }
                if old == "supervisor" && editor.studio == "~/ai" { editor.studio = "" }
                if new == "supervisor" && editor.studio.isEmpty { editor.studio = "~/ai" }
            }
            .interactiveDismissDisabled(editor.busy || editor.retryAvailable)
    }
}
