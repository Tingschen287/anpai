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
    let decisions: [AnpaiAPI.Decision]
    let bots: [AnpaiAPI.Bot]
    let openSettings: ((SettingsSection) -> Void)?
    let openDecision: (String) -> Void
    @Environment(\.colorScheme) private var scheme
    @State private var detailsExpanded = false
    @State private var listLoadingVisible = false

    init(model: EventModel, decisions: [AnpaiAPI.Decision], bots: [AnpaiAPI.Bot],
         openSettings: ((SettingsSection) -> Void)? = nil,
         openDecision: @escaping (String) -> Void) {
        self.model = model
        self.decisions = decisions
        self.bots = bots
        self.openSettings = openSettings
        self.openDecision = openDecision
    }

    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Image(systemName: "tray.full").frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                Text("事件").font(.system(size: 15, weight: .semibold)).accessibilityIdentifier("event-title")
                Spacer()
            }.padding(.horizontal, Space.m).frame(height: Metrics.header)
                .overlay(alignment: .bottom) { Hairline() }
            HStack(spacing: 0) {
                ScrollView {
                    LazyVStack(spacing: Space.xxs) {
                        if model.items.isEmpty {
                            if model.hasLoadedList {
                                Text("还没有事件").foregroundStyle(ShellPalette.soft(scheme == .dark)).padding(Space.m)
                                    .accessibilityIdentifier("event-empty")
                            } else if listLoadingVisible {
                                Text("正在读取…").foregroundStyle(ShellPalette.soft(scheme == .dark)).padding(Space.m)
                                    .accessibilityIdentifier("event-list-loading")
                            }
                        }
                        ForEach(model.ordered, id: \.id) { event in
                            Button { model.select(event.id) } label: { row(event) }
                                .buttonStyle(.plain).accessibilityIdentifier("event-\(event.id)")
                        }
                    }.padding(Space.xs)
                }.frame(width: 260).accessibilityIdentifier("event-list")
                    .background(ShellPalette.sidebar(scheme == .dark))
                    .overlay(alignment: .trailing) { Hairline(vertical: true) }
                if let event = model.selected { detail(event) }
                else {
                    VStack(spacing: Space.s) {
                        Image(systemName: "tray.full").font(.system(size: 28, weight: .light))
                        if !model.items.isEmpty {
                            Text("选一个事件").font(.callout)
                                .accessibilityIdentifier("event-detail-empty")
                        } else if model.hasLoadedList {
                            Text("还没有事件").font(.callout)
                                .accessibilityIdentifier("event-detail-empty")
                        } else if listLoadingVisible {
                            Text("正在读取…").font(.callout)
                                .accessibilityIdentifier("event-detail-loading")
                        }
                    }
                    .foregroundStyle(.secondary).frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
        }
        .task(id: model.hasLoadedList) {
            if model.hasLoadedList {
                listLoadingVisible = false
                return
            }
            listLoadingVisible = false
            try? await Task.sleep(for: .milliseconds(300))
            guard !Task.isCancelled, !model.hasLoadedList else { return }
            listLoadingVisible = true
        }
        .onChange(of: model.selectedID) { _, _ in
            detailsExpanded = false
        }
    }
    private func row(_ event: AnpaiAPI.Event) -> some View {
        let status = EventModel.status(event, bots: bots)
        let senderName = EventModel.botName(for: event.sender_id, bots: bots)
        return VStack(alignment: .leading, spacing: Space.xxs) {
            HStack {
                Text(verbatim: EventText.clean(event.source)).fontWeight(.semibold).lineLimit(1)
                    .accessibilityIdentifier("event-\(event.id)-source")
                Spacer(minLength: Space.xxs)
                Text(SessionDate.label(EventText.clean(event.received_at))).font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark))
                    .accessibilityIdentifier("event-\(event.id)-time")
            }
            if let senderName {
                Text(verbatim: senderName).font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark)).lineLimit(1)
                    .accessibilityIdentifier("event-\(event.id)-sender")
            }
            if let summary = event.triage?.summary {
                Text(verbatim: EventText.clean(summary)).lineLimit(2)
                    .accessibilityIdentifier("event-\(event.id)-summary")
            } else {
                Text("还没有摘要").foregroundStyle(ShellPalette.soft(scheme == .dark)).lineLimit(2)
                    .accessibilityIdentifier("event-\(event.id)-summary")
            }
            Label(status.0, systemImage: status.1).font(.caption).foregroundStyle(statusColor(event))
                .accessibilityIdentifier("event-\(event.id)-status")
        }.font(.system(size: 12)).padding(Space.s).frame(maxWidth: .infinity, alignment: .leading)
            .background(event.id == model.selectedID ? Color.accentColor.opacity(0.14) : .clear,
                        in: RoundedRectangle(cornerRadius: 8))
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
    private func detail(_ event: AnpaiAPI.Event) -> some View {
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
                    Button("再试一次") {
                        Task { await model.retry(event.id) }
                    }
                    .disabled(model.retrying.contains(event.id))
                    .accessibilityIdentifier("event-retry-\(event.id)")
                    if let retryFeedback {
                        Text(retryFeedback.message).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                            .accessibilityIdentifier("event-retry-error-\(event.id)")
                    }
                }
                section("从哪来", id: "event-detail-\(event.id)-origin") {
                    field("来源", event.source, id: "event-detail-\(event.id)-source")
                    if let senderName {
                        field("发送者", senderName, id: "event-detail-\(event.id)-sender")
                    }
                    if let triage = event.triage {
                        field("摘要", triage.summary, id: "event-detail-\(event.id)-summary")
                    }
                    if let reason {
                        field(reason.label, reason.text, id: "event-detail-\(event.id)-reason")
                    }
                    if let raw = model.raw {
                        field("原文", raw, id: "event-detail-\(event.id)-raw")
                    } else if model.rawError {
                        VStack(alignment: .leading, spacing: Space.xs) {
                            Text(model.rawErrorMessage)
                                .foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                                .accessibilityIdentifier("event-raw-error")
                            Button("重新读取") { model.reloadSelected() }
                                .accessibilityIdentifier("event-raw-reload")
                        }
                    }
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
                            } else if model.draftFailures.contains(action.id) {
                                Text(model.draftErrorMessage(for: action.id))
                                    .foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                                    .accessibilityIdentifier("event-action-\(action.id)-error")
                                Button("重新读取") { model.reloadSelected() }
                            }
                        }.padding(Space.s).background(Color.secondary.opacity(0.07), in: RoundedRectangle(cornerRadius: 8))
                    }
                    if model.actionsError || model.unreadableActions > 0 {
                        VStack(alignment: .leading, spacing: Space.xs) {
                            Text(model.actionsError ? model.actionsErrorMessage : "有 \(model.unreadableActions) 条动作记录没读出来")
                                .foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                                .accessibilityIdentifier("event-actions-error")
                            Button("重新读取") { model.reloadSelected() }
                                .accessibilityIdentifier("event-actions-reload")
                        }
                    }
                    ForEach(relatedDecisions, id: \.self) { id in
                        Button { openDecision(id) } label: {
                            HStack { Label("去要你定", systemImage: "tray"); Spacer(); Image(systemName: "chevron.right") }
                        }.buttonStyle(.plain).accessibilityIdentifier("event-decision-\(id)")
                    }
                }
                if model.showsLoadingIndicator {
                    HStack(spacing: Space.xs) {
                        ProgressView().controlSize(.small)
                        Text("正在读取…").font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark))
                    }.accessibilityIdentifier("event-loading")
                }
                technicalDetails(event, senderShown: senderName != nil, reason: reason,
                                 links: links, decisions: relatedDecisions, retryDetail: retryFeedback?.detail)
            }.padding(Space.m).frame(maxWidth: .infinity, alignment: .leading)
        }.accessibilityIdentifier("event-detail-\(event.id)")
    }
    private func technicalDetails(_ event: AnpaiAPI.Event, senderShown: Bool,
                                  reason: (label: String, text: String, rawCode: String)?,
                                  links: [EventLinkItem], decisions: [String],
                                  retryDetail: String?) -> some View {
        DisclosureGroup("详细", isExpanded: $detailsExpanded) {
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
        }
        .font(.caption)
        .accessibilityIdentifier("event-detail-\(event.id)-details")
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
            Text(verbatim: EventText.clean(value)).lineLimit(1).truncationMode(.tail).textSelection(.enabled)
                .frame(maxWidth: .infinity, alignment: .leading).accessibilityIdentifier(id)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
}
