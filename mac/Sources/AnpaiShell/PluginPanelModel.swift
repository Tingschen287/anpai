import Foundation

/// Panel IDs are scoped to a plugin, so two plugins may use the same ID.
struct PanelKey: Hashable, Sendable {
    let pluginID: String
    let panelID: String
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
        title = EventText.clean(panel.title)
        switch panel.kind {
        case "list":
            try Self.requireKeys(panel.data, ["items"])
            content = .list(try Self.array(panel.data["items"]).map { value in
                let item = try Self.object(value, ["id", "label"])
                return ListItem(id: try Self.string(item["id"]), label: try Self.display(item["label"]))
            })
        case "tree":
            try Self.requireKeys(panel.data, ["nodes"])
            content = .tree(try Self.array(panel.data["nodes"]).map { value in
                let node = try Self.object(value, ["id", "label", "parent_id"])
                let parent: String?
                switch node["parent_id"] {
                case .null: parent = nil
                case .string(let value): parent = value
                default: throw ParseError.invalidData
                }
                return TreeNode(id: try Self.string(node["id"]), label: try Self.display(node["label"]), parentID: parent)
            })
        case "table":
            try Self.requireKeys(panel.data, ["columns", "rows"])
            let columns = try Self.array(panel.data["columns"]).map(Self.display)
            let rows = try Self.array(panel.data["rows"]).map { row in
                try Self.array(row).map(Self.display)
            }
            content = .table(columns: columns, rows: rows)
        case "kv":
            try Self.requireKeys(panel.data, ["entries"])
            content = .kv(try Self.array(panel.data["entries"]).map { value in
                let entry = try Self.object(value, ["key", "value"])
                return Entry(key: try Self.display(entry["key"]), value: try Self.display(entry["value"]))
            })
        case "markdown":
            try Self.requireKeys(panel.data, ["text"])
            content = .markdown(try Self.display(panel.data["text"]))
        case "buttons":
            try Self.requireKeys(panel.data, ["buttons"])
            content = .buttons(try Self.array(panel.data["buttons"]).map { value in
                let button = try Self.object(value, ["id", "title", "action"])
                return ActionButton(id: try Self.string(button["id"]), title: try Self.display(button["title"]),
                                    action: try Self.string(button["action"]))
            })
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

    private static func display(_ value: AnpaiAPI.JSONValue?) throws -> String {
        EventText.clean(try string(value))
    }
}
