import Foundation
import Testing
@testable import AnpaiShell

// Two synthetic plugins share the same panel IDs. One publishes an oversized
// list (2,800 items = 8,402 data values) and the other stays normal. The real
// service, plugin host and WebSocket path run; no App window is opened.
private let isolationDriver = #"""
import json, sys
from pathlib import Path
repo, root = Path(sys.argv[1]), Path(sys.argv[2])
sys.path.insert(0, str(repo / 'tests/acceptance/m3'))
import support

case = None
try:
    cfg = support.driver.configure(root, 'm4')
    case = support.Case()
    case.root, case.timeout, case.cfg = root, 60, cfg
    case.base = cfg['base_url']
    case.control('launch_service')
    descriptors = [
        {'id': 'shared', 'kind': 'markdown', 'title': 'Shared fixture', 'slot': 'right'},
        {'id': 'bulk', 'kind': 'list', 'title': 'Bulk fixture', 'slot': 'right'},
    ]
    case.plugin([
        {'id': 'panel_a', 'permissions': ['panels.update'], 'manifest': {'panels': descriptors}},
        {'id': 'panel_b', 'permissions': ['panels.update'], 'manifest': {'panels': descriptors}},
    ])
    case.enable('panel_a')
    case.enable('panel_b')
    print(json.dumps({'base': cfg['base_url'], 'token_file': cfg['token_file']}), flush=True)
    rid = 7100
    for line in sys.stdin:
        try:
            request = json.loads(line)
            rid += 1
            panel = next(d for d in descriptors if d['id'] == request['panel'])
            panel = {**panel, 'data': request['data']}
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

private enum IsolationFixtureError: Error {
    case invalidReply, helperFailed, timedOut
}

private final class IsolationFixture {
    let root: URL
    let baseURL: URL
    let tokenFile: URL
    private let process: Process
    private let input: FileHandle
    private let output: FileHandle

    private static func productRoot() -> URL {
        if let value = ProcessInfo.processInfo.environment["ANPAI_M4_PRODUCT_ROOT"] {
            return URL(fileURLWithPath: value)
        }
        var url = URL(fileURLWithPath: #filePath)
        while url.path != "/" {
            url.deleteLastPathComponent()
            if FileManager.default.fileExists(
                atPath: url.appendingPathComponent("tests/acceptance/m3/support.py").path) { return url }
        }
        return URL(fileURLWithPath: FileManager.default.currentDirectoryPath)
    }

    init() throws {
        let env = ProcessInfo.processInfo.environment
        let repo = Self.productRoot()
        let parent = env["ANPAI_M4_FIXTURE_ROOT"].map { URL(fileURLWithPath: $0) }
            ?? URL(fileURLWithPath: "/private/tmp", isDirectory: true)
        // Leave enough room for the nested AF_UNIX plugin sockets on macOS.
        let identifier = UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(16)
        let root = parent.appendingPathComponent("i-\(identifier)", isDirectory: true)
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
        process.arguments = ["-B", "-c", isolationDriver, repo.path, root.path]
        process.currentDirectoryURL = repo
        process.environment = ["PATH": guards.path + ":/usr/bin:/bin:/usr/sbin:/sbin", "HOME": root.path,
                               "TMPDIR": root.path, "LC_ALL": "C", "PYTHONDONTWRITEBYTECODE": "1"]
        process.standardInput = stdin; process.standardOutput = stdout; process.standardError = FileHandle.nullDevice
        try process.run()
        do {
            let response = try Self.read(output)
            guard let base = response["base"] as? String, let url = URL(string: base),
                  let token = response["token_file"] as? String else { throw IsolationFixtureError.invalidReply }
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
        guard try Self.read(output)["ok"] as? Bool == true else { throw IsolationFixtureError.helperFailed }
    }

    func stop() throws {
        try input.close()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw IsolationFixtureError.helperFailed }
        try FileManager.default.removeItem(at: root)
    }

    private static func read(_ handle: FileHandle) throws -> [String: Any] {
        var bytes = Data()
        while let byte = try handle.read(upToCount: 1), !byte.isEmpty {
            if byte[0] == 0x0A { break }
            bytes.append(byte)
            guard bytes.count < 4096 else { throw IsolationFixtureError.invalidReply }
        }
        guard let object = try JSONSerialization.jsonObject(with: bytes) as? [String: Any] else {
            throw IsolationFixtureError.invalidReply
        }
        return object
    }
}

/// 2,800 list items expand to 8,402 data values, above the Mac limit of 8,192.
private func limitExceedingItems() -> [[String: Any]] {
    (0..<2_800).map { ["id": "project-\($0)", "label": "Project \($0)"] }
}

@MainActor
private func waitUntil(_ condition: () -> Bool) async throws {
    for _ in 0..<1_000 {
        if condition() { return }
        try await Task.sleep(for: .milliseconds(20))
    }
    throw IsolationFixtureError.timedOut
}

@MainActor
private func markdownText(_ store: SidebarPanelStore, _ plugin: String, _ panel: String) -> String? {
    guard let item = store.panels.first(where: { $0.id == PanelKey(pluginID: plugin, panelID: panel) }),
          case .markdown(let value) = item.content else { return nil }
    return value
}

@Suite(.serialized)
struct M4PanelLimitIsolationLiveTests {
    @MainActor @Test func twoPluginsColdStartAndRuntimeIsolation() async throws {
        let fixture = try IsolationFixture()
        var stream: Task<Void, Never>?
        do {
            // Cold start fixture: panel_a is already oversized; panel_b is normal.
            try fixture.emit("panel_a", "bulk", ["items": limitExceedingItems()])
            try fixture.emit("panel_b", "shared", ["text": "panel_b cold start"])
            let client = try APIClient(baseURL: fixture.baseURL, tokenFile: fixture.tokenFile)
            let store = SidebarPanelStore(client: client)
            stream = Task { await store.run() }
            try await waitUntil { !store.loading && store.entries.count == 2 }

            #expect(!store.hasError)
            #expect(markdownText(store, "panel_b", "shared") == "panel_b cold start")
            #expect(store.panels.map(\.id) == [PanelKey(pluginID: "panel_b", panelID: "shared")])
            let cold = store.entries.first(where: { $0.id == PanelKey(pluginID: "panel_a", panelID: "bulk") })
            guard case .failure(let coldFailure) = cold else {
                Issue.record("expected the oversized panel to fail alone"); return
            }
            #expect(coldFailure.key == PanelKey(pluginID: "panel_a", panelID: "bulk"))
            #expect(coldFailure.title == "Bulk fixture")
            #expect(!store.entries.contains { $0.id == PanelKey(pluginID: "panel_a", panelID: "shared") })

            // Runtime: the healthy plugin republishes; the other turns oversized.
            try fixture.emit("panel_a", "shared", ["text": "panel_a recovered"])
            try await waitUntil { markdownText(store, "panel_a", "shared") == "panel_a recovered" }
            #expect(!store.hasError)

            try fixture.emit("panel_b", "bulk", ["items": limitExceedingItems()])
            try await waitUntil { store.entries.contains { $0.id == PanelKey(pluginID: "panel_b", panelID: "bulk") } }
            #expect(!store.hasError)
            #expect(markdownText(store, "panel_a", "shared") == "panel_a recovered")
            #expect(markdownText(store, "panel_b", "shared") == "panel_b cold start")
            guard case .failure(let runtimeFailure) = store.entries.first(where: {
                $0.id == PanelKey(pluginID: "panel_b", panelID: "bulk")
            }) else {
                Issue.record("expected only the newly oversized panel to fail"); return
            }
            #expect(runtimeFailure.title == "Bulk fixture")
            #expect(store.entries.count == 4)

            stream?.cancel(); await stream?.value
            stream = nil
            try fixture.stop()
        } catch {
            stream?.cancel(); await stream?.value
            try? fixture.stop()
            throw error
        }
    }
}
