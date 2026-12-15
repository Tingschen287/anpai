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

/// Positions follow the visible sources, but detail actions always carry the source ID.
struct RailQuota: Equatable {
    let id: String
    let number: Int
    let left: Double?
    let stale: Bool

    init(id: String, number: Int, left: Double?, available: Bool, stale: Bool) {
        self.id = id
        self.number = number
        self.left = available && left.map { (0...100).contains($0) } == true ? left : nil
        self.stale = stale
    }

    var value: String {
        if stale { return "已过期" }
        return left.map { "\(Int($0.rounded()))%" } ?? "—"
    }

    @MainActor func open(_ actions: any QuotaRingActions) { actions.toggle(id) }
}

struct RailRings: View {
    let model: any QuotaDataSource
    let state: any QuotaRingState
    let actions: any QuotaRingActions

    var body: some View {
        let personal = model.shownPersonal
        VStack(spacing: Space.xxs) {
            ForEach(Array(personal.enumerated()), id: \.element.id) { index, row in
                let plan = model.plan(for: row.id)
                let left = plan != nil ? plan?.quota?.percentRemaining : row.tightest?.percentRemaining
                let quota = RailQuota(id: row.id, number: index + 1, left: left, available: row.available,
                                      stale: plan?.isStale ?? row.isStale)
                RailRingButton(quota: quota, tooltip: QuotaText.hoverText(row: row, plan: plan),
                               label: LiangUI.Theme.source(row.id).name, state: state, actions: actions)
            }
            if model.showsCompany {
                RailRule()
                let quota = RailQuota(id: "company", number: personal.count + 1,
                                      left: model.companyTightest?.percentRemaining, available: true, stale: model.companyIsStale)
                RailRingButton(quota: quota, tooltip: QuotaText.companyHoverText(model),
                               label: "公司额度", state: state, actions: actions)
            }
        }
    }
}

private struct RailRingButton: View {
    let quota: RailQuota
    let tooltip: String
    let label: String
    let state: any QuotaRingState
    let actions: any QuotaRingActions
    @Environment(\.colorScheme) private var scheme
    private var id: String { quota.id }
    private var left: Double? { quota.stale ? nil : quota.left }
    private var value: String { quota.value }
    private var valueColor: Color {
        quota.stale ? ChatTone.warning.text(dark: scheme == .dark) : ChatPalette.ink(.secondary, dark: scheme == .dark)
    }

    private var ring: some View {
        ZStack {
            Circle().strokeBorder(ChatPalette.edge(scheme == .dark), lineWidth: Metrics.ringStroke)
            if let left, left > 0 {
                Path { path in
                    let center = Metrics.ring / 2
                    path.addArc(center: CGPoint(x: center, y: center), radius: center - Metrics.ringStroke / 2,
                                startAngle: .degrees(-90), endAngle: .degrees(left * 3.6 - 90), clockwise: false)
                }
                .stroke(LiangUI.Theme.tone(left: left), style: StrokeStyle(lineWidth: Metrics.ringStroke, lineCap: .round))
            }
            Text(String(quota.number)).font(.system(size: 11, weight: .semibold)).monospacedDigit()
                .foregroundStyle(valueColor)
        }
        .frame(width: Metrics.ring, height: Metrics.ring)
        .overlay(alignment: .topTrailing) {
            if quota.stale {
                Image(systemName: "clock").font(.system(size: 9)).foregroundStyle(valueColor)
                    .background(ChatPalette.sidebar(scheme == .dark), in: Circle())
                    .offset(x: 3, y: -2)
            }
        }
    }

    /// Whether the numbers are in the tree. Follows `state.numbers` through a change of its own, so
    /// widening lets the rail spring first and the numbers fade in after it arrives, and narrowing
    /// fades them out before the rail shrinks (C2). Each ring button keeps its own.
    @State private var displayNumbers = false

    var body: some View {
        // With reduced motion the layout follows the flag at once; the numbers only fade (C2).
        let layoutNumbers = Motion.reduced ? state.numbers : displayNumbers
        return Button {
            quota.open(actions)
        } label: {
            HStack(spacing: Space.xxs) {
                ring
                if displayNumbers {
                    Spacer(minLength: 0)
                    if let left {
                        Text(value)
                            .font(.system(size: 12, weight: .semibold)).monospacedDigit()
                            .foregroundStyle(valueColor)
                            .lineLimit(1).minimumScaleFactor(0.75)
                            .contentTransition(Motion.content(.number(left)))
                            .animation(Motion.animation(.standard), value: left)
                            .transition(Motion.fade)
                    } else {
                        Text(value)
                            .font(.system(size: 12, weight: .semibold)).monospacedDigit()
                            .foregroundStyle(valueColor)
                            .lineLimit(1).minimumScaleFactor(0.75)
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
        .help(quota.stale ? "\(label) · 已过期" : tooltip)
        .accessibilityLabel("\(quota.number)，\(label)，\(value == "—" ? "暂无数据" : value)")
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
