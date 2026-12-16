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

    @Test func initialRouteMigratesLegacyStaffAndNeverReadsPendingState() throws {
        let (defaults, suite) = defaults()
        defer { defaults.removePersistentDomain(forName: suite) }
        defaults.set(9, forKey: "pendingDecisions")
        let saved = ShellRoute(section: .staff, leadID: "fixture-lead", workerID: "old-worker", nodeID: "old-node")
        defaults.set(try JSONEncoder().encode(saved), forKey: "route")
        let preferences = ShellPreferences(defaults: defaults)
        let state = ShellState(preferences: preferences)
        let migrated = ShellRoute(section: .conversation, leadID: "fixture-lead")
        #expect(state.route == migrated)
        let persisted = try #require(defaults.data(forKey: "route"))
        #expect(try JSONDecoder().decode(ShellRoute.self, from: persisted) == migrated)
        #expect(defaults.integer(forKey: "pendingDecisions") == 9)
    }

    @Test func followSystemPersistsAndLeavesTheSystemSchemeInControl() {
        let (defaults, suite) = defaults()
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        preferences.appearance = .system
        #expect(preferences.appearance.colorScheme == nil)
        #expect(ShellPreferences(defaults: defaults).appearance == .system)
        #expect(AppearancePreference.light.colorScheme == .light)
        #expect(AppearancePreference.dark.colorScheme == .dark)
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

extension PreferencesTests {
    @Test func chatTemporaryPagesKeepTheRouteAndProjectChoiceIndependent() throws {
        let (defaults, suite) = defaults()
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        preferences.contextVisible = true
        let state = ShellState(preferences: preferences)
        state.select(leadID: "person")
        state.select(nodeID: "chat-node")
        let saved = state.route
        let memory = GraphProjectMemory.defaults(defaults)
        memory.save("alpha")
        #expect(!ChatLayout.showsProject(width: 2000, preference: preferences.contextVisible, events: true))
        state.showsWork = true
        state.showsSettings = true
        state.showsSettings = false
        state.showsWork = false
        #expect(ChatLayout.showsProject(width: 1100, preference: preferences.contextVisible, events: false))
        #expect(state.route == saved && memory.load() == "alpha")
        memory.save("beta")
        let next = ShellPreferences(defaults: defaults)
        #expect(next.route == saved && next.contextVisible == true)
        #expect(GraphProjectMemory.defaults(defaults).load() == "beta")
    }
}
