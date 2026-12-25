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

    var currentLeft: Double? { stale ? nil : left }
    var progress: CGFloat { (currentLeft ?? 0) / 100 }

    var value: String {
        if stale { return "已过期" }
        return left.map { "\(Int($0.rounded()))%" } ?? "—"
    }

    var label: String { LiangUI.Theme.source(id).name }

    var accessibilityLabel: String {
        let status = value == "—" ? "暂无数据" : value
        let source = id == "company" ? "公司额度" : label
        return "\(number)，\(source)，\(status)"
    }

    @MainActor func open(_ actions: any QuotaRingActions) { actions.toggle(id) }
}

struct RailRings: View {
    let model: any QuotaDataSource
    let state: any QuotaRingState
    let actions: any QuotaRingActions
    var ringConfig: QuotaRingPreferences? = nil

    static let visibleLimit = 5
    static let rowHeight = Metrics.ring + 20
    static let spacing = Space.xs
    static let compactWidth = Metrics.rail - Space.xs

    static func height(rows: Int) -> CGFloat {
        CGFloat(rows) * rowHeight + CGFloat(max(0, rows - 1)) * spacing
    }

    static func logoID(for sourceID: String) -> String {
        switch sourceID {
        case "minimax-code": "minimax"
        default: sourceID
        }
    }

    static func logoSize(for sourceID: String) -> CGFloat {
        let resolved = logoID(for: sourceID)
        if resolved == "company" || resolved == "jwipc" {
            return Metrics.ring * 0.36
        }
        return Metrics.ring * 0.52
    }

    private var visiblePersonal: [QuotaRow] {
        guard let ringConfig else { return model.shownPersonal }
        return ringConfig.orderedPersonal(model.shownPersonal)
    }

    private var showsCompany: Bool {
        guard model.showsCompany else { return false }
        guard let ringConfig else { return true }
        return !ringConfig.isHidden(QuotaRingPreferences.companyID)
    }

    var body: some View {
        let personal = visiblePersonal
        let showsCompany = showsCompany
        let visiblePersonal = Self.visibleLimit - (showsCompany ? 1 : 0)
        let visibleIDs = personal.map(\.id) + (showsCompany ? [QuotaRingPreferences.companyID] : [])
        VStack(spacing: Self.spacing) {
            if personal.count > visiblePersonal {
                ScrollViewReader { proxy in
                    ScrollView {
                        rows(personal)
                            .background { OverlayScrollers(hideVertical: true, hideHorizontal: true).accessibilityHidden(true) }
                    }
                    .scrollIndicators(.never)
                    .frame(height: Self.height(rows: visiblePersonal))
                    .onChange(of: state.open, initial: true) { _, id in
                        guard let id, id != "company" else { return }
                        proxy.scrollTo(id)
                    }
                    .onScrollPhaseChange { _, phase in
                        if phase == .interacting, let open = state.open, open != "company" {
                            actions.close()
                        }
                    }
                }
            } else {
                rows(personal)
            }

            if showsCompany {
                let quota = RailQuota(id: "company", number: personal.count + 1,
                                      left: model.companyTightest?.percentRemaining, available: true,
                                      stale: model.companyIsStale)
                RailRingButton(quota: quota, tooltip: QuotaText.companyHoverText(model),
                               state: state, actions: actions)
            }
        }
        .onChange(of: visibleIDs) { _, ids in
            if let open = state.open, !ids.contains(open) {
                actions.close()
            }
        }
    }

    private func rows(_ personal: [QuotaRow]) -> some View {
        VStack(spacing: Self.spacing) {
            ForEach(Array(personal.enumerated()), id: \.element.id) { index, row in
                let selection = model.shellRingSelection(row.id)
                let quota = RailQuota(id: row.id, number: index + 1, left: selection.left,
                                      available: selection.available, stale: selection.stale)
                RailRingButton(quota: quota, tooltip: QuotaText.hoverText(row: row, plan: model.plan(for: row.id)),
                               state: state, actions: actions)
                    .id(row.id)
            }
        }
    }
}

private struct RailRingButton: View {
    let quota: RailQuota
    let tooltip: String
    let state: any QuotaRingState
    let actions: any QuotaRingActions
    @Environment(\.colorScheme) private var scheme

    /// The rail lays out as soon as the mode changes. Only the number fades in later.
    @State private var displayNumbers = false

    private var valueColor: Color {
        quota.stale ? ChatTone.warning.text(dark: scheme == .dark) : ChatPalette.ink(.secondary, dark: scheme == .dark)
    }

    private var ring: some View {
        ZStack {
            Circle().strokeBorder(ChatPalette.edge(scheme == .dark), lineWidth: Metrics.ringStroke)
                .opacity(quota.stale ? 0 : 1)
            Circle().strokeBorder(valueColor, style: StrokeStyle(lineWidth: Metrics.ringStroke, dash: [2, 2]))
                .opacity(quota.stale ? 1 : 0)
            Circle().trim(from: 0, to: quota.progress).rotation(.degrees(-90))
                .stroke(LiangUI.Theme.tone(left: quota.currentLeft ?? 0),
                        style: StrokeStyle(lineWidth: Metrics.ringStroke, lineCap: .round))
                .padding(Metrics.ringStroke / 2)
                .animation(Motion.animation(.standard), value: quota.progress)
                .opacity(quota.stale ? 0 : 1)
            SourceLogo(id: RailRings.logoID(for: quota.id), size: RailRings.logoSize(for: quota.id))
                .opacity(quota.stale ? 0.5 : 1)
        }
        .frame(width: Metrics.ring, height: Metrics.ring)
        .animation(Motion.animation(.micro), value: quota.stale)
    }

    @ViewBuilder private var number: some View {
        if let left = quota.currentLeft {
            Text(quota.value)
                .contentTransition(Motion.content(.number(left)))
                .animation(Motion.animation(.standard), value: left)
        } else {
            Text(quota.value)
                .contentTransition(Motion.content(.text))
        }
    }

    var body: some View {
        let layoutNumbers = Motion.reduced ? state.numbers : displayNumbers
        return Button {
            quota.open(actions)
        } label: {
            VStack(spacing: 2) {
                ring
                Text(quota.label)
                    .font(.system(size: 10))
                    .lineLimit(1).minimumScaleFactor(0.8)
                    .foregroundStyle(valueColor)
                    .animation(Motion.animation(.micro), value: quota.stale)
            }
            .frame(width: RailRings.compactWidth - 4, height: RailRings.rowHeight)
            .padding(.horizontal, 2)
            .frame(maxWidth: .infinity, alignment: state.numbers ? .leading : .center)
            .overlay(alignment: .trailing) {
                Group {
                    if layoutNumbers {
                        number
                            .font(.system(size: 12, weight: .semibold)).monospacedDigit()
                            .foregroundStyle(valueColor)
                            .lineLimit(1)
                            .padding(.trailing, Space.xxs)
                            .transition(Motion.fade)
                    }
                }
                .animation(Motion.animation(.micro), value: Motion.reduced && state.numbers)
            }
            .clipped()
        }
        .buttonStyle(RailButtonStyle(selected: state.open == quota.id, hovered: state.hover == quota.id))
        .onChange(of: state.numbers, initial: true) { old, numbers in
            if old == numbers {
                displayNumbers = numbers
            } else if numbers {
                withAnimation(Motion.animation(.micro, after: .structure)) { displayNumbers = true }
            } else {
                withAnimation(Motion.animation(.micro)) { displayNumbers = false }
            }
        }
        .onHover { actions.hover(quota.id, $0) }
        .help(quota.stale ? "\(quota.label) · 数据已过期" : tooltip)
        .accessibilityLabel(quota.accessibilityLabel)
        .accessibilityIdentifier("ring-\(quota.id)")
        .anchorPreference(key: RingFramesKey.self, value: .bounds) { [quota.id: $0] }
    }
}

/// The rule above settings: 8 points of air, a hairline, 8 more.
struct RailRule: View {
    var body: some View {
        Hairline(length: Metrics.separator)
            .padding(.vertical, Space.xs - Space.xxs)
    }
}
