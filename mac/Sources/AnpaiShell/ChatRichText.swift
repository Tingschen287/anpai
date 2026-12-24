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
        let blocks = parser.blocks(source)
        let nodes = blocks.reduce(blocks.count) { count, block in
            switch block {
            case .paragraph(let spans), .heading(_, let spans), .item(_, let spans),
                 .indentedItem(_, _, let spans), .quote(_, let spans):
                return count + spans.count
            case .table(_, let rows):
                return rows.reduce(count) { total, row in
                    row.reduce(total) { $0 + $1.count }
                }
            case .fencedCode, .divider:
                return count
            }
        }
        return Self(blocks: nodes <= maxNodes ? blocks : [.paragraph([.text(source)])])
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

    private enum Failure: Error { case unsupported, scanLimit, nodeLimit }
    private struct Parser {
        var remaining = maxNodes
        // Lookahead spends the same budget as forward parsing, even when a block falls back.
        private var scanBudget = maxBytes * 4

        private mutating func scan() throws {
            guard scanBudget > 0 else { throw Failure.scanLimit }
            scanBudget -= 1
        }

        mutating func countNode() throws {
            guard remaining > 0 else { throw Failure.nodeLimit }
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
                if line.allSatisfy({ $0 == " " || $0 == "\t" }) {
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
                let start = i
                i += 1
                while i < lines.count, isParagraphLine(lines[i], next: i + 1 < lines.count ? lines[i + 1] : nil) {
                    i += 1
                }
                result.append(contentsOf: paragraphs(lines[start..<i], source: source))
            }
            return result
        }

        private func isParagraphLine(_ line: Substring, next: Substring?) -> Bool {
            let trimmed = line.drop(while: { $0 == " " })
            return !trimmed.allSatisfy({ $0 == " " || $0 == "\t" }) && trimmed.first != ">"
                && fenceOpening(trimmed) == nil && listMarker(line) == nil
                && headingLevel(trimmed) == nil && !isDivider(line)
                && htmlClosingMarker(trimmed.drop(while: \.isWhitespace)) == nil
                && !tableCandidate(line: line, next: next)
        }

        private mutating func paragraphs(_ lines: ArraySlice<Substring>, source: String) -> [Block] {
            let joins = (try? joinedBoundaries(lines)) ?? []
            var result: [Block] = []
            var start = lines.startIndex
            for end in (start + 1)...lines.endIndex where !joins.contains(end) {
                if start + 1 == end {
                    result.append(.paragraph(inlineOrLiteral(lines[start])))
                } else {
                    let raw = source[lines[start].startIndex..<lines[end - 1].endIndex]
                    // Normalize line endings in the inline input only. Fenced code
                    // and the literal fallback keep the original source.
                    let inlineSource = lines[start..<end].joined(separator: "\n")
                    let budget = remaining
                    do {
                        result.append(.paragraph(try inline(inlineSource[...], foldBreaks: true)))
                    } catch {
                        remaining = budget
                        result.append(.paragraph([.text(String(raw))]))
                    }
                }
                start = end
            }
            return result
        }

        private func wrapsStrongCloser(_ line: Substring) -> Bool {
            let body = line.drop(while: { $0 == " " || $0 == "\t" })
            let stars = body.prefix(while: { $0 == "*" })
            guard (2...3).contains(stars.count) else { return false }
            return body[stars.endIndex...].first.map { $0.isPunctuation || $0.isWhitespace } ?? true
        }

        private func isHardBreak(after line: Substring) -> Bool {
            line.hasSuffix("  ") || !line.reversed().prefix(while: { $0 == "\\" }).count.isMultiple(of: 2)
        }

        private mutating func joinedBoundaries(_ lines: ArraySlice<Substring>) throws -> Set<Int> {
            // A cross-line span needs delimiters on at least two physical lines.
            guard lines.count > 1,
                  lines.lazy.filter({ $0.contains("**") || $0.contains("`") }).prefix(2).count == 2 else { return [] }
            let source = lines.joined(separator: "\n")
            let original = try AttributedString(markdown: source, options: Self.markdownOptions)
            let (code, _) = try inlinePositions(in: original, bytes: Array(source.utf8))
            let (prepared, _) = try prepare(source[...], code: code)
            let preparedLines = prepared.split(separator: "\n", omittingEmptySubsequences: false)
            // A protected construct can consume a line break. Keep the original
            // blocks if the source lines and probe no longer correspond.
            guard preparedLines.count == lines.count else { return [] }

            var probe = String(preparedLines[0])
            var offset = probe.utf8.count
            var breaks: [Int] = []
            for (previous, line) in zip(preparedLines, preparedLines.dropFirst()) {
                breaks.append(offset)
                // A closer at the start of a line needs a non-space left edge.
                // Probe after shielding links so that edge cannot extend a URL.
                probe += wrapsStrongCloser(line) && !isHardBreak(after: previous) ? ">" : "\n"
                probe += line
                offset += 1 + line.utf8.count
            }
            let markdown = try AttributedString(markdown: probe, options: Self.markdownOptions)
            var joins: Set<Int> = []
            var next = 0
            for run in markdown.runs {
                guard run.link == nil, let intent = run.inlinePresentationIntent,
                      intent.contains(.stronglyEmphasized) || intent.contains(.code),
                      let range = sourceRange(run, byteCount: offset) else { continue }
                while next < breaks.count, breaks[next] < range.upperBound {
                    if range.contains(breaks[next]) {
                        joins.insert(lines.startIndex + next + 1)
                    }
                    next += 1
                }
            }
            return joins
        }

        private mutating func inlineOrLiteral(_ line: Substring) -> [Span] {
            let budget = remaining
            do {
                return try inline(line)
            } catch {
                remaining = budget
                return [.text(String(line))]
            }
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

        private func advance(_ index: String.Index, by count: Int, in text: Substring) -> String.Index {
            text.index(index, offsetBy: count, limitedBy: text.endIndex) ?? text.endIndex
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

        private static let markdownOptions = AttributedString.MarkdownParsingOptions(
            allowsExtendedAttributes: false,
            interpretedSyntax: .inlineOnlyPreservingWhitespace,
            failurePolicy: .returnPartiallyParsedIfPossible,
            appliesSourcePositionAttributes: true
        )

        private struct ProtectedInline {
            let source: String
            let label: String
            let url: URL?
        }

        // Private-use scalars index literals and prevalidated links. Their range is
        // reserved in both the original text and the first parse (entities can decode
        // to a marker). Every inserted marker must survive in order through rendering.
        private static let markerBase: UInt32 = 0xF0000
        private static let markers: ClosedRange<UInt32> = 0xF0000...0xFFFFD
        private static let padding: Unicode.Scalar = "\u{2003}"

        mutating func inline(_ line: Substring, foldBreaks: Bool = false) throws -> [Span] {
            let source = String(line)
            let original = try AttributedString(markdown: source, options: Self.markdownOptions)
            let bytes = Array(source.utf8)
            let (code, originalStars) = try inlinePositions(in: original, bytes: bytes)
            let (prepared, protected) = try prepare(line, code: code, foldBreaks: foldBreaks)
            var rendered = original
            var preparedBytes = bytes
            var literalStars = originalStars
            if prepared != source {
                guard !source.unicodeScalars.contains(where: { Self.markers.contains($0.value) }),
                      !String(original.characters).unicodeScalars.contains(where: { Self.markers.contains($0.value) })
                else { throw Failure.unsupported }
                rendered = try AttributedString(markdown: prepared, options: Self.markdownOptions)
                preparedBytes = Array(prepared.utf8)
                (_, literalStars) = try inlinePositions(in: rendered, bytes: preparedBytes)
            }
            // Repair CJK flanking after folding. A closer on its own line can
            // make the first parse mistake a valid opener for a literal delimiter.
            let paddedSource = padCJKDelimiters(prepared, literalStars: literalStars)
            let padded = paddedSource != prepared
            if padded {
                guard !prepared.unicodeScalars.contains(Self.padding),
                      !String(rendered.characters).unicodeScalars.contains(Self.padding)
                else { throw Failure.unsupported }
                rendered = try AttributedString(markdown: paddedSource, options: Self.markdownOptions)
                preparedBytes = Array(paddedSource.utf8)
            }
            var spans: [Span] = []
            var nextMarker = 0
            for run in rendered.runs {
                let intent = run.link == nil ? run.inlinePresentationIntent ?? [] : []
                var value = String(rendered[run.range].characters)
                // Retain the literal spacing of code spans for copy and display.
                if intent.contains(.code), let range = codeContent(run, bytes: preparedBytes) {
                    let raw = String(decoding: preparedBytes[range], as: UTF8.self)
                    value = raw.replacingOccurrences(of: "\n", with: " ")
                }
                guard run.imageURL == nil, !value.utf8.contains(13), !value.contains(where: { character in
                    character.unicodeScalars.contains(where: unsafeScalar) && !joinedEmoji(character)
                }) else { throw Failure.unsupported }

                var start = value.unicodeScalars.startIndex
                for index in value.unicodeScalars.indices {
                    let scalar = value.unicodeScalars[index]
                    let marker = !protected.isEmpty && Self.markers.contains(scalar.value)
                    guard marker || (padded && scalar == Self.padding) else { continue }
                    try appendText(String(value.unicodeScalars[start..<index]), intent: intent, to: &spans)
                    if marker {
                        let entryIndex = Int(scalar.value - Self.markerBase)
                        guard entryIndex == nextMarker, protected.indices.contains(entryIndex) else {
                            throw Failure.unsupported
                        }
                        let entry = protected[entryIndex]
                        try countNode()
                        if let expected = entry.url, let link = run.link,
                           let url = destination(link.absoluteString), url.absoluteString == expected.absoluteString,
                           let host = url.host?.lowercased() {
                            spans.append(.link(label: entry.label, url: url, host: host))
                        } else {
                            spans.append(.text(entry.source))
                        }
                        nextMarker += 1
                    }
                    start = value.unicodeScalars.index(after: index)
                }
                try appendText(String(value.unicodeScalars[start...]), intent: intent, to: &spans)
            }
            guard nextMarker == protected.count else { throw Failure.unsupported }
            if spans.isEmpty {
                try countNode()
                spans.append(.text(""))
            }
            return spans
        }

        private func codeContent(_ run: AttributedString.Runs.Run, bytes: [UInt8]) -> Range<Int>? {
            guard let range = sourceRange(run, byteCount: bytes.count),
                  range.lowerBound > 0, range.upperBound < bytes.count,
                  bytes[range.lowerBound - 1] == 96, bytes[range.upperBound] == 96 else { return nil }
            return range
        }

        private func sourceRange(_ run: AttributedString.Runs.Run, byteCount: Int) -> Range<Int>? {
            guard let position = run.markdownSourcePosition, position.startLine == 1, position.endLine == 1,
                  position.startColumn > 0, position.startColumn <= position.endColumn,
                  position.endColumn <= byteCount else { return nil }
            // Inline-only source positions are one-based UTF-8 columns, inclusive.
            return (position.startColumn - 1)..<position.endColumn
        }

        private func inlinePositions(in markdown: AttributedString, bytes: [UInt8]) throws -> ([Int: Int], Set<Int>) {
            var code: [Int: Int] = [:]
            var literalStars: Set<Int> = []
            for (index, run) in markdown.runs.enumerated() {
                guard index < maxNodes else { throw Failure.nodeLimit }
                if run.inlinePresentationIntent?.contains(.code) == true {
                    guard let content = codeContent(run, bytes: bytes) else { continue }
                    var start = content.lowerBound
                    var end = content.upperBound
                    while start > 0, bytes[start - 1] == 96 { start -= 1 }
                    while end < bytes.count, bytes[end] == 96 { end += 1 }
                    code[start] = end
                } else if let range = sourceRange(run, byteCount: bytes.count) {
                    let visible = String(markdown[run.range].characters)
                    guard visible.utf8.contains(42) else { continue }
                    // Only repair delimiters that the first parse left literal.
                    // Stop aligning a run at escapes or decoded entities.
                    for (index, byte) in zip(range, visible.utf8) {
                        guard bytes[index] == byte else { break }
                        if byte == 42 { literalStars.insert(index) }
                    }
                    for (index, byte) in zip(range.reversed(), visible.utf8.reversed()) {
                        guard bytes[index] == byte else { break }
                        if byte == 42 { literalStars.insert(index) }
                    }
                }
            }
            return (code, literalStars)
        }

        private mutating func appendText(_ value: String, intent: InlinePresentationIntent, to spans: inout [Span]) throws {
            guard !value.isEmpty else { return }
            let bold = intent.contains(.stronglyEmphasized)
            let italic = intent.contains(.emphasized)
            let strike = intent.contains(.strikethrough)
            let code = intent.contains(.code)
            guard bold || italic || strike || code, !intent.contains(.inlineHTML) else {
                try countNode()
                spans.append(.text(value))
                return
            }

            func styled(_ text: String) -> Span {
                if code { return bold ? .boldCode(text) : .code(text) }
                if bold && italic { return .boldItalic(text) }
                if bold && strike { return .boldStrike(text) }
                if bold { return .bold(text) }
                if italic { return .italic(text) }
                return .strike(text)
            }

            var start = value.startIndex
            for index in value.indices where joinedEmoji(value[index]) {
                if start < index {
                    try countNode()
                    spans.append(styled(String(value[start..<index])))
                }
                try countNode()
                spans.append(.text(String(value[index])))
                start = value.index(after: index)
            }
            if start < value.endIndex {
                try countNode()
                spans.append(styled(String(value[start...])))
            }
        }

        // Shield constructs outside the closed AST and preserve literal URL spelling
        // before Foundation can repair it. All emphasis and code parsing stays in CommonMark.
        private mutating func prepare(_ text: Substring, code: [Int: Int],
                                      foldBreaks: Bool = false) throws -> (String, [ProtectedInline]) {
            var output = ""
            var protected: [ProtectedInline] = []
            var unmatchedBackticks: Set<Int> = []
            var index = text.startIndex
            var offset = 0
            var copyFrom = index

            func replace(through end: String.Index, with replacement: String) {
                output += text[copyFrom..<index]
                output += replacement
                copyFrom = end
            }

            func protect(through end: String.Index, label: String = "", url: URL? = nil) throws {
                guard protected.count < maxNodes else { throw Failure.nodeLimit }
                let marker = String(Unicode.Scalar(Self.markerBase + UInt32(protected.count))!)
                protected.append(.init(source: String(text[index..<end]), label: label, url: url))
                replace(through: end, with: url.map { "[\(marker)](\($0.absoluteString))" } ?? marker)
            }

            while index < text.endIndex {
                try scan()
                var end = text.index(after: index)
                let character = text[index]
                if let codeEnd = code[offset] {
                    end = text.utf8.index(index, offsetBy: codeEnd - offset)
                } else if foldBreaks, character == " " || character == "\t" || character == "\n" {
                    end = text[index...].drop(while: { $0 == " " || $0 == "\t" }).startIndex
                    if end < text.endIndex, text[end] == "\n" {
                        let hardBreak = isHardBreak(after: text[..<end])
                        end = text.index(after: end)
                        if !hardBreak {
                            let continuation = text[end...].drop(while: { $0 == " " || $0 == "\t" })
                            end = continuation.startIndex
                            replace(through: end, with: wrapsStrongCloser(continuation) ? "" : " ")
                        }
                    }
                } else if character == "\\", end < text.endIndex,
                          text[end].isASCII && (text[end].isPunctuation || text[end].isSymbol) {
                    end = text.index(after: end)
                } else if character == "`" {
                    let run = text[index...].prefix(while: { $0 == "`" })
                    unmatchedBackticks.insert(run.utf8.count)
                    guard unmatchedBackticks.count <= 32 else { throw Failure.scanLimit }
                    end = run.endIndex
                } else if character == "!", end < text.endIndex, text[end] == "[" {
                    end = try imageEnd(in: text, from: index)
                    try protect(through: end)
                } else if character == "<" {
                    if let marker = htmlClosingMarker(text[index...], inline: true) {
                        end = text.endIndex
                        for candidate in text[text.index(after: index)...].indices {
                            try scan()
                            if let close = htmlClose(marker, at: candidate, in: text) {
                                end = close
                                break
                            }
                        }
                        try protect(through: end)
                    } else if let close = try scanFor(">", before: "<", in: text, from: end, limit: 512) {
                        end = text.index(after: close)
                        try protect(through: end)
                    }
                } else if character == "~" {
                    let run = text[index...].prefix(while: { $0 == "~" })
                    end = run.endIndex
                    if run.utf8.count > 2 { try protect(through: end) }
                } else if character == "[" {
                    guard let close = try scanFor("]", before: "[", in: text, from: end, limit: 513) else {
                        // Keep an unmatched bracket as its own literal span.
                        try protect(through: end)
                        offset += text.utf8.distance(from: index, to: end)
                        index = end
                        continue
                    }
                    let suffix = text.index(after: close)
                    if suffix < text.endIndex, text[suffix] == "(" {
                        if let parenEnd = try linkEnd(in: text, from: suffix) {
                            let raw = String(text[text.index(after: suffix)..<parenEnd])
                            let label = text[end..<close]
                            let adjacentBracket = index > text.startIndex && text[text.index(before: index)] == "["
                            let validLabel = !label.isEmpty && label.utf8.count <= 512 && !label.contains("<")
                                && !label.contains(where: joinedEmoji) && !adjacentBracket
                            end = text.index(after: parenEnd)
                            try protect(through: end, label: String(label), url: validLabel ? destination(raw) : nil)
                        } else {
                            end = text.endIndex
                            try protect(through: end)
                        }
                    }
                } else if (character == "h" || character == "H"),
                          index == text.startIndex || text[text.index(before: index)].isWhitespace,
                          text[index...].prefix(8).lowercased() == ChatRichText.httpsScheme {
                    let stop = "，。！？、；）】<>："
                    end = advance(index, by: 8, in: text)
                    while end < text.endIndex, !text[end].isWhitespace, !stop.contains(text[end]) {
                        end = text.index(after: end)
                    }
                    while end > index, ".,;!?".contains(text[text.index(before: end)]) {
                        end = text.index(before: end)
                    }
                    let raw = String(text[index..<end])
                    try protect(through: end, label: raw, url: destination(raw))
                }
                offset += text.utf8.distance(from: index, to: end)
                index = end
            }
            output += text[copyFrom...]
            return (output, protected)
        }

        private func padCJKDelimiters(_ text: String, literalStars: Set<Int>) -> String {
            guard !literalStars.isEmpty else { return text }
            var output = ""
            var start = text.startIndex
            var index = start
            var offset = 0
            while index < text.endIndex {
                var end = text.index(after: index)
                if text[index] == "\\", end < text.endIndex, text[end] == "*" || text[end] == "\\" {
                    end = text.index(after: end)
                } else if text[index] == "*" {
                    let stars = text[index...].prefix(while: { $0 == "*" })
                    end = stars.endIndex
                    if (2...3).contains(stars.utf8.count), literalStars.contains(offset),
                       index > text.startIndex, end < text.endIndex {
                        let before = text[text.index(before: index)]
                        let after = text[end]
                        let padBefore = needsPadding(outside: before, inside: after)
                        let padAfter = needsPadding(outside: after, inside: before)
                        if padBefore || padAfter {
                            output += text[start..<index]
                            if padBefore { output.unicodeScalars.append(Self.padding) }
                            output += stars
                            if padAfter { output.unicodeScalars.append(Self.padding) }
                            start = end
                        }
                    }
                }
                offset += text.utf8.distance(from: index, to: end)
                index = end
            }
            output += text[start...]
            return output
        }

        private func needsPadding(outside: Character, inside: Character) -> Bool {
            guard outside.isLetter || outside.isNumber else { return false }
            return inside == "`" || (inside.isPunctuation && (!inside.isASCII || cjkWord(outside)))
        }

        private func cjkWord(_ character: Character) -> Bool {
            guard let value = character.unicodeScalars.first?.value else { return false }
            switch value {
            case 0x3041...0x30FF, 0x3400...0x9FFF, 0xAC00...0xD7A3, 0xF900...0xFAFF, 0x20000...0x323AF:
                return character.isLetter
            default:
                return false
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
