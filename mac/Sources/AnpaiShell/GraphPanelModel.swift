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

/// Graph node states in the words the window uses (audit §5.9). A state the
/// contract does not list keeps its cleaned raw value: nothing is guessed.
enum GraphNodeStatusText {
    static func label(_ raw: String) -> String {
        switch raw {
        case "planned": "未开始"
        case "ready": "可以开工"
        case "running": "进行中"
        case "submitted": "待验收"
        case "accepted": "已通过"
        case "rework": "要返工"
        case "blocked": "卡住了"
        case "failed": "失败"
        case "superseded": "已被取代"
        default: PanelDisplayText.display(raw)
        }
    }
}

extension GraphNode {
    var displayName: String { graphDisplayLabel(short_name, id) }
    var displayID: String { PanelDisplayText.display(id) }
    var displayStatus: String { GraphNodeStatusText.label(status) }
}

extension GraphEvidence {
    var displayPath: String { PanelDisplayText.display(path) }
    var displayHash: String { PanelDisplayText.display(submitted_sha256) }
    /// The list names a piece of evidence by its last path segment. A trailing
    /// slash is dropped first; a path that is only slashes stays whole.
    var displayName: String {
        var trimmed = Substring(path)
        while trimmed.hasSuffix("/") { trimmed = trimmed.dropLast() }
        guard let last = trimmed.split(separator: "/").last else { return displayPath }
        return PanelDisplayText.display(String(last))
    }
    var isDirectory: Bool { type == "directory" }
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
        case .evidenceChanged: text = "这份证据与记录不一致"
        case .evidenceOutsideProject: text = "证据引用超出项目范围"
        case .bindingMismatch: text = "证据与项目、节点或尝试不匹配"
        case .snapshotChanged: text = "读不到最新数据"
        case .sourceUnavailable: text = "Graph 数据源不可用"
        // Never shown: `shownMessage` folds it into the moved-snapshot line. The text
        // stays distinct because the M4 suite pins seven different messages.
        case .cursorExpired: text = "目录已变化，请刷新"
        case .forbidden: text = "项目访问已关闭"
        case .unavailable: text = "Graph 读取失败"
        }
        return PanelDisplayText.display(text)
    }

    /// What the panel shows. A cursor that expired and a snapshot that moved are
    /// the same thing to the person: the data changed under the read, and the
    /// automatic re-read did not settle it.
    var shownMessage: String {
        self == .cursorExpired ? Self.snapshotChanged.message : message
    }

    init(_ error: any Error) {
        if case APIClientError.remote(_, let code) = error {
            self = Self(rawValue: code) ?? .unavailable
        } else {
            self = .unavailable
        }
    }
}

/// Where the shell keeps the project chosen last in the right column. Tests and
/// previews leave it out, so nothing is remembered there.
struct GraphProjectMemory {
    let load: () -> String?
    let save: (String) -> Void

    static func defaults(_ defaults: UserDefaults, key: String = "graphProject") -> Self {
        Self(load: { defaults.string(forKey: key) }, save: { defaults.set($0, forKey: key) })
    }
}

/// The layer a read belongs to. One value says what is being read and, after a
/// failure, where it failed; nothing else mirrors it.
enum GraphReadLayer: Equatable, Sendable {
    case projects, nodes, evidence, detail
}

/// The failure the panel shows, with the place it belongs to. A closed grant
/// is offered the settings only when the person can change it there.
struct GraphFailure: Equatable, Sendable {
    enum Place: Equatable, Sendable {
        case access(fixable: Bool)
        case read(GraphReadLayer)
    }
    let error: GraphPanelError
    let place: Place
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
    private var runTicket = 0
    /// The first directory read picks a project at most once per store (G6).
    /// A reload, a new grant or a service restart never picks one again.
    private var directoryRead = false
    private(set) var projects: [GraphProject] = []
    private(set) var nodes: [GraphNode] = []
    private(set) var evidence: [GraphEvidence] = []
    private(set) var detail: GraphEvidenceDetail?
    private(set) var projectID: String?
    private(set) var nodeID: String?
    private(set) var attempt: Int?
    private(set) var evidenceID: String?
    private(set) var evidenceVersion: String?
    private(set) var failure: GraphFailure?
    private(set) var reading: GraphReadLayer?
    private(set) var authorized = false
    /// The panel left the window while access was granted. What was open is
    /// kept, but none of it is shown again until the next access check passes.
    private(set) var suspended = false
    var projectMemory: GraphProjectMemory?

    var error: GraphPanelError? { failure?.error }
    var loading: Bool { reading != nil }

    init(client: APIClient) { self.client = client }

    @discardableResult private func invalidate() -> Int {
        generation += 1
        operation?.cancel()
        operation = nil
        reading = nil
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
        authorized = false; accessRevision = nil; suspended = false
        projects = []; clearSelection(); failure = nil
    }

    /// Plugin settings currently have no change event. Recheck while the panel
    /// is mounted; a failed check also invalidates all previously read data.
    /// A revision change that still allows the panel keeps what is open (G1).
    func checkAccess() async {
        let ticket = accessGeneration
        do {
            let plugin = try await client.get(["v1", "plugins", "graph"], as: AnpaiAPI.Plugin.self)
            try Task.checkCancellation()
            guard ticket == accessGeneration else { return }
            let declared = plugin.id == "graph"
                && plugin.panels.contains { $0.id == "directory" && $0.kind == "list" && $0.slot == "right" }
            let allowed = declared && plugin.enabled && plugin.grants.contains("panels.update")
            guard allowed else {
                clearAccess()
                failure = GraphFailure(error: .forbidden, place: .access(fixable: declared))
                return
            }
            suspended = false
            if !authorized {
                clearAccess()
                authorized = true; accessRevision = plugin.revision
                reload()
            } else if accessRevision != plugin.revision {
                accessRevision = plugin.revision
                panelUpdated()
            }
        } catch {
            guard ticket == accessGeneration, !(error is CancellationError) else { return }
            clearAccess()
            failure = GraphFailure(error: GraphPanelError(error), place: .access(fixable: false))
        }
    }

    /// Checks access while the panel is in the window. Only the newest loop
    /// polls; leaving the window suspends what is open instead of clearing it,
    /// so the right column can close and reopen without losing it (H2).
    func run() async {
        runTicket += 1
        let ticket = runTicket
        defer { if ticket == runTicket, authorized { suspended = true } }
        while !Task.isCancelled && ticket == runTicket {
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

    /// Reads the directory from scratch. Used when access is newly granted.
    func reload() {
        directoryUpdate?.cancel(); directoryUpdate = nil
        let token = invalidate()
        projects = []; clearSelection(); failure = nil
        guard authorized else { return }
        reading = .projects
        operation = loads.track { await self.loadProjects(token) }
    }

    /// The person asked for a fresh read. What is open stays open and what
    /// has vanished closes (G1); a list that failed to load is read again.
    func reread() {
        guard authorized else { return }
        guard let projectID else { reload(); return }
        if case .read(let layer)? = failure?.place {
            // A node list that never loaded is read in its own layer, so it says
            // 正在读取… and never 还没有节点 before the read settles.
            if layer == .nodes && nodes.isEmpty { selectProject(projectID); return }
            if layer != .detail { failure = nil }
        }
        panelUpdated()
        if let attempt, evidenceVersion == nil, reading != .evidence { selectAttempt(attempt) }
    }

    func selectProject(_ id: String) {
        let token = invalidate()
        clearSelection(); failure = nil
        guard authorized, projects.contains(where: { $0.id == id }) else { return }
        projectID = id; reading = .nodes
        projectMemory?.save(id)
        operation = loads.track { await self.loadNodes(id, token) }
    }

    func selectNode(_ id: String) {
        invalidate()
        nodeID = nil; attempt = nil; clearEvidence(); failure = nil
        guard authorized, let selected = nodes.first(where: { $0.id == id }) else { return }
        nodeID = id
        if let latest = selected.latest_attempt { selectAttempt(latest) }
    }

    func selectAttempt(_ value: Int) {
        let token = invalidate()
        attempt = nil; clearEvidence(); failure = nil
        guard authorized, let projectID, let nodeID,
              let latest = nodes.first(where: { $0.id == nodeID })?.latest_attempt,
              value > 0, value <= latest else { return }
        attempt = value; reading = .evidence
        operation = loads.track { await self.loadEvidence(projectID, nodeID, value, token) }
    }

    func selectEvidence(_ id: String) { selectEvidence(id, mayReread: true) }

    private func selectEvidence(_ id: String, mayReread: Bool) {
        let token = invalidate()
        detail = nil; evidenceID = nil; failure = nil
        guard authorized, let projectID, let nodeID, let attempt, let version = evidenceVersion,
              let item = evidence.first(where: { $0.id == id }) else { return }
        evidenceID = id; reading = .detail
        operation = loads.track {
            await self.loadDetail(projectID, nodeID, attempt, version, item, mayReread: mayReread, token)
        }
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

    /// The data moving under a read is settled by reading again once, before
    /// anything is shown (G5).
    private func retry<T>(_ work: () async throws -> T) async throws -> T {
        do { return try await work() }
        catch APIClientError.remote(_, let code) where code == "CURSOR_EXPIRED" || code == "GRAPH_SNAPSHOT_CHANGED" {
            try Task.checkCancellation()
            return try await work()
        }
    }

    private func failed(_ problem: any Error, _ token: Int, at layer: GraphReadLayer) {
        guard token == generation, !(problem is CancellationError) else { return }
        reading = nil
        let error = GraphPanelError(problem)
        if error == .forbidden {
            clearAccess()
            failure = GraphFailure(error: .forbidden, place: .access(fixable: false))
        } else {
            failure = GraphFailure(error: error, place: .read(layer))
        }
    }

    private func loadProjects(_ token: Int) async {
        do {
            let (_, values): (String, [GraphProject]) = try await retry {
                try await pages(["v1", "plugins", "graph", "projects"])
            }
            guard token == generation, authorized else { return }
            projects = values; reading = nil
            chooseFirstProject(values)
        } catch { failed(error, token, at: .projects) }
    }

    /// The first directory this store reads opens a project when the choice is
    /// obvious: the only one, or the one chosen last time while it is still listed.
    private func chooseFirstProject(_ values: [GraphProject]) {
        guard !directoryRead else { return }
        directoryRead = true
        if values.count == 1 {
            selectProject(values[0].id)
        } else if let last = projectMemory?.load(), values.contains(where: { $0.id == last }) {
            selectProject(last)
        }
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
            reading = nil
        } catch {
            guard revision == nodeReadRevision else {
                if token == generation { reading = nil }
                return
            }
            failed(error, token, at: .nodes)
        }
    }

    /// A background refresh keeps the project, node, attempt and evidence that
    /// still exist. Only a vanished layer closes; a read failure of the lists it
    /// refreshes is cleared once they read again.
    private func loadDirectoryUpdate() async {
        var selectedProject: String?
        do {
            let (_, values): (String, [GraphProject]) = try await retry {
                try await pages(["v1", "plugins", "graph", "projects"])
            }
            try Task.checkCancellation()
            guard authorized else { return }
            projects = values
            if failure?.place == .read(.projects) { failure = nil }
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
            if failure?.place == .read(.nodes) { failure = nil }
            if let nodeID {
                let selected = nodes.first { $0.id == nodeID }
                if selected == nil || (attempt ?? 0) > (selected?.latest_attempt ?? 0) {
                    invalidate()
                    if selected == nil { self.nodeID = nil }
                    attempt = nil
                    clearEvidence()
                    if case .read(let layer)? = failure?.place, layer == .evidence || layer == .detail { failure = nil }
                }
            }
        } catch {
            guard !Task.isCancelled, authorized, selectedProject == nil || selectedProject == projectID else { return }
            let problem = GraphPanelError(error)
            if problem == .forbidden {
                clearAccess()
                failure = GraphFailure(error: .forbidden, place: .access(fixable: false))
            } else {
                failure = GraphFailure(error: problem, place: .read(selectedProject == nil ? .projects : .nodes))
            }
        }
    }

    private func loadEvidence(_ project: String, _ node: String, _ attempt: Int, _ token: Int,
                              reverify: GraphEvidence? = nil) async {
        do {
            let (version, values): (String, [GraphEvidence]) = try await retry {
                try await pages(path(project, node, attempt), project: project, node: node, attempt: attempt)
            }
            guard token == generation, authorized, projectID == project, nodeID == node, self.attempt == attempt else { return }
            evidenceVersion = version; evidence = values; reading = nil
            // The evidence that was being verified is verified again once, against the new list.
            if let reverify, values.contains(reverify) { selectEvidence(reverify.id, mayReread: false) }
        } catch { failed(error, token, at: .evidence) }
    }

    private func loadDetail(_ project: String, _ node: String, _ attempt: Int, _ version: String,
                            _ item: GraphEvidence, mayReread: Bool, _ token: Int) async {
        do {
            let result = try await client.get(path(project, node, attempt) + [item.id], query: ["version": version],
                                              as: GraphEvidenceDetail.self)
            guard token == generation, authorized, projectID == project, nodeID == node,
                  self.attempt == attempt, evidenceID == item.id, evidenceVersion == version else { return }
            guard result.project == project, result.node == node, result.attempt == attempt,
                  result.version == version, result.id == item.id, result.path == item.path,
                  result.kind == item.kind, result.type == item.type, result.submitted_sha256 == item.submitted_sha256,
                  result.verified, result.current_sha256 == result.submitted_sha256 else { throw APIClientError.invalidResponse }
            detail = result; reading = nil
        } catch APIClientError.remote(_, let code)
                    where mayReread && (code == "GRAPH_SNAPSHOT_CHANGED" || code == "CURSOR_EXPIRED") {
            guard token == generation else { return }
            // The old list version is no longer a valid basis for verification.
            // The list is read again by itself; nobody is asked to refresh (G5).
            clearEvidence(); failure = nil; reading = .evidence
            operation = loads.track { await self.loadEvidence(project, node, attempt, token, reverify: item) }
        } catch { failed(error, token, at: .detail) }
    }
}
