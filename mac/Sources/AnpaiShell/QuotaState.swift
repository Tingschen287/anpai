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

extension QuotaDataSource {
    func shellRingIsStale(_ id: String) -> Bool {
        if id == "company" { return companyIsStale }
        guard let row = rows.first(where: { $0.id == id }) ?? shownPersonal.first(where: { $0.id == id }) else {
            return plan(for: id)?.isStale ?? false
        }
        let plan = plan(for: id)
        if row.tightest == nil, let plan { return plan.isStale || row.isStale }
        return row.isStale || (QuotaText.ringUsesPlan(row: row, plan: plan) && plan?.isStale == true)
    }
}
