import SwiftUI

private struct EventValue: View {
    let value: String
    var body: some View { PlainExternalText(value: EventText.clean(value)) }
}

struct EventCenterView: View {
    let model: EventModel
    let decisions: [AnpaiAPI.Decision]
    let bots: [AnpaiAPI.Bot]
    let openDecision: (String) -> Void
    @Environment(\.colorScheme) private var scheme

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
                        if model.items.isEmpty { Text("暂无事件").foregroundStyle(ShellPalette.soft(scheme == .dark)).padding(Space.m).accessibilityIdentifier("event-empty") }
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
                    Image(systemName: "tray.full").font(.system(size: 28, weight: .light))
                        .foregroundStyle(.secondary).frame(maxWidth: .infinity, maxHeight: .infinity)
                }
            }
        }
    }
    private func row(_ event: AnpaiAPI.Event) -> some View {
        let status = EventModel.status(event)
        return VStack(alignment: .leading, spacing: Space.xxs) {
            HStack {
                Text(verbatim: EventText.clean(event.source)).fontWeight(.semibold).lineLimit(1)
                    .accessibilityIdentifier("event-\(event.id)-source")
                Spacer(minLength: Space.xxs)
                Text(SessionDate.label(EventText.clean(event.received_at))).font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark))
                    .accessibilityIdentifier("event-\(event.id)-time")
            }
            Text(verbatim: EventText.clean(event.sender_id)).font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark)).lineLimit(1)
                .accessibilityIdentifier("event-\(event.id)-sender")
            Text(verbatim: EventText.clean(event.triage?.summary ?? "暂无摘要")).lineLimit(2)
                .accessibilityIdentifier("event-\(event.id)-summary")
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
    private func detail(_ event: AnpaiAPI.Event) -> some View {
        ScrollView {
            VStack(alignment: .leading, spacing: Space.m) {
                HStack {
                    Label(EventModel.status(event).0, systemImage: EventModel.status(event).1)
                        .foregroundStyle(statusColor(event)).accessibilityIdentifier("event-detail-\(event.id)-status")
                    Spacer()
                    Text(SessionDate.label(EventText.clean(event.received_at)))
                        .accessibilityIdentifier("event-detail-\(event.id)-time")
                }.font(.caption)
                if model.canRetry(event) {
                    Button(model.retrying.contains(event.id) ? "重试中" : "重试") {
                        Task { await model.retry(event.id) }
                    }
                    .disabled(model.retrying.contains(event.id))
                    .accessibilityIdentifier("event-retry-\(event.id)")
                    if model.retryFailures.contains(event.id) {
                        Text("重试请求失败").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                            .accessibilityIdentifier("event-retry-error-\(event.id)")
                    }
                }
                section("从哪来", id: "event-detail-\(event.id)-origin") {
                    field("来源", event.source, id: "event-detail-\(event.id)-source")
                    field("发送者", event.sender_id, id: "event-detail-\(event.id)-sender")
                    if let group = event.group_id {
                        identifierField("群", group, id: "event-detail-\(event.id)-group")
                    }
                    if let thread = event.thread_id {
                        identifierField("对话", thread, id: "event-detail-\(event.id)-thread")
                    }
                    if let triage = event.triage {
                        field("摘要", triage.summary, id: "event-detail-\(event.id)-summary")
                    }
                    if let reason = event.processing?.reason { field("原因", reason, id: "event-detail-\(event.id)-reason") }
                    if let raw = model.raw { field("原文", raw, id: "event-detail-\(event.id)-raw") }
                    else if model.rawError { Text("原文读取失败").foregroundStyle(ShellPalette.blockedText(scheme == .dark)).accessibilityIdentifier("event-raw-error") }
                }
                section("去了哪", id: "event-detail-\(event.id)-destination") {
                    field("去向", EventModel.route(event.route), id: "event-detail-\(event.id)-route")
                    ForEach(Array((event.links ?? []).enumerated()), id: \.offset) { index, link in
                        if let id = link.bot_id {
                            field("bot", bots.first(where: { $0.id == id })?.name ?? id, id: "event-\(event.id)-link-\(index)-bot")
                        }
                        if let id = link.session_id { field("会话", id, id: "event-\(event.id)-link-\(index)-session") }
                        if let id = link.message_id { field("消息", id, id: "event-\(event.id)-link-\(index)-message") }
                    }
                    ForEach(model.actions, id: \.id) { action in
                        VStack(alignment: .leading, spacing: Space.xs) {
                            field("动作", action.action, id: "event-action-\(action.id)-name")
                            if let plugin = action.target.plugin_id { field("目标", plugin, id: "event-action-\(action.id)-target") }
                            field("状态", actionStatus(action), id: "event-action-\(action.id)-status")
                            if let draft = model.drafts[action.id] {
                                field("草稿", draft, id: "event-action-\(action.id)-draft")
                            } else if model.draftFailures.contains(action.id) {
                                Text("草稿读取失败").foregroundStyle(ShellPalette.blockedText(scheme == .dark)).accessibilityIdentifier("event-action-\(action.id)-error")
                            }
                        }.padding(Space.s).background(Color.secondary.opacity(0.07), in: RoundedRectangle(cornerRadius: 8))
                    }
                    if model.actionsError || model.unreadableActions > 0 {
                        Text(model.actionsError ? "动作记录读取失败" : "动作记录读取失败：\(model.unreadableActions)")
                            .foregroundStyle(ShellPalette.blockedText(scheme == .dark)).accessibilityIdentifier("event-actions-error")
                    }
                    ForEach(model.decisionIDs(decisions), id: \.self) { id in
                        Button { openDecision(id) } label: {
                            HStack { Label("要你定", systemImage: "tray"); Spacer(); EventValue(value: id); Image(systemName: "chevron.right") }
                        }.buttonStyle(.plain).accessibilityIdentifier("event-decision-\(id)")
                    }
                }
                if model.loading { ProgressView().accessibilityIdentifier("event-loading") }
            }.padding(Space.m).frame(maxWidth: .infinity, alignment: .leading)
        }.accessibilityIdentifier("event-detail-\(event.id)")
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
            Text(verbatim: EventText.clean(value)).lineLimit(1).truncationMode(.tail)
                .frame(maxWidth: .infinity, alignment: .leading).accessibilityIdentifier(id)
        }.frame(maxWidth: .infinity, alignment: .leading)
    }
    private func actionStatus(_ action: AnpaiAPI.Action) -> String {
        if action.effect == "external" && action.shadow && !action.executed {
            switch action.status {
            case "shadowed": return "影子草稿"
            case "awaiting_decision": return "等待决定"
            case "denied": return "已拒绝"
            default: return "状态未知"
            }
        }
        return "状态未知"
    }
}
