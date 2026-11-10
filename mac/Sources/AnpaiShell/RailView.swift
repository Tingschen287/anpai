import LiangUI
import SwiftUI

/// The rail: the logo in the header row, the two sections, then at the foot
/// the rings, the company ring, settings, appearance and the avatar — every
/// control a 32-point square 4 points from the next, groups split by one rule.
public struct RailView: View {
    let quota: any QuotaDataSource
    let ringState: ShellRingState
    let ringActions: ShellRingActions
    let preferences: ShellPreferences
    let state: ShellState
    @Environment(\.colorScheme) private var scheme

    public init(quota: any QuotaDataSource, ringState: ShellRingState, ringActions: ShellRingActions,
                preferences: ShellPreferences, state: ShellState) {
        self.quota = quota
        self.ringState = ringState
        self.ringActions = ringActions
        self.preferences = preferences
        self.state = state
    }

    public var body: some View {
        let dark = scheme == .dark
        let colors = preferences.accent.colors(dark: dark)
        VStack(spacing: 0) {
            BrandLogo(preference: preferences.logo, customPath: preferences.customLogoPath,
                      accent: colors.accent, ink: colors.ink)
                .accessibilityIdentifier("rail-logo")
                .frame(height: Metrics.header)
            VStack(spacing: Space.xxs) {
                RailIconButton("bubble.left.and.bubble.right", help: "对话",
                               selected: state.route.section == .conversation && !state.showsBoard && !state.showsWork) {
                    state.select(section: .conversation)
                    state.showsBoard = false
                    state.showsWork = false
                }
                .accessibilityIdentifier("section-conversation")
                RailIconButton("person.2", help: "员工", selected: state.route.section == .staff && !state.showsBoard && !state.showsWork) {
                    state.select(section: .staff)
                    state.showsBoard = false
                    state.showsWork = false
                }
                .accessibilityIdentifier("section-staff")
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
                Text("我")
                    .font(.system(size: 11, weight: .semibold))
                    .foregroundStyle(ShellPalette.soft(dark))
                    .frame(width: Metrics.avatar, height: Metrics.avatar)
                    .background(Circle().fill(ShellPalette.selected(dark)))
                    .frame(width: Metrics.control, height: Metrics.control)
                    .accessibilityLabel("我的头像")
            }
            .foregroundStyle(LiangUI.Theme.text)
        }
        .padding(.bottom, Space.s)
        .frame(maxWidth: .infinity, maxHeight: .infinity)
        .padding(.horizontal, Space.s)
        .background(ShellPalette.sidebar(dark))
        .overlay(alignment: .trailing) { Hairline(vertical: true) }
    }
}
