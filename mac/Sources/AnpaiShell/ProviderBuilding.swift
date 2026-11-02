import Foundation
import Providers

/// The shell's single door to a quota provider.
///
/// `LiveQuotaModel` never calls `ProviderFactory` itself: it asks this. The real
/// implementation refuses every definition `CredentialBoundary` calls
/// `needsKey` before Liang's factory is reached, and tests put a stand-in here
/// that trips when a credential-store definition arrives — the injection point
/// the review asked for, where a keychain read would otherwise start.
@MainActor
public protocol ProviderBuilding: AnyObject {
    /// The ids in `ids` this builder is willing to read, in their original order.
    func readableIDs(from ids: [String]) -> [String]
    /// A provider for a readable id; `nil` for anything refused.
    func make(_ id: String) -> Provider?
}

/// The real builder: Liang's shipped definitions, filtered by
/// `CredentialBoundary`, then `ProviderFactory.make` without a secret vault.
@MainActor
public final class LiangProviderBuilder: ProviderBuilding {
    private let settings = ShellProviderSettings()

    public init() {}

    public func readableIDs(from ids: [String]) -> [String] {
        ids.filter { definition(for: $0) != nil }
    }

    public func make(_ id: String) -> Provider? {
        guard let definition = definition(for: id) else { return nil }
        // No vault is handed over: even a `setting` lookup finds no key
        // behind it here, so no keychain item is ever reached.
        return try? ProviderFactory.make(definition, settings: settings)
    }

    /// A shipped definition, only when its own data sources read no credential
    /// store.
    private func definition(for id: String) -> ProviderDefinition? {
        guard let definition = ProviderFactory.definition(forLineupId: id),
              CredentialBoundary.verdict(for: definition) == .localOnly else { return nil }
        return definition
    }
}
