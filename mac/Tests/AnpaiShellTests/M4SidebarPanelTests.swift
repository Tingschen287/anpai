import Foundation
import Testing
@testable import AnpaiShell

// The helper only configures the existing isolated M3 driver. It never launches
// an App, reads ambient credentials, or writes to the product database directly.
private let panelDriver = #"""
import json, sys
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
    if case is not None:
        case.control('cleanup')
"""#

private enum PanelFixtureError: Error {
    case invalidReply, helperFailed, timedOut
}

private final class PanelFixture {
    let root: URL
    let baseURL: URL
    let tokenFile: URL
    private let process: Process
    private let input: FileHandle
    private let output: FileHandle

    init() throws {
        let env = ProcessInfo.processInfo.environment
        let repo = env["ANPAI_M4_PRODUCT_ROOT"].map { URL(fileURLWithPath: $0) }
            ?? URL(fileURLWithPath: #filePath).deletingLastPathComponent()
                .deletingLastPathComponent().deletingLastPathComponent().deletingLastPathComponent()
        let parent = env["ANPAI_M4_FIXTURE_ROOT"].map { URL(fileURLWithPath: $0) }
            ?? URL(fileURLWithPath: "/private/tmp", isDirectory: true)
        // Leave enough room for the nested AF_UNIX plugin sockets on macOS.
        let identifier = UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(16)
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
        self.process = process; self.input = stdin.fileHandleForWriting; self.output = stdout.fileHandleForReading
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-B", "-c", panelDriver, repo.path, root.path]
        process.currentDirectoryURL = repo
        process.environment = ["PATH": guards.path + ":/usr/bin:/bin:/usr/sbin:/sbin", "HOME": root.path,
                               "TMPDIR": root.path, "LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1"]
        process.standardInput = stdin; process.standardOutput = stdout; process.standardError = FileHandle.nullDevice
        try process.run()
        do {
            let response = try Self.read(output)
            guard let base = response["base"] as? String, let url = URL(string: base),
                  let token = response["token_file"] as? String else { throw PanelFixtureError.invalidReply }
            baseURL = url; tokenFile = URL(fileURLWithPath: token)
        } catch {
            try? input.close(); process.waitUntilExit()
            try? FileManager.default.removeItem(at: root)
            throw error
        }
    }

    func emit(_ plugin: String, _ panel: String, _ data: [String: Any]) throws {
        var message = try JSONSerialization.data(withJSONObject: ["plugin": plugin, "panel": panel, "data": data])
        message.append(0x0A)
        try input.write(contentsOf: message)
        guard try Self.read(output)["ok"] as? Bool == true else { throw PanelFixtureError.helperFailed }
    }

    func stop() throws {
        try input.close()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw PanelFixtureError.helperFailed }
        try FileManager.default.removeItem(at: root)
    }

    private static func read(_ handle: FileHandle) throws -> [String: Any] {
        var bytes = Data()
        while let byte = try handle.read(upToCount: 1), !byte.isEmpty {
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
    func record(_ bytes: Data) {
        guard let frame = try? JSONSerialization.jsonObject(with: bytes) as? [String: Any],
              frame["type"] as? String == "panel.updated", let data = frame["data"] as? [String: Any],
              let plugin = data["plugin_id"] as? String, let panel = data["panel"] as? [String: Any],
              let id = panel["id"] as? String else { return }
        seen[PanelKey(pluginID: plugin, panelID: id), default: 0] += 1
    }
    func count(_ key: PanelKey) -> Int { seen[key, default: 0] }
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
    private(set) var heldReads = 0

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        if request.url?.path.contains("/panels/") == true { panelReads += 1 }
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
    func releasePanelRead() { heldRead?.resume(); heldRead = nil }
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
        try? fixture.stop()
        throw error
    }
    let store = SidebarPanelStore(client: client)
    let stream = Task { await store.run() }
    do {
        try await until { await transport.connections > 0 && !store.loading }
        try await body(fixture, store, transport)
        await transport.releasePanelRead()
        await transport.resume()
        stream.cancel(); await stream.value
        try fixture.stop()
    } catch {
        await transport.releasePanelRead()
        await transport.resume()
        stream.cancel(); await stream.value
        try? fixture.stop()
        throw error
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

@Suite(.serialized)
struct M4SidebarPanelTests {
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
            try fixture.emit("panel_a", "shared", ["text": "Changed while offline"])
            #expect(markdown(store, "panel_a") == "Before disconnect")
            await transport.resume()
            try await until { await transport.connections >= 2 && markdown(store, "panel_a") == "Changed while offline" }
            try await until { await transport.panelReads > reads }
            #expect(markdown(store, "panel_b") == "Other plugin")
            #expect(store.panels.count == 2)
            #expect(Set(store.panels.map(\.id)).count == store.panels.count)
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
