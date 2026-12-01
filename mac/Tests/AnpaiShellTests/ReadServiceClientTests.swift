import Foundation
import Testing
@testable import AnpaiShell

/// The node list is `node_directory`: every Graph node, including ones that
/// never had an event. These tests speak the line protocol on a scripted socket.
@MainActor
struct ReadServiceClientTests {
    @Test func readProjectListsEveryDirectoryNodeIncludingOnesWithNoEvents() async throws {
        let script: [(request: [String: Any], response: String)] = [
            (["op": "project"], project),
            (["op": "node_directory"], directory),
        ]
        let socket = try ScriptedSocket(script: script)
        socket.start()
        defer { socket.close() }
        let client = ReadServiceClient(socketPath: socket.path, projectRoot: "/proj")

        let snapshot = try await client.readProject()

        #expect(snapshot.nodes.map(\.id) == ["n064_personal_area", "n079_gui_shell", "n080_projectctl_home"])
        let quiet = snapshot.nodes[0]
        #expect(quiet.status == "planned")
        #expect(quiet.attempt == nil)
        #expect(quiet.actor == nil)
        #expect(quiet.shortName == nil)
        let running = snapshot.nodes[1]
        #expect(running.shortName == "SwiftUI 外壳")
        #expect(running.displayName == "SwiftUI 外壳 n079_gui_shell")
        #expect(running.status == "running")
        #expect(running.attempt == 2)
        #expect(running.actor == "glm-n079-a2")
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

    /// D14: a symlink is refused before connect. The reason is the error code
    /// the project column and the main column already render.
    @Test func refusesASymlinkBeforeConnect() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-sock-\(UUID().uuidString.prefix(8))")
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let target = root.appendingPathComponent("real")
        FileManager.default.createFile(atPath: target.path, contents: Data("not-a-socket".utf8))
        let link = root.appendingPathComponent("link.sock")
        try FileManager.default.createSymbolicLink(at: link, withDestinationURL: target)
        let seen = ReadServiceClient.inspectSocketFile(link.path)
        #expect(seen.isSymlink)
        #expect(seen.ownerUID == getuid())
        let owned = ReadServiceClient.inspectSocketFile(target.path)
        #expect(owned.exists && !owned.isSymlink && owned.ownerUID == getuid())
        let client = ReadServiceClient(socketPath: link.path, projectRoot: "/proj")
        await #expect(throws: ReadServiceError.remote("socket_symlink")) {
            try await client.readProject()
        }
    }

    /// D14: another user's socket is refused. chown needs root, so the check is injected.
    @Test func refusesASocketOwnedBySomeoneElse() async {
        let other: uid_t = getuid() == 1 ? 2 : 1
        let client = ReadServiceClient(socketPath: "/tmp/anpai-read-foreign.sock", projectRoot: "/proj") { _ in
            SocketFileCheck(isSymlink: false, ownerUID: other, exists: true)
        }
        await #expect(throws: ReadServiceError.remote("socket_owner_mismatch")) {
            try await client.readProject()
        }
    }

    @Test func symlinkWinsOverAForeignOwner() async {
        let client = ReadServiceClient(socketPath: "/tmp/anpai-read-both.sock", projectRoot: "/proj") { _ in
            SocketFileCheck(isSymlink: true, ownerUID: 1, exists: true)
        }
        await #expect(throws: ReadServiceError.remote("socket_symlink")) {
            try await client.readProject()
        }
    }

    @Test func missingSocketStaysUnavailable() async {
        let path = "/tmp/anpai-missing-\(UUID().uuidString.prefix(8)).sock"
        let client = ReadServiceClient(socketPath: path, projectRoot: "/proj")
        await #expect(throws: ReadServiceError.unavailable) {
            try await client.readProject()
        }
    }

    // MARK: - the scripted socket

    private let project = """
        {"ok":true,"result":{"graph":{"revision":184,"sha256":"a"},"event_cursor":"evt_000858_z","project_root":"/proj","content_policy":"metadata-only","project":{"id":"infra-visible-agent-orchestration","short_name":"安排","lifecycle":"poc","health":"blocked","node_counts":{"planned":12},"budget":{"used":{},"limits":{}}}}}
        """

    /// Graph order. The first node never had an event (`latest_attempt` null).
    /// An unqualified id comes back null and is dropped, not shown as a row.
    private let directory = """
        {"ok":true,"result":{"graph":{"revision":184,"sha256":"a"},"event_cursor":"evt_000858_z","node_count":4,"nodes":[{"id":"n064_personal_area","code":"n064","short_name":null,"status":"planned","attempt_count":0,"latest_attempt":null,"latest_executor":null,"last_event":null},{"id":"n079_gui_shell","code":"n079","short_name":"SwiftUI 外壳","status":"running","attempt_count":2,"latest_attempt":2,"latest_executor":{"id":"glm-n079-a2","model":"glm","role":"workbench_executor","route_class":"balanced"},"last_event":{"event_id":"evt_1","event_type":"node_started","occurred_at":"2026-11-02T00:00:00Z"}},{"id":null,"code":null,"short_name":null,"status":"planned","attempt_count":0,"latest_attempt":null,"latest_executor":null,"last_event":null},{"id":"n080_projectctl_home","code":"n080","short_name":"控制器搬家","status":"ready","attempt_count":1,"latest_attempt":1,"latest_executor":{"id":"glm-n080-a1"},"last_event":{"event_id":"evt_2","event_type":"node_ready","occurred_at":"2026-11-01T00:00:00Z"}}]}}
        """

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
        path = try TestScratch.directory(fallback: URL(fileURLWithPath: "/tmp"))
            .appendingPathComponent("anpai-test-\(UUID().uuidString.prefix(8)).sock").path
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
            acceptfd = -1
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
        if acceptfd >= 0 {
            Darwin.close(acceptfd)
            acceptfd = -1
        }
        try? FileManager.default.removeItem(atPath: path)
    }

    deinit { if acceptfd >= 0 { Darwin.close(acceptfd) } }
}
