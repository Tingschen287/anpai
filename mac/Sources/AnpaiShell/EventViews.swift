import SwiftUI

private struct EventValue: View {
    let value: String
    var body: some View { PlainExternalText(value: EventText.clean(value)) }
}

private struct EventLinkItem: Identifiable {
    let id: String
    let index: Int
    let link: AnpaiAPI.Event.Link
}

struct EventCenterView: View {
    let model: EventModel
    let compactWindow: Bool
    let decisions: [AnpaiAPI.Decision]
    let bots: [AnpaiAPI.Bot]
    let openSettings: ((SettingsSection) -> Void)?
    let openDecision: (String) -> Void
    @Environment(\.colorScheme) private var scheme
    @State private var detailsExpanded = false
    @State private var compactListShown = false

    private var soft: Color { ShellPalette.soft(scheme == .dark) }
    private var failureColor: Color { ShellPalette.blockedText(scheme == .dark) }

    init(model: EventModel, decisions: [AnpaiAPI.Decision], bots: [AnpaiAPI.Bot],
         compactWindow: Bool = false, openSettings: ((SettingsSection) -> Void)? = nil,
         openDecision: @escaping (String) -> Void) {
        self.model = model
        self.compactWindow = compactWindow
        self.decisions = decisions
        self.bots = bots
        self.openSettings = openSettings
        self.openDecision = openDecision
    }

    var body: some View {
        let ordered = model.ordered
        GeometryReader { geometry in
            let compact = EventCenterLayout.isCompact(width: geometry.size.width, compactWindow: compactWindow)
            let event = model.selected
            let splitListWidth: CGFloat = 260
            VStack(spacing: 0) {
                header(canGoBack: compact && !compactListShown && event != nil)
                LoadingSlot(owner: ObjectIdentifier(model), reading: !model.hasLoadedList && model.items.isEmpty) {
                    ProgressView("正在读取…").controlSize(.small)
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                        .accessibilityIdentifier("event-list-loading")
                } content: {
                    if model.items.isEmpty {
                        Label("还没有事件", systemImage: "bell")
                            .foregroundStyle(soft)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                            .accessibilityIdentifier("event-empty")
                    } else if compact {
                        if let event, !compactListShown {
                            detail(event, width: geometry.size.width)
                        } else {
                            eventList(ordered)
                        }
                    } else {
                        HStack(spacing: 0) {
                            eventList(ordered).frame(width: splitListWidth)
                                .background(ShellPalette.sidebar(scheme == .dark))
                                .overlay(alignment: .trailing) { Hairline(vertical: true) }
                            if let event { detail(event, width: geometry.size.width - splitListWidth) }
                        }
                    }
                }
            }
        }
        .onChange(of: ordered.first?.id, initial: true) { _, _ in
            model.selectNewestIfNeeded()
        }
        .onChange(of: model.selectedID) { _, _ in
            detailsExpanded = false
            model.selectNewestIfNeeded()
        }
    }

    private func header(canGoBack: Bool) -> some View {
        HStack(spacing: Space.s) {
            if canGoBack {
                Button {
                    compactListShown = true
                } label: {
                    Label("事件", systemImage: "chevron.left")
                        .font(.system(size: Metrics.chatTitle, weight: .semibold))
                        .padding(.vertical, Space.xs)
                }
                .buttonStyle(TextButtonStyle())
                .accessibilityLabel("返回事件列表")
                .accessibilityIdentifier("event-back-to-list")
            } else {
                Label("事件", systemImage: "bell")
                    .font(.system(size: Metrics.chatTitle, weight: .semibold))
                    .accessibilityIdentifier("event-title")
            }
            Spacer()
        }
        .padding(.horizontal, Space.m)
        .frame(height: Metrics.header)
        .overlay(alignment: .bottom) { Hairline() }
    }

    private func eventList(_ events: [AnpaiAPI.Event]) -> some View {
        ScrollView {
            LazyVStack(spacing: Space.xxs) {
                ForEach(events, id: \.id) { event in
                    Button {
                        if model.selectedID != event.id { model.select(event.id) }
                        compactListShown = false
                    } label: {
                        row(event)
                    }
                    .buttonStyle(ChatRowButtonStyle(selected: event.id == model.selectedID))
                    .accessibilityIdentifier("event-\(event.id)")
                }
            }
            .padding(Space.xs)
        }
        .accessibilityIdentifier("event-list")
    }

    private func row(_ event: AnpaiAPI.Event) -> some View {
        let status = EventModel.status(event, bots: bots)
        let senderName = EventModel.botName(for: event.sender_id, bots: bots)
        return VStack(alignment: .leading, spacing: Space.xxs) {
            HStack(alignment: .firstTextBaseline) {
                Text(verbatim: EventModel.sourceLabel(event.source)).fontWeight(.semibold)
                    .accessibilityIdentifier("event-\(event.id)-source")
                Spacer(minLength: Space.xxs)
                Text(SessionDate.label(EventText.clean(event.received_at))).font(.caption)
                    .foregroundStyle(soft)
                    .accessibilityIdentifier("event-\(event.id)-time")
            }
            if let senderName {
                Text(verbatim: senderName).font(.caption).foregroundStyle(soft)
                    .accessibilityIdentifier("event-\(event.id)-sender")
            }
            if let summary = EventModel.summary(event) {
                Text(verbatim: summary).lineLimit(2).help(summary)
                    .accessibilityIdentifier("event-\(event.id)-summary")
            }
            Label(status.0, systemImage: status.1).font(.caption).foregroundStyle(statusColor(event))
                .accessibilityIdentifier("event-\(event.id)-status")
        }
        .font(.system(size: 14))
        .padding(Space.s)
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    private func statusColor(_ event: AnpaiAPI.Event) -> Color {
        let dark = scheme == .dark
        return switch event.processing?.status {
        case "failed": ShellPalette.blockedText(dark)
        case "limited": ShellPalette.warningText(dark)
        case "pending": event.route == "ignore" ? ShellPalette.soft(dark) : ShellPalette.pendingText(dark)
        default: ShellPalette.soft(dark)
        }
    }
    private func linkItems(for event: AnpaiAPI.Event) -> [EventLinkItem] {
        var counts: [String: Int] = [:]
        return (event.links ?? []).enumerated().map { index, link in
            let base = "\(link.bot_id ?? "")|\(link.session_id ?? "")|\(link.message_id ?? "")|\(link.action_id ?? "")|\(link.decision_id ?? "")"
            let occurrence = counts[base, default: 0]
            counts[base] = occurrence + 1
            return EventLinkItem(id: "\(base)|\(occurrence)", index: index, link: link)
        }
    }
    private func detail(_ event: AnpaiAPI.Event, width: CGFloat) -> some View {
        let status = EventModel.status(event, bots: bots)
        let senderName = EventModel.botName(for: event.sender_id, bots: bots)
        let reason = EventModel.processingReason(event.processing?.reason, status: event.processing?.status)
        let links = linkItems(for: event)
        let relatedDecisions = model.decisionIDs(decisions)
        let retryFeedback = model.retryFeedback(for: event.id)
        return ScrollView {
            VStack(alignment: .leading, spacing: Space.m) {
                HStack {
                    Label(status.0, systemImage: status.1)
                        .foregroundStyle(statusColor(event)).accessibilityIdentifier("event-detail-\(event.id)-status")
                    Spacer()
                    Text(SessionDate.label(EventText.clean(event.received_at)))
                        .accessibilityIdentifier("event-detail-\(event.id)-time")
                }.font(.caption)
                if model.needsSettings(event) {
                    if openSettings != nil {
                        Button("去设置") { triggerOpenSettings(for: event) }
                            .accessibilityIdentifier("event-open-settings-\(event.id)")
                    }
                } else if model.canRetry(event) {
                    retryControl(event, message: retryFeedback?.message)
                }
                LoadingSlot(owner: event.id, waited: model.showsLoadingIndicator) {
                    ProgressView("正在读取…").controlSize(.small).foregroundStyle(soft)
                        .accessibilityIdentifier("event-loading")
                }
                section("从哪来", id: "event-detail-\(event.id)-origin") {
                    field("来源", EventModel.sourceLabel(event.source), id: "event-detail-\(event.id)-source")
                    if let senderName {
                        field("发送者", senderName, id: "event-detail-\(event.id)-sender")
                    }
                    if let summary = EventModel.summary(event) {
                        field("摘要", summary, id: "event-detail-\(event.id)-summary")
                    }
                    if let reason {
                        field(reason.label, reason.text, id: "event-detail-\(event.id)-reason")
                    }
                    if let raw = model.raw {
                        field("原文", raw, id: "event-detail-\(event.id)-raw")
                    }
                    readFailure(model.rawError ? model.rawErrorMessage : nil,
                                id: "event-raw-error", reloadID: "event-raw-reload")
                }
                section("去了哪", id: "event-detail-\(event.id)-destination") {
                    field("去向", EventModel.route(event.route, bots: bots, links: event.links),
                          id: "event-detail-\(event.id)-route")
                    ForEach(links) { item in
                        if let botID = item.link.bot_id, let name = EventModel.botName(for: botID, bots: bots) {
                            field("员工", name, id: "event-\(event.id)-link-\(item.index)-bot")
                        }
                    }
                    ForEach(model.actions, id: \.id) { action in
                        VStack(alignment: .leading, spacing: Space.xs) {
                            field("状态", EventModel.actionStatus(action).text, id: "event-action-\(action.id)-status")
                            if let draft = model.drafts[action.id] {
                                field("草稿", draft, id: "event-action-\(action.id)-draft")
                            }
                            let draftError = model.draftFailures.contains(action.id) ? model.draftErrorMessage(for: action.id) : nil
                            readFailure(draftError, id: "event-action-\(action.id)-error",
                                        reloadID: "event-action-\(action.id)-reload")
                        }.padding(Space.s).background(Color.secondary.opacity(0.07), in: RoundedRectangle(cornerRadius: 8))
                    }
                    let actionsError = model.actionsError ? model.actionsErrorMessage :
                        (model.unreadableActions > 0 ? "有 \(model.unreadableActions) 条动作记录没读出来" : nil)
                    readFailure(actionsError, id: "event-actions-error", reloadID: "event-actions-reload")
                    ForEach(relatedDecisions, id: \.self) { id in
                        Button { openDecision(id) } label: {
                            HStack {
                                Label("去要你定", systemImage: "tray")
                                Spacer(minLength: Space.xs)
                                Image(systemName: "chevron.right").foregroundStyle(soft)
                            }
                            .padding(Space.s)
                        }
                        .buttonStyle(ChatButtonStyle(radius: 10))
                        .background(ChatPalette.surface(.hover, dark: scheme == .dark),
                                    in: RoundedRectangle(cornerRadius: 10))
                        .accessibilityIdentifier("event-decision-\(id)")
                    }
                }
                technicalDetails(event, senderShown: senderName != nil, reason: reason,
                                 links: links, decisions: relatedDecisions, retryDetail: retryFeedback?.detail)
            }
            .padding(.vertical, Space.m)
            .frame(width: EventCenterLayout.detailWidth(width: width), alignment: .leading)
            .frame(maxWidth: .infinity)
        }
        .id(event.id)
        .accessibilityIdentifier("event-detail-\(event.id)")
    }

    private func readFailure(_ message: String?, id: String, reloadID: String) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            if let message {
                VStack(alignment: .leading, spacing: Space.xs) {
                    Text(message).foregroundStyle(failureColor).accessibilityIdentifier(id)
                    Button("重新读取") { model.reloadSelected() }.accessibilityIdentifier(reloadID)
                }
                .transition(Motion.insert(.micro))
            }
        }
        .animation(Motion.animation(.micro), value: message)
    }

    private func retryControl(_ event: AnpaiAPI.Event, message: String?) -> some View {
        let retrying = model.retrying.contains(event.id)
        return VStack(alignment: .leading, spacing: Space.xs) {
            Button {
                Task { await model.retry(event.id) }
            } label: {
                HStack(spacing: Space.xs) {
                    if retrying { ProgressView().controlSize(.small) }
                    Text(retrying ? "正在重新处理…" : "再试一次")
                        .contentTransition(Motion.content(.text))
                }
                .animation(Motion.animation(.micro), value: retrying)
            }
            .disabled(retrying)
            .accessibilityIdentifier("event-retry-\(event.id)")
            if let message {
                Text(message).foregroundStyle(failureColor)
                    .accessibilityIdentifier("event-retry-error-\(event.id)")
                    .transition(Motion.insert(.micro))
            }
        }
        .animation(Motion.animation(.micro), value: message)
    }

    private func technicalDetails(_ event: AnpaiAPI.Event, senderShown: Bool,
                                  reason: (label: String, text: String, rawCode: String)?,
                                  links: [EventLinkItem], decisions: [String],
                                  retryDetail: String?) -> some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            Button {
                detailsExpanded.toggle()
            } label: {
                HStack(spacing: Space.xs) {
                    Image(systemName: detailsExpanded ? "chevron.down" : "chevron.right")
                        .contentTransition(Motion.content(.symbol))
                        .animation(Motion.animation(.micro), value: detailsExpanded)
                    Text("详细")
                    Spacer(minLength: 0)
                }
                .padding(.vertical, Space.xs)
            }
            .buttonStyle(TextButtonStyle())
            .accessibilityIdentifier("event-detail-\(event.id)-details")
            .accessibilityValue(detailsExpanded ? "已展开" : "已收起")
            if detailsExpanded {
                VStack(alignment: .leading, spacing: Space.s) {
                    identifierField("事件编号", event.id, id: "event-detail-\(event.id)-id")
                    identifierField("发送者编号", event.sender_id,
                                    id: senderShown ? "event-detail-\(event.id)-sender-id" : "event-detail-\(event.id)-sender")
                    if let group = event.group_id {
                        identifierField("群编号", group, id: "event-detail-\(event.id)-group")
                    }
                    if let thread = event.thread_id {
                        identifierField("来源对话编号", thread, id: "event-detail-\(event.id)-thread")
                    }
                    if let reason {
                        identifierField("处理代码", reason.rawCode, id: "event-detail-\(event.id)-reason-code")
                    }
                    if let retryDetail {
                        identifierField("再试一次时的错误", retryDetail, id: "event-retry-error-detail-\(event.id)")
                    }
                    if let rawDetail = model.rawErrorDetail?.detail {
                        identifierField("读原文时的错误", rawDetail, id: "event-raw-error-detail")
                    }
                    if let actionsDetail = model.actionsErrorDetail?.detail {
                        identifierField("读动作记录时的错误", actionsDetail, id: "event-actions-error-detail")
                    }
                    ForEach(model.actions, id: \.id) { action in
                        VStack(alignment: .leading, spacing: Space.xxs) {
                            identifierField("动作编号", action.id, id: "event-action-\(action.id)-id")
                            identifierField("动作代码", action.action, id: "event-action-\(action.id)-name")
                            if let plugin = action.target.plugin_id {
                                identifierField("插件编号", plugin, id: "event-action-\(action.id)-target")
                            }
                            if let rawStatus = EventModel.actionStatus(action).unrecognizedRaw {
                                identifierField("动作状态", rawStatus, id: "event-action-\(action.id)-raw-status")
                            }
                            if let draftDetail = model.draftErrorDetails[action.id]?.detail {
                                identifierField("读草稿时的错误", draftDetail, id: "event-action-\(action.id)-error-detail")
                            }
                        }
                    }
                    ForEach(links) { item in
                        if let id = item.link.bot_id {
                            identifierField("员工编号", id, id: "event-\(event.id)-link-\(item.index)-bot-id")
                        }
                        if let id = item.link.session_id {
                            identifierField("对话编号", id, id: "event-\(event.id)-link-\(item.index)-session")
                        }
                        if let id = item.link.message_id {
                            identifierField("消息编号", id, id: "event-\(event.id)-link-\(item.index)-message")
                        }
                    }
                    ForEach(decisions, id: \.self) { id in
                        identifierField("决定编号", id, id: "event-decision-\(id)-id")
                    }
                }
                .padding(.top, Space.xs)
                .frame(maxWidth: .infinity, alignment: .leading)
                .transition(Motion.insert(.standard))
            }
        }
        .font(.caption)
        .animation(Motion.animation(.standard), value: detailsExpanded)
    }

    func triggerOpenSettings(for event: AnpaiAPI.Event) {
        guard model.needsSettings(event) else { return }
        openSettings?(.plugins)
    }

    private func section<Content: View>(_ title: String, id: String, @ViewBuilder content: () -> Content) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            Text(title).font(.headline).accessibilityIdentifier(id)
            content()
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
    private func field(_ title: String, _ value: String, id: String) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            Text(title).font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark))
            EventValue(value: value).accessibilityIdentifier(id)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
    private func identifierField(_ title: String, _ value: String, id: String) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            Text(title).font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark)).accessibilityIdentifier("\(id)-label")
            Text(verbatim: EventText.clean(value)).textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading).accessibilityIdentifier(id)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
}
