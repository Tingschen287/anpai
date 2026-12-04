import Foundation
import Testing
@testable import AnpaiShell

// All writes are to synthetic projects under the fixture root. The controller,
// Graph plugin, HTTP service and n075/n081 socket reader are the shipped ones.
private let graphDriver = #"""
import hashlib, http.client, json, os, socket, sys, threading, time
from pathlib import Path
from types import SimpleNamespace

repo, root = map(Path, sys.argv[1:])
sys.path.insert(0, str(repo))
sys.path.insert(0, str(repo / 'svc'))
from core.api import LocalService
from core.backend import Backend, ledger
from core.testing.m4_graph_ready import control, node, write, write_project
from read_service import ProjectCtlClient, ReadServer

workspace = root / 'workspace'
workspace.mkdir()
projects = {}
for project in ('alpha-project', 'beta-project'):
    path = workspace / project
    write_project(path, project)
    graph = json.loads((path / 'work-graph.yaml').read_text())
    graph['nodes'][0]['name'] = 'bearer synthetic' if project == 'alpha-project' else 'Build fixture'
    if project == 'alpha-project':
        graph['nodes'][0]['deliverables'].append('2.code/token=synthetic-only.txt')
        for i in range(55):
            name = 'extra_%03d' % i
            previous = 'followup' if i == 0 else 'extra_%03d' % (i - 1)
            graph['nodes'].append(node(name, [previous]))
            write(path, '3.prompts/goals/%s.md' % name, '# Synthetic goal\n')
            write(path, '4.eval/loops/%s.md' % name, '# Synthetic evidence\n')
    (path / 'work-graph.yaml').write_text(json.dumps(graph))
    control(path, 'init', '--actor', 'fixture-planner')
    control(path, 'start', 'build', '--actor', 'fixture-worker', '--model', 'fixture-model')
    write(path, '2.code/build.txt', 'Synthetic artifact\n')
    if project == 'alpha-project':
        write(path, '2.code/token=synthetic-only.txt', 'Synthetic credential-shaped artifact\n')
    write(path, '4.eval/loops/build.md', 'Synthetic completed\n')
    control(path, 'submit', 'build', '--actor', 'fixture-worker', '--summary', 'Fixture complete')
    projects[project] = path

store = ledger(root / 'data')
store.register_principal('local', 'human', 'mac_signed')
store.register_owner('local')
backend = Backend(store, root / 'data', {'claude-code': SimpleNamespace(workspace=workspace)})
service = None
reader = None
try:
    backend.m3.start()
    write(root / 'data/plugins/graph', 'projects.json', json.dumps({p: p for p in projects}))
    def access(enabled, grants):
        state = store.get_plugin_access('graph')
        backend.handle('patch_v1_plugins_id', {'id': 'graph'}, {}, {'enabled': enabled, 'grants': grants},
                       {'If-Match': '"%d"' % state['revision'], 'Idempotency-Key': os.urandom(8).hex()})
    access(True, ['panels.update'])
    service = LocalService(root / 'data', backend=backend, events=backend.events).start()
    def panel_ready():
        conn = http.client.HTTPConnection(*service.address, timeout=5)
        try:
            conn.request('GET', '/v1/plugins/graph/panels/directory',
                         headers={'Authorization': 'Bearer ' + service.token})
            response = conn.getresponse()
            return response.status == 200 and len(json.loads(response.read())['data']['items']) == 2
        finally:
            conn.close()
    deadline = time.monotonic() + 30
    while not panel_ready():
        if time.monotonic() > deadline: raise RuntimeError('panel unavailable')
        time.sleep(.05)
    sock = root / 'read.sock'
    reader = ReadServer(str(sock), ProjectCtlClient(str(repo / 'project-control/projectctl.py')))
    thread = threading.Thread(target=reader.serve_forever, daemon=True)
    thread.start()
    def directory(project):
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
            conn.connect(str(sock))
            conn.sendall(json.dumps({'op': 'node_directory', 'project': str(projects[project])}).encode() + b'\n')
            response = json.loads(conn.makefile('rb').readline())
        assert response['ok']
        keys = ('id', 'short_name', 'status', 'latest_attempt')
        return sorted(({k: row[k] for k in keys} for row in response['result']['nodes']), key=lambda r: r['id'])
    artifact = projects['alpha-project'] / '2.code/build.txt'
    original = artifact.read_bytes()
    digest = hashlib.sha256(original).hexdigest()
    outside = root / 'outside.txt'
    outside.write_text('Synthetic outside content')
    outside_identity = (outside.stat().st_dev, outside.stat().st_ino)
    real_open = os.open
    outside_opens = []
    def tracked_open(*args, **kwargs):
        fd = real_open(*args, **kwargs)
        info = os.fstat(fd)
        if (info.st_dev, info.st_ino) == outside_identity: outside_opens.append(True)
        return fd
    print(json.dumps({'base': service.origin, 'token_file': str(root / 'data/run/token'),
                      'expected': directory('alpha-project'), 'sha256': digest}), flush=True)
    for line in sys.stdin:
        try:
            command = json.loads(line)['command']
            if command == 'missing': artifact.unlink()
            elif command == 'changed': artifact.write_bytes(b'changed synthetic artifact\n')
            elif command == 'restore':
                if artifact.is_symlink(): artifact.unlink()
                artifact.write_bytes(original)
            elif command == 'outside':
                artifact.unlink()
                artifact.symlink_to(outside)
                os.open = tracked_open
            elif command == 'revoke': access(True, [])
            elif command == 'grant': access(True, ['panels.update'])
            elif command == 'directory':
                print(json.dumps({'items': directory('alpha-project')}), flush=True)
                continue
            elif command == 'review':
                report = '4.eval/reports/review.md'
                write(projects['alpha-project'], report, 'Synthetic review\n')
                control(projects['alpha-project'], 'review', 'build', '--decision', 'accept',
                        '--reviewer', 'fixture-reviewer', '--route-class', 'balanced', '--model', 'fixture-model',
                        '--report', report, '--reason', 'Synthetic review passed')
            elif command == 'second':
                report = '4.eval/reports/rework.md'
                write(projects['alpha-project'], report, 'Synthetic rework\n')
                control(projects['alpha-project'], 'review', 'build', '--decision', 'rework',
                        '--reviewer', 'fixture-reviewer', '--route-class', 'balanced', '--model', 'fixture-model',
                        '--report', report, '--reason', 'Synthetic rework', '--blocker', 'Synthetic correction')
                control(projects['alpha-project'], 'start', 'build', '--actor', 'fixture-worker', '--model', 'fixture-model')
                write(projects['alpha-project'], '2.code/build.txt', 'Synthetic second artifact\n')
                write(projects['alpha-project'], '4.eval/loops/build.md', 'Synthetic second attempt\n')
                control(projects['alpha-project'], 'submit', 'build', '--actor', 'fixture-worker', '--summary', 'Second attempt')
            elif command == 'outside-count':
                print(json.dumps({'count': len(outside_opens)}), flush=True)
                continue
            else: raise ValueError('unknown command')
            print(json.dumps({'ok': True}), flush=True)
        except Exception as error:
            print(json.dumps({'error': type(error).__name__}), flush=True)
finally:
    os.open = real_open if 'real_open' in globals() else os.open
    if reader is not None:
        reader.shutdown(); reader.server_close(); thread.join()
    if service is not None: service.close()
    backend.close(); store.close()
"""#

private enum GraphFixtureError: Error { case invalid, failed, timeout }

private final class GraphFixture {
    let root: URL
    let base: URL
    let token: URL
    let expected: [GraphNode]
    let sha256: String
    private let process = Process()
    private let input: FileHandle
    private let output: FileHandle

    init() throws {
        let env = ProcessInfo.processInfo.environment
        let repo = env["ANPAI_M4_PRODUCT_ROOT"].map { URL(fileURLWithPath: $0) }
            ?? URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
                .deletingLastPathComponent().deletingLastPathComponent()
        let parent = try TestScratch.directory(
            fallback: URL(fileURLWithPath: "/private/tmp"),
            preferred: env["ANPAI_M4_FIXTURE_ROOT"].map { URL(fileURLWithPath: $0) })
        root = parent.appendingPathComponent("g-" + UUID().uuidString.prefix(12))
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        let guards = root.appendingPathComponent("guard")
        try FileManager.default.createDirectory(at: guards, withIntermediateDirectories: false)
        for name in ["claude", "codex", "grok", "kimi", "gemini", "opencode", "acp", "qwen", "agy"] {
            let file = guards.appendingPathComponent(name)
            try Data("#!/bin/sh\nexit 99\n".utf8).write(to: file)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: file.path)
        }
        let localPython = repo.appendingPathComponent(".venv-dev/bin/python").path
        let python = env["ANPAI_M4_PYTHON"] ?? env["ANPAI_CONTRACT_PYTHON"]
            ?? (FileManager.default.isExecutableFile(atPath: localPython) ? localPython
                : FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin/python3.12").path)
        let stdin = Pipe(), stdout = Pipe()
        input = stdin.fileHandleForWriting; output = stdout.fileHandleForReading
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-B", "-c", graphDriver, repo.path, root.path]
        process.currentDirectoryURL = repo
        process.environment = ["HOME": root.path, "TMPDIR": root.path, "LC_ALL": "C",
                               "PATH": guards.path + ":/usr/bin:/bin:/usr/sbin:/sbin", "PYTHONDONTWRITEBYTECODE": "1"]
        if let selected = env["ANPAI_TEST_TMP_ROOT"] { process.environment?["ANPAI_TEST_TMP_ROOT"] = selected }
        process.standardInput = stdin; process.standardOutput = stdout; process.standardError = FileHandle.nullDevice
        try process.run()
        do {
            let response = try Self.read(output)
            guard let address = response["base"] as? String, let url = URL(string: address),
                  let tokenPath = response["token_file"] as? String, let hash = response["sha256"] as? String,
                  let rows = response["expected"] else { throw GraphFixtureError.invalid }
            base = url; token = URL(fileURLWithPath: tokenPath); sha256 = hash
            expected = try JSONDecoder().decode([GraphNode].self, from: JSONSerialization.data(withJSONObject: rows))
        } catch {
            try? input.close(); process.waitUntilExit()
            try? FileManager.default.removeItem(at: root)
            throw error
        }
    }

    @discardableResult func command(_ name: String) throws -> [String: Any] {
        var data = try JSONSerialization.data(withJSONObject: ["command": name]); data.append(10)
        try input.write(contentsOf: data)
        let result = try Self.read(output)
        if result["error"] != nil { throw GraphFixtureError.failed }
        return result
    }

    private var stopped = false

    /// Ends the driver and removes its root. A second call does nothing: `withGraph` stops the fixture
    /// again on its error path, also when the first stop was the error.
    func stop() throws {
        guard !stopped else { return }
        stopped = true
        try input.close(); process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw GraphFixtureError.failed }
        try FileManager.default.removeItem(at: root)
    }

    private static func read(_ input: FileHandle) throws -> [String: Any] {
        var data = Data()
        while let byte = try input.read(upToCount: 1), !byte.isEmpty {
            if byte[0] == 10 { break }
            data.append(byte)
            if data.count > 200_000 { throw GraphFixtureError.invalid }
        }
        guard let value = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw GraphFixtureError.invalid
        }
        return value
    }
}

private actor GraphTransport: APITransport {
    /// What a test hears when it waits for a hold that cannot happen: the armed request failed first.
    struct HeldRequestFailure: Error, CustomStringConvertible {
        let path: String
        let reason: any Error
        var description: String { "the armed request \(path) failed before it could be held: \(reason)" }
    }

    private let local: any APITransport
    private var path: String?
    private var continuation: CheckedContinuation<Void, Never>?
    private(set) var held = false
    private var heldWaiters: [UUID: CheckedContinuation<Void, Error>] = [:]
    /// Kept until the next `arm`, so that a wait coming after the failure is told as well.
    private var armedFailure: HeldRequestFailure?
    private(set) var reads: [String: Int] = [:]

    init(local: any APITransport = APILocalTransport()) { self.local = local }

    /// Ends when the armed request is held, when it fails instead, when the caller is cancelled,
    /// or when `limit` passes. Nothing can leave it open.
    func waitForHeld(limit: Duration = BoundedWait.limit, parked: TestLatch? = nil) async throws {
        let id = UUID()
        defer { endHeldWait(id: id) }
        try await BoundedWait.until("the armed request to be held", limit: limit) {
            try await self.parkUntilHeld(id: id, parked: parked)
        }
    }

    private func parkUntilHeld(id: UUID, parked: TestLatch?) async throws {
        try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
            if Task.isCancelled { continuation.resume(throwing: CancellationError()) }
            else if let failure = armedFailure { continuation.resume(throwing: failure) }
            else if held { continuation.resume() }
            else {
                heldWaiters[id] = continuation
                parked?.open()
            }
        }
    }

    private func endHeldWait(id: UUID) {
        heldWaiters.removeValue(forKey: id)?.resume(throwing: CancellationError())
    }

    private func finishHeldWaits(with result: Result<Void, Error>) {
        let waiters = heldWaiters
        heldWaiters.removeAll()
        for waiter in waiters.values { waiter.resume(with: result) }
    }

    var parkedHeldWaits: Int { heldWaiters.count }

    func arm(_ path: String) { self.path = path; held = false; armedFailure = nil }
    func release() { path = nil; continuation?.resume(); continuation = nil }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let path = request.url?.path ?? ""
        reads[path, default: 0] += 1
        let result: (Data, HTTPURLResponse)
        do { result = try await local.data(for: request) }
        catch {
            // The armed request was meant to be held. Having failed, it never will be, and nothing else
            // would end a test's wait for the hold: the wait is told what happened.
            if self.path == path {
                self.path = nil
                let failure = HeldRequestFailure(path: path, reason: error)
                armedFailure = failure
                finishHeldWaits(with: .failure(failure))
            }
            throw error
        }
        if self.path == path {
            self.path = nil; held = true
            await withCheckedContinuation { suspended in
                continuation = suspended
                finishHeldWaits(with: .success(()))
            }
        }
        return result
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { try await local.socket(for: request) }
}

@MainActor private func withGraph(_ transport: GraphTransport = GraphTransport(),
                                  _ body: (GraphFixture, SidebarPanelStore, GraphTransport) async throws -> Void) async throws {
    let fixture = try GraphFixture()
    let client = try APIClient(baseURL: fixture.base, tokenFile: fixture.token, transport: transport)
    let sidebar = SidebarPanelStore(client: client)
    do {
        await sidebar.refresh()
        #expect(sidebar.panels.contains { $0.id == GraphPanelStore.panelKey })
        await sidebar.graph.checkAccess()
        try await waitForGraphLoad(sidebar.graph)
        try await body(fixture, sidebar, transport)
        await transport.release()
        sidebar.graph.clearAccess()
        try fixture.stop()
    } catch {
        await transport.release()
        sidebar.graph.clearAccess()
        try? fixture.stop()
        throw error
    }
}

@MainActor private func waitForGraphLoad(_ graph: GraphPanelStore) async throws {
    try await BoundedWait.until("the current graph load to finish") { await graph.waitForLoad() }
}

@MainActor private func selectArtifact(_ graph: GraphPanelStore) async throws -> GraphEvidence {
    graph.selectProject("alpha-project"); try await waitForGraphLoad(graph)
    graph.selectNode("build"); try await waitForGraphLoad(graph)
    return try #require(graph.evidence.first { $0.path == "2.code/build.txt" })
}

@Suite(.serialized)
struct M4GraphEvidenceTests {
    @Test @MainActor func graphDirectory() async throws {
        try await withGraph { fixture, sidebar, transport in
            let graph = sidebar.graph
            #expect(graph.projects.map(\.id) == ["alpha-project", "beta-project"])
            graph.selectProject("alpha-project"); try await waitForGraphLoad(graph)
            #expect(graph.nodes == fixture.expected)
            #expect(graph.nodes.count > 50)
            #expect(graph.nodes.first { $0.id == "followup" }?.latest_attempt == nil)
            #expect(await transport.reads["/v1/plugins/graph/projects/alpha-project/nodes", default: 0] >= 2)
            graph.selectProject("beta-project")
            #expect(graph.nodes.isEmpty && graph.evidence.isEmpty && graph.detail == nil)
            try await waitForGraphLoad(graph)
            #expect(graph.projectID == "beta-project")
            #expect(graph.nodes.count == 2)
        }
    }

    @Test @MainActor func evidenceHash() async throws {
        try await withGraph { fixture, sidebar, _ in
            let graph = sidebar.graph
            let item = try await selectArtifact(graph)
            #expect(item.submitted_sha256 == fixture.sha256)
            #expect(graph.attempt == 1)
            graph.selectEvidence(item.id); try await waitForGraphLoad(graph)
            let detail = try #require(graph.detail)
            #expect(detail.project == "alpha-project" && detail.node == "build" && detail.attempt == 1)
            #expect(detail.path == "2.code/build.txt" && detail.submitted_sha256 == fixture.sha256)
            #expect(detail.current_sha256 == fixture.sha256 && detail.verified)
            try fixture.command("missing")
            graph.selectEvidence(item.id); try await waitForGraphLoad(graph)
            #expect(graph.error == .evidenceNotFound && graph.detail == nil)
            try fixture.command("changed")
            graph.selectEvidence(item.id); try await waitForGraphLoad(graph)
            #expect(graph.error == .evidenceChanged && graph.detail == nil)
            try fixture.command("restore")
            graph.selectEvidence(item.id); try await waitForGraphLoad(graph)
            #expect(graph.detail?.verified == true)
        }
    }

    @Test @MainActor func displayTextRedactsCredentialShapes() async throws {
        try await withGraph { _, sidebar, transport in
            let graph = sidebar.graph
            graph.selectProject("alpha-project"); try await waitForGraphLoad(graph)
            let node = try #require(graph.nodes.first { $0.id == "build" })
            #expect(node.short_name == "bearer synthetic")
            #expect(node.displayName == "[REDACTED]")
            #expect(node.displayID == "build")
            graph.selectNode("build"); try await waitForGraphLoad(graph)
            #expect(graph.nodeID == "build")
            let item = try #require(graph.evidence.first { $0.path == "2.code/token=synthetic-only.txt" })
            #expect(item.displayPath == "2.code/[REDACTED]")
            graph.selectEvidence(item.id); try await waitForGraphLoad(graph)
            #expect(graph.evidenceID == item.id && graph.detail?.verified == true)
            let list = "/v1/plugins/graph/projects/alpha-project/nodes/build/attempts/1/evidence"
            #expect(await transport.reads[list, default: 0] >= 1)
            #expect(await transport.reads[list + "/" + item.id, default: 0] == 1)
        }
    }

    @Test @MainActor func rejectOutsideProject() async throws {
        try await withGraph { fixture, sidebar, _ in
            let graph = sidebar.graph
            let item = try await selectArtifact(graph)
            try fixture.command("outside")
            graph.selectEvidence(item.id); try await waitForGraphLoad(graph)
            #expect(graph.error == .evidenceOutsideProject && graph.detail == nil)
            #expect(try fixture.command("outside-count")["count"] as? Int == 0)
        }
    }

    @Test @MainActor func selectionAndAuthorizationFenceLateResponses() async throws {
        try await withGraph { fixture, sidebar, transport in
            let graph = sidebar.graph
            let alpha = "/v1/plugins/graph/projects/alpha-project/nodes"
            await transport.arm(alpha)
            graph.selectProject("alpha-project")
            try await transport.waitForHeld()
            graph.selectProject("beta-project"); try await waitForGraphLoad(graph)
            await transport.release()
            // The late alpha response lands now; it must have changed nothing once its load has settled.
            try await BoundedWait.until("the graph to go idle") { await graph.waitForIdle() }
            #expect(graph.projectID == "beta-project" && graph.nodes.count == 2)
            let item = try await selectArtifact(graph)
            let detailPath = alpha + "/build/attempts/1/evidence/" + item.id
            await transport.arm(detailPath)
            graph.selectEvidence(item.id)
            try await transport.waitForHeld()
            try fixture.command("revoke")
            await graph.checkAccess()
            #expect(!graph.authorized && graph.projects.isEmpty && graph.nodes.isEmpty && graph.detail == nil)
            await transport.release()
            try await BoundedWait.until("the graph to go idle") { await graph.waitForIdle() }
            #expect(graph.detail == nil && graph.error == .forbidden)
            try fixture.command("grant")
            await graph.checkAccess(); try await waitForGraphLoad(graph)
            #expect(graph.authorized && graph.projectID == nil && graph.projects.count == 2)
        }
    }

    @Test @MainActor func panelUpdateRefreshesNodesWithoutResettingSelection() async throws {
        try await withGraph { fixture, sidebar, _ in
            let graph = sidebar.graph
            let item = try await selectArtifact(graph)
            graph.selectEvidence(item.id); try await waitForGraphLoad(graph)
            let detail = try #require(graph.detail)
            try fixture.command("second")
            graph.panelUpdated(); try await waitForGraphLoad(graph)

            #expect(graph.nodes.first { $0.id == "build" }?.latest_attempt == 2)
            #expect(graph.projectID == "alpha-project" && graph.nodeID == "build")
            #expect(graph.attempt == 1 && graph.evidenceID == item.id && graph.detail == detail)
        }
    }

    @Test @MainActor func attemptChangeDiscardsLateEvidence() async throws {
        try await withGraph { fixture, sidebar, transport in
            let graph = sidebar.graph
            try fixture.command("second")
            graph.selectProject("alpha-project"); try await waitForGraphLoad(graph)
            graph.selectNode("build"); try await waitForGraphLoad(graph)
            #expect(graph.attempt == 2)
            let oldPath = "/v1/plugins/graph/projects/alpha-project/nodes/build/attempts/1/evidence"
            await transport.arm(oldPath)
            graph.selectAttempt(1)
            try await transport.waitForHeld()
            graph.selectAttempt(2)
            #expect(graph.evidence.isEmpty && graph.detail == nil)
            try await waitForGraphLoad(graph)
            let expected = graph.evidence
            #expect(!expected.isEmpty && graph.attempt == 2)
            await transport.release()
            try await BoundedWait.until("the graph to go idle") { await graph.waitForIdle() }
            #expect(graph.attempt == 2 && graph.evidence == expected)
        }
    }

    @Test @MainActor func expiredCursorReloadsFullDirectory() async throws {
        try await withGraph { fixture, sidebar, transport in
            let graph = sidebar.graph
            let path = "/v1/plugins/graph/projects/alpha-project/nodes"
            await transport.arm(path)
            graph.selectProject("alpha-project")
            try await transport.waitForHeld()
            try fixture.command("review")
            await transport.release()
            try await waitForGraphLoad(graph)
            let rows = try #require(fixture.command("directory")["items"])
            let expected = try JSONDecoder().decode([GraphNode].self, from: JSONSerialization.data(withJSONObject: rows))
            #expect(graph.nodes == expected && graph.nodes.count > 50)
            #expect(graph.error == nil)
            #expect(await transport.reads[path, default: 0] >= 4)
        }
    }

    @Test func explicitErrorsAreDistinct() {
        let codes = ["EVIDENCE_NOT_FOUND", "EVIDENCE_CHANGED", "EVIDENCE_OUTSIDE_PROJECT",
                     "GRAPH_BINDING_MISMATCH", "GRAPH_SNAPSHOT_CHANGED", "GRAPH_SOURCE_UNAVAILABLE", "CURSOR_EXPIRED"]
        let states = codes.compactMap(GraphPanelError.init(rawValue:))
        #expect(states.count == 7)
        #expect(Set(states.map(\.message)).count == 7)
    }

    // The suite's own helper is under test here: its wait for a hold is what a test hangs on when the
    // armed request fails instead of being held, so every way out of that wait is pinned.

    @Test func heldWaitIsToldWhenTheArmedRequestFails() async throws {
        let transport = GraphTransport(local: RefusingTransport())
        let path = "/v1/plugins/graph/projects/alpha-project/nodes"
        await transport.arm(path)
        // The wait comes first and parks, as it does in the tests that arm a request.
        let parked = TestLatch()
        let waiter = Task { try await transport.waitForHeld(parked: parked) }
        defer { waiter.cancel() }
        try await parked.wait()
        await #expect(throws: RefusingTransport.Refused.self) {
            try await transport.data(for: URLRequest(url: URL(string: "http://127.0.0.1:1" + path)!))
        }
        await #expect(throws: GraphTransport.HeldRequestFailure.self) {
            try await BoundedWait.until("the failed hold to return", limit: .seconds(5)) { try await waiter.value }
        }
        // The failure stays known until the next arm, so a wait that comes later is told at once too.
        await #expect(throws: GraphTransport.HeldRequestFailure.self) { try await transport.waitForHeld() }
        // Arming again starts clean: the failed request was never held.
        await transport.arm("/v1/plugins/graph/projects/beta-project/nodes")
        #expect(await transport.held == false)
        await #expect(throws: BoundedWait.TimedOut.self) { try await transport.waitForHeld(limit: .milliseconds(100)) }
    }

    @Test func heldWaitEndsAtItsDeadline() async throws {
        let transport = GraphTransport(local: RefusingTransport())
        await transport.arm("/v1/plugins/graph/projects/alpha-project/nodes")
        await #expect(throws: BoundedWait.TimedOut.self) { try await transport.waitForHeld(limit: .milliseconds(100)) }
        #expect(await transport.parkedHeldWaits == 0)
    }

    @Test func heldWaitEndsWhenItsCallerIsCancelled() async throws {
        let transport = GraphTransport(local: RefusingTransport())
        await transport.arm("/v1/plugins/graph/projects/alpha-project/nodes")
        let parked = TestLatch()
        let waiter = Task { try await transport.waitForHeld(parked: parked) }
        defer { waiter.cancel() }
        try await parked.wait()
        waiter.cancel()
        await #expect(throws: CancellationError.self) {
            try await BoundedWait.until("the cancelled hold to return", limit: .seconds(5)) { try await waiter.value }
        }
        #expect(await transport.parkedHeldWaits == 0)
    }

    /// The same failure through the shipped panel: the armed read fails at the transport, the panel shows
    /// the failure, and the test's wait for the hold ends with what happened instead of staying open.
    @Test(.timeLimit(.minutes(1))) @MainActor func failedArmedReadEndsTheWaitAndShowsInThePanel() async throws {
        let path = "/v1/plugins/graph/projects/alpha-project/nodes"
        try await withGraph(GraphTransport(local: ArmedReadFails(path: path))) { _, sidebar, transport in
            let graph = sidebar.graph
            await transport.arm(path)
            graph.selectProject("alpha-project")
            await #expect(throws: GraphTransport.HeldRequestFailure.self) { try await transport.waitForHeld() }
            try await BoundedWait.until("the graph to go idle") { await graph.waitForIdle() }
            #expect(graph.error == .unavailable && graph.nodes.isEmpty && graph.loading == false)
            #expect(await transport.held == false)
        }
    }
}

/// Stands in for the loopback service of a fixture that is gone: every request fails at once.
private struct RefusingTransport: APITransport {
    struct Refused: Error {}
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) { throw Refused() }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw Refused() }
}

/// The loopback transport, except that the request armed by the test fails before it reaches the service.
private struct ArmedReadFails: APITransport {
    let path: String
    private let local = APILocalTransport()
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        if request.url?.path == path { throw URLError(.cannotConnectToHost) }
        return try await local.data(for: request)
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { try await local.socket(for: request) }
}
