import SwiftUI

public struct MainColumn: View {
    let store: ProjectStore
    let state: ShellState
    let showsContext: Bool
    let accent: Color
    let ink: Color
    let toggleContext: () -> Void
    @Environment(\.colorScheme) private var scheme

    public init(store: ProjectStore, state: ShellState, showsContext: Bool,
                accent: Color = .clear, ink: Color = .clear,
                toggleContext: @escaping () -> Void) {
        self.store = store
        self.state = state
        self.showsContext = showsContext
        self.accent = accent
        self.ink = ink
        self.toggleContext = toggleContext
    }

    public var body: some View {
        let dark = scheme == .dark
        VStack(spacing: 0) {
            HStack(spacing: 12) {
                if state.route.section == .staff {
                    Image(systemName: "person.2").foregroundStyle(ShellPalette.muted(dark))
                    Text("员工").font(.system(size: 15, weight: .semibold))
                } else {
                    BotAvatar(size: 30, color: accent, ink: ink)
                    Text(store.snapshot?.project.displayName ?? "安排").font(.system(size: 15, weight: .semibold))
                    if let node = store.selectedNode {
                        Text(node.displayName).font(.system(size: 12.5)).foregroundStyle(ShellPalette.muted(dark)).lineLimit(1)
                    }
                }
                Spacer()
                if state.route.section == .conversation {
                    SmallIconButton("sidebar.right", help: "项目与节点", selected: showsContext, action: toggleContext)
                }
            }
            .padding(.horizontal, 22)
            .frame(height: 60)
            .overlay(alignment: .bottom) { Rectangle().fill(ShellPalette.line(dark)).frame(height: 1) }

            // Node detail belongs to the conversation page alone; the staff
            // page never shows a node even if one is still selected (R4).
            let node = state.route.section == .staff ? nil : store.selectedNode
            if let error = store.errorCode {
                VStack(spacing: 12) {
                    Image(systemName: "exclamationmark.circle").font(.system(size: 28))
                    Text("读取服务不可用 · \(error)").font(.system(size: 13))
                }
                .foregroundStyle(ShellPalette.muted(dark))
                .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if let node {
                VStack(alignment: .leading, spacing: 18) {
                    HStack(spacing: 10) {
                        Circle().fill(StatusColor.color(node.status)).frame(width: 9, height: 9)
                        Text(node.displayName).font(.system(size: 20, weight: .semibold))
                    }
                    HStack(spacing: 24) {
                        Text(node.status)
                        if let attempt = node.attempt { Text("第 \(attempt) 轮") }
                        if let actor = node.actor { Text(actor).lineLimit(1) }
                    }
                    .font(.system(size: 13)).foregroundStyle(ShellPalette.muted(dark))
                    Spacer()
                }
                .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .topLeading)
                .padding(28)
            } else {
                Image(systemName: state.route.section == .staff ? "person.2" : "bubble.left.and.bubble.right")
                    .font(.system(size: 30, weight: .light))
                    .foregroundStyle(ShellPalette.line(dark))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .background(ShellPalette.background(dark))
    }
}
