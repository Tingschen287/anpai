import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

// Only a synthetic service, Graph projects, and the fake connector run here.
private let actionLiveDriver = #"""
import json, sys
from pathlib import Path
repo, root = map(Path, sys.argv[1:])
sys.path[:0] = [str(repo / 'tests/acceptance/m3'), str(repo)]
import support
from core.testing.control import call

case = None
def hook(cmd, **values):
    result = call(root / 'data/run/test/control.sock', {'op': 'm4', 'cmd': cmd, **values}, timeout=60)
    if not result.get('ok'): raise RuntimeError('m4 control failed')
    return result
def wake(action, **values):
    return case.m3('wake', action=action, **values)
def set_graph(grants):
    info = case.http('GET', '/v1/plugins/graph')
    case.http('PATCH', '/v1/plugins/graph', {'enabled': True, 'grants': grants}, 200,
              {'If-Match': '"%d"' % info['revision']})
def host_query(call):
    argv = [str(item) for item in call.get('argv') or []]
    return bool(argv) and Path(argv[0]).name == 'ps' and (
        (argv[1:2] == ['-p'] and
         argv[3:] == ['-o', 'pgid=', '-o', 'lstart=', '-o', 'stat=']) or
        argv[1:] == ['-axo', 'pid=,ppid=,pgid=,uid=,stat='])
def action_process(call):
    if call.get('kind') != 'subprocess.Popen': return None
    argv = call.get('argv') or []
    if argv[:3] != [sys.executable, '-I', '-B']: return None
    controller = str(repo / 'project-control/projectctl.py')
    if controller in argv:
        index = argv.index(controller)
        if argv[index + 1:index + 2] == ['--project'] and \
                argv[index + 3:index + 6] == ['--format', 'json', 'start']:
            return 'graph.start'
    if argv[3:5] == [str(repo / 'core/testing/fake_claude.py'), '--state']:
        return 'connector.launch'
    return None
def action_process_counts(calls):
    processes = [call for call in calls
                 if call.get('kind') == 'subprocess.Popen' and not host_query(call)]
    kinds = [action_process(call) for call in processes]
    counts = {name: kinds.count(name) for name in ('graph.start', 'connector.launch')}
    counts['subprocess.Popen'] = len(processes)
    return counts
def check_action_process_counts():
    controller = str(repo / 'project-control/projectctl.py')
    fake = str(repo / 'core/testing/fake_claude.py')
    python = [sys.executable, '-I', '-B']
    popen = lambda argv: {'kind': 'subprocess.Popen', 'argv': argv}
    calls = [popen(['ps', '-p', '123', '-o', 'pgid=', '-o', 'lstart=', '-o', 'stat=']),
             popen(['ps', '-axo', 'pid=,ppid=,pgid=,uid=,stat=']),
             popen(['ps', '-p', '123', '-o', 'stat=']),
             popen(['/bin/echo', 'background']),
             popen(python + [controller, '--project', 'fixture', '--format', 'json', 'read-node']),
             popen(python + [controller, '--project', 'fixture', '--format', 'json', 'start', 'build']),
             popen(python + [fake, '--state', 'fixture'])]
    expected = {'graph.start': 1, 'connector.launch': 1, 'subprocess.Popen': 5}
    repeated = {'graph.start': 2, 'connector.launch': 2, 'subprocess.Popen': 7}
    if [host_query(call) for call in calls] != [True, True, False, False, False, False, False] or \
            action_process_counts(calls) != expected or action_process_counts(calls + calls[-2:]) != repeated:
        raise RuntimeError('action process counter did not self-test')
try:
    check_action_process_counts()
    cfg = support.driver.configure(root, 'm4')
    case = support.Case()
    case.root, case.timeout, case.cfg, case.base = root, 60, cfg, cfg['base_url']
    case.control('launch_service')
    fixtures = hook('setup', point='05')['fixture']
    hook('step', name='rework')
    schema = {'type': 'object', 'properties': {}, 'required': [], 'additionalProperties': False}
    panel = {'id': 'text', 'kind': 'markdown', 'title': 'Text fixture', 'slot': 'right'}
    case.plugin([{'id': 'fixture_external', 'permissions': ['actions.invoke'],
                  'manifest': {'activation': [], 'actions': [
                      {'id': 'draft', 'title': 'Draft', 'effect': 'external', 'parameters': schema}]}},
                 *({'id': name, 'permissions': ['panels.update'], 'manifest': {'panels': [panel]}}
                   for name in ('panel_bad', 'panel_safe'))])
    case.enable('fixture_external')
    case.enable('panel_bad')
    case.enable('panel_safe')
    for name in ('panel_bad', 'panel_safe'):
        case.wait(lambda: (root / 'data/run/test/m3/p' / name / 'kick.sock').exists(), 'plugin ready')
    wake('catalog', items=[{'key': ['plugin', 'fixture_external', 'draft'], 'effect': 'external',
                            'outcome': 'allow', 'parameters': schema}])
    probe = wake('install_probe')
    if not probe['selftest'] or not all(v == 1 for v in probe['selftest'].values()):
        raise RuntimeError('effect probe did not self-test')
    print(json.dumps({'base': cfg['base_url'], 'token_file': cfg['token_file'],
                      'project': fixtures['legal']['project'], 'node': fixtures['legal']['node']}), flush=True)
    for line in sys.stdin:
        try:
            command = json.loads(line)['command']
            if command == 'bad_panel':
                before = case.http('GET', '/v1/snapshot')
                case.http('GET', '/v1/plugins/panel_bad/panels/text', expected=404)
                packet = {'id': 8051, 'method': 'panel.update',
                          'params': {**panel, 'kind': 'unknown-kind', 'data': {}}}
                case.m3('f1', action='kick', id='panel_bad', patch={'emits': [packet]})
                def rejected():
                    return case.m3('f1', action='status', id='panel_bad')['status']['state'] == 'quarantined'
                case.wait(rejected, 'unknown panel rejected')
                audit = case.m3('f1', action='audit', id='panel_bad')['items']
                sent = sum(r.get('event') == 'tx' and r.get('id') == 8051 for r in audit)
                accepted = sum(r.get('event') == 'ok' and r.get('id') == 8051 and r.get('accepted') for r in audit)
                case.http('GET', '/v1/plugins/panel_bad/panels/text', expected=404)
                page = case.http('GET', '/v1/stream/events?after=%s&epoch=%s' %
                                 (before['high_watermark'], before['epoch']))
                updates = sum(r['type'] == 'panel.updated' and r['data'].get('plugin_id') == 'panel_bad'
                              for r in page['items'])
                print(json.dumps({'quarantined': True, 'sent': sent, 'accepted': accepted,
                                  'updates': updates}), flush=True)
            elif command == 'safe_panel':
                text = '<script>window.fixtureMarker=1</script> ![resource](https://example.invalid/image.png)'
                packet = {'id': 8052, 'method': 'panel.update', 'params': {**panel, 'data': {'text': text}}}
                case.m3('f1', action='kick', id='panel_safe', patch={'emits': [packet]})
                def receipt():
                    return next((r for r in case.m3('f1', action='audit', id='panel_safe')['items']
                                 if r.get('id') == 8052 and r.get('event') in ('ok', 'err')), None)
                result = case.wait(receipt, 'markdown panel receipt')
                if result.get('event') != 'ok' or not result.get('accepted'):
                    raise RuntimeError('markdown update was rejected')
                print(json.dumps({'accepted': True}), flush=True)
            elif command == 'observe':
                row = hook('observe', name='legal')['observation']
                print(json.dumps({'starts': len(row['starts']), 'runs': len(row['runs']),
                                  'launches': len(row['launches']), 'state': row['state']}), flush=True)
            elif command == 'effects':
                calls = wake('observe')['calls']
                kinds = ('plugin.request', 'socket.connect', 'socket.sendto', 'socket.sendmsg',
                         'socket.getaddrinfo', 'socket.gethostbyname', 'socket.gethostbyaddr',
                         'socket.getnameinfo', 'os.system', 'os.posix_spawn')
                counts = {k: sum(x['kind'] == k for x in calls) for k in kinds}
                counts.update(action_process_counts(calls))
                print(json.dumps(counts), flush=True)
            elif command == 'revoke':
                set_graph(['events.emit'])
                print(json.dumps({'ok': True}), flush=True)
            elif command == 'grant':
                set_graph(['events.emit', 'actions.invoke'])
                print(json.dumps({'ok': True}), flush=True)
            else: raise ValueError('unsupported command')
        except Exception as error:
            print(json.dumps({'error': type(error).__name__}), flush=True)
except Exception as error:
    print(json.dumps({'error': type(error).__name__}), flush=True)
    raise
finally:
    if case is not None: case.control('cleanup')
"""#

private enum ActionLiveError: Error { case invalid, helper, timedOut }

private final class ActionLiveFixture {
    let root: URL
    let base: URL
    let token: URL
    let project: String
    let node: String
    private let process = Process()
    private let input: FileHandle
    private let output: FileHandle

    init() throws {
        let env = ProcessInfo.processInfo.environment
        let repo = env["ANPAI_M4_PRODUCT_ROOT"].map { URL(fileURLWithPath: $0) }
            ?? URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
                .deletingLastPathComponent().deletingLastPathComponent()
        // A short root also keeps macOS Unix-domain socket paths under their limit.
        root = try TestScratch.directory(fallback: URL(fileURLWithPath: "/private/tmp"))
            .appendingPathComponent("pa-" + UUID().uuidString.prefix(8))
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
        input = stdin.fileHandleForWriting; output = stdout.fileHandleForReading
        process.executableURL = URL(fileURLWithPath: python)
        process.arguments = ["-B", "-c", actionLiveDriver, repo.path, root.path]
        process.currentDirectoryURL = repo
        process.environment = ["HOME": root.path, "TMPDIR": root.path, "LC_ALL": "C",
                               "PATH": guards.path + ":/usr/bin:/bin:/usr/sbin:/sbin",
                               "PYTHONDONTWRITEBYTECODE": "1"]
        if let selected = env["ANPAI_TEST_TMP_ROOT"] { process.environment?["ANPAI_TEST_TMP_ROOT"] = selected }
        process.standardInput = stdin; process.standardOutput = stdout; process.standardError = FileHandle.nullDevice
        try process.run()
        do {
            let result = try Self.read(output)
            guard let address = result["base"] as? String, let url = URL(string: address),
                  let tokenPath = result["token_file"] as? String,
                  let project = result["project"] as? String, let node = result["node"] as? String else {
                throw ActionLiveError.invalid
            }
            base = url; token = URL(fileURLWithPath: tokenPath); self.project = project; self.node = node
        } catch {
            try? input.close(); process.waitUntilExit(); try? FileManager.default.removeItem(at: root)
            throw error
        }
    }

    @discardableResult func command(_ name: String) throws -> [String: Any] {
        var data = try JSONSerialization.data(withJSONObject: ["command": name]); data.append(10)
        try input.write(contentsOf: data)
        let result = try Self.read(output)
        guard result["error"] == nil else { throw ActionLiveError.helper }
        return result
    }

    func stop() throws {
        try input.close(); process.waitUntilExit()
        guard process.terminationStatus == 0 else { throw ActionLiveError.helper }
        try FileManager.default.removeItem(at: root)
    }

    private static func read(_ input: FileHandle) throws -> [String: Any] {
        var data = Data()
        while let byte = try input.read(upToCount: 1), !byte.isEmpty {
            if byte[0] == 10 { break }
            data.append(byte)
            if data.count > 20_000 { throw ActionLiveError.invalid }
        }
        guard let result = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw ActionLiveError.invalid
        }
        return result
    }
}

/// A real HTTP response is lost only after the service has produced it.
private actor DropCommittedReply: APITransport {
    private let local: any APITransport
    private var drop = true
    private(set) var keys: [String?] = []
    init(local: any APITransport = APILocalTransport()) { self.local = local }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        keys.append(request.value(forHTTPHeaderField: "Idempotency-Key"))
        let reply = try await local.data(for: request)
        if drop && reply.1.statusCode == 201 {
            drop = false
            throw URLError(.networkConnectionLost)
        }
        return reply
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        try await local.socket(for: request)
    }
}

private struct SpoofedAction: Encodable, Sendable {
    let target: AnpaiAPI.ActionTarget
    let action = "draft"
    let arguments: [String: AnpaiAPI.JSONValue] = [:]
    let effect = "local"
}

private struct ActionLiveHistory: Decodable, Sendable {
    let items: [AnpaiAPI.Action]
}

private final class ResourceRequestCounter: @unchecked Sendable {
    private let lock = NSLock()
    private var value = 0
    func increment() { lock.lock(); value += 1; lock.unlock() }
    func count() -> Int { lock.lock(); defer { lock.unlock() }; return value }
}

/// Intercepts the synthetic URL without contacting it. This observes the URL
/// Loading System only; it does not claim to test a mounted window or WebKit.
/// Requests are counted per host, and a host is one test's probe identity: the
/// real host's checks read `ResourceProbe.realHost`, and a stand-in view reads
/// under a host of its own test. A request one test makes is never added to a
/// total that another suite is observing in parallel.
private final class ResourceURLProbe: URLProtocol, @unchecked Sendable {
    static let realHost = "example.invalid"
    private static let totals = ResourceRequestTotals()

    static func requests(to host: String) -> ResourceRequestCounter { totals.counter(host) }

    override class func canInit(with request: URLRequest) -> Bool {
        guard let host = request.url?.host, host == realHost || host.hasSuffix("." + realHost) else { return false }
        requests(to: host).increment()
        return true
    }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() { client?.urlProtocol(self, didFailWithError: URLError(.cancelled)) }
    override func stopLoading() {}
}

private final class ResourceRequestTotals: @unchecked Sendable {
    private let lock = NSLock()
    private var counters: [String: ResourceRequestCounter] = [:]
    func counter(_ host: String) -> ResourceRequestCounter {
        lock.lock(); defer { lock.unlock() }
        if let kept = counters[host] { return kept }
        let made = ResourceRequestCounter()
        counters[host] = made
        return made
    }
}

/// The probe is registered process-wide while a real-host window is open. Windows of parallel suites can
/// overlap, so it stays registered until the last open window closes: one suite ending its window never takes
/// the probe away from a window another suite still has open.
private final class ResourceProbeWindows: @unchecked Sendable {
    private static let shared = ResourceProbeWindows()
    private let lock = NSLock()
    private var open = 0

    static func hold() throws { try shared.enter() }
    static func release() { shared.leave() }

    private func enter() throws {
        lock.lock(); defer { lock.unlock() }
        if open == 0, !URLProtocol.registerClass(ResourceURLProbe.self) { throw ActionLiveError.invalid }
        open += 1
    }
    private func leave() {
        lock.lock(); defer { lock.unlock() }
        open -= 1
        if open == 0 { URLProtocol.unregisterClass(ResourceURLProbe.self) }
    }
}

/// One test's probe identity: the host its resource URL is requested from, and the total of requests made to it.
private struct ResourceProbe {
    let host: String
    /// The host of the real fixture's markdown. The real-host checks read this total.
    static let realHost = ResourceProbe(host: ResourceURLProbe.realHost)
    /// A total of the named test's own.
    init(_ test: String) { host = "\(test).\(ResourceURLProbe.realHost)" }
    private init(host: String) { self.host = host }
    var url: URL { URL(string: "https://\(host)/image.png")! }
    var requests: Int { ResourceURLProbe.requests(to: host).count() }
}

private struct PanelReadCounts: Equatable {
    let panel: Int
    let resources: Int

    /// `probe` names whose resource total is read: the real host's, unless a test reads its own.
    static func sample(_ transport: DropCommittedReply, probe: ResourceProbe = .realHost) async -> Self {
        await Self(panel: transport.keys.count, resources: probe.requests)
    }
}

/// Evaluates an unmounted panel view's body and checks, after `window`, that neither the panel route nor the
/// real host's resource was read. The real host keeps its original 50ms window; the interleaving test below
/// supplies the window itself, so the read it releases lands inside by construction rather than by timing.
@MainActor
private func assertBodyStartsNoReads(_ panel: PluginPanel, client: APIClient, transport: DropCommittedReply,
                                     window: () async throws -> Void = { try await Task.sleep(for: .milliseconds(50)) }) async throws {
    try ResourceProbeWindows.hold()
    defer { ResourceProbeWindows.release() }
    let readsBefore = await PanelReadCounts.sample(transport)
    let noWindowView = PluginPanelView(panel: panel, actions: PanelActionStore(client: client))
    _ = noWindowView.body
    // Keep the original observation window. The source guard also catches deferred work at registration.
    try await window()
    #expect(await PanelReadCounts.sample(transport) == readsBefore)
}

@MainActor
func assertRealPluginActionHost() async throws {
        let fixture = try ActionLiveFixture()
        do {
            let rejectedPanel = try fixture.command("bad_panel")
            #expect(rejectedPanel["quarantined"] as? Bool == true)
            #expect(rejectedPanel["sent"] as? Int == 1 && rejectedPanel["accepted"] as? Int == 0
                    && rejectedPanel["updates"] as? Int == 0)
            try fixture.command("safe_panel")
            let panelTransport = DropCommittedReply()
            let panelClient = try APIClient(baseURL: fixture.base, tokenFile: fixture.token, transport: panelTransport)
            let received = try await panelClient.get(["v1", "plugins", "panel_safe", "panels", "text"],
                                                     as: AnpaiAPI.Panel.self)
            let panel = try PluginPanel(update: .init(plugin_id: "panel_safe", panel: received))
            guard case .markdown(let text) = panel.content else { throw ActionLiveError.invalid }
            #expect(text == "<script>window.fixtureMarker=1</script> ![resource](https://example.invalid/image.png)")
            try await assertBodyStartsNoReads(panel, client: panelClient, transport: panelTransport)

            let transport = DropCommittedReply()
            let client = try APIClient(baseURL: fixture.base, tokenFile: fixture.token, transport: transport)
            let actions = PanelActionStore(client: client)
            let request = PanelActionRequest.rerun(projectID: fixture.project, nodeID: fixture.node, expectedAttempt: 1)
            let before = try fixture.command("observe")
            let effectsBefore = try fixture.command("effects")
            #expect(before["starts"] as? Int == 0 && before["runs"] as? Int == 0 && before["launches"] as? Int == 0)
            actions.press(request)
            actions.press(request)
            await actions.waitForIdle()
            guard case .failed = actions.phase(request.key) else { throw ActionLiveError.invalid }
            var committed = try fixture.command("observe")
            for _ in 0..<100 where committed["launches"] as? Int != 1 {
                try await Task.sleep(for: .milliseconds(50))
                committed = try fixture.command("observe")
            }
            #expect(committed["starts"] as? Int == 1 && committed["runs"] as? Int == 1
                    && committed["launches"] as? Int == 1)
            actions.retry(request)
            await actions.waitForIdle()
            guard case .succeeded(let replay) = actions.phase(request.key) else { throw ActionLiveError.invalid }
            #expect(replay.executed && !replay.shadow)
            let keys = await transport.keys
            #expect(keys.count == 2 && keys[0] != nil && keys[0] == keys[1])
            let repeated = try fixture.command("observe")
            #expect(repeated["starts"] as? Int == 1 && repeated["runs"] as? Int == 1
                    && repeated["launches"] as? Int == 1)
            let afterRerun = try fixture.command("effects")
            for kind in ["plugin.request", "graph.start", "connector.launch"] {
                #expect((afterRerun[kind] as? Int ?? -1) - (effectsBefore[kind] as? Int ?? -1) == 1)
            }

            // The old button must reflect current authorization and stale Graph state.
            try fixture.command("revoke")
            actions.press(request); await actions.waitForIdle()
            guard case .failed(let revoked) = actions.phase(request.key) else { throw ActionLiveError.invalid }
            #expect(revoked.message.contains("HTTP 403"))
            try fixture.command("grant")
            actions.press(request); await actions.waitForIdle()
            guard case .failed(let stale) = actions.phase(request.key) else { throw ActionLiveError.invalid }
            #expect(stale.message.contains("HTTP 409"))
            let missing = PanelActionRequest.button(pluginID: "fixture_external", panelID: "p",
                button: PluginPanel.ActionButton(id: "missing", title: "Missing", action: "missing"))
            actions.press(missing); await actions.waitForIdle()
            guard case .failed(let notFound) = actions.phase(missing.key) else { throw ActionLiveError.invalid }
            #expect(notFound.message.contains("HTTP 404"))
            let denied = try fixture.command("observe")
            #expect(denied["starts"] as? Int == 1 && denied["runs"] as? Int == 1 && denied["launches"] as? Int == 1)

            let shadow = PanelActionRequest.button(pluginID: "fixture_external", panelID: "p",
                button: PluginPanel.ActionButton(id: "draft", title: "Draft", action: "draft"))
            let beforeShadow = try fixture.command("effects")
            actions.press(shadow); await actions.waitForIdle()
            guard case .succeeded(let draft) = actions.phase(shadow.key) else { throw ActionLiveError.invalid }
            #expect(draft.shadow && !draft.executed && draft.effect == "external")
            let afterShadow = try fixture.command("effects")
            for (key, value) in beforeShadow {
                #expect(value as? Int == afterShadow[key] as? Int)
            }
            let direct = try APIClient(baseURL: fixture.base, tokenFile: fixture.token)
            let history = try await direct.get(["v1", "action-invocations"], as: ActionLiveHistory.self)
            let storedDraft = try #require(history.items.first { $0.id == draft.actionID })
            #expect(storedDraft.effect == "external" && storedDraft.shadow && !storedDraft.executed)
            let path = ["v1", "plugins", "fixture_external", "actions", "draft"]
            let cross = AnpaiAPI.ActionInput(target: AnpaiAPI.ActionTarget(kind: "plugin", plugin_id: "graph"),
                                             action: "draft", arguments: [:])
            for spoof in [false, true] {
                do {
                    if spoof {
                        let _: AnpaiAPI.Action = try await direct.write(path, body: SpoofedAction(
                            target: AnpaiAPI.ActionTarget(kind: "plugin", plugin_id: "fixture_external")),
                            key: UUID().uuidString, as: AnpaiAPI.Action.self)
                    } else {
                        let _: AnpaiAPI.Action = try await direct.write(path, body: cross,
                            key: UUID().uuidString, as: AnpaiAPI.Action.self)
                    }
                    Issue.record("invalid request was accepted")
                } catch APIClientError.remote(let status, _) {
                    #expect(status == 400)
                }
            }
            let afterInvalid = try fixture.command("effects")
            for (key, value) in afterShadow {
                #expect(value as? Int == afterInvalid[key] as? Int)
            }
            try fixture.stop()
        } catch {
            try? fixture.stop()
            throw error
        }
}

/// A stand-in for a panel view whose body defers its reads: the panel is read and `probe`'s resource is
/// requested once `gate` opens, and `finished` opens when both are over. Nothing here waits on the clock.
private struct DeferredReadView: View {
    let client: APIClient
    let probe: ResourceProbe
    let gate: TestLatch
    let finished: TestLatch

    var body: some View {
        let configuration = URLSessionConfiguration.ephemeral
        configuration.protocolClasses = [ResourceURLProbe.self]
        let session = URLSession(configuration: configuration)
        Task { @MainActor in
            defer { session.finishTasksAndInvalidate(); finished.open() }
            do { try await gate.wait() } catch { return }
            _ = try? await client.get(["v1", "plugins", "panel_safe", "panels", "text"], as: AnpaiAPI.Panel.self)
            _ = try? await session.data(from: probe.url)
        }
        return Text(verbatim: "stand-in")
    }
}

private struct OfflinePanelTransport: APITransport {
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) { throw URLError(.notConnectedToInternet) }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
}

/// A client whose every request ends at `transport`, with a throwaway token file.
@MainActor
private func offlineActionClient(_ transport: DropCommittedReply) throws -> (client: APIClient, token: URL) {
    let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
    try Data("fixture-only".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
    return (client, token)
}

/// The fixture's markdown panel as the real host serves it, resource URL included.
private func fixtureMarkdownPanel() throws -> PluginPanel {
    let row: [String: Any] = [
        "plugin_id": "panel_safe",
        "panel": ["id": "text", "title": "Text fixture", "slot": "right", "kind": "markdown",
                  "data": ["text": "<script>window.fixtureMarker=1</script> ![resource](https://example.invalid/image.png)"]],
    ]
    return try PluginPanel(update: JSONDecoder().decode(AnpaiAPI.PanelUpdate.self,
                                                        from: JSONSerialization.data(withJSONObject: row)))
}

/// Checks that a body which defers its reads adds nothing when it is evaluated and exactly one read of each
/// kind once released. `inside` runs between those two readings.
@MainActor
private func assertDeferredReadsMoveBothCounters(_ standIn: DeferredReadView, transport: DropCommittedReply,
                                                 inside: () async throws -> Void = {}) async throws {
    let before = await PanelReadCounts.sample(transport, probe: standIn.probe)
    _ = standIn.body
    // A read made right after the body was evaluated sees none of the deferred work.
    #expect(await PanelReadCounts.sample(transport, probe: standIn.probe) == before)
    try await inside()
    standIn.gate.open()
    try await standIn.finished.wait()
    #expect(await PanelReadCounts.sample(transport, probe: standIn.probe)
            == PanelReadCounts(panel: before.panel + 1, resources: before.resources + 1))
}

@Suite(.serialized)
struct M4PluginActionLiveTests {
    @MainActor @Test func realHostReplaysAndRejects() async throws {
        try await assertRealPluginActionHost()
    }

    /// Positive control for the unmounted-panel check above: when a body defers its reads, nothing is
    /// counted until the deferred moment has come, and both counters move then, each by one. The moment
    /// is a latch the test opens, not a delay, so the outcome does not depend on the machine's speed.
    /// The check above therefore keeps its 50ms window, and the real view's source is pinned by
    /// `SourceBoundaryTests.pluginPanelViewSchedulesAndLoadsNothing`.
    @MainActor @Test func deferredBodyReadsAreSeenByBothCounters() async throws {
        let transport = DropCommittedReply(local: OfflinePanelTransport())
        let (client, token) = try offlineActionClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        // A probe of this test's own: the request below is no part of the real host's total.
        let standIn = DeferredReadView(client: client, probe: ResourceProbe("deferred-body-reads"),
                                       gate: TestLatch(), finished: TestLatch())
        try await assertDeferredReadsMoveBothCounters(standIn, transport: transport)
    }

    /// `M4PluginActionTests.localActionReplay` observes the real host's totals in a window that this suite
    /// runs beside, and its verdict used to read one total that a request from here was added to. The
    /// interleaving is made certain here rather than left to the scheduler: each check runs with the other
    /// check's read released in the middle of it, and each total then shows only its own request. Each side
    /// counts panel reads on a transport of its own; the resource probe is the one thing they share.
    @MainActor @Test func parallelSuitesKeepSeparateResourceTotals() async throws {
        let deferredTransport = DropCommittedReply(local: OfflinePanelTransport())
        let (deferredClient, deferredToken) = try offlineActionClient(deferredTransport)
        let realTransport = DropCommittedReply(local: OfflinePanelTransport())
        let (realClient, realToken) = try offlineActionClient(realTransport)
        defer {
            try? FileManager.default.removeItem(at: deferredToken)
            try? FileManager.default.removeItem(at: realToken)
        }
        let probe = ResourceProbe("suite-interleaving")
        let deferred = DeferredReadView(client: deferredClient, probe: probe, gate: TestLatch(), finished: TestLatch())
        let realBefore = ResourceProbe.realHost.requests, deferredBefore = probe.requests
        _ = deferred.body

        // The real host's window, with the deferred read landing inside it.
        try await assertBodyStartsNoReads(try fixtureMarkdownPanel(), client: realClient, transport: realTransport) {
            deferred.gate.open()
            try await deferred.finished.wait()
        }
        #expect(probe.requests == deferredBefore + 1)

        // The deferred test's own check, with a real-host read landing inside it.
        let real = DeferredReadView(client: realClient, probe: .realHost, gate: TestLatch(), finished: TestLatch())
        let again = DeferredReadView(client: deferredClient, probe: probe, gate: TestLatch(), finished: TestLatch())
        _ = real.body
        try await assertDeferredReadsMoveBothCounters(again, transport: deferredTransport) {
            real.gate.open()
            try await real.finished.wait()
        }
        #expect(probe.requests == deferredBefore + 2 && ResourceProbe.realHost.requests == realBefore + 1)
    }
}
