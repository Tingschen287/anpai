import LiangUI
import SwiftUI

/// Each ring button's frame in the rail's coordinate space. The hover line
/// reads this instead of guessing from an index.
struct RingFramesKey: PreferenceKey {
    static let defaultValue: [String: Anchor<CGRect>] = [:]
    static func reduce(value: inout [String: Anchor<CGRect>], nextValue: () -> [String: Anchor<CGRect>]) {
        value.merge(nextValue(), uniquingKeysWith: { $1 })
    }
}

/// Top of a hover line whose center sits on `midY`, kept inside the window.
enum HoverPlacement {
    static func top(midY: CGFloat, tipHeight: CGFloat, windowHeight: CGFloat, margin: CGFloat = 8) -> CGFloat {
        let height = max(tipHeight, 1)
        let raw = midY - height / 2
        let floor = max(margin, windowHeight - height - margin)
        return min(max(raw, margin), floor)
    }
}

/// The rings, each reporting the frame of its own button.
struct MeasuredQuotaRings: View {
    let model: any QuotaDataSource
    let state: any QuotaRingState
    let actions: any QuotaRingActions

    var body: some View {
        VStack(spacing: 0) {
            ForEach(model.shownPersonal) { row in
                MeasuredRingButton(row: row, plan: model.plan(for: row.id), state: state, actions: actions)
            }
            if model.showsCompany {
                MeasuredCompanyButton(model: model, state: state, actions: actions)
            }
        }
    }
}

private struct MeasuredRingButton: View {
    let row: QuotaRow
    let plan: QuotaPlan?
    let state: any QuotaRingState
    let actions: any QuotaRingActions

    var body: some View {
        let vertical = state.vertical
        let slot = QuotaRingMetrics.slot(numbers: state.numbers, vertical: vertical)
        let left = plan != nil ? plan?.quota?.percentRemaining : row.tightest?.percentRemaining
        let stale = plan?.isStale ?? row.isStale
        let staleHelp = plan.flatMap { QuotaText.staleHelp(staleness: $0.staleness, capturedAt: $0.capturedAt) }
            ?? QuotaText.staleHelp(of: row)
        Button {
            actions.toggle(row.id)
        } label: {
            HStack(spacing: 8) {
                QuotaRing(id: row.id, left: left, available: row.available, size: 32, stale: stale)
                if state.numbers {
                    Text(left.map { "\(Int($0.rounded()))%" } ?? QuotaText.value(of: row))
                        .font(.system(size: 14, weight: .semibold)).monospacedDigit()
                        .foregroundStyle(left.map { Theme.tone(left: $0) } ?? QuotaText.valueColor(of: row))
                        .lineLimit(1)
                        .frame(maxWidth: .infinity, alignment: .trailing)
                        .opacity(stale ? 0.6 : 1)
                }
            }
            .padding(.horizontal, state.numbers ? 8 : 0)
            .frame(width: vertical ? nil : slot, height: vertical ? slot : nil)
            .frame(maxWidth: vertical ? .infinity : nil, maxHeight: vertical ? nil : .infinity)
            .background(RoundedRectangle(cornerRadius: 14)
                .fill(state.open == row.id || state.hover == row.id ? Theme.hover : .clear))
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { actions.hover(row.id, $0) }
        .help(staleHelp ?? "")
        .accessibilityLabel(plan.map { "\(Theme.source(row.id).name)，\($0.hover)" } ?? QuotaText.label(of: row))
        .accessibilityIdentifier("ring-\(row.id)")
        .anchorPreference(key: RingFramesKey.self, value: .bounds) { [row.id: $0] }
    }
}

private struct MeasuredCompanyButton: View {
    let model: any QuotaDataSource
    let state: any QuotaRingState
    let actions: any QuotaRingActions

    var body: some View {
        let vertical = state.vertical
        let slot = QuotaRingMetrics.slot(numbers: state.numbers, vertical: vertical)
        let left = model.companyTightest?.percentRemaining
        let stale = model.companyIsStale
        let staleHelp = QuotaText.staleHelp(staleness: model.companyStaleness, capturedAt: model.companyCapturedAt)
        Button {
            actions.toggle("company")
        } label: {
            HStack(spacing: 8) {
                QuotaRing(id: "company", left: left, available: true, size: 32, stale: stale)
                if state.numbers {
                    Text(left.map { "\(Int($0.rounded()))%" } ?? "公司")
                        .font(.system(size: 14, weight: .semibold)).monospacedDigit()
                        .foregroundStyle(left.map { Theme.tone(left: $0) } ?? Theme.muted)
                        .frame(maxWidth: .infinity, alignment: .trailing)
                        .opacity(stale ? 0.6 : 1)
                }
            }
            .padding(.horizontal, state.numbers ? 8 : 0)
            .frame(width: vertical ? nil : slot, height: vertical ? slot : nil)
            .frame(maxWidth: vertical ? .infinity : nil, maxHeight: vertical ? nil : .infinity)
            .background(RoundedRectangle(cornerRadius: 14)
                .fill(state.open == "company" || state.hover == "company" ? Theme.hover : .clear))
            .overlay(alignment: vertical ? .top : .leading) {
                Rectangle().fill(Theme.border)
                    .frame(width: vertical ? 24 : 1, height: vertical ? 1 : 24)
            }
            .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .onHover { actions.hover("company", $0) }
        .help(staleHelp ?? "")
        .accessibilityLabel(left.map { "公司 Coding Plan，剩余 \(Int($0.rounded()))%" } ?? "公司 Coding Plan")
        .accessibilityIdentifier("ring-company")
        .anchorPreference(key: RingFramesKey.self, value: .bounds) { ["company": $0] }
    }
}
