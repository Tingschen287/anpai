import Foundation
import Testing
@testable import AnpaiShell

/// R2: the node list is a catalogue, not an increment — every node the ledger
/// ever recorded appears, pages are walked until `has_more` says stop, and a
/// node whose last event is older than one page still shows. These tests run
/// against a scripted Unix socket that speaks n075's line protocol, so the
/// paging logic itself is what is under test.
@MainActor
struct ReadServiceClientTests {
    @Test func readProjectWalksEveryEventsPageUntilHasMoreIsFalse() async throws {
        let script: [(request: [String: Any], response: String)] = [
            (["op": "project"], project),
            (["op": "events", "limit": 500], events(ids: pageOne, before: "evt_000499_x", hasMore: true)),
            (["op": "events", "limit": 500, "before": "evt_000499_x"], events(ids: pageTwo, before: "evt_000399_y", hasMore: false)),
        ]
        let socket = try ScriptedSocket(script: script)
        socket.start()
        defer { socket.close() }
        let client = ReadServiceClient(socketPath: socket.path, projectRoot: "/proj")

        let snapshot = try await client.readProject()

        // Page one's newest node and page two's old node are both there.
        #expect(snapshot.nodes.contains { $0.id == "n079_gui_shell" })
        #expect(snapshot.nodes.contains { $0.id == "n001_baseline_requirements" })
        // A node whose only event sits in the oldest page — beyond any single
        // tail read — is exactly the node a one-page list used to drop.
        #expect(snapshot.nodes.contains { $0.id == "n064_personal_area" })
        // Status, attempt and actor for a node all come from one walk of the
        // same ledger, so the three fields agree with one snapshot.
        let latest = snapshot.nodes.first { $0.id == "n079_gui_shell" }
        #expect(latest?.status == "running")
        #expect(latest?.attempt == 2)
        #expect(latest?.actor == "glm-n079-a2")
        #expect(snapshot.graphRevision == 184)
    }

    /// R2a: the same node on a newer page and an older page. The service
    /// returns each page oldest-first. The newer page must win status,
    /// attempt and actor together — the old page used to stick.
    @Test func newerPageWinsWhenTheSameNodeCrossesPages() {
        let older = ReadServiceClient.LedgerEvent(nodeID: "n079_gui_shell", toStatus: "running", attempt: 1, actorID: "old")
        let newer = ReadServiceClient.LedgerEvent(nodeID: "n079_gui_shell", toStatus: "accepted", attempt: 2, actorID: "new")
        let onlyOnOlder = ReadServiceClient.LedgerEvent(nodeID: "n064_personal_area", toStatus: "planned", attempt: nil, actorID: nil)
        // Newest window first, each page time-ascending, matching read-events.
        let nodes = ReadServiceClient.mergeNodes(pagesNewestFirst: [[newer], [onlyOnOlder, older]])
        let node = nodes.first { $0.id == "n079_gui_shell" }
        #expect(node?.status == "accepted")
        #expect(node?.attempt == 2)
        #expect(node?.actor == "new")
        #expect(nodes.contains { $0.id == "n064_personal_area" })
    }

    @Test func readNodeTakesTheShortNameTheServiceReturns() async throws {
        let script: [(request: [String: Any], response: String)] = [
            (["op": "node", "node_id": "n080_projectctl_home"], node),
        ]
        let socket = try ScriptedSocket(script: script)
        socket.start()
        defer { socket.close() }
        let client = ReadServiceClient(socketPath: socket.path, projectRoot: "/proj")

        let summary = try await client.readNode(id: "n080_projectctl_home")
        #expect(summary.shortName == "控制器搬家")
        #expect(summary.displayName == "控制器搬家 n080_projectctl_home")
        // A node with no short name shows its id alone (R3's fallback).
        #expect(NodeSummary(id: "n079_gui_shell", status: "running").displayName == "n079_gui_shell")
        // A project is written「简称 · 编号」(R3).
        #expect(ProjectSummary(id: "infra-visible-agent-orchestration", name: "安排", health: "running",
                               nodeCounts: [:]).displayName == "安排 · infra-visible-agent-orchestration")
    }

    // MARK: - the scripted socket

    private let project = """
        {"ok":true,"result":{"graph":{"revision":184,"sha256":"a"},"event_cursor":"evt_000858_z","project_root":"/proj","content_policy":"metadata-only","project":{"id":"infra-visible-agent-orchestration","short_name":"安排","lifecycle":"poc","health":"blocked","node_counts":{"planned":12},"budget":{"used":{},"limits":{}}}}}
        """

    /// Ledger order: newest last. The service returns a tail page's events
    /// oldest-first, `before_cursor` naming the page's first event.
    private func events(ids: [String], before: String, hasMore: Bool) -> String {
        let list = ids.enumerated().map { index, id in
            let isStart = id == "n079_gui_shell"
            return """
            {"event_id":"evt_000\(400 + index)_x","seq":\(400 + index),"event_type":\(isStart ? "\"node_started\"" : "\"node_accepted\""),"occurred_at":"2026-11-02T00:00:00Z","project_id":"infra-visible-agent-orchestration","node_id":"\(id)","attempt":\(isStart ? 2 : 1),"to_status":\(isStart ? "\"running\"" : "\"accepted\""),"actor":\(isStart ? "{\"id\":\"glm-n079-a2\",\"role\":\"workbench_executor\"}" : "{\"id\":\"opus-n001-a1\"}")}
            """
        }.joined(separator: ",")
        return """
        {"ok":true,"result":{"graph":{"revision":184,"sha256":"a"},"event_cursor":"evt_000858_z","events":[\(list)],"page":{"direction":"tail","cursor":"evt_000500_x","next_cursor":"evt_000500_x","before_cursor":"\(before)","has_more":\(hasMore)},"ledger_path":"4.eval/control/events.jsonl"}}
        """
    }

    /// Page one (the newest tail): two nodes. Page two (older): two more,
    /// including one whose only event is far outside any single page.
    private let pageOne = ["n001_baseline_requirements", "n079_gui_shell"]
    private let pageTwo = ["n064_personal_area", "n001_baseline_requirements"]

    private let node = """
        {"ok":true,"result":{"graph":{"revision":184,"sha256":"a"},"event_cursor":"evt_000858_z","node":{"id":"n080_projectctl_home","title_digest":{"length":10,"sha256":"b","source":"work-graph.yaml","field":"nodes[n080_projectctl_home].title"},"short_name":"控制器搬家","status":"ready","contract":{},"status_history":[],"attempts":[{"attempt":1,"executor":{"id":"glm-n080-a1","role":"workbench_executor"},"contract":null,"loop_log_before":null,"submissions":[],"reviews":[],"evidence":[],"budget":{"used":{},"limits":{}}}],"evidence":[],"loop_log":{"path":"4.eval/loops/n080_projectctl_home.md","readable":false},"budget":{"used":{},"limits":{}}}}}
        """
}

/// A one-shot Unix stream socket speaking n075's line protocol: each script
/// entry answers exactly one request, in order; an unexpected request fails
/// the connection (and so the test).
private final class ScriptedSocket: @unchecked Sendable {
    let path: String
    private var thread: Thread
    private var expected: [[String: Any]]
    private var responses: [String]
    private let lock = NSLock()
    private var acceptfd: Int32

    init(script: [(request: [String: Any], response: String)]) throws {
        // A short path: sockaddr_un.sun_path caps at 104 bytes and the suite
        // temp directory can sit close to that.
        path = "/tmp/anpai-test-\(UUID().uuidString.prefix(8)).sock"
        expected = script.map(\.request)
        responses = script.map(\.response)
        acceptfd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard acceptfd >= 0 else { throw ReadServiceError.unavailable }
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        let bytes = Array(path.utf8)
        withUnsafeMutableBytes(of: &address.sun_path) { $0.copyBytes(from: bytes) }
        let length = socklen_t(MemoryLayout<sockaddr_un>.offset(of: \.sun_path)! + bytes.count + 1)
        let descriptor = acceptfd
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { bind(descriptor, $0, length) }
        }
        guard bound == 0, listen(acceptfd, 8) == 0 else {
            Darwin.close(acceptfd)
            throw ReadServiceError.unavailable
        }
        thread = Thread()
    }

    /// Starts the serving thread; called after init has finished.
    func start() {
        let serving = Thread { [weak self] in self?.serve() }
        thread = serving
        serving.start()
    }

    private func serve() {
        while true {
            lock.lock()
            let pending = !expected.isEmpty
            lock.unlock()
            guard pending else { return }
            let client = accept(acceptfd, nil, nil)
            guard client >= 0 else { return }
            defer { Darwin.close(client) }
            var buffer = [UInt8](repeating: 0, count: 64 * 1024)
            let read = recv(client, &buffer, buffer.count, 0)
            guard read > 0, let line = String(bytes: buffer.prefix(read), encoding: .utf8),
                  let data = line.data(using: .utf8),
                  let request = (try? JSONSerialization.jsonObject(with: data)) as? [String: Any] else { continue }
            lock.lock()
            let matching = expected.firstIndex { wanted in
                wanted.allSatisfy { key, value in
                    (request[key] as? NSObject) == (value as? NSObject) || String(describing: request[key]) == String(describing: value)
                }
            }
            guard let index = matching else {
                lock.unlock()
                return
            }
            expected.remove(at: index)
            let response = responses.remove(at: index)
            lock.unlock()
            var payload = response.data(using: .utf8)!
            payload.append(0x0A)
            payload.withUnsafeBytes { raw in
                _ = Darwin.send(client, raw.baseAddress, raw.count, 0)
            }
        }
    }

    func close() {
        Darwin.close(acceptfd)
        try? FileManager.default.removeItem(atPath: path)
    }

    deinit { Darwin.close(acceptfd) }
}
