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
}
