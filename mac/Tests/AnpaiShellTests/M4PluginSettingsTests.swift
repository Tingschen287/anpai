import AppKit
import Foundation
import Observation
import SwiftUI
import Testing
@testable import AnpaiShell

private final class SettingsSocket: APIEventSocket, @unchecked Sendable {
    private let frames: AsyncThrowingStream<Data, any Error>
    private let continuation: AsyncThrowingStream<Data, any Error>.Continuation

    init() {
        (frames, continuation) = AsyncThrowingStream.makeStream()
    }

    func receive() async throws -> Data {
        var iterator = frames.makeAsyncIterator()
        guard let frame = try await iterator.next() else { throw URLError(.networkConnectionLost) }
        return frame
    }

    func disconnect() { continuation.finish(throwing: URLError(.networkConnectionLost)) }
    func close() { continuation.finish() }
}

// No App window: unit cases use a synthetic transport that records every
// request. The schedule case also runs the shipped service, Graph and schedule
// plugins, driven by the private M4 clock socket.

private actor SettingsTransport: APITransport {
    struct Reply: Sendable { let status: Int; let body: Data }
    struct Recorded: Sendable {
        let method: String
        let path: String
        let key: String?
        let ifMatch: String?
        let body: Data
    }

    private var replies: [String: [Reply]]
    private var records: [Recorded] = []
    private var sockets: [SettingsSocket] = []
    private var dropNext: Set<String> = []
    private var replay: [String: (String, Reply)] = [:]
    private var blockNext: Set<String> = []
    private var blocked: [String: CheckedContinuation<Void, Never>] = [:]
    private let firstConnection = TestLatch()
    private let secondConnection = TestLatch()
    private let initialPlanReads = TestLatch()

    init(_ replies: [String: [Reply]] = [:]) { self.replies = replies }

    func queue(_ method: String, _ path: String, _ values: [Reply]) {
        replies[method + " " + path] = values
    }

    func snapshot() -> [Recorded] { records }
    func writes() -> [Recorded] { records.filter { $0.method != "GET" } }
    func loseNextResponse(_ method: String, _ path: String) { dropNext.insert(method + " " + path) }
    func blockNextResponse(_ method: String, _ path: String) { blockNext.insert(method + " " + path) }
    func isBlocked(_ method: String, _ path: String) -> Bool { blocked[method + " " + path] != nil }
    func release(_ method: String, _ path: String) { blocked.removeValue(forKey: method + " " + path)?.resume() }
    func connections() -> Int { sockets.count }
    func disconnect() { sockets.last?.disconnect() }
    func waitForFirstConnection() async throws { try await firstConnection.wait() }
    func waitForSecondConnection() async throws { try await secondConnection.wait() }
    func waitForInitialPlanReads() async throws { try await initialPlanReads.wait() }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        guard let url = request.url else { throw APIClientError.invalidResponse }
        let method = request.httpMethod ?? "GET"
        records.append(Recorded(method: method, path: url.path,
                                key: request.value(forHTTPHeaderField: "Idempotency-Key"),
                                ifMatch: request.value(forHTTPHeaderField: "If-Match"),
                                body: request.httpBody ?? Data()))
        let key = method + " " + url.path
        if blockNext.remove(key) != nil {
            await withCheckedContinuation { blocked[key] = $0 }
        }
        if let (savedKey, reply) = replay[key] {
            guard request.value(forHTTPHeaderField: "Idempotency-Key") == savedKey else {
                return try Self.response(status: 409, body: errorData("CONFLICT"), url: url)
            }
            return try Self.response(status: reply.status, body: reply.body, url: url)
        }
        if url.path == "/v1/snapshot" {
            return try Self.response(status: 200, body: try JSONSerialization.data(withJSONObject: [
                "epoch": "settings-test", "high_watermark": 0,
                "objects": ["bots": [], "sessions": [], "tasks": [], "decisions": []],
            ]), url: url)
        }
        if url.path == "/v1/stream/events" {
            return try Self.response(status: 200, body: try JSONSerialization.data(withJSONObject: page([])), url: url)
        }
        guard var pending = replies[key], !pending.isEmpty else {
            return try Self.response(status: 404, body: errorData("NOT_FOUND"), url: url)
        }
        let reply = pending.removeFirst()
        replies[key] = pending
        // The open observer reloads once directly and once after its first connection.
        if method == "GET", url.path == "/v1/plugins/schedule/plans",
           records.filter({ $0.method == method && $0.path == url.path }).count >= 2 {
            initialPlanReads.open()
        }
        if dropNext.remove(key) != nil {
            guard let requestKey = request.value(forHTTPHeaderField: "Idempotency-Key") else {
                throw APIClientError.invalidRequest
            }
            replay[key] = (requestKey, reply)
            throw URLError(.networkConnectionLost)
        }
        return try Self.response(status: reply.status, body: reply.body, url: url)
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        let socket = SettingsSocket()
        sockets.append(socket)
        firstConnection.open()
        if sockets.count >= 2 { secondConnection.open() }
        return socket
    }

    private static func response(status: Int, body: Data,
                                 url: URL) throws -> (Data, HTTPURLResponse) {
        guard let response = HTTPURLResponse(url: url, statusCode: status, httpVersion: "HTTP/1.1",
                                             headerFields: ["Content-Type": "application/json"]) else {
            throw APIClientError.invalidResponse
        }
        return (body, response)
    }
}

/// Delegates to the real loopback transport and counts non-GET requests. The
/// live cancellation check needs the shipped service behind it.
private actor WriteCountingTransport: APITransport {
    private let local = APILocalTransport()
    private var value = 0
    private var socketCount = 0
    func count() -> Int { value }
    func connections() -> Int { socketCount }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        if (request.httpMethod ?? "GET") != "GET" { value += 1 }
        return try await local.data(for: request)
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        let socket = try await local.socket(for: request)
        socketCount += 1
        return socket
    }
}

private enum SettingsLiveError: Error { case invalid, helper, timedOut }

private let settingsDriver = #"""
import json, sys, time
from pathlib import Path
repo, root = map(Path, sys.argv[1:])
sys.path[:0] = [str(repo / 'tests/acceptance/m3'), str(repo)]
import support
from core.testing.control import call

case = None
def hook(cmd, **values):
    result = call(root / 'data/run/test/control.sock', {'op': 'm4', 'cmd': cmd, **values}, timeout=90)
    if not result.get('ok'):
        raise RuntimeError('m4 control failed')
    return result
def wait_hook(cmd, **values):
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        try:
            return hook(cmd, **values)
        except Exception:
            time.sleep(.1)
    raise RuntimeError('m4 control did not come back')
def scheduled():
    rows = []
    for event in case.events():
        if event['source'] != 'schedule':
            continue
        body = case.http('GET', '/v1/content/' + event['raw_ref']['sha256'])
        fields = json.loads(body['text'])
        rows.append({'plan_id': fields['plan_id'], 'kind': fields['kind'],
                     'nominal_utc': fields['nominal_utc'], 'event_id': event['id']})
    return rows

try:
    cfg = support.driver.configure(root, 'm4')
    case = support.Case()
    case.root, case.timeout, case.cfg, case.base = root, 90, cfg, cfg['base_url']
    case.control('launch_service')
    hook('setup', point='19', process_timezone='UTC')
    hook('clock', utc='2026-11-22T15:00:00Z', wake=False)
    hook('settle')
    print(json.dumps({'base': cfg['base_url'], 'token_file': cfg['token_file']}), flush=True)
    for line in sys.stdin:
        try:
            message = json.loads(line)
            command = message['command']
            if command == 'restart':
                case.control('restart_service')
                wait_hook('settle')
                print(json.dumps({'ok': True}), flush=True)
            elif command == 'tick':
                clock = hook('clock', utc=message['utc'], wake=False)
                idle = hook('settle')['idle']
                print(json.dumps({'process_timezone': clock['process_timezone'], 'idle': idle}), flush=True)
            elif command == 'scheduled':
                print(json.dumps({'items': scheduled()}), flush=True)
            else:
                raise ValueError('unsupported command')
        except Exception as error:
            print(json.dumps({'error': type(error).__name__}), flush=True)
except Exception as error:
    print(json.dumps({'error': type(error).__name__}), flush=True)
    raise
finally:
    if case is not None:
        case.control('cleanup')
"""#

private final class SettingsLiveFixture {
    let root: URL
    let base: URL
    let token: URL
    private let process = Process()
    private let input: FileHandle
    private let output: FileHandle

    init() throws {
        let env = ProcessInfo.processInfo.environment
        let repo = env["ANPAI_M4_PRODUCT_ROOT"].map { URL(fileURLWithPath: $0) }
            ?? URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
                .deletingLastPathComponent().deletingLastPathComponent()
        root = try TestScratch.directory(fallback: URL(fileURLWithPath: "/private/tmp"))
            .appendingPathComponent("ps-" + UUID().uuidString.prefix(8))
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
        let python = env["ANPAI_M4_PYTHON"] ?? env["ANPAI_CONTRACT_PYTHON"] ?? localPython
        let stdin = Pipe(), stdout = Pipe()
        input = stdin.fileHandleForWriting
        output = stdout.fileHandleForReading
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-B", "-c", settingsDriver, repo.path, root.path]
        process.currentDirectoryURL = repo
        process.environment = ["HOME": root.path, "TMPDIR": root.path, "LC_ALL": "C",
                               "PATH": guards.path + ":/usr/bin:/bin:/usr/sbin:/sbin",
                               "PYTHONDONTWRITEBYTECODE": "1"]
        if let selected = env["ANPAI_TEST_TMP_ROOT"] { process.environment?["ANPAI_TEST_TMP_ROOT"] = selected }
        process.standardInput = stdin
        process.standardOutput = stdout
        process.standardError = FileHandle.nullDevice
        try process.run()
        do {
            let result = try Self.read(output)
            guard let address = result["base"] as? String, let url = URL(string: address),
                  let tokenPath = result["token_file"] as? String else {
                throw SettingsLiveError.invalid
            }
            base = url
            token = URL(fileURLWithPath: tokenPath)
        } catch {
            try? input.close()
            process.waitUntilExit()
            try? FileManager.default.removeItem(at: root)
            throw error
        }
    }

    @discardableResult
    func command(_ name: String, _ values: [String: Any] = [:]) throws -> [String: Any] {
        var payload = values
        payload["command"] = name
        var data = try JSONSerialization.data(withJSONObject: payload)
        data.append(10)
        try input.write(contentsOf: data)
        let result = try Self.read(output)
        guard result["error"] == nil else { throw SettingsLiveError.helper }
        return result
    }

    func stop() throws {
        try input.close()
        process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw SettingsLiveError.helper }
        try FileManager.default.removeItem(at: root)
    }

    private static func read(_ input: FileHandle) throws -> [String: Any] {
        var data = Data()
        while let byte = try input.read(upToCount: 1), !byte.isEmpty {
            if byte[0] == 10 { break }
            data.append(byte)
            if data.count > 200_000 { throw SettingsLiveError.invalid }
        }
        guard let result = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw SettingsLiveError.invalid
        }
        return result
    }
}

private func errorData(_ code: String) -> Data {
    (try? JSONSerialization.data(withJSONObject: ["error": ["code": code, "message": "fixture"]])) ?? Data()
}

private func reply(_ value: Any, status: Int = 200) throws -> SettingsTransport.Reply {
    SettingsTransport.Reply(status: status, body: try JSONSerialization.data(withJSONObject: value))
}

private func pluginJSON(_ id: String, name: String? = nil, enabled: Bool = true,
                        grants: [String] = [], permissions: [String] = [],
                        revision: Int = 1, runtime: String? = "running",
                        reason: String? = nil) throws -> [String: Any] {
    var value: [String: Any] = [
        "id": id, "name": name ?? id, "version": "0.1.0",
        "manifest_hash": String(repeating: "a", count: 64),
        "enabled": enabled, "revision": revision, "activation": ["startup"], "events": [id],
        "panels": [], "actions": [], "permissions": permissions, "grants": grants,
        "subscriptions": [],
    ]
    if let runtime {
        var detail: [String: Any] = ["state": runtime]
        if let reason { detail["reason"] = reason }
        value["runtime"] = detail
    }
    return value
}

private func page(_ items: [[String: Any]], next: Int? = nil) -> [String: Any] {
    ["items": items, "next_after": next ?? NSNull()]
}

private func planJSON(id: String = "daily", kind: String = "daily", schedule: String = "5 0 * * *",
                      timezone: String = "Asia/Taipei", revision: Int = 1) -> [String: Any] {
    ["id": id, "kind": kind, "schedule": schedule, "timezone": timezone,
     "revision": revision, "last_confirmed_nominal_utc": NSNull()]
}

@MainActor
private func makeSettingsClient(_ transport: SettingsTransport) throws -> (APIClient, URL) {
    let directory = try TestScratch.directory(fallback: URL(fileURLWithPath: "/private/tmp", isDirectory: true))
        .appendingPathComponent("ps-settings-\(UUID().uuidString.replacingOccurrences(of: "-", with: "").prefix(12))",
                                isDirectory: true)
    try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                            attributes: [.posixPermissions: 0o700])
    let token = directory.appendingPathComponent("token")
    try Data("synthetic-settings-token\n".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18762")!, tokenFile: token,
                               transport: transport)
    return (client, directory)
}

private func bodyObject(_ data: Data) throws -> [String: Any] {
    try #require(try JSONSerialization.jsonObject(with: data) as? [String: Any])
}

@MainActor
private func reworkFields(in view: NSView) -> [NSTextField] {
    var result = (view as? NSTextField).map { [$0] } ?? []
    result.append(contentsOf: view.subviews.flatMap { reworkFields(in: $0) })
    return result
}

@MainActor
private func reworkHost(_ model: PluginSettingsModel) -> NSView {
    _ = NSApplication.shared
    let host = NSHostingView(rootView: PluginSettingsView(model: model))
    host.frame = NSRect(x: 0, y: 0, width: 600, height: 600)
    host.layoutSubtreeIfNeeded()
    return host
}

// Observe model changes instead of guessing when a reload has finished.
@MainActor
private func waitForSettingsChange(_ condition: @MainActor () -> Bool) async throws {
    while true {
        let changed = TestLatch()
        if withObservationTracking({ condition() }, onChange: { changed.open() }) { return }
        try await changed.wait()
    }
}

@MainActor
private func settingsEventually(_ condition: @MainActor () async -> Bool) async -> Bool {
    for _ in 0..<300 {
        if await condition() { return true }
        try? await Task.sleep(for: .milliseconds(20))
    }
    return false
}

@Suite(.serialized)
struct M4PluginSettingsTests {
    @MainActor @Test func settingsSectionsUseOneWidePaneWithoutOpeningAWindow() throws {
        let (client, directory) = try makeSettingsClient(SettingsTransport())
        defer { try? FileManager.default.removeItem(at: directory) }
        let preferences = ShellPreferences(defaults: nil)
        let plugins = PluginSettingsModel(client: client)
        for section in [SettingsSection.appearance, .plugins, .workspace] {
            let host = NSHostingView(rootView: SettingsView(preferences: preferences, pluginSettings: plugins,
                                                            initialSection: section,
                                                            workspaceSettings: WorkspaceSettingsModel(client: client),
                                                            workspaceWizard: WorkspaceWizardModel(client: client,
                                                                                                  preferences: nil)))
            #expect(host.fittingSize.width == 600)
            #expect(host.window == nil)
        }

        let sources = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell")
        let settings = try ViewSourceGuard.code(String(contentsOf: sources.appendingPathComponent("SettingsView.swift"),
                                                       encoding: .utf8))
        let pluginView = try ViewSourceGuard.code(String(contentsOf: sources.appendingPathComponent("PluginSettingsView.swift"),
                                                         encoding: .utf8))
        #expect(settings.components(separatedBy: "ScrollView {").count == 2)
        #expect(!pluginView.contains("ScrollView {"))
        let capabilities = try #require(pluginView.components(separatedBy: "private func capability(").last?
            .components(separatedBy: "private func issueView(").first)
        #expect(!capabilities.contains("Button"))
        #expect(!capabilities.contains("Toggle"))
        #expect(settings.contains(".scrollIndicators(.never, axes: .vertical)"))
        #expect(settings.contains("withAnimation(Motion.scroll)"))
        #expect(Motion.describe(.scroll, reduced: true) == .curve(nil))
    }

    @MainActor @Test func reconnectReloadsTheOpenSettingsModel() async throws {
        let transport = SettingsTransport()
        let graph = try pluginJSON("graph", grants: ["events.emit"], permissions: ["events.emit"])
        let schedule = try pluginJSON("schedule")
        await transport.queue("GET", "/v1/plugins", [try reply(page([graph, schedule])), try reply(page([graph, schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([])), try reply(page([]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        let task = Task { await model.observeWhileOpen() }
        defer { task.cancel() }
        try await waitForSettingsChange { model.entry("graph")?.revision == 1 }
        #expect(await settingsEventually { model.entry("graph")?.revision == 1 })
        try await transport.waitForFirstConnection()
        #expect(await settingsEventually { await transport.connections() == 1 })
        // Drain the first connection's reload before installing the reconnect responses.
        try await transport.waitForInitialPlanReads()
        let latest = try pluginJSON("graph", grants: [], permissions: ["events.emit"], revision: 2)
        await transport.queue("GET", "/v1/plugins", [try reply(page([latest, schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([planJSON(id: "new-plan")]))])
        await transport.disconnect()
        try await transport.waitForSecondConnection()
        try await waitForSettingsChange { model.entry("graph")?.revision == 2 && model.plans.first?.id == "new-plan" }
        #expect(await settingsEventually { model.entry("graph")?.revision == 2 && model.plans.first?.id == "new-plan" })
        #expect(await transport.connections() >= 2)
        #expect(model.entry("graph")?.grants == [])
    }

    @MainActor @Test func conflictReloadPreservesDraftAndRevision() async throws {
        let transport = SettingsTransport()
        let original = try pluginJSON("graph", grants: ["events.emit"], permissions: ["events.emit"], revision: 1)
        let latest = try pluginJSON("graph", grants: ["events.emit"], permissions: ["events.emit"], revision: 2)
        await transport.queue("GET", "/v1/plugins", [try reply(page([original])), try reply(page([latest]))])
        await transport.queue("PATCH", "/v1/plugins/graph", [.init(status: 409, body: errorData("CONFLICT"))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        #expect(model.grantIsEnabled("graph", "events.emit"))
        model.toggleGrant("graph", "events.emit")
        #expect(!model.grantIsEnabled("graph", "events.emit"))
        await model.save("graph")
        await model.reload()
        #expect(model.entry("graph")?.revision == 2)
        #expect(model.draft(for: "graph")?.grants == [])
        #expect(model.draft(for: "graph")?.baseRevision == 1)
        #expect(model.conflicts["graph"]?.detail == "HTTP 409 · CONFLICT")
        #expect(model.conflicts["graph"]?.message.contains("HTTP") == false)
        #expect(model.isDirty("graph"))
        #expect(!model.grantIsEnabled("graph", "events.emit"))
        model.discard("graph")
        #expect(model.grantIsEnabled("graph", "events.emit"))
    }

    @MainActor @Test func lostResponsesReplayExactPluginAndPlanWrites() async throws {
        let transport = SettingsTransport()
        let original = try pluginJSON("graph", grants: ["events.emit"], permissions: ["events.emit"], revision: 1)
        let updated = try pluginJSON("graph", grants: [], permissions: ["events.emit"], revision: 2)
        let schedule = try pluginJSON("schedule")
        await transport.queue("GET", "/v1/plugins", [try reply(page([original, schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        model.toggleGrant("graph", "events.emit")
        await transport.queue("PATCH", "/v1/plugins/graph", [try reply(updated)])
        await transport.loseNextResponse("PATCH", "/v1/plugins/graph")
        await model.save("graph")
        // The server committed despite the lost response. Reloading must not
        // turn an unconfirmed write into a no-op or change its precondition.
        await transport.queue("GET", "/v1/plugins", [try reply(page([updated, schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([]))])
        await model.reload()
        model.setEnabled("graph", false)
        await model.save("graph")
        var writes = await transport.writes().filter { $0.method == "PATCH" }
        #expect(writes.count == 2)
        if writes.count == 2 {
            #expect(writes[0].key == writes[1].key)
            #expect(writes[0].body == writes[1].body)
            #expect(writes[0].ifMatch == writes[1].ifMatch)
        }
        #expect(model.draft(for: "graph")?.enabled == false)
        #expect(model.draft(for: "graph")?.baseRevision == 2)
        model.discard("graph")
        #expect(model.conflict("graph") == nil)

        model.startNewPlan()
        model.updatePlanDraft(id: "lost-plan")
        await transport.queue("POST", "/v1/plugins/schedule/plans", [try reply(planJSON(id: "lost-plan"), status: 201)])
        await transport.loseNextResponse("POST", "/v1/plugins/schedule/plans")
        await model.savePlan()
        model.startNewPlan()
        #expect(model.planDraft?.id == "lost-plan")
        model.updatePlanDraft(id: "later-plan")
        await model.savePlan()
        writes = await transport.writes().filter { $0.method == "POST" }
        #expect(writes.count == 2)
        if writes.count == 2 {
            #expect(writes[0].key == writes[1].key)
            #expect(writes[0].body == writes[1].body)
        }
        #expect(model.planDraft?.id == "later-plan")
        #expect(model.plans.contains { $0.id == "lost-plan" })
    }

    @MainActor @Test func editsAreLockedWhileTheirWriteIsInFlight() async throws {
        let transport = SettingsTransport()
        let graph = try pluginJSON("graph", grants: ["events.emit"], permissions: ["events.emit"])
        let schedule = try pluginJSON("schedule")
        await transport.queue("GET", "/v1/plugins", [try reply(page([graph, schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        model.toggleGrant("graph", "events.emit")
        await transport.queue("PATCH", "/v1/plugins/graph", [try reply(try pluginJSON("graph", grants: [], permissions: ["events.emit"], revision: 2))])
        await transport.blockNextResponse("PATCH", "/v1/plugins/graph")
        let patch = Task { await model.save("graph") }
        #expect(await settingsEventually { await transport.isBlocked("PATCH", "/v1/plugins/graph") })
        model.toggleGrant("graph", "events.emit")
        model.setEnabled("graph", false)
        model.discard("graph")
        #expect(model.draft(for: "graph")?.grants == [])
        #expect(model.draft(for: "graph")?.enabled == true)
        await transport.release("PATCH", "/v1/plugins/graph")
        await patch.value
        #expect(model.entry("graph")?.grants == [])

        model.startNewPlan()
        model.updatePlanDraft(id: "first-plan")
        await transport.queue("POST", "/v1/plugins/schedule/plans", [try reply(planJSON(id: "first-plan"), status: 201)])
        await transport.blockNextResponse("POST", "/v1/plugins/schedule/plans")
        let post = Task { await model.savePlan() }
        #expect(await settingsEventually { await transport.isBlocked("POST", "/v1/plugins/schedule/plans") })
        model.updatePlanDraft(id: "second-plan")
        model.startNewPlan()
        model.cancelPlanDraft()
        #expect(model.planDraft?.id == "first-plan")
        await transport.release("POST", "/v1/plugins/schedule/plans")
        await post.value
        #expect(model.plans.contains { $0.id == "first-plan" })
    }

    @MainActor @Test func savedPlanIDIsRedactedForDisplayButRetainedForLookup() async throws {
        let transport = SettingsTransport()
        let rawID = "s" + "k-" + String(repeating: "x", count: 24)
        await transport.queue("GET", "/v1/plugins", [try reply(page([try pluginJSON("schedule")]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([planJSON(id: rawID)]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        model.beginPlanEdit(rawID)
        #expect(model.planDraft?.id == rawID)
        #expect(model.planDraft?.displayID == PanelDisplayText.display(rawID))
        #expect(model.planDraft?.displayID.contains(rawID) == false)
        model.startNewPlan()
        model.updatePlanDraft(id: rawID)
        #expect(model.planDraft?.displayID == rawID)
    }

    @MainActor @Test func saveCancelAndConflicts() async throws {
        let transport = SettingsTransport()
        let graph = try pluginJSON("graph", name: "Graph", enabled: true, grants: ["panels.update"],
                                   permissions: ["events.emit", "panels.update"], revision: 2)
        let schedule = try pluginJSON("schedule", name: "Schedule", enabled: true, grants: ["events.emit"],
                                      permissions: ["events.emit"], revision: 3)
        await transport.queue("GET", "/v1/plugins", [try reply(page([graph, schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([planJSON()]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)

        await model.reload()
        #expect(model.loadFailure == nil)
        #expect(model.plugins.map(\.id) == ["graph", "schedule"])
        #expect(model.plans.map(\.id) == ["daily"])
        var writes = await transport.writes()
        #expect(writes.isEmpty)

        // Cancel drops the whole draft and sends nothing.
        model.toggleGrant("graph", "events.emit")
        model.setEnabled("graph", false)
        #expect(model.isDirty("graph"))
        model.discard("graph")
        #expect(!model.isDirty("graph"))
        writes = await transport.writes()
        #expect(writes.isEmpty)

        // Save is exactly one PATCH with the draft revision and a fresh key.
        model.toggleGrant("graph", "events.emit")
        let updated = try pluginJSON("graph", name: "Graph", enabled: true, grants: ["panels.update", "events.emit"],
                                     permissions: ["events.emit", "panels.update"], revision: 3)
        await transport.queue("PATCH", "/v1/plugins/graph", [try reply(updated)])
        await model.save("graph")
        writes = await transport.writes()
        #expect(writes.count == 1)
        let patch = try #require(writes.first)
        #expect(patch.method == "PATCH")
        #expect(patch.path == "/v1/plugins/graph")
        #expect(patch.ifMatch == "\"2\"")
        #expect((patch.key ?? "").isEmpty == false)
        let sent = try bodyObject(patch.body)
        #expect(sent["enabled"] as? Bool == true)
        #expect(sent["grants"] as? [String] == ["events.emit", "panels.update"])
        #expect(model.entry("graph")?.revision == 3)
        #expect(!model.isDirty("graph"))

        // A stale revision is reported and the unsaved input is kept.
        model.setEnabled("graph", false)
        await transport.queue("PATCH", "/v1/plugins/graph",
                              [SettingsTransport.Reply(status: 409, body: errorData("CONFLICT"))])
        await model.save("graph")
        writes = await transport.writes()
        #expect(writes.count == 2)
        #expect(writes[1].ifMatch == "\"3\"")
        #expect(model.draft(for: "graph")?.enabled == false)
        #expect(model.entry("graph")?.enabled == true)
        #expect(model.conflicts["graph"]?.detail == "HTTP 409 · CONFLICT")
        #expect(model.conflicts["graph"]?.message.contains("HTTP") == false)

        // An undeclared grant never reaches the body.
        model.toggleGrant("graph", "not.declared")
        #expect(model.draft(for: "graph")?.grants.contains("not.declared") != true)
        #expect(model.draft(for: "schedule") == nil)
        model.toggleGrant("schedule", "not.declared")
        #expect(model.draft(for: "schedule") == nil)

        // A rejected write keeps both the draft and the service value.
        await transport.queue("PATCH", "/v1/plugins/graph",
                              [SettingsTransport.Reply(status: 422, body: errorData("INVALID_REQUEST"))])
        await model.save("graph")
        #expect(model.draft(for: "graph")?.enabled == false)
        #expect(model.entry("graph")?.revision == 3)
        #expect(model.conflicts["graph"]?.detail == "HTTP 422 · INVALID_REQUEST")
        #expect(model.conflicts["graph"]?.message.contains("HTTP") == false)

    }

    @MainActor @Test func scheduleAfterRestart() async throws {
        // Unit: the form is a draft. Cancelling sends nothing; saving sends one
        // POST with the edited values and a stable idempotency key.
        let transport = SettingsTransport()
        let schedule = try pluginJSON("schedule", name: "Schedule", enabled: true, grants: ["events.emit"],
                                      permissions: ["events.emit"], revision: 3)
        await transport.queue("GET", "/v1/plugins", [try reply(page([schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()

        model.startNewPlan()
        model.updatePlanDraft(id: "daily-probe", kind: "daily",
                              schedule: "5 0 * * *", timezone: "Asia/Taipei")
        model.updatePlanDraft(schedule: "20 0 * * *")
        #expect(model.planDraft?.schedule == "20 0 * * *")
        model.cancelPlanDraft()
        #expect(model.planDraft == nil)
        var writes = await transport.writes()
        #expect(writes.isEmpty)

        model.startNewPlan()
        model.updatePlanDraft(id: "daily-probe", kind: "daily",
                              schedule: "20 0 * * *", timezone: "Asia/Taipei")
        await transport.queue("POST", "/v1/plugins/schedule/plans",
                              [try reply(planJSON(id: "daily-probe", schedule: "20 0 * * *"), status: 201)])
        await model.savePlan()
        writes = await transport.writes()
        #expect(writes.count == 1)
        #expect(writes[0].method == "POST")
        #expect((writes[0].key ?? "").isEmpty == false)
        let planBody = try bodyObject(writes[0].body)
        #expect(planBody["schedule"] as? String == "20 0 * * *")
        #expect(model.plans.map(\.id) == ["daily-probe"])
        #expect(model.planDraft == nil)

        // A conflicting create keeps the form.
        model.startNewPlan()
        model.updatePlanDraft(id: "daily-probe", kind: "daily",
                              schedule: "30 0 * * *", timezone: "Asia/Taipei")
        await transport.queue("POST", "/v1/plugins/schedule/plans",
                              [SettingsTransport.Reply(status: 409, body: errorData("CONFLICT"))])
        await model.savePlan()
        #expect(model.planConflict)
        #expect(model.planDraft?.schedule == "30 0 * * *")
        #expect(model.planIssue?.detail == "HTTP 409 · CONFLICT")
        #expect(model.planIssue?.message.contains("HTTP") == false)

        // An invalid form never leaves the window.
        model.updatePlanDraft(id: "bad id")
        await model.savePlan()
        writes = await transport.writes()
        #expect(writes.count == 2)
        #expect(model.planMessage == "计划 ID 只能包含字母、数字、点、下划线和连字符")

        try await assertRealScheduleHost()
    }

    @MainActor @Test func rescheduleSavedPlanAfterRestart() async throws {
        // Unit: a saved plan changes under its revision through one PATCH on the
        // same id; cancel sends nothing; a stale revision keeps the form and the
        // service value.
        let transport = SettingsTransport()
        let schedule = try pluginJSON("schedule", name: "Schedule", enabled: true, grants: ["events.emit"],
                                      permissions: ["events.emit"], revision: 3)
        await transport.queue("GET", "/v1/plugins", [try reply(page([schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans",
                              [try reply(page([planJSON(id: "moved", schedule: "5 0 * * *")]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        #expect(model.plans.map(\.id) == ["moved"])

        // The read-only view of a saved plan still writes nothing.
        model.beginPlanEdit("moved")
        #expect(model.planDraft?.mode == .edit)
        await model.savePlan()
        #expect(await transport.writes().isEmpty)
        model.cancelPlanDraft()

        // Open the saved plan for a change, edit the time, cancel: no request.
        model.beginPlanReschedule("moved")
        #expect(model.planDraft?.mode == .reschedule)
        #expect(model.planDraft?.baseRevision == 1)
        #expect(model.planMessage == nil)
        model.updatePlanDraft(schedule: "20 0 * * *")
        #expect(model.planDraft?.schedule == "20 0 * * *")
        model.cancelPlanDraft()
        #expect(model.planDraft == nil)
        var writes = await transport.writes()
        #expect(writes.isEmpty)
        #expect(model.plans.first?.schedule == "5 0 * * *")

        // An invalid change never leaves the window.
        model.beginPlanReschedule("moved")
        model.updatePlanDraft(timezone: "Mars/Olympus")
        await model.savePlan()
        writes = await transport.writes()
        #expect(writes.isEmpty)
        #expect(model.planMessage == "需要有效的 IANA 时区")
        model.cancelPlanDraft()

        // Save under the loaded revision: one PATCH with the new time and no id.
        model.beginPlanReschedule("moved")
        model.updatePlanDraft(schedule: "20 0 * * *")
        await transport.queue("PATCH", "/v1/plugins/schedule/plans/moved",
                              [try reply(planJSON(id: "moved", schedule: "20 0 * * *", revision: 2))])
        await model.savePlan()
        writes = await transport.writes()
        #expect(writes.count == 1)
        let patch = try #require(writes.first)
        #expect(patch.method == "PATCH")
        #expect(patch.path == "/v1/plugins/schedule/plans/moved")
        #expect(patch.ifMatch == "\"1\"")
        #expect((patch.key ?? "").isEmpty == false)
        let body = try bodyObject(patch.body)
        #expect(body["schedule"] as? String == "20 0 * * *")
        #expect(body["timezone"] as? String == "Asia/Taipei")
        #expect(body["id"] == nil)
        #expect(model.planDraft == nil)
        #expect(model.planMessage == nil)
        #expect(model.plans.first?.id == "moved")
        #expect(model.plans.first?.schedule == "20 0 * * *")
        #expect(model.plans.first?.revision == 2)

        // A stale revision is reported; the typed time stays in the form.
        model.beginPlanReschedule("moved")
        model.updatePlanDraft(schedule: "25 0 * * *")
        await transport.queue("PATCH", "/v1/plugins/schedule/plans/moved",
                              [SettingsTransport.Reply(status: 409, body: errorData("CONFLICT"))])
        await model.savePlan()
        #expect(model.planConflict)
        #expect(model.planDraft?.schedule == "25 0 * * *")
        #expect(model.planIssue?.detail == "HTTP 409 · CONFLICT")
        #expect(model.planIssue?.message.contains("HTTP") == false)
        #expect(model.plans.first?.schedule == "20 0 * * *")
        #expect(model.plans.first?.revision == 2)
        writes = await transport.writes()
        #expect(writes.count == 2)
        #expect(writes[1].ifMatch == "\"2\"")

        try await assertRealReschedule()
    }

    @MainActor @Test func bundledPlugins() async throws {
        let transport = SettingsTransport()
        let graph = try pluginJSON("graph", name: "Graph", enabled: false, grants: [],
                                   permissions: ["events.emit", "panels.update"], revision: 4,
                                   runtime: "quarantined", reason: "Bearer sk-abcdefghijklmnopqrstuvwx")
        let schedule = try pluginJSON("schedule", name: "Schedule\u{1b}[31m", enabled: true,
                                      grants: ["events.emit"], permissions: ["events.emit"], revision: 2)
        let other = try pluginJSON("notes", name: "Notes", enabled: true, grants: [],
                                   permissions: [], revision: 1, runtime: nil)
        let unsafePlan = planJSON(id: "unsafe", timezone: "Asia/Taipei\u{1b}[31m")
        await transport.queue("GET", "/v1/plugins", [try reply(page([schedule, graph, other]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([unsafePlan]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()

        // Plan text read from the service uses the same display exit.
        let planEntry = try #require(model.plans.first)
        #expect(!planEntry.displayTimezone.unicodeScalars.contains { $0.value == 27 })
        model.beginPlanEdit("unsafe")
        #expect(model.planDraft?.timezone.unicodeScalars.contains { $0.value == 27 } == false)
        model.cancelPlanDraft()

        for id in ["graph", "schedule"] {
            let entry = try #require(model.entry(id))
            #expect(entry.bundled)
            #expect(!entry.canUninstall)
        }
        let third = try #require(model.entry("notes"))
        #expect(!third.bundled)
        #expect(third.canUninstall)

        // Plugin text goes through the one display exit.
        let graphEntry = try #require(model.entry("graph"))
        #expect(!graphEntry.displayRuntime.contains("sk-abcdefghijklmnopqrstuvwx"))
        #expect(graphEntry.displayRuntime.contains("[REDACTED]"))
        #expect(!graphEntry.displayRuntime.unicodeScalars.contains { $0.value < 32 })
        let scheduleEntry = try #require(model.entry("schedule"))
        #expect(!scheduleEntry.displayName.unicodeScalars.contains { $0.value == 27 })

        // Modules that are not ready refuse before building a request.
        #expect(model.run(.distribution) == false)
        #expect(model.run(.healthRepair) == false)
        var writes = await transport.writes()
        #expect(writes.isEmpty)

        // Revoking the last grant is one write; the builtins stay listed and
        // there is no uninstall route in the model at all.
        model.toggleGrant("schedule", "events.emit")
        await transport.queue("PATCH", "/v1/plugins/schedule",
                              [try reply(try pluginJSON("schedule", name: "Schedule", enabled: true,
                                                        grants: [], permissions: ["events.emit"], revision: 3))])
        await model.save("schedule")
        writes = await transport.writes()
        #expect(writes.map(\.method) == ["PATCH"])
        #expect(writes.allSatisfy { $0.method != "DELETE" })
        #expect(model.entry("schedule")?.grants.isEmpty == true)
        #expect(model.entry("schedule")?.bundled == true)

        // Reload still returns both bundled plugins from the service.
        await transport.queue("GET", "/v1/plugins", [try reply(page([schedule, graph, other]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([]))])
        await model.reload()
        #expect(model.plugins.contains { $0.id == "graph" && $0.bundled })
        #expect(model.plugins.contains { $0.id == "schedule" && $0.bundled })
        writes = await transport.writes()
        #expect(writes.count == 1)
    }

    @MainActor @Test func pluginPresentationAndPlanWarnings() async throws {
        let transport = SettingsTransport()
        let dingtalk = try pluginJSON("dingtalk", name: "DingTalk Synthetic Source")
        let graph = try pluginJSON("graph", name: "Graph")
        let workspace = try pluginJSON("workspace", name: "工作空间规约", enabled: false,
                                       permissions: ["actions.invoke"])
        let schedule = try pluginJSON("schedule", name: "Schedule", enabled: true,
                                      grants: ["events.emit"], permissions: ["events.emit"])
        await transport.queue("GET", "/v1/plugins", [try reply(page([dingtalk, graph, workspace, schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()

        #expect(model.settingsPlugins.map(\.id) == ["graph", "workspace", "schedule"])
        #expect(model.diagnosticPlugins.map(\.id) == ["dingtalk"])
        #expect(model.diagnosticPlugins.first?.displayName == "钉钉测试来源（合成数据）")
        #expect(model.entry("graph")?.displayName == "项目")
        #expect(model.entry("schedule")?.displayName == "定时")
        #expect(model.entry("workspace")?.displayName == "工作空间")
        #expect(model.entry("workspace")?.bundled == true)
        #expect(model.entry("workspace")?.canUninstall == false)
        #expect(model.entry("workspace")?.displayPermissions == ["执行动作"])
        #expect(model.entry("schedule")?.displayPermissions == ["发事件"])

        model.startNewPlan()
        let daily = try #require(model.planDraft)
        #expect(model.planWarning(for: daily) == nil)
        model.updatePlanDraft(kind: "health")
        let health = try #require(model.planDraft)
        #expect(model.planWarning(for: health) == "工作空间插件还没开，到点不会检查")
        model.setEnabled("schedule", false)
        await transport.queue("PATCH", "/v1/plugins/schedule", [
            try reply(try pluginJSON("schedule", name: "Schedule", enabled: false,
                                     grants: ["events.emit"], permissions: ["events.emit"], revision: 2)),
        ])
        await model.save("schedule")
        #expect(model.planWarning(for: daily) == "定时插件还没开，计划到点不会跑")
    }

    @MainActor @Test func collapsingMoreDoesNotChangeWeeklySchedule() async throws {
        let transport = SettingsTransport()
        await transport.queue("GET", "/v1/plugins", [try reply(page([try pluginJSON("schedule")]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [
            try reply(page([planJSON(id: "weekly", schedule: "15 9 * * 1", timezone: "Europe/London")])),
        ])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        model.beginPlanReschedule("weekly")
        model.setPlanMoreExpanded(true)
        let host = reworkHost(model)
        #expect(reworkFields(in: host).contains { $0.placeholderString == "要写五段，例如 0 8 * * *" })
        model.setPlanMoreExpanded(false)
        host.layoutSubtreeIfNeeded()
        #expect(model.planDraft?.schedule == "15 9 * * 1")
        #expect(model.planDraft?.form.frequency == .weekly)
        model.setPlanMoreExpanded(true)
        model.updateCustomPlanSchedule("15 9 * * 2")
        model.setPlanMoreExpanded(false)
        #expect(model.planDraft?.schedule == "15 9 * * 2")
        #expect(model.planDraft?.form.frequency == .custom)
        withExtendedLifetime(host) {}
    }

    @MainActor @Test func savedPlansAndRescheduleShowTheirTimezones() async throws {
        let transport = SettingsTransport()
        await transport.queue("GET", "/v1/plugins", [try reply(page([try pluginJSON("schedule")]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([
            planJSON(id: "taipei", schedule: "0 9 * * *", timezone: "Asia/Taipei"),
            planJSON(id: "london", schedule: "0 9 * * *", timezone: "Europe/London"),
        ]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        let taipei = try #require(model.plans.first { $0.id == "taipei" })
        let london = try #require(model.plans.first { $0.id == "london" })
        #expect(taipei.scheduleLabel(localTimezone: "Asia/Taipei") == "每天 09:00")
        #expect(taipei.scheduleLabel(localTimezone: "Europe/London") == "每天 09:00（Asia/Taipei）")
        #expect(london.scheduleLabel(localTimezone: "Asia/Taipei") == "每天 09:00（Europe/London）")
        #expect(london.scheduleLabel(localTimezone: "Europe/London") == "每天 09:00")
        model.beginPlanReschedule("london")
        #expect(model.planDraft?.displayTimezone == "Europe/London")
    }

    @MainActor @Test func simpleSchedulingCanBeRestoredFromACustomExpression() async throws {
        let (client, directory) = try makeSettingsClient(SettingsTransport())
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        model.startNewPlan()
        model.updateCustomPlanSchedule("17 6 * * 3")
        #expect(model.planDraft?.form.frequency == .custom)
        model.useSimplePlanSchedule()
        #expect(model.planDraft?.form.frequency == .weekly)
        #expect(model.planDraft?.form.weekday == 3)
        #expect(model.planDraft?.schedule == "17 6 * * 3")
        #expect(!model.planMoreExpanded)

        model.updateCustomPlanSchedule("20 7 * * 2,3")
        model.useSimplePlanSchedule()
        #expect(model.planDraft?.form.frequency == .daily)
        #expect(model.planDraft?.schedule == "20 7 * * *")
        #expect(!model.planMoreExpanded)
    }

    @MainActor @Test func savingPluginChangesKeepsUnconfirmedAndRejectedDrafts() async throws {
        let transport = SettingsTransport()
        let demo = try pluginJSON("demo", grants: ["events.emit"],
                                  permissions: ["events.emit", "tasks.project"], runtime: "disconnected")
        let graph = try pluginJSON("graph")
        let workspace = try pluginJSON("workspace")
        await transport.queue("GET", "/v1/plugins", [try reply(page([demo, graph, workspace]))])
        await transport.queue("PATCH", "/v1/plugins/demo", [
            try reply(try pluginJSON("demo", enabled: false, grants: ["events.emit"],
                                     permissions: ["events.emit", "tasks.project"], revision: 2,
                                     runtime: "disconnected")),
        ])
        await transport.queue("PATCH", "/v1/plugins/graph", [
            try reply(try pluginJSON("graph", enabled: false, revision: 2)),
        ])
        await transport.loseNextResponse("PATCH", "/v1/plugins/graph")
        await transport.queue("PATCH", "/v1/plugins/workspace", [
            SettingsTransport.Reply(status: 409, body: errorData("CONFLICT")),
        ])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()

        #expect(model.entry("demo")?.enabled == true)
        #expect(model.entry("demo")?.runtimeLabel == "未连接")
        #expect(model.grantIsEnabled("demo", "events.emit"))
        #expect(!model.grantIsEnabled("demo", "tasks.project"))
        for id in ["demo", "graph", "workspace"] { model.setEnabled(id, false) }
        #expect(model.pluginSaveTitle == "保存改动")
        await model.savePluginChanges()
        #expect(model.entry("demo")?.enabled == false)
        #expect(model.entry("demo")?.runtimeLabel == "未连接")
        #expect(model.dirtyPluginIDs == ["graph", "workspace"])
        #expect(model.conflicts["workspace"]?.detail == "HTTP 409 · CONFLICT")
        #expect(model.pluginSaveTitle == "再试一次")

        model.discard("workspace")
        await model.savePluginChanges()
        let writes = await transport.writes()
        #expect(writes.map(\.path) == ["/v1/plugins/demo", "/v1/plugins/graph",
                                      "/v1/plugins/workspace", "/v1/plugins/graph"])
        if writes.count == 4 {
            #expect(writes[1].key != nil)
            #expect(writes[1].key == writes[3].key)
            #expect(writes[1].body == writes[3].body)
            #expect(writes[1].ifMatch == writes[3].ifMatch)
        }
        #expect(model.dirtyPluginIDs.isEmpty)

        model.setEnabled("demo", true)
        model.setEnabled("graph", true)
        #expect(model.discardPluginChanges())
        #expect(model.dirtyPluginIDs.isEmpty)
        #expect(await transport.writes().count == 4)
    }

    @MainActor @Test func unconfirmedSavesOfferRetryOfOriginalBodies() async throws {
        let transport = SettingsTransport()
        let graph = try pluginJSON("graph", enabled: true)
        let schedule = try pluginJSON("schedule", enabled: true, grants: ["events.emit"], permissions: ["events.emit"])
        await transport.queue("GET", "/v1/plugins", [try reply(page([graph, schedule]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()

        model.setEnabled("graph", false)
        await transport.queue("PATCH", "/v1/plugins/graph", [try reply(try pluginJSON("graph", enabled: false, revision: 2))])
        await transport.loseNextResponse("PATCH", "/v1/plugins/graph")
        await model.save("graph")
        model.setEnabled("graph", true)
        var host = reworkHost(model)
        #expect(model.saveTitle(for: "graph") == "再试一次")
        await model.save("graph")
        var writes = await transport.writes().filter { $0.method == "PATCH" }
        #expect(writes.count == 2)
        if writes.count == 2 {
            #expect(writes[0].key == writes[1].key)
            #expect(writes[0].body == writes[1].body)
        }

        model.startNewPlan()
        model.updatePlanDraft(id: "retry-plan", schedule: "15 9 * * 1")
        await transport.queue("POST", "/v1/plugins/schedule/plans", [
            try reply(planJSON(id: "retry-plan", schedule: "15 9 * * 1"), status: 201),
        ])
        await transport.loseNextResponse("POST", "/v1/plugins/schedule/plans")
        await model.savePlan()
        model.updatePlanDraft(schedule: "20 10 * * *")
        host = reworkHost(model)
        #expect(model.planSaveTitle == "再试一次")
        await model.savePlan()
        writes = await transport.writes().filter { $0.method == "POST" }
        #expect(writes.count == 2)
        if writes.count == 2 {
            #expect(writes[0].key == writes[1].key)
            #expect(writes[0].body == writes[1].body)
        }
        withExtendedLifetime(host) {}
    }

    @MainActor @Test func confirmationWatermarkIsLabelledAsNominalSlot() async throws {
        let transport = SettingsTransport()
        var catchUp = planJSON(id: "catch-up")
        catchUp["last_confirmed_nominal_utc"] = "2026-12-09T10:15:00Z"
        var london = planJSON(id: "london", timezone: "Europe/London")
        london["last_confirmed_nominal_utc"] = "2026-12-09T10:15:00Z"
        let unconfirmed = planJSON(id: "unconfirmed")
        await transport.queue("GET", "/v1/plugins", [try reply(page([try pluginJSON("schedule")]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [try reply(page([catchUp, london, unconfirmed]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        #expect(model.plans.first { $0.id == "catch-up" }?.displayConfirmedLabel
                == "上次运行：12月9日 18:15（计划时间）")
        #expect(model.plans.first { $0.id == "london" }?.displayConfirmedLabel
                == "上次运行：12月9日 10:15（计划时间）")
        #expect(model.plans.first { $0.id == "unconfirmed" }?.displayConfirmedLabel == "尚未运行")
    }

    @MainActor @Test func unsavedCloseCanCancelOrDiscardWithoutWrites() async throws {
        let transport = SettingsTransport()
        let graph = try pluginJSON("graph", enabled: true)
        await transport.queue("GET", "/v1/plugins", [try reply(page([graph]))])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let state = ShellState(preferences: ShellPreferences(defaults: defaults))
        state.showsSettings = true
        let presentation = SettingsPresentation()

        model.setEnabled("graph", false)
        presentation.requestClose(state: state, model: model)
        #expect(state.showsSettings)
        #expect(presentation.showsUnsavedCloseAlert)
        #expect(presentation.unsavedCloseTitle(model) == "项目的改动还没保存")
        presentation.cancelClose()
        #expect(!presentation.showsUnsavedCloseAlert)
        #expect(state.showsSettings)
        #expect(model.isDirty("graph"))
        #expect(await transport.writes().isEmpty)

        presentation.requestClose(state: state, model: model)
        presentation.discardAndClose(state: state, model: model)
        #expect(!state.showsSettings)
        #expect(!model.isDirty("graph"))
        #expect(await transport.writes().isEmpty)

        state.showsSettings = true
        model.setEnabled("graph", false)
        await transport.queue("PATCH", "/v1/plugins/graph", [
            try reply(try pluginJSON("graph", enabled: false, revision: 2)),
        ])
        await transport.loseNextResponse("PATCH", "/v1/plugins/graph")
        await model.save("graph")
        model.setEnabled("graph", true)
        #expect(await transport.writes().count == 1)
        presentation.requestClose(state: state, model: model)
        presentation.discardAndClose(state: state, model: model)
        #expect(!state.showsSettings)
        #expect(!model.hasUnsavedChanges)
        #expect(await transport.writes().count == 1)

        state.showsSettings = true
        model.startNewPlan()
        presentation.requestClose(state: state, model: model)
        #expect(presentation.unsavedCloseTitle(model) == "定时计划还没保存")
        presentation.discardAndClose(state: state, model: model)
        #expect(!state.showsSettings)
        #expect(model.planDraft == nil)
        #expect(model.plans.isEmpty)
        #expect(await transport.writes().count == 1)
    }

    @MainActor @Test func latePlanReplayDoesNotReplaceNewerRevision() async throws {
        let transport = SettingsTransport()
        await transport.queue("GET", "/v1/plugins", [try reply(page([try pluginJSON("schedule")]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [
            try reply(page([planJSON(id: "moving", schedule: "5 0 * * *", revision: 1)])),
        ])
        let (client, directory) = try makeSettingsClient(transport)
        defer { try? FileManager.default.removeItem(at: directory) }
        let model = PluginSettingsModel(client: client)
        await model.reload()
        model.beginPlanReschedule("moving")
        model.updatePlanDraft(schedule: "20 0 * * *")
        await transport.queue("PATCH", "/v1/plugins/schedule/plans/moving", [
            try reply(planJSON(id: "moving", schedule: "20 0 * * *", revision: 2)),
        ])
        await transport.loseNextResponse("PATCH", "/v1/plugins/schedule/plans/moving")
        await model.savePlan()

        await transport.queue("GET", "/v1/plugins", [try reply(page([try pluginJSON("schedule")]))])
        await transport.queue("GET", "/v1/plugins/schedule/plans", [
            try reply(page([planJSON(id: "moving", schedule: "30 0 * * *", revision: 3)])),
        ])
        await model.reload()
        #expect(model.plans.first?.revision == 3)
        await model.savePlan()
        #expect(model.plans.first?.revision == 3)
        #expect(model.plans.first?.schedule == "30 0 * * *")
    }
}

/// Real service, real Graph and schedule plugins, real settings API. The
/// private M4 clock keeps the two nominal slots deterministic.
@MainActor
private func assertRealScheduleHost() async throws {
    let fixture = try SettingsLiveFixture()
    do {
        let transport = WriteCountingTransport()
        let client = try APIClient(baseURL: fixture.base, tokenFile: fixture.token, transport: transport)
        let model = PluginSettingsModel(client: client)
        let observer = Task { await model.observeWhileOpen() }
        defer { observer.cancel() }
        #expect(await settingsEventually { model.entry("schedule") != nil && !model.loading })
        #expect(await settingsEventually { await transport.connections() >= 1 })
        #expect(model.loadFailure == nil)
        #expect(model.entry("graph")?.bundled == true)
        #expect(model.entry("schedule")?.bundled == true)

        // Edit then cancel: no write reaches the service.
        model.startNewPlan()
        model.updatePlanDraft(id: "settings-probe", kind: "daily",
                              schedule: "5 0 * * *", timezone: "Asia/Taipei")
        model.cancelPlanDraft()
        let cancelled = await transport.count()
        #expect(cancelled == 0)

        // Edit the form to the new slot and save once.
        model.startNewPlan()
        model.updatePlanDraft(id: "settings-probe", kind: "daily",
                              schedule: "20 0 * * *", timezone: "Asia/Taipei")
        await model.savePlan()
        #expect(model.planMessage == nil)
        let saved = await transport.count()
        #expect(saved == 1)
        #expect(model.plans.contains { $0.id == "settings-probe" && $0.schedule == "20 0 * * *" })

        // A second client creates a new plan, then the actual service restarts.
        // The already-open model must discover it through the stream reconnect.
        struct CreatePlan: Encodable, Sendable {
            let id = "reconnect-plan", kind = "daily", schedule = "50 0 * * *", timezone = "Asia/Taipei"
        }
        _ = try await client.write(["v1", "plugins", "schedule", "plans"], body: CreatePlan(),
                                   key: UUID().uuidString, as: SchedulePlanEntry.self)
        try fixture.command("restart")
        #expect(await settingsEventually { await transport.connections() >= 2 })
        #expect(await settingsEventually { model.plans.contains { $0.id == "reconnect-plan" } })
        #expect(model.plans.contains { $0.id == "settings-probe" && $0.schedule == "20 0 * * *" })

        // Cross the old slot first, then the new one.
        let early = try fixture.command("tick", ["utc": "2026-11-22T16:05:00Z"])
        #expect(early["idle"] as? Bool == true)
        let before = try #require(try fixture.command("scheduled")["items"] as? [[String: Any]])
        #expect(before.isEmpty)

        let due = try fixture.command("tick", ["utc": "2026-11-22T16:20:00Z"])
        #expect(due["idle"] as? Bool == true)
        let after = try #require(try fixture.command("scheduled")["items"] as? [[String: Any]])
        #expect(after.count == 1)
        #expect(after.first?["plan_id"] as? String == "settings-probe")
        #expect(after.first?["nominal_utc"] as? String == "2026-11-22T16:20:00Z")
        try fixture.stop()
    } catch {
        try? fixture.stop()
        throw error
    }
}

/// Real service, real schedule plugin. One saved plan keeps its id through the
/// change; after a restart the clock crosses the old slot, then the new one.
@MainActor
private func assertRealReschedule() async throws {
    let fixture = try SettingsLiveFixture()
    do {
        let transport = WriteCountingTransport()
        let client = try APIClient(baseURL: fixture.base, tokenFile: fixture.token, transport: transport)
        let model = PluginSettingsModel(client: client)
        let observer = Task { await model.observeWhileOpen() }
        defer { observer.cancel() }
        #expect(await settingsEventually { model.entry("schedule") != nil && !model.loading })
        #expect(model.loadFailure == nil)

        // Register the plan at the old slot through the form.
        model.startNewPlan()
        model.updatePlanDraft(id: "reschedule-probe", kind: "daily",
                              schedule: "5 0 * * *", timezone: "Asia/Taipei")
        await model.savePlan()
        #expect(model.planMessage == nil)
        #expect(await transport.count() == 1)
        #expect(model.plans.contains { $0.id == "reschedule-probe" && $0.schedule == "5 0 * * *" && $0.revision == 1 })

        // Open the saved plan, change its time, cancel: still one write in total.
        model.beginPlanReschedule("reschedule-probe")
        model.updatePlanDraft(schedule: "20 0 * * *")
        model.cancelPlanDraft()
        #expect(await transport.count() == 1)
        #expect(model.plans.first(where: { $0.id == "reschedule-probe" })?.schedule == "5 0 * * *")

        // Save the change: one PATCH on the same plan id.
        model.beginPlanReschedule("reschedule-probe")
        model.updatePlanDraft(schedule: "20 0 * * *")
        await model.savePlan()
        #expect(model.planMessage == nil)
        #expect(await transport.count() == 2)
        let changed = model.plans.first(where: { $0.id == "reschedule-probe" })
        #expect(changed?.schedule == "20 0 * * *")
        #expect(changed?.revision == 2)

        // The actual service restarts and reads back the changed plan.
        try fixture.command("restart")
        #expect(await settingsEventually { await transport.connections() >= 2 })
        #expect(await settingsEventually {
            model.plans.contains { $0.id == "reschedule-probe" && $0.schedule == "20 0 * * *" && $0.revision == 2 }
        })

        // Cross the old slot first, then the new one.
        let early = try fixture.command("tick", ["utc": "2026-11-22T16:05:00Z"])
        #expect(early["idle"] as? Bool == true)
        let before = try #require(try fixture.command("scheduled")["items"] as? [[String: Any]])
        #expect(before.isEmpty)

        let due = try fixture.command("tick", ["utc": "2026-11-22T16:20:00Z"])
        #expect(due["idle"] as? Bool == true)
        let after = try #require(try fixture.command("scheduled")["items"] as? [[String: Any]])
        #expect(after.count == 1)
        #expect(after.first?["plan_id"] as? String == "reschedule-probe")
        #expect(after.first?["nominal_utc"] as? String == "2026-11-22T16:20:00Z")
        try fixture.stop()
    } catch {
        try? fixture.stop()
        throw error
    }
}
