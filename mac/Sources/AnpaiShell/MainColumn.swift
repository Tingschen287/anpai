import SwiftUI

public struct MainColumn: View {
    let store: ProjectStore
    let state: ShellState
    let showsContext: Bool
    let accent: Color
    let ink: Color
    let toggleContext: () -> Void
    let conversation: ConversationModel
    let decisionsShown: Bool
    @State private var showsProjectErrorDetail = false
    @Environment(\.colorScheme) private var scheme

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
         conversation: ConversationModel, decisionsShown: Bool, toggleContext: @escaping () -> Void) {
        self.store = store; self.state = state; self.showsContext = showsContext
        self.accent = accent; self.ink = ink; self.conversation = conversation
        self.decisionsShown = decisionsShown; self.toggleContext = toggleContext
    }

    public var body: some View {
        let dark = scheme == .dark
        VStack(spacing: 0) {
            HStack(spacing: Space.xs) {
                if state.route.section == .staff {
                    Image(systemName: "person.2").font(.system(size: Metrics.railSymbol))
                        .foregroundStyle(ShellPalette.muted(dark))
                        .frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                    Text("员工").font(.system(size: 15, weight: .semibold))
                } else if decisionsShown {
                    Image(systemName: "tray").frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                    Text("要你定").font(.system(size: 15, weight: .semibold))
                } else {
                    BotAvatar(size: Metrics.rowIcon, color: accent, ink: ink)
                    Text(DisplayText.clean(conversation.selectedBot?.name ?? store.snapshot?.project.displayName ?? "安排"))
                        .font(.system(size: 15, weight: .semibold))
                        .lineLimit(1)
                        .accessibilityIdentifier("main-title")
                    if let node = store.selectedNode {
                        Text(node.displayName).font(.system(size: 13)).foregroundStyle(ShellPalette.soft(dark))
                            .lineLimit(1).truncationMode(.middle)
                            .padding(.leading, Space.xxs)
                    }
                }
                Spacer(minLength: Space.xs)
                if state.route.section == .conversation {
                    SmallIconButton("sidebar.right", help: "项目", selected: showsContext) {
                        withAnimation(Motion.animation(.structure)) { toggleContext() }
                    }
                }
            }
            .padding(.leading, Space.m).padding(.trailing, Space.xs)
            .frame(height: Metrics.header)
            .overlay(alignment: .bottom) { Hairline() }

            // Node detail belongs to the conversation page alone; the staff
            // page never shows a node even if one is still selected (R4).
            let node = state.route.section == .staff ? nil : store.selectedNode
            if state.route.section == .conversation && decisionsShown {
                DecisionsView(model: conversation)
            } else if state.route.section == .conversation && node == nil {
                ConversationView(model: conversation)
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
        .background(ShellPalette.background(dark))
    }
}
