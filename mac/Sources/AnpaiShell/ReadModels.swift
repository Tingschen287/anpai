import Foundation

public struct ProjectSummary: Equatable, Sendable {
    public var id: String
    public var name: String
    public var health: String
    public var nodeCounts: [String: Int]

    public init(id: String, name: String, health: String, nodeCounts: [String: Int]) {
        self.id = id
        self.name = name
        self.health = health
        self.nodeCounts = nodeCounts
    }
}

public struct NodeSummary: Identifiable, Equatable, Sendable {
    public var id: String
    public var status: String
    public var attempt: Int?
    public var actor: String?

    public init(id: String, status: String, attempt: Int? = nil, actor: String? = nil) {
        self.id = id
        self.status = status
        self.attempt = attempt
        self.actor = actor
    }
}

public struct ProjectSnapshot: Equatable, Sendable {
    public var project: ProjectSummary
    public var nodes: [NodeSummary]
    public var graphRevision: Int
    public var eventCursor: String

    public init(project: ProjectSummary, nodes: [NodeSummary], graphRevision: Int, eventCursor: String) {
        self.project = project
        self.nodes = nodes
        self.graphRevision = graphRevision
        self.eventCursor = eventCursor
    }

    public static let fixture = ProjectSnapshot(
        project: ProjectSummary(
            id: "infra-visible-agent-orchestration", name: "安排", health: "running",
            nodeCounts: ["running": 2, "ready": 3, "accepted": 59]
        ),
        nodes: [
            NodeSummary(id: "n079_gui_shell", status: "running", attempt: 1, actor: "kimi-n079-a1"),
            NodeSummary(id: "n077_inbox_bridge", status: "running", attempt: 1, actor: "opus-n077-a1"),
            NodeSummary(id: "n075_read_interface", status: "accepted", attempt: 8, actor: "opus-n075-a8"),
            NodeSummary(id: "n078_liang_package_split", status: "accepted", attempt: 1, actor: "sonnet-n078-a1"),
            NodeSummary(id: "n076_dispatch_effort", status: "ready"),
        ],
        graphRevision: 179, eventCursor: "evt_fixture"
    )
}

public enum ReadServiceError: Error, Equatable {
    case unavailable
    case invalidResponse
    case remote(String)

    public var code: String {
        switch self {
        case .unavailable: "service_unavailable"
        case .invalidResponse: "invalid_response"
        case .remote(let code): code
        }
    }
}

public protocol ProjectReading: Sendable {
    func readProject() async throws -> ProjectSnapshot
    func readNode(id: String) async throws -> NodeSummary
}
