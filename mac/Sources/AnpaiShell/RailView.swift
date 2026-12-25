import LiangUI
import SwiftUI

/// Navigation above, sources and preferences at the foot of the rail.
public struct RailView: View {
    let quota: any QuotaDataSource
    let ringState: ShellRingState
    let ringActions: ShellRingActions
    let preferences: ShellPreferences
    let state: ShellState
    let ringPreferences: QuotaRingPreferences?
    /// Something waits in 要你定: the conversation section carries a dot.
    let pendingDecisions: Bool
    let returnToChat: () -> Void
    @Environment(\.colorScheme) private var scheme

    public init(quota: any QuotaDataSource, ringState: ShellRingState, ringActions: ShellRingActions,
                preferences: ShellPreferences, state: ShellState, pendingDecisions: Bool = false,
                ringPreferences: QuotaRingPreferences? = nil,
                returnToChat: @escaping () -> Void = {}) {
        self.returnToChat = returnToChat
        self.quota = quota
        self.ringState = ringState
        self.ringActions = ringActions
        self.preferences = preferences
        self.state = state
        self.ringPreferences = ringPreferences
        self.pendingDecisions = pendingDecisions
    }

    public var body: some View {
        let dark = scheme == .dark
        let colors = preferences.accent.colors(dark: dark)
        VStack(spacing: 0) {
            Color.clear.chatTitleBar()
            VStack(spacing: Space.xxs) {
                navigationButton("bubble.left.and.bubble.right", help: "对话", size: Metrics.railSymbol,
                               selected: state.route.section == .conversation && !state.showsBoard && !state.showsWork) {
                    if !state.showsBoard && !state.showsWork && state.route.section == .conversation {
                        returnToChat()
                    }
                    if state.route.section != .conversation { state.select(section: .conversation) }
                    state.showsBoard = false
                    state.showsWork = false
                }
                .overlay(alignment: .topTrailing) {
                    if pendingDecisions {
                        Circle().fill(colors.accent)
                            .frame(width: 7, height: 7)
                            .padding(2)
                            .background(ChatPalette.sidebar(dark), in: Circle())
                            .offset(x: -1, y: 1)
                            .allowsHitTesting(false).accessibilityHidden(true)
                            .transition(Motion.popover)
                    }
                }
                .motionPresence(pendingDecisions, tier: Motion.reduced ? .fade : .quick)
                .accessibilityIdentifier("section-conversation")
                navigationButton("person.2", help: "员工", size: Metrics.railSymbol,
                                 selected: state.route.section == .staff && !state.showsWork && !state.showsBoard) {
                    if state.route.section != .staff { state.select(section: .staff) }
                    state.showsBoard = false
                    state.showsWork = false
                }
                .accessibilityIdentifier("section-staff")
                navigationButton("checklist", help: "活", size: Metrics.railSymbol + 2,
                                 selected: state.showsWork && !state.showsBoard) {
                    state.showsWork = true
                    state.showsBoard = false
                }
                .accessibilityIdentifier("work-section")
            }
            Spacer(minLength: Space.xs)
            let visiblePersonal = ringPreferences?.orderedPersonal(quota.shownPersonal) ?? quota.shownPersonal
            let showsCompany = quota.showsCompany && !(ringPreferences?.isHidden(QuotaRingPreferences.companyID) ?? false)
            let hasVisibleRings = !visiblePersonal.isEmpty || showsCompany
            VStack(spacing: Space.xxs) {
                if hasVisibleRings {
                    RailRings(model: quota, state: ringState, actions: ringActions, ringConfig: ringPreferences)
                        .padding(.horizontal, -Space.xs)
                    RailRule()
                }
                RailIconButton("gearshape", help: "设置") { state.showsSettings = true }
                    .accessibilityIdentifier("open-settings")
                RailIconButton(dark ? "sun.max" : "moon", help: dark ? "浅色" : "深色") {
                    preferences.appearance = dark ? .light : .dark
                }
                .contentTransition(Motion.content(.symbol))
                .animation(Motion.animation(.micro), value: dark)
            }
            .foregroundStyle(LiangUI.Theme.text)
            .onChange(of: hasVisibleRings) { _, visible in
                if !visible, ringState.open != nil {
                    ringActions.close()
                }
            }
        }
        .padding(.bottom, Space.s)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(.horizontal, Space.s)
        .background {
            Color.clear.contentShape(Rectangle())
                .onTapGesture { if ringState.open != nil { ringActions.close() } }
        }
        .background {
            ChatSidebarFill()
        }
        .overlay(alignment: .trailing) {
            Hairline(vertical: true).padding(.top, Metrics.chatHeader)
        }
    }

    private func navigationButton(_ symbol: String, help: String, size: CGFloat, selected: Bool,
                                  action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: size, weight: .regular))
                .frame(width: Metrics.control, height: Metrics.control)
        }
        .buttonStyle(RailButtonStyle(selected: selected))
        .help(help)
        .accessibilityLabel(help)
    }
}
