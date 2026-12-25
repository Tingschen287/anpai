import Foundation
import Observation

/// Local-only persistence for archived supervisor bot IDs.
/// Archiving hides a supervisor from the active chat sidebar without deleting any ledger data.
@MainActor @Observable
final class ArchivedSupervisorsStore {
    static let storageKey = "archivedSupervisorBotIDs"

    @ObservationIgnored private let defaults: UserDefaults?
    private(set) var archivedIDs: Set<String>

    init(defaults: UserDefaults? = .standard) {
        self.defaults = defaults
        if let stored = defaults?.stringArray(forKey: Self.storageKey) {
            self.archivedIDs = Set(stored.filter { !$0.isEmpty })
        } else {
            self.archivedIDs = []
        }
    }

    func isArchived(_ botID: String) -> Bool {
        archivedIDs.contains(botID)
    }

    func archive(_ botID: String) {
        let trimmed = botID.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, archivedIDs.insert(trimmed).inserted else { return }
        persist()
    }

    func unarchive(_ botID: String) {
        guard archivedIDs.remove(botID) != nil else { return }
        persist()
    }

    /// Safely filters stored archived IDs against currently known bots for display without deleting
    /// unknown IDs from persistence (e.g. during transient offline or partial snapshots).
    func prune<S: Sequence>(existingBotIDs: S) -> Set<String> where S.Element == String {
        archivedIDs.intersection(existingBotIDs)
    }

    private func persist() {
        defaults?.set(archivedIDs.sorted(), forKey: Self.storageKey)
    }
}
