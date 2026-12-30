import Foundation

private extension AnpaiAPI.JSONValue {
    var string: String? { if case .string(let value) = self { return value }; return nil }
    var object: [String: AnpaiAPI.JSONValue]? { if case .object(let value) = self { return value }; return nil }
    var bool: Bool? { if case .bool(let value) = self { return value }; return nil }
    var array: [AnpaiAPI.JSONValue]? { if case .array(let value) = self { return value }; return nil }
}

/// One line that says what a tool call did (C12). The order is fixed: a command first, then the
/// supervisor's own five tools, the usual native tools, an outside tool, Codex's item types, the
/// `kind` ACP and Grok send, the title the CLI gave itself, and a plain fallback. File arguments
/// show only the final path component. The collapsed line keeps just the action.
enum ToolTitle {
    static func call(_ payload: [String: AnpaiAPI.JSONValue], showingArguments: Bool = true) -> String {
        let input = payload["input"]?.object ?? payload["rawInput"]?.object ?? [:]
        let name = payload["name"]?.string ?? payload["toolName"]?.string
        if let command = commandLine(input, payload) {
            let first = plainLine(command)
            return showingArguments && !first.isEmpty ? whole("运行 " + first) : "运行命令"
        }
        let arguments = showingArguments ? input : [:]
        if let name, let title = supervisor(name, input: arguments) { return whole(title) }
        if let name, let title = native(name, input: arguments) { return whole(title) }
        if let name, let title = outside(name) { return showingArguments ? whole(title) : "用外接工具" }
        if let type = payload["type"]?.string, let title = codex(type) { return whole(title) }
        if let kind = payload["kind"]?.string,
           let title = kindTitle(kind, payload: showingArguments ? payload : [:]) { return whole(title) }
        guard showingArguments else { return "用了一个工具" }
        if let title = payload["title"]?.string, !title.isEmpty { return whole(title) }
        if let name, !name.isEmpty { return whole("用工具 " + name) }
        return "用了一个工具"
    }

    /// The supervisor's own tools. A task carries its own title in a second `input` layer.
    private static func supervisor(_ name: String, input: [String: AnpaiAPI.JSONValue]) -> String? {
        switch name {
        case "mcp__anpai__status": return "查进展"
        case "mcp__anpai__ask": return "提一件事要你定"
        case "mcp__anpai__task":
            guard let title = input["input"]?.object?["title"]?.string, !title.isEmpty else { return "记一件活" }
            return "记一件活：" + part(title)
        case "mcp__anpai__dispatch", "mcp__anpai__run": return "派活"
        default: return nil
        }
    }

    /// The native tools a CLI brings along. Names are matched without regard to case; a tool that
    /// cannot hand over its argument keeps the plain wording on the right of the table.
    private static func native(_ name: String, input: [String: AnpaiAPI.JSONValue]) -> String? {
        switch name.lowercased() {
        case "read", "read_file": return file("读", "读文件", input, ["file_path", "path"])
        case "write", "write_file": return file("写", "写文件", input, ["file_path", "path"])
        case "edit", "multiedit", "notebookedit", "edit_file": return file("改", "改文件", input, ["file_path", "notebook_path", "path"])
        case "glob": return argument(input, ["pattern"]).map { "找文件 " + part($0) } ?? "找文件"
        case "grep": return argument(input, ["pattern"]).map { "搜 " + part($0) } ?? "搜索"
        case "webfetch": return argument(input, ["url"]).flatMap(host).map { "打开网页 " + part($0) } ?? "打开网页"
        case "websearch": return argument(input, ["query"]).map { "上网搜 " + part($0) } ?? "上网搜索"
        case "task", "agent": return argument(input, ["description"]).map { "交给帮手：" + part($0) } ?? "交给帮手"
        case "todowrite": return "更新待办清单"
        case "bash": return "运行命令"
        default: return nil
        }
    }

    /// `mcp__{来源}__{工具}`: an outside tool server named by the CLI itself.
    private static func outside(_ name: String) -> String? {
        guard name.hasPrefix("mcp__") else { return nil }
        let pieces = String(name.dropFirst(5)).components(separatedBy: "__").filter { !$0.isEmpty }
        guard pieces.count >= 2 else { return nil }
        return "用 " + pieces[0] + " 的 " + pieces.dropFirst().joined(separator: "__")
    }

    /// Codex names its items by type. A command execution has already been read as a command.
    private static func codex(_ type: String) -> String? {
        switch type {
        case "command_execution": return "运行命令"
        case "file_change": return "改文件"
        // The fields that would name the server and the tool are not verified; the plain wording stands.
        case "mcp_tool_call": return "用外接工具"
        case "web_search": return "上网搜索"
        case "collab_tool_call": return "交给帮手"
        case "todo_list": return "更新待办清单"
        default: return nil
        }
    }

    /// What ACP and Grok call the kind of a call; a file name comes from its first location.
    private static func kindTitle(_ kind: String, payload: [String: AnpaiAPI.JSONValue]) -> String? {
        let name = payload["locations"]?.array?.first?.object?["path"]?.string.flatMap(lastComponent)
        switch kind {
        case "read": return name.map { "读 " + part($0) } ?? "读文件"
        case "edit": return name.map { "改 " + part($0) } ?? "改文件"
        case "delete": return name.map { "删 " + part($0) } ?? "删文件"
        case "move": return "移动文件"
        case "search": return "搜索"
        case "execute": return "运行命令"
        case "think": return "在想"
        case "fetch": return "打开网页"
        case "switch_mode": return "换了工作方式"
        default: return nil
        }
    }

    private static func file(_ verb: String, _ fallback: String, _ input: [String: AnpaiAPI.JSONValue], _ keys: [String]) -> String {
        guard let path = argument(input, keys), let name = lastComponent(path) else { return fallback }
        return verb + " " + part(name)
    }

    /// The command a call runs: a string, or the parts a CLI sends as a list.
    private static func commandLine(_ input: [String: AnpaiAPI.JSONValue], _ payload: [String: AnpaiAPI.JSONValue]) -> String? {
        for value in [input["command"], payload["command"]].compactMap({ $0 }) {
            if let text = value.string { return text }
            if let parts = value.array?.compactMap(\.string), !parts.isEmpty { return parts.joined(separator: " ") }
        }
        return nil
    }

    private static func argument(_ input: [String: AnpaiAPI.JSONValue], _ keys: [String]) -> String? {
        for key in keys {
            if let value = input[key]?.string, !value.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty { return value }
        }
        return nil
    }

    /// Only the last component of a path, so that no directory reaches the title.
    private static func lastComponent(_ path: String) -> String? {
        let pieces = path.split(whereSeparator: { $0 == "/" || $0 == "\\" })
        guard let last = pieces.last, last != ".", last != ".." else { return nil }
        return String(last)
    }

    private static func host(_ address: String) -> String? {
        guard let components = URLComponents(string: address), components.user == nil,
              let scheme = components.scheme?.lowercased(), ["https", "http"].contains(scheme),
              let host = components.host, !host.isEmpty else { return nil }
        return host
    }

    /// An argument stays short; the whole line keeps the limit the title has always had.
    private static func part(_ value: String) -> String { String(plainLine(value).prefix(40)) }
    private static func whole(_ value: String) -> String { String(plainLine(value).prefix(100)) }

    private static func plainLine(_ value: String) -> String {
        DisplayText.clean(value).split(whereSeparator: \.isNewline).first.map(String.init)?
            .trimmingCharacters(in: .whitespaces) ?? ""
    }
}

/// Whether the timeline follows new content to the bottom (C5、动效 B3). Only the rule and its
/// state live here; the curve and the duration belong to the second part.
struct TimelineFollow: Equatable {
    enum LatestAction: Equatable {
        case newMessages
        case scrollToBottom
    }

    struct ScrollSnapshot: Equatable, Sendable {
        var contentHeight: CGFloat
        var visibleMaxY: CGFloat

        var distanceFromBottom: CGFloat {
            let distance = contentHeight - visibleMaxY
            return distance.isFinite ? max(0, distance) : .infinity
        }
    }

    /// How far the last row may sit below the visible bottom edge and still count as being at the bottom.
    static let slack: CGFloat = 24
    private(set) var isAtBottom = true
    /// Content arrived while the reader is further up: 「↓ 新消息」 is showing.
    private(set) var hasNewBelow = false
    /// A programmatic scroll to the bottom is still in flight and has not yet landed within `slack`.
    private(set) var awaitingBottom = false

    var latestAction: LatestAction? {
        if hasNewBelow { return .newMessages }
        return isAtBottom ? nil : .scrollToBottom
    }

    /// The reader moved. Within `slack` of the bottom counts as being there.
    mutating func moved(distance: CGFloat) {
        guard distance.isFinite else { return }
        awaitingBottom = false
        isAtBottom = distance <= Self.slack
        if isAtBottom { hasNewBelow = false }
    }

    /// Content arrived. Follow it to the bottom when the reader was already there, or has just
    /// sent a message themselves; otherwise only remember that there is more below.
    /// Returns whether the timeline should scroll to the bottom.
    @discardableResult
    mutating func contentArrived(ownMessage: Bool) -> Bool {
        if isAtBottom || ownMessage { landed(); return true }
        hasNewBelow = true
        return false
    }

    /// Following new content or opening another conversation starts at the bottom.
    mutating func landed() {
        isAtBottom = true
        hasNewBelow = false
        awaitingBottom = true
    }

    /// Reconciles a scroll geometry change against user intent and content growth.
    /// Returns `true` when the view should scroll to `"conversation-bottom"`.
    mutating func geometryChanged(from old: ScrollSnapshot, to new: ScrollSnapshot, userScrolling: Bool) -> Bool {
        guard new.contentHeight.isFinite, new.visibleMaxY.isFinite else { return false }
        if userScrolling {
            awaitingBottom = false
            moved(distance: new.distanceFromBottom)
            return false
        }
        if new.distanceFromBottom <= Self.slack {
            awaitingBottom = false
            isAtBottom = true
            hasNewBelow = false
            return false
        }
        guard isAtBottom else { return false }
        if awaitingBottom { return true }
        guard old.contentHeight.isFinite, old.visibleMaxY.isFinite else { return false }
        if new.contentHeight > old.contentHeight + 0.5 { return true }
        if new.visibleMaxY < old.visibleMaxY - 0.5 {
            awaitingBottom = false
            moved(distance: new.distanceFromBottom)
            return false
        }
        return false
    }
}

struct ToolActivity: Identifiable, Equatable {
    private let scope: ConversationModel.TurnKey
    private let toolID: String?
    private let isACP: Bool
    let eventID: String
    private(set) var isCall: Bool
    private(set) var action: String
    var call: String = ""
    var result: String = ""
    var id: String { toolID ?? eventID }
    var title: String { call.isEmpty ? action : call }
    enum Outcome {
        case completed, failed
        var displayText: String { self == .completed ? "完成" : "失败" }
    }
    var outcomeKind: Outcome?
    var outcome: String { outcomeKind?.displayText ?? "" }
    var status: String { outcomeKind?.displayText ?? "结果待确认" }

    /// The tool's identifier pairs events. The sequence identifies the displayed row even when
    /// a result and a later call share the same tool identifier.
    static func record(_ event: AnpaiAPI.TurnEvent, in tools: inout [ToolActivity],
                       fallbackID: String = UUID().uuidString) {
        let payload = event.payload
        let scope = ConversationModel.TurnKey(sessionID: event.session_id, turnID: event.turn_id)
        let update = payload["sessionUpdate"]?.string
        let acpID: String?
        if update == "tool_call" || update == "tool_call_update",
           let id = payload["toolCallId"]?.string, !id.isEmpty {
            acpID = id
        } else {
            acpID = nil
        }
        let toolID = acpID ?? ["tool_use_id", "toolCallId", "item_id", "id"].lazy
            .compactMap { payload[$0]?.string }.first { !$0.isEmpty }
        let acpIndex = acpID.flatMap { id in
            tools.lastIndex { $0.scope == scope && $0.isACP && $0.toolID == id }
        }
        if event.kind == "tool_call" {
            // ACP reports progress as a call event. Keep the original call's label, and
            // keep any result already received for this ID when the call itself arrives late.
            if let acpIndex, tools[acpIndex].isCall, update == "tool_call_update" { return }
            let action = ToolTitle.call(payload, showingArguments: false)
            let title = ToolTitle.call(payload)
            let call = title == action ? "" : title
            if let acpIndex {
                tools[acpIndex].isCall = true
                tools[acpIndex].action = action
                tools[acpIndex].call = call
            } else {
                tools.append(ToolActivity(scope: scope, toolID: toolID, isACP: acpID != nil, eventID: fallbackID,
                                          isCall: true, action: action, call: call))
            }
        } else if event.kind == "tool_result" {
            let index = acpID != nil ? acpIndex : tools.lastIndex { tool in
                guard tool.scope == scope else { return false }
                if let toolID { return tool.toolID == toolID }
                return tool.isCall && tool.outcomeKind == nil
            }
            let result = resultText(payload)
            let failed = payload["is_error"]?.bool == true ||
                ["failed", "error", "cancelled", "declined"].contains(payload["status"]?.string ?? "")
            let outcome: Outcome = failed ? .failed : .completed
            if let index {
                tools[index].result = result
                tools[index].outcomeKind = outcome
            } else {
                tools.append(ToolActivity(scope: scope, toolID: toolID, isACP: acpID != nil, eventID: fallbackID,
                                          isCall: false, action: "工具结果", result: result, outcomeKind: outcome))
            }
        }
    }

    private static func resultText(_ payload: [String: AnpaiAPI.JSONValue]) -> String {
        let text: String
        switch payload["type"] ?? payload["sessionUpdate"] {
        case nil, .string("tool_result"), .string("tool_call"), .string("tool_call_update"):
            let content = payload["content"]
            text = content?.string ?? content?.array?.compactMap { block -> String? in
                guard let fields = block.object else { return nil }
                let body = fields["type"]?.string == "content" ? fields["content"]?.object : fields
                return body?["type"]?.string == "text" ? body?["text"]?.string : nil
            }.joined(separator: "\n") ?? ""
        case .string("command_execution"):
            text = payload["aggregated_output"]?.string ?? ""
        default:
            return ""
        }
        let cleaned = DisplayText.clean(text).trimmingCharacters(in: .whitespacesAndNewlines)
        let prefix = cleaned.prefix(600)
        return prefix.endIndex == cleaned.endIndex ? cleaned : String(prefix) + "…"
    }
}

struct TurnSteps: Equatable {
    let title: String?
    let status: String?
    let duration: String?

    /// The caller can supply the output of formatTurnDuration once measured durations are wired in.
    init(_ tools: [ToolActivity], formattedDuration: String? = nil) {
        duration = formattedDuration.map { "用时 " + $0 }
        let calls = tools.filter(\.isCall)
        let results = tools.count - calls.count
        let completed = calls.count { $0.outcomeKind == .completed }
        let failed = calls.count { $0.outcomeKind == .failed }
        let unconfirmed = calls.count - completed - failed
        switch calls.count {
        case 0:
            title = results == 0 ? nil : "工具结果"
        case 1:
            title = calls.first?.action
        case _ where completed > 0:
            title = "完成 \(completed) 个步骤"
        default:
            title = "\(calls.count) 个步骤"
        }

        var counts: [String] = []
        if calls.count == 1, let call = calls.first {
            counts.append(call.status)
        } else {
            if failed > 0 { counts.append("\(failed) 个失败") }
            if unconfirmed > 0 { counts.append("\(unconfirmed) 个结果待确认") }
        }
        if results > 0 { counts.append("\(results) 条补充结果") }
        status = counts.isEmpty ? nil : counts.joined(separator: " · ")
    }
}

/// What a staff member is doing right now: the roster row's second line and its avatar's mark.
/// A run still going wins; then a run the service could not confirm or that failed, while the
/// supervisor still has the task `running`; else the person is at rest.
struct WorkerActivity: Equatable {
    enum Phase: Equatable { case running, needsAttention, idle }
    enum Attention: Equatable { case unknown, failed }

    let phase: Phase
    let attention: Attention?
    let taskID: String?
    let taskTitle: String?
    let runID: String?
    let sessionID: String?
    /// The run's own word: queued, running, done, failed or unknown; nil without a run.
    let runStatus: String?

    static let idle = WorkerActivity(phase: .idle, attention: nil, taskID: nil, taskTitle: nil,
                                     runID: nil, sessionID: nil, runStatus: nil)

    /// The avatar's mark; nil at rest.
    var status: String? {
        switch phase {
        case .running: "running"
        case .needsAttention: attention == .failed ? "failed" : "unknown"
        case .idle: nil
        }
    }

    /// One line: the state and the task's short title, or the person's own description at rest.
    func line(for bot: AnpaiAPI.Bot) -> String {
        let task = taskTitle.map(Self.shortTitle).flatMap { $0.isEmpty ? nil : $0 }
        switch phase {
        case .running: return task.map { "正在干活 · " + $0 } ?? "正在干活"
        case .needsAttention:
            let word = attention == .failed ? "运行失败" : "超时待确认"
            return task.map { word + " · " + $0 } ?? word
        case .idle: return Self.idleLine(for: bot)
        }
    }

    /// A staff member at rest: the CLI and model it runs on, else its role. Never its `brief`,
    /// which is a path in the skills directory.
    static func idleLine(for bot: AnpaiAPI.Bot) -> String {
        if let executor = bot.executors.first, !executor.cli.isEmpty {
            let model = clean(executor.model)
            return [cliName(executor.cli), model].compactMap { $0.isEmpty ? nil : $0 }.joined(separator: " · ")
        }
        switch bot.type {
        case "worker": return "执行员"
        case "reviewer": return "验收员"
        default: return "员工"
        }
    }

    static func cliName(_ cli: String) -> String {
        switch cli.lowercased() {
        case "codex": "Codex"
        case "claude-code", "claude": "Claude Code"
        case "opencode": "OpenCode"
        case "kimi-acp", "kimi": "Kimi"
        case "grok": "Grok"
        case "antigravity", "agy": "Antigravity"
        default: clean(cli)
        }
    }

    /// A concise action phrase for a worker tile or status line (6–10 CJK chars / ~12–16 half-width
    /// units): prefers the first non-empty line, strips absolute/relative/backticked paths and
    /// filler prefixes, and truncates gracefully when needed. The full cleaned title stays in tooltip.
    static func shortTitle(_ title: String) -> String {
        let cleaned = DisplayText.clean(title)
        let firstLine = firstMeaningfulLine(cleaned)
        guard !firstLine.isEmpty else { return "" }

        var text = stripBacktickTokens(firstLine)
        text = stripPathClauses(text)
        text = stripRedundantPrefixes(text)

        if text.isEmpty {
            text = fallbackSummary(from: firstLine)
        }
        return compressPhrase(text, maxUnits: 16)
    }

    private static func firstMeaningfulLine(_ cleaned: String) -> String {
        for raw in cleaned.split(whereSeparator: \.isNewline) {
            var line = String(raw)
                .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
                .trimmingCharacters(in: .whitespaces)
            line = line.replacingOccurrences(
                of: "^(?:(?:#{1,6}(?=\\s|$)|>|[-*+](?=\\s|$)|[0-9]{1,3}[.)](?=\\s|$))\\s*)+",
                with: "", options: .regularExpression
            ).trimmingCharacters(in: .whitespaces)
            if !line.isEmpty { return line }
        }
        return ""
    }

    private static func stripBacktickTokens(_ source: String) -> String {
        guard source.contains("`"),
              let regex = try? NSRegularExpression(pattern: "`([^`]+)`") else { return source }
        let ns = source as NSString
        let matches = regex.matches(in: source, range: NSRange(location: 0, length: ns.length))
        guard !matches.isEmpty else { return source }
        var output = ""
        var cursor = 0
        for match in matches {
            let full = match.range(at: 0)
            let inner = ns.substring(with: match.range(at: 1)).trimmingCharacters(in: .whitespaces)
            if full.location > cursor {
                output += ns.substring(with: NSRange(location: cursor, length: full.location - cursor))
            }
            if looksLikePath(inner) {
                output += " "
            } else {
                output += inner
            }
            cursor = full.location + full.length
        }
        if cursor < ns.length {
            output += ns.substring(from: cursor)
        }
        return output
    }

    private static func looksLikePath(_ token: String) -> Bool {
        guard !token.isEmpty else { return false }
        if token.hasPrefix("/") || token.hasPrefix("~/") || token.hasPrefix("./") || token.hasPrefix("../") {
            return true
        }
        if token.contains("\\") { return true }
        let slashCount = token.filter { $0 == "/" }.count
        if slashCount >= 2 { return true }
        if slashCount == 1 {
            if token.range(of: "^[0-9]{2}\\.[A-Za-z0-9_-]+/", options: .regularExpression) != nil {
                return true
            }
            if token.range(of: "\\.[A-Za-z0-9]{1,8}$", options: .regularExpression) != nil {
                return true
            }
        }
        return false
    }

    private static func stripPathClauses(_ source: String) -> String {
        var text = source
        // Stop path tokens before whitespace, CJK characters, or punctuation so glued paths like
        // "核查/Users/demo/project配置" strip only the path and keep adjacent Chinese words intact.
        let pathBody = #"[^\s\p{Han}，。；、：！？)）】\]」"'`]*"#
        let leadingBoundary = #"(?:^|(?<=[\s\p{Han}，。；、：:（(【\[「"']))"#
        let trailingBoundary = #"(?=$|[\s\p{Han}，。；、：！？)）】\]」"'`])"#

        let prepositionalPath = #"(?:^|(?<=[\s，。；、：:（(【\[「"']))在\s*(?:~/|\.\.?/|/[A-Za-z0-9._-]|[0-9]{2}\.[A-Za-z0-9_-]+/|[A-Za-z0-9._-]+/[A-Za-z0-9._-]+/)"#
            + pathBody + #"(?:\s*(?:目录|仓库|仓里|仓中|里|中|内|下|路径))?"# + trailingBoundary
        text = text.replacingOccurrences(of: prepositionalPath, with: " ", options: .regularExpression)

        let anchoredPath = leadingBoundary + #"(?:~/|\.\.?/|/[A-Za-z0-9._-])"# + pathBody
        text = text.replacingOccurrences(of: anchoredPath, with: " ", options: .regularExpression)

        let numberedDirPath = leadingBoundary + #"[0-9]{2}\.[A-Za-z0-9_-]+/"# + pathBody
        text = text.replacingOccurrences(of: numberedDirPath, with: " ", options: .regularExpression)

        let relativePath = leadingBoundary
            + #"[A-Za-z0-9_][A-Za-z0-9._-]*/(?:[A-Za-z0-9._-]+/[A-Za-z0-9._/-]*|[A-Za-z0-9._-]+\.[A-Za-z0-9]{1,8})"#
            + trailingBoundary
        text = text.replacingOccurrences(of: relativePath, with: " ", options: .regularExpression)

        return text
    }

    private static func stripRedundantPrefixes(_ source: String) -> String {
        var text = source
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)

        // Clean orphaned locative particles left behind after removing a path (e.g. "核查 中的规则").
        text = text.replacingOccurrences(of: "\\s+(?:里|中|内|下)的(?=\\S)", with: "", options: .regularExpression)
        text = text.replacingOccurrences(of: "\\s+(?:里|中|内|下)(?=\\s|$|[，。；、：！？])", with: "", options: .regularExpression)
        text = text.replacingOccurrences(of: "\\s+的(?=\\S)", with: "", options: .regularExpression)

        var previous = ""
        while text != previous {
            previous = text
            text = text.replacingOccurrences(of: "^[：:，,、\\-—·/|\\s]+", with: "", options: .regularExpression)
            // Only strip full polite phrases; never strip bare "请" so words like "请求日志排查" stay intact.
            for prefix in ["请帮我", "请你", "帮我"] {
                if text.hasPrefix(prefix) && text.count > prefix.count {
                    text = String(text.dropFirst(prefix.count))
                }
            }
            if text.hasPrefix("只读") && text.count > 2 {
                text = String(text.dropFirst(2))
            }
            text = text.replacingOccurrences(of: "^(?:在|对|针对|关于|把|将|从)\\s+", with: "", options: .regularExpression)
            text = text.trimmingCharacters(in: .whitespaces)
        }

        // Collapse spaces left between CJK characters after path removal, while keeping spaces around Latin words.
        text = text.replacingOccurrences(of: "(?<=[\\p{Han}])\\s+(?=[\\p{Han}])", with: "", options: .regularExpression)
        text = text.replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
        text = text.replacingOccurrences(of: "[，,、：:；;。\\-—·/\\s]+$", with: "", options: .regularExpression)
        return text.trimmingCharacters(in: .whitespaces)
    }

    private static func fallbackSummary(from line: String) -> String {
        let stripped = line.replacingOccurrences(of: "`", with: "").trimmingCharacters(in: .whitespaces)
        if let last = stripped.split(whereSeparator: { $0 == "/" || $0 == "\\" || $0.isWhitespace }).last,
           last != ".", last != ".." {
            return String(last)
        }
        return stripped
    }

    private static func visualWidth(of character: Character) -> Int {
        for scalar in character.unicodeScalars {
            let v = scalar.value
            if (0x1100...0x115F).contains(v) || (0x2E80...0xA4CF).contains(v)
                || (0xAC00...0xD7A3).contains(v) || (0xF900...0xFAFF).contains(v)
                || (0xFE10...0xFE6F).contains(v) || (0xFF00...0xFF60).contains(v)
                || (0xFFE0...0xFFE6).contains(v) || (0x20000...0x2FFFD).contains(v) {
                return 2
            }
        }
        return 1
    }

    private static func visualUnits(_ text: String) -> Int {
        text.reduce(0) { $0 + visualWidth(of: $1) }
    }

    private static func compressPhrase(_ text: String, maxUnits: Int) -> String {
        guard visualUnits(text) > maxUnits else { return text }

        // Prefer stopping at a natural clause boundary when it already forms a clear 3–8 CJK char phrase.
        let clauseBreaks = CharacterSet(charactersIn: "，；：。（(—｜|,;")
        var clausePrefix = ""
        var clauseUnits = 0
        for ch in text {
            if ch.unicodeScalars.allSatisfy({ clauseBreaks.contains($0) }) {
                let candidate = clausePrefix.trimmingCharacters(in: .whitespaces)
                if clauseUnits >= 6 && clauseUnits <= maxUnits && !candidate.isEmpty {
                    return candidate
                }
                break
            }
            let w = visualWidth(of: ch)
            if clauseUnits + w > maxUnits { break }
            clausePrefix.append(ch)
            clauseUnits += w
        }

        let budget = max(2, maxUnits - 1)
        var result = ""
        var units = 0
        for ch in text {
            let w = visualWidth(of: ch)
            if units + w > budget { break }
            result.append(ch)
            units += w
        }
        let trimmed = result.replacingOccurrences(of: "[\\s，,、：:；;。\\-—·/(\\[（【「]+$",
                                                  with: "", options: .regularExpression)
        return (trimmed.isEmpty ? result : trimmed) + "…"
    }

    private static func clean(_ value: String) -> String {
        DisplayText.clean(value).replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)
    }
}

/// The second line of a staff row in the sidebar: brand logo + clean model name + Chinese effort
/// suffix (omitting `default`). Never shows CLI names, task summaries, or file paths.
public struct StaffModelSubtitle: Equatable, Sendable {
    public let brand: ModelBrand?
    public let model: String
    public let effort: String?
    public let text: String

    public static func resolve(for bot: AnpaiAPI.Bot) -> StaffModelSubtitle {
        if let executor = bot.executors.first {
            let cleanModel = clean(ModelBrand.stripProviderPrefix(executor.model))
            if !cleanModel.isEmpty {
                let brand = ModelBrand.detect(model: executor.model, cli: executor.cli)
                let effortLabel = effortSuffix(executor.effort)
                let text = effortLabel.map { "\(cleanModel) · \($0)" } ?? cleanModel
                return StaffModelSubtitle(brand: brand, model: cleanModel, effort: effortLabel, text: text)
            }
        }
        let fallback: String = switch bot.type {
        case "worker": "执行员"
        case "reviewer": "验收员"
        default: "员工"
        }
        return StaffModelSubtitle(brand: nil, model: "", effort: nil, text: fallback)
    }

    public static func effortSuffix(_ raw: String) -> String? {
        let value = raw.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !value.isEmpty, value != "default" else { return nil }
        switch value {
        case "low": return "低"
        case "medium": return "中"
        case "high": return "高"
        case "xhigh": return "更高"
        case "max": return "最高"
        default: return clean(raw)
        }
    }

    private static func clean(_ value: String) -> String {
        DisplayText.clean(value)
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)
    }
}

/// Active CLI, model, and effort level shown as a compact pill in the composer's bottom toolbar.
/// Pure value type so resolution, formatting, and tooltip rules stay verifiable without a window.
public struct ComposerRuntimeBadge: Equatable, Sendable {
    public let cli: String
    public let cliTitle: String
    public let model: String
    public let effortLabel: String?
    public let tooltip: String
    public let compactText: String
    public let fullText: String

    public init(cli: String, cliTitle: String, model: String, effortLabel: String?,
                tooltip: String, compactText: String, fullText: String) {
        self.cli = cli
        self.cliTitle = cliTitle
        self.model = model
        self.effortLabel = effortLabel
        self.tooltip = tooltip
        self.compactText = compactText
        self.fullText = fullText
    }

    public enum BrandIcon: Equatable, Sendable {
        case model(ModelBrand)
        case liang(sourceID: String)
    }

    /// LiangUI `SourceLogo` identifier when the CLI has a dedicated Liang brand mark.
    public var liangSourceID: String? {
        switch cli.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() {
        case "antigravity", "agy": return "antigravity"
        default: return nil
        }
    }

    public var brand: ModelBrand? {
        if let detected = ModelBrand.detect(model: model, cli: cli) { return detected }
        if cli.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "acp" { return .kimi }
        return nil
    }

    public var brandIcon: BrandIcon? {
        if let sourceID = liangSourceID { return .liang(sourceID: sourceID) }
        return brand.map(BrandIcon.model)
    }

    public static func cliTitle(for cli: String) -> String {
        let cleaned = clean(cli)
        switch cleaned.lowercased() {
        case "opencode": return "OpenCode"
        case "codex": return "Codex"
        case "claude-code", "claude": return "Claude Code"
        case "acp", "kimi-acp", "kimi": return "Kimi Code"
        case "grok": return "Grok"
        case "antigravity", "agy": return "Antigravity"
        default: return cleaned
        }
    }

    public static func effortLabel(for effort: String) -> String? {
        StaffModelSubtitle.effortSuffix(effort)
    }

    /// Resolves the active runtime metadata for the current conversation without fabricating placeholders:
    /// 1) When a session is bound to `session.cli`, match the bot's executor for that CLI (falling back
    ///    to `executors.first`), combining any runtime-reported model/effort with the executor's config.
    /// 2) Before a session exists, use the selected bot's primary (`executors.first`) configuration.
    /// 3) When no bot is selected or the bot has no executors, return `nil`.
    public static func resolve(
        bot: AnpaiAPI.Bot?,
        session: AnpaiAPI.Session? = nil,
        reportedModel: String? = nil,
        reportedEffort: String? = nil
    ) -> ComposerRuntimeBadge? {
        guard let bot, !bot.executors.isEmpty else { return nil }

        let matchingSession = session.flatMap { $0.bot_id == bot.id ? $0 : nil }
        let sessionCLI = matchingSession.flatMap { nonEmpty($0.cli) }

        let baseExecutor: AnpaiAPI.Executor
        let rawCLI: String
        if let sessionCLI {
            if let matched = bot.executors.first(where: { clean($0.cli).lowercased() == sessionCLI.lowercased() }) {
                baseExecutor = matched
                rawCLI = clean(matched.cli)
            } else {
                baseExecutor = bot.executors[0]
                rawCLI = sessionCLI
            }
        } else {
            baseExecutor = bot.executors[0]
            rawCLI = clean(baseExecutor.cli)
        }

        guard !rawCLI.isEmpty else { return nil }

        let model = reportedModel.flatMap(nonEmpty) ?? clean(baseExecutor.model)
        let effortRaw = reportedEffort.flatMap(nonEmpty) ?? clean(baseExecutor.effort)
        let title = cliTitle(for: rawCLI)
        let effort = effortLabel(for: effortRaw)

        let fullParts = [title, model.isEmpty ? nil : model, effort].compactMap { $0 }
        let fullText = fullParts.joined(separator: " · ")

        let shortModel = clean(ModelBrand.stripProviderPrefix(model))
        let compactParts = [title, shortModel.isEmpty ? nil : shortModel, effort].compactMap { $0 }
        let compactText = compactParts.joined(separator: " · ")

        var tooltipLines: [String] = []
        tooltipLines.append(title == rawCLI ? "CLI：\(rawCLI)" : "CLI：\(title)（\(rawCLI)）")
        if !model.isEmpty { tooltipLines.append("模型：\(model)") }
        tooltipLines.append("思考程度：\(effort ?? "默认")")

        return ComposerRuntimeBadge(
            cli: rawCLI,
            cliTitle: title,
            model: model,
            effortLabel: effort,
            tooltip: tooltipLines.joined(separator: "\n"),
            compactText: compactText,
            fullText: fullText
        )
    }

    private static func nonEmpty(_ value: String) -> String? {
        let cleaned = clean(value)
        return cleaned.isEmpty ? nil : cleaned
    }

    private static func clean(_ value: String) -> String {
        DisplayText.clean(value)
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)
    }
}

/// Compact tile model for the supervisor's top live workers strip: name above avatar, top-left status
/// dot on the avatar, and a single-line task summary below.
struct SupervisorWorkerTile: Identifiable, Equatable {
    let id: String
    let botID: String
    let sessionID: String
    let name: String
    let summary: String
    let fullTitle: String
    let statusMark: String?
    let kind: SupervisorRun.Kind
    let style: AvatarStyle
    let accessibilityLabel: String
    let offline: Bool

    var helpText: String {
        offline ? "\(fullTitle)（离线前的状态）" : fullTitle
    }
}

/// One run under the supervisor whose conversation is open, for the live bar above the timeline.
struct SupervisorRun: Identifiable, Equatable {
    enum Kind: Equatable { case running, unknown, failed, done }

    let task: AnpaiAPI.Task
    let run: AnpaiAPI.Run
    let kind: Kind
    /// When this run ended in this window; nil while it is still going.
    let finishedAt: Date?

    var id: String { run.id }
    /// Who runs it; one person may run several tasks at once.
    var botID: String { run.executor }
    /// Running first, then what waits for the supervisor, then what just finished.
    var rank: Int {
        switch kind {
        case .running: 0
        case .unknown, .failed: 1
        case .done: 2
        }
    }

    var status: ChatStatus {
        switch kind {
        case .running: ChatStatus(.pending, "运行中")
        case .unknown: ChatStatus(.warning, "超时待确认")
        case .failed: ChatStatus(.failure, "运行失败")
        case .done: ChatStatus(.success, "已完成")
        }
    }
    /// The avatar's mark on the card, the same one the roster row shows for this person.
    var mark: String? {
        switch kind {
        case .running: "running"
        case .unknown: "unknown"
        case .failed: "failed"
        case .done: nil
        }
    }

    /// Running: when its session began. Finished: when it ended in this window.
    func time(sessionStartedAt: String?, now: Date) -> String? {
        if let finishedAt {
            return finishedAt.formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits)) + " 完成"
        }
        guard let sessionStartedAt, let date = SessionDate.parse(sessionStartedAt), date <= now else { return nil }
        let clock = date.formatted(.dateTime.hour(.twoDigits(amPM: .omitted)).minute(.twoDigits))
        return Calendar.current.isDate(date, inSameDayAs: now) ? clock + " 开始"
            : date.formatted(.dateTime.month(.defaultDigits).day()) + " " + clock + " 开始"
    }

    /// The bar's one line: who is busy, what waits, what just finished. People are counted once
    /// however many tasks they run; the tasks are added when there are more of them than people.
    static func summary(_ runs: [SupervisorRun]) -> String {
        func count(_ kind: Kind) -> Int { runs.filter { $0.kind == kind }.count }
        var parts: [String] = []
        let running = runs.filter { $0.kind == .running }
        let people = Set(running.map(\.botID)).count
        if people > 0 {
            parts.append(running.count > people ? "\(people) 位在干活 · \(running.count) 项" : "\(people) 位在干活")
        }
        let unknown = count(.unknown)
        if unknown > 0 { parts.append("\(unknown) 项超时待确认") }
        let failed = count(.failed)
        if failed > 0 { parts.append("\(failed) 项运行失败") }
        let done = count(.done)
        if done > 0 { parts.append("\(done) 项刚完成") }
        return (["手下动态"] + parts).joined(separator: " · ")
    }

    /// Compact tile representation for the minimal avatar strip above the supervisor's timeline.
    func tile(bot: AnpaiAPI.Bot?, dark: Bool, offline: Bool = false) -> SupervisorWorkerTile {
        let name = bot.map { DisplayText.clean($0.name) } ?? "执行员"
        let fullTitle = DisplayText.clean(task.title)
        let summary = WorkerActivity.shortTitle(fullTitle)
        let style = BotAvatarStyle.resolve(id: run.executor, type: bot?.type ?? "worker",
                                           avatar: bot?.avatar ?? BotAvatarStyle.defaultAvatar, dark: dark)
        return SupervisorWorkerTile(
            id: run.id,
            botID: run.executor,
            sessionID: run.session_id,
            name: name,
            summary: summary,
            fullTitle: fullTitle,
            statusMark: mark,
            kind: kind,
            style: style,
            accessibilityLabel: "\(name)，\(status.text)，\(summary)",
            offline: offline
        )
    }
}

extension ConversationModel.Turn {
    var displayedFailureReason: String? {
        guard state == "failed", kind == .conversation else { return nil }
        return failureReason.map(DisplayText.clean)
    }
}

enum ConversationRow: Identifiable, Equatable {
    case message(ConversationModel.History)
    case echo(ConversationModel.Echo)
    case turn(ConversationModel.Turn)
    case gap(ConversationModel.StreamGap)
    var id: String {
        switch self {
        case .message(let value): "message-" + value.id
        case .echo(let value): "echo-" + value.id
        case .turn(let value): "turn-" + value.id
        case .gap(let value): "gap-" + value.id
        }
    }
    /// What the timeline's `ForEach` takes as identity: an echo and the stored message it turns
    /// into are one row, so that moment does not replay an entrance (B2). `id` stays as it is;
    /// tests pin its `echo-` and `message-` spellings.
    var viewID: String {
        switch self {
        case .message(let value): "msg-" + value.id
        case .echo(let value): "msg-" + value.id
        case .turn(let value): "turn-" + value.id
        case .gap(let value): "gap-" + value.id
        }
    }
}

extension ConversationModel {
    func supervisorWorkerTiles(dark: Bool) -> [SupervisorWorkerTile] {
        let offline = connection == .unavailable
        return supervisorRuns()
            .filter { $0.kind == .running }
            .map { item in
                let bot = bots.first { $0.id == item.run.executor }
                return item.tile(bot: bot, dark: dark, offline: offline)
            }
    }

    /// Only a unique local question or owner notice (or an owner worker handoff into a human
    /// supervisor session) and its durable handoff reply can authorize formatting. Resumed
    /// conversations share a timeline, but each pair must belong to one human session.
    static func confirmedReplies(_ records: [AnpaiAPI.SessionMessage], sessions: [AnpaiAPI.Session],
                                 statuses: [AnpaiAPI.SessionTurn], turns: [Turn], excluded: Set<String>) -> Set<String> {
        let pairs = Dictionary(grouping: records, by: \.turn_id)
        let bySession = Dictionary(grouping: sessions, by: \.id)
        let byTurn = Dictionary(grouping: turns, by: \.id)
        let validThreads = Set(sessions.map(\.id))
        var result = Set<String>()
        for status in statuses {
            guard !status.id.isEmpty, ["succeeded", "failed", "interrupted"].contains(status.state),
                  let matches = bySession[status.session_id], matches.count == 1,
                  let session = matches.first, !session.bot_id.isEmpty,
                  let owners = byTurn[status.id], owners.count == 1, let turn = owners.first,
                  turn.sessionID == session.id, turn.state == status.state, turn.kind == .conversation,
                  let pair = pairs[status.id], pair.count == 2 else { continue }
            let input = pair[0], reply = pair[1]
            guard input.seq < reply.seq, !excluded.contains(input.message.mid), !excluded.contains(reply.message.mid),
                  turn.inputMID == nil || turn.inputMID == input.message.mid else { continue }
            let isDirectHumanTurn =
                (input.isDirectOwnerMessage(in: session, kind: "question", from: "local", to: session.bot_id)
                    || input.isDirectOwnerMessage(in: session, kind: "notice", from: "local", to: session.bot_id))
                && reply.isDirectOwnerMessage(in: session, kind: "handoff", from: session.bot_id, to: "local")
            let isWorkerHandoffTurn =
                session.origin == "human" && !session.id.isEmpty
                && input.session_id == session.id && reply.session_id == session.id
                && !input.message.mid.isEmpty && !reply.message.mid.isEmpty
                && input.message.hop == 0 && reply.message.hop == 0
                && input.message.trust == "owner" && reply.message.trust == "owner"
                && input.message.kind == "handoff" && reply.message.kind == "handoff"
                && !input.message.from.isEmpty && input.message.from != "local" && input.message.from != session.bot_id
                && input.message.to == session.bot_id
                && reply.message.from == session.bot_id && reply.message.to == input.message.from
                && input.message.thread == reply.message.thread && validThreads.contains(input.message.thread)
            guard isDirectHumanTurn || isWorkerHandoffTurn else { continue }
            result.insert(reply.message.mid)
        }
        return result
    }

    var conversationRows: [ConversationRow] {
        var rows: [ConversationRow] = [], used: Set<String> = []
        func attach(_ id: String, turnID: String?) {
            for turn in currentTurns where !used.contains(turn.id) && (turnID == turn.id || id == turn.inputMID) {
                rows.append(.turn(turn)); used.insert(turn.id)
            }
        }
        for message in history {
            rows.append(.message(message))
            guard message.triggersTurn else { continue }
            attach(message.id, turnID: message.turnID)
        }
        // A message just sent sits at the bottom under its own mid until history carries it.
        for echo in currentEchoes {
            rows.append(.echo(echo))
            attach(echo.id, turnID: nil)
        }
        // Unlinked legacy events cannot safely be assigned to a later message.
        let unlinked = currentTurns.filter { !used.contains($0.id) }.map(ConversationRow.turn)
        return unlinked + rows
    }
    /// Stored replies that a turn row draws itself, so the reply keeps the turn as its identity
    /// from the first streamed chunk to the stored record. Keyed by turn ID.
    var repliesDrawnByTurns: [String: [History]] {
        var result: [String: [History]] = [:]
        var owner: Turn?
        for row in conversationRows {
            switch row {
            case .turn(let turn): owner = outputIsInHistory(turn) ? turn : nil
            case .message(let message) where message.isReply:
                if let turn = owner, message.turnID == nil || message.turnID == turn.id { result[turn.id, default: []].append(message) }
                else { owner = nil }
            default: owner = nil
            }
        }
        return result
    }
    var timeline: [ConversationRow] {
        let rows = conversationRows
        let ids = Set(rows.map(\.id))
        let markers = Dictionary(grouping: currentStreamGaps) { gap -> String? in
            if let turn = gap.turnID, ids.contains("turn-" + turn) { return "turn-" + turn }
            return gap.anchor.flatMap { ids.contains($0) ? $0 : nil }
        }
        return (markers[nil] ?? []).map(ConversationRow.gap) + rows.flatMap { row in
            [row] + (markers[row.id] ?? []).map(ConversationRow.gap)
        }
    }
}

enum SessionDate {
    static func parse(_ value: String) -> Date? {
        (try? Date(value, strategy: .iso8601)) ?? (try? Date(value, strategy: .iso8601.time(includingFractionalSeconds: true)))
    }

    static func label(_ value: String, now: Date = Date(), calendar: Calendar = .current) -> String {
        let iso = ISO8601DateFormatter()
        let date = iso.date(from: value) ?? { iso.formatOptions = [.withInternetDateTime, .withFractionalSeconds]; return iso.date(from: value) }()
        guard let date else { return DisplayText.clean(value) }
        let format = DateFormatter(); format.locale = Locale(identifier: "zh_CN"); format.calendar = calendar
        format.timeZone = calendar.timeZone
        if calendar.isDate(date, inSameDayAs: now) { format.dateFormat = "HH:mm"; return "今天 " + format.string(from: date) }
        if let yesterday = calendar.date(byAdding: .day, value: -1, to: now), calendar.isDate(date, inSameDayAs: yesterday) {
            format.dateFormat = "HH:mm"; return "昨天 " + format.string(from: date)
        }
        format.dateFormat = calendar.component(.year, from: date) == calendar.component(.year, from: now) ? "M月d日 HH:mm" : "yyyy年M月d日 HH:mm"
        return format.string(from: date)
    }
}

enum ChatPage { case unopened, waiting, empty, failed, messages }
enum ChatBanner { case offline, interrupted, lease, inbox, missing }

enum ChatInput {
    static func deliveryLine(_ delivery: AnpaiAPI.ImageDelivery) -> String? {
        switch delivery.state {
        case .pending: "图片正在交付"
        case .delivered: nil
        case .rejected: "图片未送达：" + (delivery.reason ?? "对方未接收")
        case .unconfirmed: "图片送达未确认"
        }
    }

    enum Action { case native, send, explain, ignore }

    static func action(marked: Bool, shift: Bool, text: String, hasImages: Bool = false,
                       writable: Bool, canSend: Bool) -> Action {
        if marked || shift { return .native }
        guard writable, hasImages || !text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else { return .ignore }
        return canSend ? .send : .explain
    }

    static func canStop(state: String, elapsed: Duration) -> Bool {
        state == "running" && elapsed >= ComposerKeys.stopGuard
    }
}

enum ChatMessage {
    static func width(column: CGFloat, measured: CGFloat) -> CGFloat {
        min(column * 0.72, measured + 32)
    }

    static func phase(_ state: String, elapsed: String? = nil) -> String? {
        let label: String
        switch state {
        case "starting": label = "正在启动"
        case "busy", "running": label = "正在回答"
        case "cancel_pending": label = "正在停止"
        case "interrupted": label = "已停止"
        case "failed": label = "出错了"
        case "succeeded", "history": return elapsed
        case "ended": label = "已结束"
        default: label = "状态不明"
        }
        return [label, elapsed].compactMap { $0 }.joined(separator: " · ")
    }
}

extension ConversationModel {
    var chatPage: ChatPage {
        guard selectedSession != nil else { return .unopened }
        guard history.isEmpty, currentEchoes.isEmpty, currentTurns.isEmpty, unreadableMessages == 0,
              currentStreamGaps.isEmpty else { return .messages }
        switch historyRead {
        case .waiting: return .waiting
        case .failed: return .failed
        case .ready: return selectedSession?.state == "idle" ? .empty : .messages
        }
    }

    var chatBanner: ChatBanner? {
        if connection == .unavailable { return .offline }
        if selectedSession?.state == "unknown" { return .interrupted }
        if leaseStatus != nil { return .lease }
        if canResumeInbox || inboxChecking || (inboxFeedback != nil && inboxRecoveryConfirmation == nil) { return .inbox }
        if unreadableMessages > 0 && !unreadableMessagesRereading { return .missing }
        return nil
    }

    var chatPhase: String? {
        currentTurns.last.flatMap { ChatMessage.phase($0.state) }
    }

    var selectedSupervisorIsArchived: Bool {
        guard let bot = selectedBot, BotAvatarStyle.supervisorTypes.contains(bot.type) else { return false }
        return archivedSupervisors.isArchived(bot.id)
    }

    var composerRuntimeBadge: ComposerRuntimeBadge? {
        let run = selectedSession.flatMap { runtimeRun(forSessionID: $0.id) }
        let reportedModel = run.map(\.model).flatMap(Self.nonEmptyRuntimeField) ?? latestReportedTurnModel
        let reportedEffort = run.map(\.effort).flatMap(Self.nonEmptyRuntimeField)
        return ComposerRuntimeBadge.resolve(
            bot: selectedBot,
            session: selectedSession,
            reportedModel: reportedModel,
            reportedEffort: reportedEffort
        )
    }

    private var latestReportedTurnModel: String? {
        for turn in currentTurns.reversed() {
            for key in turn.toolEvents.keys.sorted(by: >) {
                if let model = turn.toolEvents[key]?.payload["model"]?.string,
                   let cleaned = Self.nonEmptyRuntimeField(model) {
                    return cleaned
                }
            }
        }
        return nil
    }

    private func runtimeRun(forSessionID sessionID: String) -> AnpaiAPI.Run? {
        if let finished = finishedRuns.values.first(where: { $0.run.session_id == sessionID }) {
            return finished.run
        }
        for runs in taskRuns.values {
            if let match = runs.last(where: { $0.session_id == sessionID }) {
                return match
            }
        }
        if let match = work.runs.last(where: { $0.session_id == sessionID }) {
            return match
        }
        if let match = work.boardRuns.values.first(where: { $0.session_id == sessionID }) {
            return match
        }
        return nil
    }

    private static func nonEmptyRuntimeField(_ raw: String) -> String? {
        let value = DisplayText.clean(raw)
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)
        return value.isEmpty ? nil : value
    }

    func supervisorRoster(query: String = "") -> SupervisorRosterPartition {
        let existingIDs = bots.lazy
            .filter { BotAvatarStyle.supervisorTypes.contains($0.type) }
            .map(\.id)
        let validArchived = archivedSupervisors.prune(existingBotIDs: existingIDs)
        return SupervisorRosterPartition(bots: bots, query: query, archivedIDs: validArchived)
    }
}

/// Pure partition of supervisors into active and archived groups for the conversation sidebar,
/// keeping search matching and order deterministic without a window.
struct SupervisorRosterPartition: Equatable {
    let leads: [AnpaiAPI.Bot]
    let activeLeads: [AnpaiAPI.Bot]
    let archivedLeads: [AnpaiAPI.Bot]
    let isSearching: Bool
    let noMatch: String?

    var activeIDs: [String] { activeLeads.map(\.id) }
    var archivedIDs: [String] { archivedLeads.map(\.id) }
    var autoExpandsArchived: Bool { isSearching && !archivedLeads.isEmpty }
    var showsAllArchivedEmptyState: Bool { !isSearching && activeLeads.isEmpty && !archivedLeads.isEmpty }

    init(bots: [AnpaiAPI.Bot], query: String, archivedIDs: Set<String>) {
        let supervisors = bots.filter { BotAvatarStyle.supervisorTypes.contains($0.type) }
        let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
        let matched = supervisors.filter { term.isEmpty || DisplayText.clean($0.name).localizedCaseInsensitiveContains(term) }
        leads = matched
        activeLeads = matched.filter { !archivedIDs.contains($0.id) }
        archivedLeads = matched.filter { archivedIDs.contains($0.id) }
        isSearching = !term.isEmpty
        noMatch = !term.isEmpty && matched.isEmpty ? "没找到「\(term)」" : nil
    }
}
