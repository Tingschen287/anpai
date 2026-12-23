import Foundation

/// Closed, non-recursive subset for a confirmed reply. There are no HTML, attachment,
/// command or remote resource nodes, and a failed block degrades to literal text rather
/// than discarding the whole reply.
struct ChatRichText: Equatable {
    static let maxBytes = 64 * 1024
    static let maxNodes = 1024
    static let maxDepth = 4
    static let maxRows = 40 // data rows, in addition to the header
    static let maxColumns = 8
    private static let httpsScheme = "https" + "://"

    enum Span: Equatable {
        case text(String), bold(String), italic(String), boldItalic(String)
        case strike(String), boldStrike(String), code(String), boldCode(String)
        case link(label: String, url: URL, host: String)
    }
    enum ColumnAlignment: Equatable { case leading, center, trailing }
    enum Block: Equatable {
        case paragraph([Span]), heading(Int, [Span]), item(String, [Span])
        case indentedItem(Int, String, [Span]), quote(Int, [Span])
        case fencedCode(language: String?, text: String)
        case table([ColumnAlignment], [[[Span]]])
        case divider
    }
    let blocks: [Block]

    static func parse(_ source: String) -> Self? {
        guard !source.isEmpty, source.utf8.count <= maxBytes,
              !source.contains("\r"),
              !source.contains(where: { character in
                  character.unicodeScalars.contains(where: unsafeScalar) && !joinedEmoji(character)
              }) else { return nil }
        var parser = Parser()
        return Self(blocks: parser.blocks(source))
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
        guard raw.utf8.count <= 2048, raw.prefix(8).lowercased() == httpsScheme,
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

    private enum Failure: Error { case unsupported, scanLimit }
    private struct Parser {
        private struct InlineStyle: OptionSet {
            let rawValue: Int
            static let bold = InlineStyle(rawValue: 1 << 0)
            static let italic = InlineStyle(rawValue: 1 << 1)
            static let strike = InlineStyle(rawValue: 1 << 2)
        }

        var remaining = maxNodes
        // Lookahead spends the same budget as forward parsing, even when a block falls back.
        private var scanBudget = maxBytes * 4

        private mutating func scan() throws {
            guard scanBudget > 0 else { throw Failure.scanLimit }
            scanBudget -= 1
        }

        mutating func countNode() throws {
            guard remaining > 0 else { throw Failure.unsupported }
            remaining -= 1
        }

        mutating func blocks(_ source: String) -> [Block] {
            let lines = source.split(maxSplits: maxNodes + 1, omittingEmptySubsequences: false, whereSeparator: \.isNewline)
            guard lines.count <= maxNodes else {
                return [.paragraph([.text(source)])]
            }
            var result: [Block] = []
            var i = 0
            while i < lines.count {
                let line = lines[i]
                let trimmed = line.drop(while: { $0 == " " })
                if let fence = fenceOpening(trimmed) {
                    let language = codeLanguage(fence.info)
                    var end = i + 1
                    var closed = false
                    while end < lines.count {
                        let candidate = lines[end].trimmingCharacters(in: .whitespaces)
                        if candidate.count >= fence.count,
                           candidate.allSatisfy({ $0 == fence.marker }) {
                            closed = true
                            break
                        }
                        end += 1
                    }
                    let content: String
                    if i + 1 >= lines.count {
                        content = ""
                    } else if closed, end > i + 1 {
                        content = String(source[lines[i + 1].startIndex..<lines[end].startIndex])
                    } else if closed {
                        content = ""
                    } else {
                        content = String(source[lines[i + 1].startIndex..<source.endIndex])
                    }
                    let budget = remaining
                    if (try? countNode()) != nil {
                        result.append(.fencedCode(language: language, text: content))
                    } else {
                        remaining = budget
                        result.append(.fencedCode(language: nil, text: content))
                    }
                    i = closed ? end + 1 : lines.count
                    continue
                }
                if trimmed.isEmpty {
                    result.append(.paragraph([.text("")]))
                    i += 1
                    continue
                }
                if let closing = htmlClosingMarker(trimmed.drop(while: \.isWhitespace)) {
                    let start = i
                    do {
                        while i < lines.count {
                            let line = lines[i]
                            i += 1
                            let closed = try line.indices.contains { index in
                                try scan()
                                return htmlClose(closing, at: index, in: line) != nil
                            }
                            if closed { break }
                        }
                    } catch {
                        // Without a confirmed closer, the rest of the document is still literal.
                        i = lines.count
                    }
                    let raw = String(source[lines[start].startIndex..<lines[i - 1].endIndex])
                    result.append(.paragraph([.text(raw)]))
                    continue
                }
                if tableCandidate(line: line, next: i + 1 < lines.count ? lines[i + 1] : nil) {
                    let start = i
                    i += 1
                    while i < lines.count, lines[i].contains("|"),
                          htmlClosingMarker(lines[i].drop(while: \.isWhitespace)) == nil { i += 1 }
                    let group = lines[start..<i]
                    let budget = remaining
                    if let table = try? table(group) {
                        result.append(table)
                    } else {
                        remaining = budget
                        result.append(.paragraph([.text(String(source[lines[start].startIndex..<lines[i - 1].endIndex]))]))
                    }
                    continue
                }
                if let marker = listMarker(line) {
                    let start = i
                    let budget = remaining
                    var combined: [Span] = []
                    var j = i + 1
                    do {
                        combined = try inline(marker.content)
                        while j < lines.count {
                            let next = lines[j]
                            let nextTrimmed = next.drop(while: { $0 == " " })
                            if nextTrimmed.isEmpty { break }
                            if listMarker(next) != nil { break }
                            if fenceOpening(nextTrimmed) != nil || isDivider(next) || headingLevel(nextTrimmed) != nil
                                || nextTrimmed.first == ">" || htmlClosingMarker(nextTrimmed.drop(while: \.isWhitespace)) != nil
                                || tableCandidate(line: next, next: j + 1 < lines.count ? lines[j + 1] : nil) {
                                break
                            }
                            let continuation = nextTrimmed.drop(while: { $0 == "\t" })
                            try countNode()
                            combined.append(.text("\n"))
                            combined.append(contentsOf: try inline(continuation))
                            j += 1
                        }
                        let block: Block = marker.level == 0
                            ? .item(marker.marker, combined)
                            : .indentedItem(marker.level, marker.marker, combined)
                        result.append(block)
                        i = j
                    } catch {
                        remaining = budget
                        let end = max(j, start + 1)
                        let raw = String(source[lines[start].startIndex..<lines[min(end, lines.count) - 1].endIndex])
                        result.append(.paragraph([.text(raw)]))
                        i = end
                    }
                    continue
                }
                if let level = headingLevel(trimmed) {
                    let content = trimmed.drop(while: { $0 == "#" }).drop(while: { $0 == " " })
                    let budget = remaining
                    do {
                        result.append(.heading(level, try inline(content)))
                    } catch {
                        remaining = budget
                        result.append(.paragraph([.text(String(line))]))
                    }
                    i += 1
                    continue
                }
                if isDivider(line) {
                    let budget = remaining
                    if (try? countNode()) != nil { result.append(.divider) }
                    else { remaining = budget; result.append(.paragraph([.text(String(line))])) }
                    i += 1
                    continue
                }
                var body = trimmed
                var depth = 0
                while body.first == ">" {
                    depth += 1
                    body = body.dropFirst()
                    if body.first == " " { body = body.dropFirst() }
                }
                if depth > 0 {
                    if depth > maxDepth {
                        result.append(.paragraph([.text(String(line))]))
                    } else {
                        let budget = remaining
                        do {
                            result.append(.quote(depth, try inline(body)))
                        } catch {
                            remaining = budget
                            result.append(.paragraph([.text(String(line))]))
                        }
                    }
                    i += 1
                    continue
                }
                let budget = remaining
                do {
                    result.append(.paragraph(try inline(line)))
                } catch {
                    remaining = budget
                    result.append(.paragraph([.text(String(line))]))
                }
                i += 1
            }
            return result
        }

        private static let rawHTMLTags: Set<String> = ["script", "style", "iframe", "svg", "object", "embed", "pre", "textarea"]
        private static let blockHTMLTags: Set<String> = [
            "address", "article", "aside", "blockquote", "caption", "center", "col", "colgroup", "dd", "details",
            "dialog", "dir", "div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "h1", "h2",
            "h3", "h4", "h5", "h6", "head", "header", "hr", "html", "legend", "li", "link", "main", "menu",
            "menuitem", "nav", "ol", "optgroup", "option", "p", "param", "search", "section", "summary", "table",
            "tbody", "td", "tfoot", "th", "thead", "title", "tr", "track", "ul"
        ]

        private func htmlClosingMarker(_ text: Substring, inline: Bool = false) -> String? {
            guard text.first == "<" else { return nil }
            if text.hasPrefix("<!--") { return "-->" }
            let tag = text.dropFirst().prefix(11).prefix { $0.isASCII && ($0.isLetter || $0.isNumber) }
            if let next = text[tag.endIndex...].first, !next.isWhitespace && next != "/" && next != ">" { return nil }
            let name = tag.lowercased()
            guard Self.rawHTMLTags.contains(name) || (!inline && Self.blockHTMLTags.contains(name)) else { return nil }
            return "</\(name)"
        }

        private func htmlClose(_ marker: String, at index: String.Index, in text: Substring) -> String.Index? {
            guard text[index] == marker.first else { return nil }
            let end = advance(index, by: marker.count, in: text)
            guard text[index..<end].lowercased() == marker else { return nil }
            if marker == "-->" { return end }
            let suffix = text[end...].drop(while: \.isWhitespace)
            guard suffix.first == ">" else { return nil }
            return text.index(after: suffix.startIndex)
        }

        struct FenceOpening { let marker: Character; let count: Int; let info: Substring }

        func fenceOpening(_ trimmed: Substring) -> FenceOpening? {
            guard let first = trimmed.first, first == "`" || first == "~" else { return nil }
            let run = trimmed.prefix(while: { $0 == first })
            guard run.count >= 3 else { return nil }
            let info = trimmed.dropFirst(run.count)
            if first == "`" && info.contains("`") { return nil }
            return .init(marker: first, count: run.count, info: info)
        }

        func codeLanguage(_ info: Substring) -> String? {
            let token = info.trimmingCharacters(in: .whitespaces).split(whereSeparator: \.isWhitespace).first.map(String.init) ?? ""
            guard !token.isEmpty else { return nil }
            let safe = String(token.prefix(24).filter { $0.isASCII && ($0.isLetter || $0.isNumber || "+#._-".contains($0)) })
            return safe.isEmpty ? nil : safe
        }

        func headingLevel(_ trimmed: Substring) -> Int? {
            let hashes = trimmed.prefix(while: { $0 == "#" })
            guard (1...6).contains(hashes.count), trimmed.dropFirst(hashes.count).first == " " else { return nil }
            return hashes.count
        }

        func isDivider(_ line: Substring) -> Bool {
            let compact = String(line.filter { $0 != " " && $0 != "\t" })
            guard compact.count >= 3, let first = compact.first, "-*_".contains(first) else { return false }
            return compact.allSatisfy { $0 == first }
        }

        struct ListMarker { let level: Int; let marker: String; let content: Substring }

        func listMarker(_ line: Substring) -> ListMarker? {
            let leading = line.prefix(while: { $0 == " " })
            let body = line.dropFirst(leading.count)
            guard body.count >= 2 else { return nil }
            guard leading.count <= maxDepth * 2 else { return nil }
            let level = min(maxDepth, leading.count / 2)
            if ["- ", "* ", "+ "].contains(String(body.prefix(2))) {
                return .init(level: level, marker: "•", content: body.dropFirst(2))
            }
            let digits = body.prefix(while: { $0.isASCII && $0.isNumber })
            if (1...9).contains(digits.count) {
                let after = body.dropFirst(digits.count)
                if after.hasPrefix(". ") || after.hasPrefix(") ") {
                    return .init(level: level, marker: String(digits) + ".", content: after.dropFirst(2))
                }
            }
            return nil
        }

        func tableCandidate(line: Substring, next: Substring?) -> Bool {
            guard let next else { return false }
            return line.contains("|") && next.contains("|") && htmlClosingMarker(next.drop(while: \.isWhitespace)) == nil
        }

        mutating func table(_ lines: ArraySlice<Substring>) throws -> Block? {
            guard (2...(maxRows + 2)).contains(lines.count) else { return nil }
            var rawRows: [[String]] = []
            for line in lines {
                var value = Substring(line.trimmingCharacters(in: .whitespaces))
                guard value.contains("|") else { return nil }
                if value.first == "|" { value = value.dropFirst() }
                if value.last == "|" { value = value.dropLast() }
                let cells = splitCells(value)
                guard !cells.isEmpty, cells.count <= maxColumns,
                      rawRows.isEmpty || cells.count == rawRows[0].count else { return nil }
                rawRows.append(cells.map { $0.trimmingCharacters(in: .whitespaces) })
            }
            guard rawRows[0].allSatisfy({ !$0.isEmpty && !isDivider($0) }),
                  rawRows[1].allSatisfy(isDivider) else { return nil }
            let alignments = rawRows[1].map(alignment)
            rawRows.remove(at: 1)
            let rows = try rawRows.map { row in try row.map { try inline($0[...]) } }
            return .table(alignments, rows)
        }

        func splitCells(_ value: Substring) -> [String] {
            var cells: [String] = []
            var current = ""
            var escaped = false
            for character in value {
                if escaped {
                    current.append("\\")
                    current.append(character)
                    escaped = false
                } else if character == "\\" {
                    escaped = true
                } else if character == "|" {
                    cells.append(current); current = ""
                } else {
                    current.append(character)
                }
            }
            if escaped { current.append("\\") }
            cells.append(current)
            return cells
        }

        func isDivider(_ cell: String) -> Bool {
            var dashes = cell[...]
            if dashes.first == ":" { dashes = dashes.dropFirst() }
            if dashes.last == ":" { dashes = dashes.dropLast() }
            return dashes.count >= 3 && dashes.allSatisfy { $0 == "-" }
        }

        func alignment(_ cell: String) -> ColumnAlignment {
            if cell.hasPrefix(":") && cell.hasSuffix(":") { return .center }
            if cell.hasSuffix(":") { return .trailing }
            return .leading
        }

        private mutating func appendText(_ value: String, style: InlineStyle, to spans: inout [Span]) throws {
            guard !value.isEmpty else { return }
            guard !style.isEmpty else {
                try countNode()
                spans.append(.text(value))
                return
            }
            var start = value.startIndex
            for index in value.indices where joinedEmoji(value[index]) {
                if start < index { try appendStyled(String(value[start..<index]), style: style, to: &spans) }
                try countNode()
                spans.append(.text(String(value[index])))
                start = value.index(after: index)
            }
            if start < value.endIndex { try appendStyled(String(value[start...]), style: style, to: &spans) }
        }

        private mutating func appendStyled(_ value: String, style: InlineStyle, to spans: inout [Span]) throws {
            let span: Span
            if style.contains(.bold) && style.contains(.italic) { span = .boldItalic(value) }
            else if style.contains(.bold) && style.contains(.strike) { span = .boldStrike(value) }
            else if style.contains(.bold) { span = .bold(value) }
            else if style.contains(.italic) { span = .italic(value) }
            else if style.contains(.strike) { span = .strike(value) }
            else { span = .text(value) }
            try countNode()
            spans.append(span)
        }

        private mutating func appendCode(_ value: String, bold: Bool, to spans: inout [Span]) throws {
            guard !value.isEmpty else {
                try countNode()
                spans.append(.code(""))
                return
            }
            var start = value.startIndex
            for index in value.indices where joinedEmoji(value[index]) {
                if start < index {
                    try countNode()
                    spans.append(bold ? .boldCode(String(value[start..<index])) : .code(String(value[start..<index])))
                }
                try countNode()
                spans.append(.text(String(value[index])))
                start = value.index(after: index)
            }
            if start < value.endIndex {
                try countNode()
                spans.append(bold ? .boldCode(String(value[start...])) : .code(String(value[start...])))
            }
        }

        mutating func inline(_ line: Substring) throws -> [Span] {
            var spans: [Span] = []
            try parseInline(line, style: [], depth: 0, into: &spans)
            if spans.isEmpty {
                try countNode()
                spans.append(.text(""))
            }
            return spans
        }

        private func advance(_ index: String.Index, by count: Int, in text: Substring) -> String.Index {
            text.index(index, offsetBy: count, limitedBy: text.endIndex) ?? text.endIndex
        }

        private func hasPrefix(_ marker: String, at index: String.Index, in text: Substring) -> Bool {
            guard let end = text.index(index, offsetBy: marker.count, limitedBy: text.endIndex) else { return false }
            return text[index..<end].elementsEqual(marker)
        }

        private mutating func scanRun(of character: Character, at index: String.Index, in text: Substring) throws -> (Int, String.Index) {
            var i = index
            var count = 0
            while i < text.endIndex, text[i] == character {
                try scan()
                count += 1
                i = text.index(after: i)
            }
            return (count, i)
        }

        private mutating func findCodeClose(in text: Substring, from start: String.Index, count: Int) throws -> String.Index? {
            var i = start
            var steps = 0
            while i < text.endIndex {
                steps += 1
                if steps > 8192 { return nil }
                try scan()
                if text[i] == "`" {
                    let (run, after) = try scanRun(of: "`", at: i, in: text)
                    if run == count { return after }
                    i = after
                } else {
                    i = text.index(after: i)
                }
            }
            return nil
        }

        private mutating func findEmphasisClose(marker: String, in text: Substring, from start: String.Index) throws -> String.Index? {
            var i = start
            var steps = 0
            while i < text.endIndex {
                steps += 1
                if steps > 8192 { return nil }
                try scan()
                let ch = text[i]
                if ch == "\\" {
                    let next = advance(i, by: 1, in: text)
                    i = next < text.endIndex ? text.index(after: next) : next
                    continue
                }
                if ch == "`" {
                    let (run, after) = try scanRun(of: "`", at: i, in: text)
                    if let close = try findCodeClose(in: text, from: after, count: run) {
                        i = close
                    } else {
                        i = after
                    }
                    continue
                }
                if marker == "~~" && ch == "~" {
                    let (run, after) = try scanRun(of: "~", at: i, in: text)
                    if run >= 2, i > start, !text[text.index(before: i)].isWhitespace { return i }
                    i = after
                    continue
                }
                if ch == "*" {
                    let (run, after) = try scanRun(of: "*", at: i, in: text)
                    switch marker {
                    case "***":
                        if run >= 3, i > start, !text[text.index(before: i)].isWhitespace { return i }
                    case "**":
                        if run >= 3 {
                            let candidate = text.index(after, offsetBy: -2)
                            if candidate > start, !text[text.index(before: candidate)].isWhitespace { return candidate }
                        } else if run == 2, i > start, !text[text.index(before: i)].isWhitespace {
                            return i
                        }
                    case "*":
                        if run >= 3 {
                            let candidate = text.index(after, offsetBy: -1)
                            if candidate > start, !text[text.index(before: candidate)].isWhitespace { return candidate }
                        } else if run == 1, i > start, !text[text.index(before: i)].isWhitespace {
                            return i
                        }
                    default: break
                    }
                    i = after
                    continue
                }
                i = text.index(after: i)
            }
            return nil
        }

        private mutating func linkEnd(in text: Substring, from open: String.Index) throws -> String.Index? {
            var depth = 1
            var i = text.index(after: open)
            var steps = 0
            while i < text.endIndex {
                steps += 1
                if steps > 4096 { return nil }
                try scan()
                let ch = text[i]
                if ch == "(" {
                    depth += 1
                    guard depth <= maxDepth else { return nil }
                } else if ch == ")" {
                    depth -= 1
                    if depth == 0 { return i }
                }
                i = text.index(after: i)
            }
            return nil
        }

        private mutating func scanFor(_ closing: Character, before stop: Character? = nil, in text: Substring,
                                      from start: String.Index, limit: Int) throws -> String.Index? {
            var i = start
            for _ in 0..<limit {
                guard i < text.endIndex else { break }
                try scan()
                let ch = text[i]
                if ch == closing { return i }
                if ch == stop { break }
                i = text.index(after: i)
            }
            return nil
        }

        private mutating func imageEnd(in text: Substring, from start: String.Index) throws -> String.Index {
            let labelStart = advance(start, by: 2, in: text)
            guard let close = try scanFor("]", in: text, from: labelStart, limit: 513) else { return text.endIndex }
            let after = text.index(after: close)
            guard after < text.endIndex, text[after] == "(" else { return after }
            guard let end = try linkEnd(in: text, from: after) else { return text.endIndex }
            return text.index(after: end)
        }

        private mutating func parseInline(_ text: Substring, style: InlineStyle, depth: Int, into spans: inout [Span]) throws {
            guard depth <= maxDepth else { throw Failure.unsupported }
            var i = text.startIndex
            var adjacentUnclosedBracket: String.Index?
            let escapable = "\\`*_{}[]()#+-.!|~<>"
            while i < text.endIndex {
                try scan()
                let ch = text[i]
                if ch == "\\" {
                    let next = text.index(after: i)
                    if next < text.endIndex, escapable.contains(text[next]) {
                        try appendText(String(text[next]), style: style, to: &spans)
                        i = text.index(after: next)
                    } else {
                        try appendText("\\", style: style, to: &spans)
                        i = next
                    }
                    continue
                }
                if ch == "`" {
                    let (run, after) = try scanRun(of: "`", at: i, in: text)
                    if let close = try findCodeClose(in: text, from: after, count: run) {
                        let valueEnd = text.index(close, offsetBy: -run)
                        try appendCode(String(text[after..<valueEnd]), bold: style.contains(.bold), to: &spans)
                        i = close
                    } else {
                        try appendText(String(text[i..<after]), style: style, to: &spans)
                        i = after
                    }
                    continue
                }
                if ch == "!", text.index(after: i) < text.endIndex, text[text.index(after: i)] == "[" {
                    let end = try imageEnd(in: text, from: i)
                    try appendText(String(text[i..<end]), style: [], to: &spans)
                    i = end
                    continue
                }
                if ch == "<" {
                    let next = text.index(after: i)
                    var end = next
                    if let marker = htmlClosingMarker(text[i...], inline: true) {
                        end = text.endIndex
                        for candidate in text[next...].indices {
                            try scan()
                            if let close = htmlClose(marker, at: candidate, in: text) {
                                end = close
                                break
                            }
                        }
                    } else if let close = try scanFor(">", before: "<", in: text, from: next, limit: 512) {
                        end = text.index(after: close)
                    }
                    try appendText(String(text[i..<end]), style: [], to: &spans)
                    i = end
                    continue
                }
                if ch == "[" {
                    let labelStart = text.index(after: i)
                    guard let close = try scanFor("]", before: "[", in: text, from: labelStart, limit: 513) else {
                        if labelStart < text.endIndex, text[labelStart] == "[" { adjacentUnclosedBracket = labelStart }
                        try appendText("[", style: style, to: &spans)
                        i = labelStart
                        continue
                    }
                    let suffix = text.index(after: close)
                    if suffix < text.endIndex, text[suffix] == "(" {
                        guard let parenEnd = try linkEnd(in: text, from: suffix) else {
                            try appendText(String(text[i..<text.endIndex]), style: [], to: &spans)
                            i = text.endIndex
                            continue
                        }
                        let rawStart = text.index(after: suffix)
                        let raw = String(text[rawStart..<parenEnd])
                        let after = text.index(after: parenEnd)
                        let rawText = String(text[i..<after])
                        let label = text[labelStart..<close]
                        // A contiguous run of opening brackets remains inert.
                        if i == adjacentUnclosedBracket || label.isEmpty || label.utf8.count > 512 || label.contains("<")
                            || label.contains(where: joinedEmoji) || raw.contains(where: joinedEmoji) {
                            try appendText(rawText, style: [], to: &spans)
                        } else if let url = destination(raw), let host = url.host?.lowercased() {
                            try countNode()
                            spans.append(.link(label: String(label), url: url, host: host))
                        } else {
                            try appendText(rawText, style: [], to: &spans)
                        }
                        i = after
                    } else {
                        try appendText(String(text[i..<close]), style: style, to: &spans)
                        i = text.index(after: close)
                    }
                    continue
                }
                if ch == "*" {
                    let (run, after) = try scanRun(of: "*", at: i, in: text)
                    if run > 3 {
                        try appendText(String(text[i..<after]), style: style, to: &spans)
                        i = after
                        continue
                    }
                    if run == 3 {
                        if after < text.endIndex, !text[after].isWhitespace, depth < maxDepth,
                           let close = try findEmphasisClose(marker: "***", in: text, from: after) {
                            let content = text[after..<close]
                            if !content.allSatisfy(\.isWhitespace) {
                                var inner: [Span] = []
                                try parseInline(content, style: style.union([.bold, .italic]), depth: depth + 1, into: &inner)
                                spans.append(contentsOf: inner)
                                i = advance(close, by: 3, in: text)
                                continue
                            }
                        }
                        try appendText("***", style: style, to: &spans)
                        i = after
                        continue
                    }
                    if run == 2 {
                        if after < text.endIndex, !text[after].isWhitespace, depth < maxDepth,
                           let close = try findEmphasisClose(marker: "**", in: text, from: after) {
                            let content = text[after..<close]
                            if !content.allSatisfy(\.isWhitespace) {
                                var inner: [Span] = []
                                try parseInline(content, style: style.union(.bold), depth: depth + 1, into: &inner)
                                spans.append(contentsOf: inner)
                                i = advance(close, by: 2, in: text)
                                continue
                            }
                        }
                        try appendText("**", style: style, to: &spans)
                        i = after
                        continue
                    }
                    if after < text.endIndex, !text[after].isWhitespace, depth < maxDepth,
                       let close = try findEmphasisClose(marker: "*", in: text, from: after) {
                        let content = text[after..<close]
                        if !content.allSatisfy(\.isWhitespace) {
                            var inner: [Span] = []
                            try parseInline(content, style: style.union(.italic), depth: depth + 1, into: &inner)
                            spans.append(contentsOf: inner)
                            i = advance(close, by: 1, in: text)
                            continue
                        }
                    }
                    try appendText("*", style: style, to: &spans)
                    i = after
                    continue
                }
                if ch == "~" {
                    let (run, after) = try scanRun(of: "~", at: i, in: text)
                    if run == 2, after < text.endIndex, !text[after].isWhitespace, depth < maxDepth,
                       let close = try findEmphasisClose(marker: "~~", in: text, from: after) {
                        let content = text[after..<close]
                        if !content.allSatisfy(\.isWhitespace) {
                            var inner: [Span] = []
                            try parseInline(content, style: style.union(.strike), depth: depth + 1, into: &inner)
                            spans.append(contentsOf: inner)
                            i = advance(close, by: 2, in: text)
                            continue
                        }
                    }
                    try appendText(String(text[i..<after]), style: style, to: &spans)
                    i = after
                    continue
                }
                if ch == "h" || ch == "H", hasPrefix(ChatRichText.httpsScheme, at: i, in: text) {
                    let boundary = i == text.startIndex || text[text.index(before: i)].isWhitespace
                    if boundary {
                        var j = advance(i, by: 8, in: text)
                        let stop: Set<Character> = ["，", "。", "！", "？", "、", "；", "）", "】", "<", ">", "："]
                        while j < text.endIndex, !text[j].isWhitespace, !stop.contains(text[j]) {
                            try scan()
                            j = text.index(after: j)
                        }
                        var end = j
                        while end > i {
                            try scan()
                            let last = text.index(before: end)
                            if ".,;!?".contains(text[last]) { end = last } else { break }
                        }
                        let raw = String(text[i..<end])
                        if raw.contains(where: joinedEmoji) {
                            try appendText(raw, style: style, to: &spans)
                        } else if let url = destination(raw), let host = url.host?.lowercased() {
                            try countNode()
                            spans.append(.link(label: raw, url: url, host: host))
                        } else {
                            try appendText(raw, style: style, to: &spans)
                        }
                        i = end
                        continue
                    }
                }
                var next = text.index(after: i)
                let specials = "\\`!<[*~"
                while next < text.endIndex {
                    try scan()
                    let candidate = text[next]
                    if specials.contains(candidate) { break }
                    if candidate == "h" || candidate == "H" {
                        let previous = text[text.index(before: next)]
                        if previous.isWhitespace, hasPrefix(ChatRichText.httpsScheme, at: next, in: text) { break }
                    }
                    next = text.index(after: next)
                }
                try appendText(String(text[i..<next]), style: style, to: &spans)
                i = next
            }
        }
    }

    static func plainText(_ spans: [Span]) -> String {
        spans.map { span in
            switch span {
            case .text(let value), .bold(let value), .italic(let value), .boldItalic(let value),
                 .strike(let value), .boldStrike(let value), .code(let value), .boldCode(let value):
                value
            case .link(let label, _, _):
                label
            }
        }.joined()
    }

    /// Plain text of the last non-empty block, stripped of inline Markdown markers for sidebar previews.
    var lastPreviewLine: String? {
        for block in blocks.reversed() {
            let candidate: String
            switch block {
            case .paragraph(let spans), .heading(_, let spans), .item(_, let spans),
                 .indentedItem(_, _, let spans), .quote(_, let spans):
                candidate = Self.plainText(spans)
            case .table(_, let rows):
                candidate = rows.last?.map { Self.plainText($0) }.joined(separator: " ") ?? ""
            case .fencedCode(_, let text):
                candidate = text
            case .divider:
                continue
            }
            if let line = DecisionRow.lastLine(candidate)?.text { return line }
        }
        return nil
    }
}
