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

private final class ProbePortRecorder: @unchecked Sendable {
    private let lock = NSLock()
    private var recorded: [Int] = []

    func record(_ port: Int) {
        lock.lock()
        recorded.append(port)
        lock.unlock()
    }

    func ports() -> [Int] {
        lock.lock()
        defer { lock.unlock() }
        return recorded
    }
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

    @Test func serviceArgumentsSupportPortFallbackWhenNotExplicit() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let data = root.appendingPathComponent("data")
        let plugin = data.appendingPathComponent("plugins/dingtalk")
        try FileManager.default.createDirectory(at: plugin, withIntermediateDirectories: true)
        let config = LocalServiceConfiguration(environment: ["ANPAI_DATA_DIR": data.path],
                                               home: root, resources: root)
        let launcher = root.appendingPathComponent("service-launch.py")
        let base = [launcher.path, "--data-dir", data.path, "--port", "18761"]
        #expect(config.serviceArguments(launcher: launcher, allowPortFallback: true) ==
                base + ["--fallback-port"])
        let m3 = plugin.appendingPathComponent("m3.json")
        try Data(#"{"plugin_sources":{"dingtalk":["dingtalk"]},"secrets":["synthetic-secret"]}"#.utf8).write(to: m3)
        #expect(config.serviceArguments(launcher: launcher, allowPortFallback: true) ==
                base + ["--fallback-port", "--m3-config", m3.path])
        #expect(config.serviceArguments(launcher: launcher, allowPortFallback: false) ==
                base + ["--m3-config", m3.path])
        let explicit = LocalServiceConfiguration(
            environment: ["ANPAI_DATA_DIR": data.path, "ANPAI_API_PORT": "21555"],
            home: root, resources: root)
        #expect(explicit.serviceArguments(launcher: launcher, allowPortFallback: true) ==
                [launcher.path, "--data-dir", data.path, "--port", "21555", "--m3-config", m3.path])
    }

    @Test func portFileControlsEndpointOnlyWhenValidatedAndNotExplicit() throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let data = root.appendingPathComponent("data")
        let run = data.appendingPathComponent("run")
        try FileManager.default.createDirectory(at: run, withIntermediateDirectories: true)
        let config = LocalServiceConfiguration(environment: ["ANPAI_DATA_DIR": data.path],
                                               home: root, resources: root)
        #expect(config.portFile.path == run.appendingPathComponent("port").path)
        let portFile = config.portFile
        try Data("18762\n".utf8).write(to: portFile)
        try FileManager.default.setAttributes([.posixPermissions: 0o644], ofItemAtPath: portFile.path)
        #expect(LocalServiceConfiguration.readPortFile(portFile) == nil)
        #expect(config.endpoint.port == 18761)

        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: portFile.path)
        #expect(LocalServiceConfiguration.readPortFile(portFile) == 18762)
        #expect(config.activePort == 18762)
        #expect(config.endpoint.port == 18762)

        for invalid in ["0\n", "65536\n", "abc\n", "+18762\n", "18762 3\n"] {
            try Data(invalid.utf8).write(to: portFile)
            try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: portFile.path)
            #expect(LocalServiceConfiguration.readPortFile(portFile) == nil)
        }

        try Data("18762\n".utf8).write(to: portFile)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: portFile.path)
        try FileManager.default.removeItem(at: portFile)
        let target = root.appendingPathComponent("target-port")
        try Data("18762\n".utf8).write(to: target)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: target.path)
        try FileManager.default.createSymbolicLink(at: portFile, withDestinationURL: target)
        #expect(LocalServiceConfiguration.readPortFile(portFile) == nil)
        #expect(config.endpoint.port == 18761)

        let explicit = LocalServiceConfiguration(
            environment: ["ANPAI_DATA_DIR": data.path, "ANPAI_API_PORT": "21555"],
            home: root, resources: root)
        #expect(explicit.activePort == 21555)
        #expect(explicit.endpoint.port == 21555)
        for invalid in ["", "0", "70000", "not-a-port"] {
            let fallback = LocalServiceConfiguration(
                environment: ["ANPAI_DATA_DIR": data.path, "ANPAI_API_PORT": invalid],
                home: root, resources: root)
            #expect(!fallback.portExplicit)
            #expect(fallback.port == 18761)
        }
    }

    @Test @MainActor func launcherAcceptsAnnouncedFallbackPort() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let resources = root.appendingPathComponent("resources")
        let python = root.appendingPathComponent("python3.12")
        for relative in ["service-launch.py", "core/api/__main__.py", "contracts/store.sql"] {
            let url = resources.appendingPathComponent(relative)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            try Data("fixture".utf8).write(to: url)
        }
        try Data("#!/bin/sh\n".utf8).write(to: python)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: python.path)

        let fd = socket(AF_INET, SOCK_STREAM, 0)
        try #require(fd >= 0)
        defer { close(fd) }
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = UInt16(18761).bigEndian
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        let bindResult = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) {
                Darwin.bind(fd, $0, socklen_t(MemoryLayout<sockaddr_in>.size))
            }
        }
        if bindResult != 0 { try #require(errno == EADDRINUSE) }
        #expect(LocalServiceLauncher.portIsInUse(18761))

        let config = LocalServiceConfiguration(
            environment: ["ANPAI_DATA_DIR": root.appendingPathComponent("data").path],
            home: root, resources: resources, pythonPath: python.path)
        defer { LocalServiceConfiguration.clearVerifiedPort(for: config.dataDirectory) }
        let fallbackPort = 18762
        let launcher = LocalServiceLauncher(
            configuration: config,
            readyOverride: { port in port == fallbackPort },
            runOverride: { process in
                guard let pipe = process.standardOutput as? Pipe,
                      process.arguments?.contains("--fallback-port") == true else {
                    throw NSError(domain: "LocalServiceTests", code: 1)
                }
                let line = try JSONSerialization.data(withJSONObject: ["host": "127.0.0.1", "port": fallbackPort])
                pipe.fileHandleForWriting.write(line)
                pipe.fileHandleForWriting.write(Data("\n".utf8))
                pipe.fileHandleForWriting.closeFile()
            })
        await launcher.start()
        #expect(launcher.state == .ready)
        #expect(launcher.activePort == fallbackPort)
        #expect(launcher.failure == nil)
        launcher.stop()
    }

    @Test @MainActor func verifiedPortOverridesStalePortFileUntilCleared() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let data = root.appendingPathComponent("data")
        let run = data.appendingPathComponent("run")
        try FileManager.default.createDirectory(at: run, withIntermediateDirectories: true)
        let environment = ["ANPAI_DATA_DIR": data.path]
        let config = LocalServiceConfiguration(environment: environment, home: root, resources: root)
        LocalServiceConfiguration.clearVerifiedPort(for: config.dataDirectory)
        defer { LocalServiceConfiguration.clearVerifiedPort(for: config.dataDirectory) }

        let launcher = LocalServiceLauncher(
            configuration: config,
            readyOverride: { port in port == 18761 },
            runOverride: { _ in throw NSError(domain: "LocalServiceTests", code: 2) })
        await launcher.start()
        #expect(launcher.state == .ready)
        #expect(launcher.activePort == 18761)
        let portFile = run.appendingPathComponent("port")
        try Data("18799\n".utf8).write(to: portFile)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: portFile.path)
        let reread = LocalServiceConfiguration(environment: environment, home: root, resources: root)
        #expect(reread.endpoint.port == 18761)

        let otherData = root.appendingPathComponent("other-data")
        let otherRun = otherData.appendingPathComponent("run")
        try FileManager.default.createDirectory(at: otherRun, withIntermediateDirectories: true)
        let otherPortFile = otherRun.appendingPathComponent("port")
        try Data("18763\n".utf8).write(to: otherPortFile)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: otherPortFile.path)
        let other = LocalServiceConfiguration(
            environment: ["ANPAI_DATA_DIR": otherData.path], home: root, resources: root)
        #expect(other.endpoint.port == 18763)

        launcher.stop()
        #expect(reread.endpoint.port == 18799)
    }

    @Test @MainActor func lockLossPollingContinuesPastThreeSecondsUntilWinnerReady() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let resources = root.appendingPathComponent("resources")
        let python = root.appendingPathComponent("python3.12")
        let data = root.appendingPathComponent("data")
        try FileManager.default.createDirectory(at: data.appendingPathComponent("run"),
                                                withIntermediateDirectories: true)
        for relative in ["service-launch.py", "core/api/__main__.py", "contracts/store.sql"] {
            let url = resources.appendingPathComponent(relative)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            try Data("fixture".utf8).write(to: url)
        }
        try Data("#!/bin/sh\n".utf8).write(to: python)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: python.path)

        let config = LocalServiceConfiguration(
            environment: ["ANPAI_DATA_DIR": data.path],
            home: root, resources: resources, pythonPath: python.path)
        defer { LocalServiceConfiguration.clearVerifiedPort(for: config.dataDirectory) }
        let winnerPort = 18762
        let readyAt = Date().addingTimeInterval(3.2)
        let launcher = LocalServiceLauncher(
            configuration: config,
            readyOverride: { port in port == winnerPort && Date() >= readyAt },
            runOverride: { _ in
                try Data("\(winnerPort)\n".utf8).write(to: config.portFile)
                try FileManager.default.setAttributes([.posixPermissions: 0o600],
                                                      ofItemAtPath: config.portFile.path)
            },
            startupTimeout: 6,
            pollInterval: 0.05)
        let startedAt = Date()
        await launcher.start()
        let elapsed = Date().timeIntervalSince(startedAt)
        #expect(elapsed >= 3.1)
        #expect(launcher.state == .ready)
        #expect(launcher.activePort == winnerPort)
        #expect(LocalServiceConfiguration(environment: ["ANPAI_DATA_DIR": data.path],
                                          home: root, resources: resources).endpoint.port == winnerPort)
        launcher.stop()
    }

    @Test @MainActor func lockLossPollingNeverProbesDefaultPortWhenPublishedPortExists() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let resources = root.appendingPathComponent("resources")
        let python = root.appendingPathComponent("python3.12")
        let data = root.appendingPathComponent("data")
        try FileManager.default.createDirectory(at: data.appendingPathComponent("run"),
                                                withIntermediateDirectories: true)
        for relative in ["service-launch.py", "core/api/__main__.py", "contracts/store.sql"] {
            let url = resources.appendingPathComponent(relative)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            try Data("fixture".utf8).write(to: url)
        }
        try Data("#!/bin/sh\n".utf8).write(to: python)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: python.path)

        let config = LocalServiceConfiguration(
            environment: ["ANPAI_DATA_DIR": data.path],
            home: root, resources: resources, pythonPath: python.path)
        defer { LocalServiceConfiguration.clearVerifiedPort(for: config.dataDirectory) }
        let publishedPort = 18762
        try Data("\(publishedPort)\n".utf8).write(to: config.portFile)
        try FileManager.default.setAttributes([.posixPermissions: 0o600],
                                              ofItemAtPath: config.portFile.path)
        let readyAt = Date().addingTimeInterval(0.25)
        let recorder = ProbePortRecorder()
        let launcher = LocalServiceLauncher(
            configuration: config,
            readyOverride: { port in
                recorder.record(port)
                return port == publishedPort && Date() >= readyAt
            },
            runOverride: { _ in },
            startupTimeout: 3,
            pollInterval: 0.05)
        await launcher.start()
        let probed = recorder.ports()
        #expect(launcher.state == .ready)
        #expect(launcher.activePort == publishedPort)
        #expect(!probed.isEmpty)
        #expect(probed.allSatisfy { $0 == publishedPort })
        #expect(!probed.contains(18761))
        launcher.stop()
    }

    @Test @MainActor func explicitPortPollingIgnoresPublishedPortFile() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let resources = root.appendingPathComponent("resources")
        let python = root.appendingPathComponent("python3.12")
        let data = root.appendingPathComponent("data")
        try FileManager.default.createDirectory(at: data.appendingPathComponent("run"),
                                                withIntermediateDirectories: true)
        for relative in ["service-launch.py", "core/api/__main__.py", "contracts/store.sql"] {
            let url = resources.appendingPathComponent(relative)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            try Data("fixture".utf8).write(to: url)
        }
        try Data("#!/bin/sh\n".utf8).write(to: python)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: python.path)

        let explicitPort = 21555
        let config = LocalServiceConfiguration(
            environment: ["ANPAI_DATA_DIR": data.path, "ANPAI_API_PORT": String(explicitPort)],
            home: root, resources: resources, pythonPath: python.path)
        defer { LocalServiceConfiguration.clearVerifiedPort(for: config.dataDirectory) }
        let publishedPort = 18762
        try Data("\(publishedPort)\n".utf8).write(to: config.portFile)
        try FileManager.default.setAttributes([.posixPermissions: 0o600],
                                              ofItemAtPath: config.portFile.path)
        let readyAt = Date().addingTimeInterval(0.25)
        let recorder = ProbePortRecorder()
        let launcher = LocalServiceLauncher(
            configuration: config,
            readyOverride: { port in
                recorder.record(port)
                return port == explicitPort && Date() >= readyAt
            },
            runOverride: { _ in },
            startupTimeout: 3,
            pollInterval: 0.05)
        await launcher.start()
        let probed = recorder.ports()
        #expect(launcher.state == .ready)
        #expect(launcher.activePort == explicitPort)
        #expect(!probed.isEmpty)
        #expect(probed.allSatisfy { $0 == explicitPort })
        #expect(!probed.contains(publishedPort))
        launcher.stop()
    }

    @Test @MainActor func verifiedPortProbesOnlyThatSinglePortWithoutPortFile() async throws {
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: root) }
        let resources = root.appendingPathComponent("resources")
        let python = root.appendingPathComponent("python3.12")
        let data = root.appendingPathComponent("data")
        try FileManager.default.createDirectory(at: data.appendingPathComponent("run"),
                                                withIntermediateDirectories: true)
        for relative in ["service-launch.py", "core/api/__main__.py", "contracts/store.sql"] {
            let url = resources.appendingPathComponent(relative)
            try FileManager.default.createDirectory(at: url.deletingLastPathComponent(),
                                                    withIntermediateDirectories: true)
            try Data("fixture".utf8).write(to: url)
        }
        try Data("#!/bin/sh\n".utf8).write(to: python)
        try FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: python.path)

        let config = LocalServiceConfiguration(
            environment: ["ANPAI_DATA_DIR": data.path],
            home: root, resources: resources, pythonPath: python.path)
        defer { LocalServiceConfiguration.clearVerifiedPort(for: config.dataDirectory) }
        let verifiedPort = 18762
        LocalServiceConfiguration.recordVerifiedPort(verifiedPort, for: config.dataDirectory)
        #expect(!FileManager.default.fileExists(atPath: config.portFile.path))
        #expect(LocalServiceConfiguration.verifiedPort(for: config.dataDirectory) == verifiedPort)

        let readyAt = Date().addingTimeInterval(0.25)
        let recorder = ProbePortRecorder()
        let cachedLauncher = LocalServiceLauncher(
            configuration: config,
            readyOverride: { port in
                recorder.record(port)
                return port == verifiedPort && Date() >= readyAt
            },
            runOverride: { _ in },
            startupTimeout: 3,
            pollInterval: 0.05)
        await cachedLauncher.start()
        let cachedProbed = recorder.ports()
        #expect(cachedLauncher.state == .ready)
        #expect(cachedLauncher.activePort == verifiedPort)
        #expect(!cachedProbed.isEmpty)
        #expect(cachedProbed.allSatisfy { $0 == verifiedPort })
        #expect(!cachedProbed.contains(18761))
        cachedLauncher.stop()
        #expect(LocalServiceConfiguration.verifiedPort(for: config.dataDirectory) == nil)

        let plainRecorder = ProbePortRecorder()
        let plainLauncher = LocalServiceLauncher(
            configuration: config,
            readyOverride: { port in
                plainRecorder.record(port)
                return port == config.port
            },
            runOverride: { _ in },
            startupTimeout: 3,
            pollInterval: 0.05)
        await plainLauncher.start()
        #expect(plainLauncher.state == .ready)
        #expect(plainRecorder.ports() == [config.port])
        plainLauncher.stop()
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
