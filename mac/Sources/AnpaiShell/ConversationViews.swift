import AppKit
import Foundation
import LiangUI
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
        _ = inChat
        switch phase {
        case .confirming: return Submission(title: "等待在 Mac 上确认…", action: nil)
        case .submitting: return Submission(title: "正在提交答复…", action: nil)
        case .checking: return Submission(title: "正在核对答复…", action: nil)
        case .unconfirmed: return Submission(title: "再试一次", action: .retry)
        case .ready, .needsConfirmation:
            let option = isNotice(decision) ? decision.options.first : choice
            let title = option == nil ? "先选一项" : submitTitle(decision, choice: choice)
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
    /// does not: its recommendation is a safe default, not advice. Outlining never selects.
    static func outlinesRecommend(_ option: String, in decision: AnpaiAPI.Decision) -> Bool {
        decision.action == nil && !isNotice(decision) && option == decision.recommend
    }

    /// Context metadata shown in a decision card's eyebrow (R2-03): who asked, which project,
    /// and when it was raised (sourced truthfully from linked events, live stream arrival, or
    /// workspace context without fabricating timestamps absent from the frozen A2 schema).
    struct Meta: Equatable {
        let asker: String
        let project: String
        let time: String
    }

    @MainActor static func meta(for decision: AnpaiAPI.Decision, bots: [AnpaiAPI.Bot],
                                events: [AnpaiAPI.Event], createdAt: [String: String],
                                projectName: String?) -> Meta {
        let linkedEvent = events.first { event in
            if let eventID = decision.event_id, event.id == eventID { return true }
            return (event.links ?? []).contains { $0.decision_id == decision.id }
        }
        let asker: String = {
            if let event = linkedEvent {
                if let botID = (event.links ?? []).compactMap(\.bot_id).first,
                   let bot = bots.first(where: { $0.id == botID }) {
                    return DisplayText.clean(bot.name)
                }
                let sender = EventModel.botName(for: event.sender_id, bots: bots)
                return sender ?? EventModel.sourceLabel(event.source)
            }
            if let candidate = candidate(decision) {
                return candidate.source
            }
            let leads = bots.filter { BotAvatarStyle.supervisorTypes.contains($0.type) }
            if leads.count == 1 { return DisplayText.clean(leads[0].name) }
            return "主管"
        }()
        let project: String = {
            for key in ["project", "project_id"] {
                if case .string(let raw) = decision.action?.arguments[key] {
                    let clean = DisplayText.clean(raw).trimmingCharacters(in: .whitespacesAndNewlines)
                    if !clean.isEmpty { return clean }
                }
            }
            if let name = projectName {
                let clean = DisplayText.clean(name).trimmingCharacters(in: .whitespacesAndNewlines)
                if !clean.isEmpty { return clean }
            }
            return "全部对话"
        }()
        let time: String = {
            if let received = linkedEvent?.received_at { return SessionDate.label(received) }
            if let recorded = createdAt[decision.id] { return SessionDate.label(recorded) }
            return "此前提出"
        }()
        return Meta(asker: asker, project: project, time: time)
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

    private static func cleanedLine(_ raw: Substring) -> String? {
        var line = DisplayText.clean(String(raw))
            .replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)
        line = line.replacingOccurrences(of: "^(?:(?:#{1,6}(?=\\s|$)|>|[-*+](?=\\s|$)|[0-9]{1,9}[.)](?=\\s|$))\\s*)+",
                                         with: "", options: .regularExpression)
        guard line.unicodeScalars.contains(where: { $0.properties.isAlphabetic || $0.properties.numericType != nil }) else {
            return nil
        }
        return line
    }

    /// The first line that says something, as a title: cleaned, leading heading, quote, list and
    /// numbering marks dropped, white space folded. A line with no letter, digit or Han
    /// character counts as empty. Returns the line and its index among the context's lines.
    static func firstLine(_ text: String) -> (text: String, index: Int)? {
        for (index, raw) in text.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline).enumerated() {
            if let line = cleanedLine(raw) { return (line, index) }
        }
        return nil
    }

    /// The last line that says something, for conversation sidebar previews (R2-01) so multi-line
    /// progress replies show the latest line rather than line 1.
    static func lastLine(_ text: String) -> (text: String, index: Int)? {
        let lines = text.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline)
        for index in lines.indices.reversed() {
            if let line = cleanedLine(lines[index]) { return (line, index) }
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
        var decision: AnpaiAPI.Decision {
            switch self {
            case .card(let decision), .departed(let decision): decision
            }
        }
        var isDeparted: Bool {
            if case .departed = self { return true }
            return false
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
        @Environment(\.colorScheme) private var scheme

        var body: some View {
            let dark = scheme == .dark
            let state = model.decisionsReadState
            let first = model.openDecisions.first
            let current = state == .complete ? first.map(DecisionRow.pinnedTitle) : nil
            let offline = model.connection == .unavailable
            let initialReading = (state == .reading || state == .partial) && lastTitle == nil
            let subtitle = DecisionRow.pinnedSubtitle(state: state, first: first, last: lastTitle, waited: false)
                .map { offline ? "离线前 · " + $0 : $0 }
            let badgeCount = (model.pendingDecisionCount ?? 0) > 0 ? model.pendingDecisionCount : nil
            HStack(spacing: Space.s) {
                icon
                VStack(alignment: .leading, spacing: Space.xxs) {
                    Text(title).font(.system(size: Metrics.chatList, weight: .semibold))
                    LoadingSlot(owner: "decisions-pinned", reading: initialReading) {
                        Text(offline ? "离线前 · 正在读取…" : "正在读取…")
                            .font(.system(size: 12.5)).foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                            .lineLimit(1).truncationMode(.tail)
                    } content: {
                        if let subtitle {
                            Text(subtitle)
                                .font(.system(size: 12.5)).foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                .lineLimit(1).truncationMode(.tail)
                                .contentTransition(Motion.content(.text))
                                .animation(Motion.animation(.micro), value: subtitle)
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: .leading)
                ZStack {
                    if let count = badgeCount {
                        Text(String(count)).monospacedDigit().font(.system(size: Metrics.chatCaption, weight: .semibold))
                            .contentTransition(Motion.content(.number(Double(count))))
                            .animation(Motion.animation(.quick), value: count)
                            .padding(.horizontal, Space.xxs).frame(minWidth: 20, minHeight: 20)
                            .foregroundStyle(ChatPalette.inverse(dark)).background(ChatPalette.control(dark), in: Capsule())
                            .transition(Motion.popover)
                    }
                }
                .motionPresence(badgeCount != nil, tier: .quick)
            }
            .padding(.horizontal, Space.s)
            .frame(height: Metrics.chatEntry)
            .accessibilityElement(children: .combine)
            .help(state == .complete ? first.flatMap(DecisionRow.pinnedHelp) ?? "" : "")
            .onChange(of: current, initial: true) { _, value in if state == .complete { lastTitle = value } }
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
            case .italic(let value):
                var run = AttributedString(DisplayText.literal(value))
                run.inlinePresentationIntent = .emphasized
                text += run
            case .boldItalic(let value):
                var run = AttributedString(DisplayText.literal(value))
                run.inlinePresentationIntent = [.stronglyEmphasized, .emphasized]
                text += run
            case .strike(let value):
                var run = AttributedString(DisplayText.literal(value))
                run.inlinePresentationIntent = .strikethrough
                text += run
            case .boldStrike(let value):
                var run = AttributedString(DisplayText.literal(value))
                run.inlinePresentationIntent = [.stronglyEmphasized, .strikethrough]
                text += run
            case .code(let value), .boldCode(let value):
                var run = AttributedString(DisplayText.literal(value))
                if case .boldCode = span { run.inlinePresentationIntent = .stronglyEmphasized }
                run.font = .system(size: Metrics.chatBody - 1, design: .monospaced)
                run.backgroundColor = ChatPalette.inlineCodeFill(dark: dark)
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

    static func isBlankSpacer(_ block: Block) -> Bool {
        if case .paragraph(let spans) = block {
            return spans.allSatisfy {
                if case .text(let value) = $0 { return value.allSatisfy { $0 == " " || $0 == "\t" } }
                return false
            }
        }
        return false
    }

    /// True when the reply holds structural blocks that read best at full bubble width.
    var prefersFullReadingWidth: Bool {
        blocks.contains { block in
            switch block {
            case .fencedCode, .table, .divider, .heading, .item, .indentedItem, .quote:
                true
            case .paragraph:
                false
            }
        }
    }

    /// Vertical spacing above `current` based on its sibling block `previous` (0 for the first block).
    static func blockTopSpacing(previous: Block?, current: Block) -> CGFloat {
        guard let previous else { return 0 }
        func isList(_ block: Block) -> Bool {
            switch block {
            case .item, .indentedItem: true
            default: false
            }
        }
        func isContainer(_ block: Block) -> Bool {
            switch block {
            case .quote, .fencedCode, .table, .divider: true
            default: false
            }
        }
        if case .heading = previous {
            if case .heading = current { return 12 }
            return 6
        }
        if case .heading = current {
            return 16
        }
        if isList(previous) && isList(current) {
            return 5
        }
        if isContainer(previous) || isContainer(current) {
            if case .quote = previous, case .quote = current { return 4 }
            return 12
        }
        if isList(previous) || isList(current) {
            return 10
        }
        return 12
    }
}

private struct RichReply: View {
    let document: ChatRichText
    let source: String
    let width: CGFloat
    let dark: Bool
    var expandToWidth: Bool = true

    private struct RenderItem {
        enum Kind {
            case single(ChatRichText.Block)
            case quoteGroup([(depth: Int, spans: [ChatRichText.Span])])
        }
        let kind: Kind
        let topSpacing: CGFloat
    }

    private var renderItems: [RenderItem] {
        var items: [RenderItem] = []
        var previous: ChatRichText.Block?
        var i = 0
        let blocks = document.blocks
        while i < blocks.count {
            let current = blocks[i]
            if ChatRichText.isBlankSpacer(current) {
                i += 1
                continue
            }
            let top = ChatRichText.blockTopSpacing(previous: previous, current: current)
            if case .quote(let depth, let spans) = current {
                var lines: [(depth: Int, spans: [ChatRichText.Span])] = [(depth, spans)]
                var lastQuote: ChatRichText.Block = current
                var j = i + 1
                while j < blocks.count {
                    if case .quote(let nextDepth, let nextSpans) = blocks[j] {
                        lines.append((nextDepth, nextSpans))
                        lastQuote = blocks[j]
                        j += 1
                    } else {
                        break
                    }
                }
                items.append(RenderItem(kind: .quoteGroup(lines), topSpacing: top))
                previous = lastQuote
                i = j
            } else {
                items.append(RenderItem(kind: .single(current), topSpacing: top))
                previous = current
                i += 1
            }
        }
        return items
    }

    var body: some View {
        let items = renderItems
        let stack = VStack(alignment: .leading, spacing: 0) {
            ForEach(items.indices, id: \.self) { index in
                let item = items[index]
                Group {
                    switch item.kind {
                    case .single(let blockItem):
                        block(blockItem)
                    case .quoteGroup(let lines):
                        quoteGroup(lines)
                    }
                }
                .padding(.top, item.topSpacing)
            }
        }
        Group {
            if expandToWidth {
                stack.frame(width: width, alignment: .leading)
            } else {
                stack
            }
        }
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

    private func quoteGroup(_ lines: [(depth: Int, spans: [ChatRichText.Span])]) -> some View {
        let baseDepth = lines.map(\.depth).min() ?? 1
        let shape = RoundedRectangle(cornerRadius: 8, style: .continuous)
        return VStack(alignment: .leading, spacing: 4) {
            ForEach(lines.indices, id: \.self) { index in
                let line = lines[index]
                inline(line.spans)
                    .lineSpacing(5.5)
                    .padding(.leading, CGFloat(max(0, line.depth - baseDepth)) * 12)
            }
        }
        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
        .padding(.vertical, 8)
        .padding(.leading, 15)
        .padding(.trailing, 12)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(ChatPalette.quoteFill(dark: dark), in: shape)
        .overlay(alignment: .leading) {
            Capsule()
                .fill(ChatPalette.ink(.mute, dark: dark).opacity(0.45))
                .frame(width: 3)
                .padding(.vertical, 6)
                .padding(.leading, 6)
                .allowsHitTesting(false)
        }
        .padding(.leading, CGFloat(max(0, baseDepth - 1)) * 12)
    }

    @ViewBuilder private func block(_ block: ChatRichText.Block) -> some View {
        switch block {
        case .paragraph(let spans):
            inline(spans)
                .lineSpacing(5.5)
                .frame(minHeight: Metrics.chatBody)
        case .heading(let level, let spans):
            inline(spans)
                .font(.system(size: max(15.5, 22 - CGFloat(level) * 1.8), weight: .semibold))
                .lineSpacing(3)
                .accessibilityAddTraits(.isHeader)
        case .item(let marker, let spans):
            itemRow(marker: marker, spans: spans, level: 0)
        case .indentedItem(let level, let marker, let spans):
            itemRow(marker: marker, spans: spans, level: level)
        case .quote(let depth, let spans):
            quoteGroup([(depth: depth, spans: spans)])
        case .fencedCode(let language, let value):
            RichCodeBlock(value: value, language: language, width: width, dark: dark, copy: copy)
        case .table(let alignments, let rows):
            let shape = RoundedRectangle(cornerRadius: 8, style: .continuous)
            ScrollView(.horizontal) {
                Grid(alignment: .leading, horizontalSpacing: 0, verticalSpacing: 0) {
                    ForEach(rows.indices, id: \.self) { row in
                        let isHeader = row == 0
                        GridRow {
                            ForEach(rows[row].indices, id: \.self) { col in
                                let alignment = col < alignments.count ? alignments[col] : .leading
                                let cellAlignment: Alignment = alignment == .trailing ? .trailing : alignment == .center ? .center : .leading
                                inline(rows[row][col])
                                    .font(.system(size: isHeader ? 12.5 : 14,
                                                  weight: isHeader || col == 0 ? .semibold : .regular))
                                    .foregroundStyle(ChatPalette.ink(isHeader ? .secondary : .primary, dark: dark))
                                    .multilineTextAlignment(alignment == .trailing ? .trailing : alignment == .center ? .center : .leading)
                                    .gridColumnAlignment(alignment == .trailing ? .trailing : alignment == .center ? .center : .leading)
                                    .fixedSize()
                                    .padding(.horizontal, 12)
                                    .padding(.vertical, isHeader ? 8 : 9)
                                    .frame(maxWidth: .infinity, alignment: cellAlignment)
                                    .background(isHeader ? ChatPalette.tableHeaderFill(dark: dark) : .clear)
                            }
                        }
                        if row < rows.count - 1 {
                            Divider()
                                .overlay(ChatPalette.line(dark))
                                .gridCellUnsizedAxes(.horizontal)
                        }
                    }
                }
                .frame(minWidth: width, alignment: .leading)
            }
            .frame(width: width, alignment: .leading)
            .background(ChatPalette.surface(.paper, dark: dark))
            .clipShape(shape)
            .overlay {
                shape.strokeBorder(ChatPalette.replyBubbleEdge(dark: dark), lineWidth: 0.5)
                    .allowsHitTesting(false)
            }
        case .divider:
            Rectangle().fill(ChatPalette.ink(.mute, dark: dark).opacity(0.22))
                .frame(height: 1).frame(maxWidth: .infinity).padding(.vertical, 2)
        }
    }

    private func itemRow(marker: String, spans: [ChatRichText.Span], level: Int) -> some View {
        HStack(alignment: .firstTextBaseline, spacing: 8) {
            Text(verbatim: marker).foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                .frame(minWidth: 16, alignment: .trailing)
            inline(spans)
                .lineSpacing(5.5)
        }
        .padding(.leading, CGFloat(level) * 16)
    }
}

private struct RichCodeBlock: View {
    let value: String
    let language: String?
    let width: CGFloat
    let dark: Bool
    let copy: (String) -> Void
    @State private var copied: UUID?

    var body: some View {
        let isCopied = copied != nil
        VStack(alignment: .trailing, spacing: 4) {
            HStack(spacing: Space.xs) {
                if let language {
                    Text(verbatim: language)
                        .font(.system(size: 11, weight: .medium, design: .monospaced))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                }
                Spacer(minLength: 0)
                Button {
                    copy(value)
                    copied = UUID()
                } label: {
                    HStack(spacing: Space.xxs) {
                        Image(systemName: isCopied ? "checkmark" : "doc.on.doc")
                            .contentTransition(Motion.content(.symbol))
                            .animation(Motion.animation(.micro), value: isCopied)
                        if isCopied {
                            Text("已复制")
                                .contentTransition(Motion.content(.text))
                                .transition(Motion.fade)
                        }
                    }
                    .foregroundStyle(isCopied ? ChatTone.success.text(dark: dark) : ChatPalette.ink(.secondary, dark: dark))
                    .animation(Motion.animation(.micro), value: isCopied)
                    .motionPresence(isCopied, tier: .quick)
                }
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .help(isCopied ? "已复制" : "复制代码")
                .accessibilityLabel(isCopied ? "已复制" : "复制代码")
                .task(id: copied) {
                    guard copied != nil else { return }
                    do { try await Task.sleep(for: .milliseconds(1500)) } catch { return }
                    copied = nil
                }
            }
            ScrollView(.horizontal) {
                Text(verbatim: DisplayText.literal(value)).font(.system(size: 13, design: .monospaced))
                    .fixedSize().padding(.bottom, 6)
            }
            .frame(width: max(0, width - 32), alignment: .leading)
        }
        .padding(.horizontal, 16).padding(.vertical, 8)
        .background(ChatPalette.surface(.hover, dark: dark), in: RoundedRectangle(cornerRadius: 14))
    }
}

struct ChatRoster {
    let leads: [AnpaiAPI.Bot]
    let activeLeads: [AnpaiAPI.Bot]
    let archivedLeads: [AnpaiAPI.Bot]
    let isSearching: Bool
    var ids: [String] { leads.map(\.id) }
    var activeIDs: [String] { activeLeads.map(\.id) }
    var archivedIDs: [String] { archivedLeads.map(\.id) }
    var showsArchivedExpandedBySearch: Bool { isSearching && !archivedLeads.isEmpty }
    var showsAllArchivedEmptyState: Bool { !isSearching && activeLeads.isEmpty && !archivedLeads.isEmpty }
    let noMatch: String?

    init(_ bots: [AnpaiAPI.Bot], query: String, archived: Set<String> = []) {
        let partition = SupervisorRosterPartition(bots: bots, query: query, archivedIDs: archived)
        leads = partition.leads
        activeLeads = partition.activeLeads
        archivedLeads = partition.archivedLeads
        isSearching = partition.isSearching
        noMatch = partition.noMatch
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
    private struct EditingBot: Identifiable {
        let bot: AnpaiAPI.Bot
        var id: String { bot.id }
    }

    @State private var adding = false
    @State private var editingBot: EditingBot?
    @State private var archivedExpanded = false
    @State private var search = RosterSearch()
    /// Whether the search field holds the keyboard, for the shared focus ring.
    @State private var searchFocused = false
    @State private var buttonsRight: CGFloat = 72
    @Environment(\.colorScheme) private var scheme

    static func showsBotSearch(count: Int) -> Bool { count >= 7 }

    static func rememberedLead(routeLeadID: String, botIDs: [String], selectedBotID: String?) -> String? {
        guard botIDs.contains(routeLeadID), selectedBotID != routeLeadID else { return nil }
        return routeLeadID
    }

    private var supervisors: [AnpaiAPI.Bot] {
        model.bots.filter { BotAvatarStyle.supervisorTypes.contains($0.type) }
    }
    private var searchable: Bool { Self.showsBotSearch(count: supervisors.count) }
    private var roster: ChatRoster {
        let validArchived = model.archivedSupervisors.prune(existingBotIDs: supervisors.map(\.id))
        return ChatRoster(model.bots, query: searchable ? search.query : "", archived: validArchived)
    }
    private var dark: Bool { scheme == .dark }

    private func navigableIDs(for list: ChatRoster) -> [String] {
        let showsArchived = archivedExpanded || list.showsArchivedExpandedBySearch
        return showsArchived ? list.activeIDs + list.archivedIDs : list.activeIDs
    }

    private func choose(_ id: String) {
        search.cancel()
        model.closeExpandedDecision()
        decisionsShown = false
        eventsShown = false
        state.select(leadID: id)
        model.selectBot(id)
    }

    private func archive(_ id: String) {
        let previous = model.selectedBotID
        model.archiveSupervisor(id)
        if let next = model.selectedBotID, next != previous,
           model.bots.contains(where: { $0.id == next && BotAvatarStyle.supervisorTypes.contains($0.type) }) {
            state.select(leadID: next)
        }
    }

    private func unarchive(_ id: String) {
        model.unarchiveSupervisor(id)
    }

    private var head: some View {
        let colors = preferences.accent.colors(dark: dark)
        let brand = shellBrand ?? ChatLayout.brandFrame(rail: railWidth, buttonsRight: buttonsRight)
        let reserved = max(0, brand.maxX - railWidth + Space.xxs)
        let searchOpen = searchable && search.open
        return HStack(spacing: Space.xxs) {
            ZStack(alignment: .leading) {
                if searchOpen {
                    HStack(spacing: Space.xxs) {
                        ChatFieldBox(focused: searchFocused, minHeight: Metrics.chatAction) {
                            let ids = navigableIDs(for: roster)
                            RosterField(query: $search.query, isFocused: $searchFocused,
                                        move: { search.move($0, in: ids) },
                                        submit: { if let id = search.current(ids) { choose(id) } },
                                        cancel: { search.cancel() })
                        }
                        .accessibilityIdentifier("bot-search")
                        ChatIconButton("xmark", help: "关闭搜索") { search.cancel() }
                    }
                    .transition(Motion.appear)
                } else {
                    HStack(spacing: Space.xxs) {
                        if shellBrand == nil {
                            BrandLogo(preference: preferences.logo, customPath: preferences.customLogoPath,
                                      accent: colors.accent, ink: colors.ink)
                                .accessibilityIdentifier("rail-logo")
                        }
                        Text("安排").font(.system(size: Metrics.chatTitle, weight: .semibold))
                            .padding(.leading, Space.xxs).lineLimit(1)
                        Spacer(minLength: 0)
                        if searchable {
                            ChatIconButton("magnifyingglass", help: "搜索主管") { search.open = true }
                                .accessibilityIdentifier("bot-search-open")
                        }
                    }
                    .transition(Motion.fade)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .motionPresence(searchOpen, tier: .quick)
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
                model.closeExpandedDecision()
                eventsShown = false
                model.focusedDecisionID = nil
                decisionsShown = true
                if state.route.nodeID != nil { state.select(section: .conversation) }
            } label: {
                let lit = decisionsShown || model.showsPendingDecisionDot
                DecisionRow.Pinned(title: "要你定", model: model) {
                    icon("tray").foregroundStyle(ChatPalette.ink(lit ? .primary : .secondary, dark: dark))
                        .animation(Motion.animation(.micro), value: lit)
                }
            }
            .buttonStyle(ChatRowButtonStyle(selected: decisionsShown))
            .accessibilityIdentifier("decisions")
            #if DEBUG
            .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { measureRow?("decisions", $0) }
            #endif
            Button {
                model.closeExpandedDecision()
                decisionsShown = false
                eventsShown = true
            } label: {
                eventRow(title: "事件", summary: ChatRoster.eventSummary(model.events.ordered.first), lit: eventsShown)
            }.buttonStyle(ChatRowButtonStyle(selected: eventsShown)).accessibilityIdentifier("event-section")
            #if DEBUG
            .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { measureRow?("event-section", $0) }
            #endif
        }
    }

    private func eventRow(title: String, summary: String?, lit: Bool) -> some View {
        HStack(spacing: Space.s) {
            icon("bell").foregroundStyle(ChatPalette.ink(lit ? .primary : .secondary, dark: dark))
                .animation(Motion.animation(.micro), value: lit)
            VStack(alignment: .leading, spacing: Space.xxs) {
                Text(title).font(.system(size: Metrics.chatList, weight: .semibold))
                if let summary {
                    Text(verbatim: summary).font(.system(size: 12.5))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark)).lineLimit(1)
                        .contentTransition(Motion.content(.text))
                        .animation(Motion.animation(.micro), value: summary)
                        .transition(Motion.fade)
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .motionPresence(summary != nil, tier: .quick)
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
                let selected = !decisionsShown && !eventsShown && model.expandedDecision == nil && model.selectedBotID == bot.id
                let detail = model.detail(for: bot)
                let staff = !BotAvatarStyle.supervisorTypes.contains(bot.type)
                Button { choose(bot.id) } label: {
                    HStack(spacing: Space.s) {
                        BotAvatar(style: BotAvatarStyle.resolve(id: bot.id, type: bot.type, avatar: bot.avatar, dark: dark),
                                  status: detail.status,
                                  statusAlignment: staff ? .topLeading : .bottomTrailing,
                                  ringColor: ChatPalette.surface(selected ? .selected : .sidebar, dark: dark))
                        // A supervisor answering shows that in the conversation itself, so its row keeps only
                        // the name while selected; a staff member's row always shows its clean model line.
                        let previewLine = (!detail.line.isEmpty && (staff || !selected || !detail.answering)) ? detail.line : nil
                        VStack(alignment: .leading, spacing: Space.xxs) {
                            HStack(spacing: Space.xs) {
                                Text(DisplayText.clean(bot.name)).font(.system(size: Metrics.chatList, weight: .semibold))
                                Spacer(minLength: 0)
                                if let time = detail.time {
                                    Text(time).monospacedDigit().font(.system(size: Metrics.chatCaption))
                                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark)).fixedSize()
                                        .contentTransition(Motion.content(.text))
                                        .animation(Motion.animation(.micro), value: time)
                                        .transition(Motion.fade)
                                }
                            }
                            .motionPresence(detail.time != nil, tier: .micro)
                            if let previewLine {
                                HStack(spacing: 4) {
                                    if staff, let brand = detail.modelBrand {
                                        ModelBrandIcon(brand: brand, size: 12.5)
                                    }
                                    Text(verbatim: previewLine).font(.system(size: 12.5))
                                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                        .contentTransition(Motion.content(.text))
                                        .animation(Motion.animation(.micro), value: previewLine)
                                }
                                .transition(Motion.fade)
                            }
                        }
                        .lineLimit(1).frame(maxWidth: .infinity, alignment: .leading)
                        .motionPresence(previewLine != nil, tier: .quick)
                    }
                    .padding(.horizontal, Space.s).frame(height: Metrics.chatPerson)
                }
                .buttonStyle(ChatRowButtonStyle(selected: selected))
                .chatFocusRing(highlighted == bot.id)
                .contextMenu {
                    if !staff {
                        Button { editingBot = EditingBot(bot: bot) } label: {
                            Label("员工设定", systemImage: "pencil")
                        }
                        Divider()
                        Button { archive(bot.id) } label: {
                            Label("归档主管", systemImage: "archivebox")
                        }
                    }
                }
                .accessibilityIdentifier("lead-\(bot.id)")
                #if DEBUG
                .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { measureRow?("lead-\(bot.id)", $0) }
                #endif
                .accessibilityAddTraits(selected ? .isSelected : [])
                .accessibilityAction(named: "归档主管") {
                    if !staff { archive(bot.id) }
                }
                .id(bot.id)
            }
        }
    }

    private func archivedSection(_ bots: [AnpaiAPI.Bot], expandedBySearch: Bool, highlighted: String?) -> some View {
        let isExpanded = archivedExpanded || expandedBySearch
        return VStack(alignment: .leading, spacing: Space.xxs) {
            Button {
                if expandedBySearch {
                    return
                }
                if archivedExpanded {
                    withAnimation(Motion.exit(.standard)) { archivedExpanded = false }
                } else {
                    withAnimation(Motion.animation(.standard)) { archivedExpanded = true }
                }
            } label: {
                HStack(spacing: Space.xs) {
                    Image(systemName: "chevron.right")
                        .font(.system(size: 11, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                        .motionDisclosureRotation(isExpanded)
                        .accessibilityHidden(true)
                    Text("已归档（\(bots.count)）")
                        .font(.system(size: Metrics.chatCaption, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, Space.s)
                .frame(height: 32)
                .contentShape(Rectangle())
            }
            .buttonStyle(ChatRowButtonStyle())
            .accessibilityIdentifier("archived-supervisors-toggle")
            .accessibilityValue(isExpanded ? "已展开" : "已收起")

            if isExpanded {
                VStack(alignment: .leading, spacing: Space.xxs) {
                    ForEach(bots, id: \.id) { bot in
                        let selected = !decisionsShown && !eventsShown && model.expandedDecision == nil && model.selectedBotID == bot.id
                        ArchivedSupervisorRow(
                            bot: bot,
                            selected: selected,
                            highlighted: highlighted == bot.id,
                            showsArchivedBadge: expandedBySearch,
                            dark: dark,
                            onSelect: { choose(bot.id) },
                            onUnarchive: { unarchive(bot.id) },
                            onEdit: { editingBot = EditingBot(bot: bot) }
                        )
                        .id(bot.id)
                    }
                }
                .transition(Motion.fade)
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("archived-supervisors-section")
    }

    var body: some View {
        let list = roster
        let highlighted = search.current(navigableIDs(for: list))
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
                        } else if model.bots.isEmpty && !model.hasLoadedSnapshot {
                            LoadingSlot(owner: "roster-bots", reading: true) {
                                Text("正在读取员工…")
                                    .font(.system(size: Metrics.chatCaption))
                                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                    .padding(Space.s)
                            }
                        } else if supervisors.isEmpty {
                            VStack(alignment: .leading, spacing: Space.xs) {
                                Text("还没有主管")
                                    .font(.system(size: Metrics.chatNote))
                                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                                Button("招人") { adding = true }
                                    .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                            }
                            .padding(Space.s)
                        } else {
                            if !list.activeLeads.isEmpty {
                                people(list.activeLeads, heading: list.activeLeads.count > 1 ? "主管" : nil, highlighted: highlighted)
                            } else if list.showsAllArchivedEmptyState {
                                VStack(alignment: .leading, spacing: Space.xs) {
                                    Text("当前没有在用主管，可从下方已归档恢复或新建主管")
                                        .font(.system(size: Metrics.chatNote))
                                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                                        .fixedSize(horizontal: false, vertical: true)
                                    Button("新建主管") { adding = true }
                                        .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                                        .accessibilityIdentifier("active-supervisors-empty-add")
                                }
                                .padding(.horizontal, Space.s)
                                .padding(.vertical, Space.xs)
                                .accessibilityElement(children: .contain)
                                .accessibilityIdentifier("active-supervisors-empty")
                            }
                            if !list.archivedLeads.isEmpty {
                                archivedSection(list.archivedLeads,
                                                expandedBySearch: list.showsArchivedExpandedBySearch,
                                                highlighted: highlighted)
                            }
                        }
                    }.frame(maxWidth: .infinity, alignment: .leading).padding(.vertical, Space.xxs)
                        .background { OverlayScrollers().accessibilityHidden(true) }
                }
                .contentMargins(.horizontal, Space.xxs, for: .scrollContent)
                .padding(.horizontal, -Space.xxs)
                .onChange(of: highlighted) { _, id in
                    if let id { withAnimation(Motion.animation(.quick)) { proxy.scrollTo(id) } }
                }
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
                if BotAvatarStyle.supervisorTypes.contains(bot.type) {
                    choose(bot.id)
                }
            }
        }
        .sheet(item: $editingBot) { item in
            let archived = model.isSupervisorArchived(item.bot.id)
            BotEditor(
                client: model.client,
                bot: item.bot,
                isArchived: archived,
                onToggleArchive: {
                    if archived { unarchive(item.bot.id) } else { archive(item.bot.id) }
                }
            ) { saved in
                model.savedBot(saved)
                if BotAvatarStyle.supervisorTypes.contains(saved.type) {
                    state.select(leadID: saved.id)
                }
            }
        }
        .task(id: model.bots.map(\.id)) {
            let activeLeadIDs = model.activeSupervisors.map(\.id)
            let leadIDs = activeLeadIDs.isEmpty ? supervisors.map(\.id) : activeLeadIDs
            if let picked = model.leadToRestore(routeLeadID: state.route.leadID, botIDs: leadIDs.isEmpty ? model.bots.map(\.id) : leadIDs) {
                model.selectBot(picked)
            }
        }
    }
}

/// Muted sidebar row for an archived supervisor: keeps avatar and name, allows read-only history
/// review on click, and offers one-click restore on hover or via context menu.
private struct ArchivedSupervisorRow: View {
    let bot: AnpaiAPI.Bot
    let selected: Bool
    let highlighted: Bool
    let showsArchivedBadge: Bool
    let dark: Bool
    let onSelect: () -> Void
    let onUnarchive: () -> Void
    let onEdit: () -> Void
    @State private var hovered = false

    var body: some View {
        HStack(spacing: Space.xxs) {
            Button(action: onSelect) {
                HStack(spacing: Space.s) {
                    BotAvatar(style: BotAvatarStyle.resolve(id: bot.id, type: bot.type, avatar: bot.avatar, dark: dark),
                              ringColor: ChatPalette.surface(selected ? .selected : .sidebar, dark: dark))
                        .opacity(0.65)
                    VStack(alignment: .leading, spacing: Space.xxs) {
                        HStack(spacing: Space.xs) {
                            Text(DisplayText.clean(bot.name))
                                .font(.system(size: Metrics.chatList, weight: .medium))
                                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            if showsArchivedBadge {
                                Text("已归档")
                                    .font(.system(size: 11, weight: .medium))
                                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 1)
                                    .background(ChatPalette.surface(.hover, dark: dark), in: Capsule())
                                    .fixedSize()
                            }
                        }
                        if !showsArchivedBadge {
                            Text("已归档")
                                .font(.system(size: Metrics.chatCaption))
                                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                        }
                    }
                    .lineLimit(1)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(.leading, Space.s)
                .padding(.trailing, hovered ? Space.xxs : Space.s)
                .frame(height: Metrics.chatPerson)
            }
            .buttonStyle(ChatRowButtonStyle(selected: selected))
            .chatFocusRing(highlighted)
            .accessibilityIdentifier("archived-lead-\(bot.id)")
            .accessibilityAddTraits(selected ? .isSelected : [])
            .accessibilityAction(named: "取消归档", onUnarchive)

            if hovered {
                Button(action: onUnarchive) {
                    Image(systemName: "arrow.uturn.backward")
                        .font(.system(size: 12, weight: .medium))
                        .frame(width: 24, height: 24)
                }
                .buttonStyle(ChatButtonStyle(radius: 6))
                .help("取消归档")
                .accessibilityLabel("取消归档")
                .accessibilityIdentifier("unarchive-lead-\(bot.id)")
                .padding(.trailing, Space.xs)
                .transition(Motion.fade)
            }
        }
        .onHover { hovered = $0 }
        .contextMenu {
            Button(action: onUnarchive) {
                Label("取消归档", systemImage: "arrow.uturn.backward")
            }
            Divider()
            Button(action: onEdit) {
                Label("员工设定", systemImage: "pencil")
            }
        }
    }
}


/// The field editor owns arrow keys and Return on macOS. Leave marked text to the input method.
private struct RosterField: NSViewRepresentable {
    @Binding var query: String
    @Binding var isFocused: Bool
    let move: (Int) -> Void
    let submit: () -> Void
    let cancel: () -> Void

    final class Field: NSTextField {
        var onFocusChange: ((Bool) -> Void)?

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            if let window { window.makeFirstResponder(self) }
        }

        override func becomeFirstResponder() -> Bool {
            let taken = super.becomeFirstResponder()
            onFocusChange?(true)
            return taken
        }

        override func resignFirstResponder() -> Bool {
            let given = super.resignFirstResponder()
            onFocusChange?(false)
            return given
        }
    }

    func makeNSView(context: Context) -> NSTextField {
        let field = Field()
        field.placeholderString = "搜索主管"
        // The shared field box draws the frame, the edge and the focus ring; the field only writes.
        field.isBezeled = false
        field.isBordered = false
        field.drawsBackground = false
        field.focusRingType = .none
        field.delegate = context.coordinator
        field.onFocusChange = { context.coordinator.report($0) }
        field.setAccessibilityIdentifier("bot-search")
        field.setAccessibilityLabel("搜索主管")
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

        func report(_ focused: Bool) { owner.isFocused = focused }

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
        let pageBanner = model.visibleChatBanner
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
        if let issue = model.pictureBlock ?? model.pictureIssue ?? model.restartIssueNotice {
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
    @MainActor func startChat(focus: Binding<String?>, forceNew: Bool = false) async {
        let bot = selectedBotID
        let knownSessions = Set(sessionChoices.map(\.id))
        await startSession(forceNew: forceNew)
        if selectedBotID == bot, let id = selectedSessionID, !knownSessions.contains(id) {
            focus.wrappedValue = id
        }
    }
}

/// The supervisor's live worker strip: compact minimal avatar tiles above the timeline (name on top,
/// avatar with top-left status dot in the middle, single-line task summary below). Clicking any tile
/// jumps directly to that staff member's run session.
struct SupervisorWorkersBar: View {
    let model: ConversationModel
    @Environment(\.colorScheme) private var scheme

    private var dark: Bool { scheme == .dark }

    var body: some View {
        let tiles = model.supervisorWorkerTiles(dark: dark)
        VStack(spacing: 0) {
            if !tiles.isEmpty {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(alignment: .top, spacing: Space.xs) {
                        ForEach(tiles) { item in tileView(item) }
                    }
                    .padding(.horizontal, Space.m)
                    .padding(.vertical, 6)
                }
                .background { OverlayScrollers(hideVertical: true).accessibilityHidden(true) }
                .frame(maxWidth: .infinity, alignment: .leading)
                .background(ChatPalette.surface(.card, dark: dark))
                .overlay(alignment: .bottom) { Hairline() }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("supervisor-workers")
                .transition(Motion.banner(.top))
            }
        }
        .clipped()
        .motionPresence(!tiles.isEmpty, tier: .standard)
    }

    private func tileView(_ item: SupervisorWorkerTile) -> some View {
        Button {
            model.openWorker(botID: item.botID, sessionID: item.sessionID)
        } label: {
            VStack(spacing: 4) {
                Text(verbatim: item.name)
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .lineLimit(1)
                    .truncationMode(.tail)
                BotAvatar(style: item.style, size: 35, status: item.statusMark,
                          statusAlignment: .topLeading,
                          statusMuted: item.offline,
                          ringColor: ChatPalette.surface(.card, dark: dark))
                Text(verbatim: item.summary)
                    .font(.system(size: 11))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
            .frame(width: 96)
            .padding(.horizontal, 6)
            .padding(.vertical, 4)
            .help(item.helpText)
        }
        .buttonStyle(ChatRowButtonStyle())
        .accessibilityIdentifier("supervisor-worker-\(item.id)")
        .accessibilityLabel(item.accessibilityLabel)
    }
}

/// Centered minimal Grok Bot style internal message notice (`消息来自 [avatar] 名字` / `已派任务给 [avatar] 名字`).
struct BotNoticeRow: View {
    let row: ConversationModel.History
    let notice: ConversationModel.History.BotNotice
    let model: ConversationModel
    @Environment(\.colorScheme) private var scheme

    private var dark: Bool { scheme == .dark }

    var body: some View {
        let peerID = notice.peerBotID
        let peer = model.bots.first { $0.id == peerID }
        let peerName = peer.map { DisplayText.clean($0.name) } ?? DisplayText.clean(peerID)
        let style = BotAvatarStyle.resolve(id: peer?.id ?? peerID, type: peer?.type ?? "worker",
                                           avatar: peer?.avatar ?? BotAvatarStyle.defaultAvatar, dark: dark)
        let content = HStack(spacing: 5) {
            Text(verbatim: notice.prefix)
            BotAvatar(style: style, size: 16)
            Text(verbatim: peerName).fontWeight(.medium)
        }
        .font(.system(size: Metrics.chatCaption))
        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
        .padding(.horizontal, 8)
        .padding(.vertical, 3)

        Group {
            if let peer {
                Button {
                    model.openWorker(botID: peer.id, sessionID: nil)
                } label: {
                    content
                }
                .buttonStyle(ChatButtonStyle(radius: 8))
                .help("查看 \(peerName) 的会话详情")
            } else {
                content
            }
        }
        .frame(maxWidth: .infinity, alignment: .center)
        .accessibilityElement(children: .combine)
        .accessibilityLabel("\(notice.prefix) \(peerName)")
        .accessibilityIdentifier("conversation-bot-notice-\(row.id)")
    }
}

/// Parses system notice messages (such as `待收答复` and `待收后台结果`) into a compact
/// single-line summary while preserving the cleaned raw body for disclosure.
struct SystemNoticeSummary: Equatable, Sendable {
    enum Kind: Equatable, Sendable {
        case decisionAnswer(expired: Bool)
        case backgroundResult
        case generic
    }

    let kind: Kind
    let headline: String
    let rawDetail: String
    let hasDetails: Bool

    static func parse(_ source: String) -> SystemNoticeSummary {
        let cleaned = DisplayText.clean(source).trimmingCharacters(in: .whitespacesAndNewlines)
        guard !cleaned.isEmpty else {
            return SystemNoticeSummary(kind: .generic, headline: "系统通知", rawDetail: "", hasDetails: false)
        }
        let lines = cleaned.split(omittingEmptySubsequences: false, whereSeparator: \.isNewline)
            .map { $0.trimmingCharacters(in: .whitespaces) }
        let firstLine = lines.first(where: { !$0.isEmpty }) ?? cleaned

        if firstLine.hasPrefix("待收答复") {
            let expired = firstLine.contains("已过期")
            var questionLines: [String] = []
            var answerLines: [String] = []
            enum Section { case none, question, answer }
            var section: Section = .none
            for line in lines.dropFirst() {
                if isMachineNoiseLine(line) {
                    section = .none
                    continue
                }
                if let rest = stripPrefix(["问题：", "问题:"], from: line) {
                    section = .question
                    if !rest.isEmpty { questionLines.append(rest) }
                    continue
                }
                if let rest = stripPrefix(["签答：", "签答:"], from: line) {
                    section = .answer
                    if !rest.isEmpty { answerLines.append(rest) }
                    continue
                }
                switch section {
                case .question:
                    if !line.isEmpty { questionLines.append(line) }
                case .answer:
                    if !line.isEmpty { answerLines.append(line) }
                case .none:
                    break
                }
            }
            let questionSummary = questionLines.first.map { truncate($0, limit: 28) } ?? ""
            let answerSummary = answerLines.joined(separator: " ").trimmingCharacters(in: .whitespaces)
            let prefix = expired ? "已过期答复" : "已签答"
            let headline: String
            if !questionSummary.isEmpty && !answerSummary.isEmpty {
                headline = "\(prefix)「\(questionSummary)」：\(answerSummary)"
            } else if !answerSummary.isEmpty {
                headline = "\(prefix)：\(answerSummary)"
            } else if !questionSummary.isEmpty {
                headline = "\(prefix)「\(questionSummary)」"
            } else {
                headline = prefix
            }
            return SystemNoticeSummary(kind: .decisionAnswer(expired: expired),
                                       headline: headline,
                                       rawDetail: cleaned,
                                       hasDetails: true)
        }

        if firstLine.hasPrefix("待收后台结果") {
            let outcome = value(forPrefixes: ["结局：", "结局:"], in: lines)
            let question = value(forPrefixes: ["问题：", "问题:"], in: lines).map { truncate($0, limit: 24) }
            let parts = ["后台结果", outcome, question.map { "「\($0)」" }].compactMap { $0 }.filter { !$0.isEmpty }
            let headline = parts.count > 1 ? "\(parts[0]) · \(parts.dropFirst().joined(separator: " · "))" : parts[0]
            return SystemNoticeSummary(kind: .backgroundResult,
                                       headline: headline,
                                       rawDetail: cleaned,
                                       hasDetails: true)
        }

        let nonEmpty = lines.filter { !$0.isEmpty }
        let readable = nonEmpty.first(where: { !isMachineNoiseLine($0) }) ?? firstLine
        let headline = truncate(readable, limit: 60)
        let hasDetails = nonEmpty.count > 1 || readable != cleaned
        return SystemNoticeSummary(kind: .generic,
                                   headline: headline,
                                   rawDetail: cleaned,
                                   hasDetails: hasDetails)
    }

    private static func stripPrefix(_ prefixes: [String], from line: String) -> String? {
        for prefix in prefixes where line.hasPrefix(prefix) {
            return String(line.dropFirst(prefix.count)).trimmingCharacters(in: .whitespaces)
        }
        return nil
    }

    private static func value(forPrefixes prefixes: [String], in lines: [String]) -> String? {
        for line in lines {
            if let rest = stripPrefix(prefixes, from: line), !rest.isEmpty { return rest }
        }
        return nil
    }

    private static func isMachineNoiseLine(_ line: String) -> Bool {
        let lower = line.lowercased()
        return lower.hasPrefix("decision-id:") || lower.hasPrefix("request_id:") || lower.hasPrefix("run-id:")
    }

    private static func truncate(_ text: String, limit: Int) -> String {
        let single = text.replacingOccurrences(of: "\\s+", with: " ", options: .regularExpression)
            .trimmingCharacters(in: .whitespaces)
        return single.count > limit ? String(single.prefix(limit)) + "…" : single
    }
}

/// Compact single-line pill for system notices and signed decision receipts.
private struct SystemNoticePill: View {
    let text: String
    let noticeID: String
    let maxWidth: CGFloat
    let dark: Bool
    @State private var expanded = false

    var body: some View {
        let summary = SystemNoticeSummary.parse(text)
        let shape = RoundedRectangle(cornerRadius: 10, style: .continuous)
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: Space.xs) {
                icon(for: summary.kind)
                    .font(.system(size: 11.5, weight: .medium))
                    .accessibilityHidden(true)
                Text(verbatim: summary.headline)
                    .font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    .lineLimit(1)
                    .truncationMode(.tail)
                if summary.hasDetails {
                    if expanded { Spacer(minLength: Space.xs) }
                    Button {
                        if expanded {
                            withAnimation(Motion.exit(.standard)) { expanded = false }
                        } else {
                            withAnimation(Motion.animation(.standard)) { expanded = true }
                        }
                    } label: {
                        HStack(spacing: 2) {
                            Text(expanded ? "收起" : "详情")
                            Image(systemName: "chevron.right")
                                .font(.system(size: 9.5, weight: .medium))
                                .motionDisclosureRotation(expanded)
                                .accessibilityHidden(true)
                        }
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    }
                    .buttonStyle(TextButtonStyle())
                    .fixedSize()
                    .accessibilityValue(expanded ? "已展开" : "已收起")
                    .accessibilityIdentifier("system-notice-toggle-\(noticeID)")
                }
            }
            .padding(.horizontal, 10)
            .padding(.vertical, 6)

            if expanded && !summary.rawDetail.isEmpty {
                Divider().overlay(ChatPalette.systemNoticeEdge(dark: dark))
                Text(verbatim: summary.rawDetail)
                    .font(.system(size: Metrics.chatCaption, design: .monospaced))
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    .lineSpacing(3)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 10)
                    .padding(.vertical, 8)
                    .transition(Motion.fade)
            }
        }
        .background(ChatPalette.systemNoticeFill(dark: dark), in: shape)
        .overlay {
            shape.strokeBorder(ChatPalette.systemNoticeEdge(dark: dark), lineWidth: 0.5)
                .allowsHitTesting(false)
        }
        .contextMenu {
            Button("复制原文") {
                NSPasteboard.general.clearContents()
                NSPasteboard.general.setString(text, forType: .string)
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("system-notice-\(noticeID)")
    }

    @ViewBuilder private func icon(for kind: SystemNoticeSummary.Kind) -> some View {
        switch kind {
        case .decisionAnswer(expired: false):
            Image(systemName: "checkmark.circle")
                .foregroundStyle(ChatTone.success.text(dark: dark))
        case .decisionAnswer(expired: true):
            Image(systemName: "clock")
                .foregroundStyle(ChatTone.warning.text(dark: dark))
        case .backgroundResult:
            Image(systemName: "bell")
                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
        case .generic:
            Image(systemName: "info.circle")
                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
        }
    }
}

/// Measures a supervisor reply bubble so short single-paragraph text hugs its content
/// while multi-block replies (lists, quotes, code, tables) span the full reading width.
struct ReplyBubbleLayout: Layout {
    let maxWidth: CGFloat
    let padX: CGFloat
    let padY: CGFloat
    let expands: Bool

    static func width(maxWidth: CGFloat, natural: CGFloat, padX: CGFloat, expands: Bool) -> CGFloat {
        let available = max(120, maxWidth - padX * 2)
        if expands { return maxWidth }
        let inner = min(available, max(0, ceil(natural)))
        return min(maxWidth, inner + padX * 2)
    }

    func sizeThatFits(proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) -> CGSize {
        guard let body = subviews.first else { return .zero }
        let natural = expands ? 0 : body.sizeThatFits(.unspecified).width
        let bubbleWidth = Self.width(maxWidth: maxWidth, natural: natural, padX: padX, expands: expands)
        let innerWidth = max(0, bubbleWidth - padX * 2)
        let bodyHeight = body.sizeThatFits(ProposedViewSize(width: innerWidth, height: nil)).height
        return CGSize(width: bubbleWidth, height: bodyHeight + padY * 2)
    }

    func placeSubviews(in bounds: CGRect, proposal: ProposedViewSize, subviews: Subviews, cache: inout ()) {
        let innerWidth = max(0, bounds.width - padX * 2)
        subviews.first?.place(
            at: CGPoint(x: bounds.minX + padX, y: bounds.minY + padY),
            proposal: ProposedViewSize(width: innerWidth, height: nil)
        )
    }
}

/// Left-aligned adaptive bubble for supervisor replies, mirroring the user's outgoing bubble
/// with a subtle hover-only copy button when settled.
private struct ReplyBubble<Content: View>: View {
    let source: String
    let streaming: Bool
    let failedBody: Bool
    let expands: Bool
    let dark: Bool
    let maxWidth: CGFloat
    @ViewBuilder let content: Content
    @State private var hovered = false
    @State private var copied: UUID?

    private var shape: UnevenRoundedRectangle {
        UnevenRoundedRectangle(
            topLeadingRadius: 18,
            bottomLeadingRadius: 6,
            bottomTrailingRadius: 18,
            topTrailingRadius: 18
        )
    }

    var body: some View {
        let isCopied = copied != nil
        let canCopy = !streaming && !failedBody && !source.isEmpty
        let showCopy = canCopy && (hovered || isCopied)
        let copyShape = RoundedRectangle(cornerRadius: 7, style: .continuous)
        let bubbleShape = shape

        ReplyBubbleLayout(
            maxWidth: maxWidth,
            padX: Metrics.chatReplyPaddingX,
            padY: Metrics.chatReplyPaddingY,
            expands: expands
        ) {
            content
        }
        .background(ChatPalette.surface(.replyBubble, dark: dark), in: bubbleShape)
        .overlay {
            bubbleShape.strokeBorder(ChatPalette.replyBubbleEdge(dark: dark), lineWidth: 0.5)
                .allowsHitTesting(false)
        }
            .overlay(alignment: .topTrailing) {
                if canCopy {
                    Button {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(source, forType: .string)
                        copied = UUID()
                    } label: {
                        HStack(spacing: 3) {
                            Image(systemName: isCopied ? "checkmark" : "doc.on.doc")
                                .font(.system(size: 11, weight: .medium))
                                .contentTransition(Motion.content(.symbol))
                                .animation(Motion.animation(.micro), value: isCopied)
                            if isCopied {
                                Text("已复制")
                                    .font(.system(size: 11, weight: .medium))
                                    .contentTransition(Motion.content(.text))
                                    .transition(Motion.fade)
                            }
                        }
                        .foregroundStyle(isCopied ? ChatTone.success.text(dark: dark) : ChatPalette.ink(.secondary, dark: dark))
                        .padding(.horizontal, isCopied ? 6 : 5)
                        .padding(.vertical, 4)
                        .background(ChatPalette.surface(.card, dark: dark).opacity(0.94), in: copyShape)
                        .overlay {
                            copyShape.strokeBorder(ChatPalette.edge(dark), lineWidth: 0.5)
                                .allowsHitTesting(false)
                        }
                        .animation(Motion.animation(.micro), value: isCopied)
                        .motionPresence(isCopied, tier: .quick)
                    }
                    .buttonStyle(TextButtonStyle())
                    .help(isCopied ? "已复制" : "复制原文")
                    .accessibilityLabel(isCopied ? "已复制" : "复制原文")
                    .padding(6)
                    .opacity(showCopy ? 1 : 0)
                    .allowsHitTesting(showCopy)
                    .animation(Motion.animation(.micro), value: showCopy)
                    .task(id: copied) {
                        guard copied != nil else { return }
                        do { try await Task.sleep(for: .milliseconds(1500)) } catch { return }
                        copied = nil
                    }
                }
            }
            .contextMenu {
                if canCopy {
                    Button("复制原文") {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(source, forType: .string)
                    }
                }
            }
            .onHover { hovered = $0 }
    }
}

struct ConversationView: View {
    private struct EditingBot: Identifiable {
        let id = UUID()
        let bot: AnpaiAPI.Bot
    }

    let model: ConversationModel
    @State private var confirmResume = false
    @State private var decisionCardSize: CGSize?
    var elapsed: (ConversationModel.Turn) -> String? = { formatTurnDuration($0.durationMS) }
    var focusSession: Binding<String?> = .constant(nil)
    var onOpenAllDecisions: (() -> Void)? = nil
    var projectName: String? = nil
    #if DEBUG
    var measureComposer: ((CGSize) -> Void)?
    var measureBanner: ((CGRect) -> Void)?
    var measureTimeline: ((CGRect) -> Void)?
    #endif
    var onEditBot: ((AnpaiAPI.Bot) -> Void)? = nil
    var allowsBotEditing: Bool = true
    @State private var editingBot: EditingBot?
    @State private var armedStop: String?
    @State private var emphasis = 0
    @State private var editing = false
    @State private var latestScroll: UUID?
    @State private var scrollPhase: ScrollPhase = .idle
    @State private var trailingScrollTask: Task<Void, Never>?
    private var dark: Bool { scheme == .dark }
    @State private var follow = TimelineFollow()
    @State private var streamScrollThrottle = ConversationMotion.StreamScrollThrottle()
    @Environment(\.colorScheme) private var scheme
    private func cancelTrailingScroll() {
        trailingScrollTask?.cancel()
        trailingScrollTask = nil
    }
    private func scheduleTrailingScroll(_ proxy: ScrollViewProxy, after delay: Duration) {
        guard trailingScrollTask == nil else { return }
        trailingScrollTask = Task { @MainActor in
            do {
                try await Task.sleep(for: delay)
            } catch {
                return
            }
            trailingScrollTask = nil
            guard !Task.isCancelled, latestScroll == nil, follow.isAtBottom else { return }
            _ = streamScrollThrottle.shouldScroll(at: .now)
            proxy.scrollTo("conversation-bottom", anchor: .bottom)
        }
    }
    private func followToBottom(_ proxy: ScrollViewProxy, throttled: Bool) {
        guard latestScroll == nil, follow.isAtBottom else { return }
        if !throttled {
            cancelTrailingScroll()
            streamScrollThrottle.reset()
            proxy.scrollTo("conversation-bottom", anchor: .bottom)
            return
        }
        let now = ContinuousClock.now
        if streamScrollThrottle.shouldScroll(at: now) {
            cancelTrailingScroll()
            proxy.scrollTo("conversation-bottom", anchor: .bottom)
        } else if let remaining = streamScrollThrottle.remaining(at: now) {
            scheduleTrailingScroll(proxy, after: remaining)
        }
    }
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
        if ownMessage {
            latestScroll = nil
            cancelTrailingScroll()
            streamScrollThrottle.reset()
            proxy.scrollTo("conversation-bottom", anchor: .bottom)
            scheduleTrailingScroll(proxy, after: .milliseconds(16))
        } else {
            proxy.scrollTo("conversation-bottom", anchor: .bottom)
        }
    }
    private func streamedChunkArrived(_ proxy: ScrollViewProxy) {
        guard latestScroll == nil else { return }
        var next = follow
        guard next.contentArrived(ownMessage: false) else {
            if next != follow { follow = next }
            return
        }
        if next != follow { follow = next }
        followToBottom(proxy, throttled: true)
    }
    private static let caretImage = NSImage(size: NSSize(width: 2, height: 16), flipped: false) { rect in
        NSColor.black.setFill()
        NSBezierPath(rect: rect).fill()
        return true
    }

    static func cursorText(_ text: String) -> String {
        guard let end = text.lastIndex(where: { !$0.isWhitespace }) else { return "" }
        return String(text[...end])
    }

    fileprivate static func textWithCaret(_ row: ConversationModel.History, dark: Bool) -> Text {
        Text(verbatim: Self.cursorText(DisplayText.literal(row.text))) +
            Text(Image(nsImage: caretImage).renderingMode(.template))
                .foregroundColor(ChatPalette.ink(.mute, dark: dark))
                .customAttribute(ReplyCaret())
    }

    @ViewBuilder private func messageBody(_ row: ConversationModel.History, width: CGFloat, streaming: Bool) -> some View {
        if row.failedBody != nil {
            HStack {
                StatusLabel(ChatStatus(.failure, "这条消息没读出来"))
                Button("重新读取") { Task { await model.retryHistoryBody(row.id) } }
                    .buttonStyle(TextButtonStyle())
                    .accessibilityIdentifier("conversation-retry-body-\(row.id)")
            }.font(.system(size: Metrics.chatNote))
                .transition(Motion.appear)
        } else if streaming {
            Self.textWithCaret(row, dark: dark)
                .lineSpacing(5.5)
                .frame(minHeight: Metrics.chatBody, alignment: .topLeading)
                .textSelection(.enabled)
        } else if let document = row.richText {
            RichReply(document: document, source: row.text, width: width, dark: dark,
                      expandToWidth: document.prefersFullReadingWidth)
                .transition(Motion.fade)
        } else if !row.outgoing {
            PlainExternalText(value: row.text)
                .lineSpacing(5.5)
                .frame(minHeight: Metrics.chatBody, alignment: .topLeading)
                .transition(Motion.fade)
        } else {
            PlainExternalText(value: row.text)
                .transition(Motion.fade)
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

    @ViewBuilder private func botNoticeRow(_ row: ConversationModel.History, notice: ConversationModel.History.BotNotice) -> some View {
        BotNoticeRow(row: row, notice: notice, model: model)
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
            if let notice = row.botNotice {
                botNoticeRow(row, notice: notice)
            } else if row.isSystemNotice {
                SystemNoticePill(text: row.text, noticeID: row.id, maxWidth: width, dark: dark)
                    .frame(maxWidth: .infinity, alignment: .leading)
            } else {
                Group {
                    if row.outgoing {
                        VStack(alignment: .trailing, spacing: 9) {
                            outgoingPictures(row, echo: delivery?.echo, width: width)
                                .opacity(delivery?.isFaint == true ? 0.55 : 1)
                                .animation(Motion.animation(.micro), value: delivery?.isFaint)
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
                                        let unconfirmed = delivery?.echo?.phase == .sendUnconfirmed
                                        shape.stroke(ShellPalette.warningText(dark), style: StrokeStyle(lineWidth: 1, dash: [4, 4]))
                                            .opacity(unconfirmed ? 1 : 0)
                                            .animation(Motion.animation(.micro), value: unconfirmed)
                                            .allowsHitTesting(false)
                                    }
                            }
                        }
                    } else if !row.text.isEmpty || row.failedBody != nil || streaming {
                        let innerWidth = max(120, width - Metrics.chatReplyPaddingX * 2)
                        let expands = !streaming && row.failedBody == nil && (row.richText?.prefersFullReadingWidth == true)
                        ReplyBubble(source: row.text, streaming: streaming, failedBody: row.failedBody != nil,
                                    expands: expands, dark: dark, maxWidth: width) {
                            messageBody(row, width: innerWidth, streaming: streaming)
                                .fixedSize(horizontal: false, vertical: true)
                        }
                    }
                }.frame(maxWidth: .infinity, alignment: row.outgoing ? .trailing : .leading)
            }
        }
        .font(.system(size: Metrics.chatBody)).foregroundStyle(ChatPalette.ink(.primary, dark: dark))
        .animation(Motion.animation(.standard), value: row.failedBody != nil)
    }

    private func messageRow(_ row: ConversationMotion.Message, width: CGFloat) -> some View {
        let pictureStatus = model.pictureDelivery(row.body)
        return VStack(alignment: .trailing, spacing: 0) {
            bubble(row.body, width: width, delivery: row)
            VStack(alignment: .trailing, spacing: 0) {
                if let status = pictureStatus, let line = ChatInput.deliveryLine(status) {
                    HStack {
                        Text(verbatim: line).fixedSize(horizontal: false, vertical: true)
                        if model.showsPictureRetry(row.body) {
                            Button("再试一次") { Task { await model.retryPictures(row.body) } }
                                .disabled(!model.canSend || row.body.failedBody != nil)
                        } else if status.state == .unconfirmed {
                            Button("核对送达") { Task { await model.verifyPictures(row.body) } }
                        }
                    }
                    .padding(.top, Space.xs)
                    .font(.system(size: Metrics.chatNote)).foregroundStyle(ShellPalette.warningText(dark))
                    .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    .transition(Motion.appear)
                }
            }
            .animation(Motion.animation(.standard), value: pictureStatus)
            VStack(alignment: .trailing, spacing: 0) {
                if let echo = row.echo, let line = row.line {
                    HStack(spacing: Space.xs) {
                        switch echo.phase {
                        case .failed:
                            VStack(alignment: .trailing, spacing: 3) {
                                HStack(spacing: Space.xs) {
                                    StatusLabel(ChatStatus(.failure, line))
                                    Button("再试一次") { Task { await model.retrySend(echo.id) } }.disabled(!model.canRetryEcho)
                                }
                                if let reason = echo.failureDetail, !reason.isEmpty {
                                    Text(verbatim: reason)
                                        .font(.system(size: Metrics.chatCaption))
                                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                        .multilineTextAlignment(.trailing)
                                        .fixedSize(horizontal: false, vertical: true)
                                        .lineLimit(4)
                                        .help(reason)
                                        .accessibilityIdentifier("conversation-echo-reason-\(echo.id)")
                                }
                            }
                        case .sendUnconfirmed:
                            StatusLabel(ChatStatus(.warning, "送达未确认"))
                            Button("核对送达") { Task { await model.verifyDelivery(echo.id) } }
                                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                                .disabled(model.busy || model.connection != .connected)
                            if !echo.text.isEmpty {
                                Button("复制原文") {
                                    model.copyUnconfirmed(echo.id) { text in
                                        NSPasteboard.general.clearContents()
                                        NSPasteboard.general.setString(text, forType: .string)
                                    }
                                }
                                .buttonStyle(TextButtonStyle())
                            }
                            Button("再试一次") { Task { await model.retrySend(echo.id) } }
                                .buttonStyle(TextButtonStyle())
                                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                .help("核对未送到再重发，避免重复")
                                .disabled(model.busy || model.connection != .connected || model.isReadOnly)
                        default: Text(line)
                        }
                    }
                    .padding(.top, Space.xs)
                    .font(.system(size: Metrics.chatCaption))
                    .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    .transition(Motion.appear)
                }
            }
            .animation(Motion.animation(.standard), value: row.echo?.phase)
        }.frame(maxWidth: .infinity, alignment: .trailing)
            .accessibilityIdentifier(row.echo == nil ? "" : "conversation-echo-\(row.id)")
    }
    @ViewBuilder private func toolSteps(_ turn: ConversationModel.Turn, formattedDuration: String? = nil) -> some View {
        let steps = TurnSteps(turn.tools, formattedDuration: formattedDuration)
        Group {
            if let title = steps.title {
                ToolStepsDisclosure(turn: turn, title: title, status: steps.status, duration: steps.duration, dark: dark)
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
                HStack(spacing: Space.s) {
                    Hairline().frame(maxWidth: .infinity)
                    Text("有些新消息可能还没显示").font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark)).lineLimit(1)
                    Hairline().frame(maxWidth: .infinity)
                }
                .frame(maxWidth: .infinity)
                .accessibilityIdentifier("conversation-stream-gap-\(gap.cursor.seq)")
                .transition(Motion.appear)
            case .turn(let turn):
                let turnElapsed = elapsed(turn)
                let currentPhase = presentation.phase(for: turn, elapsed: turn.tools.isEmpty ? turnElapsed : nil)
                VStack(alignment: .leading, spacing: Space.xxs) {
                    toolSteps(turn, formattedDuration: turn.tools.isEmpty ? nil : turnElapsed)
                    if let phase = currentPhase {
                        phaseLine(phase, reason: turn.displayedFailureReason)
                    }
                    // The turn owns this reply from the first chunk through history handoff.
                    // Streamed text lives inside StreamingTurnView so chunk arrivals only redraw
                    // this active turn rather than re-diffing the entire timeline (R2).
                    StreamingTurnView(turn: turn, stream: turn.stream,
                                      stored: drawnByTurns[turn.id],
                                      inHistory: model.outputIsInHistory(turn),
                                      width: width,
                                      showsCursor: presentation.showsCursor(for: turn),
                                      dark: dark) { reply, streaming in
                        bubble(reply.message, width: width, streaming: streaming)
                            .transition(Motion.still)
                    }
                }
                .motionPresence(currentPhase != nil, tier: .standard)
            }
        }
    }

    private func phaseLine(_ phase: ChatTurnPhase, reason: String? = nil) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            HStack(spacing: Space.xs) {
                if phase.progressing {
                    progressMark.transition(Motion.fade)
                } else if let symbol = phase.symbol {
                    Image(systemName: symbol).font(.system(size: 15)).accessibilityHidden(true)
                        .contentTransition(Motion.content(.symbol))
                        .animation(Motion.animation(.micro), value: symbol)
                        .transition(Motion.fade)
                }
                Text(phase.text)
                    .contentTransition(Motion.content(.text))
                    .animation(Motion.animation(.micro), value: phase.text)
            }
            .animation(Motion.animation(.micro), value: phase.progressing)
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

    @ViewBuilder private func actions(_ presentation: ChatSessionPresentation, stopTurn: ConversationModel.Turn?) -> some View {
        if let turn = stopTurn {
            let key = turn.sessionID + "-" + turn.id
            let stopping = turn.state == "cancel_pending"
            let armed = armedStop == key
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
            .opacity(armed || stopping ? 1 : 0.55)
            .animation(Motion.animation(.micro), value: armed)
            .disabled(stopping || model.busy || model.retryInterruptAvailable || model.isReadOnly || !armed || model.connection != .connected)
            .accessibilityIdentifier("conversation-stop-\(turn.sessionID)-\(turn.id)")
            .transition(Motion.appear)
        }
        let directBuiltin = model.canType && model.draftPictures.isEmpty
            ? SlashCommandQuery.parseBuiltin(draft: model.draft)
            : nil
        let enabled = directBuiltin != nil || inputAction() == .send
        Button {
            if let directBuiltin {
                runBuiltinSlashCommand(directBuiltin)
            } else {
                submitDraft()
            }
        } label: {
            Image(systemName: "arrow.up").font(.system(size: 16, weight: .semibold))
        }
        .buttonStyle(ChatPrimaryButtonStyle(icon: true))
        .help(presentation.sendReason ?? "发送").accessibilityLabel("发送")
        .disabled(!enabled).accessibilityIdentifier("conversation-send")
    }

    private func handleSlashItemSelection(_ item: SlashCommandItem) {
        if item.category == .builtin, let command = BuiltinSlashCommand(rawValue: item.name) {
            runBuiltinSlashCommand(command)
        } else {
            model.completeSlashCommand(item)
        }
    }

    private func runBuiltinSlashCommand(_ command: BuiltinSlashCommand) {
        let openSettings = badgeEditAction
        let focus = focusSession
        Task {
            _ = await model.executeBuiltinSlashCommand(
                command,
                onStartNewSession: { await model.startChat(focus: focus, forceNew: true) },
                onOpenModelSettings: openSettings
            )
        }
    }

    private func handleSlashKeyAction(_ action: SlashCommandKeyAction) {
        switch action {
        case .moveUp:
            model.moveSlashSelection(-1)
        case .moveDown:
            model.moveSlashSelection(1)
        case .complete:
            if let selected = model.selectedSlashCommand {
                model.completeSlashCommand(selected)
            }
        case .dismiss:
            model.dismissSlashMenu()
        }
    }

    private func handleComposerReturn(presentation: ChatSessionPresentation) {
        if model.isSlashMenuOpen, let selected = model.selectedSlashCommand {
            handleSlashItemSelection(selected)
            return
        }
        if model.canType, model.draftPictures.isEmpty,
           let builtin = SlashCommandQuery.parseBuiltin(draft: model.draft) {
            runBuiltinSlashCommand(builtin)
            return
        }
        switch inputAction() {
        case .send: submitDraft()
        case .explain:
            if presentation.sendReason != nil { emphasis += 1 }
        case .ignore, .native: break
        }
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
                .contentTransition(Motion.content(.text))
                .animation(Motion.animation(.micro), value: status.text)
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
                ZStack {
                    notices(banner)
                        .id(banner)
                        .transition(Motion.appear)
                }
                .animation(Motion.animation(.micro), value: banner)
                .font(.system(size: Metrics.chatNote)).buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .padding(.vertical, 10)
                .frame(width: ChatLayout.readingWidth(width))
                .frame(maxWidth: .infinity)
                .background(banner.tone.hint(dark: dark) ?? .clear)
                .background(ChatPalette.surface(.paper, dark: dark))
                .overlay(alignment: .bottom) { Hairline() }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("conversation-banner")
                #if DEBUG
                .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { measureBanner?($0) }
                #endif
                .transition(Motion.banner(.top))
            }
        }
        .clipped()
        .zIndex(1)
        .motionPresence(presentation.banner != nil)
    }

    private func startButton(_ title: String, forceNew: Bool = false) -> some View {
        let starting = model.busy && model.retryStartAvailable
        return Button {
            Task { await model.startChat(focus: focusSession, forceNew: forceNew) }
        } label: {
            HStack(spacing: Space.xs) {
                if starting { progressMark.transition(Motion.fade) }
                Text(starting ? "正在开始…" : title)
                    .contentTransition(Motion.content(.text))
                    .animation(Motion.animation(.micro), value: starting)
            }
        }
        .disabled(model.busy || model.connection != .connected)
        .accessibilityIdentifier(forceNew ? "conversation-start-empty-recovery" : "conversation-start")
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
                        if !brief.isEmpty {
                            Text(brief)
                                .multilineTextAlignment(.center)
                                .lineLimit(3)
                                .frame(maxWidth: 420)
                        }
                        if model.selectedSupervisorIsArchived {
                            Text("这位主管已归档")
                            Button("取消归档") { model.unarchiveSupervisor(bot.id) }
                                .buttonStyle(ChatSecondaryButtonStyle())
                                .accessibilityIdentifier("conversation-unarchive-supervisor")
                        } else if page == .empty {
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
                ConversationMotion.testProbe(LazyVStack(alignment: .leading, spacing: Space.l) {
                    ForEach(model.timeline, id: \.viewID) { item in
                        timelineRow(item, drawnByTurns: drawnByTurns, drawn: drawn, width: readingWidth, presentation: presentation)
                    }
                })
                .animation(Motion.animation(.standard), value: model.timeline.map(\.viewID))
                .id(ConversationMotion.Block.of(sessionID: model.selectedSessionID, reading: model.timelineReading))
                if page != .waiting, page != .failed, model.isUnresumableEmptyInterruptedSession,
                   model.startTitle != nil || (model.busy && model.retryStartAvailable) {
                    startButton("开始新对话", forceNew: true)
                        .buttonStyle(ChatSecondaryButtonStyle())
                        .frame(maxWidth: .infinity)
                }
                if presentation.input == .ended { endedSession }
            }
            .frame(width: readingWidth, alignment: .leading)
            .frame(maxWidth: .infinity, alignment: .center)
            .padding(.top, Space.l)
            .padding(.bottom, Metrics.chatTimelineBottom)
            Color.clear.frame(height: 1).id("conversation-bottom")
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
        .measuresScroll()
        // Distinguish user scrolling from content growth so new bubbles, streaming wraps,
        // tool expansions, and settled Markdown do not detach a reader at the bottom.
        .onScrollGeometryChange(for: TimelineFollow.ScrollSnapshot.self) { geo in
            guard geo.contentSize.height.isFinite, geo.visibleRect.maxY.isFinite else {
                return TimelineFollow.ScrollSnapshot(contentHeight: .infinity, visibleMaxY: .infinity)
            }
            return TimelineFollow.ScrollSnapshot(
                contentHeight: (geo.contentSize.height * 2).rounded() / 2,
                visibleMaxY: (geo.visibleRect.maxY * 2).rounded() / 2
            )
        } action: { old, new in
            var next = follow
            let userScrolling = scrollPhase == .interacting || scrollPhase == .decelerating
            let shouldScroll = next.geometryChanged(from: old, to: new, userScrolling: userScrolling)
            if next != follow { follow = next }
            if shouldScroll && latestScroll == nil {
                followToBottom(proxy, throttled: ConversationMotion.isStreaming(model.currentTurns))
            }
        }
        .onScrollPhaseChange { _, phase, context in
            scrollPhase = phase
            let distance = context.geometry.contentSize.height - context.geometry.visibleRect.maxY
            if phase == .interacting {
                latestScroll = nil
                cancelTrailingScroll()
                var next = follow
                next.moved(distance: distance)
                if next != follow { follow = next }
            } else if phase == .idle, distance.isFinite, distance <= TimelineFollow.slack {
                var next = follow
                next.moved(distance: distance)
                if next != follow { follow = next }
            }
        }
        // 只在本来就在底部、或自己刚发了消息时跟到底；不在底部只出「↓ 新消息」。
        .onChange(of: model.timeline.map(\.viewID)) { old, new in
            let added = Set(new).subtracting(old)
            guard !added.isEmpty else { return }
            let ownMessage = model.currentEchoes.contains { added.contains("msg-" + $0.id) }
            if ownMessage || latestScroll == nil { arrived(proxy, ownMessage: ownMessage) }
        }
        .background {
            if let active = model.currentTurns.last(where: { $0.state == "running" }) {
                StreamFollowObserver(stream: active.stream) {
                    streamedChunkArrived(proxy)
                }
            }
        }
        // 换一个对话：读完直接落在底部，不从顶部滚下来。
        .onChange(of: model.timelineReading) { _, reading in
            guard reading == .none else { return }
            cancelTrailingScroll()
            var next = follow
            next.landed()
            if next != follow { follow = next }
            streamScrollThrottle.reset()
            proxy.scrollTo("conversation-bottom", anchor: .bottom)
        }
        .onDisappear {
            cancelTrailingScroll()
        }
        .overlay(alignment: .bottom) {
            let latestAction = latestScroll == nil ? follow.latestAction : nil
            let showsLatest = latestAction != nil
            VStack {
                if let latestAction {
                    Button {
                        let request = UUID()
                        latestScroll = request
                        cancelTrailingScroll()
                        var next = follow
                        next.landed()
                        if next != follow { follow = next }
                        withAnimation(Motion.scroll) {
                            proxy.scrollTo("conversation-bottom", anchor: .bottom)
                        } completion: {
                            if latestScroll == request { latestScroll = nil }
                        }
                    } label: {
                        Label(latestAction == .newMessages ? "有新消息" : "回到最新", systemImage: "arrow.down")
                    }
                    .buttonStyle(ChatSecondaryButtonStyle(capsule: true))
                    .accessibilityIdentifier(latestAction == .newMessages ? "conversation-new-messages" : "conversation-scroll-bottom")
                    .padding(.bottom, Space.xxs)
                    .transition(Motion.appear)
                }
            }
            .offset(y: (showsLatest || Motion.reduced) ? 0 : Motion.rise)
            .motionPresence(showsLatest, tier: .quick)
        }
    }

    private func footer(width: CGFloat, presentation: ChatSessionPresentation) -> some View {
        let canRetryStop = model.retryInterruptAvailable && !model.busy
        let showsHistoryFailure = model.historyRead == .failed && model.chatPage == .messages
        let showsReadOnly = presentation.input == .readOnly && presentation.banner != .lease
        let hasFooter = presentation.fallbackPhase != nil || showsHistoryFailure
            || model.chatFooter != nil || canRetryStop || showsReadOnly
        return VStack(spacing: 0) {
            if hasFooter {
                VStack(alignment: .leading, spacing: Space.xs) {
                    if let phase = presentation.fallbackPhase {
                        phaseLine(phase).padding(.bottom, Space.xs)
                    }
                    if showsHistoryFailure {
                        noticeLine(ChatStatus(.failure, "对话历史读取失败")) {
                            Button("重新读取对话历史") { Task { await model.retryHistory() } }
                        }
                    }
                    if let message = model.chatFooter {
                        if message == ConversationModel.turnStatusNotice {
                            HStack(spacing: Space.xs) {
                                progressMark
                                Text(message)
                                    .contentTransition(Motion.content(.text))
                                    .animation(Motion.animation(.micro), value: message)
                            }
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
                    if showsReadOnly {
                        if model.selectedSupervisorIsArchived, let botID = model.selectedBotID {
                            noticeLine(ChatStatus(.warning, "这位主管已归档，当前只读回看历史")) {
                                Button("取消归档") { model.unarchiveSupervisor(botID) }
                                    .accessibilityIdentifier("conversation-unarchive-supervisor")
                            }
                            .padding(.bottom, Space.xs)
                        } else {
                            StatusLabel(ChatStatus(.warning, "这段对话只能查看")).padding(.bottom, Space.xs)
                        }
                    }
                }
                .font(.system(size: Metrics.chatNote))
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .frame(width: ChatLayout.readingWidth(width), alignment: .leading)
                .transition(Motion.banner(.bottom))
            }
        }
        .clipped()
        .motionPresence(hasFooter, tier: .standard)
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

    private func imageDraft(width: CGFloat) -> some View {
        let size = max(1, min(width <= 540 ? 80 : 105, (ChatLayout.readingWidth(width) - 66) / 4))
        return VStack(alignment: .leading, spacing: 0) {
            if !model.draftPictures.isEmpty {
                HStack(spacing: 10) {
                    ForEach(Array(model.draftPictures.enumerated()), id: \.element.id) { index, picture in
                        PicturePreview(picture: picture, size: size)
                            .overlay(alignment: .topTrailing) {
                                Button { model.removePicture(picture.id) } label: {
                                    Image(systemName: "xmark").font(.system(size: 12, weight: .medium))
                                        .frame(width: 24, height: 24)
                                }
                                .buttonStyle(DraftPictureRemoveButtonStyle())
                                .focusable(interactions: .activate).accessibilityLabel("移除第 \(index + 1) 张图片")
                                .disabled(model.pictureAccessIssue != nil).offset(x: 5, y: -5)
                            }
                            .transition(Motion.insert(.quick))
                    }
                }
                .padding(.bottom, Space.xs)
                .animation(Motion.animation(.quick), value: model.draftPictures.map(\.id))
                .transition(Motion.insert(.quick))
            }
        }
        .motionPresence(!model.draftPictures.isEmpty, tier: .quick)
    }

    private var badgeEditAction: (() -> Void)? {
        guard allowsBotEditing,
              !model.selectedSupervisorIsArchived,
              !model.isReadOnly,
              let bot = model.selectedBot else { return nil }
        return {
            if let onEditBot {
                onEditBot(bot)
            } else {
                editingBot = EditingBot(bot: bot)
            }
        }
    }

    private func composer(width: CGFloat, presentation: ChatSessionPresentation) -> some View {
        let shape = RoundedRectangle(cornerRadius: Metrics.chatComposerRadius, style: .continuous)
        let stopTurn = model.activeTurn.flatMap { ["running", "cancel_pending"].contains($0.state) ? $0 : nil }
        let hasImportantNotice = presentation.sendReason != nil || model.restartIssueNotice != nil
        let runtimeBadge = model.composerRuntimeBadge
        return VStack(alignment: .leading, spacing: 0) {
            imageDraft(width: width)
            PictureEditor(model: model, editing: $editing, focusSession: focusSession) {
                handleComposerReturn(presentation: presentation)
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
            .padding(.bottom, Space.xs)
            HStack(spacing: Space.xs) {
                Button(action: pickPictures) {
                    Image(systemName: "plus").frame(width: 14, height: 30)
                }
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .accessibilityLabel("添加图片").help("添加图片")
                .disabled(model.pictureAccessIssue != nil)

                HStack(spacing: Space.xs) {
                    if let reason = presentation.sendReason {
                        let emphasized = emphasis > 0
                        Text(reason).font(.system(size: Metrics.chatCaption)).fixedSize(horizontal: false, vertical: true)
                            .foregroundStyle(emphasized || model.pictureIssue != nil || model.pictureBlock != nil ? ShellPalette.warningText(dark) : ChatPalette.ink(.secondary, dark: dark))
                            .accessibilityIdentifier("conversation-send-reason")
                            .contentTransition(Motion.content(.text))
                            .animation(Motion.animation(.micro), value: reason)
                            .animation(Motion.animation(.micro), value: emphasized)
                            .transition(Motion.fade)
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
                    } else if !hasImportantNotice {
                        if let badge = runtimeBadge {
                            ComposerRuntimeBadgeView(
                                badge: badge,
                                dark: dark,
                                onTap: badgeEditAction
                            )
                            .transition(Motion.fade)
                        }
                        if model.canSend {
                            Text("回车发送 · Shift+回车换行")
                                .font(.system(size: Metrics.chatCaption))
                                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                .lineLimit(1)
                                .truncationMode(.tail)
                                .layoutPriority(-1)
                                .transition(Motion.fade)
                        }
                    }
                }
                .motionPresence(presentation.sendReason != nil, tier: .micro)
                Spacer(minLength: 0)
                HStack(spacing: Space.xs) {
                    actions(presentation, stopTurn: stopTurn)
                }
                .motionPresence(stopTurn != nil, tier: .quick)
                .task(id: stopTurn?.key) {
                    armedStop = nil
                    guard let turn = stopTurn else { return }
                    let start = ContinuousClock.now
                    do { try await Task.sleep(for: ComposerKeys.stopGuard) } catch { return }
                    guard !Task.isCancelled, let active = model.activeTurn, active.key == turn.key,
                          ChatInput.canStop(state: active.state, elapsed: start.duration(to: .now)) else { return }
                    armedStop = turn.sessionID + "-" + turn.id
                }
            }
        }
        .padding(.leading, Space.m).padding(.trailing, Space.s)
        .padding(.top, Metrics.chatComposerTop).padding(.bottom, Metrics.chatComposerBottom)
        .frame(width: ChatLayout.readingWidth(width))
        .background(ChatPalette.composer(dark), in: shape)
        .overlay {
            shape.strokeBorder(
                ChatPalette.composerEdge(focused: editing, dark: dark)
                    .opacity(editing ? (dark ? 0.58 : 0.45) : 1),
                lineWidth: 1
            )
            .animation(Motion.animation(.micro), value: editing)
            .allowsHitTesting(false)
        }
        .shadow(color: .black.opacity(editing ? (dark ? 0.24 : 0.11) : (dark ? 0.14 : 0.06)),
                radius: editing ? 12 : 8, y: editing ? 3 : 2)
        .animation(Motion.animation(.micro), value: editing)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("conversation-composer")
        #if DEBUG
        .onGeometryChange(for: CGSize.self) { $0.size } action: { measureComposer?($0) }
        #endif
        .overlay(alignment: .top) {
            let candidates = model.slashCandidates
            if !candidates.isEmpty {
                SlashCommandPopover(
                    items: candidates,
                    selectedIndex: model.slashSelectedIndex,
                    dark: dark,
                    onSelect: handleSlashItemSelection,
                    onHover: { model.selectSlashIndex($0) }
                )
                .frame(width: ChatLayout.readingWidth(width))
                .padding(.bottom, Space.xs)
                .alignmentGuide(.top) { $0[.bottom] }
                .transition(Motion.popover)
            }
        }
        .onKeyPress(keys: [.upArrow, .downArrow, .tab, .escape]) { press in
            guard model.isSlashMenuOpen else { return .ignored }
            switch press.key {
            case .upArrow:
                handleSlashKeyAction(.moveUp)
                return .handled
            case .downArrow:
                handleSlashKeyAction(.moveDown)
                return .handled
            case .tab:
                guard !press.modifiers.contains(.shift) else { return .ignored }
                handleSlashKeyAction(.complete)
                return .handled
            case .escape:
                handleSlashKeyAction(.dismiss)
                return .handled
            default:
                return .ignored
            }
        }
        .slashCommandKeyMonitor(
            active: model.isSlashMenuOpen,
            editorID: model.editorID,
            onAction: handleSlashKeyAction
        )
        .padding(.top, Space.xs).padding(.bottom, Space.l)
        .zIndex(model.isSlashMenuOpen ? 2 : 0)
    }

    private func decisionDrawer(_ decision: AnpaiAPI.Decision, size: CGSize) -> some View {
        let height = min(size.height * 0.5, decisionCardSize?.height ?? size.height * 0.5)
        return ScrollView {
            DecisionCard(model: model, decision: decision, inChat: true, projectName: projectName,
                         onOpenAll: onOpenAllDecisions)
                .id(decision.id)
                .onGeometryChange(for: CGSize.self) { $0.size } action: { measured in
                    if let previous = decisionCardSize, previous.width == measured.width {
                        if measured.height < previous.height {
                            withAnimation(Motion.exit(.standard)) { decisionCardSize = measured }
                        } else {
                            withAnimation(Motion.animation(.standard)) { decisionCardSize = measured }
                        }
                    } else {
                        decisionCardSize = measured
                    }
                }
        }
        .frame(width: ChatLayout.readingWidth(size.width), height: height)
        .padding(.top, Space.xs)
        .accessibilityIdentifier("conversation-expanded-decision")
    }

    private func content(size: CGSize) -> some View {
        let width = size.width
        let presentation = ChatSessionPresentation(model)
        let hasRecovered = model.inboxRecoveryConfirmation != nil
        let hasDrawer = model.expandedDecision != nil
        return VStack(spacing: 0) {
            banner(width: width, presentation: presentation)
            SupervisorWorkersBar(model: model)
            VStack(spacing: 0) {
                if let confirmation = model.inboxRecoveryConfirmation {
                    StatusLabel(ChatStatus(.success, confirmation))
                        .font(.system(size: Metrics.chatNote))
                        .padding(.vertical, Space.xs)
                        .accessibilityIdentifier("conversation-inbox-recovered")
                        .transition(Motion.banner(.top))
                }
            }
            .clipped()
            .motionPresence(hasRecovered, tier: .standard)
            timeline(presentation)
                .padding(.top, presentation.banner != nil ? Space.s : 0)
                .motionPresence(presentation.banner != nil, tier: .standard)
                .clipped()
                #if DEBUG
                .onGeometryChange(for: CGRect.self) { $0.frame(in: .global) } action: { measureTimeline?($0) }
                #endif
            footer(width: width, presentation: presentation)
            VStack(spacing: 0) {
                if let decision = model.expandedDecision {
                    decisionDrawer(decision, size: size)
                        .transition(Motion.drawer)
                }
            }
            .clipped()
            .motionPresence(hasDrawer, tier: .standard)
            if presentation.input == .editable {
                composer(width: width, presentation: presentation)
                    .task(id: model.editorID) { await model.refreshPictures() }
                    .onChange(of: model.selectedSession?.state) { Task { await model.refreshPictures() } }
            }
        }
        .onChange(of: model.expandedDecision?.id) { _, _ in decisionCardSize = nil }
        .onChange(of: model.selectedSessionID) { _, id in
            confirmResume = false
            emphasis = 0
            cancelTrailingScroll()
            streamScrollThrottle.reset()
            scrollPhase = .idle
            follow = TimelineFollow()
            latestScroll = nil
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
        .sheet(item: $editingBot) { item in
            let archived = model.isSupervisorArchived(item.bot.id)
            BotEditor(
                client: model.client,
                bot: item.bot,
                isArchived: archived,
                onToggleArchive: {
                    if archived { model.unarchiveSupervisor(item.bot.id) }
                    else { model.archiveSupervisor(item.bot.id) }
                }
            ) { saved in
                model.savedBot(saved)
            }
        }
    }
}

private struct ComposerRuntimeBadgeButtonStyle: ButtonStyle {
    let dark: Bool

    func makeBody(configuration: Configuration) -> some View {
        ComposerRuntimeBadgeButtonBody(configuration: configuration, dark: dark)
    }
}

private struct ComposerRuntimeBadgeButtonBody: View {
    let configuration: ButtonStyleConfiguration
    let dark: Bool
    @State private var hovered = false
    @Environment(\.isEnabled) private var enabled

    var body: some View {
        let fill = ButtonFill(selected: false, hovered: hovered && enabled, pressed: configuration.isPressed && enabled)
        let background: Color = switch fill {
        case .pressed: ChatPalette.rowPress(dark)
        case .hovered: ChatPalette.rowHover(dark)
        case .selected, .idle: ChatPalette.surface(.hover, dark: dark)
        }
        let border = fill == .idle ? ChatPalette.line(dark) : ChatPalette.edge(dark)
        configuration.label
            .background(background, in: Capsule())
            .overlay(Capsule().strokeBorder(border, lineWidth: 1))
            .contentShape(Capsule())
            .onHover { hovered = $0 }
            .animation(Motion.animation(fill.tier), value: fill)
    }
}

struct ComposerRuntimeBadgeView: View {
    let badge: ComposerRuntimeBadge
    let dark: Bool
    var onTap: (() -> Void)? = nil

    private var labelContent: some View {
        HStack(spacing: 4) {
            switch badge.brandIcon {
            case .liang(let sourceID):
                SourceLogo(id: sourceID, size: 12)
                    .accessibilityHidden(true)
            case .model(let brand):
                ModelBrandIcon(brand: brand, size: 12)
            case nil:
                EmptyView()
            }
            Text(verbatim: badge.cliTitle)
                .font(.system(size: Metrics.chatCaption, weight: .medium))
                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                .lineLimit(1)
                .fixedSize(horizontal: true, vertical: false)
            if !badge.model.isEmpty {
                Text("·")
                    .font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .fixedSize(horizontal: true, vertical: false)
                Text(verbatim: badge.model)
                    .font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    .lineLimit(1)
                    .truncationMode(.middle)
            }
            if let effort = badge.effortLabel {
                Text("·")
                    .font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .fixedSize(horizontal: true, vertical: false)
                Text(verbatim: effort)
                    .font(.system(size: Metrics.chatCaption, weight: .medium))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .lineLimit(1)
                    .fixedSize(horizontal: true, vertical: false)
            }
        }
        .padding(.horizontal, Space.xs)
        .frame(height: 26)
    }

    var body: some View {
        Group {
            if let onTap {
                Button(action: onTap) {
                    labelContent
                }
                .buttonStyle(ComposerRuntimeBadgeButtonStyle(dark: dark))
                .accessibilityLabel(badge.fullText)
                .accessibilityIdentifier("composer-runtime-badge")
            } else {
                labelContent
                    .background(ChatPalette.surface(.hover, dark: dark), in: Capsule())
                    .overlay(Capsule().strokeBorder(ChatPalette.line(dark), lineWidth: 1))
                    .accessibilityElement(children: .ignore)
                    .accessibilityLabel(badge.fullText)
                    .accessibilityIdentifier("composer-runtime-badge")
            }
        }
        .help(badge.tooltip)
    }
}

/// Hover turns red (`ChatTone.failure`), press responds on `.instant` (M27).
private struct DraftPictureRemoveButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        DraftPictureRemoveButtonBody(configuration: configuration)
    }
}

private struct DraftPictureRemoveButtonBody: View {
    let configuration: ButtonStyleConfiguration
    @State private var hovered = false
    @Environment(\.isEnabled) private var enabled
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let fill = ButtonFill(selected: false, hovered: hovered && enabled, pressed: configuration.isPressed && enabled)
        let background: Color = switch fill {
        case .pressed: ChatTone.failure.text(dark: false).opacity(0.85)
        case .hovered: ChatTone.failure.text(dark: false)
        case .selected, .idle: Color(hex: 0x323236).opacity(0.9)
        }
        configuration.label
            .foregroundStyle(.white)
            .background(background, in: Circle())
            .overlay(Circle().strokeBorder(ChatPalette.composer(dark), lineWidth: 2))
            .opacity(enabled ? 1 : 0.5)
            .contentShape(Circle())
            .onHover { hovered = $0 }
            .animation(Motion.animation(fill.tier), value: fill)
    }
}

/// Isolated observer for one active turn's streamed output (R2). Reading `stream.cachedText` here
/// keeps `ConversationView.body` and historical rows untouched while chunks arrive.
private struct StreamingTurnView<Content: View>: View {
    private struct CaretExit: Identifiable {
        let id = UUID()
        let message: ConversationModel.History
    }

    let turn: ConversationModel.Turn
    let stream: ConversationModel.TurnStreamState
    let stored: [ConversationModel.History]?
    let inHistory: Bool
    let width: CGFloat
    let showsCursor: Bool
    let dark: Bool
    @ViewBuilder let render: (ConversationMotion.Reply, Bool) -> Content
    @State private var caretExit: CaretExit?
    @State private var fadingCaret = false

    var body: some View {
        let cursorVisible = showsCursor && stored == nil && !inHistory
        let replies: [ConversationMotion.Reply] = if let stored {
            ConversationMotion.storedReplies(stored, of: turn)
        } else {
            // Read `stream.cachedText` directly inside this isolated view.
            streamedReplies(text: stream.cachedText)
        }
        ForEach(replies) { reply in
            render(reply, cursorVisible)
                .overlay(alignment: .topLeading) {
                    if reply.id == ConversationMotion.replyID(turn.id), let caretExit {
                        ConversationView.textWithCaret(caretExit.message, dark: dark)
                            .textRenderer(ReplyCaretOnly())
                            .font(.system(size: Metrics.chatBody))
                            .lineSpacing(5.5)
                            .fixedSize(horizontal: false, vertical: true)
                            .frame(maxWidth: max(120, width - Metrics.chatReplyPaddingX * 2), alignment: .leading)
                            .padding(.horizontal, Metrics.chatReplyPaddingX)
                            .padding(.vertical, Metrics.chatReplyPaddingY)
                            .opacity(fadingCaret ? 0 : 1)
                            .accessibilityHidden(true)
                            .allowsHitTesting(false)
                            .task(id: caretExit.id) {
                                withAnimation(Motion.exit(.fade)) {
                                    fadingCaret = true
                                } completion: {
                                    if self.caretExit?.id == caretExit.id { self.caretExit = nil }
                                }
                            }
                    }
                }
        }
        .onChange(of: cursorVisible) { wasVisible, visible in
            if wasVisible, !visible, !stream.cachedText.isEmpty {
                fadingCaret = false
                caretExit = CaretExit(message: streamedMessage(stream.cachedText))
            } else if visible {
                caretExit = nil
            }
        }
    }

    private func streamedReplies(text: String) -> [ConversationMotion.Reply] {
        guard !inHistory, !text.isEmpty else { return [] }
        let message = streamedMessage(text)
        return [ConversationMotion.Reply(id: message.id, message: message)]
    }

    private func streamedMessage(_ text: String) -> ConversationModel.History {
        let id = ConversationMotion.replyID(turn.id)
        return .init(id: id, text: text, outgoing: false, turnID: turn.id)
    }
}

/// The stored body is immediately readable. Only the caret from the last streamed line fades.
private struct ReplyCaret: TextAttribute {}

private struct ReplyCaretOnly: TextRenderer {
    func draw(layout: Text.Layout, in context: inout GraphicsContext) {
        for line in layout {
            for run in line where run[ReplyCaret.self] != nil {
                context.draw(run)
            }
        }
    }
}

/// Observes only the active turn's monotonic `textVersion` counter (R1/R4) so scroll-follow
/// never allocates or diffs full reply strings on chunk arrival.
private struct StreamFollowObserver: View {
    let stream: ConversationModel.TurnStreamState
    let onChunk: () -> Void

    var body: some View {
        Color.clear
            .frame(width: 0, height: 0)
            .accessibilityHidden(true)
            .onChange(of: stream.textVersion) { _, _ in onChunk() }
    }
}

/// Left-aligned custom disclosure row for tool steps (U-16): icon + summary + duration + trailing chevron.
private struct ToolStepsDisclosure: View {
    let turn: ConversationModel.Turn
    let title: String
    let status: String?
    let duration: String?
    let dark: Bool
    @State private var expanded = false

    var body: some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            Button {
                if expanded {
                    withAnimation(Motion.exit(.standard)) { expanded = false }
                } else {
                    withAnimation(Motion.animation(.standard)) { expanded = true }
                }
            } label: {
                HStack(spacing: Space.xs) {
                    Image(systemName: "list.bullet")
                        .font(.system(size: 13))
                        .frame(width: 15, height: 15)
                        .accessibilityHidden(true)
                    Text(verbatim: title)
                        .contentTransition(Motion.content(.text))
                        .animation(Motion.animation(.micro), value: title)
                    if let status {
                        Text(verbatim: "· " + status)
                            .contentTransition(Motion.content(.text))
                            .animation(Motion.animation(.micro), value: status)
                    }
                    if let duration {
                        Text(verbatim: "· " + duration).monospacedDigit()
                            .contentTransition(Motion.content(.text))
                            .animation(Motion.animation(.micro), value: duration)
                    }
                    Image(systemName: "chevron.right")
                        .font(.system(size: 11, weight: .medium))
                        .motionDisclosureRotation(expanded)
                        .accessibilityHidden(true)
                }
                .lineLimit(1)
                .padding(.vertical, 2)
                .contentShape(Rectangle())
            }
            .buttonStyle(TextButtonStyle())
            .accessibilityValue(expanded ? "已展开" : "已收起")
            if expanded {
                VStack(alignment: .leading, spacing: Space.xs) {
                    ForEach(turn.tools, id: \.eventID) { tool in
                        ToolResultRow(tool: tool, dark: dark)
                    }
                }
                .padding(.leading, Space.s)
                .padding(.vertical, Space.xs)
                .overlay(alignment: .leading) {
                    Rectangle().fill(ChatPalette.line(dark)).frame(width: 1)
                        .accessibilityHidden(true)
                }
                .animation(Motion.animation(.standard), value: turn.tools.map(\.eventID))
                .clipped()
                .transition(Motion.fade)
            }
        }
    }
}

private struct ToolResultRow: View {
    let tool: ToolActivity
    let dark: Bool
    @State private var expandedResult = false

    private var exceedsSixLines: Bool {
        tool.result.split(separator: "\n", omittingEmptySubsequences: false).count > 6 || tool.result.count > 360
    }

    var body: some View {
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
                    .lineLimit(expandedResult ? nil : 6)
                    .textSelection(.enabled)
                    .fixedSize(horizontal: false, vertical: true)
                if exceedsSixLines {
                    Button(expandedResult ? "收起" : "展开全部") {
                        if expandedResult {
                            withAnimation(Motion.exit(.standard)) { expandedResult = false }
                        } else {
                            withAnimation(Motion.animation(.standard)) { expandedResult = true }
                        }
                    }
                    .buttonStyle(TextButtonStyle())
                    .font(.system(size: Metrics.chatCaption))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                }
            }
        }
        .transition(Motion.fade)
    }
}

struct DecisionsView: View {
    let model: ConversationModel
    var projectName: String? = nil
    #if DEBUG
    var measureCard: ((CGSize) -> Void)?
    var measureTabs: ((CGSize) -> Void)?
    #endif
    @State private var tab = DecisionRow.Tab.open
    /// The pending cards this visit opened with, in order; see `DecisionRow.pendingRows`.
    @State private var kept: [String] = []
    private struct Jump: Equatable {
        let decisionID: String
        let tab: DecisionRow.Tab
        let generation = UUID()
    }
    @State private var jump: Jump?
    @Namespace private var tabIndicator
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let connectionBanner = model.connection.displayText
        let readLine = DecisionRow.readLine(model.decisionsReadState, reread: model.snapshotReread)
        let initialReading = model.decisionsReadState == .reading && model.connection != .unavailable && model.decisions.isEmpty
        GeometryReader { geometry in
            let readingWidth = ChatLayout.readingWidth(geometry.size.width)
            VStack(spacing: 0) {
                VStack(spacing: 0) {
                    if let connection = connectionBanner {
                        HStack(spacing: Space.s) {
                            StatusLabel(ChatStatus(.failure, connection))
                                .contentTransition(Motion.content(.text))
                                .animation(Motion.animation(.micro), value: connection)
                            Spacer(minLength: 0)
                            Button("检查连接") { Task { await model.checkConnection() } }
                                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                                .disabled(model.probing)
                        }
                        .font(.system(size: Metrics.chatNote))
                        .padding(.vertical, 10)
                        .frame(width: readingWidth)
                        .frame(maxWidth: .infinity)
                        .background(ChatTone.failure.hint(dark: dark) ?? .clear)
                        .overlay(alignment: .bottom) { Hairline() }
                        .transition(Motion.banner(.top))
                    }
                }
                .clipped()
                .motionPresence(connectionBanner != nil, tier: .standard)
                HStack(spacing: Space.m) {
                    tabButton("待定", count: model.pendingDecisionCount, .open, id: "decisions-tab-open")
                    tabButton("已定", count: model.settledDecisions.isEmpty ? nil : model.settledDecisions.count, .settled, id: "decisions-tab-settled")
                    Spacer(minLength: 0)
                }
                .animation(Motion.animation(.quick), value: tab)
                .frame(width: readingWidth, alignment: .leading)
                .padding(.top, 20)
                #if DEBUG
                .onGeometryChange(for: CGSize.self) { $0.size } action: { measureTabs?($0) }
                #endif
                .frame(maxWidth: .infinity)
                .overlay(alignment: .bottom) { Hairline() }
                ScrollViewReader { proxy in
                    ScrollView {
                        VStack(alignment: .leading, spacing: Space.m) {
                            if let line = readLine {
                                Group {
                                    switch line {
                                    case .rereading:
                                        Text("有决定没读出来，正在重新读取").foregroundStyle(ShellPalette.soft(dark))
                                    case .unreadable(let count):
                                        HStack(spacing: Space.xs) {
                                            Text("有 \(count) 个决定没读出来")
                                            Button("重新读取") { Task { await model.rereadSnapshot() } }
                                                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                                                .accessibilityIdentifier("decisions-snapshot-reread")
                                        }
                                        .foregroundStyle(ShellPalette.blockedText(dark))
                                        .accessibilityIdentifier("decisions-snapshot-failures")
                                    }
                                }
                                .transition(Motion.fade)
                            }
                            LoadingSlot(owner: "decisions-page", reading: initialReading) {
                                Text("正在读取…").foregroundStyle(ShellPalette.soft(dark))
                                    .padding(.top, Space.s)
                            } content: {
                                Group {
                                    if tab == .open {
                                        let rows = DecisionRow.pendingRows(model.decisions, kept: kept)
                                        LazyVStack(alignment: .leading, spacing: Space.m) {
                                            ForEach(rows, id: \.decision.id) { row in
                                                VStack(alignment: .leading, spacing: 0) {
                                                    switch row {
                                                    case .card(let decision):
                                                        card(decision).transition(Motion.fade)
                                                    case .departed(let decision):
                                                        departed(decision).transition(Motion.fade)
                                                    }
                                                }
                                                .animation(Motion.animation(.standard), value: row.isDeparted)
                                                .id(row.decision.id)
                                            }
                                            if rows.isEmpty, let line = emptyLine(.open) {
                                                Text(line).foregroundStyle(ShellPalette.soft(dark))
                                                    .padding(.top, Space.s)
                                                    .transition(Motion.fade)
                                            }
                                        }
                                        .animation(Motion.animation(.standard), value: rows.map(\.isDeparted))
                                        .transition(Motion.fade)
                                    } else {
                                        LazyVStack(alignment: .leading, spacing: Space.m) {
                                            ForEach(model.settledDecisions, id: \.id) { decision in
                                                card(decision).id(decision.id)
                                            }
                                            if model.settledDecisions.isEmpty, let line = emptyLine(.settled) {
                                                Text(line).foregroundStyle(ShellPalette.soft(dark))
                                                    .padding(.top, Space.s)
                                                    .transition(Motion.fade)
                                            }
                                        }
                                        .transition(Motion.fade)
                                    }
                                }
                                .animation(Motion.animation(.fade), value: tab)
                                .task(id: jump?.generation) {
                                    guard let target = jump, target.tab == tab else { return }
                                    await Task.yield()
                                    guard !Task.isCancelled, jump == target else { return }
                                    withAnimation(Motion.scroll) { proxy.scrollTo(target.decisionID, anchor: .top) }
                                    do { try await Task.sleep(for: .milliseconds(800)) } catch { return }
                                    if jump == target { jump = nil }
                                }
                            }
                        }
                        .frame(width: readingWidth, alignment: .leading)
                        .motionPresence(readLine != nil, tier: .standard)
                        .padding(.vertical, Space.m)
                        .frame(maxWidth: .infinity)
                        .background { OverlayScrollers().accessibilityHidden(true) }
                    }
                    .onAppear { kept = model.openDecisions.map(\.id); focus() }
                    .onChange(of: model.focusedDecisionID) { _, _ in focus() }
                    .onChange(of: model.decisions) { _, decisions in
                        kept += decisions.filter { $0.state == "open" && !kept.contains($0.id) }.map(\.id)
                        focus()
                    }
                }
            }
        }
    }

    private func emptyLine(_ tab: DecisionRow.Tab) -> String? {
        DecisionRow.emptyLine(tab, state: model.decisionsReadState, reachable: model.connection != .unavailable, waited: false)
    }

    private func tabButton(_ title: String, count: Int?, _ value: DecisionRow.Tab, id: String) -> some View {
        let dark = scheme == .dark
        let selected = tab == value
        return Button { select(value) } label: {
            VStack(spacing: Space.xs) {
                HStack(spacing: Space.xxs) {
                    Text(title)
                        .font(.system(size: Metrics.chatBody, weight: selected ? .semibold : .medium))
                    if let count {
                        Text(String(count)).monospacedDigit()
                            .contentTransition(Motion.content(.number(Double(count))))
                            .animation(Motion.animation(.quick), value: count)
                            .font(.system(size: Metrics.chatCaption, weight: .semibold))
                            .foregroundStyle(selected ? ChatPalette.ink(.primary, dark: dark) : ChatPalette.ink(.mute, dark: dark))
                            .padding(.horizontal, 6).padding(.vertical, 1)
                            .background(ChatPalette.surface(.hover, dark: dark), in: Capsule())
                            .transition(Motion.popover)
                    }
                }
                .foregroundStyle(selected ? ChatPalette.ink(.primary, dark: dark) : ChatPalette.ink(.secondary, dark: dark))
                .animation(Motion.animation(.micro), value: selected)
                .padding(.horizontal, Space.xs)
                .frame(minHeight: 32)
                ZStack {
                    Color.clear.frame(height: 2)
                    if Motion.reduced {
                        Capsule().fill(ChatPalette.control(dark)).frame(height: 2)
                            .opacity(selected ? 1 : 0)
                            .animation(Motion.animation(.micro), value: selected)
                    } else if selected {
                        Capsule().fill(ChatPalette.control(dark)).frame(height: 2)
                            .motionMatched(id: "decisions-tab", in: tabIndicator)
                    }
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(ChatButtonStyle(radius: Metrics.radius))
        .accessibilityIdentifier(id)
        .accessibilityAddTraits(selected ? .isSelected : [])
    }

    /// Opening a tab starts it afresh: the pending tab drops the lines answered cards left.
    private func select(_ value: DecisionRow.Tab) {
        jump = nil
        tab = value
        kept = model.openDecisions.map(\.id)
    }

    /// An event jump opens the tab its decision is on and scrolls to it, once.
    private func focus() {
        guard let id = model.focusedDecisionID, let decision = model.decisions.first(where: { $0.id == id }) else { return }
        model.focusedDecisionID = nil
        let target: DecisionRow.Tab = decision.state == "open" ? .open : .settled
        if tab != target { select(target) }
        jump = Jump(decisionID: id, tab: target)
    }

    private func card(_ decision: AnpaiAPI.Decision) -> some View {
        DecisionCard(model: model, decision: decision, inChat: false, projectName: projectName,
                     highlighted: jump?.decisionID == decision.id)
            #if DEBUG
            .onGeometryChange(for: CGSize.self) { $0.size } action: { measureCard?($0) }
            #endif
    }

    private func departed(_ decision: AnpaiAPI.Decision) -> some View {
        Text(DecisionRow.departedLine(decision)).font(.system(size: 13)).foregroundStyle(ShellPalette.soft(scheme == .dark))
            .padding(Space.m).frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.secondary.opacity(0.04), in: RoundedRectangle(cornerRadius: 10))
    }
}

private struct DecisionCard: View {
    let model: ConversationModel
    let decision: AnpaiAPI.Decision
    let inChat: Bool
    var projectName: String? = nil
    var onOpenAll: (() -> Void)? = nil
    var highlighted = false
    @Environment(\.colorScheme) private var scheme
    @FocusState private var optionFocus: Int?
    @State private var evidenceShown = false
    @State private var settledExpanded = false
    @State private var candidateDetailShown = false
    private var dark: Bool { scheme == .dark }
    private var externalLinks: OpenURLAction {
        OpenURLAction { DisplayText.safeLink($0) ? .systemAction : .discarded }
    }

    private var meta: DecisionRow.Meta {
        DecisionRow.meta(for: decision, bots: model.bots, events: model.events.ordered,
                         createdAt: model.decisionCreatedAt, projectName: projectName)
    }

    private var answerFeedback: String? {
        guard let message = model.answerMessage(decision.id) else { return nil }
        return model.answerPhase(for: decision.id) == .needsConfirmation ? message + "，请再确认一次" : message
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: Metrics.chatCardRadius, style: .continuous)
        VStack(alignment: .leading, spacing: Space.s) {
            if DecisionRow.showsOptions(decision) {
                eyebrow
                content()
                controls
            } else {
                VStack(alignment: .leading, spacing: Space.xs) {
                    HStack(alignment: .top, spacing: Space.s) {
                        Button {
                            if settledExpanded {
                                withAnimation(Motion.exit(.standard)) { settledExpanded = false }
                            } else {
                                withAnimation(Motion.animation(.standard)) { settledExpanded = true }
                            }
                        } label: {
                            settledHeader
                        }
                        .buttonStyle(TextButtonStyle())
                        .accessibilityHint("展开原问题、选项和依据")
                        .accessibilityValue(settledExpanded ? "已展开" : "已收起")
                        .frame(maxWidth: .infinity, alignment: .leading)
                        if inChat { closeButton }
                    }
                    if settledExpanded {
                        VStack(alignment: .leading, spacing: Space.xs) {
                            content(insideDetails: true)
                            ForEach(Array(decision.options.enumerated()), id: \.offset) { _, option in
                                Text(DisplayText.clean(option)).font(.system(size: Metrics.chatNote))
                                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.top, Space.xs)
                        .clipped()
                        .transition(Motion.fade)
                    }
                }
                if let answerFeedback { feedback(answerFeedback) }
            }
        }
        .motionPresence(answerFeedback != nil, tier: .micro)
        .padding(.horizontal, 20).padding(.vertical, 16)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(ChatPalette.surface(.card, dark: dark), in: shape)
        .overlay { shape.strokeBorder(ChatPalette.edge(dark)).allowsHitTesting(false) }
        .overlay {
            shape.strokeBorder(ChatPalette.focus(dark), lineWidth: 2)
                .background(shape.fill(ChatPalette.focus(dark).opacity(dark ? 0.12 : 0.06)))
                .opacity(highlighted ? 1 : 0)
                .animation(Motion.animation(.fade), value: highlighted)
                .allowsHitTesting(false)
        }
    }

    private var eyebrow: some View {
        let info = meta
        return HStack(spacing: Space.xs) {
            Label("要你定", systemImage: "tray")
                .font(.system(size: Metrics.chatNote, weight: .semibold))
                .foregroundStyle(ChatTone.warning.text(dark: dark))
            Text(verbatim: "· \(info.asker) · \(info.project) · \(info.time)")
                .font(.system(size: Metrics.chatCaption))
                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                .lineLimit(1)
                .truncationMode(.tail)
                .accessibilityIdentifier("decision-\(decision.id)-meta")
            Spacer(minLength: Space.xs)
            if inChat {
                if let onOpenAll {
                    Button("查看全部") { onOpenAll() }
                        .buttonStyle(TextButtonStyle())
                        .font(.system(size: Metrics.chatCaption))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                }
                closeButton
            }
        }
    }

    private var closeButton: some View {
        Button { model.closeExpandedDecision() } label: {
            Image(systemName: "xmark").frame(width: 24, height: 24).contentShape(Rectangle())
        }
        .buttonStyle(ChatButtonStyle())
        .accessibilityLabel("收起决定")
    }

    private func feedback(_ message: String) -> some View {
        Text(message).font(.system(size: 12)).foregroundStyle(ShellPalette.blockedText(dark))
            .fixedSize(horizontal: false, vertical: true)
            .contentTransition(Motion.content(.text))
            .animation(Motion.animation(.micro), value: message)
            .transition(Motion.insert(.micro))
    }

    @ViewBuilder private func content(insideDetails: Bool = false) -> some View {
        let links = externalLinks
        if let candidate = DecisionRow.candidate(decision) {
            Text(candidate.title).font(.system(size: 16, weight: .semibold)).foregroundStyle(ShellPalette.text(dark))
                .textSelection(.enabled)
            Text(candidate.source).font(.system(size: 12)).foregroundStyle(ShellPalette.soft(dark))
            ScrollView([.vertical, .horizontal]) {
                Text(DecisionRow.diffText(candidate.diff)).font(.system(size: 12, design: .monospaced))
                    .textSelection(.enabled).environment(\.openURL, links)
                    .frame(maxWidth: .infinity, alignment: .leading)
            }
            .frame(maxHeight: 260)
            .padding(Space.s)
            .background(ChatPalette.surface(.hover, dark: dark), in: RoundedRectangle(cornerRadius: Metrics.chatOptionRadius, style: .continuous))
            VStack(alignment: .leading, spacing: Space.xxs) {
                Button {
                    if candidateDetailShown {
                        withAnimation(Motion.exit(.standard)) { candidateDetailShown = false }
                    } else {
                        withAnimation(Motion.animation(.standard)) { candidateDetailShown = true }
                    }
                } label: {
                    HStack(spacing: Space.xxs) {
                        Text("详细")
                        Image(systemName: "chevron.right")
                            .font(.system(size: 10, weight: .medium))
                            .motionDisclosureRotation(candidateDetailShown)
                            .accessibilityHidden(true)
                    }
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                }
                .buttonStyle(TextButtonStyle())
                .accessibilityValue(candidateDetailShown ? "已展开" : "已收起")
                if candidateDetailShown {
                    Text(candidate.header).font(.system(size: 11)).foregroundStyle(ShellPalette.soft(dark))
                        .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
                        .clipped()
                        .transition(Motion.fade)
                }
            }.font(.system(size: 12))
        } else if let title = DecisionRow.cardTitle(decision) {
            Text(title).font(.system(size: 16, weight: .semibold)).foregroundStyle(ShellPalette.text(dark))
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
                VStack(alignment: .leading, spacing: Space.xs) {
                    ForEach(Array(decision.options.enumerated()), id: \.offset) { index, option in
                        optionRow(option, index: index, chosen: option == choice)
                    }
                }
                .disabled(phase.locksOptions)
            }
            HStack(spacing: Space.s) {
                if evidence != nil {
                    Button {
                        if evidenceShown {
                            withAnimation(Motion.exit(.standard)) { evidenceShown = false }
                        } else {
                            withAnimation(Motion.animation(.standard)) { evidenceShown = true }
                        }
                    } label: {
                        HStack(spacing: Space.xxs) {
                            Image(systemName: "doc.text").accessibilityHidden(true)
                            Text(evidenceShown ? "收起依据" : "查看依据")
                                .contentTransition(Motion.content(.text))
                                .animation(Motion.animation(.micro), value: evidenceShown)
                        }
                        .font(.system(size: 12))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .padding(.vertical, Space.xs).contentShape(Rectangle())
                    }
                    .buttonStyle(TextButtonStyle())
                    .fixedSize()
                    .accessibilityValue(evidenceShown ? "已展开" : "已收起")
                }
                Spacer(minLength: 0)
                if let answerFeedback { feedback(answerFeedback) }
                submitButton(submission, phase: phase)
            }
            .motionPresence(answerFeedback != nil, tier: .micro)
            if evidenceShown, let evidence {
                evidenceText(evidence, links: externalLinks)
                    .clipped()
                    .transition(Motion.fade)
            }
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

    private func submitButton(_ submission: DecisionRow.Submission, phase: ConversationModel.AnswerPhase) -> some View {
        let enabled = submission.action != nil
        let inFlight = [.confirming, .submitting, .checking].contains(phase)
        return Button {
            switch submission.action {
            case .confirm(let option): Task { await model.answer(decision, option: option) }
            case .retry: Task { await model.retryAnswer(decision.id) }
            case nil: break
            }
        } label: {
            HStack(spacing: Space.xs) {
                LoadingSlot(owner: decision.id + "-submit", reading: inFlight) {
                    if Motion.reduced {
                        Image(systemName: "clock").font(.system(size: 12)).accessibilityHidden(true)
                    } else {
                        ProgressView().controlSize(.small).accessibilityHidden(true)
                    }
                }
                .frame(width: 16)
                Text(submission.title)
                    .contentTransition(Motion.content(.text))
                    .animation(Motion.animation(.micro), value: submission.title)
            }
            .frame(minWidth: 112)
        }
        .buttonStyle(ChatPrimaryButtonStyle())
        .disabled(!enabled)
        .accessibilityIdentifier("decision-\(decision.id)-submit")
    }

    private func optionRow(_ option: String, index: Int, chosen: Bool) -> some View {
        let shape = RoundedRectangle(cornerRadius: Metrics.chatOptionRadius, style: .continuous)
        let recommended = DecisionRow.outlinesRecommend(option, in: decision)
        let outline = if chosen {
            ChatPalette.control(dark)
        } else if recommended {
            ChatTone.success.text(dark: dark).opacity(dark ? 0.45 : 0.35)
        } else {
            ChatPalette.edge(dark)
        }
        return Button {
            model.choose(option, for: decision.id)
            optionFocus = index
        } label: {
            HStack(spacing: Space.xs) {
                Image(systemName: chosen ? "largecircle.fill.circle" : "circle")
                    .contentTransition(Motion.content(.symbol))
                    .foregroundStyle(chosen ? ChatPalette.control(dark) : ChatPalette.ink(.secondary, dark: dark))
                    .animation(Motion.animation(.micro), value: chosen)
                    .accessibilityHidden(true)
                Text(DecisionRow.displayName(option, in: decision))
                    .font(.system(size: Metrics.chatList, weight: chosen ? .semibold : .regular))
                if recommended {
                    Text("推荐").font(.system(size: 11, weight: .medium))
                        .foregroundStyle(ChatTone.success.text(dark: dark))
                        .padding(.horizontal, Space.xs).padding(.vertical, 2)
                        .background(ChatTone.success.hint(dark: dark) ?? ChatPalette.surface(.hover, dark: dark), in: Capsule())
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, Space.s).padding(.vertical, Space.xs)
            .frame(minHeight: 46)
            .overlay {
                shape.strokeBorder(outline, lineWidth: chosen ? 1.5 : 1)
                    .animation(Motion.animation(.micro), value: chosen)
                    .allowsHitTesting(false)
            }
            .contentShape(shape)
        }
        .buttonStyle(ChatRowButtonStyle(selected: chosen))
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

    private var settledHeader: some View {
        let info = meta
        let title = DecisionRow.title(decision) ?? "决定"
        let source = DecisionRow.answerSource(decision)
        let answerSummary: String = {
            var parts: [String] = []
            if let answer = decision.answer {
                parts.append("你答：\(DecisionRow.displayName(answer, in: decision))")
            }
            if let status = DecisionRow.status(decision) {
                parts.append(status)
            }
            return parts.joined(separator: " · ")
        }()
        return HStack(alignment: .center, spacing: Space.s) {
            VStack(alignment: .leading, spacing: Space.xxs) {
                HStack(spacing: Space.xs) {
                    if inChat { Image(systemName: "tray").accessibilityHidden(true) }
                    Text(verbatim: title)
                        .font(.system(size: Metrics.chatList, weight: .semibold))
                        .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Spacer(minLength: Space.xs)
                    if let source {
                        HStack(spacing: Space.xxs) {
                            Image(systemName: "checkmark.shield").accessibilityHidden(true)
                            Text(source)
                        }
                        .font(.system(size: Metrics.chatCaption, weight: .medium))
                        .foregroundStyle(ChatTone.success.text(dark: dark))
                        .fixedSize()
                    }
                }
                HStack(spacing: Space.xs) {
                    if !answerSummary.isEmpty {
                        Text(verbatim: answerSummary)
                    }
                    Text(verbatim: "· \(info.asker) · \(info.project) · \(info.time)")
                }
                .font(.system(size: Metrics.chatNote))
                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                .lineLimit(1)
                .truncationMode(.tail)
            }
            Image(systemName: "chevron.right")
                .font(.system(size: 12, weight: .medium))
                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                .motionDisclosureRotation(settledExpanded)
                .accessibilityHidden(true)
        }
        .contentShape(Rectangle())
    }
}
