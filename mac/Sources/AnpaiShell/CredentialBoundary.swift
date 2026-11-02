import DataSources
import Providers

/// Which data sources the shell may read a quota from.
///
/// The shell shows quota rings without ever touching a credential store. Liang's
/// providers would read one the moment `Provider.isAvailable` or
/// `Provider.refresh` runs — a `keychain` lookup, a key kept in Liang's own
/// vault (`setting`), or a browser's cookies. So a provider is only built when
/// **every** data source it ships (including the hidden fallbacks) reads at
/// most a file or an environment variable on this Mac.
///
/// `grok-team` is the case the review found: its default source carries a
/// `keychain` item, so it is refused here and never constructed.
public enum CredentialBoundary {
    public enum Verdict: Equatable, Sendable {
        /// No credential, or one this Mac keeps in a file or the environment.
        case localOnly
        /// A credential store: the keychain, Liang's vault, a browser.
        case needsKey
    }

    /// The verdict for a whole definition: one source needing a key refuses it.
    public static func verdict(for definition: ProviderDefinition) -> Verdict {
        definition.dataSources.contains { readsCredentialStore($0.credential) } ? .needsKey : .localOnly
    }

    /// Whether one lookup reaches a credential store. `firstOf`, `refined` and
    /// `refreshing` are walked: a keychain item nested in any of them counts.
    public static func readsCredentialStore(_ lookup: CredentialLookup?) -> Bool {
        switch lookup {
        case nil:
            return false
        case .environment, .jsonFile, .sqlite:
            return false
        case .keychain, .setting, .browserCookies, .browserStorage:
            return true
        case .refined(let base, _), .refreshing(let base, _):
            return readsCredentialStore(base)
        case .firstOf(let lookups):
            return lookups.contains { readsCredentialStore($0) }
        }
    }
}
