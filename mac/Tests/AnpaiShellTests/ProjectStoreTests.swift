import Foundation
import Testing
@testable import AnpaiShell

private final class FixtureReader: ProjectReading, @unchecked Sendable {
    var failure: ReadServiceError?
    var snapshot: ProjectSnapshot = .fixture
    var nodesByID: [String: NodeSummary] = [:]
    /// Ids the ledger never knew: reading them answers node_not_found.
    var notFound: Set<String> = []

    init(failure: ReadServiceError? = nil, snapshot: ProjectSnapshot = .fixture,
         nodesByID: [String: NodeSummary] = [:], notFound: Set<String> = []) {
        self.failure = failure
        self.snapshot = snapshot
        self.nodesByID = nodesByID
        self.notFound = notFound
    }

    func readProject() async throws -> ProjectSnapshot {
        if let failure { throw failure }
        return snapshot
    }

    func readNode(id: String) async throws -> NodeSummary {
        if notFound.contains(id) { throw ReadServiceError.remote("node_not_found") }
        if let failure { throw failure }
        if let node = nodesByID[id] { return node }
        return NodeSummary(id: id, status: "running", attempt: 3, actor: "fixture-reader")
    }
}

@MainActor
struct ProjectStoreTests {
    @Test func projectAndNodesComeFromReader() async {
        let store = ProjectStore(client: FixtureReader())
        await store.refresh()
        #expect(store.snapshot == .fixture)
        #expect(store.errorCode == nil)
        await store.selectNode(id: "n079_gui_shell")
        #expect(store.selectedNode?.attempt == 3)
        #expect(store.selectedNode?.actor == "fixture-reader")
    }

    @Test func unavailableServiceIsExplicitAndDoesNotInventData() async {
        let store = ProjectStore(client: FixtureReader(failure: .unavailable))
        await store.refresh()
        #expect(store.snapshot == nil)
        #expect(store.errorCode == "service_unavailable")
    }

    @Test func remoteErrorCodeSurvivesWithoutRawResponseText() async {
        let store = ProjectStore(client: FixtureReader(failure: .remote("graph_unreadable")))
        await store.refresh()
        #expect(store.errorCode == "graph_unreadable")
    }

    @Test func restartRestoresTheSavedObjectFromTheReadService() async {
        let store = ProjectStore(client: FixtureReader())
        await store.refresh()
        await store.restoreSelection(ShellRoute(section: .conversation, nodeID: "n079_gui_shell"))
        #expect(store.selectedNode?.id == "n079_gui_shell")
        #expect(store.selectedNode?.actor == "kimi-n079-a1")
    }

    @Test func restartWithoutSavedObjectShowsNothing() async {
        let store = ProjectStore(client: FixtureReader())
        await store.refresh()
        await store.restoreSelection(ShellRoute(section: .conversation))
        #expect(store.selectedNode == nil)
    }

    @Test func restartOnADeletedNodeShowsNothingWithoutAnError() async {
        // The reader answers node_not_found for an id the ledger never knew.
        let reader = FixtureReader(notFound: ["n000_gone"])
        let store = ProjectStore(client: reader)
        await store.refresh()
        await store.restoreSelection(ShellRoute(section: .conversation, nodeID: "n000_gone"))
        #expect(store.selectedNode == nil)
        #expect(store.errorCode == nil)
    }

    // R2 — a node the project snapshot no longer lists is still restored by
    // asking for its saved id alone.
    @Test func restartRestoresAQuietNodeByItsSavedIDAlone() async {
        let reader = FixtureReader(nodesByID: [
            "n064_personal_area": NodeSummary(id: "n064_personal_area", status: "accepted", attempt: 2, actor: "opus-n064-a2"),
        ])
        let store = ProjectStore(client: reader)
        await store.refresh()
        // n064 is not in the fixture snapshot: no event put it there.
        #expect(store.snapshot?.nodes.first { $0.id == "n064_personal_area" } == nil)
        await store.restoreSelection(ShellRoute(section: .conversation, nodeID: "n064_personal_area"))
        #expect(store.selectedNode?.id == "n064_personal_area")
        #expect(store.selectedNode?.attempt == 2)
        #expect(store.selectedNode?.actor == "opus-n064-a2")
    }

    // R4 — switching to the staff entry clears the selected object, so the
    // staff page never keeps showing a node detail, and the saved route no
    // longer points at it after a restart.
    @Test func switchingEntryClearsSelectionAndRouteTogether() async {
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = ProjectStore(client: FixtureReader())
        let state = ShellState(preferences: ShellPreferences(defaults: defaults)) { store.selectedNode = nil }
        await store.selectNode(id: "n079_gui_shell")
        state.select(nodeID: "n079_gui_shell")
        #expect(store.selectedNode != nil)

        state.select(section: .staff)
        #expect(store.selectedNode == nil)
        #expect(state.route.section == .staff)
        #expect(state.route.nodeID == nil)
        // What a restart would read back: the staff section, no node.
        let reloaded = ShellPreferences(defaults: defaults)
        #expect(reloaded.route.section == .staff)
        #expect(reloaded.route.nodeID == nil)
    }

    // R4 — the same holds when a lead is picked from the list column.
    @Test func pickingALeadClearsTheNodeSelection() async {
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let store = ProjectStore(client: FixtureReader())
        let state = ShellState(preferences: ShellPreferences(defaults: defaults)) { store.selectedNode = nil }
        await store.selectNode(id: "n079_gui_shell")
        state.select(nodeID: "n079_gui_shell")

        state.select(leadID: "main")
        #expect(store.selectedNode == nil)
        #expect(state.route.nodeID == nil)
        #expect(state.route.section == .conversation)
    }
}
