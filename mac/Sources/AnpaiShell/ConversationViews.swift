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

    /// The secondary state line; nil once the verified answer record says it all.
    /// An expired decision reads 已过期, also under an answer it keeps.
    static func status(_ decision: AnpaiAPI.Decision) -> String? {
        guard decision.state == "expired" || decision.answered_by == nil || decision.answered_via == nil else { return nil }
        return decision.state == "expired" ? "已过期" : decision.state
    }

    /// The confirmation sheet belongs to a decision that is still open in the model:
    /// an expiry delivered while the sheet is up closes it.
    static func isConfirming(_ confirmation: AnpaiAPI.Decision?, in decisions: [AnpaiAPI.Decision]) -> Bool {
        guard let confirmation else { return false }
        return decisions.contains { $0.id == confirmation.id && showsOptions($0) }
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
                ListRow(title: "要你定", selected: decisionsShown) {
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
            if next != follow { follow = next }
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
                } else {
                    PlainExternalText(value: row.text)
                }
            }.padding(Space.s).frame(maxWidth: width * 0.78, alignment: .leading)
                .background(row.outgoing ? Color.accentColor.opacity(0.15) : Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 10))
            if !row.outgoing { Spacer(minLength: 60) }
        }
    }
    /// Your own text, faint until the service confirms it, with where it is underneath.
    private func echoBubble(_ echo: ConversationModel.Echo, width: CGFloat) -> some View {
        VStack(alignment: .trailing, spacing: Space.xxs) {
            bubble(.init(id: echo.id, text: echo.text, outgoing: true), width: width)
                .opacity(echo.phase == .sent ? 1 : 0.55)
            if let line = echo.line {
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
        }.frame(maxWidth: .infinity, alignment: .trailing).accessibilityIdentifier("conversation-echo-\(echo.id)")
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
                    // 换了对象：300ms 内留空槽，超过才写「正在读取…」。
                    if model.timelineReading == .reading {
                        Text("正在读取…").font(.system(size: 12)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                            .accessibilityIdentifier("conversation-reading")
                    }
                    let drawnByTurns = model.repliesDrawnByTurns
                    let drawn = Set(drawnByTurns.values.joined().map(\.id))
                    ForEach(model.timeline) { item in
                      switch item {
                      case .message(let row):
                        if !drawn.contains(row.id) { bubble(row, width: geometry.size.width) }
                      case .echo(let echo):
                        echoBubble(echo, width: geometry.size.width)
                      case .gap(let gap):
                        Text("实时更新缺失").font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark)).lineLimit(1)
                            .accessibilityIdentifier("conversation-stream-gap-\(gap.cursor.seq)")
                      case .turn(let turn):
                        ForEach(turn.tools) { tool in
                            DisclosureGroup {
                                if !tool.call.isEmpty { PlainExternalText(value: tool.call) }
                                if !tool.result.isEmpty { PlainExternalText(value: tool.result) }
                            } label: {
                                HStack {
                                    Text(DisplayText.clean(tool.title)).lineLimit(1)
                                    switch tool.outcomeKind {
                                    case .completed: Image(systemName: "checkmark")
                                    case .failed: Image(systemName: "xmark")
                                    case nil: EmptyView()
                                    }
                                }
                            }.font(.system(size: 12)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                        }
                        // The reply is drawn where its stored record will be, owned by the turn.
                        if let replies = drawnByTurns[turn.id] {
                            ForEach(replies) { bubble($0, width: geometry.size.width) }
                        } else if !turn.text.isEmpty && !model.outputIsInHistory(turn) {
                            bubble(.init(id: "reply-" + turn.id, text: turn.text, outgoing: false, turnID: turn.id), width: geometry.size.width)
                        }
                        if turn.state != "succeeded" && turn.state != "history" {
                            VStack(alignment: .leading, spacing: Space.xs) {
                                Text(status(turn.state))
                                if let reason = turn.displayedFailureReason {
                                    Text(verbatim: reason)
                                        .fixedSize(horizontal: false, vertical: true)
                                }
                            }.font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                        }
                      }
                    }
                    Color.clear.frame(height: 1).id("conversation-bottom")
                        .background(GeometryReader { marker in
                            Color.clear.preference(key: TimelineBottomKey.self, value: marker.frame(in: .named(Self.scrollSpace)).maxY - geometry.size.height)
                        })
                }.frame(maxWidth: .infinity, alignment: .leading).padding(Space.m)
               }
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
                           follow = next
                           proxy.scrollTo("conversation-bottom", anchor: .bottom)
                       } label: { Text("↓ 新消息") }
                           .accessibilityIdentifier("conversation-new-messages")
                           .padding(.bottom, Space.s)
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
    @State private var chosen: [String: String] = [:]
    @State private var confirmation: AnpaiAPI.Decision?
    @Environment(\.colorScheme) private var scheme
    var body: some View {
        ScrollViewReader { proxy in
        ScrollView {
            LazyVStack(alignment: .leading, spacing: Space.m) {
                if let connection = model.connection.displayText { Text(connection).foregroundStyle(ShellPalette.blockedText(scheme == .dark)) }
                if model.decisions.isEmpty { Text("暂无决定").foregroundStyle(ShellPalette.soft(scheme == .dark)) }
                ForEach(model.decisions, id: \.id) { decision in
                    VStack(alignment: .leading, spacing: Space.s) {
                        Text(DecisionRow.context(decision)).textSelection(.enabled)
                            .environment(\.openURL, OpenURLAction { DisplayText.safeLink($0) ? .systemAction : .discarded })
                            .font(.system(size: 15, weight: .medium))
                        if DecisionRow.showsOptions(decision) {
                            ForEach(Array(decision.options.enumerated()), id: \.offset) { index, option in
                                Button { chosen[decision.id] = option } label: {
                                    HStack {
                                        Image(systemName: chosen[decision.id] == option ? "largecircle.fill.circle" : "circle")
                                        PlainExternalText(value: option)
                                        if option == decision.recommend { Text("推荐").font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark)) }
                                        Spacer()
                                    }.contentShape(Rectangle())
                                }.buttonStyle(.plain).accessibilityIdentifier("decision-\(decision.id)-option-\(index)")
                            }
                            Button("按这个办") { confirmation = decision }
                                .disabled(chosen[decision.id] == nil || model.answerIsBusy(decision.id) || model.retryAnswerAvailable(for: decision.id))
                                .accessibilityIdentifier("decision-\(decision.id)-submit")
                        } else {
                            if let answer = decision.answer { HStack { Text("你答："); PlainExternalText(value: answer) } }
                            if let owner = decision.answered_by, let via = decision.answered_via {
                                HStack { Image(systemName: "checkmark.seal"); Text("已验证"); PlainExternalText(value: owner); PlainExternalText(value: via) }
                                    .font(.system(size: 12)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                            }
                            if let status = DecisionRow.status(decision) {
                                PlainExternalText(value: status).font(.system(size: 12)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                            }
                        }
                        if let message = model.answerMessage(decision.id) {
                            HStack {
                                Text(message).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                                if model.retryAnswerAvailable(for: decision.id) {
                                    Button("再试一次") {
                                        if model.answerRequiresConfirmation(for: decision.id) {
                                            confirmation = decision
                                        } else {
                                            Task { await model.retryAnswer(decision.id) }
                                        }
                                    }
                                }
                            }.font(.system(size: 12))
                        }
                    }.padding(Space.m).frame(maxWidth: .infinity, alignment: .leading)
                        .background(Color.secondary.opacity(0.07), in: RoundedRectangle(cornerRadius: 10))
                        .id(decision.id)
                }
            }.padding(Space.m)
        }
        .onAppear { if let id = model.focusedDecisionID { proxy.scrollTo(id, anchor: .top) } }
        .onChange(of: model.decisions) { _, _ in
            if !DecisionRow.isConfirming(confirmation, in: model.decisions) { confirmation = nil }
            if let id = model.focusedDecisionID { proxy.scrollTo(id, anchor: .top) }
        }
        .confirmationDialog("确认提交所选答复？", isPresented: Binding(
            get: { DecisionRow.isConfirming(confirmation, in: model.decisions) },
            set: { if !$0 { confirmation = nil } })) {
            if let decision = confirmation, let option = chosen[decision.id] {
                Button("确认答复") { Task { await model.answer(decision, option: option) }; confirmation = nil }
                    .accessibilityIdentifier("decision-confirm")
            }
        }
        }
    }
}
