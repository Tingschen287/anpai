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
            snapshot = try await client.readProject()
            errorCode = nil
            if let selectedNode, let current = snapshot?.nodes.first(where: { $0.id == selectedNode.id }) {
                self.selectedNode = current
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
        selectedNode = snapshot?.nodes.first { $0.id == id }
        guard let client else { return }
        do {
            selectedNode = try await client.readNode(id: id)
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
        if let current = snapshot?.nodes.first(where: { $0.id == id }) {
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
}
