import Foundation

/// Closed, non-recursive subset for a confirmed reply. A failed parse always leaves
/// History.text intact. There are no HTML, attachment, command or remote resource nodes.
struct ChatRichText: Equatable {
    static let maxBytes = 64 * 1024
    static let maxNodes = 1024
    static let maxDepth = 4
    static let maxRows = 40 // data rows, in addition to the header
    static let maxColumns = 8

    enum Span: Equatable {
        case text(String), bold(String), code(String), link(label: String, url: URL, host: String)
    }
    enum Block: Equatable {
        case paragraph([Span]), heading(Int, [Span]), item(String, [Span]), quote(Int, [Span])
        case code(String), table([[[Span]]])
    }
    let blocks: [Block]

    static func parse(_ source: String) -> Self? {
        guard !source.isEmpty, source.utf8.count <= maxBytes,
              !source.contains("\r"),
              !source.contains(where: { character in
                  character.unicodeScalars.contains(where: unsafeScalar) && !joinedEmoji(character)
              }) else { return nil }
        var parser = Parser()
        return try? Self(blocks: parser.blocks(source))
    }

    static func unsafeScalar(_ scalar: Unicode.Scalar) -> Bool {
        switch scalar.properties.generalCategory {
        case .control: return scalar != "\n" && scalar != "\t" && scalar != "\r"
        case .format, .lineSeparator, .paragraphSeparator: return true
        default: return false
        }
    }

    /// Joiners and emoji tags are inert only within an emoji grapheme. They are
    /// still forbidden by destination(_:), as are all other Unicode format characters.
    private static func joinedEmoji(_ character: Character) -> Bool {
        let scalars = character.unicodeScalars
        guard scalars.first?.properties.isEmoji == true else { return false }
        let formats = scalars.filter(unsafeScalar)
        return !formats.isEmpty && formats.allSatisfy {
            $0.value == 0x200D || (0xE0020...0xE007F).contains($0.value)
        }
    }

    // Require a literal authority. URL's repair of bad escapes, IDNs and abbreviated
    // numeric addresses must not turn a misleading label into another destination.
    static func destination(_ raw: String) -> URL? {
        guard raw.utf8.count <= 2048, raw.prefix(8).lowercased() == "https" + "://",
              !raw.contains("\\"), !raw.contains(where: \.isWhitespace),
              let decoded = raw.removingPercentEncoding,
              !decoded.unicodeScalars.contains(where: { unsafeScalar($0) || $0.properties.generalCategory == .control }),
              let url = URL(string: raw, encodingInvalidCharacters: false),
              let host = url.host?.lowercased(), !host.isEmpty, host.utf8.count <= 253,
              url.user == nil else { return nil }
        let authority = raw.dropFirst(8).prefix { !"/?#".contains($0) }.lowercased()
        let parts = authority.split(separator: ":", omittingEmptySubsequences: false)
        guard parts.first == Substring(host), parts.count <= 2 else { return nil }
        if parts.count == 2 {
            guard let port = url.port, (1...65535).contains(port), String(port) == parts[1] else { return nil }
        }
        let labels = host.split(separator: ".", omittingEmptySubsequences: false)
        guard labels.allSatisfy({ label in
            (1...63).contains(label.utf8.count) && label.first != "-" && label.last != "-"
                && label.allSatisfy { $0.isASCII && ($0.isLetter || $0.isNumber || $0 == "-") }
        }) else { return nil }
        if let last = labels.last, last.allSatisfy(\.isNumber) || last.hasPrefix("0x") {
            guard labels.count == 4, labels.allSatisfy({ UInt8($0).map(String.init) == String($0) }) else { return nil }
        }
        return url
    }

    private enum Failure: Error { case unsupported }
    private struct Parser {
        var remaining = maxNodes
        mutating func countNode() throws {
            guard remaining > 0 else { throw Failure.unsupported }
            remaining -= 1
        }

        mutating func blocks(_ source: String) throws -> [Block] {
            let lines = source.split(maxSplits: maxNodes, omittingEmptySubsequences: false, whereSeparator: \.isNewline)
            guard lines.count <= maxNodes else { throw Failure.unsupported }
            var result: [Block] = []
            var i = 0
            while i < lines.count {
                try countNode()
                let line = lines[i]
                let trimmed = line.drop(while: { $0 == " " })
                if trimmed.hasPrefix("```") || trimmed.hasPrefix("~~~") {
                    let fence = trimmed.prefix(3)
                    guard trimmed.dropFirst(3).allSatisfy({ $0.isLetter || $0.isNumber || " +-.#_".contains($0) }),
                          let end = lines[(i + 1)...].firstIndex(where: { $0.trimmingCharacters(in: .whitespaces) == fence })
                    else { throw Failure.unsupported }
                    // Slice the original, including the final line break before the closing fence.
                    result.append(.code(String(source[lines[i + 1].startIndex..<lines[end].startIndex])))
                    i = end + 1
                } else if trimmed.hasPrefix("|") || (line.contains("|") && i + 1 < lines.count && lines[i + 1].contains("|")) {
                    let start = i
                    while i < lines.count && lines[i].contains("|") { i += 1 }
                    let group = lines[start..<i]
                    if let table = try table(group) {
                        result.append(table)
                    } else {
                        try countNode()
                        let raw = source[line.startIndex..<lines[i - 1].endIndex]
                        result.append(.paragraph([.text(String(raw))]))
                    }
                } else {
                    result.append(try block(line))
                    i += 1
                }
            }
            return result
        }

        mutating func block(_ line: Substring) throws -> Block {
            let hashes = line.prefix(while: { $0 == "#" })
            if (1...6).contains(hashes.count), line.dropFirst(hashes.count).first == " " {
                return .heading(hashes.count, try inline(line.dropFirst(hashes.count + 1)))
            }
            var body = line
            var depth = 0
            while body.first == ">" {
                depth += 1
                guard depth <= maxDepth else { throw Failure.unsupported }
                body = body.dropFirst()
                if body.first == " " { body = body.dropFirst() }
            }
            if depth > 0 { return .quote(depth, try inline(body)) }
            if ["- ", "* ", "+ "].contains(String(line.prefix(2))) {
                return .item("•", try inline(line.dropFirst(2)))
            }
            let digits = line.prefix(while: { $0.isASCII && $0.isNumber })
            if (1...9).contains(digits.count), line.dropFirst(digits.count).hasPrefix(". ") {
                return .item(String(digits) + ".", try inline(line.dropFirst(digits.count + 2)))
            }
            return .paragraph(try inline(line))
        }

        mutating func table(_ lines: ArraySlice<Substring>) throws -> Block? {
            guard (2...(maxRows + 2)).contains(lines.count) else { return nil }
            var rows: [[String]] = []
            for line in lines {
                var value = Substring(line.trimmingCharacters(in: .whitespaces))
                if value.first == "|" { value = value.dropFirst() }
                if value.last == "|" { value = value.dropLast() }
                let cells = value.split(separator: "|", maxSplits: maxColumns, omittingEmptySubsequences: false)
                guard !cells.isEmpty, cells.count <= maxColumns,
                      rows.isEmpty || cells.count == rows[0].count else { return nil }
                rows.append(cells.map { $0.trimmingCharacters(in: .whitespaces) })
            }
            guard rows[0].allSatisfy({ !$0.isEmpty && !isDivider($0) }),
                  rows[1].allSatisfy(isDivider) else { return nil }
            rows.remove(at: 1)
            return .table(try rows.map { row in try row.map { try inline($0[...]) } })
        }

        func isDivider(_ cell: String) -> Bool {
            var dashes = cell[...]
            if dashes.first == ":" { dashes = dashes.dropFirst() }
            if dashes.last == ":" { dashes = dashes.dropLast() }
            return dashes.count >= 3 && dashes.allSatisfy { $0 == "-" }
        }

        // Never open a truncated destination when a URL contains parentheses.
        func linkEnd(_ suffix: Substring) throws -> String.Index {
            var depth = 0
            for index in suffix.indices {
                switch suffix[index] {
                case "(":
                    depth += 1
                    guard depth <= maxDepth else { throw Failure.unsupported }
                case ")":
                    depth -= 1
                    if depth == 0 { return index }
                default: break
                }
            }
            throw Failure.unsupported
        }

        private mutating func appendStyled(_ value: String, style: (String) -> Span, to spans: inout [Span]) throws {
            var start = value.startIndex
            for index in value.indices where joinedEmoji(value[index]) {
                if start < index {
                    try countNode()
                    spans.append(style(String(value[start..<index])))
                }
                try countNode()
                spans.append(.text(String(value[index])))
                start = value.index(after: index)
            }
            if start < value.endIndex {
                try countNode()
                spans.append(style(String(value[start...])))
            }
        }

        mutating func inline(_ line: Substring) throws -> [Span] {
            var spans: [Span] = []
            var rest = line
            var start = line.startIndex
            while let first = rest.first {
                let span: Span
                let next: Substring
                if first == "`" || rest.hasPrefix("**") {
                    let marker = first == "`" ? "`" : "**"
                    let body = rest.dropFirst(marker.count)
                    guard let end = body.range(of: marker), end.lowerBound != body.startIndex else { throw Failure.unsupported }
                    let value = String(body[..<end.lowerBound])
                    if first == "*" && (value.hasPrefix("*") || value.contains("`") || value.contains("<") || value.contains("](")) {
                        throw Failure.unsupported
                    }
                    span = first == "`" ? .code(value) : .bold(value)
                    next = body[end.upperBound...]
                } else if first == "<" || rest.hasPrefix("![") {
                    throw Failure.unsupported
                } else if first == "[" {
                    // Skip an ordinary bracketed literal as a unit. Never rescan an
                    // unmatched prefix for another closing bracket.
                    guard let end = rest.firstIndex(of: "]") else { throw Failure.unsupported }
                    let label = rest[rest.index(after: rest.startIndex)..<end]
                    guard !label.contains("["), !label.contains("<") else { throw Failure.unsupported }
                    let suffix = rest[rest.index(after: end)...]
                    guard suffix.first == "(" else { rest = suffix; continue }
                    guard !label.isEmpty, label.utf8.count <= 512 else { throw Failure.unsupported }
                    let close = try linkEnd(suffix)
                    let raw = suffix[suffix.index(after: suffix.startIndex)..<close]
                    next = suffix[suffix.index(after: close)...]
                    if raw.contains(where: joinedEmoji) {
                        span = .text(String(rest[..<next.startIndex]))
                    } else {
                        guard let url = destination(String(raw)), let host = url.host else { throw Failure.unsupported }
                        span = label.contains(where: joinedEmoji)
                            ? .text(String(rest[..<next.startIndex]))
                            : .link(label: String(label), url: url, host: host.lowercased())
                    }
                } else if (first == "h" || first == "H"), rest.prefix(8).lowercased() == "https" + "://",
                          rest.startIndex == line.startIndex || line[line.index(before: rest.startIndex)].isWhitespace {
                    var raw = rest.prefix { !$0.isWhitespace && !"，。！？、；）】<>".contains($0) }
                    while let last = raw.last, ".,;!?".contains(last) { raw = raw.dropLast() }
                    next = rest[raw.endIndex...]
                    if raw.contains(where: joinedEmoji) {
                        span = .text(String(raw))
                    } else {
                        guard let url = destination(String(raw)), let host = url.host else { throw Failure.unsupported }
                        span = .link(label: String(raw), url: url, host: host.lowercased())
                    }
                } else {
                    rest = rest.dropFirst()
                    continue
                }
                if start < rest.startIndex {
                    try countNode()
                    spans.append(.text(String(line[start..<rest.startIndex])))
                }
                switch span {
                case .bold(let value):
                    try appendStyled(value, style: Span.bold, to: &spans)
                case .code(let value):
                    try appendStyled(value, style: Span.code, to: &spans)
                default:
                    try countNode()
                    spans.append(span)
                }
                rest = next
                start = next.startIndex
            }
            if start < line.endIndex || spans.isEmpty {
                try countNode()
                spans.append(.text(String(line[start...])))
            }
            return spans
        }
    }
}
