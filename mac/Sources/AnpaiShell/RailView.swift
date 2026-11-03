import LiangUI
import SwiftUI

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
        VStack(spacing: 6) {
            BrandLogo(preference: preferences.logo, customPath: preferences.customLogoPath,
                      accent: colors.accent, ink: colors.ink)
                .padding(.bottom, 10)
            RailIconButton("bubble.left.and.bubble.right", help: "对话",
                           selected: state.route.section == .conversation && !state.showsBoard) {
                state.select(section: .conversation)
                state.showsBoard = false
            }
            RailIconButton("person.2", help: "员工", selected: state.route.section == .staff && !state.showsBoard) {
                state.select(section: .staff)
                state.showsBoard = false
            }
            .accessibilityIdentifier("section-staff")
            Spacer(minLength: 8)
            MeasuredQuotaRings(model: quota, state: ringState, actions: ringActions)
                .foregroundStyle(LiangUI.Theme.text)
            Rectangle().fill(ShellPalette.line(dark)).frame(width: 28, height: 1).padding(.vertical, 6)
            RailIconButton("gearshape", help: "设置") { state.showsSettings = true }
            RailIconButton(dark ? "sun.max" : "moon", help: dark ? "浅色" : "深色") {
                preferences.appearance = dark ? .light : .dark
            }
            Text("我")
                .font(.system(size: 13, weight: .semibold))
                .foregroundStyle(ShellPalette.soft(dark))
                .frame(width: 34, height: 34)
                .background(Circle().fill(ShellPalette.selected(dark)))
                .accessibilityLabel("我的头像")
        }
        .padding(.top, 14)
        .padding(.bottom, 12)
        .frame(maxHeight: .infinity)
        .background(ShellPalette.sidebar(dark))
        .overlay(alignment: .trailing) { Rectangle().fill(ShellPalette.line(dark)).frame(width: 1) }
    }
}
