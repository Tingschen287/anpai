import AppKit
import Foundation
import SwiftUI
import UniformTypeIdentifiers

/// Clean external text before escaping forged redaction markers and creating links.
enum DisplayText {
    static func clean(_ source: String) -> String {
        var value = source.replacingOccurrences(of: "\u{1B}\\][^\u{07}]*(?:\u{07}|\u{1B}\\\\)", with: "", options: .regularExpression)
        value = value.replacingOccurrences(of: "\u{1B}\\[[0-?]*[ -/]*[@-~]|\u{1B}[@-_]", with: "", options: .regularExpression)
        value = String(String.UnicodeScalarView(value.unicodeScalars.filter {
            ($0.value == 10 || $0.value == 9 || ($0.value >= 32 && !($0.value >= 127 && $0.value <= 159))) && $0.properties.generalCategory != .format
        }))
        value = value.replacingOccurrences(of: "[redacted]", with: "［redacted］", options: .caseInsensitive)
        return value.replacingOccurrences(of: "[已打码]", with: "［已打码］")
    }

    /// Plain paths do not run a link detector or a terminal escape regex over unbounded input.
    static func literal(_ source: String) -> String {
        let safe = source.unicodeScalars.contains(where: ChatRichText.unsafeScalar)
            ? String(source.unicodeScalars.filter { !ChatRichText.unsafeScalar($0) }) : source
        guard safe.contains("[") else { return safe }
        return safe.replacingOccurrences(of: "[redacted]", with: "［redacted］", options: .caseInsensitive)
            .replacingOccurrences(of: "[已打码]", with: "［已打码］")
    }
    static func safeLink(_ url: URL) -> Bool {
        guard let parts = URLComponents(url: url, resolvingAgainstBaseURL: false) else { return false }
        return parts.scheme?.lowercased() == "https" && !(parts.host ?? "").isEmpty && parts.user == nil
    }
    static func attributed(_ source: String) -> AttributedString { linked(clean(source)) }
    static func attributedVerbatim(_ source: String) -> AttributedString { linked(source) }
    private static func linked(_ value: String) -> AttributedString {
        var result = AttributedString(value)
        guard let detector = try? NSDataDetector(types: NSTextCheckingResult.CheckingType.link.rawValue) else { return result }
        for match in detector.matches(in: value, range: NSRange(value.startIndex..., in: value)) {
            guard let url = match.url, safeLink(url), let range = Range(match.range, in: value),
                  value[range].lowercased().hasPrefix("https" + "://"), isBare(range, in: value),
                  let attributedRange = Range(range, in: result) else { continue }
            result[attributedRange].link = url
        }
        return result
    }
    private static func isBare(_ range: Range<String.Index>, in text: String) -> Bool {
        var insideTag = false, quote: Character?
        let prefix = text[..<range.lowerBound]
        for index in prefix.indices {
            let char = prefix[index]
            if insideTag {
                if char == quote { quote = nil }
                else if quote == nil && (char == "\"" || char == "'") { quote = char }
                else if quote == nil && char == ">" { insideTag = false }
            } else if char == "<" {
                let next = prefix.index(after: index)
                if next < prefix.endIndex, prefix[next].isLetter || (next < prefix.endIndex && "/!?".contains(prefix[next])) {
                    insideTag = true
                }
            }
        }
        if insideTag { return false }
        if prefix.hasSuffix("](") || prefix.hasSuffix("=\"") || prefix.hasSuffix("='") { return false }
        return true
    }
}

/// What a decision row shows besides its context: options only while it is open, then the
/// answer record it keeps, and a state line for a decision that no longer takes an answer.
enum DecisionRow {
    static func context(_ decision: AnpaiAPI.Decision) -> AttributedString {
        let source = decision.context
        guard decision.action?.arguments["_anpai_bound_candidate_diff"] == .bool(true),
              let boundary = source.range(of: "\n\n") else { return DisplayText.attributed(source) }
        // Only the server-attested candidate diff is verbatim.  Its surrounding
        // text still follows the same cleaning rules as every other Decision.
        var result = DisplayText.attributed(String(source[..<boundary.upperBound]))
        result += DisplayText.attributedVerbatim(String(source[boundary.upperBound...]))
        return result
    }

    static func showsOptions(_ decision: AnpaiAPI.Decision) -> Bool { decision.state == "open" }

    static let known: Set<String> = ["open", "answered", "executed", "expired"]

    /// The state line under a card that no longer takes an answer; nil while it is open and
    /// once the verified answer record says it all. An expired card that kept its answer
    /// reads 已过期: it was answered, so neither expiry sentence is true of it.
    static func status(_ decision: AnpaiAPI.Decision) -> String? {
        switch decision.state {
        case "open": return nil
        case "answered": return decision.answered_by == nil || decision.answered_via == nil ? "已答" : nil
        case "executed": return "已执行"
        case "expired":
            if decision.answer != nil { return "已过期" }
            return decision.action == nil ? "过期了，没有答复" : "过期了，没有执行"
        default: return "已结束"
        }
    }

    /// One option and no action: a notice. Its one button says 知道了 and submits that option.
    static func isNotice(_ decision: AnpaiAPI.Decision) -> Bool { decision.action == nil && decision.options.count == 1 }

    /// What an option is called on screen. The answer sent is always the option itself.
    static func displayName(_ option: String, in decision: AnpaiAPI.Decision) -> String {
        if isNotice(decision), decision.options.contains(option) { return "知道了" }
        if decision.action == nil, decision.options == ["已处理", "稍后处理"] {
            if option == "已处理" { return "我改好了" }
            if option == "稍后处理" { return "先不管" }
        }
        return DisplayText.clean(option)
    }

    /// The independent page's placeholder and the chosen option's button title.
    static func submitTitle(_ decision: AnpaiAPI.Decision, choice: String?) -> String {
        if isNotice(decision) { return "知道了" }
        guard let choice else { return "先选一项" }
        let name = displayName(choice, in: decision)
        return name.count > 12 || choice.contains(where: \.isNewline) || name.trimmingCharacters(in: .whitespaces).isEmpty
            ? "按这个办" : "按「\(name)」办"
    }

    struct Submission: Equatable {
        enum Action: Equatable { case confirm(String), retry }
        let title: String
        let action: Action?
    }

    static func submission(_ decision: AnpaiAPI.Decision, choice: String?,
                           phase: ConversationModel.AnswerPhase, inChat: Bool) -> Submission {
        switch phase {
        case .confirming: return Submission(title: "等待在 Mac 上确认…", action: nil)
        case .submitting: return Submission(title: "正在提交答复…", action: nil)
        case .checking: return Submission(title: "正在核对答复…", action: nil)
        case .unconfirmed: return Submission(title: "再试一次", action: .retry)
        case .ready, .needsConfirmation:
            let option = isNotice(decision) ? decision.options.first : choice
            let title = inChat && option == nil ? "先选一项" : submitTitle(decision, choice: choice)
            return Submission(title: title, action: option.map(Submission.Action.confirm))
        }
    }

    static func nextOption(for key: KeyEquivalent, from index: Int, count: Int) -> Int? {
        guard count > 0, (0..<count).contains(index) else { return nil }
        switch key {
        case .upArrow: return (index + count - 1) % count
        case .downArrow: return (index + 1) % count
        default: return nil
        }
    }

    /// The disclosure only contains the ordinary context after its title, cleaned as external text.
    static func evidence(_ decision: AnpaiAPI.Decision) -> String? {
        guard cardTitle(decision) != nil else { return nil }
        let text = DisplayText.clean(body(decision))
        return text.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty ? nil : text
    }

    /// A card without an action outlines its recommended option. A card with an action
    /// does not: its recommendation is a safe default, not advice.
    static func outlinesRecommend(_ option: String, in decision: AnpaiAPI.Decision) -> Bool {
        decision.action == nil && !isNotice(decision) && option == decision.recommend
    }

    /// The answer record: what was answered, and where it was confirmed.
    static func answerLine(_ decision: AnpaiAPI.Decision) -> String? {
        guard let answer = decision.answer else { return nil }
        let line = "你答：\(displayName(answer, in: decision))"
        return answerSource(decision).map { line + " · " + $0 } ?? line
    }

    static func answerSource(_ decision: AnpaiAPI.Decision) -> String? {
        guard decision.answer != nil else { return nil }
        switch decision.answered_via {
        case "mac_signed": return "在 Mac 上确认"
        case "web_passkey": return "在网页上确认"
        default: return nil
        }
    }

    /// What stays in a pending card's place once it leaves the pending tab.
    static func departedLine(_ decision: AnpaiAPI.Decision) -> String {
        if let answer = decision.answer { return "已答：\(displayName(answer, in: decision))" }
        return status(decision) ?? "已答"
    }

    /// The first line that says something, as a title: cleaned, leading heading, quote, list and
    /// numbering marks dropped, white space folded. A line with no letter, digit or Han
    /// character counts as empty. Returns the line and its index among the context's lines.
    static func firstLine(_ text: String) -> (text: String, index: Int)? {
        for (index, raw) in text.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline).enumerated() {
            var line = DisplayText.clean(String(raw))
                .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
                .trimmingCharacters(in: .whitespaces)
            line = line.replacingOccurrences(of: "^(?:(?:#{1,6}(?=\\s|$)|>|[-*+](?=\\s|$)|[0-9]{1,9}[.)](?=\\s|$))\\s*)+",
                                             with: "", options: .regularExpression)
            if line.unicodeScalars.contains(where: { $0.properties.isAlphabetic || $0.properties.numericType != nil }) {
                return (line, index)
            }
        }
        return nil
    }

    /// The card's title: a weekly-review candidate's derived title, else the first line.
    static func title(_ decision: AnpaiAPI.Decision) -> String? {
        candidate(decision)?.title ?? firstLine(decision.context)?.text
    }

    /// The card's bold title, the rest of its text set below in a secondary colour. A bound
    /// candidate diff that is not recognised gets none: it keeps the verbatim `context` rendering.
    static func cardTitle(_ decision: AnpaiAPI.Decision) -> String? {
        guard decision.action?.arguments["_anpai_bound_candidate_diff"] != .bool(true) else { return nil }
        return firstLine(decision.context)?.text
    }

    /// The lines after the title line, for the card's secondary text.
    static func body(_ decision: AnpaiAPI.Decision) -> String {
        guard let index = firstLine(decision.context)?.index else { return decision.context }
        let rest = decision.context.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline).dropFirst(index + 1)
        return rest.joined(separator: "\n").trimmingCharacters(in: .newlines)
    }

    /// The pinned row's second line for one decision: its title cut to 40 characters.
    static func pinnedTitle(_ decision: AnpaiAPI.Decision) -> String {
        guard let title = title(decision) else { return "有一件事等你定" }
        return title.count > 40 ? String(title.prefix(40)) + "…" : title
    }

    /// The pinned row's hover text: the whole title, up to 200 characters.
    static func pinnedHelp(_ decision: AnpaiAPI.Decision) -> String? {
        guard let title = title(decision) else { return nil }
        return title.count > 200 ? String(title.prefix(200)) + "…" : title
    }

    /// The pinned row's second line. Until the decisions are read whole it keeps the last
    /// title it showed, or stays blank for 300 ms and then says it is reading. Once a read
    /// has left decisions out and nothing reads again, it says so instead (§24.2).
    static func pinnedSubtitle(state: ConversationModel.DecisionsReadState, first: AnpaiAPI.Decision?,
                               last: String?, waited: Bool) -> String? {
        switch state {
        case .complete: return first.map(pinnedTitle) ?? "都定完了"
        case .unreadable: return last ?? "有决定没读出来"
        case .reading, .partial: return last ?? (waited ? "正在读取…" : nil)
        }
    }

    /// The page's line above the cards while decisions are missing (§24.1, §24.2).
    enum ReadLine: Equatable { case rereading, unreadable(Int) }

    /// A snapshot re-read says it is reading only after its 300 ms slot; one that left decisions out
    /// and stopped says how many. A stream gap alone has no page line (§24.2).
    static func readLine(_ state: ConversationModel.DecisionsReadState,
                         reread: ConversationModel.SnapshotReread) -> ReadLine? {
        switch state {
        case .unreadable(let count): return .unreadable(count)
        case .partial: return reread == .reading ? .rereading : nil
        case .reading, .complete: return nil
        }
    }

    enum Tab { case open, settled }

    /// The line a tab shows in place of an empty list; nil keeps it blank. A partial read
    /// says so in its own banner, and an unreachable service in the connection line.
    static func emptyLine(_ tab: Tab, state: ConversationModel.DecisionsReadState, reachable: Bool, waited: Bool) -> String? {
        switch state {
        case .complete: return tab == .open ? "都定完了" : "还没有定过的事"
        case .partial, .unreadable: return nil
        case .reading: return reachable && waited ? "正在读取…" : nil
        }
    }

    /// A row of the pending tab: a card still open, or the line a card leaves behind.
    enum PendingRow: Identifiable, Equatable {
        case card(AnpaiAPI.Decision), departed(AnpaiAPI.Decision)
        var id: String {
            switch self {
            case .card(let decision): "open-" + decision.id
            case .departed(let decision): "departed-" + decision.id
            }
        }
    }

    /// The pending tab keeps the cards it opened with in place: one answered or expired
    /// since leaves its line behind, so nothing under the reader moves. New ones join below.
    static func pendingRows(_ decisions: [AnpaiAPI.Decision], kept: [String]) -> [PendingRow] {
        var rows: [PendingRow] = [], seen = Set<String>()
        for id in kept where seen.insert(id).inserted {
            guard let decision = decisions.first(where: { $0.id == id }) else { continue }
            rows.append(decision.state == "open" ? .card(decision) : .departed(decision))
        }
        for decision in decisions where decision.state == "open" && !seen.contains(decision.id) {
            rows.append(.card(decision))
        }
        return rows
    }

    /// A weekly-review candidate shown apart: a title from the diff's target, who it came
    /// from, the diff itself. The two header lines the hash binding needs go into 详细.
    struct Candidate: Equatable {
        let title: String
        let source: String
        let header: String
        let diff: String
    }

    /// Only for a card the service marks as a bound candidate diff, in the shape it writes;
    /// anything else shows as a plain card.
    static func candidate(_ decision: AnpaiAPI.Decision) -> Candidate? {
        guard decision.action?.arguments["_anpai_bound_candidate_diff"] == .bool(true) else { return nil }
        let parts = decision.context.split(separator: "\n", maxSplits: 3, omittingEmptySubsequences: false)
        guard parts.count == 4, parts[0].hasPrefix("周复盘候选 "), parts[1].hasPrefix("来源 SHA-256 "), parts[2].isEmpty
        else { return nil }
        let who: String
        switch parts[1].components(separatedBy: " · ").last {
        case "owner": who = "你"
        case "colleague": who = "同事"
        case "external": who = "外部"
        default: return nil
        }
        let diff = String(parts[3])
        guard let path = targetPath(diff) else { return nil }
        let segments = path.split(separator: "/")
        guard segments.count >= 2, let name = segments.last else { return nil }
        let category: String
        switch segments[segments.count - 2] {
        case "memory": category = "记忆"
        case "lessons": category = "经验"
        case "runbooks": category = "操作手册"
        case "rules": category = "规则"
        default: return nil
        }
        return Candidate(title: "新\(category)：\(DisplayText.clean(String(name)))", source: "来源：\(who)",
                         header: DisplayText.clean(parts[0] + "\n" + parts[1]), diff: diff)
    }

    private static func targetPath(_ diff: String) -> String? {
        for line in diff.split(separator: "\n") {
            if line.hasPrefix("+++ b/") { return String(line.dropFirst(6)) }
            if line.hasPrefix("diff --git a/"), let b = line.range(of: " b/", options: .backwards) {
                return String(line[b.upperBound...])
            }
        }
        return nil
    }

    /// The diff verbatim, added lines green and removed lines red.
    static func diffText(_ diff: String) -> AttributedString {
        var result = AttributedString()
        let lines = diff.split(separator: "\n", omittingEmptySubsequences: false)
        for (index, line) in lines.enumerated() {
            var part = DisplayText.attributedVerbatim(String(line) + (index < lines.count - 1 ? "\n" : ""))
            if line.hasPrefix("+") && !line.hasPrefix("+++") { part.foregroundColor = ShellPalette.running }
            if line.hasPrefix("-") && !line.hasPrefix("---") { part.foregroundColor = ShellPalette.blocked }
            result += part
        }
        return result
    }
}

extension DecisionRow {
    /// The list's pinned 要你定 row: the open count at the end of its first line, the first
    /// open decision's title on the second. Its height stays the list's row height, so a new
    /// decision never moves the rows below it.
    struct Pinned<Icon: View>: View {
        let title: String
        let model: ConversationModel
        @ViewBuilder let icon: Icon
        @State private var lastTitle: String?
        @State private var waited = false
        @Environment(\.colorScheme) private var scheme

        var body: some View {
            let dark = scheme == .dark
            let state = model.decisionsReadState
            let first = model.openDecisions.first
            let current = state == .complete ? first.map(DecisionRow.pinnedTitle) : nil
            HStack(spacing: Space.s) {
                icon
                VStack(alignment: .leading, spacing: Space.xxs) {
                    Text(title).font(.system(size: Metrics.chatList, weight: .semibold))
                    if let line = DecisionRow.pinnedSubtitle(state: state, first: first, last: lastTitle, waited: waited) {
                        Text(model.connection == .unavailable ? "离线前 · " + line : line)
                            .font(.system(size: 12.5)).foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                            .lineLimit(1).truncationMode(.tail)
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
                if let count = model.pendingDecisionCount, count > 0 {
                    Text(String(count)).monospacedDigit().font(.system(size: Metrics.chatCaption, weight: .semibold))
                        .padding(.horizontal, Space.xxs).frame(minWidth: 20, minHeight: 20)
                        .foregroundStyle(ChatPalette.inverse(dark)).background(ChatPalette.control(dark), in: Capsule())
                }
            }
            .padding(.horizontal, Space.s)
            .frame(height: Metrics.chatEntry)
            .accessibilityElement(children: .combine)
            .help(state == .complete ? first.flatMap(DecisionRow.pinnedHelp) ?? "" : "")
            .onChange(of: current, initial: true) { _, value in if state == .complete { lastTitle = value } }
            .task { try? await Task.sleep(for: .milliseconds(300)); waited = true }
        }
    }
}

/// Plain paths (including external events) never invoke a data detector.
struct PlainExternalText: View {
    let value: String
    var body: some View {
        Text(verbatim: DisplayText.literal(value)).textSelection(.enabled)
    }
}

extension ChatRichText {
    static func attributed(_ spans: [Span], dark: Bool) -> AttributedString {
        var text = AttributedString()
        for span in spans {
            switch span {
            case .text(let value):
                text += AttributedString(DisplayText.literal(value))
            case .bold(let value):
                var run = AttributedString(DisplayText.literal(value))
                run.inlinePresentationIntent = .stronglyEmphasized
                text += run
            case .code(let value):
                var run = AttributedString(DisplayText.literal(value))
                run.font = .system(size: 13, design: .monospaced)
                run.backgroundColor = ChatPalette.surface(.hover, dark: dark)
                text += run
            case .link(let label, let url, let host):
                let target = label == url.absoluteString ? label : "\(label) (\(host))"
                var run = AttributedString(DisplayText.literal(target))
                run.link = url
                run.underlineStyle = .single
                text += run
            }
        }
        return text
    }
}

private struct RichReply: View {
    let document: ChatRichText
    let source: String
    let width: CGFloat
    let dark: Bool

    var body: some View {
        VStack(alignment: .leading, spacing: 6) {
            ForEach(document.blocks.indices, id: \.self) { index in
                block(document.blocks[index])
            }
        }
        .frame(width: width, alignment: .leading)
        .textSelection(.enabled)
        .environment(\.openURL, OpenURLAction { url in
            ChatRichText.destination(url.absoluteString) == url ? .systemAction : .discarded
        })
        .contextMenu { Button("复制原文") { copy(source) } }
    }

    private func copy(_ text: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }

    private func inline(_ spans: [ChatRichText.Span]) -> Text {
        Text(ChatRichText.attributed(spans, dark: dark))
    }

    @ViewBuilder private func block(_ block: ChatRichText.Block) -> some View {
        switch block {
        case .paragraph(let spans):
            inline(spans).frame(minHeight: Metrics.chatBody)
        case .heading(let level, let spans):
            inline(spans).font(.system(size: max(16, 23 - CGFloat(level) * 2), weight: .semibold))
                .accessibilityAddTraits(.isHeader)
        case .item(let marker, let spans):
            HStack(alignment: .firstTextBaseline, spacing: 8) {
                Text(verbatim: marker).foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .frame(minWidth: 16, alignment: .trailing)
                inline(spans)
            }
        case .quote(let depth, let spans):
            inline(spans).foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                .padding(.leading, 12)
                .overlay(alignment: .leading) {
                    Capsule().fill(ChatPalette.ink(.mute, dark: dark).opacity(0.5)).frame(width: 3)
                }
                .padding(.leading, CGFloat(depth - 1) * 12)
        case .code(let value):
            VStack(alignment: .trailing, spacing: 4) {
                Button { copy(value) } label: {
                    Image(systemName: "doc.on.doc").frame(width: 24, height: 24)
                }
                .buttonStyle(.plain).help("复制代码").accessibilityLabel("复制代码")
                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                ScrollView(.horizontal) {
                    Text(verbatim: DisplayText.literal(value)).font(.system(size: 13, design: .monospaced))
                        .fixedSize().padding(.bottom, 6)
                }
                .frame(width: max(0, width - 32), alignment: .leading)
            }
            .padding(.horizontal, 16).padding(.vertical, 8)
            .background(ChatPalette.surface(.hover, dark: dark), in: RoundedRectangle(cornerRadius: 14))
        case .table(let rows):
            ScrollView(.horizontal) {
                Grid(alignment: .leading, horizontalSpacing: 18, verticalSpacing: 0) {
                    ForEach(rows.indices, id: \.self) { row in
                        GridRow {
                            ForEach(rows[row].indices, id: \.self) { col in
                                inline(rows[row][col])
                                    .font(.system(size: row == 0 ? 13 : 14.5,
                                                  weight: row == 0 || col == 0 ? .semibold : .regular))
                                    .foregroundStyle(ChatPalette.ink(row == 0 ? .secondary : .primary, dark: dark))
                                    .fixedSize().padding(.vertical, 8)
                            }
                        }
                        Divider().gridCellUnsizedAxes(.horizontal)
                    }
                }
                .padding(.bottom, 6)
            }
            .frame(width: width, alignment: .leading)
        }
    }
}

struct ChatRoster {
    let leads: [AnpaiAPI.Bot]
    let staff: [AnpaiAPI.Bot]
    var ids: [String] { (leads + staff).map(\.id) }
    let noMatch: String?

    init(_ bots: [AnpaiAPI.Bot], query: String) {
        let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
        let matches = bots.filter { term.isEmpty || DisplayText.clean($0.name).localizedCaseInsensitiveContains(term) }
        leads = matches.filter { BotAvatarStyle.supervisorTypes.contains($0.type) }
        staff = matches.filter { !BotAvatarStyle.supervisorTypes.contains($0.type) }
        noMatch = !term.isEmpty && matches.isEmpty ? "没找到「\(term)」" : nil
    }

    static func eventSummary(_ event: AnpaiAPI.Event?) -> String? {
        guard let summary = event?.triage?.summary else { return nil }
        let clean = EventText.clean(summary).trimmingCharacters(in: .whitespacesAndNewlines)
        return clean.isEmpty ? nil : clean
    }
}

struct RosterSearch {
    var open = false
    var query = "" { didSet { if query != oldValue { highlight = nil } } }
    private var highlight: String?

    func current(_ ids: [String]) -> String? {
        guard open else { return nil }
        return highlight.flatMap { ids.contains($0) ? $0 : nil } ?? ids.first
    }
    mutating func move(_ step: Int, in ids: [String]) {
        guard let id = current(ids), let index = ids.firstIndex(of: id) else { return }
        highlight = ids[min(ids.count - 1, max(0, index + step))]
    }
    mutating func cancel() { self = Self() }
}

struct ConversationList: View {
    let store: ProjectStore
    let preferences: ShellPreferences
    let state: ShellState
    let model: ConversationModel
    @Binding var decisionsShown: Bool
    @Binding var eventsShown: Bool
    let railWidth: CGFloat
    var shellBrand: CGRect?
    #if DEBUG
    // Windowless AX elements have no screen frame. Let a layout test read their local bounds.
    var measureRow: ((String, CGRect) -> Void)?
    #endif
    @State private var adding = false
    @State private var search = RosterSearch()
    @State private var buttonsRight: CGFloat = 72
    @Environment(\.colorScheme) private var scheme

    static func showsBotSearch(count: Int) -> Bool { count >= 7 }

    static func rememberedLead(routeLeadID: String, botIDs: [String], selectedBotID: String?) -> String? {
        guard botIDs.contains(routeLeadID), selectedBotID != routeLeadID else { return nil }
        return routeLeadID
    }

    private var searchable: Bool { Self.showsBotSearch(count: model.bots.count) }
    private var roster: ChatRoster { ChatRoster(model.bots, query: searchable ? search.query : "") }
    private var dark: Bool { scheme == .dark }

    private func choose(_ id: String) {
        search.cancel()
        model.closeExpandedDecision()
        decisionsShown = false
        eventsShown = false
        state.select(leadID: id)
        model.selectBot(id)
    }

    private var head: some View {
        let colors = preferences.accent.colors(dark: dark)
        let brand = shellBrand ?? ChatLayout.brandFrame(rail: railWidth, buttonsRight: buttonsRight)
        let reserved = max(0, brand.maxX - railWidth + Space.xxs)
        return HStack(spacing: Space.xxs) {
            if searchable && search.open {
                RosterField(query: $search.query, move: { search.move($0, in: roster.ids) },
                            submit: { if let id = search.current(roster.ids) { choose(id) } },
                            cancel: { search.cancel() })
                    .frame(height: Metrics.chatAction)
                    .accessibilityIdentifier("bot-search")
                ChatIconButton("xmark", help: "关闭搜索") { search.cancel() }
            } else {
                if shellBrand == nil {
                    BrandLogo(preference: preferences.logo, customPath: preferences.customLogoPath,
                              accent: colors.accent, ink: colors.ink)
                        .accessibilityIdentifier("rail-logo")
                }
                Text("安排").font(.system(size: Metrics.chatTitle, weight: .semibold))
                    .padding(.leading, Space.xxs).lineLimit(1)
                Spacer(minLength: 0)
                if searchable {
                    ChatIconButton("magnifyingglass", help: "搜索员工") { search.open = true }
                        .accessibilityIdentifier("bot-search-open")
                }
            }
            ChatIconButton("person.badge.plus", help: "招人") { adding = true }
                .accessibilityIdentifier("bot-add")
        }
        .padding(.leading, shellBrand == nil ? max(0, brand.minX - railWidth - Space.xs) : reserved)
        .padding(.trailing, Space.xxs)
        .chatTitleBar()
        .background {
            WindowButtonBounds(right: $buttonsRight, search: searchable && !search.open ? { search.open = true } : nil)
        }
    }

    private func icon(_ symbol: String) -> some View {
        Image(systemName: symbol).font(.system(size: 17))
            .frame(width: Metrics.chatAvatar, height: Metrics.chatAvatar)
    }

    private var entries: some View {
        VStack(spacing: 0) {
            Button {
                eventsShown = false
                model.focusedDecisionID = nil
                decisionsShown = !model.openDecisionFromChat()
                if !decisionsShown, state.route.nodeID != nil { state.select(section: .conversation) }
            } label: {
                DecisionRow.Pinned(title: "要你定", model: model) { icon("tray") }
            }
            .buttonStyle(ChatRowButtonStyle(selected: decisionsShown || model.expandedDecision != nil))
            .accessibilityIdentifier("decisions")
            #if DEBUG
            .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { measureRow?("decisions", $0) }
            #endif
            Button {
                model.closeExpandedDecision()
                decisionsShown = false
                eventsShown = true
            } label: {
                eventRow(title: "事件", summary: ChatRoster.eventSummary(model.events.ordered.first))
            }.buttonStyle(ChatRowButtonStyle(selected: eventsShown)).accessibilityIdentifier("event-section")
            #if DEBUG
            .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { measureRow?("event-section", $0) }
            #endif
        }
    }

    private func eventRow(title: String, summary: String?) -> some View {
        HStack(spacing: Space.s) {
            icon("bell").foregroundStyle(ShellPalette.muted(dark))
            VStack(alignment: .leading, spacing: Space.xxs) {
                Text(title).font(.system(size: Metrics.chatList, weight: .semibold))
                if let summary {
                    Text(verbatim: summary).font(.system(size: 12.5))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark)).lineLimit(1)
                }
            }.frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, Space.s).frame(height: Metrics.chatEntry)
    }

    private func people(_ bots: [AnpaiAPI.Bot], heading: String?, highlighted: String?) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            if let heading, !bots.isEmpty {
                Text(heading).font(.system(size: Metrics.chatCaption, weight: .medium))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .padding(.horizontal, Space.s).padding(.vertical, Space.xs)
            }
            ForEach(bots, id: \.id) { bot in
                let selected = !decisionsShown && !eventsShown && model.selectedBotID == bot.id
                let detail = model.detail(for: bot)
                Button { choose(bot.id) } label: {
                    HStack(spacing: Space.s) {
                        BotAvatar(style: BotAvatarStyle.resolve(id: bot.id, type: bot.type, avatar: bot.avatar, dark: dark),
                                  status: detail.answering ? "running" : nil,
                                  ringColor: ChatPalette.surface(selected ? .selected : .sidebar, dark: dark))
                        VStack(alignment: .leading, spacing: Space.xxs) {
                            HStack(spacing: Space.xs) {
                                Text(DisplayText.clean(bot.name)).font(.system(size: Metrics.chatList, weight: .semibold))
                                Spacer(minLength: 0)
                                if let time = detail.time {
                                    Text(time).monospacedDigit().font(.system(size: Metrics.chatCaption))
                                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark)).fixedSize()
                                }
                            }
                            if !detail.line.isEmpty && !(selected && detail.answering) {
                                Text(verbatim: detail.line).font(.system(size: 12.5))
                                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                            }
                        }.lineLimit(1).frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .padding(.horizontal, Space.s).frame(height: Metrics.chatPerson)
                }
                .buttonStyle(ChatRowButtonStyle(selected: selected))
                .chatFocusRing(highlighted == bot.id)
                .accessibilityIdentifier("lead-\(bot.id)")
                #if DEBUG
                .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { measureRow?("lead-\(bot.id)", $0) }
                #endif
                .accessibilityAddTraits(selected ? .isSelected : [])
                .id(bot.id)
            }
        }
    }

    var body: some View {
        let list = roster
        let highlighted = search.current(list.ids)
        VStack(alignment: .leading, spacing: 0) {
            head
            entries
            Hairline().padding(.horizontal, Space.s).padding(.vertical, Space.s)
            ScrollViewReader { proxy in
                ScrollView {
                    VStack(alignment: .leading, spacing: Space.s) {
                        if let noMatch = list.noMatch {
                            Text(verbatim: noMatch).padding(Space.s)
                        } else if model.bots.isEmpty && model.connection == .unavailable {
                            Text("连不上本机服务").padding(Space.s)
                        } else if model.bots.isEmpty {
                            Button { choose("main") } label: {
                                HStack(spacing: Space.s) {
                                    BotAvatar(style: .lead(dark: dark))
                                    Text(store.snapshot?.project.displayName ?? "安排").lineLimit(1)
                                    Spacer()
                                }.padding(.horizontal, Space.s).frame(height: Metrics.chatPerson)
                            }.buttonStyle(ChatRowButtonStyle(selected: !eventsShown && !decisionsShown))
                                .accessibilityIdentifier("lead-main")
                        } else {
                            people(list.leads, heading: list.leads.count > 1 ? "主管" : nil, highlighted: highlighted)
                            people(list.staff, heading: "员工", highlighted: highlighted)
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading).padding(.vertical, Space.xxs)
                        .background { OverlayScrollers().accessibilityHidden(true) }
                }
                .contentMargins(.horizontal, Space.xxs, for: .scrollContent)
                .padding(.horizontal, -Space.xxs)
                .onChange(of: highlighted) { _, id in if let id { proxy.scrollTo(id) } }
            }
        }
        .padding(.horizontal, Space.xs)
        .frame(maxHeight: .infinity)
        .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
        .background { ChatSidebarFill() }
        .overlay(alignment: .trailing) { Hairline(vertical: true) }
        .onChange(of: searchable) { _, allowed in if !allowed { search.cancel() } }
        .sheet(isPresented: $adding) {
            BotEditor(client: model.client, bot: nil) { bot in
                model.botChanged(bot)
                choose(bot.id)
            }
        }
        .task(id: model.bots.map(\.id)) {
            if let picked = model.leadToRestore(routeLeadID: state.route.leadID, botIDs: model.bots.map(\.id)) {
                model.selectBot(picked)
            }
        }
    }
}


/// The field editor owns arrow keys and Return on macOS. Leave marked text to the input method.
private struct RosterField: NSViewRepresentable {
    @Binding var query: String
    let move: (Int) -> Void
    let submit: () -> Void
    let cancel: () -> Void

    final class Field: NSTextField {
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            if let window { window.makeFirstResponder(self) }
        }
    }

    func makeNSView(context: Context) -> NSTextField {
        let field = Field()
        field.placeholderString = "搜索员工"
        field.bezelStyle = .roundedBezel
        field.delegate = context.coordinator
        field.setAccessibilityIdentifier("bot-search")
        field.setAccessibilityLabel("搜索员工")
        return field
    }

    func updateNSView(_ field: NSTextField, context: Context) {
        context.coordinator.owner = self
        if field.stringValue != query && field.currentEditor() == nil { field.stringValue = query }
    }

    func makeCoordinator() -> Coordinator { Coordinator(self) }

    final class Coordinator: NSObject, NSTextFieldDelegate {
        var owner: RosterField
        init(_ owner: RosterField) { self.owner = owner }

        func controlTextDidChange(_ notification: Notification) {
            if let field = notification.object as? NSTextField { owner.query = field.stringValue }
        }
        func control(_ control: NSControl, textView: NSTextView, doCommandBy command: Selector) -> Bool {
            guard !textView.hasMarkedText() else { return false }
            switch command {
            case #selector(NSResponder.moveDown(_:)): owner.move(1)
            case #selector(NSResponder.moveUp(_:)): owner.move(-1)
            case #selector(NSResponder.insertNewline(_:)): owner.submit()
            case #selector(NSResponder.cancelOperation(_:)): owner.cancel()
            default: return false
            }
            return true
        }
    }
}

enum ComposerKeys {
    /// How long a newly shown stop control ignores clicks, so a double click on Send cannot stop the turn.
    static let stopGuard = Duration.milliseconds(500)
    /// An input method that is still choosing characters owns the Return key.
    @MainActor static func composing() -> Bool {
        (NSApp.keyWindow?.firstResponder as? NSTextView)?.hasMarkedText() == true
    }
}

/// How far the last row of the timeline sits below the visible bottom edge, in points.
private struct TimelineBottomKey: PreferenceKey {
    static let defaultValue: CGFloat = 0
    static func reduce(value: inout CGFloat, nextValue: () -> CGFloat) { value = nextValue() }
}

private struct OutgoingLayout: Layout {
    let column: CGFloat
    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard let body = subviews.first else { return .zero }
        let width = ChatMessage.width(column: column, measured: body.sizeThatFits(.unspecified).width)
        return CGSize(width: width, height: body.sizeThatFits(.init(width: max(0, width - 32), height: nil)).height + 20)
    }
    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        subviews.first?.place(at: .init(x: bounds.minX + 16, y: bounds.minY + 10),
                              proposal: .init(width: max(0, bounds.width - 32), height: nil))
    }
}

extension ChatBanner {
    var tone: ChatTone {
        switch self {
        case .offline, .missing: .failure
        case .interrupted, .lease, .inbox: .warning
        }
    }
}

/// The selected conversation has one place for its current state. Historical outcomes still
/// belong to their own replies, and input feedback can still explain a separate draft problem.
@MainActor struct ChatSessionPresentation {
    enum Input: Equatable { case hidden, editable, ended, readOnly }

    let input: Input
    let banner: ChatBanner?
    let fallbackPhase: ChatTurnPhase?
    let announcement: String?
    let sendReason: String?
    let placeholder: String
    private let obscuresLivePhase: Bool
    private let latestTurn: ConversationModel.TurnKey?

    init(_ model: ConversationModel) {
        let session = model.selectedSession
        let pageBanner = model.chatBanner
        let turn = model.turns.last(where: { $0.sessionID == session?.id })
        banner = pageBanner
        latestTurn = turn?.key
        if session == nil { input = .hidden }
        else if session?.state == "ended" { input = .ended }
        else if !model.canType { input = .readOnly }
        else { input = .editable }

        let obscured = pageBanner == .offline || pageBanner == .interrupted || pageBanner == .lease
            || input == .ended || input == .readOnly
        obscuresLivePhase = obscured
        let sessionState = session?.state
        let activeTurn = model.activeTurn
        let showsSessionPhase = !obscuresLivePhase
            && (sessionState == "starting" || (sessionState == "busy" && activeTurn == nil))
        fallbackPhase = showsSessionPhase ? sessionState.flatMap { ChatTurnPhase(state: $0) } : nil
        let phaseFromTurn = turn.flatMap {
            Self.turnPhase(state: $0.state, elapsed: nil, isCurrent: true, obscured: obscured)
        }
        announcement = phaseFromTurn?.text ?? fallbackPhase?.text
        if let issue = model.pictureIssue ?? model.pictureBlock ?? model.restartIssueNotice {
            sendReason = issue
        } else if obscuresLivePhase || fallbackPhase != nil || activeTurn != nil
                    || (model.retrySendAvailable && model.currentEchoes.contains { [.sending, .sendUnconfirmed].contains($0.phase) }) {
            sendReason = nil
        } else {
            sendReason = model.sendBlockedReason
        }
        let bot = model.selectedBot.map { DisplayText.clean($0.name) }
        placeholder = bot.map { "发消息给\($0)…" } ?? "发消息…"
    }

    func phase(for turn: ConversationModel.Turn, elapsed: String?) -> ChatTurnPhase? {
        Self.turnPhase(state: turn.state, elapsed: elapsed, isCurrent: turn.key == latestTurn, obscured: obscuresLivePhase)
    }

    func showsCursor(for turn: ConversationModel.Turn) -> Bool {
        turn.state == "running" && turn.key == latestTurn && !obscuresLivePhase
    }

    private static func turnPhase(state: String, elapsed: String?, isCurrent: Bool, obscured: Bool) -> ChatTurnPhase? {
        if isCurrent && obscured && (ChatTurnPhase.isLive(state) || state == "unknown" || state == "ended") {
            return nil
        }
        return ChatTurnPhase(state: state, elapsed: elapsed)
    }
}

struct ChatTurnPhase: Equatable {
    let text: String
    let symbol: String?
    let progressing: Bool
    var failure: Bool { symbol == "xmark.circle" }

    init?(state: String, elapsed: String? = nil) {
        guard let label = ChatMessage.phase(state, elapsed: elapsed) else { return nil }
        text = state == "cancel_pending" ? label.replacingOccurrences(of: "正在停止", with: Self.stopping) : label
        progressing = Self.isLive(state)
        symbol = switch state {
        case "interrupted": "stop.circle"
        case "failed": "xmark.circle"
        case "ended": "checkmark.circle"
        case "unknown": "questionmark.circle"
        default: nil
        }
    }

    static let stopping = "正在停止…"

    static func isLive(_ state: String) -> Bool {
        ["starting", "busy", "running", "cancel_pending"].contains(state)
    }
}

extension ConversationModel {
    /// Request focus only if this action selected a new session for the same employee.
    @MainActor func startChat(focus: Binding<String?>) async {
        let bot = selectedBotID
        let knownSessions = Set(sessionChoices.map(\.id))
        await startSession()
        if selectedBotID == bot, let id = selectedSessionID, !knownSessions.contains(id) {
            focus.wrappedValue = id
        }
    }
}

struct ConversationView: View {
    let model: ConversationModel
    @State private var confirmResume = false
    @State private var decisionCardHeight: CGFloat?
    var elapsed: (ConversationModel.Turn) -> String? = { _ in nil }
    var focusSession: Binding<String?> = .constant(nil)
    #if DEBUG
    var measureComposer: ((CGSize) -> Void)?
    #endif
    @State private var armedStop: String?
    @State private var emphasis = 0
    @State private var editing = false
    private var dark: Bool { scheme == .dark }
    @State private var follow = TimelineFollow()
    @Environment(\.colorScheme) private var scheme
    private static let scrollSpace = "conversation-timeline"
    /// New content is in the timeline: follow it only when the reader was at the bottom or has just
    /// sent a message themselves; otherwise 「↓ 新消息」 takes over.
    private func arrived(_ proxy: ScrollViewProxy, ownMessage: Bool) {
        var next = follow
        guard next.contentArrived(ownMessage: ownMessage) else {
            // 「↓ 新消息」淡入；别的都不动。
            if next != follow { follow = next }
            return
        }
        if next != follow { follow = next }
        proxy.scrollTo("conversation-bottom", anchor: .bottom)
    }
    private static let caretImage = NSImage(size: NSSize(width: 2, height: 15), flipped: false) { rect in
        NSColor.black.setFill()
        NSBezierPath(rect: rect).fill()
        return true
    }

    static func cursorText(_ text: String) -> String {
        guard let end = text.lastIndex(where: { !$0.isWhitespace }) else { return "" }
        return String(text[...end])
    }

    @ViewBuilder private func messageBody(_ row: ConversationModel.History, width: CGFloat, streaming: Bool) -> some View {
        if row.failedBody != nil {
            HStack {
                StatusLabel(ChatStatus(.failure, "这条消息没读出来"))
                Button("重新读取") { Task { await model.retryHistoryBody(row.id) } }
                    .accessibilityIdentifier("conversation-retry-body-\(row.id)")
            }.font(.system(size: Metrics.chatNote)).buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .transition(Motion.appear)
        } else if streaming {
            (Text(verbatim: Self.cursorText(DisplayText.literal(row.text))) +
                Text(Image(nsImage: Self.caretImage).renderingMode(.template))
                    .foregroundColor(ChatPalette.ink(.mute, dark: dark)))
                .textSelection(.enabled)
        } else if let document = row.richText {
            RichReply(document: document, source: row.text, width: width, dark: dark)
        } else {
            PlainExternalText(value: row.text)
        }
    }

    @ViewBuilder private func outgoingPictures(_ row: ConversationModel.History, echo: ConversationModel.Echo?, width: CGFloat) -> some View {
        let size = min(220, max(1, (width * 0.72 - 9) / 2))
        let columns = [GridItem(.fixed(size), spacing: 9), GridItem(.fixed(size))]
        if let refs = row.source?.message.images ?? echo?.imageRefs,
           let session = row.source?.session_id ?? echo?.sessionID, !refs.isEmpty {
            LazyVGrid(columns: Array(columns.prefix(refs.count)), spacing: 9) {
                ForEach(refs) { ref in
                    HistoryPicture(client: model.client, session: session, ref: ref, size: size)
                        .id(session + ref.id)
                }
            }.frame(width: refs.count == 1 ? size : size * 2 + 9)
        } else if let originals = model.originals[row.id] {
            LazyVGrid(columns: Array(columns.prefix(originals.count)), spacing: 9) {
                ForEach(originals) { PicturePreview(picture: $0, size: size) }
            }.frame(width: originals.count == 1 ? size : size * 2 + 9)
        }
    }

    private func bubble(_ row: ConversationModel.History, width: CGFloat, delivery: ConversationMotion.Message? = nil,
                        streaming: Bool = false) -> some View {
        let shape = UnevenRoundedRectangle(topLeadingRadius: 20, bottomLeadingRadius: 20,
                                           bottomTrailingRadius: 6, topTrailingRadius: 20)
        return VStack(spacing: 12) {
            if let date = row.dayStart {
                Text(SessionDate.label(date)).monospacedDigit().font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark)).frame(maxWidth: .infinity)
            }
            Group {
                if row.outgoing {
                    VStack(alignment: .trailing, spacing: 9) {
                        outgoingPictures(row, echo: delivery?.echo, width: width)
                            .opacity(delivery?.isFaint == true ? 0.55 : 1)
                        if !row.text.isEmpty || row.failedBody != nil {
                            OutgoingLayout(column: width) { messageBody(row, width: width, streaming: false) }
                                .background {
                                    if let row = delivery {
                                        shape.fill(ChatPalette.surface(.bubble, dark: dark))
                                            .opacity(row.isFaint ? 0.55 : 1)
                                            .animation(Motion.animation(.micro), value: row.isFaint)
                                    }
                                }
                                .overlay {
                                    if delivery?.echo?.phase == .sendUnconfirmed { shape.stroke(ShellPalette.warningText(dark), style: StrokeStyle(lineWidth: 1, dash: [4, 4])) }
                                }
                        }
                    }
                } else {
                    messageBody(row, width: width, streaming: streaming).lineSpacing(5).fixedSize(horizontal: false, vertical: true)
                }
            }.frame(maxWidth: .infinity, alignment: row.outgoing ? .trailing : .leading)
        }
        .font(.system(size: Metrics.chatBody)).foregroundStyle(ChatPalette.ink(.primary, dark: dark))
        .animation(Motion.animation(.standard), value: row.failedBody != nil)
    }

    private func messageRow(_ row: ConversationMotion.Message, width: CGFloat) -> some View {
        VStack(alignment: .trailing, spacing: Space.xs) {
            bubble(row.body, width: width, delivery: row)
            if let status = model.pictureDelivery(row.body), let line = ChatInput.deliveryLine(status) {
                HStack {
                    Text(verbatim: line).fixedSize(horizontal: false, vertical: true)
                    if model.showsPictureRetry(row.body) {
                        Button("再试一次") { Task { await model.retryPictures(row.body) } }
                            .disabled(!model.canSend || row.body.failedBody != nil)
                    } else if status.state == .unconfirmed {
                        Button("核对送达") { Task { await model.verifyPictures(row.body) } }
                    }
                }
                .font(.system(size: Metrics.chatNote)).foregroundStyle(ShellPalette.warningText(dark))
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
            }
            if let echo = row.echo, let line = row.line {
                HStack(spacing: Space.xs) {
                    switch echo.phase {
                    case .failed:
                        StatusLabel(ChatStatus(.failure, line))
                        Button("再试一次") { Task { await model.retryEcho(echo.id) } }.disabled(!model.canSend)
                    case .sendUnconfirmed:
                        StatusLabel(ChatStatus(.warning, "送达未确认"))
                        if !echo.text.isEmpty {
                            Button("复制原文") {
                                model.copyUnconfirmed(echo.id) { text in
                                    NSPasteboard.general.clearContents()
                                    NSPasteboard.general.setString(text, forType: .string)
                                }
                            }
                        }
                        Button("核对送达") { Task { await model.verifyDelivery(echo.id) } }
                            .disabled(model.busy || model.connection != .connected)
                        Button("再试一次") { Task { await model.retrySend(echo.id) } }
                            .disabled(model.busy || model.connection != .connected || model.isReadOnly)
                    default: Text(line)
                    }
                }
                .font(.system(size: Metrics.chatCaption))
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
            }
        }.frame(maxWidth: .infinity, alignment: .trailing)
            .accessibilityIdentifier(row.echo == nil ? "" : "conversation-echo-\(row.id)")
    }
    private func toolRow(_ tool: ToolActivity) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            HStack(spacing: Space.xs) {
                Text(verbatim: tool.title).lineLimit(1)
                Spacer(minLength: Space.xs)
                switch tool.outcomeKind {
                case .completed: StatusLabel(ChatStatus(.success, tool.status)).transition(Motion.fade)
                case .failed: StatusLabel(ChatStatus(.failure, tool.status)).transition(Motion.fade)
                case nil: Text(tool.status)
                }
            }.animation(Motion.animation(.standard), value: tool.outcomeKind)
            if !tool.result.isEmpty {
                Text(verbatim: tool.result)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
        .transition(Motion.fade)
    }

    @ViewBuilder private func toolSteps(_ turn: ConversationModel.Turn, formattedDuration: String? = nil) -> some View {
        let steps = TurnSteps(turn.tools, formattedDuration: formattedDuration)
        Group {
            if let title = steps.title {
                DisclosureGroup {
                    VStack(alignment: .leading, spacing: Space.xs) {
                        ForEach(turn.tools, id: \.eventID) { tool in
                            toolRow(tool)
                        }
                    }
                    .padding(.leading, Space.s)
                    .padding(.vertical, Space.xs)
                    .overlay(alignment: .leading) {
                        Rectangle().fill(ChatPalette.line(dark)).frame(width: 1)
                            .accessibilityHidden(true)
                    }
                    .animation(Motion.animation(.standard), value: turn.tools.map(\.eventID))
                } label: {
                    HStack(spacing: Space.xs) {
                        Image(systemName: "list.bullet").accessibilityHidden(true)
                        Text(verbatim: title)
                        if let status = steps.status { Text(verbatim: "· " + status) }
                        if let duration = steps.duration { Text(verbatim: "· " + duration).monospacedDigit() }
                    }
                    .lineLimit(1)
                }
                .id(turn.key)
            } else if let duration = steps.duration {
                Text(verbatim: duration).monospacedDigit()
            }
        }
        .font(.system(size: Metrics.chatCaption))
        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
    }
    /// One row of the timeline. What arrives later fades in; the block it belongs to decides
    /// whether an arrival is animated at all (see `ConversationMotion.Block`).
    @ViewBuilder private func timelineRow(_ item: ConversationRow, drawnByTurns: [String: [ConversationModel.History]],
                                          drawn: Set<String>, width: CGFloat, presentation: ChatSessionPresentation) -> some View {
        // 回声和它落库后的消息走同一个分支、同一个气泡视图：转正那一下只是由淡变实，不重建（B2）。
        if let own = ConversationMotion.Message.own(of: item, drawn: drawn) {
            // 这一行带测试 id（回声期间是 conversation-echo-<mid>）：进时淡入，退场即时。
            messageRow(own, width: width).transition(Motion.appear)
        } else {
            switch item {
            case .message(let row):
                if !drawn.contains(row.id) {
                    messageRow(.stored(row), width: width).transition(Motion.fade)
                }
            case .echo:
                EmptyView()
            case .gap(let gap):
                Text("有些新消息可能还没显示").font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark)).lineLimit(1)
                    .accessibilityIdentifier("conversation-stream-gap-\(gap.cursor.seq)")
                    .transition(Motion.appear)
            case .turn(let turn):
                VStack(alignment: .leading, spacing: Space.xs) {
                    toolSteps(turn)
                    if let phase = presentation.phase(for: turn, elapsed: elapsed(turn)) {
                        phaseLine(phase, reason: turn.displayedFailureReason)
                    }
                    // The turn owns this reply from the first chunk through history handoff.
                    ForEach(drawnByTurns[turn.id].map { ConversationMotion.storedReplies($0, of: turn) }
                            ?? ConversationMotion.streamedReply(of: turn, inHistory: model.outputIsInHistory(turn))) { reply in
                        bubble(reply.message, width: width, streaming: presentation.showsCursor(for: turn))
                            .transition(Motion.still)
                    }
                }
            }
        }
    }

    private func phaseLine(_ phase: ChatTurnPhase, reason: String? = nil) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            HStack(spacing: Space.xs) {
                if phase.progressing { progressMark }
                else if let symbol = phase.symbol {
                    Image(systemName: symbol).font(.system(size: 15)).accessibilityHidden(true)
                }
                Text(phase.text)
                    .contentTransition(Motion.content(.text))
                    .animation(Motion.animation(.micro), value: phase.text)
            }
            if let reason { Text(verbatim: reason).fixedSize(horizontal: false, vertical: true) }
        }
        .font(.system(size: Metrics.chatNote))
        .foregroundStyle(phase.failure ? ChatTone.failure.text(dark: dark) : ChatPalette.ink(.secondary, dark: dark))
        .transition(Motion.fade)
    }

    @ViewBuilder private var progressMark: some View {
        if Motion.reduced {
            Image(systemName: "clock").font(.system(size: 15)).accessibilityHidden(true)
        } else {
            ProgressView().controlSize(.small).accessibilityHidden(true)
        }
    }

    @ViewBuilder private func actions(_ presentation: ChatSessionPresentation) -> some View {
        if let turn = model.activeTurn, ["running", "cancel_pending"].contains(turn.state) {
            let key = turn.sessionID + "-" + turn.id
            let stopping = turn.state == "cancel_pending"
            Button {
                guard armedStop == key, model.activeTurn?.id == turn.id, model.selectedSessionID == turn.sessionID else { return }
                Task {
                    guard model.selectedSessionID == turn.sessionID, model.activeTurn?.id == turn.id else { return }
                    await model.interrupt()
                }
            } label: {
                Label(stopping ? ChatTurnPhase.stopping : "停止", systemImage: "stop.fill")
                    .contentTransition(Motion.content(.text))
                    .animation(Motion.animation(.micro), value: stopping)
            }
            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
            .keyboardShortcut(".", modifiers: .command)
            .help("停止回答 (⌘.)")
            .disabled(stopping || model.busy || model.retryInterruptAvailable || model.isReadOnly || armedStop != key || model.connection != .connected)
            .accessibilityIdentifier("conversation-stop-\(turn.sessionID)-\(turn.id)")
            .task(id: key) {
                armedStop = nil
                let start = ContinuousClock.now
                try? await Task.sleep(for: ComposerKeys.stopGuard)
                if !Task.isCancelled, ChatInput.canStop(state: turn.state, elapsed: start.duration(to: .now)) { armedStop = key }
            }
            .onDisappear { if armedStop == key { armedStop = nil } }
        }
        let enabled = inputAction() == .send
        Button { submitDraft() } label: {
            Image(systemName: "arrow.up").font(.system(size: 16, weight: .semibold))
        }
        .buttonStyle(ChatPrimaryButtonStyle(icon: true))
        .help(presentation.sendReason ?? "发送").accessibilityLabel("发送")
        .disabled(!enabled).accessibilityIdentifier("conversation-send")
    }

    private func inputAction(marked: Bool = false, shift: Bool = false) -> ChatInput.Action {
        ChatInput.action(marked: marked, shift: shift, text: model.draft, hasImages: !model.draftPictures.isEmpty, writable: model.canType, canSend: model.canSend)
    }

    private func submitDraft() {
        let editor = model.editorID, version = model.draftVersion
        Task {
            guard model.editorID == editor, model.draftVersion == version else { return }
            await model.send()
        }
    }

    var body: some View {
        GeometryReader { geometry in
            content(size: geometry.size)
        }
    }

    private func noticeLine<Trailing: View>(_ status: ChatStatus, @ViewBuilder action: () -> Trailing) -> some View {
        HStack(spacing: Space.s) {
            StatusLabel(status).fixedSize(horizontal: false, vertical: true)
            Spacer(minLength: 0)
            action().fixedSize()
        }
    }

    @ViewBuilder private func notices(_ banner: ChatBanner) -> some View {
        switch banner {
        case .offline:
            noticeLine(ChatStatus(banner.tone, model.connection.displayText ?? "正在重连")) {
                Button("检查连接") { Task { await model.checkConnection() } }.disabled(model.probing)
            }
        case .interrupted:
            noticeLine(ChatStatus(banner.tone, "上次对话中断，最后一轮可能没完成")) {
                if model.retryResumeAvailable {
                    Button("再试一次") { Task { await model.retryResume() } }.disabled(model.busy)
                } else {
                    Button("接着聊") { confirmResume = true }.disabled(model.busy)
                        .accessibilityIdentifier("conversation-resume")
                }
            }
        case .lease:
            noticeLine(ChatStatus(banner.tone, model.leaseStatus ?? "这段对话只能查看")) {
                Button("重新检查") { if let id = model.selectedSessionID { Task { await model.checkLease(id) } } }
            }
        case .inbox:
            VStack(alignment: .leading, spacing: Space.xs) {
                if model.canResumeInbox {
                    noticeLine(ChatStatus(banner.tone, "服务重启前，有消息还没送给\(DisplayText.clean(model.selectedBot?.name ?? "主管"))")) {
                        Button(model.retryInboxResumeAvailable ? "再试一次" : "继续送") {
                            Task { await model.resumeInbox() }
                        }.disabled(model.busy || model.inboxChecking)
                            .accessibilityIdentifier("conversation-resume-inbox")
                    }
                }
                if let feedback = model.inboxFeedback, model.inboxRecoveryConfirmation == nil {
                    noticeLine(ChatStatus(banner.tone, feedback)) {
                        if model.canRefreshInboxRecovery {
                            Button("重新读取") { Task { await model.refreshInboxRecovery() } }
                                .disabled(model.busy || model.inboxChecking)
                                .accessibilityIdentifier("conversation-retry-inbox-status")
                        }
                    }
                } else if model.inboxChecking {
                    HStack(spacing: Space.xs) { progressMark; Text("正在检查…") }
                }
            }
            .accessibilityIdentifier("conversation-inbox-recovery")
        case .missing:
            noticeLine(ChatStatus(banner.tone, "有 \(model.unreadableMessages) 条消息没读出来")) {
                Button("重新读取") { Task { await model.rereadUnreadableMessages() } }
                    .accessibilityIdentifier("conversation-history-reread")
            }
            .accessibilityIdentifier("conversation-history-failures")
        }
    }

    private func banner(width: CGFloat, presentation: ChatSessionPresentation) -> some View {
        VStack(spacing: 0) {
            if let banner = presentation.banner {
                notices(banner)
                    .font(.system(size: Metrics.chatNote)).buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    .padding(.vertical, 10)
                    .frame(width: ChatLayout.readingWidth(width))
                    .frame(maxWidth: .infinity)
                    .background(banner.tone.hint(dark: dark) ?? .clear)
                    .transition(Motion.banner(.top))
            }
        }
        .clipped()
        .motionPresence(presentation.banner != nil)
    }

    private func startButton(_ title: String) -> some View {
        let starting = model.busy && model.retryStartAvailable
        return Button {
            Task { await model.startChat(focus: focusSession) }
        } label: {
            HStack(spacing: Space.xs) {
                if starting { progressMark }
                Text(starting ? "正在开始…" : title)
            }
        }
        .disabled(model.busy || model.connection != .connected)
        .accessibilityIdentifier("conversation-start")
    }

    private func timelineRows(readingWidth: CGFloat, height: CGFloat, presentation: ChatSessionPresentation) -> some View {
        VStack(spacing: 0) {
            VStack(alignment: .leading, spacing: Space.m) {
                let page = model.chatPage
                if page == .empty || page == .unopened, let bot = model.selectedBot {
                    VStack(spacing: 12) {
                        BotAvatar(style: BotAvatarStyle.resolve(id: bot.id, type: bot.type, avatar: bot.avatar, dark: dark), size: 52)
                        Text(DisplayText.clean(bot.name)).font(.title3.bold())
                        let brief = DisplayText.clean(bot.brief)
                        if !brief.isEmpty { Text(brief).multilineTextAlignment(.center) }
                        if page == .empty {
                            Text("发条消息开始聊")
                        } else if model.startTitle != nil || (model.busy && model.retryStartAvailable) {
                            startButton("开始对话").buttonStyle(ChatPrimaryButtonStyle())
                        }
                    }.foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .frame(maxWidth: .infinity, minHeight: max(0, height - 90))
                } else if page == .failed {
                    VStack(spacing: 12) {
                        StatusLabel(ChatStatus(.failure, "对话历史读取失败"))
                        Button("重新读取") { Task { await model.retryHistory() } }
                            .buttonStyle(ChatSecondaryButtonStyle())
                    }.frame(maxWidth: .infinity, minHeight: max(0, height - 90))
                }
                // 换了对象：模型已等过 300ms，这里只管字样的停留，位置固定。
                LoadingSlot(owner: model.selectedSessionID, waited: model.timelineReading == .reading) {
                    Text("正在读取…").font(.system(size: 12)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                        .accessibilityIdentifier("conversation-reading")
                }
                // 换对话就是换对象：槽随对话换身份，新对话从空槽开始，不沿用上一个对话的停留。
                .id(model.selectedSessionID)
                let drawnByTurns = model.repliesDrawnByTurns
                let drawn = Set(drawnByTurns.values.joined().map(\.id))
                // 整块换身份：换对话、或它的读取刚落定，整批历史一次出现，不逐行入场；旧对话的内容即时消失。
                // 行动画留在块身份内，只作用于同一块里的增减，不给换块那一次更新注入动画。
                ConversationMotion.testProbe(VStack(alignment: .leading, spacing: Space.l) {
                    ForEach(model.timeline, id: \.viewID) { item in
                        timelineRow(item, drawnByTurns: drawnByTurns, drawn: drawn, width: readingWidth, presentation: presentation)
                    }
                })
                .animation(Motion.animation(.standard), value: model.timeline.map(\.viewID))
                .id(ConversationMotion.Block.of(sessionID: model.selectedSessionID, reading: model.timelineReading))
                if presentation.input == .ended { endedSession }
            }
            .frame(width: readingWidth, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .center)
            .padding(.top, Space.l)
            .padding(.bottom, Metrics.chatTimelineBottom)
            Color.clear.frame(height: 1).id("conversation-bottom")
                .background(GeometryReader { marker in
                    Color.clear.preference(key: TimelineBottomKey.self, value: marker.frame(in: .named(Self.scrollSpace)).maxY - height)
                })
        }
        .background { OverlayScrollers().accessibilityHidden(true) }
    }

    private var endedSession: some View {
        VStack(spacing: Space.xs) {
            HStack(spacing: Space.s) {
                Hairline().frame(maxWidth: .infinity)
                Text("这段对话已结束").font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                Hairline().frame(maxWidth: .infinity)
            }
            if model.startTitle != nil || (model.busy && model.retryStartAvailable) {
                startButton("新开对话").buttonStyle(ChatSecondaryButtonStyle())
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("conversation-ended")
    }

    private func timeline(_ presentation: ChatSessionPresentation) -> some View {
        GeometryReader { geometry in
            ScrollViewReader { proxy in
                scrollingTimeline(proxy, size: geometry.size, presentation: presentation).id(model.selectedSessionID)
            }
        }
    }

    private func scrollingTimeline(_ proxy: ScrollViewProxy, size: CGSize, presentation: ChatSessionPresentation) -> some View {
        ScrollView {
            timelineRows(readingWidth: ChatLayout.readingWidth(size.width), height: size.height, presentation: presentation)
        }
        .scrollIndicators(.automatic)
        // 回到对话时（视图是新建的）一开始就在最新处，不从上往下滚。
        .defaultScrollAnchor(.bottom, for: .initialOffset)
        .measuresStream(ConversationMotion.isStreaming(model.currentTurns))
        .coordinateSpace(name: Self.scrollSpace)
        .onPreferenceChange(TimelineBottomKey.self) { distance in
            var next = follow
            next.moved(distance: distance)
            if next != follow { follow = next }
        }
        // 只在本来就在底部、或自己刚发了消息时跟到底；不在底部只出「↓ 新消息」。
        .onChange(of: model.timeline.map(\.viewID)) { old, new in
            let added = Set(new).subtracting(old)
            guard !added.isEmpty else { return }
            arrived(proxy, ownMessage: model.currentEchoes.contains { added.contains("msg-" + $0.id) })
        }
        .onChange(of: model.currentTurns.map(\.text)) { old, new in
            if old.count == new.count, new != old { arrived(proxy, ownMessage: false) }
        }
        // 换一个对话：读完直接落在底部，不从顶部滚下来。
        .onChange(of: model.timelineReading) { _, reading in
            guard reading == .none else { return }
            var next = follow
            next.landed()
            if next != follow { follow = next }
            proxy.scrollTo("conversation-bottom", anchor: .bottom)
        }
        .overlay(alignment: .bottom) {
            VStack {
                if follow.hasNewBelow {
                    Button {
                        var next = follow
                        next.landed()
                        // 点它才带动画滚到底；减少动态时直接定位。
                        withAnimation(Motion.scroll) {
                            follow = next
                            proxy.scrollTo("conversation-bottom", anchor: .bottom)
                        }
                    } label: {
                        Label("有新消息", systemImage: "arrow.down")
                    }
                    .buttonStyle(ChatSecondaryButtonStyle(capsule: true))
                    .accessibilityIdentifier("conversation-new-messages")
                    .padding(.bottom, Space.xxs)
                    .transition(Motion.appear)
                }
            }
            .motionPresence(follow.hasNewBelow, tier: .micro)
        }
    }

    private func footer(width: CGFloat, presentation: ChatSessionPresentation) -> some View {
        let canRetryStop = model.retryInterruptAvailable && !model.busy
        return VStack(alignment: .leading, spacing: Space.xs) {
            if let phase = presentation.fallbackPhase {
                phaseLine(phase).padding(.bottom, Space.xs)
            }
            if model.historyRead == .failed && model.chatPage == .messages {
                noticeLine(ChatStatus(.failure, "对话历史读取失败")) {
                    Button("重新读取对话历史") { Task { await model.retryHistory() } }
                }
            }
            if let message = model.chatFooter {
                if message == "正在重新查这一轮的状态…" {
                    HStack(spacing: Space.xs) { progressMark; Text(message) }
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                } else {
                    noticeLine(ChatStatus(.failure, message)) {
                        if model.retryStartAvailable {
                            Button("再试一次") { Task { await model.startChat(focus: focusSession) } }
                                .disabled(model.busy || model.connection != .connected)
                                .accessibilityIdentifier("conversation-retry-start")
                        } else if canRetryStop {
                            retryStop
                        }
                    }
                }
            } else if canRetryStop {
                retryStop
            }
            if presentation.input == .readOnly && presentation.banner != .lease {
                StatusLabel(ChatStatus(.warning, "这段对话只能查看")).padding(.bottom, Space.xs)
            }
        }
        .font(.system(size: Metrics.chatNote))
        .buttonStyle(ChatSecondaryButtonStyle(compact: true))
        .frame(width: ChatLayout.readingWidth(width), alignment: .leading)
    }

    private var retryStop: some View {
        Button("再试一次") { Task { await model.retryInterrupt() } }
            .disabled(model.busy || model.connection != .connected)
    }

    private func pickPictures() {
        let editor = model.editorID
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.png, .jpeg]
        panel.allowsMultipleSelection = true
        panel.canChooseDirectories = false
        panel.begin { response in
            guard response == .OK, model.editorID == editor else { return }
            model.addPictures(panel.urls.map(PictureSource.file))
        }
    }

    @ViewBuilder private func imageDraft(width: CGFloat) -> some View {
        if !model.draftPictures.isEmpty {
            HStack(spacing: 10) {
                ForEach(Array(model.draftPictures.enumerated()), id: \.element.id) { index, picture in
                    PicturePreview(picture: picture, size: max(1, min(width <= 540 ? 80 : 105, (ChatLayout.readingWidth(width) - 66) / 4)))
                        .overlay(alignment: .topTrailing) {
                            Button { model.removePicture(picture.id) } label: {
                                Image(systemName: "xmark").font(.system(size: 12, weight: .medium))
                                    .frame(width: 24, height: 24).foregroundStyle(.white).background(.black.opacity(0.8), in: Circle())
                            }
                            .buttonStyle(.plain).focusable(interactions: .activate).accessibilityLabel("移除第 \(index + 1) 张图片")
                            .disabled(model.pictureAccessIssue != nil).offset(x: 5, y: -5)
                        }
                }
            }
        }
    }

    private func composer(width: CGFloat, presentation: ChatSessionPresentation) -> some View {
        let shape = RoundedRectangle(cornerRadius: Metrics.chatComposerRadius, style: .continuous)
        return VStack(alignment: .leading, spacing: Space.xs) {
            imageDraft(width: width)
            PictureEditor(model: model, editing: $editing, focusSession: focusSession) {
                switch inputAction() {
                case .send: submitDraft()
                case .explain:
                    if presentation.sendReason != nil { emphasis += 1 }
                case .ignore, .native: break
                }
            }
            .id(model.editorID)
            .frame(maxWidth: .infinity)
            .accessibilityIdentifier("conversation-input")
            .overlay(alignment: .topLeading) {
                if model.draft.isEmpty {
                    Text(presentation.placeholder)
                        .font(.system(size: Metrics.chatBody))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                        .padding(.horizontal, Metrics.chatEditorInsetX)
                        .padding(.top, Metrics.chatEditorInsetY)
                        .allowsHitTesting(false)
                        .accessibilityHidden(true)
                }
            }
            HStack(spacing: Space.xs) {
                Button(action: pickPictures) {
                    Image(systemName: "plus").frame(width: 30, height: 30)
                        .background(ChatPalette.surface(.hover, dark: dark), in: Circle())
                }
                .buttonStyle(ChatButtonStyle(radius: 15))
                .accessibilityLabel("添加图片").help("添加图片")
                .disabled(model.pictureAccessIssue != nil)

                if let reason = presentation.sendReason {
                    Text(reason).font(.system(size: Metrics.chatCaption)).fixedSize(horizontal: false, vertical: true)
                        .foregroundStyle(emphasis > 0 || model.pictureIssue != nil || model.pictureBlock != nil ? ShellPalette.warningText(dark) : ChatPalette.ink(.secondary, dark: dark))
                        .bold(emphasis > 0).accessibilityIdentifier("conversation-send-reason")
                        .task(id: emphasis) {
                            guard emphasis > 0 else { return }
                            try? await Task.sleep(for: .seconds(1))
                            if !Task.isCancelled { emphasis = 0 }
                        }
                    if model.canRetryPictureCapability {
                        if let failure = model.pictureCapabilityFailure {
                            Text("看图能力没读到：\(failure)").font(.system(size: Metrics.chatNote))
                                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        }
                        Button("重新确认看图") { Task { await model.retryPictureCapability() } }
                            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                            .accessibilityIdentifier("conversation-picture-capability-retry")
                    }
                    if model.restartIssueNotice != nil {
                        Button("不再提示") { model.dismissRestartIssue() }
                            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                            .accessibilityIdentifier("conversation-restart-dismiss")
                    }
                } else if model.canSend {
                    Text("回车发送 · Shift+回车换行")
                        .font(.system(size: Metrics.chatCaption))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                        .lineLimit(1)
                }
                Spacer(minLength: 0)
                actions(presentation)
            }
        }
        .padding(.leading, Space.m).padding(.trailing, Space.s)
        .padding(.top, Metrics.chatComposerTop).padding(.bottom, Metrics.chatComposerBottom)
        .frame(width: ChatLayout.readingWidth(width))
        .background(ChatPalette.composer(dark), in: shape)
        .overlay {
            shape.strokeBorder(ChatPalette.composerEdge(focused: editing, dark: dark))
                .animation(Motion.animation(.micro), value: editing)
                .allowsHitTesting(false)
        }
        .shadow(color: .black.opacity(dark ? 0.14 : 0.07), radius: 8, y: 2)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("conversation-composer")
        #if DEBUG
        .onGeometryChange(for: CGSize.self) { $0.size } action: { measureComposer?($0) }
        #endif
        .padding(.top, Space.xs).padding(.bottom, Space.l)
    }

    private func decisionDrawer(_ decision: AnpaiAPI.Decision, size: CGSize) -> some View {
        let height = min(size.height * 0.5, decisionCardHeight ?? size.height * 0.5)
        return ScrollView {
            DecisionCard(model: model, decision: decision, inChat: true)
                .id(decision.id)
                .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { decisionCardHeight = $0 }
        }
        .frame(width: ChatLayout.readingWidth(size.width), height: height)
        .padding(.top, Space.xs)
        .accessibilityIdentifier("conversation-expanded-decision")
    }

    private func content(size: CGSize) -> some View {
        let width = size.width
        let presentation = ChatSessionPresentation(model)
        return VStack(spacing: 0) {
            banner(width: width, presentation: presentation)
            if let confirmation = model.inboxRecoveryConfirmation {
                StatusLabel(ChatStatus(.success, confirmation))
                    .font(.system(size: Metrics.chatNote))
                    .padding(.vertical, Space.xs)
                    .accessibilityIdentifier("conversation-inbox-recovered")
            }
            timeline(presentation)
            footer(width: width, presentation: presentation)
            if let decision = model.expandedDecision { decisionDrawer(decision, size: size) }
            if presentation.input == .editable {
                composer(width: width, presentation: presentation)
                    .task(id: model.editorID) { await model.refreshPictures() }
                    .onChange(of: model.selectedSession?.state) { Task { await model.refreshPictures() } }
            }
        }
        .onChange(of: model.selectedSessionID) { _, id in
            confirmResume = false
            emphasis = 0
            follow = TimelineFollow()
            if focusSession.wrappedValue != id { focusSession.wrappedValue = nil }
        }
        .onChange(of: model.editorID) { _, _ in editing = false }
        .onChange(of: presentation.announcement) { _, phase in
            if let phase { AccessibilityNotification.Announcement(phase).post() }
        }
        .confirmationDialog("接着上次的对话聊？", isPresented: $confirmResume) {
            Button("接着聊") { Task { await model.resume() } }
                .accessibilityIdentifier("conversation-confirm-resume")
            Button("取消", role: .cancel) { }
        } message: {
            Text("终端里也开着这段对话的话，先关掉。不想接着上次聊，可以直接新开对话。")
        }
    }
}

struct DecisionsView: View {
    let model: ConversationModel
    @State private var tab = DecisionRow.Tab.open
    /// The pending cards this visit opened with, in order; see `DecisionRow.pendingRows`.
    @State private var kept: [String] = []
    @State private var waited = false
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        VStack(spacing: 0) {
            HStack(spacing: Space.m) {
                tabButton("待定", .open, id: "decisions-tab-open")
                tabButton("已定", .settled, id: "decisions-tab-settled")
                Spacer()
            }
            .padding(.horizontal, Space.m).padding(.top, Space.s)
            ScrollViewReader { proxy in
                ScrollView {
                    LazyVStack(alignment: .leading, spacing: Space.m) {
                        if let connection = model.connection.displayText {
                            Text(connection).foregroundStyle(ShellPalette.blockedText(dark))
                        }
                        if let line = DecisionRow.readLine(model.decisionsReadState, reread: model.snapshotReread) {
                            switch line {
                            case .rereading:
                                Text("有决定没读出来，正在重新读取").foregroundStyle(ShellPalette.soft(dark))
                            case .unreadable(let count):
                                HStack(spacing: Space.xs) {
                                    Text("有 \(count) 个决定没读出来")
                                    Button("重新读取") { Task { await model.rereadSnapshot() } }
                                        .accessibilityIdentifier("decisions-snapshot-reread")
                                }
                                .foregroundStyle(ShellPalette.blockedText(dark))
                                .accessibilityIdentifier("decisions-snapshot-failures")
                            }
                        }
                        if tab == .open {
                            ForEach(DecisionRow.pendingRows(model.decisions, kept: kept)) { row in
                                switch row {
                                case .card(let decision): card(decision)
                                case .departed(let decision): departed(decision)
                                }
                            }
                            if model.openDecisions.isEmpty, let line = emptyLine(.open) {
                                Text(line).foregroundStyle(ShellPalette.soft(dark))
                            }
                        } else {
                            ForEach(model.settledDecisions, id: \.id) { decision in card(decision) }
                            if model.settledDecisions.isEmpty, let line = emptyLine(.settled) {
                                Text(line).foregroundStyle(ShellPalette.soft(dark))
                            }
                        }
                    }.padding(Space.m)
                }
                .onAppear { kept = model.openDecisions.map(\.id); focus(proxy) }
                .onChange(of: model.focusedDecisionID) { _, _ in focus(proxy) }
                .onChange(of: model.decisions) { _, decisions in
                    kept += decisions.filter { $0.state == "open" && !kept.contains($0.id) }.map(\.id)
                    focus(proxy)
                }
            }
        }
        .task { try? await Task.sleep(for: .milliseconds(300)); waited = true }
    }

    private func emptyLine(_ tab: DecisionRow.Tab) -> String? {
        DecisionRow.emptyLine(tab, state: model.decisionsReadState, reachable: model.connection != .unavailable, waited: waited)
    }

    private func tabButton(_ title: String, _ value: DecisionRow.Tab, id: String) -> some View {
        let dark = scheme == .dark
        return Button { select(value) } label: {
            Text(title)
                .font(.system(size: 13, weight: tab == value ? .semibold : .regular))
                .foregroundStyle(tab == value ? ShellPalette.text(dark) : ShellPalette.muted(dark))
                .padding(.vertical, Space.xxs)
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityIdentifier(id)
        .accessibilityAddTraits(tab == value ? .isSelected : [])
    }

    /// Opening a tab starts it afresh: the pending tab drops the lines answered cards left.
    private func select(_ value: DecisionRow.Tab) {
        tab = value
        kept = model.openDecisions.map(\.id)
    }

    /// An event jump opens the tab its decision is on and scrolls to it, once.
    private func focus(_ proxy: ScrollViewProxy) {
        guard let id = model.focusedDecisionID, let decision = model.decisions.first(where: { $0.id == id }) else { return }
        model.focusedDecisionID = nil
        let target: DecisionRow.Tab = decision.state == "open" ? .open : .settled
        if tab != target { select(target) }
        DispatchQueue.main.async { proxy.scrollTo(id, anchor: .top) }
    }

    private func card(_ decision: AnpaiAPI.Decision) -> some View {
        DecisionCard(model: model, decision: decision, inChat: false).id(decision.id)
    }

    private func departed(_ decision: AnpaiAPI.Decision) -> some View {
        Text(DecisionRow.departedLine(decision)).font(.system(size: 13)).foregroundStyle(ShellPalette.soft(scheme == .dark))
            .padding(Space.m).frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.secondary.opacity(0.04), in: RoundedRectangle(cornerRadius: 10))
            .id(decision.id)
    }
}

private struct DecisionCard: View {
    let model: ConversationModel
    let decision: AnpaiAPI.Decision
    let inChat: Bool
    @Environment(\.colorScheme) private var scheme
    @FocusState private var optionFocus: Int?
    @State private var evidenceShown = false
    private var dark: Bool { scheme == .dark }
    private var externalLinks: OpenURLAction {
        OpenURLAction { DisplayText.safeLink($0) ? .systemAction : .discarded }
    }

    private var answerFeedback: String? {
        guard let message = model.answerMessage(decision.id) else { return nil }
        return model.answerPhase(for: decision.id) == .needsConfirmation ? message + "，请再确认一次" : message
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 12)
        VStack(alignment: .leading, spacing: Space.s) {
            if DecisionRow.showsOptions(decision) {
                if inChat { heading }
                content()
                controls
            } else {
                HStack(alignment: .top, spacing: Space.s) {
                    DisclosureGroup {
                        VStack(alignment: .leading, spacing: Space.xs) {
                            content(insideDetails: true)
                            ForEach(Array(decision.options.enumerated()), id: \.offset) { _, option in
                                Text(DisplayText.clean(option)).font(.system(size: 13))
                                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.top, Space.xs)
                    } label: {
                        record
                    }
                    .accessibilityHint("展开原问题、选项和依据")
                    .frame(maxWidth: .infinity, alignment: .leading)
                    if inChat { closeButton }
                }
                if let answerFeedback { feedback(answerFeedback) }
            }
        }
        .padding(Space.m)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(ChatPalette.surface(.card, dark: dark), in: shape)
        .overlay { shape.strokeBorder(ChatPalette.edge(dark)).allowsHitTesting(false) }
    }

    private var heading: some View {
        HStack(spacing: Space.xs) {
            Label("要你定", systemImage: "tray").foregroundStyle(ShellPalette.warningText(dark))
            Text("· 全部对话").foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
            Spacer()
            closeButton
        }
        .font(.system(size: 12, weight: .medium))
    }

    private var closeButton: some View {
        Button { model.closeExpandedDecision() } label: {
            Image(systemName: "xmark").frame(width: 24, height: 24).contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .accessibilityLabel("收起决定")
    }

    private func feedback(_ message: String) -> some View {
        Text(message).font(.system(size: 12)).foregroundStyle(ShellPalette.blockedText(dark))
            .fixedSize(horizontal: false, vertical: true)
    }

    @ViewBuilder private func content(insideDetails: Bool = false) -> some View {
        let links = externalLinks
        if let candidate = DecisionRow.candidate(decision) {
            Text(candidate.title).font(.system(size: 15, weight: .semibold)).foregroundStyle(ShellPalette.text(dark))
                .textSelection(.enabled)
            Text(candidate.source).font(.system(size: 12)).foregroundStyle(ShellPalette.soft(dark))
            Text(DecisionRow.diffText(candidate.diff)).font(.system(size: 12, design: .monospaced))
                .textSelection(.enabled).environment(\.openURL, links)
            DisclosureGroup("详细") {
                Text(candidate.header).font(.system(size: 11)).foregroundStyle(ShellPalette.soft(dark))
                    .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
            }.font(.system(size: 12))
        } else if let title = DecisionRow.cardTitle(decision) {
            Text(title).font(.system(size: 15, weight: .semibold)).foregroundStyle(ShellPalette.text(dark))
                .textSelection(.enabled)
            if (insideDetails || !inChat || decision.action != nil),
               let evidence = DecisionRow.evidence(decision) {
                evidenceText(evidence, links: links)
            }
        } else {
            Text(DecisionRow.context(decision)).font(.system(size: 15, weight: .medium))
                .textSelection(.enabled).environment(\.openURL, links)
        }
    }

    private func evidenceText(_ evidence: String, links: OpenURLAction) -> some View {
        Text(DisplayText.attributedVerbatim(evidence)).font(.system(size: 13))
            .foregroundStyle(ShellPalette.soft(dark))
            .textSelection(.enabled).environment(\.openURL, links)
            .frame(maxWidth: .infinity, alignment: .leading)
    }

    private var controls: some View {
        let choice = model.choice(for: decision.id)
        let phase = model.answerPhase(for: decision.id)
        let submission = DecisionRow.submission(decision, choice: choice, phase: phase, inChat: inChat)
        let evidence = inChat && decision.action == nil ? DecisionRow.evidence(decision) : nil
        return VStack(alignment: .leading, spacing: Space.s) {
            if !DecisionRow.isNotice(decision) {
                VStack(alignment: .leading, spacing: Space.xxs) {
                    ForEach(Array(decision.options.enumerated()), id: \.offset) { index, option in
                        optionRow(option, index: index, chosen: option == choice)
                    }
                }
                .disabled(phase.locksOptions)
            }
            HStack(spacing: Space.s) {
                if evidence != nil {
                    Button { evidenceShown.toggle() } label: {
                        Label(evidenceShown ? "收起依据" : "查看依据", systemImage: "doc.text")
                            .font(.system(size: 12))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .padding(.vertical, Space.xs).contentShape(Rectangle())
                    }
                    .buttonStyle(.plain)
                    .fixedSize()
                    .accessibilityValue(evidenceShown ? "已展开" : "已收起")
                }
                Spacer(minLength: 0)
                if let answerFeedback { feedback(answerFeedback) }
                submitButton(submission)
            }
            if evidenceShown, let evidence { evidenceText(evidence, links: externalLinks) }
        }
        .onChange(of: phase) { _, new in
            switch new {
            case .confirming, .submitting, .checking:
                AccessibilityNotification.Announcement(
                    DecisionRow.submission(decision, choice: choice, phase: new, inChat: inChat).title
                ).post()
            default: break
            }
        }
    }

    private func submitButton(_ submission: DecisionRow.Submission) -> some View {
        let enabled = submission.action != nil
        return Button {
            switch submission.action {
            case .confirm(let option): Task { await model.answer(decision, option: option) }
            case .retry: Task { await model.retryAnswer(decision.id) }
            case nil: break
            }
        } label: {
            Text(submission.title).font(.system(size: 13, weight: .medium))
                .foregroundStyle(enabled ? ChatPalette.inverse(dark) : ChatPalette.ink(.disabled, dark: dark))
                .padding(.horizontal, Space.s)
                .frame(minWidth: 104, minHeight: 32)
                .background(enabled ? ChatPalette.control(dark) : ChatPalette.surface(.disabled, dark: dark),
                            in: RoundedRectangle(cornerRadius: 8))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .disabled(!enabled)
        .accessibilityIdentifier("decision-\(decision.id)-submit")
    }

    private func optionRow(_ option: String, index: Int, chosen: Bool) -> some View {
        let shape = RoundedRectangle(cornerRadius: 6)
        return Button {
            model.choose(option, for: decision.id)
            optionFocus = index
        } label: {
            HStack(spacing: Space.xs) {
                Image(systemName: chosen ? "largecircle.fill.circle" : "circle")
                    .foregroundStyle(chosen ? ChatPalette.control(dark) : ChatPalette.ink(.secondary, dark: dark))
                    .accessibilityHidden(true)
                Text(DecisionRow.displayName(option, in: decision)).fontWeight(chosen ? .semibold : .regular)
                if DecisionRow.outlinesRecommend(option, in: decision) {
                    Text("推荐").font(.system(size: 11))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .padding(.horizontal, Space.xxs).padding(.vertical, 2)
                        .background(ChatPalette.surface(.hover, dark: dark), in: Capsule())
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, Space.s).padding(.vertical, Space.xs)
            .frame(minHeight: 36)
            .background {
                if chosen { shape.fill(ChatPalette.surface(.selected, dark: dark)) }
            }
            .overlay {
                shape.strokeBorder(chosen ? ChatPalette.control(dark) : ChatPalette.line(dark))
                    .allowsHitTesting(false)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .focusable(interactions: .activate)
        .focused($optionFocus, equals: index)
        .onKeyPress(keys: [.upArrow, .downArrow], phases: [.down, .repeat]) { press in
            guard !model.answerPhase(for: decision.id).locksOptions,
                  let next = DecisionRow.nextOption(for: press.key, from: index, count: decision.options.count)
            else { return .ignored }
            model.choose(decision.options[next], for: decision.id)
            optionFocus = next
            return .handled
        }
        .accessibilityAddTraits(chosen ? .isSelected : [])
        .accessibilityIdentifier("decision-\(decision.id)-option-\(index)")
    }

    @ViewBuilder private var record: some View {
        if let line = DecisionRow.answerLine(decision) {
            HStack(spacing: Space.xs) {
                if inChat { Image(systemName: "tray").accessibilityHidden(true) }
                Text(line)
                if DecisionRow.answerSource(decision) != nil {
                    Image(systemName: "checkmark.shield").accessibilityHidden(true)
                }
            }
            .font(.system(size: 13)).foregroundStyle(ShellPalette.text(dark))
        }
        if let status = DecisionRow.status(decision) {
            Text(status).font(.system(size: 12)).foregroundStyle(ShellPalette.soft(dark))
        }
    }
}
