import Testing
@testable import AnpaiShell

private struct FixtureReader: ProjectReading {
    var failure: ReadServiceError?

    func readProject() async throws -> ProjectSnapshot {
        if let failure { throw failure }
        return .fixture
    }

    func readNode(id: String) async throws -> NodeSummary {
        if let failure { throw failure }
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
        store.restoreSelection(ShellRoute(section: .conversation, nodeID: "n079_gui_shell"))
        #expect(store.selectedNode?.id == "n079_gui_shell")
        #expect(store.selectedNode?.actor == "kimi-n079-a1")
    }

    @Test func restartWithoutSavedObjectShowsNothing() async {
        let store = ProjectStore(client: FixtureReader())
        await store.refresh()
        store.restoreSelection(ShellRoute(section: .conversation))
        #expect(store.selectedNode == nil)
    }

    @Test func restartOnADeletedNodeShowsNothingWithoutAnError() async {
        let store = ProjectStore(client: FixtureReader())
        await store.refresh()
        store.restoreSelection(ShellRoute(section: .conversation, nodeID: "n000_gone"))
        #expect(store.selectedNode == nil)
        #expect(store.errorCode == nil)
    }
}
