import LiangUI
import SwiftUI

/// The rail: the chat logo lives beside the list title. At the foot,
/// the rings, the company ring, settings and appearance — every
/// control a 32-point square 4 points from the next, groups split by one rule.
public struct RailView: View {
    let quota: any QuotaDataSource
    let ringState: ShellRingState
    let ringActions: ShellRingActions
    let preferences: ShellPreferences
    let state: ShellState
    /// Something waits in 要你定: the conversation section carries a dot.
    let pendingDecisions: Bool
    let returnToChat: () -> Void
    @Environment(\.colorScheme) private var scheme

    public init(quota: any QuotaDataSource, ringState: ShellRingState, ringActions: ShellRingActions,
                preferences: ShellPreferences, state: ShellState, pendingDecisions: Bool = false,
                returnToChat: @escaping () -> Void = {}) {
        self.returnToChat = returnToChat
        self.quota = quota
        self.ringState = ringState
        self.ringActions = ringActions
        self.preferences = preferences
        self.state = state
        self.pendingDecisions = pendingDecisions
    }

    private var chat: Bool { !state.showsBoard && !state.showsWork && state.route.section == .conversation }

    public var body: some View {
        let dark = scheme == .dark
        let colors = preferences.accent.colors(dark: dark)
        VStack(spacing: 0) {
            if chat {
                Color.clear.chatTitleBar()
            } else {
                BrandLogo(preference: preferences.logo, customPath: preferences.customLogoPath,
                          accent: colors.accent, ink: colors.ink)
                    .accessibilityIdentifier("rail-logo")
                    .frame(height: Metrics.header)
            }
            VStack(spacing: Space.xxs) {
                RailIconButton("bubble.left.and.bubble.right", help: "对话",
                               selected: state.route.section == .conversation && !state.showsBoard && !state.showsWork) {
                    if chat { returnToChat() }
                    if state.route.section != .conversation { state.select(section: .conversation) }
                    state.showsBoard = false
                    state.showsWork = false
                }
                .overlay(alignment: .topTrailing) {
                    if pendingDecisions {
                        Circle().fill(colors.accent).frame(width: 7, height: 7).offset(x: -3, y: 3)
                            .allowsHitTesting(false).accessibilityHidden(true)
                    }
                }
                .accessibilityIdentifier("section-conversation")
                RailIconButton("checklist", help: "活与看板", selected: state.showsWork && !state.showsBoard) {
                    state.showsWork = true
                    state.showsBoard = false
                }
                .accessibilityIdentifier("work-section")
            }
            Spacer(minLength: Space.xs)
            VStack(spacing: Space.xxs) {
                RailRings(model: quota, state: ringState, actions: ringActions)
                RailRule()
                RailIconButton("gearshape", help: "设置") { state.showsSettings = true }
                    .accessibilityIdentifier("open-settings")
                RailIconButton(dark ? "sun.max" : "moon", help: dark ? "浅色" : "深色") {
                    preferences.appearance = dark ? .light : .dark
                }
                .contentTransition(Motion.content(.symbol))
                .animation(Motion.animation(.micro), value: dark)
            }
            .foregroundStyle(LiangUI.Theme.text)
        }
        .padding(.bottom, Space.s)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(.horizontal, Space.s)
        .background {
            if chat { ChatSidebarFill() } else { ShellPalette.sidebar(dark) }
        }
        .overlay(alignment: .trailing) {
            Hairline(vertical: true).padding(.top, chat ? Metrics.chatHeader : 0)
        }
    }
}
