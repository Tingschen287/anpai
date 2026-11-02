import LiangUI
import SwiftUI

public struct ShellView: View {
    let store: ProjectStore
    let quota: any QuotaDataSource
    let preferences: ShellPreferences
    let state: ShellState
    let ringState: ShellRingState
    let ringActions: ShellRingActions

    public init(store: ProjectStore, quota: any QuotaDataSource, preferences: ShellPreferences, state: ShellState,
                ringState: ShellRingState, ringActions: ShellRingActions) {
        self.store = store
        self.quota = quota
        self.preferences = preferences
        self.state = state
        self.ringState = ringState
        self.ringActions = ringActions
    }

    /// The hovered ring's frame, remembered between layout passes (R5).
    @State private var hoverAnchor: CGRect?

    public var body: some View {
        GeometryReader { geometry in
            let dark = preferences.appearance.isDark
            let colors = preferences.accent.colors(dark: dark)
            let showsContext = preferences.contextVisible ?? ColumnLayout.defaultsContext(width: geometry.size.width)
            let layout = ColumnLayout.make(width: geometry.size.width,
                                           showsContext: showsContext && !state.showsBoard,
                                           quotaNumbers: preferences.quotaNumbers)
            ZStack(alignment: .bottomLeading) {
                HStack(spacing: 0) {
                    RailView(quota: quota, ringState: ringState, ringActions: ringActions,
                             preferences: preferences, state: state)
                        .frame(width: layout.rail)
                    if state.showsBoard {
                        FullDashboardView(model: quota, showsBrandMark: false, minimumSize: nil)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                            .overlay(alignment: .topTrailing) {
                                Button {
                                    state.showsBoard = false
                                } label: {
                                    Image(systemName: "xmark").frame(width: 30, height: 30)
                                }
                                .buttonStyle(LiangUI.QuietStyle(boxed: true))
                                .padding(.trailing, 44)
                                .padding(.top, 14)
                                .accessibilityLabel("关闭完整看板")
                            }
                    } else {
                        ListColumn(store: store, preferences: preferences, state: state)
                            .frame(width: layout.list)
                        MainColumn(store: store, state: state, showsContext: showsContext,
                                   accent: colors.accent, ink: colors.ink) {
                            preferences.contextVisible = !showsContext
                        }
                        .frame(width: layout.main)
                        if showsContext {
                            ContextColumn(store: store, state: state) {
                                preferences.contextVisible = false
                            }
                            .frame(width: layout.context)
                        }
                    }
                }
                if !state.showsBoard, ringState.hover != nil, ringState.open == nil,
                   let anchor = hoverAnchor {
                    // The hover line sits beside the ring it explains (F6 §3,
                    // R5): vertically centered on the hovered ring's slot,
                    // clamped so a top ring's line never leaves the window.
                    QuotaDetailView(model: quota, state: ringState, actions: ringActions) {
                        AnyView(EmptyView())
                    }
                    .fixedSize()
                    .offset(x: layout.rail + 12,
                            y: min(max(anchor.midY - 28, 12), geometry.size.height - 140) - geometry.size.height)
                }
                if !state.showsBoard, ringState.open != nil {
                    QuotaDetailView(model: quota, state: ringState, actions: ringActions) {
                        AnyView(Button(ringState.numbers ? "只显示圆环" : "显示数字") { ringActions.toggleNumbers() })
                    }
                    .offset(x: layout.rail + 12, y: -112)
                }
            }
            .background(ShellPalette.background(dark))
            .foregroundStyle(ShellPalette.text(dark))
            .sheet(isPresented: Binding(get: { state.showsSettings }, set: { state.showsSettings = $0 })) {
                SettingsView(preferences: preferences)
            }
            .onPreferenceChange(HoveredRingAnchor.self) { hoverAnchor = $0 }
        }
        .environment(\.colorScheme, preferences.appearance.colorScheme)
        .preferredColorScheme(preferences.appearance.colorScheme)
    }
}
