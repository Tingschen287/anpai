import Foundation
import Observation

struct GraphProject: Decodable, Equatable, Identifiable, Sendable {
    let id: String
    let short_name: String?
}

struct GraphNode: Decodable, Equatable, Identifiable, Sendable {
    let id: String
    let short_name: String?
    let status: String
    let latest_attempt: Int?
    let rerun_recoverable: Bool?

    var recoverableRerunAttempt: Int? {
        guard rerun_recoverable == true, status == "running", let latest = latest_attempt,
              latest > 1 else { return nil }
        return latest - 1
    }
}

struct GraphEvidence: Decodable, Equatable, Identifiable, Sendable {
    let id: String
    let path: String
    let kind: String
    let type: String
    let submitted_sha256: String
}

struct GraphEvidenceDetail: Decodable, Equatable, Sendable {
    let project: String
    let node: String
    let attempt: Int
    let version: String
    let id: String
    let path: String
    let kind: String
    let type: String
    let submitted_sha256: String
    let current_sha256: String
    let verified: Bool
}

/// Display text reuses the generic plugin panel path: clean, redact, truncate.
/// IDs stay raw so selection and requests keep the service identifiers.
private func graphDisplayLabel(_ short: String?, _ id: String) -> String {
    PanelDisplayText.display(short.flatMap { $0.isEmpty ? nil : $0 } ?? id)
}

extension GraphProject {
    var displayName: String { graphDisplayLabel(short_name, id) }
    var displayID: String { PanelDisplayText.display(id) }
}

extension GraphNode {
    var displayName: String { graphDisplayLabel(short_name, id) }
    var displayID: String { PanelDisplayText.display(id) }
    var displayStatus: String { PanelDisplayText.display(status) }
}

extension GraphEvidence {
    var displayPath: String { PanelDisplayText.display(path) }
    var displayHash: String { PanelDisplayText.display(submitted_sha256) }
}

private struct GraphPage<Item: Decodable & Sendable>: Decodable, Sendable {
    let project: String?
    let node: String?
    let attempt: Int?
    let version: String
    let items: [Item]
    let next_cursor: String?
}

enum GraphPanelError: String, Equatable {
    case evidenceNotFound = "EVIDENCE_NOT_FOUND"
    case evidenceChanged = "EVIDENCE_CHANGED"
    case evidenceOutsideProject = "EVIDENCE_OUTSIDE_PROJECT"
    case bindingMismatch = "GRAPH_BINDING_MISMATCH"
    case snapshotChanged = "GRAPH_SNAPSHOT_CHANGED"
    case sourceUnavailable = "GRAPH_SOURCE_UNAVAILABLE"
    case cursorExpired = "CURSOR_EXPIRED"
    case forbidden = "FORBIDDEN"
    case unavailable

    var message: String {
        // Mapped copy is still shown to the operator: same clean-then-truncate exit.
        let text: String
        switch self {
        case .evidenceNotFound: text = "证据不存在"
        case .evidenceChanged: text = "证据已变化，核验失败"
        case .evidenceOutsideProject: text = "证据引用超出项目范围"
        case .bindingMismatch: text = "证据与项目、节点或尝试不匹配"
        case .snapshotChanged: text = "Graph 数据已变化，请刷新"
        case .sourceUnavailable: text = "Graph 数据源不可用"
        case .cursorExpired: text = "目录已变化，请刷新"
        case .forbidden: text = "Graph 面板未获授权"
        case .unavailable: text = "Graph 读取失败"
        }
        return PanelDisplayText.display(text)
    }

    init(_ error: any Error) {
        if case APIClientError.remote(_, let code) = error {
            self = Self(rawValue: code) ?? .unavailable
        } else {
            self = .unavailable
        }
    }
}

/// The only Graph data source is the local API. Selection generations fence
/// every response, including responses that arrive after cancellation.
@MainActor @Observable
final class GraphPanelStore {
    static let panelKey = PanelKey(pluginID: "graph", panelID: "directory")
    private let client: APIClient
    private let loads = InFlightLoads()
    private var generation = 0
    private var accessGeneration = 0
    private var accessRevision: Int?
    private var operation: Task<Void, Never>?
    private var directoryUpdate: Task<Void, Never>?
    private var nodeReadRevision = 0
    private(set) var projects: [GraphProject] = []
    private(set) var nodes: [GraphNode] = []
    private(set) var evidence: [GraphEvidence] = []
    private(set) var detail: GraphEvidenceDetail?
    private(set) var projectID: String?
    private(set) var nodeID: String?
    private(set) var attempt: Int?
    private(set) var evidenceID: String?
    private(set) var evidenceVersion: String?
    private(set) var error: GraphPanelError?
    private(set) var loading = false
    private(set) var authorized = false

    init(client: APIClient) { self.client = client }

    @discardableResult private func invalidate() -> Int {
        generation += 1
        operation?.cancel()
        operation = nil
        loading = false
        return generation
    }

    private func clearEvidence() {
        evidence = []; detail = nil; evidenceID = nil; evidenceVersion = nil
    }

    private func clearSelection() {
        nodeReadRevision += 1
        projectID = nil; nodeID = nil; attempt = nil; nodes = []
        clearEvidence()
    }

    func clearAccess() {
        directoryUpdate?.cancel(); directoryUpdate = nil
        accessGeneration += 1
        invalidate()
        authorized = false; accessRevision = nil
        projects = []; clearSelection(); error = nil
    }

    /// Plugin settings currently have no change event. Recheck while the panel
    /// is mounted; a failed check also invalidates all previously read data.
    func checkAccess() async {
        let ticket = accessGeneration
        do {
            let plugin = try await client.get(["v1", "plugins", "graph"], as: AnpaiAPI.Plugin.self)
            try Task.checkCancellation()
            guard ticket == accessGeneration else { return }
            let allowed = plugin.id == "graph" && plugin.enabled && plugin.grants.contains("panels.update")
                && plugin.panels.contains { $0.id == "directory" && $0.kind == "list" && $0.slot == "right" }
            guard allowed else { clearAccess(); error = .forbidden; return }
            if !authorized || accessRevision != plugin.revision {
                clearAccess()
                authorized = true; accessRevision = plugin.revision
                reload()
            }
        } catch {
            guard ticket == accessGeneration, !(error is CancellationError) else { return }
            clearAccess(); self.error = GraphPanelError(error)
        }
    }

    func run() async {
        defer { clearAccess() }
        while !Task.isCancelled {
            await checkAccess()
            do { try await Task.sleep(for: .seconds(2)) } catch { return }
        }
    }

    func panelUpdated() {
        guard authorized else { return }
        directoryUpdate?.cancel()
        directoryUpdate = loads.track { await self.loadDirectoryUpdate() }
    }

    func refreshNodes(for project: String) {
        guard projectID == project else { return }
        panelUpdated()
    }

    func reload() {
        directoryUpdate?.cancel(); directoryUpdate = nil
        let token = invalidate()
        projects = []; clearSelection(); error = nil
        guard authorized else { return }
        loading = true
        operation = loads.track { await self.loadProjects(token) }
    }

    func selectProject(_ id: String) {
        let token = invalidate()
        clearSelection(); error = nil
        guard authorized, projects.contains(where: { $0.id == id }) else { return }
        projectID = id; loading = true
        operation = loads.track { await self.loadNodes(id, token) }
    }

    func selectNode(_ id: String) {
        invalidate()
        nodeID = nil; attempt = nil; clearEvidence(); error = nil
        guard authorized, let selected = nodes.first(where: { $0.id == id }) else { return }
        nodeID = id
        if let latest = selected.latest_attempt { selectAttempt(latest) }
    }

    func selectAttempt(_ value: Int) {
        let token = invalidate()
        attempt = nil; clearEvidence(); error = nil
        guard authorized, let projectID, let nodeID,
              let latest = nodes.first(where: { $0.id == nodeID })?.latest_attempt,
              value > 0, value <= latest else { return }
        attempt = value; loading = true
        operation = loads.track { await self.loadEvidence(projectID, nodeID, value, token) }
    }

    func selectEvidence(_ id: String) {
        let token = invalidate()
        detail = nil; evidenceID = nil; error = nil
        guard authorized, let projectID, let nodeID, let attempt, let version = evidenceVersion,
              let item = evidence.first(where: { $0.id == id }) else { return }
        evidenceID = id; loading = true
        operation = loads.track { await self.loadDetail(projectID, nodeID, attempt, version, item, token) }
    }

    /// Resumes once every load has finished, including one that a newer selection superseded.
    func waitForIdle() async { await loads.wait() }

    func waitForLoad() async {
        await operation?.value
        await directoryUpdate?.value
    }

    private func path(_ project: String, _ node: String, _ attempt: Int) -> [String] {
        ["v1", "plugins", "graph", "projects", project, "nodes", node, "attempts", String(attempt), "evidence"]
    }

    /// Each response has at most 50 rows. A repeated cursor, duplicate ID,
    /// mixed version, or runaway pagination is an error, never truncation.
    private func pages<Item: Decodable & Identifiable & Sendable>(
        _ path: [String], project: String? = nil, node: String? = nil, attempt: Int? = nil
    ) async throws -> (String, [Item]) where Item.ID == String {
        var cursor: String?, version: String?, seenCursors: Set<String> = [], seenIDs: Set<String> = []
        var items: [Item] = []
        for _ in 0..<4096 {
            var query = ["limit": "50"]
            if let cursor { query["cursor"] = cursor }
            let page = try await client.get(path, query: query, as: GraphPage<Item>.self)
            try Task.checkCancellation()
            guard !page.version.isEmpty, page.items.count <= 50,
                  version == nil || version == page.version,
                  page.project == project, page.node == node, page.attempt == attempt,
                  page.items.allSatisfy({ seenIDs.insert($0.id).inserted }) else { throw APIClientError.invalidResponse }
            version = page.version
            items.append(contentsOf: page.items)
            guard let next = page.next_cursor else { return (page.version, items) }
            guard !next.isEmpty, seenCursors.insert(next).inserted else { throw APIClientError.invalidResponse }
            cursor = next
        }
        throw APIClientError.invalidResponse
    }

    private func retry<T>(_ work: () async throws -> T) async throws -> T {
        do { return try await work() }
        catch APIClientError.remote(_, let code) where code == "CURSOR_EXPIRED" || code == "GRAPH_SNAPSHOT_CHANGED" {
            try Task.checkCancellation()
            return try await work()
        }
    }

    private func failed(_ problem: any Error, _ token: Int) {
        guard token == generation, !(problem is CancellationError) else { return }
        loading = false
        error = GraphPanelError(problem)
        if error == .forbidden { clearAccess(); error = .forbidden }
    }

    private func loadProjects(_ token: Int) async {
        do {
            let (_, values): (String, [GraphProject]) = try await retry {
                try await pages(["v1", "plugins", "graph", "projects"])
            }
            guard token == generation, authorized else { return }
            projects = values; loading = false
        } catch { failed(error, token) }
    }

    private func readNodes(_ project: String) async throws -> [GraphNode] {
        let (_, values): (String, [GraphNode]) = try await retry {
            try await pages(["v1", "plugins", "graph", "projects", project, "nodes"], project: project)
        }
        return values
    }

    private func loadNodes(_ project: String, _ token: Int) async {
        let revision = nodeReadRevision
        do {
            let values = try await readNodes(project)
            guard token == generation, authorized, projectID == project else { return }
            if revision == nodeReadRevision { nodes = values }
            loading = false
        } catch {
            guard revision == nodeReadRevision else {
                if token == generation { loading = false }
                return
            }
            failed(error, token)
        }
    }

    private func loadDirectoryUpdate() async {
        var selectedProject: String?
        do {
            let (_, values): (String, [GraphProject]) = try await retry {
                try await pages(["v1", "plugins", "graph", "projects"])
            }
            try Task.checkCancellation()
            guard authorized else { return }
            projects = values
            guard let projectID else { return }
            guard values.contains(where: { $0.id == projectID }) else {
                invalidate()
                clearSelection()
                return
            }
            selectedProject = projectID
            let revision = nodeReadRevision
            let refreshedNodes = try await readNodes(projectID)
            try Task.checkCancellation()
            guard authorized, self.projectID == projectID, revision == nodeReadRevision else { return }
            nodeReadRevision += 1
            nodes = refreshedNodes
            if let nodeID {
                let selected = nodes.first { $0.id == nodeID }
                if selected == nil || (attempt ?? 0) > (selected?.latest_attempt ?? 0) {
                    invalidate()
                    if selected == nil { self.nodeID = nil }
                    attempt = nil
                    clearEvidence()
                }
            }
        } catch {
            guard !Task.isCancelled, authorized, selectedProject == nil || selectedProject == projectID else { return }
            let problem = GraphPanelError(error)
            if problem == .forbidden { clearAccess() }
            self.error = problem
        }
    }

    private func loadEvidence(_ project: String, _ node: String, _ attempt: Int, _ token: Int) async {
        do {
            let (version, values): (String, [GraphEvidence]) = try await retry {
                try await pages(path(project, node, attempt), project: project, node: node, attempt: attempt)
            }
            guard token == generation, authorized, projectID == project, nodeID == node, self.attempt == attempt else { return }
            evidenceVersion = version; evidence = values; loading = false
        } catch { failed(error, token) }
    }

    private func loadDetail(_ project: String, _ node: String, _ attempt: Int, _ version: String,
                            _ item: GraphEvidence, _ token: Int) async {
        do {
            let result = try await client.get(path(project, node, attempt) + [item.id], query: ["version": version],
                                              as: GraphEvidenceDetail.self)
            guard token == generation, authorized, projectID == project, nodeID == node,
                  self.attempt == attempt, evidenceID == item.id, evidenceVersion == version else { return }
            guard result.project == project, result.node == node, result.attempt == attempt,
                  result.version == version, result.id == item.id, result.path == item.path,
                  result.kind == item.kind, result.type == item.type, result.submitted_sha256 == item.submitted_sha256,
                  result.verified, result.current_sha256 == result.submitted_sha256 else { throw APIClientError.invalidResponse }
            detail = result; loading = false
        } catch APIClientError.remote(_, let code) where code == "GRAPH_SNAPSHOT_CHANGED" || code == "CURSOR_EXPIRED" {
            guard token == generation else { return }
            // The old list version is no longer a valid basis for verification.
            clearEvidence(); error = GraphPanelError(rawValue: code); loading = true
            operation = loads.track { await self.loadEvidence(project, node, attempt, token) }
        } catch { failed(error, token) }
    }
}
