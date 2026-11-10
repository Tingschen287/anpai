import Foundation

struct SocketFileCheck: Equatable, Sendable {
    var isSymlink: Bool
    var ownerUID: uid_t?
    var exists: Bool
}

public struct ReadServiceClient: ProjectReading, Sendable {
    public var socketPath: String
    public var projectRoot: String
    var inspect: @Sendable (String) -> SocketFileCheck

    public init(socketPath: String, projectRoot: String) {
        self.init(socketPath: socketPath, projectRoot: projectRoot, inspect: Self.inspectSocketFile)
    }

    init(socketPath: String, projectRoot: String, inspect: @escaping @Sendable (String) -> SocketFileCheck) {
        self.socketPath = socketPath
        self.projectRoot = projectRoot
        self.inspect = inspect
    }

    /// `lstat` so a symlink is seen as a symlink. A missing path is not a refusal;
    /// connecting then fails as service unavailable.
    static func inspectSocketFile(_ path: String) -> SocketFileCheck {
        var info = stat()
        guard lstat(path, &info) == 0 else {
            return SocketFileCheck(isSymlink: false, ownerUID: nil, exists: false)
        }
        return SocketFileCheck(isSymlink: info.st_mode & S_IFMT == S_IFLNK, ownerUID: info.st_uid, exists: true)
    }

    public static func local(environment: [String: String] = ProcessInfo.processInfo.environment) -> ReadServiceClient {
        let socket = environment["ANPAI_READ_SOCKET"] ?? "/tmp/anpai-read-\(getuid()).sock"
        let project = environment["ANPAI_PROJECT"] ?? NSHomeDirectory()
            .appending("/ai/00.projects/infra-visible-agent-orchestration")
        return ReadServiceClient(socketPath: socket, projectRoot: project)
    }

    public func readProject() async throws -> ProjectSnapshot {
        async let projectData = request(["op": "project", "project": projectRoot])
        async let directoryData = request(["op": "node_directory", "project": projectRoot])
        let projectResponse = try await JSONDecoder().decode(ProjectEnvelope.self, from: projectData)
        let directory = try await JSONDecoder().decode(DirectoryEnvelope.self, from: directoryData)
        // Graph order, including nodes that never had an event (R2b). Status,
        // attempt and actor come from this one directory snapshot.
        let nodes = directory.result.nodes.compactMap { node -> NodeSummary? in
            guard let id = node.id else { return nil }
            return NodeSummary(id: id, shortName: node.shortName, status: node.status,
                               attempt: node.latestAttempt, actor: node.latestExecutor?.id)
        }
        return ProjectSnapshot(
            project: ProjectSummary(id: projectResponse.result.project.id,
                                    name: projectResponse.result.project.shortName ?? projectResponse.result.project.id,
                                    health: projectResponse.result.project.health,
                                    nodeCounts: projectResponse.result.project.nodeCounts),
            nodes: nodes,
            graphRevision: projectResponse.result.graph.revision,
            eventCursor: projectResponse.result.eventCursor
        )
    }

    /// One ledger event reduced to the fields a node row can show.
    /// The live catalogue is `node_directory` (R2b). This stays so a paged
    /// event walk cannot regress to letting an older page cover a newer one.
    struct LedgerEvent: Equatable, Sendable {
        var nodeID: String?
        var toStatus: String?
        var attempt: Int?
        var actorID: String?

        init(nodeID: String?, toStatus: String?, attempt: Int?, actorID: String?) {
            self.nodeID = nodeID
            self.toStatus = toStatus
            self.attempt = attempt
            self.actorID = actorID
        }
    }

    /// Pages arrive newest-window first. Each page is time-ascending, the
    /// order `read-events` returns. Appending the new page and then the old
    /// page and reversing the whole list puts the old page's last event
    /// ahead of the new page, so the old status, attempt and actor stick
    /// (R2a). Join oldest page first, then walk newest-first: the first
    /// time a node is seen is its newest event.
    static func mergeNodes(pagesNewestFirst pages: [[LedgerEvent]]) -> [NodeSummary] {
        let chronological = pages.reversed().flatMap { $0 }
        var nodes: [NodeSummary] = []
        var byID: [String: Int] = [:]
        for event in chronological.reversed() {
            guard let id = event.nodeID else { continue }
            if let index = byID[id] {
                if nodes[index].status.isEmpty, let status = event.toStatus { nodes[index].status = status }
                continue
            }
            byID[id] = nodes.count
            nodes.append(NodeSummary(id: id, status: event.toStatus ?? "", attempt: event.attempt, actor: event.actorID))
        }
        return nodes
    }

    public func readNode(id: String) async throws -> NodeSummary {
        let data = try await request(["op": "node", "project": projectRoot, "node_id": id])
        let response = try JSONDecoder().decode(NodeEnvelope.self, from: data)
        let attempt = response.result.node.attempts.last
        return NodeSummary(id: response.result.node.id, shortName: response.result.node.shortName,
                           status: response.result.node.status,
                           attempt: attempt?.attempt, actor: attempt?.executor?.id)
    }

    private func request(_ object: [String: Any]) async throws -> Data {
        let socketPath = socketPath
        let inspect = inspect
        var outgoing = try JSONSerialization.data(withJSONObject: object, options: [.sortedKeys])
        outgoing.append(0x0A)
        return try await Task.detached(priority: .userInitiated) {
            try Self.roundTrip(socketPath: socketPath, request: outgoing, inspect: inspect)
        }.value
    }

    private static func roundTrip(socketPath: String, request outgoing: Data,
                                  inspect: @Sendable (String) -> SocketFileCheck) throws -> Data {
        let file = inspect(socketPath)
        // Shown as ReadServiceError.code: 「读取失败 · …」and「读取服务不可用 · …」.
        if file.isSymlink { throw ReadServiceError.remote("socket_symlink") }
        if let owner = file.ownerUID, owner != getuid() { throw ReadServiceError.remote("socket_owner_mismatch") }
        let descriptor = socket(AF_UNIX, SOCK_STREAM, 0)
        guard descriptor >= 0 else { throw ReadServiceError.unavailable }
        defer { close(descriptor) }

        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        let path = Array(socketPath.utf8)
        guard path.count < MemoryLayout.size(ofValue: address.sun_path) else { throw ReadServiceError.unavailable }
        withUnsafeMutableBytes(of: &address.sun_path) { destination in
            path.withUnsafeBytes { source in destination.copyMemory(from: source) }
        }
        let length = socklen_t(MemoryLayout<sockaddr_un>.offset(of: \.sun_path)! + path.count + 1)
        let connected = withUnsafePointer(to: &address) { pointer in
            pointer.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(descriptor, $0, length) }
        }
        guard connected == 0 else { throw ReadServiceError.unavailable }
        let sent = outgoing.withUnsafeBytes { bytes in
            Darwin.send(descriptor, bytes.baseAddress, bytes.count, 0)
        }
        guard sent == outgoing.count else { throw ReadServiceError.unavailable }

        var response = Data()
        var buffer = [UInt8](repeating: 0, count: 16 * 1024)
        while response.count <= 8 * 1024 * 1024 {
            let count = Darwin.read(descriptor, &buffer, buffer.count)
            if count == 0 { break }
            guard count > 0 else { throw ReadServiceError.unavailable }
            response.append(contentsOf: buffer.prefix(count))
            if response.contains(0x0A) { break }
        }
        guard let newline = response.firstIndex(of: 0x0A) else { throw ReadServiceError.invalidResponse }
        let line = Data(response[..<newline])
        if let error = try? JSONDecoder().decode(ErrorEnvelope.self, from: line), !error.ok {
            let code = error.error?.unicodeScalars.allSatisfy { CharacterSet(charactersIn: "abcdefghijklmnopqrstuvwxyz_").contains($0) } == true
                ? error.error! : "invalid_response"
            throw ReadServiceError.remote(code)
        }
        return line
    }
}

private struct ErrorEnvelope: Decodable {
    var ok: Bool
    var error: String?
}

private struct GraphMetadata: Decodable { var revision: Int }

private struct ProjectEnvelope: Decodable {
    struct Result: Decodable {
        struct Project: Decodable {
            var id: String
            var shortName: String?
            var health: String
            var nodeCounts: [String: Int]

            enum CodingKeys: String, CodingKey {
                case id, health
                case shortName = "short_name"
                case nodeCounts = "node_counts"
            }
        }
        var graph: GraphMetadata
        var eventCursor: String
        var project: Project

        enum CodingKeys: String, CodingKey {
            case graph, project
            case eventCursor = "event_cursor"
        }
    }
    var result: Result
}

private struct ActorDTO: Decodable { var id: String? }

private struct DirectoryEnvelope: Decodable {
    struct Result: Decodable {
        var nodes: [DirectoryNode]
    }
    struct DirectoryNode: Decodable {
        var id: String?
        var shortName: String?
        var status: String
        var latestAttempt: Int?
        var latestExecutor: ActorDTO?

        enum CodingKeys: String, CodingKey {
            case id, status
            case shortName = "short_name"
            case latestAttempt = "latest_attempt"
            case latestExecutor = "latest_executor"
        }
    }
    var result: Result
}

private struct NodeEnvelope: Decodable {
    struct Result: Decodable {
        struct Node: Decodable {
            struct Attempt: Decodable {
                var attempt: Int
                var executor: ActorDTO?
            }
            var id: String
            var shortName: String?
            var status: String
            var attempts: [Attempt]

            enum CodingKeys: String, CodingKey {
                case id, status, attempts
                case shortName = "short_name"
            }
        }
        var node: Node
    }
    var result: Result
}
