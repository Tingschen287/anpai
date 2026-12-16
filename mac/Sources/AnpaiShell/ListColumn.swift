import SwiftUI

/// The list: a reserved header row, then rows on one grid — each
/// row's fill 8 points in from the column edges, its 28-point icon 8 points
/// further in, so the lead and「要你定」share a left edge, an icon size and a height.
public struct ListColumn: View {
    let store: ProjectStore
    let preferences: ShellPreferences
    let state: ShellState
    @Environment(\.colorScheme) private var scheme

    public init(store: ProjectStore, preferences: ShellPreferences, state: ShellState) {
        self.store = store
        self.preferences = preferences
        self.state = state
    }

    public var body: some View {
        let dark = scheme == .dark
        let colors = preferences.accent.colors(dark: dark)
        VStack(alignment: .leading, spacing: 0) {
            HStack(spacing: Space.xxs) {
                Spacer()
                // 搜索与添加 bot 将在功能实现后放回此处。
            }
            .frame(height: Metrics.header)

            if state.route.section == .staff {
                Button {
                    state.select(section: .conversation)
                } label: {
                    Label("返回对话", systemImage: "chevron.left")
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(Space.xs)
                }
                .buttonStyle(RowButtonStyle())
                .accessibilityIdentifier("staff-return-to-chat")
                Spacer()
            } else {
                VStack(spacing: Space.xxs) {
                    Button { state.select(leadID: "main") } label: {
                        ListRow(title: store.snapshot?.project.displayName ?? "安排", selected: true) {
                            BotAvatar(size: Metrics.rowIcon, color: colors.accent, ink: colors.ink)
                        }
                    }
                    .buttonStyle(RowButtonStyle())
                    .accessibilityIdentifier("lead-main")
                    ListRow(title: "要你定", selected: false) {
                        ZStack {
                            RoundedRectangle(cornerRadius: Metrics.rowIcon * 0.3, style: .continuous).fill(colors.accent)
                            Image(systemName: "tray")
                                .font(.system(size: Metrics.headerSymbol, weight: .medium))
                                .foregroundStyle(colors.ink)
                        }
                        .frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                    }
                    .accessibilityIdentifier("decisions")
                }
                Spacer()
            }
        }
        .padding(.horizontal, Space.xs)
        .frame(maxHeight: .infinity)
        .background(ShellPalette.sidebar(dark))
        .overlay(alignment: .trailing) { Hairline(vertical: true) }
    }
}

/// One list row: an icon, a title, the selection fill when chosen. Inside a `RowButtonStyle` button the
/// style adds hover and press under it; the row keeps its size and padding either way.
struct ListRow<Icon: View>: View {
    let title: String
    let selected: Bool
    @ViewBuilder let icon: Icon
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        HStack(spacing: Space.xs) {
            icon
            Text(title)
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(ShellPalette.text(dark))
                .lineLimit(1).truncationMode(.middle)
            Spacer(minLength: 0)
        }
        .padding(.horizontal, Space.xs)
        .frame(height: Metrics.row)
        .background(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
            .fill(selected ? ShellPalette.selected(dark) : .clear))
        .contentShape(Rectangle())
        .accessibilityElement(children: .combine)
    }
}
