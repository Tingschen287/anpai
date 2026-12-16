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
        let refused = ProjectStore(client: FixtureReader(failure: .remote("socket_owner_mismatch")))
        await refused.refresh()
        #expect(refused.errorCode == "socket_owner_mismatch")
        let linked = ProjectStore(client: FixtureReader(failure: .remote("socket_symlink")))
        await linked.refresh()
        #expect(linked.errorCode == "socket_symlink")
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
        // An old staff route restores as a conversation with the node still cleared.
        let reloaded = ShellPreferences(defaults: defaults)
        #expect(reloaded.route.section == .conversation)
        #expect(reloaded.route.nodeID == nil)
    }

    /// R3: a refresh whose catalogue row has no short name must not wipe a
    /// name already shown. A later row that does bring a name replaces it.
    @Test func refreshKeepsAShortNameTheNextCatalogueOmits() async {
        let named = NodeSummary(id: "n079_gui_shell", shortName: "SwiftUI 外壳", status: "running", attempt: 3, actor: "grok")
        var first = ProjectSnapshot.fixture
        first.nodes = [named]
        var second = ProjectSnapshot.fixture
        second.nodes = [NodeSummary(id: "n079_gui_shell", status: "accepted", attempt: 3, actor: "grok")]
        let reader = FixtureReader(snapshot: first)
        let store = ProjectStore(client: reader)
        await store.refresh()
        await store.selectNode(id: "n079_gui_shell")
        #expect(store.selectedNode?.shortName == "SwiftUI 外壳")

        reader.snapshot = second
        await store.refresh()
        #expect(store.snapshot?.nodes.first?.displayName == "SwiftUI 外壳 n079_gui_shell")
        #expect(store.snapshot?.nodes.first?.status == "accepted")
        #expect(store.selectedNode?.displayName == "SwiftUI 外壳 n079_gui_shell")

        var third = ProjectSnapshot.fixture
        third.nodes = [NodeSummary(id: "n079_gui_shell", shortName: "外壳", status: "accepted", attempt: 3, actor: "grok")]
        reader.snapshot = third
        await store.refresh()
        #expect(store.selectedNode?.shortName == "外壳")
    }

    /// R3: restart on a catalogue row with no name still picks up the name
    /// `read-node` returns, and does not prefer the nameless summary.
    @Test func restorePrefersTheNameReadNodeReturns() async {
        var bare = ProjectSnapshot.fixture
        bare.nodes = [NodeSummary(id: "n080_projectctl_home", status: "ready", attempt: 1, actor: "glm-n080-a1")]
        let reader = FixtureReader(snapshot: bare, nodesByID: [
            "n080_projectctl_home": NodeSummary(id: "n080_projectctl_home", shortName: "控制器搬家", status: "ready", attempt: 1, actor: "glm-n080-a1"),
        ])
        let store = ProjectStore(client: reader)
        await store.refresh()
        await store.restoreSelection(ShellRoute(section: .conversation, nodeID: "n080_projectctl_home"))
        #expect(store.selectedNode?.displayName == "控制器搬家 n080_projectctl_home")
        #expect(store.selectedNode?.status == "ready")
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
