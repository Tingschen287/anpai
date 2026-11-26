import Foundation

/// Panel IDs are scoped to a plugin, so two plugins may use the same ID.
struct PanelKey: Hashable, Sendable {
    let pluginID: String
    let panelID: String
}

/// Reject large inputs before validating every value or cleaning any display text.
private struct PanelInputBudget {
    static let byteLimit = 262_144
    static let valueLimit = 8_192
    private var remainingBytes = byteLimit
    private var remainingValues = valueLimit

    mutating func check(_ text: String) throws {
        let count = text.utf8.prefix(remainingBytes + 1).count
        guard count <= remainingBytes else { throw PluginPanel.ParseError.invalidData }
        remainingBytes -= count
    }

    /// Use the same admission rule for normal titles and error-card titles.
    mutating func checkTitle(_ text: String) throws {
        try check(text)
        guard !text.isEmpty else { throw PluginPanel.ParseError.invalidPanel }
        try PanelDisplayBudget.requireClosedOSC(text)
    }

    mutating func check(_ data: [String: AnpaiAPI.JSONValue]) throws {
        var pending: [AnpaiAPI.JSONValue] = [.object(data)]
        while let value = pending.popLast() {
            guard remainingValues > 0 else { throw PluginPanel.ParseError.invalidData }
            remainingValues -= 1
            switch value {
            case .string(let text):
                try check(text)
            case .array(let values):
                guard values.count <= remainingValues - pending.count else { throw PluginPanel.ParseError.invalidData }
                pending.append(contentsOf: values)
            case .object(let values):
                guard values.count <= remainingValues - pending.count else { throw PluginPanel.ParseError.invalidData }
                for (key, child) in values {
                    try check(key)
                    pending.append(child)
                }
            default:
                break
            }
        }
    }
}

/// The single display path for external text: drop control and format
/// characters, escape forged redaction markers, redact credential shapes,
/// then truncate. Routing identifiers never pass through this.
enum PanelDisplayText {
    /// Clean first, then cut to at most `limit` scalars.
    static func take(_ input: String, limit: Int) -> (text: String, truncated: Bool) {
        // Action results and service errors do not pass through panel parsing.
        // Reject them before the regex-based cleaner when their input is too
        // large or contains an incomplete OSC sequence. Cutting untrusted input
        // first could expose a partial credential that no longer matches.
        guard input.utf8.prefix(PanelInputBudget.byteLimit + 1).count <= PanelInputBudget.byteLimit,
              (try? PanelDisplayBudget.requireClosedOSC(input)) != nil else {
            return (String("内容无效或超出本机上限".prefix(max(0, limit))), true)
        }
        let safe = EventText.clean(input)
        let scalars = safe.unicodeScalars.prefix(limit + 1)
        return (String(String.UnicodeScalarView(scalars.prefix(limit))), scalars.count > limit)
    }

    static func display(_ input: String) -> String {
        take(input, limit: PluginPanel.maxFieldScalars).text
    }

    /// Admission rules shared with a normal panel title: the per-field byte
    /// budget first, then the closed-sequence check that keeps an unterminated
    /// OSC out of the shared cleaner. A title travels after the plugin and panel
    /// identifiers in the same per-panel input budget, so those bytes are
    /// already spent when the title is read; an empty title is never valid.
    static func acceptsTitle(_ input: String, pluginID: String, panelID: String) -> Bool {
        var budget = PanelInputBudget()
        do {
            try budget.check(pluginID)
            try budget.check(panelID)
            try budget.checkTitle(input)
            return true
        } catch {
            return false
        }
    }
}

/// Bound the final layout after complete, size-limited validation and cleaning.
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

    mutating func display(_ input: String) throws -> String {
        let limit = min(Self.fieldLimit, remainingText)
        guard limit > 0 else { truncated = true; return "" }
        try Self.requireClosedOSC(input)
        let (visible, wasTruncated) = PanelDisplayText.take(input, limit: limit)
        if wasTruncated { truncated = true }
        remainingText -= visible.unicodeScalars.count
        return visible
    }

    // File-scoped via the private type: `PanelDisplayText` shares this rule.
    static func requireClosedOSC(_ text: String) throws {
        // The shared OSC-cleaning regex can take quadratic time on an
        // unterminated sequence. Reject it before text reaches the cleaner.
        var inOSC = false
        var escape = false
        for byte in text.utf8 {
            if inOSC {
                if byte == 0x07 || (escape && byte == 0x5c) {
                    inOSC = false
                    escape = false
                } else {
                    escape = byte == 0x1b
                }
            } else if escape && byte == 0x5d {
                inOSC = true
                escape = false
            } else {
                escape = byte == 0x1b
            }
        }
        guard !inOSC else { throw PluginPanel.ParseError.invalidData }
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
    static let maxInputBytes = PanelInputBudget.byteLimit
    static let maxInputValues = PanelInputBudget.valueLimit

    init(update: AnpaiAPI.PanelUpdate) throws {
        let panel = update.panel
        var inputBudget = PanelInputBudget()
        for field in [update.plugin_id, panel.id] {
            try inputBudget.check(field)
        }
        try inputBudget.checkTitle(panel.title)
        for field in [panel.slot, panel.kind] {
            try inputBudget.check(field)
        }
        try inputBudget.check(panel.data)
        guard let match = update.plugin_id.range(of: "^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$", options: .regularExpression),
              match.lowerBound == update.plugin_id.startIndex, match.upperBound == update.plugin_id.endIndex else {
            throw ParseError.invalidPluginID
        }
        guard !panel.id.isEmpty, panel.slot == "right" else {
            throw ParseError.invalidPanel
        }
        try Self.validate(panel)
        id = PanelKey(pluginID: update.plugin_id, panelID: panel.id)
        var budget = PanelDisplayBudget()
        title = try budget.display(panel.title)
        switch panel.kind {
        case "list":
            try Self.requireKeys(panel.data, ["items"])
            let items = budget.take(try Self.array(panel.data["items"]))
            content = .list(try items.map { value in
                let item = try Self.object(value, ["id", "label"])
                return ListItem(id: try Self.string(item["id"]), label: try budget.display(try Self.string(item["label"])))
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
                return TreeNode(id: try Self.string(node["id"]), label: try budget.display(try Self.string(node["label"])), parentID: parent)
            })
        case "table":
            try Self.requireKeys(panel.data, ["columns", "rows"])
            let columnValues = budget.take(try Self.array(panel.data["columns"]))
            let columns = try columnValues.map { try budget.display(try Self.string($0)) }
            var rows: [[String]] = []
            for row in try Self.array(panel.data["rows"]) {
                guard budget.takeEntry() else { break }
                let cells = budget.take(try Self.array(row))
                rows.append(try cells.map { try budget.display(try Self.string($0)) })
            }
            content = .table(columns: columns, rows: rows)
        case "kv":
            try Self.requireKeys(panel.data, ["entries"])
            let entries = budget.take(try Self.array(panel.data["entries"]))
            content = .kv(try entries.map { value in
                let entry = try Self.object(value, ["key", "value"])
                return Entry(key: try budget.display(try Self.string(entry["key"])), value: try budget.display(try Self.string(entry["value"])))
            })
        case "markdown":
            try Self.requireKeys(panel.data, ["text"])
            content = .markdown(try budget.display(try Self.string(panel.data["text"])))
        case "buttons":
            try Self.requireKeys(panel.data, ["buttons"])
            let buttons = budget.take(try Self.array(panel.data["buttons"]))
            content = .buttons(try buttons.map { value in
                let button = try Self.object(value, ["id", "title", "action"])
                return ActionButton(id: try Self.string(button["id"]), title: try budget.display(try Self.string(button["title"])),
                                    action: try Self.string(button["action"]))
            })
        default:
            throw ParseError.invalidPanel
        }
        isTruncated = budget.truncated
    }

    /// Validate the entire panel before dropping entries outside the display budget.
    private static func validate(_ panel: AnpaiAPI.Panel) throws {
        switch panel.kind {
        case "list":
            try requireKeys(panel.data, ["items"])
            for value in try array(panel.data["items"]) {
                let item = try object(value, ["id", "label"])
                _ = try string(item["id"])
                _ = try string(item["label"])
            }
        case "tree":
            try requireKeys(panel.data, ["nodes"])
            for value in try array(panel.data["nodes"]) {
                let node = try object(value, ["id", "label", "parent_id"])
                _ = try string(node["id"])
                _ = try string(node["label"])
                switch node["parent_id"] {
                case .null, .string: break
                default: throw ParseError.invalidData
                }
            }
        case "table":
            try requireKeys(panel.data, ["columns", "rows"])
            for column in try array(panel.data["columns"]) { _ = try string(column) }
            for row in try array(panel.data["rows"]) {
                for cell in try array(row) { _ = try string(cell) }
            }
        case "kv":
            try requireKeys(panel.data, ["entries"])
            for value in try array(panel.data["entries"]) {
                let entry = try object(value, ["key", "value"])
                _ = try string(entry["key"])
                _ = try string(entry["value"])
            }
        case "markdown":
            try requireKeys(panel.data, ["text"])
            _ = try string(panel.data["text"])
        case "buttons":
            try requireKeys(panel.data, ["buttons"])
            for value in try array(panel.data["buttons"]) {
                let button = try object(value, ["id", "title", "action"])
                _ = try string(button["id"])
                _ = try string(button["title"])
                _ = try string(button["action"])
            }
        default:
            throw ParseError.invalidPanel
        }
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
