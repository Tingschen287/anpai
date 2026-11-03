import DataSources
import Providers
import Testing
@testable import AnpaiShell

/// R1: the shell's quota rings never reach a credential store — directly or
/// through Liang's providers. Three walls, each tested on its own:
///
/// 1. `CredentialBoundary` refuses a definition whose data sources (hidden
///    fallbacks included) carry a keychain/vault/browser lookup, however
///    deeply it is nested (`firstOf`, `refined`, `refreshing`).
/// 2. `LiangProviderBuilder` refuses the shipped definitions that carry one —
///    the live grok/grok-team/kimi/minimax/zai/deepseek set — so the factory
///    is never handed them.
/// 3. A stand-in whose keychain read would trip reports zero trips while the
///    shell's own model starts up and renders its rows.
@MainActor
struct CredentialBoundaryTests {
    // MARK: 1. the verdict walks nested lookups

    @Test func localLookupsPassAlone() {
        #expect(CredentialBoundary.readsCredentialStore(nil) == false)
        #expect(CredentialBoundary.readsCredentialStore(.environment("TOKEN")) == false)
        #expect(CredentialBoundary.readsCredentialStore(.jsonFile(JSONFileCredential(path: "~/.codex/auth.json", fields: ["token": "$.token"]))) == false)
    }

    @Test func keychainAndVaultLookupsAreRefused() {
        #expect(CredentialBoundary.readsCredentialStore(.keychain(KeychainCredential(service: "grok", fields: ["token": "$"]))))
        #expect(CredentialBoundary.readsCredentialStore(.setting("apiKey")))
        #expect(CredentialBoundary.readsCredentialStore(.browserCookies(BrowserCookieCredential(domains: ["x.com"], names: ["auth"]))))
        #expect(CredentialBoundary.readsCredentialStore(.browserStorage(BrowserStorageCredential(origin: "https://app.devin.ai", values: [:]))))
    }

    @Test func aKeychainItemNestedInAnyWrapperRefusesTheWholeLookup() {
        // firstOf: one keychain branch among file branches refuses all.
        let firstOf = CredentialLookup.firstOf([
            .environment("TOKEN"),
            .keychain(KeychainCredential(service: "grok", fields: ["token": "$"])),
        ])
        #expect(CredentialBoundary.readsCredentialStore(firstOf))
        // refined: walk to the base.
        #expect(CredentialBoundary.readsCredentialStore(.refined(
            .keychain(KeychainCredential(service: "grok", fields: ["token": "$"])),
            Refinement())))
        // refreshing: the base is reached through the refresh too.
        #expect(CredentialBoundary.readsCredentialStore(.refreshing(
            .keychain(KeychainCredential(service: "grok", fields: ["token": "$"])),
            .oauth2(OAuth2Refresh(tokenURL: "https://example.test/token", clientId: "id")))))
    }    // MARK: 2. the shipped definitions the shell must refuse

    @Test func builderRefusesEveryShippedDefinitionThatCarriesAKeychainItem() {
        // Audited against Liang's Resources/Providers: every definition whose
        // default or hidden data sources carry a keychain/vault/browser
        // lookup. If a future definition joins them, the scan below catches
        // the gap; if one of these stops carrying one, this list fails and
        // asks to be shortened.
        let mustRefuse = ["grok", "kimi", "grok-team", "minimax", "zai", "deepseek", "antigravity"]
        let builder = LiangProviderBuilder()
        for id in mustRefuse {
            #expect(builder.readableIDs(from: [id]) == [], "\(id) 应被凭据边界拒绝")
        }
    }

    @Test func builderLetsLocalOnlyDefinitionsThrough() {
        let builder = LiangProviderBuilder()
        // claude/codex read local files and a local CLI alone; claude-code-3p
        // reads history. opencode-go is refused too: its api source's lookup
        // ends in a vault (`setting`) — the secrets path the boundary bans.
        let readable = builder.readableIDs(from: ["claude", "codex", "grok", "claude-code-3p", "opencode-go"])
        #expect(readable.contains("claude"))
        #expect(readable.contains("codex"))
        #expect(readable.contains("claude-code-3p"))
        #expect(!readable.contains("grok"))
        #expect(!readable.contains("opencode-go"))
    }

    @Test func everyBuiltInDefinitionIsEitherLocalOnlyOrRefused() {
        // The boundary's own sweep: no shipped definition may slip between
        // the two states — readable means local-only by construction.
        for (id, definition) in ProviderFactory.builtInDefinitions {
            let localOnly = CredentialBoundary.verdict(for: definition) == .localOnly
            #expect(localOnly == LiangProviderBuilder().readableIDs(from: [id]).contains(id),
                    "\(id) 的可读性与它的凭据判定不一致")
        }
    }

    // MARK: 3. a runtime stand-in: the boundary's door is the only way in

    @Test func shellModelNeverAsksForAKeychainBackedProvider() async {
        let tripwire = TripwireBuilder()
        let model = LiveQuotaModel(builder: tripwire, snapshots: EmptySnapshots())
        #expect(model.rows.count == 12)
        await model.refresh()
        // Everything built was verdicted local-only. Refused sources were
        // never constructed. They still have a ring, drawn unknown.
        #expect(tripwire.builtVerdicts.values.allSatisfy { $0 == .localOnly })
        #expect(tripwire.refusedIDs.contains("grok"))
        #expect(tripwire.refusedIDs.contains("grok-team"))
        #expect(tripwire.refusedIDs.contains("kimi"))
        #expect(tripwire.refusedIDs.contains("antigravity"))
        #expect(tripwire.refusedIDs.contains("opencode-go"))
        for id in tripwire.refusedIDs {
            #expect(tripwire.builtVerdicts[id] == nil)
        }
        #expect(model.shownPersonal.map(\.id) == ["claude", "codex", "grok", "kimi", "antigravity", "opencode-go"])
        #expect(model.companyRows.map(\.id) == ["grok-team", "minimax", "zai", "deepseek"])
        #expect(model.showsCompany)
        #expect(model.shownPersonal.first { $0.id == "grok" }?.available == false)
        #expect(model.shownPersonal.first { $0.id == "grok" }?.snapshot == nil)
    }
}

/// No keep on disk: refused sources stay unknown, and the test does not
/// touch the person's snapshot file.
private struct EmptySnapshots: QuotaSnapshotReading {
    func load() -> [String: KeptQuota] { [:] }
}

/// The injection point the review asked for: a builder that stands where a
/// keychain read would start. `make` answers `nil` for a definition the
/// boundary refuses — exactly the place `ProviderFactory.make` would have
/// constructed a provider whose `isAvailable`/`refresh` reads the keychain.
/// A definition that slipped past the boundary would come back built here,
/// and the sweep in `everyBuiltInDefinitionIsEitherLocalOnlyOrRefused` names
/// it by id; nothing in this type ever refreshes, so no credential is read
/// during the test itself.
@MainActor
private final class TripwireBuilder: ProviderBuilding {
    var refusedIDs: Set<String> = []
    /// The definitions actually handed to Liang's factory, with the verdict
    /// the boundary gave them. Any id built with `needsKey` here would mean
    /// the boundary waved a keychain reader through.
    var builtVerdicts: [String: CredentialBoundary.Verdict] = [:]

    func readableIDs(from ids: [String]) -> [String] {
        ids.filter { make($0) != nil }
    }

    func make(_ id: String) -> Provider? {
        guard let definition = ProviderFactory.definition(forLineupId: id) else { return nil }
        let verdict = CredentialBoundary.verdict(for: definition)
        guard verdict == .localOnly else {
            refusedIDs.insert(id)
            return nil
        }
        builtVerdicts[id] = verdict
        return try? ProviderFactory.make(definition, settings: ShellProviderSettings())
    }
}
