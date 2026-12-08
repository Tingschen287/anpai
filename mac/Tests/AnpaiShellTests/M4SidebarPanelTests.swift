import Darwin
import Foundation
import Testing
@testable import AnpaiShell

// The helper only configures the existing isolated M3 driver. It never launches
// an App, reads ambient credentials, or writes to the product database directly.
private let panelDriver = #"""
import json, signal, sys

cleaning = False
def request_shutdown(signum, frame):
    if not cleaning:
        raise SystemExit(1)
signal.signal(signal.SIGTERM, request_shutdown)

from pathlib import Path
repo, root = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(repo / 'tests/acceptance/m3'))
import support

case = None
try:
    cfg = support.driver.configure(root, 'm4')
    case = support.Case()
    case.root, case.timeout, case.cfg = root, 30, cfg
    case.base = cfg['base_url']
    case.control('launch_service')
    descriptors = [
        {'id': k, 'kind': kind, 'title': kind + ' fixture', 'slot': 'right'}
        for k, kind in [('list', 'list'), ('tree', 'tree'), ('table', 'table'),
                        ('kv', 'kv'), ('shared', 'markdown'), ('buttons', 'buttons')]
    ]
    by_id = {p['id']: p for p in descriptors}
    case.plugin([
        {'id': 'panel_a', 'permissions': ['panels.update'], 'manifest': {'panels': descriptors}},
        {'id': 'panel_b', 'permissions': ['panels.update'], 'manifest': {'panels': [by_id['shared']]}},
    ])
    case.enable('panel_a')
    case.enable('panel_b')
    print(json.dumps({'base': cfg['base_url'], 'token_file': cfg['token_file']}), flush=True)
    for rid, line in enumerate(sys.stdin, start=6000):
        try:
            request = json.loads(line)
            if request.get('command') == 'disable':
                info = case.http('GET', '/v1/plugins/' + request['plugin'])
                case.http('PATCH', '/v1/plugins/' + request['plugin'], {'enabled': False, 'grants': []},
                          200, {'If-Match': '"%d"' % info['revision']})
                print(json.dumps({'ok': True}), flush=True)
                continue
            panel = {**by_id[request['panel']], 'data': request['data']}
            rpc = {'id': rid, 'method': 'panel.update', 'params': panel}
            case.m3('f1', action='kick', id=request['plugin'], patch={'emits': [rpc]})
            def receipt():
                return next((r for r in case.m3('f1', action='audit', id=request['plugin'])['items']
                             if r.get('id') == rid and r.get('event') in ('ok', 'err')), None)
            result = case.wait(receipt, 'panel.update receipt')
            if result.get('event') != 'ok' or not result.get('accepted'):
                raise RuntimeError('panel.update was rejected')
            print(json.dumps({'ok': True}), flush=True)
        except Exception as error:
            print(json.dumps({'error': type(error).__name__}), flush=True)
except Exception as error:
    print(json.dumps({'error': type(error).__name__}), flush=True)
    raise
finally:
    cleaning = True
    if case is not None:
        case.control('cleanup')
"""#

private enum PanelFixtureError: Error, Equatable {
    case invalidReply, helperFailed, timedOut
    case cleanupTimedOut(pid: Int32)
    case readTimedOut(bytesRead: Int, helperIsRunning: Bool)
}

private struct PanelCleanupLimits {
    let graceful: DispatchTimeInterval
    let terminate: DispatchTimeInterval
    static let normal = Self(graceful: .seconds(35), terminate: .seconds(35))
    static let testing = Self(graceful: .milliseconds(50), terminate: .milliseconds(50))
}

private final class PanelFixture {
    let root: URL
    let baseURL: URL
    let tokenFile: URL
    private let process: Process
    private let input: FileHandle
    private let output: FileHandle
    private let exited: DispatchSemaphore
    private let cleanupLimits: PanelCleanupLimits
    private var cleanupAttempted = false
    private var cleanupFailure: (any Error)?
    private let commandReady: ((Int32, Int32) throws -> Bool)?

    init(driver: String = panelDriver,
         startupReady: ((Int32, Int32) throws -> Bool)? = nil,
         commandReady: ((Int32, Int32) throws -> Bool)? = nil,
         onLaunch: ((Process) -> Void)? = nil,
         cleanupLimits: PanelCleanupLimits = .normal) throws {
        self.commandReady = commandReady
        self.cleanupLimits = cleanupLimits
        let env = ProcessInfo.processInfo.environment
        let repo = env["ANPAI_M4_PRODUCT_ROOT"].map { URL(fileURLWithPath: $0) }
            ?? URL(fileURLWithPath: #filePath).deletingLastPathComponent()
                .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let parent = try TestScratch.directory(
            fallback: URL(fileURLWithPath: "/private/tmp", isDirectory: true),
            preferred: env["ANPAI_M4_FIXTURE_ROOT"].map { URL(fileURLWithPath: $0) })
        // Leave enough room for the nested AF_UNIX plugin sockets on macOS.
        let count = env["ANPAI_TEST_TMP_ROOT"] == nil ? 16 : 12
        let identifier = UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(count)
        let root = parent.appendingPathComponent("p-\(identifier)", isDirectory: true)
        try FileManager.default.createDirectory(at: root, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        self.root = root
        let guards = root.appendingPathComponent("guard", isDirectory: true)
        try FileManager.default.createDirectory(at: guards, withIntermediateDirectories: true)
        for name in ["claude", "codex", "grok", "kimi", "opencode", "acp", "gemini", "qwen"] {
            let path = guards.appendingPathComponent(name)
            try Data("#!/bin/sh\nexit 99\n".utf8).write(to: path)
            try FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: path.path)
        }
        let projectPython = repo.appendingPathComponent(".venv-dev/bin/python").path
        let preferredPython = FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".local/bin/python3.12").path
        let python = env["ANPAI_M4_PYTHON"] ?? env["ANPAI_CONTRACT_PYTHON"]
            ?? (FileManager.default.isExecutableFile(atPath: projectPython) ? projectPython
                : FileManager.default.isExecutableFile(atPath: preferredPython) ? preferredPython : "/usr/bin/python3")
        let process = Process(), stdin = Pipe(), stdout = Pipe()
        let exited = DispatchSemaphore(value: 0)
        self.process = process; self.input = stdin.fileHandleForWriting; self.output = stdout.fileHandleForReading
        self.exited = exited
        process.terminationHandler = { _ in exited.signal() }
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-B", "-c", driver, repo.path, root.path]
        process.currentDirectoryURL = repo
        process.environment = ["PATH": guards.path + ":/usr/bin:/bin:/usr/sbin:/sbin", "HOME": root.path,
                               "TMPDIR": root.path, "LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1"]
        if let selected = env["ANPAI_TEST_TMP_ROOT"] { process.environment?["ANPAI_TEST_TMP_ROOT"] = selected }
        process.standardInput = stdin; process.standardOutput = stdout; process.standardError = FileHandle.nullDevice
        try process.run()
        onLaunch?(process)
        do {
            let response = try Self.read(output, process: process, waitForReadable: startupReady)
            guard let base = response["base"] as? String, let url = URL(string: base),
                  let token = response["token_file"] as? String else { throw PanelFixtureError.invalidReply }
            baseURL = url; tokenFile = URL(fileURLWithPath: token)
        } catch {
            let original = error
            do { try Self.closeAndReap(process, input: input, exited: exited, limits: cleanupLimits) }
            catch { Issue.record("Panel fixture cleanup failed: \(error)") }
            if !process.isRunning { try? FileManager.default.removeItem(at: root) }
            throw original
        }
    }

    func emit(_ plugin: String, _ panel: String, _ data: [String: Any]) throws {
        try send(["plugin": plugin, "panel": panel, "data": data])
    }

    func disable(_ plugin: String) throws {
        try send(["command": "disable", "plugin": plugin])
    }

    private func send(_ object: [String: Any]) throws {
        var message = try JSONSerialization.data(withJSONObject: object)
        message.append(0x0A)
        try input.write(contentsOf: message)
        guard try Self.read(output, process: process, waitForReadable: commandReady)["ok"] as? Bool == true else { throw PanelFixtureError.helperFailed }
    }

    func stop(requireSuccess: Bool = true) throws {
        if !cleanupAttempted {
            cleanupAttempted = true
            do {
                try Self.closeAndReap(process, input: input, exited: exited, limits: cleanupLimits)
                try FileManager.default.removeItem(at: root)
            } catch {
                cleanupFailure = error
                throw error
            }
        }
        if let cleanupFailure { throw cleanupFailure }
        if requireSuccess && process.terminationStatus != 0 { throw PanelFixtureError.helperFailed }
    }

    // Only this fixture's child is signalled. Every stage has its own bound.
    private static func closeAndReap(_ process: Process, input: FileHandle,
                                     exited: DispatchSemaphore, limits: PanelCleanupLimits) throws {
        do { try input.close() }
        catch { Issue.record("Panel fixture input close failed: \(error)") }
        if exited.wait(timeout: .now() + limits.graceful) == .success { return }
        if !process.isRunning { return }
        process.terminate()
        if exited.wait(timeout: .now() + limits.terminate) == .success { return }
        if !process.isRunning { return }
        throw PanelFixtureError.cleanupTimedOut(pid: process.processIdentifier)
    }

    // The deadline is only a hang guard; a ready reply is consumed immediately.
    static func read(_ handle: FileHandle, process: Process,
                     waitForReadable: ((Int32, Int32) throws -> Bool)? = nil) throws -> [String: Any] {
        var bytes = Data()
        let deadline = DispatchTime.now().uptimeNanoseconds + 300_000_000_000
        while true {
            let now = DispatchTime.now().uptimeNanoseconds
            guard now < deadline else {
                throw PanelFixtureError.readTimedOut(bytesRead: bytes.count, helperIsRunning: process.isRunning)
            }
            let remaining = Int32((deadline - now + 999_999) / 1_000_000)
            let ready: Bool
            if let waitForReadable {
                ready = try waitForReadable(handle.fileDescriptor, remaining)
            } else {
                var descriptor = pollfd(fd: handle.fileDescriptor, events: Int16(POLLIN), revents: 0)
                let result = Darwin.poll(&descriptor, 1, remaining)
                if result < 0 {
                    let code = errno
                    if code == EINTR { continue }
                    throw POSIXError(POSIXErrorCode(rawValue: code) ?? .EIO)
                }
                ready = result > 0
            }
            guard ready else {
                throw PanelFixtureError.readTimedOut(bytesRead: bytes.count, helperIsRunning: process.isRunning)
            }
            guard let byte = try handle.read(upToCount: 1), !byte.isEmpty else { break }
            if byte[0] == 0x0A { break }
            bytes.append(byte)
            guard bytes.count < 4096 else { throw PanelFixtureError.invalidReply }
        }
        guard let object = try JSONSerialization.jsonObject(with: bytes) as? [String: Any] else {
            throw PanelFixtureError.invalidReply
        }
        return object
    }
}

private actor PanelFrameAudit {
    private var seen: [PanelKey: Int] = [:]
    private var heldKey: PanelKey?
    private var waiting: [CheckedContinuation<Void, Never>] = []
    private var held: [PanelKey: Int] = [:]

    func hold(_ key: PanelKey) { heldKey = key }
    func release() {
        heldKey = nil
        let continuations = waiting; waiting.removeAll()
        continuations.forEach { $0.resume() }
    }
    func record(_ bytes: Data) async {
        guard let frame = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
              frame["type"] as? String == "panel.updated", let data = frame["data"] as? [String: Any],
              let plugin = data["plugin_id"] as? String, let panel = data["panel"] as? [String: Any],
              let id = panel["id"] as? String else { return }
        let key = PanelKey(pluginID: plugin, panelID: id)
        if key == heldKey {
            held[key, default: 0] += 1
            await withCheckedContinuation { waiting.append($0) }
        }
        seen[key, default: 0] += 1
    }
    func count(_ key: PanelKey) -> Int { seen[key, default: 0] }
    func heldCount(_ key: PanelKey) -> Int { held[key, default: 0] }
}

private struct ObservedPanelSocket: APIEventSocket {
    let inner: any APIEventSocket
    let audit: PanelFrameAudit
    func receive() async throws -> Data {
        let bytes = try await inner.receive()
        await audit.record(bytes)
        return bytes
    }
    func close() { inner.close() }
}

// The production transport still performs every HTTP request and WebSocket
// handshake. The wrapper can close a real connection at a deterministic point.
private actor PanelLiveTransport: APITransport {
    let local = APILocalTransport()
    let audit = PanelFrameAudit()
    private var current: (any APIEventSocket)?
    private var paused = false
    private var waiting: [CheckedContinuation<Void, Never>] = []
    private var heldPath: String?
    private var heldRead: CheckedContinuation<Void, Never>?
    private(set) var connections = 0
    private(set) var blockedConnections = 0
    private(set) var panelReads = 0
    private(set) var directoryReads = 0
    private(set) var heldReads = 0

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        if request.url?.path.contains("/panels/") == true { panelReads += 1 }
        if request.url?.path == "/v1/plugins" { directoryReads += 1 }
        let response = try await local.data(for: request)
        if request.url?.path == heldPath {
            heldPath = nil; heldReads += 1
            await withCheckedContinuation { heldRead = $0 }
        }
        return response
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        while paused {
            blockedConnections += 1
            await withCheckedContinuation { waiting.append($0) }
            try Task.checkCancellation()
        }
        let socket = try await local.socket(for: request)
        current = socket; connections += 1
        return ObservedPanelSocket(inner: socket, audit: audit)
    }
    func disconnect() { paused = true; current?.close(); current = nil }
    func holdPanelRead(_ path: String) { heldPath = path }
    func releasePanelRead() { heldPath = nil; heldRead?.resume(); heldRead = nil }
    func resume() {
        paused = false
        let continuations = waiting; waiting.removeAll()
        continuations.forEach { $0.resume() }
    }
}

@MainActor
private func until(_ condition: () async -> Bool) async throws {
    for _ in 0..<500 {
        if await condition() { return }
        try await Task.sleep(for: .milliseconds(20))
    }
    throw PanelFixtureError.timedOut
}

@MainActor
private func withPanelFixture(_ body: (PanelFixture, SidebarPanelStore, PanelLiveTransport) async throws -> Void) async throws {
    let fixture = try PanelFixture()
    let transport = PanelLiveTransport()
    let client: APIClient
    do {
        client = try APIClient(baseURL: fixture.baseURL, tokenFile: fixture.tokenFile, transport: transport)
    } catch {
        let original = error
        do { try fixture.stop(requireSuccess: false) }
        catch { Issue.record("Panel fixture cleanup failed: \(error)") }
        throw original
    }
    let store = SidebarPanelStore(client: client)
    let stream = Task { await store.run() }
    do {
        try await until { await transport.connections > 0 && !store.loading }
        try await body(fixture, store, transport)
        await transport.audit.release()
        await transport.releasePanelRead()
        await transport.resume()
        stream.cancel(); await stream.value
        try fixture.stop()
    } catch {
        await transport.audit.release()
        await transport.releasePanelRead()
        await transport.resume()
        stream.cancel(); await stream.value
        let original = error
        do { try fixture.stop(requireSuccess: false) }
        catch { Issue.record("Panel fixture cleanup failed: \(error)") }
        throw original
    }
}

@MainActor
private func markdown(_ store: SidebarPanelStore, _ plugin: String) -> String? {
    guard let panel = store.panels.first(where: { $0.id == PanelKey(pluginID: plugin, panelID: "shared") }),
          case .markdown(let value) = panel.content else { return nil }
    return value
}

private func decodedPanel(_ kind: String, _ data: [String: Any], title: String = "Panel",
                          slot: String = "right", plugin: String = "fixture") throws -> PluginPanel {
    let json: [String: Any] = ["plugin_id": plugin, "panel": ["id": "panel", "title": title,
                               "slot": slot, "kind": kind, "data": data]]
    let update = try JSONDecoder().decode(AnpaiAPI.PanelUpdate.self,
                                          from: JSONSerialization.data(withJSONObject: json))
    return try PluginPanel(update: update)
}

// The fake helper waits on its own FIFO, so the test can release it without sending a signal.
private final class PanelChildProbe: @unchecked Sendable {
    private let lock = NSLock()
    private var process: Process?
    let launched = TestLatch()
    let ready = TestLatch()
    let exited = TestLatch()
    func record(_ child: Process) {
        let previous = child.terminationHandler
        child.terminationHandler = { [weak self] process in previous?(process); self?.exited.open() }
        lock.withLock { process = child }
        launched.open()
    }
    var pid: Int32? { lock.withLock { process?.processIdentifier } }
    var isRunning: Bool { lock.withLock { process?.isRunning ?? false } }
    var exitedNormally: Bool {
        lock.withLock {
            guard let process, !process.isRunning else { return false }
            return process.terminationReason == .exit && process.terminationStatus == 0
        }
    }
    func release() -> Bool {
        let child = lock.withLock { process }
        guard let root = child?.arguments?.last else { return false }
        let path = root + "/release"
        // Keep a read end open too, so an exiting child cannot cause SIGPIPE here.
        let fd = Darwin.open(path, O_RDWR | O_NONBLOCK)
        guard fd >= 0 else { return false }
        defer { Darwin.close(fd) }
        var byte: UInt8 = 1
        return Darwin.write(fd, &byte, 1) == 1
    }
    func removeRoot() throws {
        let child = lock.withLock { process }
        if let root = child?.arguments?.last, !isRunning { try FileManager.default.removeItem(atPath: root) }
    }
}

private final class PanelIssueCapture: @unchecked Sendable {
    private let lock = NSLock()
    private var values: [String] = []
    func add(_ value: String) { lock.withLock { values.append(value) } }
    var messages: [String] { lock.withLock { values } }
}
private enum PanelIssueScope {
    @TaskLocal static var capture: PanelIssueCapture?
}

private func checkStuckPanelChild(initialReply: Bool, capture: PanelIssueCapture) async throws {
    let probe = PanelChildProbe()
    let script = initialReply ? #"""
import os, signal, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
fifo = sys.argv[2] + '/release'
os.mkfifo(fifo, 0o600)
gate = os.open(fifo, os.O_RDWR)
print('x', end='', flush=True)
os.read(gate, 1)
os.close(gate)
"""# : #"""
import json, os, signal, sys
signal.signal(signal.SIGTERM, signal.SIG_IGN)
fifo = sys.argv[2] + '/release'
os.mkfifo(fifo, 0o600)
gate = os.open(fifo, os.O_RDWR)
print(json.dumps({'base': 'http://127.0.0.1', 'token_file': sys.argv[2] + '/synthetic'}), flush=True)
os.read(gate, 1)
os.close(gate)
"""#
    let operation = Task { () -> PanelFixtureError? in
        var firstRead = true
        let startup: ((Int32, Int32) throws -> Bool)? = initialReply ? { fd, _ in
            guard firstRead else { return false }
            firstRead = false
            var descriptor = pollfd(fd: fd, events: Int16(POLLIN), revents: 0)
            let ready = Darwin.poll(&descriptor, 1, 10_000) > 0
            if ready { probe.ready.open() }
            return ready
        } : nil
        do {
            let fixture = try PanelFixture(driver: script, startupReady: startup,
                commandReady: initialReply ? nil : { _, _ in probe.ready.open(); return false },
                onLaunch: { probe.record($0) }, cleanupLimits: .testing)
            do { try fixture.emit("fixture", "fixture", [:]) }
            catch {
                let original = error
                do { try fixture.stop(requireSuccess: false) }
                catch { Issue.record("Panel fixture cleanup failed: \(error)") }
                throw original
            }
            try? fixture.stop()
            return nil
        } catch { return error as? PanelFixtureError }
    }
    defer {
        let released = probe.release()
        if !released && probe.isRunning { Issue.record("Panel test helper still running, pid: \(probe.pid ?? 0)") }
        operation.cancel()
    }
    try await probe.launched.wait()
    try await probe.ready.wait()
    var returnedBeforeFallback = true
    do {
        // The inner two cleanup stages total 100 ms; this guard leaves ample scheduling room.
        try await BoundedWait.until("fixture read failure to return", limit: .seconds(10)) { _ = await operation.value }
    } catch is BoundedWait.TimedOut {
        returnedBeforeFallback = false
        _ = probe.release()
    }
    try await BoundedWait.until("fixture error to return", limit: .seconds(10)) { _ = await operation.value }
    #expect(returnedBeforeFallback)
    #expect(await operation.value == .readTimedOut(bytesRead: initialReply ? 1 : 0, helperIsRunning: true))
    let pid = try #require(probe.pid)
    #expect(probe.isRunning)
    #expect(capture.messages.count == 1)
    #expect(capture.messages.first?.contains("pid: \(pid)") == true)
    let released = probe.release()
    #expect(released)
    if released { try await probe.exited.wait(limit: .seconds(10)) }
    #expect(!probe.isRunning)
    #expect(probe.exitedNormally)
    try probe.removeRoot()
}

@Suite(.serialized)
struct M4SidebarPanelTests {
    @Test(.compactMapIssues { issue in
        guard let capture = PanelIssueScope.capture,
              let message = issue.comments.first(where: { $0.rawValue.hasPrefix("Panel fixture cleanup failed:") && $0.rawValue.contains("cleanupTimedOut") })
        else { return issue }
        capture.add(message.rawValue)
        return nil
    })
    func stuckHelperDuringStartupReportsErrorAndIsReaped() async throws {
        let capture = PanelIssueCapture()
        try await PanelIssueScope.$capture.withValue(capture) {
            try await checkStuckPanelChild(initialReply: true, capture: capture)
        }
    }

    @Test(.compactMapIssues { issue in
        guard let capture = PanelIssueScope.capture,
              let message = issue.comments.first(where: { $0.rawValue.hasPrefix("Panel fixture cleanup failed:") && $0.rawValue.contains("cleanupTimedOut") })
        else { return issue }
        capture.add(message.rawValue)
        return nil
    })
    func stuckHelperDuringCommandReportsErrorAndIsReaped() async throws {
        let capture = PanelIssueCapture()
        try await PanelIssueScope.$capture.withValue(capture) {
            try await checkStuckPanelChild(initialReply: false, capture: capture)
        }
    }

    @Test func fixtureReadReportsPartialBytesAndHelperState() throws {
        let pipe = Pipe()
        defer { try? pipe.fileHandleForReading.close(); try? pipe.fileHandleForWriting.close() }
        try pipe.fileHandleForWriting.write(contentsOf: Data("abc".utf8))
        var events = [true, true, true, false].makeIterator()
        #expect(throws: PanelFixtureError.readTimedOut(bytesRead: 3, helperIsRunning: false)) {
            try PanelFixture.read(pipe.fileHandleForReading, process: Process()) { _, _ in events.next()! }
        }
    }

    @Test func malformedPanelsAreRejected() throws {
        #expect(throws: PluginPanel.ParseError.self) { try decodedPanel("iframe", ["url": "https://example.invalid"]) }
        #expect(throws: PluginPanel.ParseError.self) { try decodedPanel("markdown", ["text": "safe"], slot: "left") }
        #expect(throws: PluginPanel.ParseError.self) { try decodedPanel("list", ["items": "not an array"]) }
        #expect(throws: PluginPanel.ParseError.self) { try decodedPanel("table", ["columns": ["Name"]]) }
        #expect(throws: PluginPanel.ParseError.self) { try decodedPanel("kv", ["entries": [["key": "x", "value": "y", "extra": "z"]]]) }
        #expect(throws: PluginPanel.ParseError.self) { try decodedPanel("buttons", ["buttons": [["id": "x", "title": "X"]]]) }
        #expect(throws: PluginPanel.ParseError.self) { try decodedPanel("markdown", ["text": "safe"], plugin: "../other") }
    }

    @Test func externalTextIsCleaned() throws {
        let panel = try decodedPanel("list", ["items": [["id": "a", "label": "One\u{1b}[31m token=synthetic-only"]]],
                                     title: "Title\u{202e} [redacted]")
        #expect(panel.title == "Title ［redacted］")
        #expect(panel.content == .list([.init(id: "a", label: "One [REDACTED]")]))
        let markdown = try decodedPanel("markdown", ["text": "<script>inert</script> [redacted]"])
        #expect(markdown.content == .markdown("<script>inert</script> ［redacted］"))
        let button = try decodedPanel("buttons", ["buttons": [["id": "open", "title": "password=synthetic-only", "action": "inspect"]]])
        #expect(button.content == .buttons([.init(id: "open", title: "[REDACTED]", action: "inspect")]))
    }

    @Test func treeCyclesAndOrphansStayFinite() {
        let nodes: [PluginPanel.TreeNode] = [
            .init(id: "root", label: "Root", parentID: nil),
            .init(id: "child", label: "Child", parentID: "root"),
            .init(id: "orphan", label: "Orphan", parentID: "missing"),
            .init(id: "a", label: "A", parentID: "b"),
            .init(id: "b", label: "B", parentID: "a"),
            .init(id: "a", label: "Duplicate", parentID: nil),
        ]
        let rows = PanelTreeRow.flatten(nodes)
        #expect(rows.count == nodes.count)
        #expect(Set(rows.map(\.index)) == Set(nodes.indices))
        #expect(rows.first(where: { $0.index == 0 })?.depth == 0)
        #expect(rows.first(where: { $0.index == 1 })?.depth == 1)
        #expect(rows.first(where: { $0.index == 2 })?.depth == 0)
    }

    @Test func longTextUsesOnePanelBudget() throws {
        let long = String(repeating: "x", count: 32_000)
        let panel = try decodedPanel("markdown", ["text": long], title: long)
        guard case .markdown(let text) = panel.content else { Issue.record("expected markdown"); return }
        #expect(panel.isTruncated)
        #expect(panel.title.unicodeScalars.count == PluginPanel.maxFieldScalars)
        #expect(text.unicodeScalars.count == PluginPanel.maxFieldScalars)
        #expect(panel.title.unicodeScalars.count + text.unicodeScalars.count <= PluginPanel.maxTextScalars)

        let items = (0..<10).map { ["id": "\($0)", "label": String(repeating: "a", count: 3_000)] }
        let list = try decodedPanel("list", ["items": items])
        guard case .list(let shown) = list.content else { Issue.record("expected list"); return }
        let visible = list.title.unicodeScalars.count + shown.reduce(0) { $0 + $1.label.unicodeScalars.count }
        #expect(list.isTruncated)
        #expect(visible == PluginPanel.maxTextScalars)
        #expect(shown.allSatisfy { $0.label.unicodeScalars.count <= PluginPanel.maxFieldScalars })

        let boundary = String(repeating: "a", count: PluginPanel.maxFieldScalars - 6) + " token=synthetic-only"
        let redacted = try decodedPanel("markdown", ["text": boundary])
        guard case .markdown(let safe) = redacted.content else { Issue.record("expected markdown"); return }
        #expect(redacted.isTruncated)
        #expect(!safe.contains("synthetic"))
        let exact = try decodedPanel("markdown", ["text": String(repeating: "a", count: PluginPanel.maxFieldScalars)])
        #expect(!exact.isTruncated)
    }

    @Test func cleaningPrecedesTextTruncation() throws {
        let payload = String(repeating: "x", count: 5_000)
        for terminator in ["\u{07}", "\u{1b}\\"] {
            let control = "\u{1b}]0;" + payload + terminator
            let panel = try decodedPanel("markdown", ["text": "before" + control + "after"])
            #expect(panel.content == .markdown("beforeafter"))

            let prefix = String(repeating: "v", count: PluginPanel.maxFieldScalars - 4)
            let crossed = try decodedPanel("markdown", ["text": prefix + control + "end"])
            #expect(crossed.content == .markdown(prefix + "end"))
        }
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("markdown", ["text": "before\u{1b}]0;" + payload])
        }
        // Repeated openers used to make the shared cleaner's regex quadratic.
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("markdown", ["text": String(repeating: "\u{1b}]", count: 8_192)])
        }
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("list", ["items": [["id": "i", "label": "ok"]]], title: "before\u{1b}]0;" + payload)
        }
    }

    @Test func entriesAndTableCellsAreBounded() throws {
        let count = PluginPanel.maxEntries
        let items = (0...count).map { ["id": "\($0)", "label": "Row \($0)"] }
        let exact = try decodedPanel("list", ["items": Array(items.prefix(count))])
        #expect(!exact.isTruncated)
        let list = try decodedPanel("list", ["items": items])
        guard case .list(let shown) = list.content else { Issue.record("expected list"); return }
        #expect(list.isTruncated && shown.count == count)
        #expect(shown.first?.label == "Row 0" && shown.last?.label == "Row \(count - 1)")

        let nodes = (0...count).map { ["id": "\($0)", "label": "Node", "parent_id": NSNull()] as [String: Any] }
        let tree = try decodedPanel("tree", ["nodes": nodes])
        guard case .tree(let shownNodes) = tree.content else { Issue.record("expected tree"); return }
        #expect(tree.isTruncated && shownNodes.count == count)

        let entries = (0...count).map { ["key": "K\($0)", "value": "V"] }
        let kv = try decodedPanel("kv", ["entries": entries])
        guard case .kv(let shownEntries) = kv.content else { Issue.record("expected kv"); return }
        #expect(kv.isTruncated && shownEntries.count == count)

        let buttons = (0...count).map { ["id": "\($0)", "title": "Open", "action": "inspect"] }
        let buttonPanel = try decodedPanel("buttons", ["buttons": buttons])
        guard case .buttons(let shownButtons) = buttonPanel.content else { Issue.record("expected buttons"); return }
        #expect(buttonPanel.isTruncated && shownButtons.count == count)

        let table = try decodedPanel("table", ["columns": ["A"], "rows": [Array(repeating: "x", count: count + 20), ["y"]]])
        guard case .table(let columns, let rows) = table.content else { Issue.record("expected table"); return }
        #expect(table.isTruncated)
        #expect(columns.count + rows.count + rows.reduce(0) { $0 + $1.count } <= count)
        #expect(rows.first?.count == count - 2)
    }

    @Test func invalidEntriesBeyondDisplayBudgetRejectPanel() throws {
        let count = PluginPanel.maxEntries
        let items = (0..<count).map { ["id": "\($0)", "label": "ok"] }
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("list", ["items": items + [["id": "missing-label"]]])
        }
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("list", ["items": items + [["id": "wrong-type", "label": 1] as [String: Any]]])
        }
        let hiddenControl = try decodedPanel("list", ["items": items + [["id": "hidden", "label": "\u{1b}]open"]]])
        guard case .list(let shown) = hiddenControl.content else { Issue.record("expected list"); return }
        #expect(hiddenControl.isTruncated && shown.count == count)

        let nodes: [[String: Any]] = (0..<count).map { ["id": "\($0)", "label": "ok", "parent_id": NSNull()] }
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("tree", ["nodes": nodes + [["id": "bad", "label": "ok", "parent_id": 1]]])
        }

        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("table", ["columns": Array(repeating: "ok", count: count) + [1] as [Any], "rows": []])
        }
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("table", ["columns": ["ok"], "rows": Array(repeating: ["ok"], count: count) + [[1]] as [[Any]]])
        }
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("table", ["columns": ["ok"], "rows": [Array(repeating: "ok", count: count) + [1] as [Any]]])
        }

        let entries = Array(repeating: ["key": "k", "value": "v"], count: count)
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("kv", ["entries": entries + [["key": "missing-value"]]])
        }
        let buttons = Array(repeating: ["id": "i", "title": "t", "action": "a"], count: count)
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("buttons", ["buttons": buttons + [["id": "i", "title": "t", "action": 1] as [String: Any]]])
        }
    }

    @Test func oversizedInputRejectsWholePanel() throws {
        let metadataBytes = ["fixture", "panel", "Panel", "right", "markdown", "text"]
            .reduce(0) { $0 + $1.utf8.count }
        let maxTextBytes = PluginPanel.maxInputBytes - metadataBytes
        let atLimit = try decodedPanel("markdown", ["text": String(repeating: "x", count: maxTextBytes)])
        #expect(atLimit.content == .markdown(String(repeating: "x", count: PluginPanel.maxFieldScalars)))
        #expect(atLimit.isTruncated)
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("markdown", ["text": String(repeating: "x", count: maxTextBytes + 1)])
        }
        #expect(throws: PluginPanel.ParseError.invalidData) {
            try decodedPanel("markdown", ["text": String(repeating: "界", count: maxTextBytes / 3 + 1)])
        }

        var items = Array(repeating: ["id": "i", "label": "ok"], count: PluginPanel.maxEntries)
        items.append(["id": "hidden", "label": String(repeating: "x", count: PluginPanel.maxInputBytes)])
        #expect(throws: PluginPanel.ParseError.invalidData) { try decodedPanel("list", ["items": items]) }
        // Each item contributes an object and two string values, even when hidden.
        let manyItems = Array(repeating: ["id": "i", "label": "ok"], count: PluginPanel.maxInputValues / 3 + 1)
        #expect(throws: PluginPanel.ParseError.invalidData) { try decodedPanel("list", ["items": manyItems]) }
    }

    @Test func repeatedIDsExpandChildrenOnlyOnce() {
        let nodes = (0..<4_000).map { index in
            PluginPanel.TreeNode(id: "same", label: "Node", parentID: index == 0 ? nil : "same")
        }
        let rows = PanelTreeRow.flatten(nodes)
        #expect(rows.count == nodes.count)
        #expect(Set(rows.map(\.index)).count == nodes.count)
        #expect(rows.first?.depth == 0)
        #expect(rows.dropFirst().allSatisfy { $0.depth == 1 })
    }

    @MainActor @Test func sixKinds() async throws {
        try await withPanelFixture { fixture, store, transport in
            let key = PanelKey(pluginID: "panel_a", panelID: "shared")
            try fixture.emit("panel_a", "shared", ["text": "# Heading\nPlain text"])
            try await until { await transport.audit.count(key) > 0 && markdown(store, "panel_a") != nil }
            try fixture.emit("panel_a", "list", ["items": [["id": "one", "label": "First"],
                ["id": "two", "label": "Second\u{1b}[31m password=synthetic-only"]]])
            try fixture.emit("panel_a", "tree", ["nodes": [["id": "root", "label": "Root", "parent_id": NSNull()],
                ["id": "child", "label": "Child", "parent_id": "root"]]])
            try fixture.emit("panel_a", "table", ["columns": ["Name", "State"],
                "rows": [["One", "Ready"], ["Two", "Done"]]])
            try fixture.emit("panel_a", "kv", ["entries": [["key": "Owner", "value": "Local"],
                ["key": "Mode", "value": "Ready"]]])
            try fixture.emit("panel_a", "buttons", ["buttons": [["id": "open", "title": "Open", "action": "inspect"]]])
            try fixture.emit("panel_b", "shared", ["text": "Other plugin"])
            try await until { store.panels.count == 7 }
            let own = Dictionary(uniqueKeysWithValues: store.panels.filter { $0.id.pluginID == "panel_a" }.map { ($0.id.panelID, $0) })
            #expect(own.count == 6)
            #expect(own["list"]?.content == .list([.init(id: "one", label: "First"),
                .init(id: "two", label: "Second [REDACTED]")]))
            #expect(own["tree"]?.content == .tree([.init(id: "root", label: "Root", parentID: nil),
                .init(id: "child", label: "Child", parentID: "root")]))
            #expect(own["table"]?.content == .table(columns: ["Name", "State"], rows: [["One", "Ready"], ["Two", "Done"]]))
            #expect(own["kv"]?.content == .kv([.init(key: "Owner", value: "Local"), .init(key: "Mode", value: "Ready")]))
            #expect(own["shared"]?.content == .markdown("# Heading\nPlain text"))
            #expect(own["buttons"]?.content == .buttons([.init(id: "open", title: "Open", action: "inspect")]))
            #expect(markdown(store, "panel_b") == "Other plugin")
        }
    }

    @MainActor @Test func pluginNamespace() async throws {
        try await withPanelFixture { fixture, store, transport in
            let a = PanelKey(pluginID: "panel_a", panelID: "shared")
            let b = PanelKey(pluginID: "panel_b", panelID: "shared")
            try fixture.emit("panel_a", "shared", ["text": "A before"])
            try await until { await transport.audit.count(a) > 0 && markdown(store, "panel_a") == "A before" }
            try fixture.emit("panel_b", "shared", ["text": "B before"])
            try await until { await transport.audit.count(b) > 0 && markdown(store, "panel_b") == "B before" }
            try fixture.emit("panel_a", "shared", ["text": "A after"])
            try await until { await transport.audit.count(a) > 1 && markdown(store, "panel_a") == "A after" }
            #expect(markdown(store, "panel_b") == "B before")
            #expect(store.panels.filter { $0.id.panelID == "shared" }.count == 2)
            try fixture.emit("panel_b", "shared", ["text": "B after"])
            try await until { await transport.audit.count(b) > 1 && markdown(store, "panel_b") == "B after" }
            #expect(markdown(store, "panel_a") == "A after")
            #expect(Set(store.panels.map(\.id)).count == store.panels.count)
        }
    }

    @MainActor @Test func reconnect() async throws {
        try await withPanelFixture { fixture, store, transport in
            let a = PanelKey(pluginID: "panel_a", panelID: "shared")
            try fixture.emit("panel_a", "shared", ["text": "Before disconnect"])
            try await until { await transport.audit.count(a) > 0 && markdown(store, "panel_a") == "Before disconnect" }
            try fixture.emit("panel_b", "shared", ["text": "Other plugin"])
            try await until { markdown(store, "panel_b") == "Other plugin" }
            await transport.disconnect()
            try await until { await transport.blockedConnections > 0 }
            let reads = await transport.panelReads
            let delivered = await transport.audit.count(a)
            await transport.audit.hold(a)
            try fixture.emit("panel_a", "shared", ["text": "Changed while offline"])
            #expect(markdown(store, "panel_a") == "Before disconnect")
            await transport.resume()
            try await until {
                let connections = await transport.connections
                let held = await transport.audit.heldCount(a)
                return connections >= 2 && held > 0
            }
            try await until { await transport.panelReads > reads && markdown(store, "panel_a") == "Changed while offline" }
            #expect(await transport.audit.count(a) == delivered)
            #expect(markdown(store, "panel_b") == "Other plugin")
            #expect(store.panels.count == 2)
            await transport.audit.release()
            try await until { await transport.audit.count(a) > delivered }
            // Make the marker come from the ordered WS, not a concurrent panel GET.
            await transport.holdPanelRead("/v1/plugins/panel_b/panels/shared")
            try fixture.emit("panel_b", "shared", ["text": "After replay"])
            try await until { markdown(store, "panel_b") == "After replay" }
            await transport.releasePanelRead()
            #expect(markdown(store, "panel_a") == "Changed while offline")
            #expect(store.panels.count == 2)
            #expect(Set(store.panels.map(\.id)).count == store.panels.count)
        }
    }

    @MainActor @Test func disabledPanelStaysHiddenAfterOldReplay() async throws {
        try await withPanelFixture { fixture, store, transport in
            let key = PanelKey(pluginID: "panel_a", panelID: "shared")
            try fixture.emit("panel_a", "shared", ["text": "Initially enabled"])
            try await until { await transport.audit.count(key) > 0 && markdown(store, "panel_a") == "Initially enabled" }
            await transport.disconnect()
            try await until { await transport.blockedConnections > 0 }
            let delivered = await transport.audit.count(key)
            let directories = await transport.directoryReads
            await transport.audit.hold(key)
            try fixture.emit("panel_a", "shared", ["text": "Old offline update"])
            try fixture.disable("panel_a")
            await transport.resume()
            try await until { await transport.audit.heldCount(key) > 0 }
            try await until { await transport.directoryReads > directories && markdown(store, "panel_a") == nil }
            #expect(await transport.audit.count(key) == delivered)
            await transport.audit.release()
            try await until { await transport.audit.count(key) > delivered }
            await transport.holdPanelRead("/v1/plugins/panel_b/panels/shared")
            try fixture.emit("panel_b", "shared", ["text": "Replay finished"])
            try await until { markdown(store, "panel_b") == "Replay finished" }
            await transport.releasePanelRead()
            #expect(markdown(store, "panel_a") == nil)
            #expect(!store.panels.contains { $0.id.pluginID == "panel_a" })
        }
    }

    @MainActor @Test func disabledPanelIsRemovedDespiteUpdateDuringRead() async throws {
        try await withPanelFixture { fixture, store, transport in
            let key = PanelKey(pluginID: "panel_a", panelID: "shared")
            try fixture.emit("panel_a", "shared", ["text": "Initially enabled"])
            try await until { await transport.audit.count(key) > 0 && markdown(store, "panel_a") == "Initially enabled" }
            await transport.disconnect()
            try await until { await transport.blockedConnections > 0 }
            await transport.audit.hold(key)
            await transport.holdPanelRead("/v1/plugins")
            try fixture.emit("panel_a", "shared", ["text": "Old offline update"])
            try fixture.disable("panel_a")
            await transport.resume()
            try await until {
                let reads = await transport.heldReads
                let held = await transport.audit.heldCount(key)
                return reads > 0 && held > 0
            }
            await transport.audit.release()
            try await until { markdown(store, "panel_a") == "Old offline update" }
            await transport.releasePanelRead()
            try await until { markdown(store, "panel_a") == nil }
            #expect(!store.panels.contains { $0.id.pluginID == "panel_a" })
        }
    }

    @MainActor @Test func refreshDoesNotOverwriteNewerUpdate() async throws {
        try await withPanelFixture { fixture, store, transport in
            let key = PanelKey(pluginID: "panel_a", panelID: "shared")
            try fixture.emit("panel_a", "shared", ["text": "Before read"])
            try await until { await transport.audit.count(key) > 0 && markdown(store, "panel_a") == "Before read" }
            await transport.holdPanelRead("/v1/plugins/panel_a/panels/shared")
            let refresh = Task { await store.refresh() }
            try await until { await transport.heldReads > 0 }
            try fixture.emit("panel_a", "shared", ["text": "Newer update"])
            try await until { await transport.audit.count(key) > 1 && markdown(store, "panel_a") == "Newer update" }
            await transport.releasePanelRead()
            await refresh.value
            #expect(markdown(store, "panel_a") == "Newer update")
        }
    }
}
