import Foundation
import Observation

@MainActor
@Observable
public final class ShellState {
    public var route: ShellRoute
    public var showsBoard = false
    public var showsSettings = false

    private let preferences: ShellPreferences

    public init(preferences: ShellPreferences) {
        self.preferences = preferences
        route = preferences.route
    }

    public func select(section: ShellRoute.Section) {
        route.section = section
        route.nodeID = nil
        preferences.remember(route)
    }

    public func select(leadID: String) {
        route.section = .conversation
        route.leadID = leadID
        route.workerID = nil
        route.nodeID = nil
        preferences.remember(route)
    }

    public func select(nodeID: String?) {
        route.nodeID = nodeID
        preferences.remember(route)
    }
}
