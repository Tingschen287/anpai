import Foundation

private extension AnpaiAPI.JSONValue {
    var string: String? { if case .string(let value) = self { return value }; return nil }
    var object: [String: AnpaiAPI.JSONValue]? { if case .object(let value) = self { return value }; return nil }
    var bool: Bool? { if case .bool(let value) = self { return value }; return nil }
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

    static func record(_ event: AnpaiAPI.TurnEvent, in tools: inout [ToolActivity]) {
        let p = event.payload
        let id = p["tool_use_id"]?.string ?? p["toolCallId"]?.string ?? p["item_id"]?.string ?? p["id"]?.string
        let json = (try? JSONEncoder().encode(p)).flatMap { String(data: $0, encoding: .utf8) } ?? ""
        if event.kind == "tool_call" {
            let name = p["name"]?.string ?? p["title"]?.string ?? p["type"]?.string ?? "工具"
            let input = p["input"]?.object ?? p["rawInput"]?.object ?? [:]
            let command = input["command"]?.string ?? p["command"]?.string
            let label = command.flatMap { $0.split(separator: "\n").first.map { "运行 " + String($0) } } ?? name
            tools.append(ToolActivity(id: id ?? UUID().uuidString, title: String(label.prefix(100)), call: json))
        } else {
            let index = id.flatMap { key in tools.lastIndex { $0.id == key } }
                ?? (id == nil ? tools.lastIndex { $0.result.isEmpty } : nil)
            let failed = p["is_error"]?.bool == true || ["failed", "error"].contains(p["status"]?.string ?? "")
            if let index { tools[index].result = json; tools[index].outcomeKind = failed ? .failed : .completed }
            else { tools.append(ToolActivity(id: id ?? UUID().uuidString, title: "工具结果", result: json, outcomeKind: failed ? .failed : .completed)) }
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
