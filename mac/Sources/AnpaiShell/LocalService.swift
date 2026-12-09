import Darwin
import Foundation
import Observation

/// What the window still has in flight. The shell fills this in; the quit guard
/// only reads the snapshot, so quitting never waits on the network.
@MainActor
public final class TerminationActivity {
    /// The one the running App reads. Views update it; quitting only reads it.
    public static let shared = TerminationActivity()

    /// Distinct staff answering right now, across every conversation.
    public var busyWorkers: [String] = []
    /// Staff in flight whose name is not known: turns, and board owners.
    public var unnamedTurns = 0
    /// A send or an answer whose receipt never came back.
    public var hasUnconfirmedReply = false
    /// The board still shows work in progress.
    public var hasRunningWork = false
    /// The title of the settings reminder; nil when nothing is unsaved.
    public var unsavedSettingsTitle: String?

    public init() {}

    /// The number the title uses: it counts people, so unnamed turns are added one
    /// by one and a nameless board task or receipt still counts as one.
    public var runningCount: Int {
        let people = busyWorkers.count + unnamedTurns
        return (hasUnconfirmedReply || hasRunningWork) ? max(people, 1) : people
    }

    public var hasWorkInFlight: Bool { runningCount > 0 }
}

/// Turns that count as work in flight, and the staff they belong to.
enum QuitActivity {
    struct Running: Equatable {
        var names: [String] = []
        var unnamed = 0
        var count: Int { names.count + unnamed }
    }

    /// Only a turn that is running or being interrupted counts. A leftover
    /// `unknown` record from the last run is not work in flight.
    static func running(turns: [(sessionID: String, state: String)],
                        name: (String) -> String?) -> Running {
        var result = Running()
        for turn in turns where turn.state == "running" || turn.state == "cancel_pending" {
            if let name = name(turn.sessionID) {
                if !result.names.contains(name) { result.names.append(name) }
            } else {
                result.unnamed += 1
            }
        }
        return result
    }
}

/// What the quit guard reads, worked out from the window's models. The shell only
/// calls this, so the path from model state to the quit decision is checked
/// without a view.
struct QuitWork: Equatable {
    var workers: [String] = []
    var unnamedTurns = 0
    var unconfirmed = false
    var running = false
    var unsavedSettings: String?

    @MainActor init(conversation: ConversationModel, unsavedSettings: String?) {
        // Every conversation, including background turns, not just the selected one.
        let turns = conversation.turns.map { (sessionID: $0.sessionID, state: $0.state) }
        let running = QuitActivity.running(turns: turns) { session in
            guard let bot = conversation.sessions.first(where: { $0.id == session })?.bot_id,
                  let name = conversation.bots.first(where: { $0.id == bot })?.name else { return nil }
            return String(DisplayText.clean(name).prefix(60))
        }
        workers = running.names
        unnamedTurns = running.unnamed
        // Only the selected conversation's unconfirmed send can be read from outside
        // the model; answers are known for every decision.
        unconfirmed = conversation.retrySendAvailable || conversation.retryAnswerAvailable
        // Board work counts its owner as one more person, named when the name is known.
        let bots = conversation.bots + conversation.work.bots
        var unnamedOwners: [String] = []
        for task in conversation.work.tasks where Self.mayBeRunning(task, in: conversation.work) {
            self.running = true
            if let name = bots.first(where: { $0.id == task.owner_bot })?.name {
                let shown = String(DisplayText.clean(name).prefix(60))
                if !workers.contains(shown) { workers.append(shown) }
            } else if !unnamedOwners.contains(task.owner_bot) {
                unnamedOwners.append(task.owner_bot)
            }
        }
        unnamedTurns += unnamedOwners.count
        self.unsavedSettings = unsavedSettings
    }

    /// A board task counts while it may still be running. A project task whose
    /// state has not been read here (the board not opened yet, or the read failed)
    /// is not taken as idle: its own state is what the project last reported, since
    /// only project updates write it. Only a settled state lets it go.
    @MainActor static func mayBeRunning(_ task: AnpaiAPI.Task, in work: WorkModel) -> Bool {
        if work.state(task) == "running" || task.state == "running" { return true }
        guard task.graph_ref != nil, work.projections[task.id] == nil else { return false }
        return !["new", "waiting", "done", "dropped"].contains(task.state)
    }

    @MainActor func publish(to activity: TerminationActivity) {
        activity.busyWorkers = workers
        activity.unnamedTurns = unnamedTurns
        activity.hasUnconfirmedReply = unconfirmed
        activity.hasRunningWork = running
        activity.unsavedSettingsTitle = unsavedSettings
    }
}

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

/// What the window can tell the person when the service does not come up.
/// `State.failed` keeps the raw line for logs; the window shows this instead.
public struct LocalServiceFailure: Equatable {
    public let reason: String
    public let detail: String

    public init(reason: String, detail: String) {
        self.reason = reason
        self.detail = detail
    }
}

/// Owns only the process it starts. A pre-existing service is never terminated here.
@MainActor @Observable
public final class LocalServiceLauncher {
    public enum State: Equatable { case starting, ready, failed(String) }
    public private(set) var state: State = .starting
    /// The window's wording for a failed start, with the raw error kept for「详细」.
    public private(set) var failure: LocalServiceFailure?
    /// How many times a start was attempted; a retry is one more attempt.
    public private(set) var startAttempts = 0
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

    private func reportFailure(_ message: String, detail: String? = nil) {
        let busy = detail == nil && Self.portIsInUse(configuration.port)
        failure = LocalServiceFailure(
            reason: busy
                ? "端口 \(configuration.port) 被占用。关掉占用它的程序，再点「再试一次」。"
                : "本机服务没起来。",
            detail: detail ?? message)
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
