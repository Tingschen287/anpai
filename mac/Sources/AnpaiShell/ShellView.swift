import AppKit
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

    /// The hover capsule is 30 points tall (`HoverLine`). Centering uses that
    /// height so the line does not wait a second layout pass for its own size.
    private static let hoverLineHeight: CGFloat = 30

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
                if !state.showsBoard, ringState.open != nil {
                    QuotaDetailView(model: quota, state: ringState, actions: ringActions) {
                        AnyView(Button(ringState.numbers ? "只显示圆环" : "显示数字") { ringActions.toggleNumbers() })
                    }
                    .offset(x: layout.rail + 12, y: -112)
                    // Liang draws this action inside a menu. That menu does not
                    // open for a sent click, so the same action is a plain
                    // button under the card only when a test asks for it.
                    if getenv("ANPAI_UITEST").map({ String(cString: $0) == "1" }) == true {
                        TestNumberButton(title: ringState.numbers ? "只显示圆环" : "显示数字") {
                            ringActions.toggleNumbers()
                        }
                        .frame(width: 120, height: 28)
                        .offset(x: layout.rail + 24, y: -80)
                    }
                }
            }
            .background(ShellPalette.background(dark))
            .foregroundStyle(ShellPalette.text(dark))
            .overlayPreferenceValue(RingFramesKey.self) { frames in
                GeometryReader { proxy in
                    if !state.showsBoard, ringState.open == nil, let id = ringState.hover, let anchor = frames[id] {
                        let rect = proxy[anchor]
                        // Center the line on the button that was actually laid out.
                        QuotaDetailView(model: quota, state: ringState, actions: ringActions) {
                            AnyView(EmptyView())
                        }
                        .fixedSize()
                        .accessibilityIdentifier("hover-line")
                        .offset(x: layout.rail + 12,
                                y: HoverPlacement.top(midY: rect.midY,
                                                       tipHeight: Self.hoverLineHeight,
                                                       windowHeight: proxy.size.height))
                    }
                }
                .allowsHitTesting(false)
            }
            .sheet(isPresented: Binding(get: { state.showsSettings }, set: { state.showsSettings = $0 })) {
                SettingsView(preferences: preferences)
            }
        }
        .environment(\.colorScheme, preferences.appearance.colorScheme)
        .preferredColorScheme(preferences.appearance.colorScheme)
    }
}

/// A plain AppKit button. SwiftUI's button stops the process when a test
/// clicks it, so the test-only control uses this instead.
private struct TestNumberButton: NSViewRepresentable {
    let title: String
    let action: () -> Void

    func makeNSView(context: Context) -> NSButton {
        let button = NSButton(title: title, target: context.coordinator, action: #selector(Coordinator.press))
        button.bezelStyle = .rounded
        button.setButtonType(.momentaryPushIn)
        button.setAccessibilityIdentifier("toggle-numbers")
        return button
    }

    func updateNSView(_ button: NSButton, context: Context) {
        button.title = title
        context.coordinator.action = action
    }

    func makeCoordinator() -> Coordinator { Coordinator(action) }

    final class Coordinator: NSObject {
        var action: () -> Void
        init(_ action: @escaping () -> Void) { self.action = action }
        @objc func press() { action() }
    }
}
