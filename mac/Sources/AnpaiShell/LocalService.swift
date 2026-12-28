import Darwin
import Foundation
import Observation

private final class VerifiedPortCache: @unchecked Sendable {
    static let shared = VerifiedPortCache()
    private let lock = NSLock()
    private var ports: [String: Int] = [:]

    func get(_ key: String) -> Int? {
        lock.lock()
        defer { lock.unlock() }
        return ports[key]
    }

    func set(_ port: Int, for key: String) {
        lock.lock()
        ports[key] = port
        lock.unlock()
    }

    func clear(_ key: String) {
        lock.lock()
        ports.removeValue(forKey: key)
        lock.unlock()
    }
}

/// The window and its service must use the same data directory and port.
public struct LocalServiceConfiguration {
    public let dataDirectory: URL
    public let port: Int
    public let portExplicit: Bool
    public let python: URL
    public let resources: URL

    public init(environment: [String: String] = ProcessInfo.processInfo.environment,
                home: URL = FileManager.default.homeDirectoryForCurrentUser,
                resources: URL, pythonPath: String = "~/.local/bin/python3.12") {
        let data = environment["ANPAI_DATA_DIR"].flatMap { $0.isEmpty ? nil : $0 }
        dataDirectory = data.map { URL(fileURLWithPath: $0, isDirectory: true) }
            ?? home.appendingPathComponent("Library/Application Support/Anpai", isDirectory: true)
        let rawPort = environment["ANPAI_API_PORT"].flatMap { $0.isEmpty ? nil : $0 }
        let validPort = rawPort.flatMap { Int($0) }.flatMap {
            (1...65535).contains($0) ? $0 : nil
        }
        port = validPort ?? 18761
        portExplicit = validPort != nil
        let path = pythonPath.hasPrefix("~/") ? home.appendingPathComponent(String(pythonPath.dropFirst(2))).path : pythonPath
        python = URL(fileURLWithPath: path)
        self.resources = resources
    }

    public var activePort: Int {
        if portExplicit { return port }
        return Self.verifiedPort(for: dataDirectory) ?? readCurrentPort()
    }

    public func readCurrentPort() -> Int {
        Self.readPortFile(portFile) ?? port
    }

    public static func recordVerifiedPort(_ port: Int, for dataDirectory: URL) {
        guard (1...65535).contains(port) else { return }
        VerifiedPortCache.shared.set(port, for: cacheKey(dataDirectory))
    }

    public static func clearVerifiedPort(for dataDirectory: URL) {
        VerifiedPortCache.shared.clear(cacheKey(dataDirectory))
    }

    static func verifiedPort(for dataDirectory: URL) -> Int? {
        VerifiedPortCache.shared.get(cacheKey(dataDirectory))
    }

    private static func cacheKey(_ dataDirectory: URL) -> String {
        dataDirectory.standardizedFileURL.resolvingSymlinksInPath().path
    }

    public var endpoint: URL {
        var parts = URLComponents()
        parts.scheme = "http"; parts.host = "127.0.0.1"; parts.port = activePort
        return parts.url!
    }
    public var portFile: URL { dataDirectory.appendingPathComponent("run/port") }
    public var tokenFile: URL { dataDirectory.appendingPathComponent("run/token") }
    public var m3Configuration: URL { dataDirectory.appendingPathComponent("plugins/dingtalk/m3.json") }

    public static func readPortFile(_ url: URL) -> Int? {
        let fd = Darwin.open(url.path, O_RDONLY | O_NOFOLLOW | O_CLOEXEC | O_NONBLOCK)
        guard fd >= 0 else { return nil }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0,
              (info.st_mode & S_IFMT) == S_IFREG,
              info.st_uid == geteuid(),
              (info.st_mode & 0o7777) == 0o600,
              info.st_size >= 1, info.st_size <= 16 else { return nil }
        var bytes = [UInt8](repeating: 0, count: Int(info.st_size))
        var offset = 0
        while offset < bytes.count {
            let count = bytes.withUnsafeMutableBytes { buffer in
                Darwin.read(fd, buffer.baseAddress!.advanced(by: offset), buffer.count - offset)
            }
            if count < 0 && errno == EINTR { continue }
            guard count > 0 else { return nil }
            offset += count
        }
        var text = String(decoding: bytes, as: UTF8.self)
        guard String(bytes: bytes, encoding: .utf8) != nil else { return nil }
        if text.hasSuffix("\n") { text.removeLast() }
        guard !text.isEmpty, text.utf8.allSatisfy({ (48...57).contains($0) }),
              let port = Int(text), (1...65535).contains(port) else { return nil }
        return port
    }

    public func serviceArguments(launcher: URL, fileManager: FileManager = .default) -> [String] {
        var arguments = [launcher.path, "--data-dir", dataDirectory.path, "--port", String(port)]
        if fileManager.fileExists(atPath: m3Configuration.path) {
            arguments += ["--m3-config", m3Configuration.path]
        }
        return arguments
    }

    public func serviceArguments(launcher: URL, fileManager: FileManager = .default,
                                 allowPortFallback: Bool) -> [String] {
        var arguments = [launcher.path, "--data-dir", dataDirectory.path, "--port", String(port)]
        if allowPortFallback && !portExplicit { arguments.append("--fallback-port") }
        if fileManager.fileExists(atPath: m3Configuration.path) {
            arguments += ["--m3-config", m3Configuration.path]
        }
        return arguments
    }
}

/// What the window can tell the person when the service does not come up.
/// `State.failed` keeps the raw line for logs; the window shows this instead.
public struct LocalServiceFailure: Equatable {
    public let reason: String
    public let detail: String
    public let portInUse: Int?

    public init(reason: String, detail: String, portInUse: Int? = nil) {
        self.reason = reason
        self.detail = detail
        self.portInUse = portInUse
    }

    public var recovery: String {
        portInUse == nil ? Self.retryInstructions : "关掉占用这个端口的程序，再点「再试一次」。"
    }

    public static let retryInstructions = "点「再试一次」。如果仍然无法启动，可以展开「详细」，把错误信息发给维护者。"
}

/// Owns only the process it starts. A pre-existing service is never terminated here.
@MainActor @Observable
public final class LocalServiceLauncher {
    public enum State: Equatable { case starting, ready, failed(String) }
    public private(set) var state: State = .starting
    public private(set) var activePort: Int
    /// The window's wording for a failed start, with the raw error kept for「详细」.
    public private(set) var failure: LocalServiceFailure?
    /// How many times a start was attempted; a retry is one more attempt.
    public private(set) var startAttempts = 0
    private let configuration: LocalServiceConfiguration
    private let readyOverride: ((Int) async -> Bool)?
    private let runOverride: ((Process) throws -> Void)?
    private let startupTimeout: TimeInterval
    private let pollInterval: TimeInterval
    private var child: Process?
    private var started = false
    private var stopping = false

    public init(configuration: LocalServiceConfiguration,
                startupTimeout: TimeInterval = 20,
                pollInterval: TimeInterval = 0.15) {
        self.configuration = configuration
        self.activePort = configuration.port
        self.readyOverride = nil
        self.runOverride = nil
        self.startupTimeout = startupTimeout > 0 ? startupTimeout : 20
        self.pollInterval = pollInterval > 0 ? pollInterval : 0.15
    }

    init(configuration: LocalServiceConfiguration,
         readyOverride: @escaping (Int) async -> Bool,
         runOverride: @escaping (Process) throws -> Void,
         startupTimeout: TimeInterval = 20,
         pollInterval: TimeInterval = 0.15) {
        self.configuration = configuration
        self.activePort = configuration.port
        self.readyOverride = readyOverride
        self.runOverride = runOverride
        self.startupTimeout = startupTimeout > 0 ? startupTimeout : 20
        self.pollInterval = pollInterval > 0 ? pollInterval : 0.15
    }

    /// The single authoritative port the launcher may probe with the current
    /// credentials. An explicit port is authoritative. Otherwise a valid
    /// published `run/port` wins, then a verified cached port, and only then
    /// the default port. `run/port` is read at most once.
    private func probePorts() -> [Int] {
        if configuration.portExplicit { return [configuration.port] }
        if let published = LocalServiceConfiguration.readPortFile(configuration.portFile) {
            return [published]
        }
        if let verified = LocalServiceConfiguration.verifiedPort(for: configuration.dataDirectory) {
            return [verified]
        }
        return [configuration.port]
    }

    private func ready(port: Int) async -> Bool {
        if let readyOverride { return await readyOverride(port) }
        var parts = URLComponents()
        parts.scheme = "http"; parts.host = "127.0.0.1"; parts.port = port
        guard let url = parts.url,
              let client = try? APIClient(baseURL: url, tokenFile: configuration.tokenFile) else { return false }
        return await Self.backendReady(client)
    }

    static func backendReady(_ client: APIClient) async -> Bool {
        do {
            guard try await client.status().service == "anpai" else { return false }
            // Status is available before the backend is installed; require a real backend too.
            _ = try await client.get(["v1", "bots"], as: AvailablePage<AnpaiAPI.Bot>.self)
            return true
        } catch { return false }
    }

    private func reportReady(_ ownership: String) {
        state = .ready
        FileHandle.standardError.write(Data("Anpai service ready: \(ownership)\n".utf8))
    }

    private func markReady(port: Int, ownership: String) {
        activePort = port
        LocalServiceConfiguration.recordVerifiedPort(port, for: configuration.dataDirectory)
        reportReady(ownership)
    }

    private func reportFailure(_ message: String, detail: String? = nil) {
        let busy = detail == nil && configuration.portExplicit && Self.portIsInUse(configuration.port)
        failure = LocalServiceFailure(
            reason: busy ? "端口 \(configuration.port) 被占用。" : "本机服务没起来。",
            detail: detail ?? message,
            portInUse: busy ? configuration.port : nil)
        state = .failed(message)
        FileHandle.standardError.write(Data("Anpai service error: \(message)\n".utf8))
    }

    /// True only when the port cannot actually be bound. `SO_REUSEADDR` is set so
    /// a closed service's TIME_WAIT sockets do not look like an occupied port; the
    /// service binds with the same option.
    nonisolated static func portIsInUse(_ port: Int) -> Bool {
        let fd = socket(AF_INET, SOCK_STREAM, 0)
        guard fd >= 0 else { return false }
        defer { close(fd) }
        var yes: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_REUSEADDR, &yes, socklen_t(MemoryLayout<Int32>.size))
        var address = sockaddr_in()
        address.sin_family = sa_family_t(AF_INET)
        address.sin_port = in_port_t(UInt16(port).bigEndian)
        address.sin_addr.s_addr = inet_addr("127.0.0.1")
        let size = socklen_t(MemoryLayout<sockaddr_in>.size)
        let bound = withUnsafePointer(to: &address) {
            $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { Darwin.bind(fd, $0, size) }
        }
        return bound != 0 && errno == EADDRINUSE
    }

    /// The failed page's「再试一次」: forget the last attempt and start over.
    public func retry() async {
        guard case .failed = state else { return }
        child = nil
        started = false
        stopping = false
        failure = nil
        state = .starting
        await start()
    }

    public func start() async {
        guard !started else { return }
        started = true
        startAttempts += 1
        let fm = FileManager.default
        for candidatePort in probePorts() {
            if await ready(port: candidatePort) {
                markReady(port: candidatePort, ownership: "existing")
                return
            }
        }
        guard fm.isExecutableFile(atPath: configuration.python.path) else {
            reportFailure("找不到 Python 3.12：\(configuration.python.path)")
            return
        }
        let serviceLauncher = configuration.resources.appendingPathComponent("service-launch.py")
        guard fm.fileExists(atPath: serviceLauncher.path),
              fm.fileExists(atPath: configuration.resources.appendingPathComponent("core/api/__main__.py").path),
              fm.fileExists(atPath: configuration.resources.appendingPathComponent("contracts/store.sql").path) else {
            reportFailure("应用资源不完整，请重新安装安排。")
            return
        }

        let process = Process()
        let output = Pipe()
        process.executableURL = configuration.python
        process.arguments = configuration.serviceArguments(launcher: serviceLauncher, allowPortFallback: true)
        process.currentDirectoryURL = configuration.resources
        var environment = ProcessInfo.processInfo.environment
        for key in ["PYTHONPATH", "PYTHONHOME", "VIRTUAL_ENV", "__PYVENV_LAUNCHER__", "ANPAI_SESSION", "ANPAI_TOKEN_FILE"] {
            environment.removeValue(forKey: key)
        }
        environment["PYTHONNOUSERSITE"] = "1"
        environment["PYTHONDONTWRITEBYTECODE"] = "1"
        environment["ANPAI_DATA_DIR"] = configuration.dataDirectory.path
        environment["ANPAI_BASE_URL"] = configuration.endpoint.absoluteString
        environment["ANPAI_PYTHON"] = configuration.python.path
        let bin = configuration.resources.appendingPathComponent("bin").path
        let localBin = fm.homeDirectoryForCurrentUser.appendingPathComponent(".local/bin").path
        environment["PATH"] = [bin, localBin, environment["PATH"] ?? "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"].joined(separator: ":")
        process.environment = environment
        process.standardOutput = output
        // Keep diagnostics out of the readiness pipe, which is no longer polled after startup.
        process.standardError = FileHandle.standardError
        let fd = output.fileHandleForReading.fileDescriptor
        _ = fcntl(fd, F_SETFL, fcntl(fd, F_GETFL) | O_NONBLOCK)
        do {
            if let runOverride {
                try runOverride(process)
            } else {
                try process.run()
            }
            child = process
        } catch {
            reportFailure("无法启动本机服务：\(error.localizedDescription)")
            return
        }
        // The service prints its address only after backend startup and recovery finish.
        var received = Data()
        var announcedPort: Int?
        let deadline = Date().addingTimeInterval(startupTimeout)
        let sleepMilliseconds = max(1, Int(pollInterval * 1000))
        while Date() < deadline && !Task.isCancelled && !stopping {
            var bytes = [UInt8](repeating: 0, count: 4096)
            let count = Darwin.read(fd, &bytes, bytes.count)
            if count > 0 {
                received.append(contentsOf: bytes.prefix(count))
                while let newline = received.firstIndex(of: 10) {
                    let line = Data(received[..<newline]); received.removeSubrange(...newline)
                    if let object = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any],
                       object["host"] as? String == "127.0.0.1",
                       let port = object["port"] as? Int, (1...65535).contains(port),
                       !configuration.portExplicit || port == configuration.port {
                        announcedPort = port
                    }
                }
                if received.count > 65536 { received.removeAll() }
            }
            if let announcedPort, await ready(port: announcedPort) {
                if !process.isRunning { child = nil }
                markReady(port: announcedPort, ownership: process.isRunning ? "started" : "existing")
                return
            }
            // A child that lost service.lock can exit long before the winner's backend is ready.
            // Never fall back to the default port while a published run/port exists:
            // probing it would send the current Bearer token to whatever is listening there.
            if !process.isRunning {
                for candidate in probePorts() {
                    if await ready(port: candidate) {
                        child = nil
                        markReady(port: candidate, ownership: "existing")
                        return
                    }
                }
            }
            try? await Task.sleep(for: .milliseconds(sleepMilliseconds))
        }
        if !stopping {
            stop()
            let message = configuration.portExplicit
                ? "本机服务启动失败。请检查端口 \(configuration.port) 和数据目录权限。"
                : "本机服务启动失败。请检查数据目录权限和本机端口资源。"
            reportFailure(message)
        }
    }

    public func stop() {
        stopping = true
        LocalServiceConfiguration.clearVerifiedPort(for: configuration.dataDirectory)
        guard let process = child else { return }
        if process.isRunning {
            process.terminate()
            let deadline = Date().addingTimeInterval(4)
            while process.isRunning && Date() < deadline { Thread.sleep(forTimeInterval: 0.05) }
            if process.isRunning { _ = Darwin.kill(process.processIdentifier, SIGKILL) }
            process.waitUntilExit()
        }
        child = nil
    }
}
