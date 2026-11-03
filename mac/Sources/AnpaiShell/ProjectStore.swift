import Foundation
import Observation

@MainActor
@Observable
public final class ProjectStore {
    public var snapshot: ProjectSnapshot?
    public var errorCode: String?
    public var isLoading = false
    public var selectedNode: NodeSummary?

    private let client: (any ProjectReading)?

    public init(client: any ProjectReading) {
        self.client = client
    }

    public init(snapshot: ProjectSnapshot) {
        self.snapshot = snapshot
        client = nil
    }

    public func refresh() async {
        guard let client, !isLoading else { return }
        isLoading = true
        defer { isLoading = false }
        do {
            let previous = snapshot?.nodes ?? []
            let selected = selectedNode
            snapshot = try await client.readProject()
            errorCode = nil
            let known = previous + (selected.map { [$0] } ?? [])
            if var nodes = snapshot?.nodes {
                nodes = nodes.map { node in
                    node.keepingShortName(from: Self.named(node.id, in: known))
                }
                snapshot?.nodes = nodes
            }
            if let selected, let current = snapshot?.nodes.first(where: { $0.id == selected.id }) {
                self.selectedNode = current.keepingShortName(from: selected)
            }
        } catch let error as ReadServiceError {
            errorCode = error.code
        } catch {
            errorCode = "invalid_response"
        }
    }

    public func selectNode(id: String?) async {
        guard let id else {
            selectedNode = nil
            return
        }
        let listed = snapshot?.nodes.first { $0.id == id }
        selectedNode = listed
        guard let client else { return }
        do {
            selectedNode = try await client.readNode(id: id).keepingShortName(from: listed)
        } catch let error as ReadServiceError {
            errorCode = error.code
        } catch {
            errorCode = "invalid_response"
        }
    }

    /// Restores the object the shell was left on (design §2.3, owner Q4:
    /// pending decisions never jump). The project read already in hand
    /// answers first; a node it no longer lists is still asked for by its
    /// saved id (R2 — a quiet node whose last event fell outside any recent
    /// window stays restorable), and only a node the ledger itself has never
    /// heard of is dropped without an error.
    public func restoreSelection(_ route: ShellRoute) async {
        guard let id = route.nodeID else {
            selectedNode = nil
            return
        }
        if var current = snapshot?.nodes.first(where: { $0.id == id }) {
            // The catalogue row is the snapshot for status. If it has no
            // name, ask read-node — that op can still carry short_name —
            // and keep the name on the catalogue row (R3).
            if current.shortName == nil || current.shortName?.isEmpty == true, let client {
                if let fetched = try? await client.readNode(id: id) {
                    current = current.keepingShortName(from: fetched)
                }
            }
            selectedNode = current
            return
        }
        guard let client else {
            selectedNode = nil
            return
        }
        do {
            selectedNode = try await client.readNode(id: id)
        } catch {
            selectedNode = nil
        }
    }

    /// The latest row in `nodes` that actually carries a short name.
    private static func named(_ id: String, in nodes: [NodeSummary]) -> NodeSummary? {
        nodes.last { $0.id == id && ($0.shortName?.isEmpty == false) }
    }
}
