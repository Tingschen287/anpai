import Foundation
import Testing
@testable import AnpaiShell

@MainActor
struct PreferencesTests {
    private func defaults() -> (UserDefaults, String) {
        let suite = "AnpaiTests.\(UUID().uuidString)"
        return (UserDefaults(suiteName: suite)!, suite)
    }

    @Test func inMemoryPreferencesDoNotCarryAcrossSessions() {
        let first = ShellPreferences(defaults: nil)
        first.quotaNumbers = true
        first.appearance = .dark
        #expect(first.quotaNumbers)
        let next = ShellPreferences(defaults: nil)
        #expect(!next.quotaNumbers)
        #expect(next.appearance == .light)
    }

    @Test func visualPreferencesAndLastObjectSurviveRestart() {
        let (defaults, suite) = defaults()
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        preferences.accent = .purple
        preferences.appearance = .dark
        preferences.logo = .dot
        preferences.contextVisible = true
        preferences.quotaNumbers = true
        preferences.remember(ShellRoute(section: .conversation, leadID: "main", workerID: "worker-7", nodeID: "n079_gui_shell"))

        let restored = ShellPreferences(defaults: defaults)
        #expect(restored.accent == .purple)
        #expect(restored.appearance == .dark)
        #expect(restored.logo == .dot)
        #expect(restored.contextVisible == true)
        #expect(restored.quotaNumbers)
        #expect(restored.route.workerID == "worker-7")
        #expect(restored.route.nodeID == "n079_gui_shell")
    }

    @Test func initialRouteUsesSavedObjectAndNeverPendingState() {
        let (defaults, suite) = defaults()
        defer { defaults.removePersistentDomain(forName: suite) }
        defaults.set(9, forKey: "pendingDecisions")
        let saved = ShellRoute(section: .staff, leadID: "main", nodeID: nil)
        defaults.set(try! JSONEncoder().encode(saved), forKey: "route")
        let preferences = ShellPreferences(defaults: defaults)
        let state = ShellState(preferences: preferences)
        #expect(state.route == saved)
        #expect(state.route.section == .staff)
    }

    @Test func themeChangeAppliesImmediately() {
        let (defaults, suite) = defaults()
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        #expect(preferences.accent == .neutral)
        preferences.accent = .orange
        #expect(preferences.accent == .orange)
        #expect(defaults.string(forKey: "accent") == "orange")
    }
}
