import AppKit
import Foundation
import SwiftUI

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

    /// The card's main button: grey 按这个办 until an option is picked, then the pick by name
    /// unless the name is too long to read on a button.
    static func submitTitle(_ decision: AnpaiAPI.Decision, choice: String?) -> String {
        if isNotice(decision) { return "知道了" }
        guard let choice else { return "按这个办" }
        let name = displayName(choice, in: decision)
        return name.count > 12 || name.contains(where: \.isNewline) ? "按这个办" : "按「\(name)」办"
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
        switch decision.answered_via {
        case "mac_signed": return line + " · 在 Mac 上确认"
        case "web_passkey": return line + " · 在网页上确认"
        default: return line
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
        for (index, raw) in text.split(separator: "\n", omittingEmptySubsequences: false).enumerated() {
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
        let rest = decision.context.split(separator: "\n", omittingEmptySubsequences: false).dropFirst(index + 1)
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
            switch self { case .card(let decision), .departed(let decision): decision.id }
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
        let selected: Bool
        @ViewBuilder let icon: Icon
        @State private var lastTitle: String?
        @State private var waited = false
        @Environment(\.colorScheme) private var scheme

        var body: some View {
            let dark = scheme == .dark
            let state = model.decisionsReadState
            let first = model.openDecisions.first
            let current = state == .complete ? first.map(DecisionRow.pinnedTitle) : nil
            HStack(spacing: Space.xs) {
                icon
                VStack(alignment: .leading, spacing: 1) {
                    HStack(spacing: Space.xxs) {
                        Text(title).foregroundStyle(ShellPalette.text(dark))
                        Spacer(minLength: Space.xxs)
                        if let count = model.pendingDecisionCount, count > 0 {
                            Text(String(count)).monospacedDigit().foregroundStyle(ShellPalette.text(dark))
                        }
                    }.font(.system(size: 13, weight: .semibold)).lineLimit(1)
                    if let line = DecisionRow.pinnedSubtitle(state: state, first: first, last: lastTitle, waited: waited) {
                        Text(line).font(.system(size: 11)).foregroundStyle(ShellPalette.soft(dark))
                            .lineLimit(1).truncationMode(.tail)
                    }
                }
            }
            .padding(.horizontal, Space.xs)
            .frame(height: Metrics.row)
            .background(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                .fill(selected ? ShellPalette.selected(dark) : .clear))
            .contentShape(Rectangle())
            .accessibilityElement(children: .combine)
            .help(state == .complete ? first.flatMap(DecisionRow.pinnedHelp) ?? "" : "")
            .onChange(of: current, initial: true) { _, value in if state == .complete { lastTitle = value } }
            .task { try? await Task.sleep(for: .milliseconds(300)); waited = true }
        }
    }
}

struct PlainExternalText: View {
    let value: String
    var body: some View {
        Text(DisplayText.attributed(value))
            .textSelection(.enabled)
            .environment(\.openURL, OpenURLAction { DisplayText.safeLink($0) ? .systemAction : .discarded })
    }
}

struct ConversationList: View {
    let store: ProjectStore
    let preferences: ShellPreferences
    let state: ShellState
    let model: ConversationModel
    @Binding var decisionsShown: Bool
    @Binding var eventsShown: Bool
    @State private var adding = false
    @State private var search = ""
    @Environment(\.colorScheme) private var scheme

    static func showsBotSearch(count: Int) -> Bool { count >= 7 }

    /// The saved lead, when that person is still listed and not already selected.
    static func rememberedLead(routeLeadID: String, botIDs: [String], selectedBotID: String?) -> String? {
        guard botIDs.contains(routeLeadID), selectedBotID != routeLeadID else { return nil }
        return routeLeadID
    }

    private var listedBots: [AnpaiAPI.Bot] {
        let bots = model.bots
        guard Self.showsBotSearch(count: bots.count), !search.isEmpty else { return bots }
        return bots.filter { $0.name.localizedCaseInsensitiveContains(search) }
    }

    var body: some View {
        let dark = scheme == .dark
        let colors = preferences.accent.colors(dark: dark)
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                if Self.showsBotSearch(count: model.bots.count) {
                    TextField("搜索", text: $search).textFieldStyle(.plain).accessibilityIdentifier("bot-search")
                }
                SmallIconButton("plus", help: "招人") { adding = true }
                    .accessibilityIdentifier("bot-add")
            }.frame(height: Metrics.header).padding(.horizontal, Space.xs)
            Button { decisionsShown = true; eventsShown = false; model.focusedDecisionID = nil } label: {
                DecisionRow.Pinned(title: "要你定", model: model, selected: decisionsShown) {
                    ZStack {
                        RoundedRectangle(cornerRadius: Metrics.rowIcon * 0.3, style: .continuous).fill(colors.accent)
                        Image(systemName: "tray").font(.system(size: Metrics.headerSymbol, weight: .medium)).foregroundStyle(colors.ink)
                    }.frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                }
            }.buttonStyle(.plain).accessibilityIdentifier("decisions")
            ScrollView { VStack(spacing: Space.xxs) {
                if model.connection == .unavailable && model.bots.isEmpty {
                    Text("连不上本机服务")
                        .font(.system(size: 13, weight: .semibold))
                        .foregroundStyle(ShellPalette.soft(dark))
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, Space.xs)
                        .frame(height: Metrics.row)
                } else if model.bots.isEmpty {
                    Button { decisionsShown = false; eventsShown = false; state.select(leadID: "main") } label: {
                        ListRow(title: store.snapshot?.project.displayName ?? "安排", selected: !decisionsShown && !eventsShown) {
                            BotAvatar(size: Metrics.rowIcon, color: colors.accent, ink: colors.ink)
                        }
                    }.buttonStyle(.plain).accessibilityIdentifier("lead-main")
                } else {
                    ForEach(listedBots, id: \.id) { bot in
                        Button {
                            decisionsShown = false; eventsShown = false; state.select(leadID: bot.id); model.selectBot(bot.id)
                        } label: {
                            ListRow(title: DisplayText.clean(bot.name), selected: !decisionsShown && !eventsShown && model.selectedBotID == bot.id) {
                                BotAvatar(size: Metrics.rowIcon, color: colors.accent, ink: colors.ink)
                            }
                        }.buttonStyle(.plain).accessibilityIdentifier("lead-\(bot.id)")
                    }
                }
                Button {
                    state.select(section: .conversation); decisionsShown = false; eventsShown = true
                } label: {
                    ListRow(title: "事件", selected: eventsShown) {
                        Image(systemName: "tray.full")
                            .font(.system(size: Metrics.headerSymbol, weight: .medium))
                            .foregroundStyle(ShellPalette.muted(dark))
                            .frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                    }
                }.buttonStyle(.plain).accessibilityIdentifier("event-section")
            }}
            Spacer()
        }
        .padding(.horizontal, Space.xs)
        .frame(maxHeight: .infinity)
        .background(ShellPalette.sidebar(dark))
        .overlay(alignment: .trailing) { Hairline(vertical: true) }
        .sheet(isPresented: $adding) { BotEditor(client: model.client, bot: nil) { model.savedBot($0); decisionsShown = false } }
        .task(id: model.bots.map(\.id).joined(separator: "\n")) {
            if let picked = model.leadToRestore(routeLeadID: state.route.leadID, botIDs: model.bots.map(\.id)) {
                model.selectBot(picked)
            }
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

struct ConversationView: View {
    let model: ConversationModel
    @State private var confirmResume = false
    @State private var editing = false
    @State private var armedStop: String?
    @State private var follow = TimelineFollow()
    @Environment(\.colorScheme) private var scheme
    private static let scrollSpace = "conversation-timeline"
    private func status(_ state: String) -> String {
        switch state {
        case "starting": "正在开"
        case "idle": "空闲"
        case "busy", "running": "在回答"
        case "cancel_pending": "正在打断"
        case "interrupted": "已打断"
        case "failed": "出错了"
        case "succeeded": "答完了"
        case "unknown": "状态不明"
        case "ended": "已结束"
        default: "状态不明"
        }
    }
    private func echoRetries(_ phase: ConversationModel.Echo.Phase) -> Bool {
        model.currentEchoes.contains { $0.phase == phase }
    }
    /// New content is in the timeline: follow it only when the reader was at the bottom or has just
    /// sent a message themselves; otherwise 「↓ 新消息」 takes over.
    private func arrived(_ proxy: ScrollViewProxy, ownMessage: Bool) {
        var next = follow
        guard next.contentArrived(ownMessage: ownMessage) else {
            // 「↓ 新消息」淡入；别的都不动。
            if next != follow { withAnimation(Motion.animation(.micro)) { follow = next } }
            return
        }
        if next != follow { follow = next }
        proxy.scrollTo("conversation-bottom", anchor: .bottom)
    }
    private func bubble(_ row: ConversationModel.History, width: CGFloat) -> some View {
        HStack {
            if row.outgoing { Spacer(minLength: 60) }
            Group {
                if row.failedBody != nil {
                    HStack {
                        Text("读取失败")
                        Button("重试") { Task { await model.retryHistoryBody(row.id) } }
                            .accessibilityIdentifier("conversation-retry-body-\(row.id)")
                    }.font(.system(size: 12)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                        // 带测试 id 的控件：进时淡入，退场即时，辅助功能里不会留两份。
                        .transition(Motion.appear)
                } else {
                    PlainExternalText(value: row.text)
                        .transition(Motion.fade)
                }
            }.padding(Space.s).frame(maxWidth: width * 0.78, alignment: .leading)
                // D12：重试成功后正文原位淡换。标准档在减少动态时为无，布局直接到位。
                .animation(Motion.animation(.standard), value: row.failedBody != nil)
                .background(row.outgoing ? Color.accentColor.opacity(0.15) : Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
            if !row.outgoing { Spacer(minLength: 60) }
        }
    }
    /// A stored message or the echo of one just sent: one row, one identity. Your own text is faint
    /// until the service has taken it; turning into the stored message only lifts that (B2).
    private func messageRow(_ row: ConversationMotion.Message, width: CGFloat) -> some View {
        VStack(alignment: .trailing, spacing: Space.xxs) {
            bubble(row.body, width: width)
                .opacity(row.isFaint ? 0.55 : 1)
                .animation(Motion.animation(.micro), value: row.isFaint)
            if let echo = row.echo, let line = row.line {
                HStack(spacing: Space.xs) {
                    Text(line)
                    switch echo.phase {
                    case .failed: Button("再试一次") { Task { await model.retryEcho(echo.id) } }.disabled(!model.canSend)
                    case .sendUnconfirmed: Button("再试一次") { Task { await model.retrySend() } }.disabled(model.busy)
                    default: EmptyView()
                    }
                }.font(.system(size: 11))
                    .foregroundStyle([.failed, .sendUnconfirmed].contains(echo.phase)
                                     ? ShellPalette.blockedText(scheme == .dark) : ShellPalette.soft(scheme == .dark))
            }
        }.frame(maxWidth: .infinity, alignment: .trailing)
            .accessibilityIdentifier(row.echo == nil ? "" : "conversation-echo-\(row.id)")
    }
    /// One tool line. Its identity is stable, so a later event for the same tool keeps the line
    /// open; a new line fades in, and the tick or cross fades in when the result arrives (A5、E3).
    private func toolRow(_ tool: ToolActivity) -> some View {
        DisclosureGroup {
            if !tool.call.isEmpty { PlainExternalText(value: tool.call) }
            if !tool.result.isEmpty { PlainExternalText(value: tool.result) }
        } label: {
            HStack {
                Text(DisplayText.clean(tool.title)).lineLimit(1)
                switch tool.outcomeKind {
                case .completed: Image(systemName: "checkmark").transition(Motion.fade)
                case .failed: Image(systemName: "xmark").transition(Motion.fade)
                case nil: EmptyView()
                }
            }.animation(Motion.animation(.standard), value: tool.outcomeKind)
        }
        .font(.system(size: 12)).foregroundStyle(ShellPalette.soft(scheme == .dark))
        .transition(Motion.fade)
    }
    /// One row of the timeline. What arrives later fades in; the block it belongs to decides
    /// whether an arrival is animated at all (see `ConversationMotion.Block`).
    @ViewBuilder private func timelineRow(_ item: ConversationRow, drawnByTurns: [String: [ConversationModel.History]],
                                          drawn: Set<String>, width: CGFloat) -> some View {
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
                Text("实时更新缺失").font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark)).lineLimit(1)
                    .accessibilityIdentifier("conversation-stream-gap-\(gap.cursor.seq)")
                    .transition(Motion.appear)
        case .turn(let turn):
            ForEach(turn.tools) { tool in
                toolRow(tool)
            }.animation(Motion.animation(.standard), value: turn.tools.map(\.id))
            // The reply is drawn where its stored record will be, owned by the turn: one row
            // from the first streamed chunk to the stored record, so that moment changes nothing (B1).
            ForEach(drawnByTurns[turn.id].map { ConversationMotion.storedReplies($0, of: turn) }
                    ?? ConversationMotion.streamedReply(of: turn, inHistory: model.outputIsInHistory(turn))) { reply in
                bubble(reply.message, width: width).transition(Motion.still)
            }
            if turn.state != "succeeded" && turn.state != "history" {
                VStack(alignment: .leading, spacing: Space.xs) {
                    Text(status(turn.state))
                    if let reason = turn.displayedFailureReason {
                        Text(verbatim: reason)
                            .fixedSize(horizontal: false, vertical: true)
                    }
                }.font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                    .transition(Motion.fade)
            }
            }
        }
    }
    /// Send and stop share one fixed place; stop ignores clicks for its first half second.
    @ViewBuilder private var sendOrStop: some View {
        Group {
            if let turn = model.activeTurn, turn.state == "running" {
                let key = turn.sessionID + "-" + turn.id
                Button { Task { await model.interrupt() } } label: { Image(systemName: "stop.circle.fill").font(.system(size: 24)) }
                    .buttonStyle(.plain).help("打断")
                    .disabled(model.busy || model.retryInterruptAvailable || armedStop != key)
                    .keyboardShortcut(".", modifiers: .command)
                    .accessibilityIdentifier("conversation-stop-\(turn.sessionID)-\(turn.id)")
                    .task(id: key) {
                        armedStop = nil
                        try? await Task.sleep(for: ComposerKeys.stopGuard)
                        if !Task.isCancelled { armedStop = key }
                    }
            } else {
                let empty = model.draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
                Button { Task { await model.send() } } label: { Image(systemName: "arrow.up.circle.fill").font(.system(size: 24)) }
                    .buttonStyle(.plain).help(empty ? "发送" : model.sendBlockedReason ?? "发送")
                    .disabled(!model.canSend || empty)
                    .accessibilityIdentifier("conversation-send")
            }
        }.frame(width: 28, height: 28)
    }
    var body: some View {
        @Bindable var model = model
        VStack(spacing: 0) {
            HStack {
                if let connection = model.connection.displayText {
                    Text(connection).foregroundStyle(model.connection == .connected ? ShellPalette.soft(scheme == .dark) : ShellPalette.blockedText(scheme == .dark))
                }
                if let session = model.selectedSession {
                    Text(model.connection.displayText == nil ? status(session.state) : "· \(status(session.state))")
                }
                Spacer()
                if model.selectedBot != nil {
                    SmallIconButton("slider.horizontal.3", help: "修改 bot") { editing = true }
                        .accessibilityIdentifier("bot-edit")
                }
                let sessions = model.sessions.filter { $0.bot_id == model.selectedBotID }.sorted { $0.started_at > $1.started_at }
                if sessions.count > 1 {
                    Picker("会话", selection: Binding(get: { model.selectedSessionID ?? "" }, set: { model.selectSession($0) })) {
                        ForEach(sessions, id: \.id) { session in
                            Text("\(SessionDate.label(session.started_at)) · \(status(session.state))").tag(session.id)
                        }
                    }.labelsHidden().frame(maxWidth: 210)
                }
                if model.canStartNewSession && !model.retryStartAvailable {
                    Button(model.selectedSession == nil ? "启动会话" : "新建会话") { Task { await model.startSession() } }
                        .disabled(model.busy || model.connection != .connected)
                        .accessibilityIdentifier("conversation-start")
                }
            }.font(.system(size: 12)).padding(.horizontal, Space.m).padding(.vertical, Space.xs)
            if model.selectedSession?.state == "unknown" {
                HStack {
                    Text("上次的对话中断了，最后一轮不知道做完没有")
                    Spacer()
                    Button("接着聊") { confirmResume = true }.disabled(model.busy || model.retryResumeAvailable)
                        .accessibilityIdentifier("conversation-resume")
                }.font(.system(size: 12)).padding(Space.xs).background(.orange.opacity(0.12))
            }
            if let status = model.leaseStatus {
                HStack { Text(status); Spacer(); Button("重新检查") { if let id = model.selectedSessionID { Task { await model.checkLease(id) } } } }
                    .font(.system(size: 12)).padding(Space.xs).background(.orange.opacity(0.12))
            }
            if model.canResumeInbox || model.inboxFeedback != nil || model.inboxChecking {
                VStack(alignment: .leading, spacing: Space.xs) {
                    if model.canResumeInbox {
                        HStack {
                            Text("服务重启前，有消息还没送给\(DisplayText.clean(model.selectedBot?.name ?? "主管"))")
                            Spacer()
                            Button(model.retryInboxResumeAvailable ? "再试一次" : "继续送") {
                                Task { await model.resumeInbox() }
                            }.disabled(model.busy || model.inboxChecking)
                                .accessibilityIdentifier("conversation-resume-inbox")
                        }
                    }
                    if let feedback = model.inboxFeedback {
                        HStack {
                            Text(feedback)
                            Spacer()
                            if model.canRefreshInboxRecovery {
                                Button("重新读取") { Task { await model.refreshInboxRecovery() } }
                                    .disabled(model.busy || model.inboxChecking)
                                    .accessibilityIdentifier("conversation-retry-inbox-status")
                            }
                        }
                    } else if model.inboxChecking { Text("正在检查…") }
                }.font(.system(size: 12)).padding(Space.xs).background(.orange.opacity(0.12))
                    .accessibilityIdentifier("conversation-inbox-recovery")
            }
            GeometryReader { geometry in
              ScrollViewReader { proxy in
               ScrollView {
                VStack(alignment: .leading, spacing: Space.m) {
                    // 换了对象：模型已等过 300ms，这里只管字样的停留，位置固定。
                    LoadingSlot(waited: model.timelineReading == .reading) {
                        Text("正在读取…").font(.system(size: 12)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                            .accessibilityIdentifier("conversation-reading")
                    }
                    // 换对话就是换对象：槽随对话换身份，新对话从空槽开始，不沿用上一个对话的停留。
                    .id(model.selectedSessionID)
                    let drawnByTurns = model.repliesDrawnByTurns
                    let drawn = Set(drawnByTurns.values.joined().map(\.id))
                    // 整块换身份：换对话、或它的读取刚落定，整批历史一次出现，不逐行入场；旧对话的内容即时消失。
                    // 行动画留在块身份内，只作用于同一块里的增减，不给换块那一次更新注入动画。
                    VStack(alignment: .leading, spacing: Space.m) {
                        ForEach(model.timeline, id: \.viewID) { item in
                            timelineRow(item, drawnByTurns: drawnByTurns, drawn: drawn, width: geometry.size.width)
                        }
                    }
#if DEBUG
                    .transaction { ConversationMotion.testTransaction?(model.timeline.map(\.viewID), $0) }
#endif
                    .animation(Motion.animation(.standard), value: model.timeline.map(\.viewID))
                    .id(ConversationMotion.Block.of(sessionID: model.selectedSessionID, reading: model.timelineReading))
                    Color.clear.frame(height: 1).id("conversation-bottom")
                        .background(GeometryReader { marker in
                            Color.clear.preference(key: TimelineBottomKey.self, value: marker.frame(in: .named(Self.scrollSpace)).maxY - geometry.size.height)
                        })
                }.frame(maxWidth: .infinity, alignment: .leading).padding(Space.m)
               }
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
               .onChange(of: model.currentTurns) { _, _ in arrived(proxy, ownMessage: false) }
               .onChange(of: model.history.map(\.id)) { _, _ in arrived(proxy, ownMessage: false) }
               .onChange(of: model.currentEchoes) { old, new in arrived(proxy, ownMessage: new.count > old.count) }
               // 换一个对话：读完直接落在底部，不从顶部滚下来。
               .onChange(of: model.selectedSessionID) { _, _ in follow = TimelineFollow() }
               .onChange(of: model.timelineReading) { _, reading in
                   guard reading == .none else { return }
                   var next = follow
                   next.landed()
                   if next != follow { follow = next }
                   proxy.scrollTo("conversation-bottom", anchor: .bottom)
               }
               .overlay(alignment: .bottom) {
                   if follow.hasNewBelow {
                       Button {
                           var next = follow
                           next.landed()
                           // 点它才带动画滚到底；减少动态时直接定位。
                           withAnimation(Motion.scroll) {
                               follow = next
                               proxy.scrollTo("conversation-bottom", anchor: .bottom)
                           }
                       } label: { Text("↓ 新消息") }
                           .accessibilityIdentifier("conversation-new-messages")
                           .padding(.bottom, Space.s)
                           .transition(Motion.appear)
                   }
               }
              }
            }
            if model.unreadableMessages > 0, !model.unreadableMessagesRereading {
                HStack(spacing: Space.xs) {
                    Text("有 \(model.unreadableMessages) 条消息没读出来").font(.caption)
                    Button("重新读取") { Task { await model.rereadUnreadableMessages() } }
                        .accessibilityIdentifier("conversation-history-reread")
                }.foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                    .accessibilityIdentifier("conversation-history-failures")
            }
            if let message = model.footerMessage {
                HStack {
                    Text(message).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                    Spacer()
                    if model.retrySendAvailable && !echoRetries(.sendUnconfirmed) { Button("再试一次") { Task { await model.retrySend() } } }
                    if model.retryResumeAvailable { Button("再试一次") { Task { await model.retryResume() } } }
                    if model.retryStartAvailable { Button("再试一次") { Task { await model.startSession() } } }
                    if model.retryInterruptAvailable { Button("再试一次") { Task { await model.retryInterrupt() } } }
                }.font(.system(size: 12)).padding(.horizontal, Space.m)
            }
            VStack(alignment: .leading, spacing: Space.xxs) {
                HStack(alignment: .bottom, spacing: Space.xs) {
                    TextEditor(text: $model.draft).font(.system(size: 14)).frame(minHeight: 60, maxHeight: 120)
                        .disabled(!model.canType)
                        .accessibilityIdentifier("conversation-input")
                        .overlay(alignment: .topLeading) {
                            if model.draft.isEmpty, let placeholder = model.inputPlaceholder {
                                Text(placeholder).font(.system(size: 14)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    .padding(.horizontal, 5).allowsHitTesting(false)
                            }
                        }
                        .overlay(RoundedRectangle(cornerRadius: 8).stroke(Color.secondary.opacity(0.25)))
                        .onKeyPress(.return, phases: .down) { press in
                            // ⇧↩ is a new line; ↩ while an input method is composing belongs to it.
                            if press.modifiers.contains(.shift) || ComposerKeys.composing() { return .ignored }
                            if model.canSend { Task { await model.send() } }
                            return .handled
                        }
                    sendOrStop
                }
                if let reason = model.sendBlockedReason {
                    Text(reason).font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                        .accessibilityIdentifier("conversation-send-reason")
                }
            }.padding(Space.m)
        }
        .confirmationDialog("接着上次的对话聊？", isPresented: $confirmResume) {
            Button("接着聊") { Task { await model.resume() } }
                .accessibilityIdentifier("conversation-confirm-resume")
            Button("取消", role: .cancel) { }
        } message: {
            Text("终端里也开着它的话，先关掉。")
        }
        .sheet(isPresented: $editing) {
            if let bot = model.selectedBot { BotEditor(client: model.client, bot: bot) { model.savedBot($0) } }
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
        VStack(alignment: .leading, spacing: Space.s) {
            content(decision)
            if DecisionRow.showsOptions(decision) { options(decision) } else { record(decision) }
            if let message = model.answerMessage(decision.id) {
                HStack {
                    Text(message).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                    // A delivery nobody confirmed goes again under the same key. A lapsed
                    // confirmation has no button of its own: the card's button signs again.
                    if model.answerUnconfirmed(decision.id) {
                        Button("再试一次") { Task { await model.retryAnswer(decision.id) } }
                            .disabled(model.answerIsBusy(decision.id))
                    }
                }.font(.system(size: 12))
            }
        }
        .padding(Space.m).frame(maxWidth: .infinity, alignment: .leading)
        .background(Color.secondary.opacity(0.07), in: RoundedRectangle(cornerRadius: 10))
        .id(decision.id)
    }

    @ViewBuilder private func content(_ decision: AnpaiAPI.Decision) -> some View {
        let dark = scheme == .dark
        let links = OpenURLAction { DisplayText.safeLink($0) ? .systemAction : .discarded }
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
            let rest = DecisionRow.body(decision)
            if !rest.isEmpty {
                Text(DisplayText.attributed(rest)).font(.system(size: 13)).foregroundStyle(ShellPalette.soft(dark))
                    .textSelection(.enabled).environment(\.openURL, links)
            }
        } else {
            Text(DecisionRow.context(decision)).font(.system(size: 15, weight: .medium))
                .textSelection(.enabled).environment(\.openURL, links)
        }
    }

    /// Picking only selects; the card's button names the pick and submits it, no dialog.
    /// Nothing can be picked or sent while an answer is in flight or its delivery unconfirmed.
    @ViewBuilder private func options(_ decision: AnpaiAPI.Decision) -> some View {
        let locked = model.answerIsBusy(decision.id) || model.answerUnconfirmed(decision.id)
        if DecisionRow.isNotice(decision), let only = decision.options.first {
            Button("知道了") { Task { await model.answer(decision, option: only) } }
                .disabled(locked)
                .accessibilityIdentifier("decision-\(decision.id)-submit")
        } else {
            let choice = model.choice(for: decision.id)
            VStack(alignment: .leading, spacing: Space.xxs) {
                ForEach(Array(decision.options.enumerated()), id: \.offset) { index, option in
                    optionRow(decision, option, chosen: choice == option)
                        .disabled(locked)
                        .accessibilityIdentifier("decision-\(decision.id)-option-\(index)")
                }
            }
            Button(DecisionRow.submitTitle(decision, choice: choice)) {
                if let choice { Task { await model.answer(decision, option: choice) } }
            }
            .disabled(choice == nil || locked)
            .accessibilityIdentifier("decision-\(decision.id)-submit")
        }
    }

    private func optionRow(_ decision: AnpaiAPI.Decision, _ option: String, chosen: Bool) -> some View {
        Button { model.choose(option, for: decision.id) } label: {
            HStack(spacing: Space.xs) {
                Image(systemName: chosen ? "largecircle.fill.circle" : "circle")
                Text(DecisionRow.displayName(option, in: decision)).fontWeight(chosen ? .semibold : .regular)
                Spacer(minLength: 0)
            }
            .padding(.horizontal, Space.xs).padding(.vertical, Space.xxs)
            .overlay {
                if DecisionRow.outlinesRecommend(option, in: decision) {
                    RoundedRectangle(cornerRadius: 6, style: .continuous).stroke(Color.accentColor, lineWidth: 1)
                }
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
    }

    @ViewBuilder private func record(_ decision: AnpaiAPI.Decision) -> some View {
        let dark = scheme == .dark
        if let line = DecisionRow.answerLine(decision) {
            Text(line).font(.system(size: 13)).foregroundStyle(ShellPalette.text(dark))
        }
        if let status = DecisionRow.status(decision) {
            Text(status).font(.system(size: 12)).foregroundStyle(ShellPalette.soft(dark))
        }
        if !DecisionRow.known.contains(decision.state) {
            DisclosureGroup("详细") {
                Text(DisplayText.clean(decision.state)).font(.system(size: 11)).foregroundStyle(ShellPalette.soft(dark))
                    .textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading)
            }.font(.system(size: 12))
        }
    }

    private func departed(_ decision: AnpaiAPI.Decision) -> some View {
        Text(DecisionRow.departedLine(decision)).font(.system(size: 13)).foregroundStyle(ShellPalette.soft(scheme == .dark))
            .padding(Space.m).frame(maxWidth: .infinity, alignment: .leading)
            .background(Color.secondary.opacity(0.04), in: RoundedRectangle(cornerRadius: 10))
            .id(decision.id)
    }
}
