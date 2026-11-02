import LiangUI
import SwiftUI

/// The hovered ring's frame in the rail's own coordinate space (R5): the hover
/// line follows the ring it belongs to instead of sitting at a fixed spot.
public struct HoveredRingAnchor: PreferenceKey {
    public static var defaultValue: CGRect? { nil }
    public static func reduce(value: inout CGRect?, nextValue: () -> CGRect?) {
        value = value ?? nextValue()
    }
}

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

    /// The ids `QuotaRings` draws, in its own order: available personal
    /// rings, then the company ring. `QuotaRings` draws exactly these.
    private var ringIDs: [String] {
        let personal = quota.shownPersonal.map(\.id)
        return quota.showsCompany ? personal + ["company"] : personal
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
            Spacer(minLength: 8)
            QuotaRings(model: quota, state: ringState, actions: ringActions)
                .foregroundStyle(LiangUI.Theme.text)
                .background(HoverAnchorReader(state: ringState, ids: ringIDs))
            Rectangle().fill(ShellPalette.line(dark)).frame(width: 28, height: 1).padding(.vertical, 6)
            // Sources the shell refuses to read a quota for (R1): no ring, no
            // fetch — one line saying where they live instead.
            if let refused = (quota as? LiveQuotaModel)?.refused, !refused.isEmpty {
                Text("在量里查看")
                    .font(.system(size: 10))
                    .foregroundStyle(ShellPalette.muted(dark))
                    .help("读取这些来源需要钥匙串或密钥，外壳不取：\(refused.sorted().joined(separator: "、"))")
                    .accessibilityLabel("在量里查看：\(refused.sorted().joined(separator: "、"))")
            }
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
        .coordinateSpace(name: "rail")
    }
}

/// One invisible slot per ring, reporting the hovered ring's frame so the
/// hover line can follow it (R5). Slots stack top to bottom at
/// `QuotaRingMetrics.slot` each — the same measure `RingButton` frames itself
/// with — so index × slot is the hovered ring's place in the rail.
private struct HoverAnchorReader: View {
    let state: ShellRingState
    let ids: [String]

    var body: some View {
        GeometryReader { geometry in
            Color.clear.preference(key: HoveredRingAnchor.self, value: anchor(in: geometry))
        }
    }

    private func anchor(in geometry: GeometryProxy) -> CGRect? {
        guard let id = state.hover, let index = ids.firstIndex(of: id) else { return nil }
        let slot = QuotaRingMetrics.slot(numbers: state.numbers, vertical: true)
        let frame = geometry.frame(in: .named("rail"))
        let originY = frame.minY + slot * CGFloat(index)
        return CGRect(x: frame.minX, y: originY, width: frame.width, height: slot)
    }
}
