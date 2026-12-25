import Foundation

/// Category of a `/` command shown in the composer's autocomplete menu.
public enum SlashCommandCategory: String, Equatable, Hashable, Sendable {
    case builtin
    case skill
    case command

    public var badgeTitle: String {
        switch self {
        case .builtin: "内置"
        case .skill: "Skill"
        case .command: "命令"
        }
    }

    var sortPriority: Int {
        switch self {
        case .builtin: 0
        case .skill: 1
        case .command: 2
        }
    }
}

/// Built-in commands executed locally inside Anpai without sending text to the model.
public enum BuiltinSlashCommand: String, CaseIterable, Equatable, Hashable, Sendable {
    case new
    case model
    case stop
    case archive
    case clear

    public var name: String { rawValue }

    public var title: String {
        switch self {
        case .new: "新会话"
        case .model: "模型设置"
        case .stop: "停止回复"
        case .archive: "归档主管"
        case .clear: "清空输入"
        }
    }

    public var summary: String {
        switch self {
        case .new: "开启新会话"
        case .model: "打开当前员工/主管设置（切换 CLI、模型、思考程度与 MCP）"
        case .stop: "停止当前回复"
        case .archive: "归档当前主管"
        case .clear: "清空输入框草稿"
        }
    }

    public var item: SlashCommandItem {
        SlashCommandItem(
            id: "builtin:\(rawValue)",
            name: rawValue,
            title: title,
            summary: summary,
            category: .builtin,
            sourcePath: nil
        )
    }
}

/// Metadata entry for a slash command. Only stores name, title, concise summary and path;
/// never retains or caches raw file contents.
public struct SlashCommandItem: Identifiable, Equatable, Sendable {
    public let id: String
    public let name: String
    public let title: String
    public let summary: String
    public let category: SlashCommandCategory
    public let sourcePath: String?

    public init(
        id: String,
        name: String,
        title: String,
        summary: String,
        category: SlashCommandCategory,
        sourcePath: String? = nil
    ) {
        self.id = id
        self.name = name
        self.title = title
        self.summary = summary
        self.category = category
        self.sourcePath = sourcePath
    }
}

/// Parses composer drafts for active slash-command completion queries and exact built-in commands.
public enum SlashCommandQuery {
    /// Returns the query string (without leading `/`) ONLY while the user is typing the command
    /// name at the very beginning of the draft with no whitespace or newlines.
    public static func parse(draft: String) -> String? {
        guard draft.hasPrefix("/") else { return nil }
        guard !draft.contains(where: { $0.isWhitespace || $0.isNewline }) else { return nil }
        return String(draft.dropFirst())
    }

    /// Recognizes a complete built-in slash command (e.g. `/new`, `/stop`, `/clear`) submitted
    /// directly via Enter even when the autocomplete popover has already been dismissed.
    public static func parseBuiltin(draft: String) -> BuiltinSlashCommand? {
        let trimmed = draft.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.hasPrefix("/"),
              !trimmed.contains(where: { $0.isWhitespace || $0.isNewline }) else { return nil }
        let name = String(trimmed.dropFirst()).lowercased()
        return BuiltinSlashCommand(rawValue: name)
    }
}

/// Read-only local discovery and filtering for built-in commands, installed skills, and custom
/// slash commands.
public enum SlashCommandCatalog {
    /// Hard per-file read limit (64 KiB) to avoid reading unexpectedly large files.
    public static let maxFileBytes = 64 * 1024
    /// Maximum total catalog entries returned after deduplication.
    public static let maxItems = 200
    /// Maximum character length for single-line summaries.
    public static let maxSummaryLength = 80

    public static var defaultSkillsDirectory: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".agents", isDirectory: true)
            .appendingPathComponent("skills", isDirectory: true)
    }

    public static var defaultCommandsDirectory: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".claude", isDirectory: true)
            .appendingPathComponent("commands", isDirectory: true)
    }

    public static let builtinItems: [SlashCommandItem] = BuiltinSlashCommand.allCases.map(\.item)

    /// Loads built-in commands plus shallow read-only metadata from local skills and commands
    /// directories. Priority for deduplication: `.builtin` > `.skill` > `.command`.
    public static func load(
        skillsDirectory: URL = defaultSkillsDirectory,
        commandsDirectory: URL = defaultCommandsDirectory,
        maxFileBytes: Int = maxFileBytes,
        maxItems: Int = maxItems
    ) -> [SlashCommandItem] {
        guard maxItems > 0 else { return [] }
        let effectiveMaxBytes = max(1, maxFileBytes)

        var result: [SlashCommandItem] = []
        var seen = Set<String>()

        func appendIfNew(_ item: SlashCommandItem) -> Bool {
            guard result.count < maxItems else { return false }
            let key = item.name.lowercased()
            guard !key.isEmpty, seen.insert(key).inserted else { return true }
            result.append(item)
            return result.count < maxItems
        }

        for item in builtinItems {
            if !appendIfNew(item) { return result }
        }

        let skills = scanSkills(in: skillsDirectory, maxFileBytes: effectiveMaxBytes)
        for item in skills {
            if !appendIfNew(item) { return result }
        }

        let commands = scanCommands(in: commandsDirectory, maxFileBytes: effectiveMaxBytes)
        for item in commands {
            if !appendIfNew(item) { return result }
        }

        return result
    }

    /// Filters and ranks items:
    /// 1) name prefix match first (exact match ties first),
    /// 2) name contains second,
    /// 3) title/summary contains last.
    public static func filter(items: [SlashCommandItem], query: String) -> [SlashCommandItem] {
        let needle = query.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        guard !needle.isEmpty else { return items }

        struct Scored {
            let item: SlashCommandItem
            let rank: Int
            let exact: Bool
        }

        var matches: [Scored] = []
        matches.reserveCapacity(items.count)

        for item in items {
            let lowerName = item.name.lowercased()
            if lowerName.hasPrefix(needle) {
                matches.append(Scored(item: item, rank: 0, exact: lowerName == needle))
            } else if lowerName.contains(needle) {
                matches.append(Scored(item: item, rank: 1, exact: false))
            } else if item.summary.lowercased().contains(needle) || item.title.lowercased().contains(needle) {
                matches.append(Scored(item: item, rank: 2, exact: false))
            }
        }

        matches.sort { lhs, rhs in
            if lhs.rank != rhs.rank { return lhs.rank < rhs.rank }
            if lhs.exact != rhs.exact { return lhs.exact }
            if lhs.item.category.sortPriority != rhs.item.category.sortPriority {
                return lhs.item.category.sortPriority < rhs.item.category.sortPriority
            }
            return lhs.item.name.localizedCaseInsensitiveCompare(rhs.item.name) == .orderedAscending
        }

        return matches.map(\.item)
    }

    // MARK: - Shallow Read-Only Scanners

    private static func scanSkills(in directory: URL, maxFileBytes: Int) -> [SlashCommandItem] {
        let fm = FileManager.default
        let resolvedRoot = directory.resolvingSymlinksInPath()
        var isDir: ObjCBool = false
        guard fm.fileExists(atPath: resolvedRoot.path, isDirectory: &isDir), isDir.boolValue else {
            return []
        }

        guard let entries = try? fm.contentsOfDirectory(
            at: resolvedRoot,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ) else {
            return []
        }

        let logicalRoot = directory.standardizedFileURL
        let sortedEntries = entries.sorted {
            $0.lastPathComponent.localizedCaseInsensitiveCompare($1.lastPathComponent) == .orderedAscending
        }

        var items: [SlashCommandItem] = []
        for entry in sortedEntries {
            let childName = entry.lastPathComponent
            let resolvedEntry = entry.resolvingSymlinksInPath()
            var entryIsDir: ObjCBool = false
            guard fm.fileExists(atPath: resolvedEntry.path, isDirectory: &entryIsDir), entryIsDir.boolValue else {
                continue
            }

            let skillFile = resolvedEntry.appendingPathComponent("SKILL.md", isDirectory: false)
            guard let text = readUTF8Limited(at: skillFile, maxBytes: maxFileBytes) else {
                continue
            }

            let parsed = parseMarkdownMetadata(text)
            let rawName = parsed.name.flatMap(sanitizeCommandName) ?? sanitizeCommandName(childName)
            guard let commandName = rawName else { continue }

            let summarySource = parsed.description ?? parsed.firstBodyLine ?? ""
            let summary = truncateSummary(summarySource)
            let logicalPath = logicalRoot
                .appendingPathComponent(childName, isDirectory: true)
                .appendingPathComponent("SKILL.md", isDirectory: false)
                .path

            items.append(SlashCommandItem(
                id: "skill:\(commandName.lowercased())",
                name: commandName,
                title: commandName,
                summary: summary,
                category: .skill,
                sourcePath: logicalPath
            ))
        }

        return items.sorted {
            $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending
        }
    }

    private static func scanCommands(in directory: URL, maxFileBytes: Int) -> [SlashCommandItem] {
        let fm = FileManager.default
        let resolvedRoot = directory.resolvingSymlinksInPath()
        var isDir: ObjCBool = false
        guard fm.fileExists(atPath: resolvedRoot.path, isDirectory: &isDir), isDir.boolValue else {
            return []
        }

        guard let entries = try? fm.contentsOfDirectory(
            at: resolvedRoot,
            includingPropertiesForKeys: nil,
            options: [.skipsHiddenFiles]
        ) else {
            return []
        }

        let logicalRoot = directory.standardizedFileURL
        let sortedEntries = entries
            .filter { $0.pathExtension.lowercased() == "md" }
            .sorted {
                $0.lastPathComponent.localizedCaseInsensitiveCompare($1.lastPathComponent) == .orderedAscending
            }

        var items: [SlashCommandItem] = []
        for entry in sortedEntries {
            let fileName = entry.lastPathComponent
            let stem = entry.deletingPathExtension().lastPathComponent
            guard let commandName = sanitizeCommandName(stem) else { continue }
            guard let text = readUTF8Limited(at: entry, maxBytes: maxFileBytes) else { continue }

            let parsed = parseMarkdownMetadata(text)
            let summarySource = parsed.description ?? parsed.firstBodyLine ?? ""
            let summary = truncateSummary(summarySource)
            let logicalPath = logicalRoot.appendingPathComponent(fileName, isDirectory: false).path

            items.append(SlashCommandItem(
                id: "command:\(commandName.lowercased())",
                name: commandName,
                title: commandName,
                summary: summary,
                category: .command,
                sourcePath: logicalPath
            ))
        }

        return items.sorted {
            $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending
        }
    }

    /// Reads a regular file up to `maxBytes`; returns `nil` for directories, special files,
    /// unreadable files, invalid UTF-8, or files exceeding `maxBytes`.
    private static func readUTF8Limited(at url: URL, maxBytes: Int) -> String? {
        let resolved = url.resolvingSymlinksInPath()
        guard let values = try? resolved.resourceValues(forKeys: [.isRegularFileKey, .fileSizeKey]),
              values.isRegularFile == true else {
            return nil
        }
        if let fileSize = values.fileSize, fileSize > maxBytes {
            return nil
        }
        guard let handle = try? FileHandle(forReadingFrom: resolved) else { return nil }
        defer { try? handle.close() }
        guard let data = try? handle.read(upToCount: maxBytes + 1),
              data.count <= maxBytes else {
            return nil
        }
        return String(data: data, encoding: .utf8)
    }

    // MARK: - Lightweight YAML Frontmatter & Summary Extraction

    private struct MarkdownMetadata {
        let name: String?
        let description: String?
        let firstBodyLine: String?
    }

    private static func parseMarkdownMetadata(_ raw: String) -> MarkdownMetadata {
        var text = raw
        if text.hasPrefix("\u{FEFF}") {
            text.removeFirst()
        }
        let normalized = text
            .replacingOccurrences(of: "\r\n", with: "\n")
            .replacingOccurrences(of: "\r", with: "\n")
        let lines = normalized.split(separator: "\n", omittingEmptySubsequences: false).map(String.init)

        var frontmatterLines: [String] = []
        var bodyStartIndex = 0

        if let first = lines.first, first.trimmingCharacters(in: .whitespaces) == "---" {
            for index in 1..<lines.count {
                let trimmed = lines[index].trimmingCharacters(in: .whitespaces)
                if trimmed == "---" || trimmed == "..." {
                    frontmatterLines = Array(lines[1..<index])
                    bodyStartIndex = index + 1
                    break
                }
            }
        }

        let fields = parseFrontmatterFields(frontmatterLines)
        let firstBody = firstMeaningfulBodyLine(Array(lines[bodyStartIndex...]))

        return MarkdownMetadata(
            name: fields["name"],
            description: fields["description"],
            firstBodyLine: firstBody
        )
    }

    private static func parseFrontmatterFields(_ lines: [String]) -> [String: String] {
        var fields: [String: String] = [:]
        var index = 0

        while index < lines.count {
            let line = lines[index]
            let trimmed = line.trimmingCharacters(in: .whitespaces)
            if trimmed.isEmpty || trimmed.hasPrefix("#") {
                index += 1
                continue
            }

            // Only top-level keys (not indented).
            guard !line.hasPrefix(" "), !line.hasPrefix("\t"),
                  let colon = line.firstIndex(of: ":") else {
                index += 1
                continue
            }

            let key = String(line[..<colon]).trimmingCharacters(in: .whitespaces).lowercased()
            let rawValue = String(line[line.index(after: colon)...]).trimmingCharacters(in: .whitespaces)
            index += 1

            let isBlockScalar = rawValue.isEmpty
                || rawValue == ">" || rawValue == ">-" || rawValue == ">+"
                || rawValue == "|" || rawValue == "|-" || rawValue == "|+"

            var parts: [String] = []
            if !isBlockScalar {
                parts.append(unquoteYAML(rawValue))
            }

            // Collect indented continuation lines (both for block scalars and wrapped plain scalars).
            while index < lines.count {
                let next = lines[index]
                let nextTrimmed = next.trimmingCharacters(in: .whitespaces)
                if next.hasPrefix(" ") || next.hasPrefix("\t") {
                    if !nextTrimmed.isEmpty {
                        parts.append(nextTrimmed)
                    }
                    index += 1
                } else if isBlockScalar && nextTrimmed.isEmpty {
                    // Blank line inside a block scalar: only keep consuming if followed by indentation.
                    var lookahead = index + 1
                    while lookahead < lines.count && lines[lookahead].trimmingCharacters(in: .whitespaces).isEmpty {
                        lookahead += 1
                    }
                    if lookahead < lines.count && (lines[lookahead].hasPrefix(" ") || lines[lookahead].hasPrefix("\t")) {
                        index += 1
                    } else {
                        break
                    }
                } else {
                    break
                }
            }

            let joined = parts.joined(separator: " ").trimmingCharacters(in: .whitespacesAndNewlines)
            if !key.isEmpty && !joined.isEmpty {
                fields[key] = joined
            }
        }

        return fields
    }

    private static func unquoteYAML(_ value: String) -> String {
        guard value.count >= 2 else { return value }
        if value.hasPrefix("\""), value.hasSuffix("\"") {
            let inner = String(value.dropFirst().dropLast())
            return inner
                .replacingOccurrences(of: "\\\"", with: "\"")
                .replacingOccurrences(of: "\\\\", with: "\\")
        }
        if value.hasPrefix("'"), value.hasSuffix("'") {
            return String(value.dropFirst().dropLast())
                .replacingOccurrences(of: "''", with: "'")
        }
        return value
    }

    private static func firstMeaningfulBodyLine(_ lines: [String]) -> String? {
        for raw in lines {
            var line = cleanSingleLine(raw)
            // Strip leading markdown heading / blockquote / list punctuation.
            line = line.replacingOccurrences(
                of: "^(?:(?:#{1,6}(?=\\s|$)|>|[-*+](?=\\s|$))\\s*)+",
                with: "",
                options: .regularExpression
            ).trimmingCharacters(in: .whitespaces)
            if !line.isEmpty {
                return line
            }
        }
        return nil
    }

    private static func sanitizeCommandName(_ raw: String) -> String? {
        var name = cleanSingleLine(raw)
        while name.hasPrefix("/") {
            name.removeFirst()
        }
        name = name.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !name.isEmpty,
              !name.contains(where: { $0.isWhitespace || $0.isNewline }) else {
            return nil
        }
        return name
    }

    private static func cleanSingleLine(_ raw: String) -> String {
        let cleaned = DisplayText.clean(raw)
        return cleaned
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespacesAndNewlines)
    }

    static func truncateSummary(_ raw: String, limit: Int = maxSummaryLength) -> String {
        let singleLine = cleanSingleLine(raw)
        guard singleLine.count > limit else { return singleLine }
        let keep = max(1, limit - 1)
        return String(singleLine.prefix(keep)) + "…"
    }
}

/// Adapts outgoing `/` skill or command invocations for owner human sessions so any underlying
/// CLI (OpenCode, Codex, Grok, Antigravity, Claude Code) receives clear local path guidance.
public enum SlashCommandExpander {
    /// Expands a matched `.skill` or `.command` invocation ONLY for `owner` human sessions
    /// (`!isExternal && trust == "owner"`). External or non-owner sessions ALWAYS return `text`
    /// unchanged without leaking any local path.
    public static func resolveOutgoing(
        text: String,
        items: [SlashCommandItem],
        trust: String,
        isExternal: Bool
    ) -> String {
        guard !isExternal,
              trust.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "owner" else {
            return text
        }

        let trimmed = text.trimmingCharacters(in: .whitespacesAndNewlines)
        guard trimmed.hasPrefix("/") else { return text }

        let afterSlash = trimmed.dropFirst()
        let splitIndex = afterSlash.firstIndex(where: { $0.isWhitespace || $0.isNewline }) ?? afterSlash.endIndex
        let token = String(afterSlash[..<splitIndex])
        guard !token.isEmpty else { return text }

        let args = String(afterSlash[splitIndex...]).trimmingCharacters(in: .whitespacesAndNewlines)

        guard let matched = items.first(where: {
            ($0.category == .skill || $0.category == .command)
                && $0.name.caseInsensitiveCompare(token) == .orderedSame
        }),
        let path = matched.sourcePath,
        !path.isEmpty else {
            return text
        }

        switch matched.category {
        case .skill:
            let request = args.isEmpty ? trimmed : args
            return "请先读取并遵循本机 Skill「\(matched.name)」（路径：\(path)），然后处理以下请求：\n\(request)"
        case .command:
            return "\(trimmed)\n（本机命令定义路径：\(path)）"
        case .builtin:
            return text
        }
    }
}
