import Darwin
import Foundation
import Observation

/// The window and its service must use the same data directory and port.
public struct LocalServiceConfiguration {
    public let dataDirectory: URL
    public let port: Int
    public let python: URL
    public let resources: URL

    public init(environment: [String: String] = ProcessInfo.processInfo.environment,
                home: URL = FileManager.default.homeDirectoryForCurrentUser,
                resources: URL, pythonPath: String = "~/.local/bin/python3.12") {
        let data = environment["ANPAI_DATA_DIR"].flatMap { $0.isEmpty ? nil : $0 }
        dataDirectory = data.map { URL(fileURLWithPath: $0, isDirectory: true) }
            ?? home.appendingPathComponent("Library/Application Support/Anpai", isDirectory: true)
        let candidate = Int(environment["ANPAI_API_PORT"] ?? "18761") ?? 18761
        port = (1...65535).contains(candidate) ? candidate : 18761
        let path = pythonPath.hasPrefix("~/") ? home.appendingPathComponent(String(pythonPath.dropFirst(2))).path : pythonPath
        python = URL(fileURLWithPath: path)
        self.resources = resources
    }

    public var endpoint: URL {
        var parts = URLComponents()
        parts.scheme = "http"; parts.host = "127.0.0.1"; parts.port = port
        return parts.url!
    }
    public var tokenFile: URL { dataDirectory.appendingPathComponent("run/token") }
    public var m3Configuration: URL { dataDirectory.appendingPathComponent("plugins/dingtalk/m3.json") }

    public func serviceArguments(launcher: URL, fileManager: FileManager = .default) -> [String] {
        var arguments = [launcher.path, "--data-dir", dataDirectory.path, "--port", String(port)]
        if fileManager.fileExists(atPath: m3Configuration.path) {
            arguments += ["--m3-config", m3Configuration.path]
        }
        return arguments
    }
}

/// Owns only the process it starts. A pre-existing service is never terminated here.
@MainActor @Observable
public final class LocalServiceLauncher {
    public enum State: Equatable { case starting, ready, failed(String) }
    public private(set) var state: State = .starting
    private let configuration: LocalServiceConfiguration
    private var child: Process?
    private var started = false
    private var stopping = false

    public init(configuration: LocalServiceConfiguration) { self.configuration = configuration }

    private func ready() async -> Bool {
        guard let client = try? APIClient(baseURL: configuration.endpoint, tokenFile: configuration.tokenFile) else { return false }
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

    private func reportFailure(_ message: String) {
        state = .failed(message)
        FileHandle.standardError.write(Data("Anpai service error: \(message)\n".utf8))
    }

    public func start() async {
        guard !started else { return }
        started = true
        let fm = FileManager.default
        if await ready() { reportReady("existing"); return }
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
        process.arguments = configuration.serviceArguments(launcher: serviceLauncher)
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
            try process.run()
            child = process
        } catch {
            reportFailure("无法启动本机服务：\(error.localizedDescription)")
            return
        }
        // The service prints its address only after backend startup and recovery finish.
        var received = Data()
        var announced = false
        let deadline = Date().addingTimeInterval(20)
        var stoppedAt: Date?
        while Date() < deadline && !Task.isCancelled && !stopping {
            var bytes = [UInt8](repeating: 0, count: 4096)
            let count = Darwin.read(fd, &bytes, bytes.count)
            if count > 0 {
                received.append(contentsOf: bytes.prefix(count))
                while let newline = received.firstIndex(of: 10) {
                    let line = Data(received[..<newline]); received.removeSubrange(...newline)
                    if let object = (try? JSONSerialization.jsonObject(with: line)) as? [String: Any],
                       object["host"] as? String == "127.0.0.1", object["port"] as? Int == configuration.port {
                        announced = true
                    }
                }
                if received.count > 65536 { received.removeAll() }
            }
            if !process.isRunning && stoppedAt == nil { stoppedAt = Date() }
            // If our child lost the lock, use only a service authenticated by this directory's token.
            if (announced || stoppedAt != nil), await ready() {
                if !process.isRunning { child = nil }
                reportReady(process.isRunning ? "started" : "existing")
                return
            }
            if let stoppedAt, Date().timeIntervalSince(stoppedAt) > 3 { break }
            try? await Task.sleep(for: .milliseconds(150))
        }
        if !stopping {
            stop()
            reportFailure("本机服务启动失败。请检查端口 \(configuration.port) 和数据目录权限。")
        }
    }

    public func stop() {
        stopping = true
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
