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

    /// Restores the object the shell was left on (design §2.3, owner Q4: pending decisions never jump).
    /// Uses the project read already in hand, so a node that disappeared does not raise an error.
    public func restoreSelection(_ route: ShellRoute) {
        selectedNode = route.nodeID.flatMap { id in snapshot?.nodes.first { $0.id == id } }
    }
}
