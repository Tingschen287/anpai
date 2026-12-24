import Foundation
import LiangUI
import Observation

@MainActor
@Observable
public final class ShellRingState: QuotaRingState {
    public var hover: String?
    public var open: String?
    public var numbers: Bool
    public let vertical = true

    public init(numbers: Bool = false) { self.numbers = numbers }
}

@MainActor
public final class ShellRingActions: QuotaRingActions {
    private let state: ShellRingState
    private let preferences: ShellPreferences
    private let showBoard: () -> Void

    public init(state: ShellRingState, preferences: ShellPreferences, showBoard: @escaping () -> Void) {
        self.state = state
        self.preferences = preferences
        self.showBoard = showBoard
    }

    public func hover(_ id: String, _ inside: Bool) {
        if inside { state.hover = id } else if state.hover == id { state.hover = nil }
    }

    public func toggle(_ id: String) {
        state.open = state.open == id ? nil : id
    }

    public func close() { state.open = nil }

    public func showFull() {
        state.open = nil
        showBoard()
    }

    public func toggleNumbers() {
        state.numbers.toggle()
        preferences.quotaNumbers = state.numbers
    }
}

/// The source a sidebar ring actually draws, and whether that source's figures are stale.
struct ShellRingSelection: Equatable {
    let left: Double?
    let available: Bool
    let stale: Bool
}

extension QuotaDataSource {
    func shellRingSelection(_ id: String) -> ShellRingSelection {
        if id == "company" {
            let left = companyTightest?.percentRemaining
            return ShellRingSelection(left: left, available: true, stale: companyIsStale)
        }
        let row = rows.first(where: { $0.id == id }) ?? shownPersonal.first(where: { $0.id == id })

        if let pick = channelRingPick(for: id) {
            let primary = channelPrimary(for: id)
            let source = primary != "auto" ? primary : (pick.pickedSource ?? "")
            if source.hasPrefix("official:") || source.isEmpty {
                // Upstream ChannelPresentation marks official candidates not stale; the row owns freshness.
                let stale = row?.isStale ?? false
                return ShellRingSelection(left: pick.left, available: row?.available == true || pick.left != nil, stale: stale)
            }
            if let colon = source.lastIndex(of: ":"),
               let channel = channelReadings(for: id).first(where: { $0.id == String(source[..<colon]) }) {
                let stale = channel.stale || pick.stale
                return ShellRingSelection(left: pick.left,
                                          available: row?.available == true || pick.left != nil || channel.enabled,
                                          stale: stale)
            }
            let stale = pick.stale || (row?.isStale ?? false)
            return ShellRingSelection(left: pick.left, available: row?.available == true || pick.left != nil, stale: stale)
        }

        guard let row else { return ShellRingSelection(left: nil, available: false, stale: false) }
        let plan = plan(for: id)
        if QuotaText.ringUsesPlan(row: row, plan: plan), let quota = plan?.quota {
            return ShellRingSelection(left: quota.percentRemaining, available: true, stale: plan?.isStale ?? false)
        }
        if let tightest = row.tightest {
            return ShellRingSelection(left: tightest.percentRemaining, available: true, stale: row.isStale)
        }
        if let plan {
            return ShellRingSelection(left: plan.quota?.percentRemaining, available: true, stale: plan.isStale || row.isStale)
        }
        return ShellRingSelection(left: nil, available: row.available, stale: row.isStale)
    }

    func shellRingIsStale(_ id: String) -> Bool {
        shellRingSelection(id).stale
    }
}
