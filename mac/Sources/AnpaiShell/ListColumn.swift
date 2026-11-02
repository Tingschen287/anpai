import SwiftUI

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
        VStack(spacing: 0) {
            HStack {
                Spacer()
                SmallIconButton("magnifyingglass", help: "搜索") {}
                SmallIconButton("plus", help: "添加 bot") {}
            }
            .padding(.horizontal, 14)
            .padding(.top, 14)

            if state.route.section == .staff {
                Text("员工")
                    .font(.system(size: 15, weight: .semibold))
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(.horizontal, 22)
                    .padding(.top, 16)
                Spacer()
            } else {
                Button { state.select(leadID: "main") } label: {
                    VStack(spacing: 6) {
                        BotAvatar(size: 56, color: preferences.accent.colors(dark: dark).accent,
                                  ink: preferences.accent.colors(dark: dark).ink)
                        Text(store.snapshot?.project.displayName ?? "安排")
                            .font(.system(size: 12, weight: .semibold))
                            .foregroundStyle(ShellPalette.text(dark))
                    }
                    .padding(.horizontal, 14).padding(.vertical, 8)
                    .background(RoundedRectangle(cornerRadius: 14).fill(ShellPalette.selected(dark)))
                }
                .buttonStyle(.plain)
                .frame(maxWidth: .infinity)
                .padding(.top, 8)

                VStack(spacing: 6) {
                    HStack(spacing: 11) {
                        ZStack {
                            RoundedRectangle(cornerRadius: 11).fill(preferences.accent.colors(dark: dark).accent)
                            Image(systemName: "tray")
                                .font(.system(size: 16))
                                .foregroundStyle(preferences.accent.colors(dark: dark).ink)
                        }
                        .frame(width: 36, height: 36)
                        Text("要你定").font(.system(size: 14, weight: .semibold))
                        Spacer()
                    }
                    .padding(.horizontal, 10).padding(.vertical, 9)
                    .contentShape(Rectangle())
                }
                .padding(.horizontal, 10)
                .padding(.top, 12)
                Spacer()
            }
        }
        .frame(maxHeight: .infinity)
        .background(ShellPalette.sidebar(dark))
        .overlay(alignment: .trailing) { Rectangle().fill(ShellPalette.line(dark)).frame(width: 1) }
    }
}
