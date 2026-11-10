import Foundation
import Observation

@MainActor
@Observable
public final class ShellState {
    public var route: ShellRoute
    public var showsBoard = false
    public var showsWork = false
    public var showsSettings = false

    private let preferences: ShellPreferences
    /// Clears the object the main column is showing. Entering a section means
    /// leaving the node detail: without this the「员工」page kept drawing the
    /// node the context column had selected (R4).
    private let clearSelection: () -> Void

    public init(preferences: ShellPreferences, clearSelection: @escaping () -> Void = {}) {
        self.preferences = preferences
        self.clearSelection = clearSelection
        route = preferences.route
    }

    public func select(section: ShellRoute.Section) {
        route.section = section
        route.nodeID = nil
        clearSelection()
        preferences.remember(route)
    }

    public func select(leadID: String) {
        route.section = .conversation
        route.leadID = leadID
        route.workerID = nil
        route.nodeID = nil
        clearSelection()
        preferences.remember(route)
    }

    public func select(nodeID: String?) {
        route.nodeID = nodeID
        preferences.remember(route)
    }
}
