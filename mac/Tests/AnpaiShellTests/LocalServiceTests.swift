import Darwin
import Foundation
import Testing
@testable import AnpaiShell

private struct ReadinessTransport: APITransport {
    let botsResponse: String
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = try #require(request.url)
        let body = url.path == "/v1/status"
            ? #"{"service":"anpai","contract_version":"fixture","connectors":[],"plugins":[],"tripped":false}"# : botsResponse
        return (Data(body.utf8), try #require(HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)))
    }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}

struct LocalServiceTests {
    @Test func configurationUsesTheSameDataDirectoryAndPort() {
        let home = URL(fileURLWithPath: "/tmp/anpai-test-home", isDirectory: true)
        let resources = home.appendingPathComponent("resources")
        let defaults = LocalServiceConfiguration(environment: [:], home: home, resources: resources)
        #expect(defaults.dataDirectory.path == home.appendingPathComponent("Library/Application Support/Anpai").path)
        #expect(defaults.tokenFile.path == defaults.dataDirectory.appendingPathComponent("run/token").path)
        #expect(defaults.python.path == home.appendingPathComponent(".local/bin/python3.12").path)
        #expect(defaults.endpoint.host == "127.0.0.1")
        #expect(defaults.endpoint.port == 18761)
        let isolated = LocalServiceConfiguration(environment: ["ANPAI_DATA_DIR": "/tmp/anpai-data", "ANPAI_API_PORT": "21555"],
                                                 home: home, resources: resources)
        #expect(isolated.tokenFile.path == "/tmp/anpai-data/run/token")
        #expect(isolated.endpoint.port == 21555)
    }

    @Test func serviceArgumentsPassAnExistingM3Configuration() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let data = root.appendingPathComponent("data")
        let plugin = data.appendingPathComponent("plugins/dingtalk")
        try FileManager.default.createDirectory(at: plugin, withIntermediateDirectories: true)
        let config = LocalServiceConfiguration(environment: ["ANPAI_DATA_DIR": data.path],
                                               home: root, resources: root)
        let launcher = root.appendingPathComponent("service-launch.py")
        let base = [launcher.path, "--data-dir", data.path, "--port", "18761"]
        #expect(config.serviceArguments(launcher: launcher) == base)
        let m3 = plugin.appendingPathComponent("m3.json")
        try Data(#"{"plugin_sources":{"dingtalk":["dingtalk"]},"secrets":["synthetic-secret"]}"#.utf8).write(to: m3)
        #expect(config.serviceArguments(launcher: launcher) == base + ["--m3-config", m3.path])
    }

    @Test @MainActor func readinessChecksBackendEnvelopeDespiteBrokenBot() async throws {
        let file = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-only".utf8).write(to: file)
        defer { try? FileManager.default.removeItem(at: file) }
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: file.path)
        for (response, ready) in [(#"{"items":[{}],"next_after":null}"#, true), ("{}", false)] {
            let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: file,
                                       transport: ReadinessTransport(botsResponse: response))
            #expect(await LocalServiceLauncher.backendReady(client) == ready)
        }
    }
    @Test @MainActor func missingInterpreterIsShownAsAStartupError() async {
        let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let config = LocalServiceConfiguration(environment: [:], home: home, resources: home)
        let launcher = LocalServiceLauncher(configuration: config)
        await launcher.start()
        guard case .failed(let message) = launcher.state else {
            Issue.record("缺少解释器时没有显示错误")
            return
        }
        #expect(message.contains("Python 3.12"))
        #expect(message.contains(config.python.path))
        #expect(!FileManager.default.fileExists(atPath: config.dataDirectory.path))
        launcher.stop()
    }

    /// W4: the failed page shows a sentence plus a retry, and keeps the raw error
    /// for「详细」. The raw line in `state` is unchanged for the log.
    @Test @MainActor func failedStartupOffersARetryAndKeepsTheDetail() async {
        let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let config = LocalServiceConfiguration(environment: ["ANPAI_API_PORT": "59937"], home: home, resources: home)
        let launcher = LocalServiceLauncher(configuration: config)
        await launcher.start()
        #expect(launcher.startAttempts == 1)
        let failure = launcher.failure
        #expect(failure?.reason == "本机服务没起来。")
        #expect(failure?.portInUse == nil)
        #expect(failure?.recovery.contains("「再试一次」") == true)
        #expect(failure?.recovery.contains("展开「详细」") == true)
        #expect(failure?.detail.contains("Python 3.12") == true)
        #expect((failure?.detail ?? "").contains(config.python.path))

        await launcher.retry()
        #expect(launcher.startAttempts == 2)
        #expect(launcher.failure != nil)
        launcher.stop()
    }

    /// A busy loopback port is the one start failure with a known next step.
    @Test @MainActor func occupiedPortIsRecognized() async throws {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        try #require(fd >= 0)
        var socketOpen = true
        defer { if socketOpen { close(fd) } }
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = 0
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        var size = socklen_t(MemoryLayout<sockaddr_in>.size)
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(fd, $0, size) }
        }
        try #require(bound == 0)
        withUnsafeMutablePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(fd, $0, &size) }
        }
        let port = Int(UInt16(bigEndian: address.sin_port))
        try #require(port > 0)
        #expect(LocalServiceLauncher.portIsInUse(port))

        let home = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        let config = LocalServiceConfiguration(environment: ["ANPAI_API_PORT": String(port)],
                                               home: home, resources: home)
        let launcher = LocalServiceLauncher(configuration: config)
        await launcher.start()
        let failure = try #require(launcher.failure)
        #expect(failure.portInUse == port)
        #expect(failure.reason == "端口 \(port) 被占用。")
        #expect(failure.recovery == "关掉占用这个端口的程序，再点「再试一次」。")
        #expect(failure.detail.contains("Python 3.12"))

        close(fd)
        socketOpen = false
        #expect(!LocalServiceLauncher.portIsInUse(port))
        launcher.stop()
    }

    /// A closed service leaves TIME_WAIT sockets on its port. The service rebinds
    /// with `SO_REUSEADDR`, so the failed page must not call that port occupied.
    @Test func timeWaitConnectionsDoNotLookLikeAnOccupiedPort() {
        let listener = socket(AF_INET, SOCK_STREAM, 0)
        #expect(listener >= 0)
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = 0
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        var size = socklen_t(MemoryLayout<sockaddr_in>.size)
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(listener, $0, size) }
        }
        #expect(bound == 0)
        #expect(listen(listener, 1) == 0)
        withUnsafeMutablePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { getsockname(listener, $0, &size) }
        }
        let port = Int(UInt16(bigEndian: address.sin_port))

        let client = socket(AF_INET, SOCK_STREAM, 0)
        withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(client, $0, size) }
        }
        let accepted = accept(listener, nil, nil)
        #expect(accepted >= 0)
        // The server side closes first, so the connection stays in TIME_WAIT.
        close(accepted)
        close(client)
        close(listener)

        // Without SO_REUSEADDR the port cannot be bound again...
        let plain = socket(AF_INET, SOCK_STREAM, 0)
        defer { close(plain) }
        let blocked = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(plain, $0, size) }
        }
        #expect(blocked != 0)
        // ...but the service reuses it, so it is not an occupied port.
        #expect(!LocalServiceLauncher.portIsInUse(port))
    }
}
