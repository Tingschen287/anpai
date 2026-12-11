import LiangUI
import SwiftUI

/// Each ring button's frame in the shell's coordinate space. The open card is
/// placed beside the ring that opened it.
struct RingFramesKey: PreferenceKey {
    static let defaultValue: [String: Anchor<CGRect>] = [:]
    static func reduce(value: inout [String: Anchor<CGRect>], nextValue: () -> [String: Anchor<CGRect>]) {
        value.merge(nextValue(), uniquingKeysWith: { $1 })
    }
}

/// Where a box beside a rail control goes: centered on the control, kept inside the window.
enum PopoverPlacement {
    static func top(midY: CGFloat, height: CGFloat, windowHeight: CGFloat, margin: CGFloat = Space.xs) -> CGFloat {
        let height = max(height, 1)
        let raw = midY - height / 2
        let floor = max(margin, windowHeight - height - margin)
        return min(max(raw, margin), floor)
    }
}

/// The quota rings as rail controls: Liang's `QuotaRing` in the rail's 32-point
/// square, 4 points apart like the icons, the company ring under a rule.
/// Hovering shows the system tooltip — one line of quota — and draws nothing
/// over the list; pressing opens the card.
struct RailRings: View {
    let model: any QuotaDataSource
    let state: any QuotaRingState
    let actions: any QuotaRingActions

    var body: some View {
        VStack(spacing: Space.xxs) {
            ForEach(model.shownPersonal) { row in
                let plan = model.plan(for: row.id)
                let left = plan != nil ? plan?.quota?.percentRemaining : row.tightest?.percentRemaining
                RailRingButton(id: row.id, left: left, available: row.available, stale: plan?.isStale ?? row.isStale,
                               value: left.map { "\(Int($0.rounded()))%" } ?? QuotaText.value(of: row),
                               valueColor: left.map { LiangUI.Theme.tone(left: $0) } ?? QuotaText.valueColor(of: row),
                               tooltip: QuotaText.hoverText(row: row, plan: plan),
                               label: plan.map { "\(LiangUI.Theme.source(row.id).name)，\($0.hover)" } ?? QuotaText.label(of: row),
                               state: state, actions: actions)
            }
            if model.showsCompany {
                RailRule()
                let left = model.companyTightest?.percentRemaining
                RailRingButton(id: "company", left: left, available: true, stale: model.companyIsStale,
                               value: left.map { "\(Int($0.rounded()))%" } ?? "公司",
                               valueColor: left.map { LiangUI.Theme.tone(left: $0) } ?? LiangUI.Theme.muted,
                               tooltip: QuotaText.companyHoverText(model),
                               label: left.map { "公司 Coding Plan，剩余 \(Int($0.rounded()))%" } ?? "公司 Coding Plan",
                               state: state, actions: actions)
            }
        }
    }
}

private struct RailRingButton: View {
    let id: String
    let left: Double?
    let available: Bool
    let stale: Bool
    let value: String
    let valueColor: Color
    let tooltip: String
    let label: String
    let state: any QuotaRingState
    let actions: any QuotaRingActions
    /// Whether the numbers are in the tree. Follows `state.numbers` through a change of its own, so
    /// widening lets the rail spring first and the numbers fade in after it arrives, and narrowing
    /// fades them out before the rail shrinks (C2). Each ring button keeps its own.
    @State private var displayNumbers = false

    var body: some View {
        // With reduced motion the layout follows the flag at once; the numbers only fade (C2).
        let layoutNumbers = Motion.reduced ? state.numbers : displayNumbers
        return Button {
            actions.toggle(id)
        } label: {
            HStack(spacing: Space.xxs) {
                QuotaRing(id: id, left: left, available: available, size: Metrics.ring, stale: stale,
                          lineWidth: Metrics.ringStroke)
                if displayNumbers {
                    Spacer(minLength: 0)
                    if let left {
                        Text(value)
                            .font(.system(size: 12, weight: .semibold)).monospacedDigit()
                            .foregroundStyle(valueColor)
                            .lineLimit(1).minimumScaleFactor(0.75)
                            .opacity(stale ? 0.6 : 1)
                            .contentTransition(Motion.content(.number(left)))
                            .animation(Motion.animation(.standard), value: left)
                            .transition(Motion.fade)
                    } else {
                        Text(value)
                            .font(.system(size: 12, weight: .semibold)).monospacedDigit()
                            .foregroundStyle(valueColor)
                            .lineLimit(1).minimumScaleFactor(0.75)
                            .opacity(stale ? 0.6 : 1)
                            .contentTransition(Motion.content(.text))
                            .animation(Motion.animation(.standard), value: left)
                            .transition(Motion.fade)
                    }
                }
            }
            .padding(.horizontal, layoutNumbers ? Space.xxs : 0)
            .frame(width: layoutNumbers ? nil : Metrics.control, height: Metrics.control)
            .frame(maxWidth: layoutNumbers ? .infinity : nil)
        }
        .buttonStyle(RailButtonStyle(selected: state.open == id, hovered: state.hover == id))
        .onAppear { if displayNumbers != state.numbers { displayNumbers = state.numbers } }
        .onChange(of: state.numbers) { _, numbers in
            if numbers {
                withAnimation(Motion.animation(.micro, after: .structure)) { displayNumbers = true }
            } else {
                withAnimation(Motion.animation(.micro)) { displayNumbers = false }
            }
        }
        .onHover { actions.hover(id, $0) }
        .help(tooltip)
        .accessibilityLabel(label)
        .accessibilityIdentifier("ring-\(id)")
        .anchorPreference(key: RingFramesKey.self, value: .bounds) { [id: $0] }
    }
}

/// The rule between the rail's groups: 8 points of air, a hairline, 8 more.
struct RailRule: View {
    var body: some View {
        Hairline(length: Metrics.separator)
            .padding(.vertical, Space.xs - Space.xxs)
    }
}
