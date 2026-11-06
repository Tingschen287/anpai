import Foundation
import Testing
@testable import AnpaiShell

@MainActor
struct QuotaStateTests {
    @Test func hoverCardBoardAndNumbersFollowLiangContract() {
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        let state = ShellRingState()
        var board = false
        let actions = ShellRingActions(state: state, preferences: preferences) { board = true }

        actions.hover("claude", true)
        #expect(state.hover == "claude")
        actions.toggle("claude")
        #expect(state.open == "claude")
        actions.showFull()
        #expect(board)
        #expect(state.open == nil)
        actions.toggleNumbers()
        #expect(state.numbers)
        #expect(preferences.quotaNumbers)
        actions.hover("claude", false)
        #expect(state.hover == nil)
    }
}
