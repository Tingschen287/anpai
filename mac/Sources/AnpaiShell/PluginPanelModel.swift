import Foundation

/// Panel IDs are scoped to a plugin, so two plugins may use the same ID.
struct PanelKey: Hashable, Sendable {
    let pluginID: String
    let panelID: String
}

/// Bound the work done by display-side cleaning as well as the final layout.
private struct PanelDisplayBudget {
    static let textLimit = 16_384
    static let fieldLimit = 4_096
    static let entryLimit = 200
    private var remainingText = textLimit
    private var remainingEntries = entryLimit
    private(set) var truncated = false

    mutating func take(_ values: [AnpaiAPI.JSONValue]) -> ArraySlice<AnpaiAPI.JSONValue> {
        let count = min(values.count, remainingEntries)
        remainingEntries -= count
        if count < values.count { truncated = true }
        return values.prefix(count)
    }

    mutating func takeEntry() -> Bool {
        guard remainingEntries > 0 else { truncated = true; return false }
        remainingEntries -= 1
        return true
    }

    mutating func display(_ input: String) -> String {
        let limit = min(Self.fieldLimit, remainingText)
        guard limit > 0 else { truncated = true; return "" }
        // Extra bounded context lets the existing cleaner recognize secrets that
        // cross the visible boundary. Never clean the entire untrusted string.
        let context = 256
        let scalars = Array(input.unicodeScalars.prefix(limit + context + 1))
        if scalars.count > limit { truncated = true }
        let cutInput = scalars.count > limit + context
        let raw = String(String.UnicodeScalarView(scalars.prefix(limit + context)))
        var safe = EventText.clean(raw)
        if cutInput && safe.unicodeScalars.prefix(limit + 128).count <= limit + 127 {
            // If filtering brought the cut edge into view, discard the unfinished
            // word so a partial credential cannot evade the existing redactors.
            if let boundary = safe.rangeOfCharacter(from: .whitespacesAndNewlines, options: .backwards) {
                safe = String(safe[..<boundary.upperBound])
            } else {
                safe = ""
            }
        }
        let visible = String(String.UnicodeScalarView(safe.unicodeScalars.prefix(limit)))
        remainingText -= visible.unicodeScalars.count
        return visible
    }
}

/// The six declarative panel forms accepted by the service contract.
/// Identifiers are kept verbatim for routing; every display string is cleaned.
struct PluginPanel: Identifiable, Equatable, Sendable {
    struct ListItem: Equatable, Sendable {
        let id: String
        let label: String
    }

    struct TreeNode: Equatable, Sendable {
        let id: String
        let label: String
        let parentID: String?
    }

    struct Entry: Equatable, Sendable {
        let key: String
        let value: String
    }

    struct ActionButton: Equatable, Sendable {
        let id: String
        let title: String
        let action: String
    }

    enum Content: Equatable, Sendable {
        case list([ListItem])
        case tree([TreeNode])
        case table(columns: [String], rows: [[String]])
        case kv([Entry])
        case markdown(String)
        case buttons([ActionButton])
    }

    enum ParseError: Error, Equatable {
        case invalidPluginID
        case invalidPanel
        case invalidData
    }

    let id: PanelKey
    let title: String
    let content: Content
    let isTruncated: Bool

    static let maxTextScalars = PanelDisplayBudget.textLimit
    static let maxFieldScalars = PanelDisplayBudget.fieldLimit
    static let maxEntries = PanelDisplayBudget.entryLimit

    init(update: AnpaiAPI.PanelUpdate) throws {
        guard let match = update.plugin_id.range(of: "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", options: .regularExpression),
              match.lowerBound == update.plugin_id.startIndex, match.upperBound == update.plugin_id.endIndex else {
            throw ParseError.invalidPluginID
        }
        let panel = update.panel
        guard !panel.id.isEmpty, !panel.title.isEmpty, panel.slot == "right" else {
            throw ParseError.invalidPanel
        }
        id = PanelKey(pluginID: update.plugin_id, panelID: panel.id)
        var budget = PanelDisplayBudget()
        title = budget.display(panel.title)
        switch panel.kind {
        case "list":
            try Self.requireKeys(panel.data, ["items"])
            let items = budget.take(try Self.array(panel.data["items"]))
            content = .list(try items.map { value in
                let item = try Self.object(value, ["id", "label"])
                return ListItem(id: try Self.string(item["id"]), label: budget.display(try Self.string(item["label"])))
            })
        case "tree":
            try Self.requireKeys(panel.data, ["nodes"])
            let nodes = budget.take(try Self.array(panel.data["nodes"]))
            content = .tree(try nodes.map { value in
                let node = try Self.object(value, ["id", "label", "parent_id"])
                let parent: String?
                switch node["parent_id"] {
                case .null: parent = nil
                case .string(let value): parent = value
                default: throw ParseError.invalidData
                }
                return TreeNode(id: try Self.string(node["id"]), label: budget.display(try Self.string(node["label"])), parentID: parent)
            })
        case "table":
            try Self.requireKeys(panel.data, ["columns", "rows"])
            let columnValues = budget.take(try Self.array(panel.data["columns"]))
            let columns = try columnValues.map { budget.display(try Self.string($0)) }
            var rows: [[String]] = []
            for row in try Self.array(panel.data["rows"]) {
                guard budget.takeEntry() else { break }
                let cells = budget.take(try Self.array(row))
                rows.append(try cells.map { budget.display(try Self.string($0)) })
            }
            content = .table(columns: columns, rows: rows)
        case "kv":
            try Self.requireKeys(panel.data, ["entries"])
            let entries = budget.take(try Self.array(panel.data["entries"]))
            content = .kv(try entries.map { value in
                let entry = try Self.object(value, ["key", "value"])
                return Entry(key: budget.display(try Self.string(entry["key"])), value: budget.display(try Self.string(entry["value"])))
            })
        case "markdown":
            try Self.requireKeys(panel.data, ["text"])
            content = .markdown(budget.display(try Self.string(panel.data["text"])))
        case "buttons":
            try Self.requireKeys(panel.data, ["buttons"])
            let buttons = budget.take(try Self.array(panel.data["buttons"]))
            content = .buttons(try buttons.map { value in
                let button = try Self.object(value, ["id", "title", "action"])
                return ActionButton(id: try Self.string(button["id"]), title: budget.display(try Self.string(button["title"])),
                                    action: try Self.string(button["action"]))
            })
        default:
            throw ParseError.invalidPanel
        }
        isTruncated = budget.truncated
    }

    private static func requireKeys(_ object: [String: AnpaiAPI.JSONValue], _ keys: Set<String>) throws {
        guard Set(object.keys) == keys else { throw ParseError.invalidData }
    }

    private static func object(_ value: AnpaiAPI.JSONValue, _ keys: Set<String>) throws -> [String: AnpaiAPI.JSONValue] {
        guard case .object(let object) = value else { throw ParseError.invalidData }
        try requireKeys(object, keys)
        return object
    }

    private static func array(_ value: AnpaiAPI.JSONValue?) throws -> [AnpaiAPI.JSONValue] {
        guard case .array(let items) = value else { throw ParseError.invalidData }
        return items
    }

    private static func string(_ value: AnpaiAPI.JSONValue?) throws -> String {
        guard case .string(let text) = value, !text.isEmpty else { throw ParseError.invalidData }
        return text
    }

}
