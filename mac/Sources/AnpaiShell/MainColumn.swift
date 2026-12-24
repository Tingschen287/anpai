import AppKit
import SwiftUI

public struct MainColumn: View {
    let store: ProjectStore
    let state: ShellState
    let showsContext: Bool
    private var openWorkspace: (() -> Void)?
    let accent: Color
    let ink: Color
    let toggleContext: () -> Void
    let conversation: ConversationModel
    let decisionsShown: Bool
    @State private var editing = false
    @State private var focusSession: String?
    @State private var showsProjectErrorDetail = false
    @Environment(\.colorScheme) private var scheme
    #if DEBUG
    var measureSessionMenu: ((CGSize) -> Void)?
    #endif

    static func nodeStatusWord(_ status: String) -> String {
        switch status {
        case "planned": "未开始"
        case "ready": "可以开工"
        case "running": "进行中"
        case "submitted": "待验收"
        case "accepted": "已通过"
        case "rework": "要返工"
        case "blocked": "卡住了"
        case "failed": "失败"
        case "superseded": "已被取代"
        default: "状态不明"
        }
    }

    static func projectErrorDetail(_ code: String) -> String {
        let cleaned = DisplayText.clean(code).trimmingCharacters(in: .whitespacesAndNewlines)
        if cleaned.count <= 64 { return cleaned }
        return String(cleaned.prefix(64))
    }

    public init(store: ProjectStore, state: ShellState, showsContext: Bool,
                accent: Color = .clear, ink: Color = .clear,
                toggleContext: @escaping () -> Void) {
        self.store = store
        self.state = state
        self.showsContext = showsContext
        self.accent = accent
        self.ink = ink
        self.toggleContext = toggleContext
        self.conversation = .local()
        self.decisionsShown = false
    }

    init(store: ProjectStore, state: ShellState, showsContext: Bool, accent: Color, ink: Color,
         conversation: ConversationModel, decisionsShown: Bool, openWorkspace: (() -> Void)? = nil,
         toggleContext: @escaping () -> Void) {
        self.store = store; self.state = state; self.showsContext = showsContext
        self.accent = accent; self.ink = ink; self.conversation = conversation
        self.decisionsShown = decisionsShown; self.toggleContext = toggleContext
        self.openWorkspace = openWorkspace
    }

    private var titleText: String {
        DisplayText.clean(conversation.selectedBot?.name ?? store.snapshot?.project.displayName ?? "安排")
    }

    private var title: some View {
        Text(titleText)
            .font(.system(size: Metrics.chatTitle, weight: .semibold))
            .lineLimit(1).truncationMode(.tail)
            .accessibilityIdentifier("main-title")
    }

    @ViewBuilder private var sessionTitle: some View {
        let choices = conversation.sessionChoices
        if choices.count > 1 {
            let date = conversation.selectedSession.flatMap { session in
                session.id == choices.first?.id ? nil : SessionDate.label(session.started_at)
            }
            let menuWidth = sessionMenuWidth(date: date)
            // Native menu owns arrow keys, Return and Escape, and keeps selection on cancel.
            Menu {
                ForEach(choices, id: \.id) { session in
                    Button {
                        conversation.selectSession(session.id)
                    } label: {
                        let date = SessionDate.label(session.started_at)
                        let label = session.state == "ended" ? date + " · 已结束" : date
                        if session.id == conversation.selectedSessionID {
                            Label(label, systemImage: "checkmark")
                        } else { Text(label) }
                    }
                }
            } label: {
                HStack(spacing: Space.xs) {
                    title
                    if let date {
                        ViewThatFits(in: .horizontal) {
                            Text(date).font(.system(size: Metrics.chatCaption)).fixedSize()
                                .contentTransition(Motion.content(.text))
                                .animation(Motion.animation(.micro), value: date)
                            EmptyView()
                        }
                    }
                    Image(systemName: "chevron.down").font(.caption2)
                }
                .padding(.horizontal, Space.xs)
                .frame(width: menuWidth, height: Metrics.chatAction)
                .background(ChatPalette.surface(.hover, dark: scheme == .dark), in: RoundedRectangle(cornerRadius: Metrics.radius))
            }
            .menuStyle(.borderlessButton).menuIndicator(.hidden)
            .frame(width: menuWidth)
            .clipped()
            .contentShape(Rectangle())
            .help("切换对话").accessibilityLabel("切换对话")
            .accessibilityIdentifier("conversation-history")
            #if DEBUG
            .onGeometryChange(for: CGSize.self) { $0.size } action: { measureSessionMenu?($0) }
            #endif
        } else { title }
    }

    private func sessionMenuWidth(date: String?) -> CGFloat {
        let titleWidth = (titleText as NSString).size(withAttributes: [
            .font: NSFont.systemFont(ofSize: Metrics.chatTitle, weight: .semibold)
        ]).width
        let dateWidth = date.map {
            ($0 as NSString).size(withAttributes: [.font: NSFont.systemFont(ofSize: Metrics.chatCaption)]).width + Space.xs
        } ?? 0
        // Account for the chevron, its gap and the two horizontal insets.
        return min(Metrics.chatSessionMenuMax, ceil(titleWidth + dateWidth + Metrics.headerSymbol + 3 * Space.xs))
    }

    private func chatHeader(dark: Bool) -> some View {
        let showsStart = !decisionsShown && store.selectedNode == nil && conversation.selectedBot != nil
            && conversation.selectedSession?.state == "unknown" && conversation.startTitle != nil
        return HStack(spacing: Space.xs) {
            if decisionsShown {
                Image(systemName: "tray")
                    .font(.system(size: 16, weight: .medium))
                    .frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                    .background(ChatPalette.surface(.hover, dark: dark), in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
                Text("要你定").font(.system(size: Metrics.chatTitle, weight: .semibold))
                    .accessibilityIdentifier("main-title")
            } else if let node = store.selectedNode {
                Button {
                    state.select(section: .conversation)
                    store.selectedNode = nil
                } label: {
                    Label("返回对话", systemImage: "chevron.left")
                }
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .accessibilityIdentifier("node-return-to-chat")
                Text(node.displayName).font(.system(size: Metrics.chatNote))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .lineLimit(1).truncationMode(.middle)
            } else {
                if let lead = conversation.returnSupervisor {
                    Button {
                        state.select(leadID: lead.id)
                        conversation.returnToSupervisor()
                    } label: {
                        Label("返回 \(DisplayText.clean(lead.name))", systemImage: "chevron.left")
                            .lineLimit(1).truncationMode(.tail)
                    }
                    .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    .accessibilityIdentifier("worker-return-to-supervisor")
                }
                let bot = conversation.selectedBot
                BotAvatar(style: BotAvatarStyle.resolve(id: bot?.id ?? "main", type: bot?.type ?? "supervisor",
                                                        avatar: bot?.avatar ?? "circle", dark: dark),
                          size: Metrics.rowIcon)
                sessionTitle
            }
            Spacer(minLength: 0)
            if !decisionsShown, store.selectedNode == nil, conversation.selectedBot != nil {
                if showsStart {
                    ChatIconButton("square.and.pencil", help: "新开对话") {
                        Task { await conversation.startChat(focus: $focusSession) }
                    }
                    .disabled(conversation.busy || conversation.connection != .connected)
                    .accessibilityIdentifier("conversation-start")
                    .transition(Motion.appear)
                }
                Button { editing = true } label: {
                    ZStack {
                        Image(systemName: "person").font(.system(size: 15)).offset(x: -2)
                        Image(systemName: "pencil").font(.system(size: 11, weight: .medium))
                            .background(ChatPalette.surface(.paper, dark: dark), in: Circle())
                            .offset(x: 6, y: 4)
                    }.frame(width: Metrics.chatAction, height: Metrics.chatAction)
                }
                .buttonStyle(ChatButtonStyle())
                .help("员工设定").accessibilityLabel("员工设定")
                .accessibilityIdentifier("bot-edit")
                Divider().frame(height: Space.m)
            }
            ChatIconButton("sidebar.right", help: "关联项目", selected: showsContext) {
                toggleContext()
            }.accessibilityIdentifier("toggle-context")
        }
        .motionPresence(showsStart, tier: .quick)
        .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
        .padding(.leading, Space.l).padding(.trailing, Space.m)
        .chatTitleBar()
        .overlay(alignment: .bottom) { Hairline() }
        .sheet(isPresented: $editing) {
            if let bot = conversation.selectedBot {
                BotEditor(client: conversation.client, bot: bot) { conversation.savedBot($0) }
            }
        }
    }

    public var body: some View {
        let dark = scheme == .dark
        VStack(spacing: 0) {
            if state.route.section == .staff {
                HStack(spacing: Space.xs) {
                    Image(systemName: "person.2").font(.system(size: Metrics.railSymbol))
                        .foregroundStyle(ShellPalette.muted(dark))
                        .frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                    Text("员工").font(.system(size: 15, weight: .semibold))
                    Spacer()
                }
                .padding(.leading, Space.m).padding(.trailing, Space.xs)
                .chatTitleBar()
                .overlay(alignment: .bottom) { Hairline() }
            } else {
                chatHeader(dark: dark)
            }

            // Node detail belongs to the conversation page alone; the staff
            // page never shows a node even if one is still selected (R4).
            let node = state.route.section == .staff ? nil : store.selectedNode
            if state.route.section == .conversation && decisionsShown {
                DecisionsView(model: conversation, projectName: store.snapshot?.project.displayName)
            } else if state.route.section == .conversation && node == nil {
                if conversation.offersWorkspaceSetup, let openWorkspace {
                    Button("设置工作空间", action: openWorkspace)
                        .buttonStyle(ChatPrimaryButtonStyle())
                        .accessibilityIdentifier("empty-workspace-settings")
                        .frame(maxWidth: .infinity, maxHeight: .infinity)
                } else {
                    ConversationView(model: conversation, focusSession: $focusSession,
                                     projectName: store.snapshot?.project.displayName)
                }
            } else if let error = store.errorCode {
                VStack(spacing: Space.s) {
                    Image(systemName: "exclamationmark.circle").font(.system(size: 24, weight: .light))
                    Text("连不上项目数据").font(.system(size: 13))
                    DisclosureGroup("详细", isExpanded: $showsProjectErrorDetail) {
                        Text(Self.projectErrorDetail(error))
                            .font(.system(size: 12))
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .font(.system(size: 12))
                    .frame(maxWidth: 320)
                }
                .foregroundStyle(ShellPalette.soft(dark))
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let node {
                VStack(alignment: .leading, spacing: Space.s) {
                    HStack(spacing: Space.xs) {
                        Circle().fill(StatusColor.color(node.status)).frame(width: 8, height: 8)
                        Text(node.displayName).font(.system(size: 20, weight: .semibold))
                    }
                    HStack(spacing: Space.l) {
                        Text(Self.nodeStatusWord(node.status))
                        if let attempt = node.attempt { Text("第 \(attempt) 轮") }
                        if let actor = node.actor { Text(actor).lineLimit(1) }
                    }
                    .font(.system(size: 13)).foregroundStyle(ShellPalette.soft(dark))
                    .padding(.leading, Space.m)
                    Spacer()
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                .padding(Space.l)
            } else {
                Image(systemName: state.route.section == .staff ? "person.2" : "bubble.left.and.bubble.right")
                    .font(.system(size: 28, weight: .light))
                    .foregroundStyle(ShellPalette.line(dark))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(state.route.section == .conversation ? ChatPalette.surface(.paper, dark: dark) : ShellPalette.background(dark))
    }
}
