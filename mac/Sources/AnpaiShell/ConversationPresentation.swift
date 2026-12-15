import Foundation

private extension AnpaiAPI.JSONValue {
    var string: String? { if case .string(let value) = self { return value }; return nil }
    var object: [String: AnpaiAPI.JSONValue]? { if case .object(let value) = self { return value }; return nil }
    var bool: Bool? { if case .bool(let value) = self { return value }; return nil }
    var array: [AnpaiAPI.JSONValue]? { if case .array(let value) = self { return value }; return nil }
}

/// One line that says what a tool call did (C12). The order is fixed: a command first, then the
/// supervisor's own five tools, the usual native tools, an outside tool, Codex's item types, the
/// `kind` ACP and Grok send, the title the CLI gave itself, and a plain fallback. No identifier
/// and no full path reaches the title; one call stays one line.
enum ToolTitle {
    static func call(_ payload: [String: AnpaiAPI.JSONValue]) -> String {
        let input = payload["input"]?.object ?? payload["rawInput"]?.object ?? [:]
        let name = payload["name"]?.string ?? payload["toolName"]?.string
        if let command = commandLine(input, payload), let first = command.split(separator: "\n").first {
            return whole("运行 " + first)
        }
        if let name, name.hasPrefix("mcp__anpai__"), let title = supervisor(name, input: input) { return whole(title) }
        if let name, let title = native(name, input: input) { return whole(title) }
        if let name, let title = outside(name) { return whole(title) }
        if let type = payload["type"]?.string, let title = codex(type) { return whole(title) }
        if let kind = payload["kind"]?.string, kind != "other", let title = kindTitle(kind, payload: payload) { return whole(title) }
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
        case "command_execution": return nil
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
        let pieces = path.split(separator: "/", omittingEmptySubsequences: true)
        guard let last = pieces.last, !last.isEmpty else { return nil }
        return String(last)
    }

    private static func host(_ address: String) -> String? {
        guard let components = URLComponents(string: address), let host = components.host, !host.isEmpty else { return nil }
        return host
    }

    /// An argument stays short; the whole line keeps the limit the title has always had.
    private static func part(_ value: String) -> String { String(value.prefix(40)) }
    private static func whole(_ value: String) -> String { String(value.prefix(100)) }
}

/// Whether the timeline follows new content to the bottom (C5、动效 B3). Only the rule and its
/// state live here; the curve and the duration belong to the second part.
struct TimelineFollow: Equatable {
    /// How far the last row may sit below the visible bottom edge and still count as being at the bottom.
    static let slack: CGFloat = 24
    private(set) var isAtBottom = true
    /// Content arrived while the reader is further up: 「↓ 新消息」 is showing.
    private(set) var hasNewBelow = false

    /// The reader moved. Within `slack` of the bottom counts as being there.
    mutating func moved(distance: CGFloat) {
        guard distance.isFinite else { return }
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

    /// 「↓ 新消息」 was pressed, or another conversation was opened: start again at the bottom.
    mutating func landed() { isAtBottom = true; hasNewBelow = false }
}

struct ToolActivity: Identifiable, Equatable {
    let id: String
    var title: String
    var call: String = ""
    var result: String = ""
    enum Outcome {
        case completed, failed
        var displayText: String { self == .completed ? "完成" : "失败" }
    }
    var outcomeKind: Outcome?
    var outcome: String { outcomeKind?.displayText ?? "" }

    /// `fallbackID` names a call the event does not name itself. The model passes the event's own
    /// sequence, so rebuilding the table gives the same call the same identity every time (A5);
    /// a caller that has nothing to pass gets a fresh one, as before.
    static func record(_ event: AnpaiAPI.TurnEvent, in tools: inout [ToolActivity],
                       fallbackID: String = UUID().uuidString) {
        let p = event.payload
        let id = p["tool_use_id"]?.string ?? p["toolCallId"]?.string ?? p["item_id"]?.string ?? p["id"]?.string
        let json = (try? JSONEncoder().encode(p)).flatMap { String(data: $0, encoding: .utf8) } ?? ""
        if event.kind == "tool_call" {
            tools.append(ToolActivity(id: id ?? fallbackID, title: ToolTitle.call(p), call: json))
        } else {
            let index = id.flatMap { key in tools.lastIndex { $0.id == key } }
                ?? (id == nil ? tools.lastIndex { $0.result.isEmpty } : nil)
            let failed = p["is_error"]?.bool == true || ["failed", "error"].contains(p["status"]?.string ?? "")
            if let index { tools[index].result = json; tools[index].outcomeKind = failed ? .failed : .completed }
            else { tools.append(ToolActivity(id: id ?? fallbackID, title: "工具结果", result: json, outcomeKind: failed ? .failed : .completed)) }
        }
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
    var conversationRows: [ConversationRow] {
        var rows: [ConversationRow] = [], used: Set<String> = []
        func attach(_ id: String, turnID: String?) {
            for turn in currentTurns where !used.contains(turn.id) && (turnID == turn.id || id == turn.inputMID) {
                rows.append(.turn(turn)); used.insert(turn.id)
            }
        }
        for message in history {
            rows.append(.message(message))
            guard message.outgoing else { continue }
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
            case .message(let message) where !message.outgoing:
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
        if canResumeInbox || inboxFeedback != nil || inboxChecking { return .inbox }
        if unreadableMessages > 0 && !unreadableMessagesRereading { return .missing }
        return nil
    }

    var chatPhase: String? {
        currentTurns.last.flatMap { ChatMessage.phase($0.state) }
    }
}
