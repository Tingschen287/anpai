import Foundation
import Testing
@testable import AnpaiShell

/// A canned Graph service: plugin access, project directory, node directory,
/// evidence lists and evidence checks. Everything is synthetic and in memory.
private struct StubNode: Sendable {
    let id: String
    let short: String
    let status: String
    let attempt: Int?
    var row: [String: Any] {
        ["id": id, "short_name": short, "status": status, "latest_attempt": attempt.map { $0 as Any } ?? NSNull()]
    }
}

private actor GraphStub: APITransport {
    var revision = 1
    var enabled = true
    var grants = ["panels.update"]
    var projects = ["alpha"]
    var nodes: [String: [StubNode]] = [
        "alpha": [StubNode(id: "build", short: "Build", status: "rework", attempt: 2)],
        "beta": [StubNode(id: "lint", short: "Lint", status: "planned", attempt: nil)],
    ]
    var evidence: [[String: Any]] = [
        ["id": "e1", "path": "2.code/build.txt", "kind": "artifact", "type": "file", "submitted_sha256": GraphStub.hash],
    ]
    /// Error codes to answer, once each, for a path.
    private var failures: [String: [(Int, String)]] = [:]
    private(set) var reads: [String: Int] = [:]
    /// One read on this path waits, already answered with the data of the
    /// moment it arrived, until `release()`.
    private var held: String?
    private var holding = false
    private var heldWaiter: CheckedContinuation<Void, Never>?
    private var heldArrived: CheckedContinuation<Void, Never>?
    static let hash = String(repeating: "a", count: 64)

    func hold(_ path: String) { held = path }
    func waitHeld() async {
        if holding { return }
        await withCheckedContinuation { heldArrived = $0 }
    }
    func release() { heldWaiter?.resume(); heldWaiter = nil }

    /// Like the service, the panel is only listed while the plugin is on and granted.
    private var plugin: [String: Any] {
        let open = enabled && grants.contains("panels.update")
        return ["id": "graph", "name": "Graph", "version": "1", "manifest_hash": Self.hash,
                "enabled": enabled, "revision": revision, "activation": [], "events": [],
                "panels": open ? [["id": "directory", "title": "Projects", "slot": "right", "kind": "list"]] : [],
                "actions": [], "permissions": ["panels.update"], "grants": grants, "subscriptions": []]
    }

    func set(revision: Int? = nil, grants: [String]? = nil, projects: [String]? = nil) {
        if let revision { self.revision = revision }
        if let grants { self.grants = grants }
        if let projects { self.projects = projects }
    }
    func set(nodes value: [StubNode], for project: String) { nodes[project] = value }
    func set(evidence ids: [String]) {
        evidence = ids.map { ["id": $0, "path": "2.code/\($0).txt", "kind": "artifact", "type": "file",
                              "submitted_sha256": GraphStub.hash] }
    }
    func fail(_ path: String, status: Int, code: String) { failures[path, default: []].append((status, code)) }
    func readCount(_ path: String) -> Int { reads[path, default: 0] }

    private func page(_ items: [[String: Any]], project: String? = nil, node: String? = nil,
                      attempt: Int? = nil) -> [String: Any] {
        ["project": project ?? NSNull(), "node": node ?? NSNull(), "attempt": attempt ?? NSNull(),
         "version": "v1", "items": items, "next_cursor": NSNull()]
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        guard let url = request.url else { throw APIClientError.invalidResponse }
        let path = url.path
        let method = request.httpMethod ?? "GET"
        if method == "GET" { reads[path, default: 0] += 1 }
        var status = 200
        let body: [String: Any]
        let parts = path.split(separator: "/").map(String.init)
        if var queued = failures[path], !queued.isEmpty {
            let (code, name) = queued.removeFirst()
            failures[path] = queued
            status = code
            body = ["error": ["code": name, "message": "fixture"]]
        } else if path == "/v1/plugins/graph", method == "PATCH" {
            let sent = request.httpBody.flatMap { try? JSONSerialization.jsonObject(with: $0) } as? [String: Any] ?? [:]
            if let value = sent["enabled"] as? Bool { enabled = value }
            if let value = sent["grants"] as? [String] { grants = value }
            revision += 1
            body = plugin
        } else if path == "/v1/plugins/graph" {
            body = plugin
        } else if path == "/v1/plugins" {
            body = ["items": [plugin], "next_after": NSNull()]
        } else if path == "/v1/plugins/graph/projects" {
            body = page(projects.map { ["id": $0, "short_name": $0.capitalized] })
        } else if parts.count == 6, parts[5] == "nodes" {
            body = page((nodes[parts[4]] ?? []).map(\.row), project: parts[4])
        } else if parts.count == 10, parts[9] == "evidence", let attempt = Int(parts[8]) {
            body = page(evidence, project: parts[4], node: parts[6], attempt: attempt)
        } else if parts.count == 11, let attempt = Int(parts[8]),
                  let item = evidence.first(where: { $0["id"] as? String == parts[10] }) {
            body = item.merging(["project": parts[4], "node": parts[6], "attempt": attempt, "version": "v1",
                                 "current_sha256": item["submitted_sha256"] ?? "", "verified": true]) { $1 }
        } else {
            status = 404
            body = ["error": ["code": "NOT_FOUND", "message": "fixture"]]
        }
        let data = try JSONSerialization.data(withJSONObject: body)
        if held == path {
            held = nil; holding = true
            heldArrived?.resume(); heldArrived = nil
            await withCheckedContinuation { heldWaiter = $0 }
            holding = false
        }
        guard let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1",
                                             headerFields: ["Content-Type": "application/json"]) else {
            throw APIClientError.invalidResponse
        }
        return (data, response)
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}

/// Remembers one project in memory, as the shell's preferences would across launches.
@MainActor private final class MemoryBox {
    var value: String?
    var saved: [String] = []
    init(_ value: String?) { self.value = value }
    var memory: GraphProjectMemory {
        GraphProjectMemory(load: { self.value }, save: { self.value = $0; self.saved.append($0) })
    }
}

private func makeClient(_ stub: GraphStub) throws -> (APIClient, URL) {
    let directory = try TestScratch.directory(fallback: URL(fileURLWithPath: "/private/tmp", isDirectory: true))
        .appendingPathComponent("g-polish-\(UUID().uuidString.prefix(12))", isDirectory: true)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                            attributes: [.posixPermissions: 0o700])
    let token = directory.appendingPathComponent("token")
    try Data("synthetic-graph-token\n".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    return (try APIClient(baseURL: URL(string: "http://127.0.0.1:18762")!, tokenFile: token, transport: stub), directory)
}

@MainActor
private func makeStore(_ stub: GraphStub, memory: GraphProjectMemory? = nil) throws -> (GraphPanelStore, URL) {
    let (client, directory) = try makeClient(stub)
    let store = GraphPanelStore(client: client)
    store.projectMemory = memory
    return (store, directory)
}

/// Grants access and lets every load it started, chained ones included, finish.
@MainActor private func open(_ store: GraphPanelStore) async {
    await store.checkAccess()
    await store.waitForIdle()
}

@MainActor private func openEvidence(_ store: GraphPanelStore) async {
    store.selectProject("alpha"); await store.waitForIdle()
    store.selectNode("build"); await store.waitForIdle()
    store.selectEvidence("e1"); await store.waitForIdle()
}

@MainActor private func eventually(_ predicate: @MainActor () -> Bool) async -> Bool {
    for _ in 0..<300 {
        if predicate() { return true }
        try? await Task.sleep(for: .milliseconds(10))
    }
    return predicate()
}

@Suite(.serialized)
struct GraphPanelPolishTests {
    @MainActor @Test func revisionChangeKeepsWhatIsOpen() async throws {
        let stub = GraphStub()
        await stub.set(projects: ["alpha", "beta"])
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        await openEvidence(store)
        let detail = try #require(store.detail)
        let nodeReads = await stub.readCount("/v1/plugins/graph/projects/alpha/nodes")

        await stub.set(revision: 2)
        await open(store)
        #expect(store.projectID == "alpha" && store.nodeID == "build" && store.attempt == 2)
        #expect(store.evidenceID == "e1" && store.detail == detail && store.error == nil)
        #expect(await stub.readCount("/v1/plugins/graph/projects/alpha/nodes") > nodeReads)
    }

    @MainActor @Test func revisionChangeClosesOnlyTheVanishedLayer() async throws {
        let stub = GraphStub()
        await stub.set(projects: ["alpha", "beta"])
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        await openEvidence(store)

        await stub.set(nodes: [StubNode(id: "other", short: "Other", status: "ready", attempt: nil)], for: "alpha")
        await stub.set(revision: 2)
        await open(store)
        #expect(store.projectID == "alpha" && store.nodes.map(\.id) == ["other"])
        #expect(store.nodeID == nil && store.attempt == nil && store.evidence.isEmpty && store.detail == nil)
    }

    @MainActor @Test func revokeStillClearsAndANewGrantOpensNothing() async throws {
        let stub = GraphStub()
        let box = MemoryBox("alpha")
        let (store, directory) = try makeStore(stub, memory: box.memory)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        #expect(store.projectID == "alpha")

        await stub.set(revision: 2, grants: [])
        await open(store)
        #expect(!store.authorized && store.projects.isEmpty && store.projectID == nil && store.detail == nil)
        #expect(store.failure == GraphFailure(error: .forbidden, place: .access(fixable: true)))
        #expect(store.error?.shownMessage == "项目访问已关闭")

        await stub.set(revision: 3, grants: ["panels.update"])
        await open(store)
        #expect(store.authorized && store.projects.map(\.id) == ["alpha"])
        #expect(store.projectID == nil)
    }

    @MainActor @Test func theOnlyProjectOpensOnTheFirstRead() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        #expect(store.projectID == "alpha" && store.nodes.map(\.id) == ["build"])
        #expect(store.reading == nil && store.error == nil)
    }

    @MainActor @Test func theRememberedProjectOpensAmongSeveral() async throws {
        let stub = GraphStub()
        await stub.set(projects: ["alpha", "beta"])
        let box = MemoryBox("beta")
        let (store, directory) = try makeStore(stub, memory: box.memory)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        #expect(store.projectID == "beta" && store.nodes.map(\.id) == ["lint"])
        store.selectProject("alpha"); await store.waitForIdle()
        #expect(box.value == "alpha")

        let gone = MemoryBox("deleted")
        let (other, otherDirectory) = try makeStore(stub, memory: gone.memory)
        defer { try? FileManager.default.removeItem(at: otherDirectory) }
        await open(other)
        #expect(other.projects.count == 2 && other.projectID == nil && gone.saved.isEmpty)
    }

    @MainActor @Test func leavingTheWindowSuspendsInsteadOfClearing() async throws {
        let stub = GraphStub()
        await stub.set(projects: ["alpha", "beta"])
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        let first = Task { await store.run() }
        #expect(await eventually { store.authorized && store.projects.count == 2 })
        await store.waitForIdle()
        await openEvidence(store)
        let detail = try #require(store.detail)
        first.cancel(); await first.value
        #expect(store.suspended)
        #expect(store.projectID == "alpha" && store.nodeID == "build" && store.detail == detail)

        let second = Task { await store.run() }
        #expect(await eventually { !store.suspended })
        second.cancel(); await second.value
        #expect(store.projectID == "alpha" && store.nodeID == "build" && store.detail == detail)
        #expect(store.suspended)
    }

    @MainActor @Test func aMovedSnapshotDuringTheCheckIsReadAgainWithoutAsking() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        store.selectNode("build"); await store.waitForIdle()
        let list = "/v1/plugins/graph/projects/alpha/nodes/build/attempts/2/evidence"
        await stub.fail(list + "/e1", status: 409, code: "GRAPH_SNAPSHOT_CHANGED")
        store.selectEvidence("e1"); await store.waitForIdle()
        #expect(store.error == nil && store.evidenceID == "e1" && store.detail?.verified == true)
        #expect(await stub.readCount(list) == 2)
        #expect(await stub.readCount(list + "/e1") == 2)

        // A second move in a row is shown, once, instead of looping.
        await stub.fail(list + "/e1", status: 409, code: "GRAPH_SNAPSHOT_CHANGED")
        await stub.fail(list + "/e1", status: 409, code: "GRAPH_SNAPSHOT_CHANGED")
        store.selectEvidence("e1"); await store.waitForIdle()
        #expect(store.failure == GraphFailure(error: .snapshotChanged, place: .read(.detail)))
        #expect(store.error?.shownMessage == "读不到最新数据")
    }

    @MainActor @Test func rereadKeepsWhatIsOpenAndReadsTheFailedList() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        let list = "/v1/plugins/graph/projects/alpha/nodes/build/attempts/2/evidence"
        await stub.fail(list, status: 503, code: "GRAPH_SOURCE_UNAVAILABLE")
        store.selectNode("build"); await store.waitForIdle()
        #expect(store.failure == GraphFailure(error: .sourceUnavailable, place: .read(.evidence)))
        #expect(store.evidence.isEmpty && store.attempt == 2)

        store.reread(); await store.waitForIdle()
        #expect(store.error == nil && store.projectID == "alpha" && store.nodeID == "build" && store.attempt == 2)
        #expect(store.evidence.map(\.id) == ["e1"])
    }

    @MainActor @Test func rereadOfANodeListThatNeverLoadedSaysItIsReading() async throws {
        let stub = GraphStub()
        await stub.fail("/v1/plugins/graph/projects/alpha/nodes", status: 503, code: "GRAPH_SOURCE_UNAVAILABLE")
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        #expect(store.projectID == "alpha" && store.nodes.isEmpty)
        #expect(store.failure == GraphFailure(error: .sourceUnavailable, place: .read(.nodes)))

        store.reread()
        #expect(store.reading == .nodes && store.failure == nil && store.projectID == "alpha")
        await store.waitForIdle()
        #expect(store.nodes.map(\.id) == ["build"] && store.reading == nil && store.error == nil)
    }

    @MainActor @Test func rerunQuestionCarriesTheExactClickUntilTheNodeMovesOn() throws {
        let node = GraphNode(id: "build", short_name: "Build", status: "rework", latest_attempt: 2,
                             rerun_recoverable: nil)
        let asked = GraphRerunQuestion(projectID: "alpha", node: node, attempt: 2)
        #expect(asked.title == "重新运行「Build」？")
        #expect(asked.message == "会开第 3 轮，之前的记录和证据都会保留。")
        #expect(asked.request == PanelActionRequest.rerun(projectID: "alpha", nodeID: "build", expectedAttempt: 2))
        #expect(asked.stillAsked(projectID: "alpha", nodes: [node]))
        let running = GraphNode(id: "build", short_name: "Build", status: "running", latest_attempt: 3,
                                rerun_recoverable: nil)
        #expect(!asked.stillAsked(projectID: "alpha", nodes: [running]))
        let later = GraphNode(id: "build", short_name: "Build", status: "rework", latest_attempt: 3,
                              rerun_recoverable: nil)
        #expect(!asked.stillAsked(projectID: "alpha", nodes: [later]))
        #expect(!asked.stillAsked(projectID: "beta", nodes: [node]))
        #expect(!asked.stillAsked(projectID: "alpha", nodes: []))
    }

    @Test func onlyMultipleRoundsGetRoundSelection() {
        let base = GraphNode(id: "build", short_name: "构建", status: "planned",
                             latest_attempt: nil, rerun_recoverable: nil)
        #expect(!base.allowsRoundSelection)
        let first = GraphNode(id: "build", short_name: "构建", status: "running",
                              latest_attempt: 1, rerun_recoverable: nil)
        #expect(!first.allowsRoundSelection)
        let second = GraphNode(id: "build", short_name: "构建", status: "running",
                               latest_attempt: 2, rerun_recoverable: nil)
        #expect(second.allowsRoundSelection)
    }

    @Test func statusWordsEvidenceNamesAndShownErrors() throws {
        let words = ["planned": "未开始", "ready": "可以开工", "running": "进行中", "submitted": "待验收",
                     "accepted": "已通过", "rework": "要返工", "blocked": "卡住了", "failed": "失败",
                     "superseded": "已被取代"]
        for (raw, word) in words { #expect(GraphNodeStatusText.label(raw) == word) }
        #expect(GraphNodeStatusText.label("paused") == "paused")

        func item(_ path: String, _ type: String = "file") -> GraphEvidence {
            GraphEvidence(id: "e", path: path, kind: "artifact", type: type, submitted_sha256: GraphStub.hash)
        }
        #expect(item("2.code/build.txt").displayName == "build.txt")
        #expect(item("4.eval/loops/").displayName == "loops")
        #expect(item("/").displayName == "/")
        #expect(item("2.code/token=synthetic-only.txt").displayName == "[REDACTED]")
        #expect(item("4.eval/loops", "directory").isDirectory && !item("2.code/build.txt").isDirectory)

        #expect(GraphPanelError.sourceUnavailable.shownMessage == "项目暂不可用")
        #expect(GraphPanelError.unavailable.shownMessage == "项目读取失败")
        #expect(GraphPanelError.snapshotChanged.shownMessage == "读不到最新数据")
        #expect(GraphPanelError.cursorExpired.shownMessage == "读不到最新数据")
        #expect(GraphPanelError.evidenceChanged.shownMessage == "这份证据与记录不一致")
        #expect(GraphPanelError.forbidden.shownMessage == "项目访问已关闭")
    }

    @MainActor @Test func contextColumnUsesTheShellPanelStore() throws {
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let state = ShellState(preferences: ShellPreferences(defaults: defaults))
        let (client, directory) = try makeClient(GraphStub())
        defer { try? FileManager.default.removeItem(at: directory) }
        let shared = SidebarPanelStore(client: client)
        let column = ContextColumn(store: ProjectStore(snapshot: .fixture), state: state,
                                   actions: shared.actions, panels: shared) {}
        let again = ContextColumn(store: ProjectStore(snapshot: .fixture), state: state,
                                  actions: shared.actions, panels: shared) {}
        #expect(column.panels === shared && again.panels === shared)
        #expect(column.panels.graph === again.panels.graph && column.panels.actions === shared.actions)
    }

    // Review 1: a revoke the service answers by hiding the panel still says so and offers settings.
    @MainActor @Test func aRevokeThatHidesThePanelStillOffersSettings() async throws {
        let stub = GraphStub()
        let (client, directory) = try makeClient(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        let sidebar = SidebarPanelStore(client: client)
        let store = sidebar.graph
        await open(store); await openEvidence(store)
        #expect(store.detail?.verified == true)

        await stub.set(grants: [])
        await store.checkAccess()
        #expect(store.projects.isEmpty && store.detail == nil && !store.authorized)
        #expect(store.failure == GraphFailure(error: .forbidden, place: .access(fixable: true)))
        await sidebar.refresh()
        #expect(!sidebar.entries.contains { $0.id == GraphPanelStore.panelKey })
        #expect(store.failure == GraphFailure(error: .forbidden, place: .access(fixable: true)))
        #expect(ContextColumn.showsGraphAccess(sidebar)) // after-fix only

        await stub.set(grants: ["panels.update"])
        await store.checkAccess(); await store.waitForIdle()
        #expect(store.authorized && store.failure == nil && store.projects.map(\.id) == ["alpha"])
        #expect(!ContextColumn.showsGraphAccess(sidebar)) // after-fix only
    }

    // Review 1: the write receipt of a settings save closes the panel without waiting for a poll.
    @MainActor @Test func aSavedRevokeClosesThePanelAtOnce() async throws {
        let stub = GraphStub()
        let (client, directory) = try makeClient(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        let sidebar = SidebarPanelStore(client: client)
        let store = sidebar.graph
        let settings = PluginSettingsModel(client: client)
        await settings.reload()
        await open(store); await openEvidence(store)
        #expect(store.detail?.verified == true)
        var watches = [Task { await sidebar.observeSettings(settings) }]
        watches.append(Task { await store.observeSettings(settings) }) // after-fix only
        defer { watches.forEach { $0.cancel() } }
        await store.waitForIdle()
        let checks = await stub.readCount("/v1/plugins/graph")

        settings.toggleGrant("graph", "panels.update")
        await stub.hold("/v1/plugins")
        await settings.save("graph")
        await stub.waitHeld()
        // The panel list is still being read: the write receipt alone closed the panel.
        #expect(await eventually { store.detail == nil && store.projects.isEmpty && !store.authorized })
        #expect(store.failure == GraphFailure(error: .forbidden, place: .access(fixable: true)))
        #expect(await stub.readCount("/v1/plugins/graph") == checks)
        await stub.release()
        #expect(await eventually { !sidebar.loading })
        await sidebar.refresh()
        #expect(store.failure == GraphFailure(error: .forbidden, place: .access(fixable: true)))
    }

    // G1: evidence that left the round when it was read again says so, until the next read or choice.
    @MainActor @Test func evidenceThatLeftTheRoundSaysSo() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store); await openEvidence(store)
        #expect(store.detail?.verified == true)
        await stub.set(evidence: ["e2"])

        store.reread(); await store.waitForIdle()
        #expect(store.evidenceID == nil && store.detail == nil && store.evidence.map(\.id) == ["e2"])
        #expect(store.evidenceGone) // after-fix only
        store.selectEvidence("e2"); await store.waitForIdle()
        #expect(!store.evidenceGone && store.detail?.verified == true) // after-fix only
    }

    // Review 2: 重新读取 checks the open evidence again instead of keeping the old match.
    @MainActor @Test func rereadChecksTheOpenEvidenceAgain() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store); await openEvidence(store)
        #expect(store.detail?.verified == true)
        let check = "/v1/plugins/graph/projects/alpha/nodes/build/attempts/2/evidence/e1"
        await stub.fail(check, status: 409, code: "EVIDENCE_CHANGED")

        store.reread(); await store.waitForIdle()
        #expect(store.detail == nil && store.evidenceID == "e1" && store.evidence.map(\.id) == ["e1"])
        #expect(store.failure == GraphFailure(error: .evidenceChanged, place: .read(.detail)))
        store.reread(); await store.waitForIdle()
        #expect(store.detail?.verified == true && store.failure == nil)
    }

    // Review 2: a moved snapshot reads the list again, and a failed read keeps the last list.
    @MainActor @Test func aFailedReadAfterAMovedSnapshotKeepsTheLastList() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        store.selectNode("build"); await store.waitForIdle()
        let list = "/v1/plugins/graph/projects/alpha/nodes/build/attempts/2/evidence"
        await stub.fail(list + "/e1", status: 409, code: "GRAPH_SNAPSHOT_CHANGED")
        await stub.fail(list, status: 503, code: "GRAPH_SOURCE_UNAVAILABLE")

        store.selectEvidence("e1"); await store.waitForIdle()
        #expect(store.evidence.map(\.id) == ["e1"] && store.evidenceID == "e1" && store.detail == nil)
        #expect(store.failure == GraphFailure(error: .sourceUnavailable, place: .read(.evidence)))
        store.reread(); await store.waitForIdle()
        #expect(store.detail?.verified == true && store.failure == nil)
    }

    // Review 3: a round that has handed nothing in has no evidence yet; one that lost it is an error.
    @MainActor @Test func aRoundWithNothingHandedInHasNoEvidenceYet() async throws {
        let stub = GraphStub()
        await stub.set(nodes: [StubNode(id: "build", short: "Build", status: "running", attempt: 3)], for: "alpha")
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        let list = "/v1/plugins/graph/projects/alpha/nodes/build/attempts/3/evidence"
        await stub.fail(list, status: 404, code: "EVIDENCE_NOT_FOUND")

        store.selectNode("build"); await store.waitForIdle()
        #expect(store.attempt == 3 && store.evidence.isEmpty && store.failure == nil && store.reading == nil)

        await stub.set(nodes: [StubNode(id: "build", short: "Build", status: "submitted", attempt: 3)], for: "alpha")
        await stub.fail(list, status: 404, code: "EVIDENCE_NOT_FOUND")
        store.panelUpdated(); await store.waitForIdle()
        #expect(store.failure == GraphFailure(error: .evidenceNotFound, place: .read(.evidence)))
        store.reread(); await store.waitForIdle()
        #expect(store.failure == nil && store.evidence.map(\.id) == ["e1"])
    }

    // Review suggestion: a slow first read never puts back an older project list.
    @MainActor @Test func aSlowFirstReadDoesNotPutBackAnOlderProjectList() async throws {
        let stub = GraphStub()
        await stub.set(projects: ["alpha", "beta"])
        await stub.hold("/v1/plugins/graph/projects")
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        let first = Task { await store.checkAccess() }
        await stub.waitHeld()
        await first.value
        await stub.set(projects: ["alpha", "beta", "gamma"])

        store.panelUpdated()
        #expect(await eventually { store.projects.count == 3 })
        await stub.release(); await store.waitForIdle()
        #expect(store.projects.map(\.id) == ["alpha", "beta", "gamma"])
    }

    // Review 2, item 1: the saved revoke closes the panel even while an older access read is under way.
    @MainActor @Test func savedRevokeDoesNotWaitForAnOlderPermissionRead() async throws {
        let stub = GraphStub()
        let (client, directory) = try makeClient(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        let store = GraphPanelStore(client: client)
        let settings = PluginSettingsModel(client: client)
        await settings.reload()
        await open(store); await openEvidence(store)
        #expect(store.detail?.verified == true)
        let watch = Task { await store.observeSettings(settings) }
        defer { watch.cancel() }
        await Task.yield()
        await stub.set(revision: 2)
        await stub.hold("/v1/plugins/graph")
        await settings.reload()
        await stub.waitHeld()

        settings.toggleGrant("graph", "panels.update")
        await settings.save("graph")
        let closed = GraphFailure(error: .forbidden, place: .access(fixable: true))
        #expect(await eventually { !store.authorized && store.detail == nil && store.failure == closed })
        await stub.release(); await store.waitForIdle()
        #expect(!store.authorized && store.detail == nil && store.failure == closed)
    }

    // Review 2, item 1: one failed access check after a revoke keeps 去设置.
    @MainActor @Test func fixableRevokeSurvivesOneFailedCheck() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        await stub.set(revision: 2, grants: [])
        await store.checkAccess()
        let closed = GraphFailure(error: .forbidden, place: .access(fixable: true))
        #expect(store.failure == closed)

        await stub.fail("/v1/plugins/graph", status: 503, code: "GRAPH_SOURCE_UNAVAILABLE")
        await store.checkAccess()
        #expect(store.failure == closed && store.closedForSettings && !store.authorized)
        await stub.set(grants: ["panels.update"])
        await store.checkAccess(); await store.waitForIdle()
        #expect(store.authorized && store.failure == nil)
    }

    // Review 2, item 2: a round that never handed anything in is empty, whatever its node says now.
    @MainActor @Test(arguments: [("running", 2, 2), ("failed", 2, 2), ("blocked", 2, 2), ("running", 2, 3)])
    func roundWithNothingHandedInShowsEmpty(_ state: String, _ attempt: Int, _ latest: Int) async throws {
        let stub = GraphStub()
        await stub.set(nodes: [StubNode(id: "build", short: "Build", status: state, attempt: latest)], for: "alpha")
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store)
        let list = "/v1/plugins/graph/projects/alpha/nodes/build/attempts/\(attempt)/evidence"
        if attempt == latest { await stub.fail(list, status: 404, code: "EVIDENCE_NOT_FOUND") }
        store.selectNode("build"); await store.waitForIdle()
        if attempt != latest {
            await stub.fail(list, status: 404, code: "EVIDENCE_NOT_FOUND")
            store.selectAttempt(attempt); await store.waitForIdle()
        }
        #expect(store.attempt == attempt && store.evidence.isEmpty && store.failure == nil && store.reading == nil)
    }

    // Review 2, item 2: a round seen with its evidence that loses it later is an error, and its list stays.
    @MainActor @Test func rereadPreservesMissingSubmissionFailureForResumedRound() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store); await openEvidence(store)
        await stub.set(nodes: [StubNode(id: "build", short: "Build", status: "ready", attempt: 2)], for: "alpha")
        store.panelUpdated(); await store.waitForIdle()
        await stub.fail("/v1/plugins/graph/projects/alpha/nodes/build/attempts/2/evidence",
                        status: 404, code: "EVIDENCE_NOT_FOUND")

        store.reread(); await store.waitForIdle()
        #expect(store.failure == GraphFailure(error: .evidenceNotFound, place: .read(.evidence)))
        #expect(store.evidence.map(\.id) == ["e1"])
    }

    // Review 2, item 3: a node read that fails during 重新读取 keeps its line after the evidence checks out.
    @MainActor @Test func rereadPreservesTheFailedNodeRead() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store); await openEvidence(store)
        await stub.fail("/v1/plugins/graph/projects/alpha/nodes", status: 503, code: "GRAPH_SOURCE_UNAVAILABLE")
        await stub.hold("/v1/plugins/graph/projects/alpha/nodes/build/attempts/2/evidence")

        store.reread()
        let failed = GraphFailure(error: .sourceUnavailable, place: .read(.nodes))
        await stub.waitHeld()
        #expect(await eventually { store.failure == failed })
        await stub.release(); await store.waitForIdle()
        #expect(store.failure == failed && store.detail?.verified == true)
    }

    // Review 2, item 3: a failed check of the open evidence does not replace the failed node read either.
    @MainActor @Test func rereadKeepsTheFailedNodeReadOverAFailedCheck() async throws {
        let stub = GraphStub()
        let (store, directory) = try makeStore(stub)
        defer { try? FileManager.default.removeItem(at: directory) }
        await open(store); await openEvidence(store)
        let list = "/v1/plugins/graph/projects/alpha/nodes/build/attempts/2/evidence"
        await stub.fail("/v1/plugins/graph/projects/alpha/nodes", status: 503, code: "GRAPH_SOURCE_UNAVAILABLE")
        await stub.fail(list + "/e1", status: 409, code: "EVIDENCE_CHANGED")
        await stub.hold(list)

        store.reread()
        let failed = GraphFailure(error: .sourceUnavailable, place: .read(.nodes))
        await stub.waitHeld()
        #expect(await eventually { store.failure == failed })
        await stub.release(); await store.waitForIdle()
        #expect(store.failure == failed && store.detail == nil && store.evidenceID == "e1")
    }

    // Review 2, item 4: evidence that left the round is told in the final wording (consult §22.1).
    @Test func evidenceThatLeftTheRoundUsesTheFinalWording() throws {
        let view = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell/GraphPanelView.swift")
        let source = try String(contentsOf: view, encoding: .utf8)
        #expect(source.contains("if graph.evidenceGone { Text(\"这一轮里已经没有刚才打开的那份证据\")"))
        #expect(!source.contains("这条证据已不在当前轮"))
    }
}
