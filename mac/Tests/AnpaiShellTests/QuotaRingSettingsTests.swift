import AppKit
import Darwin
import Foundation
import LiangCore
import LiangUI
import Quotas
import SwiftUI
import Testing
@testable import AnpaiShell

@MainActor
struct QuotaRingSettingsTests {
    private func makeIsolatedEnvironment() throws -> (tempDir: URL, defaults: UserDefaults, suite: String) {
        let tempDir = FileManager.default.temporaryDirectory
            .appendingPathComponent("anpai-ring-settings-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: tempDir, withIntermediateDirectories: true,
                                                attributes: [.posixPermissions: 0o700])
        let suite = "AnpaiTests.QuotaRings.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        return (tempDir, defaults, suite)
    }

    @Test func logoIDMappingAndBundleImagesResolveForAllCoreSources() {
        #expect(RailRings.logoID(for: "minimax-code") == "minimax")
        let passthrough = ["claude", "codex", "grok", "kimi", "antigravity", "opencode-go", "company"]
        for id in passthrough {
            #expect(RailRings.logoID(for: id) == id)
        }

        // Wordmarks ("company", "jwipc") use the compact ratio so 1.45x width fits inside the ring.
        #expect(abs(RailRings.logoSize(for: "company") - Metrics.ring * 0.36) < 0.001)
        #expect(abs(RailRings.logoSize(for: "jwipc") - Metrics.ring * 0.36) < 0.001)
        #expect(abs(RailRings.logoSize(for: "claude") - Metrics.ring * 0.52) < 0.001)
        #expect(abs(RailRings.logoSize(for: "minimax-code") - Metrics.ring * 0.52) < 0.001)

        // Confirm bundled LiangUI Logos resolve to real non-nil images in both light and dark modes.
        let coreSources = ["claude", "codex", "grok", "kimi", "antigravity", "opencode-go", "minimax-code", "company"]
        for sourceID in coreSources {
            let logoID = RailRings.logoID(for: sourceID)
            for dark in [false, true] {
                let image = LiangUI.Logos.image(for: logoID, dark: dark)
                #expect(image != nil, "Missing LiangUI logo for \(sourceID) -> \(logoID) (dark=\(dark))")
            }
        }
    }

    @Test func hiddenSourcesPersistenceWrites0600AndMatchesLiangCoreLoad() throws {
        let (tempDir, defaults, suite) = try makeIsolatedEnvironment()
        defer {
            defaults.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: tempDir)
        }

        let fileURL = tempDir.appendingPathComponent("Liang", isDirectory: true)
            .appendingPathComponent("hidden-sources.json")
        let shellPrefs = ShellPreferences(defaults: defaults)
        let config = QuotaRingPreferences(preferences: shellPrefs, hiddenSourcesURL: fileURL)

        #expect(config.hidden.isEmpty)
        #expect(config.quotaOff.isEmpty)
        #expect(config.saveError == nil)

        #expect(config.setHidden("grok", true))
        #expect(config.setHidden(QuotaRingPreferences.companyID, true))
        #expect(config.setQuotaOff("codex", true))
        #expect(config.saveError == nil)

        // Verify 0600 permissions via lstat (no symlink following).
        var info = Darwin.stat()
        #expect(lstat(fileURL.path, &info) == 0)
        #expect((mode_t(info.st_mode) & S_IFMT) == S_IFREG)
        #expect((mode_t(info.st_mode) & 0o777) == 0o600)

        // Verify LiangCore.HiddenSources.load(from:) decodes the exact same sets.
        let reloadedByLiang = HiddenSources.load(from: fileURL)
        #expect(reloadedByLiang.hidden == Set(["grok", "company"]))
        #expect(reloadedByLiang.quotaOff == Set(["codex"]))

        // Verify usage-only sources cannot toggle quotaOff.
        #expect(QuotaRingPreferences.isUsageOnlySource("kimi"))
        #expect(QuotaRingPreferences.isUsageOnlySource("minimax-code"))
        #expect(!QuotaRingPreferences.isUsageOnlySource("claude"))
        #expect(!config.setQuotaOff("kimi", true))
        #expect(!config.isQuotaOff("kimi"))

        // Reconstructing from the same file restores both sets.
        let reopened = QuotaRingPreferences(preferences: ShellPreferences(defaults: defaults), hiddenSourcesURL: fileURL)
        #expect(reopened.hidden == Set(["grok", "company"]))
        #expect(reopened.quotaOff == Set(["codex"]))

        // Toggling back updates the file cleanly.
        #expect(reopened.setHidden("grok", false))
        #expect(reopened.setQuotaOff("codex", false))
        let updatedByLiang = HiddenSources.load(from: fileURL)
        #expect(updatedByLiang.hidden == Set(["company"]))
        #expect(updatedByLiang.quotaOff.isEmpty)
    }

    @Test func symlinkTargetIsRejectedWithoutOverwritingTarget() throws {
        let (tempDir, defaults, suite) = try makeIsolatedEnvironment()
        defer {
            defaults.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: tempDir)
        }

        let victimURL = tempDir.appendingPathComponent("victim.txt")
        let sentinel = "DO-NOT-TOUCH-SENTINEL\n"
        try Data(sentinel.utf8).write(to: victimURL)

        let symlinkURL = tempDir.appendingPathComponent("hidden-sources.json")
        try FileManager.default.createSymbolicLink(at: symlinkURL, withDestinationURL: victimURL)

        let config = QuotaRingPreferences(preferences: ShellPreferences(defaults: defaults),
                                          hiddenSourcesURL: symlinkURL)
        let saved = config.setHidden("claude", true)
        #expect(!saved)
        #expect(config.saveError != nil)
        #expect(!config.isHidden("claude"))

        // Victim file content must remain completely untouched, and symlink must still be a symlink.
        let after = try String(contentsOf: victimURL, encoding: .utf8)
        #expect(after == sentinel)
        var linkInfo = Darwin.stat()
        #expect(lstat(symlinkURL.path, &linkInfo) == 0)
        #expect((mode_t(linkInfo.st_mode) & S_IFMT) == S_IFLNK)

        // Dangling symlink must also be rejected.
        let danglingURL = tempDir.appendingPathComponent("dangling-hidden-sources.json")
        let nonexistent = tempDir.appendingPathComponent("does-not-exist.json")
        try FileManager.default.createSymbolicLink(at: danglingURL, withDestinationURL: nonexistent)
        let danglingConfig = QuotaRingPreferences(preferences: ShellPreferences(defaults: defaults),
                                                  hiddenSourcesURL: danglingURL)
        #expect(!danglingConfig.setHidden("grok", true))
        #expect(danglingConfig.saveError != nil)
        #expect(!FileManager.default.fileExists(atPath: nonexistent.path))
    }

    @Test func orderingFilteringPersistenceAndResetDefaults() throws {
        let (tempDir, defaults, suite) = try makeIsolatedEnvironment()
        defer {
            defaults.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: tempDir)
        }

        let fileURL = tempDir.appendingPathComponent("hidden-sources.json")
        let prefs = ShellPreferences(defaults: defaults)
        let config = QuotaRingPreferences(preferences: prefs, hiddenSourcesURL: fileURL)

        let sampleRows = ["claude", "codex", "grok", "kimi", "antigravity", "opencode-go", "minimax-code", "future-source"]
            .map { QuotaRow(id: $0) }

        // Default order preserves input order.
        #expect(config.orderedPersonal(sampleRows).map(\.id) == sampleRows.map(\.id))

        // Set a partial custom order and hide one source.
        config.setCustomOrder(["opencode-go", "kimi", "claude"])
        #expect(config.setHidden("grok", true))

        // Visible rows should put custom order first, filter out "grok", and keep remaining sources in original order.
        let ordered = config.orderedPersonal(sampleRows).map(\.id)
        #expect(ordered == ["opencode-go", "kimi", "claude", "codex", "antigravity", "minimax-code", "future-source"])

        // Move "kimi" up one slot within the personal list.
        let currentIDs = config.personalSourceIDs(presentRows: sampleRows)
        config.movePersonal("kimi", offset: -1, within: currentIDs)
        #expect(config.orderedPersonal(sampleRows).map(\.id).prefix(3) == ["kimi", "opencode-go", "claude"])

        // Reconstructing ShellPreferences & QuotaRingPreferences from the same UserDefaults preserves custom order.
        let restoredPrefs = ShellPreferences(defaults: defaults)
        let restoredConfig = QuotaRingPreferences(preferences: restoredPrefs, hiddenSourcesURL: fileURL)
        #expect(restoredPrefs.quotaRingOrder == prefs.quotaRingOrder)
        #expect(restoredConfig.orderedPersonal(sampleRows).map(\.id) == config.orderedPersonal(sampleRows).map(\.id))

        // Reset defaults clears custom order and restores hidden sources.
        #expect(restoredConfig.resetDefaults(restoreVisibility: true))
        #expect(restoredPrefs.quotaRingOrder.isEmpty)
        #expect(restoredConfig.hidden.isEmpty)
        #expect(restoredConfig.orderedPersonal(sampleRows).map(\.id) == sampleRows.map(\.id))
    }

    @Test func settingsSectionAndRailQuotaContractsRemainIntact() {
        #expect(SettingsSection.appearance.title == "外观")
        #expect(SettingsSection.quotaRings.title == "额度圆环")
        #expect(SettingsSection.plugins.title == "插件与定时")
        #expect(SettingsSection.workspace.title == "工作空间")

        let personal = RailQuota(id: "claude", number: 1, left: 72.4, available: true, stale: false)
        let company = RailQuota(id: "company", number: 2, left: nil, available: false, stale: false)
        #expect(personal.number == 1)
        #expect(personal.accessibilityLabel == "1，Claude，72%")
        #expect(company.number == 2)
        #expect(company.accessibilityLabel == "2，公司额度，暂无数据")
    }

    @Test func railRingsClosesOpenCardWhenHiddenAndSettingsViewRendersWithoutOverflow() throws {
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let prefs = ShellPreferences(defaults: nil)
        let ringConfig = QuotaRingPreferences(preferences: prefs, hiddenSourcesURL: nil)
        let quota = SyntheticQuotaModel()
        let ringState = ShellRingState(numbers: false)
        let ringActions = ShellRingActions(state: ringState, preferences: prefs) {}

        // Open the Claude ring, then hide it via ringConfig -> open card must close automatically.
        ringState.open = "claude"
        let railHost = NSHostingView(rootView: RailRings(model: quota, state: ringState,
                                                         actions: ringActions, ringConfig: ringConfig)
            .frame(width: Metrics.rail, height: 420))
        railHost.frame = NSRect(x: 0, y: 0, width: Metrics.rail, height: 420)
        railHost.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        railHost.layoutSubtreeIfNeeded()

        #expect(ringState.open == "claude")
        #expect(ringConfig.setHidden("claude", true))
        railHost.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        railHost.layoutSubtreeIfNeeded()
        #expect(ringState.open == nil)

        // Hiding company removes ring-company even when model.showsCompany is true.
        #expect(quota.showsCompany)
        #expect(ringConfig.setHidden(QuotaRingPreferences.companyID, true))
        railHost.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        railHost.layoutSubtreeIfNeeded()
        let railIDs = Self.axIdentifiers(in: railHost)
        #expect(!railIDs.contains("ring-claude"))
        #expect(!railIDs.contains("ring-company"))
        #expect(railIDs.contains("ring-codex"))

        // Windowless QuotaRingSettingsView renders all expected controls inside the 421pt settings pane width.
        let settingsHost = NSHostingView(rootView: QuotaRingSettingsView(preferences: prefs,
                                                                         ringConfig: ringConfig,
                                                                         presentPersonalRows: quota.shownPersonal)
            .padding(Space.l)
            .frame(width: 469, height: 480))
        settingsHost.frame = NSRect(x: 0, y: 0, width: 469, height: 480)
        settingsHost.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        settingsHost.layoutSubtreeIfNeeded()
        let settingsIDs = Self.axIdentifiers(in: settingsHost)
        #expect(settingsIDs.contains("quota-rings-show-numbers"))
        #expect(settingsIDs.contains("quota-rings-show-company"))
        #expect(settingsIDs.contains("quota-rings-reset"))
        #expect(settingsIDs.contains("quota-ring-usage-only-kimi"))
        #expect(settingsIDs.contains("quota-ring-quota-off-claude"))
        #expect(settingsIDs.contains("quota-ring-visible-claude"))
        #expect(settingsIDs.contains("quota-rings-footnote"))
    }

    @Test func ringVisibilityPersistenceWrites0600RejectsSymlinksAndReloads() throws {
        let (tempDir, defaults, suite) = try makeIsolatedEnvironment()
        defer {
            defaults.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: tempDir)
        }

        let ringURL = tempDir.appendingPathComponent("Liang", isDirectory: true)
            .appendingPathComponent("ring-visibility.json")
        let prefs = ShellPreferences(defaults: defaults)
        let config = QuotaRingPreferences(preferences: prefs, hiddenSourcesURL: nil, ringVisibilityURL: ringURL)

        #expect(config.isShown("channel:new-api"))
        #expect(config.isShown("claude"))

        #expect(config.setShown("channel:new-api", true))
        #expect(config.setShown("claude", false))
        #expect(config.setShown(QuotaRingPreferences.companyID, false))
        #expect(config.saveError == nil)

        // Verify 0600 regular file permissions via lstat.
        var info = Darwin.stat()
        #expect(lstat(ringURL.path, &info) == 0)
        #expect((mode_t(info.st_mode) & S_IFMT) == S_IFREG)
        #expect((mode_t(info.st_mode) & 0o777) == 0o600)

        // Verify Liang v0.9.0 JSON schema: {"shown": {...}, "version": 1}.
        let raw = try Data(contentsOf: ringURL)
        let obj = try #require(JSONSerialization.jsonObject(with: raw) as? [String: Any])
        #expect((obj["version"] as? Int) == 1)
        let shown = try #require(obj["shown"] as? [String: Any])
        #expect((shown["channel:new-api"] as? Bool) == true)
        #expect((shown["claude"] as? Bool) == false)
        #expect((shown["company"] as? Bool) == false)

        // Reloading into a fresh QuotaRingPreferences restores exact visibility.
        let reloaded = QuotaRingPreferences(preferences: ShellPreferences(defaults: defaults),
                                            hiddenSourcesURL: nil, ringVisibilityURL: ringURL)
        #expect(reloaded.isShown("channel:new-api"))
        #expect(!reloaded.isShown("claude"))
        #expect(!reloaded.isShown(QuotaRingPreferences.companyID))
        #expect(reloaded.isShown("codex"))

        // Symlink rejection: target file remains untouched and save fails cleanly.
        let victimURL = tempDir.appendingPathComponent("ring-victim.json")
        let sentinel = "RING-VICTIM-UNCHANGED\n"
        try Data(sentinel.utf8).write(to: victimURL)
        let symlinkURL = tempDir.appendingPathComponent("ring-visibility-link.json")
        try FileManager.default.createSymbolicLink(at: symlinkURL, withDestinationURL: victimURL)

        let symConfig = QuotaRingPreferences(preferences: ShellPreferences(defaults: defaults),
                                             hiddenSourcesURL: nil, ringVisibilityURL: symlinkURL)
        #expect(!symConfig.setShown("channel:new-api", false))
        #expect(symConfig.saveError != nil)
        #expect(symConfig.isShown("channel:new-api"))
        #expect(try String(contentsOf: victimURL, encoding: .utf8) == sentinel)
    }

    @Test func independentChannelRingRendersMapsJWIPCLogoAndClosesWhenHidden() throws {
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let (tempDir, defaults, suite) = try makeIsolatedEnvironment()
        defer {
            defaults.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: tempDir)
        }

        let ringURL = tempDir.appendingPathComponent("ring-visibility.json")
        let prefs = ShellPreferences(defaults: defaults)
        let ringConfig = QuotaRingPreferences(preferences: prefs, hiddenSourcesURL: nil, ringVisibilityURL: ringURL)
        #expect(ringConfig.setShown("channel:new-api", true))

        let jwipcReading = ChannelReading(
            id: "new-api",
            name: "JWIPC",
            type: "new-api",
            status: .ok,
            enabled: true,
            quotaEnabled: true,
            usageEnabled: false,
            tiers: [ChannelTier(label: "员工周限额", left: 86, amount: "剩余 ¥430 / ¥500", deadline: "重置 2026-12-28 00:00")],
            stale: false,
            binds: ["opencode-go", "kimi"],
            hasSnapshot: true
        )
        let customReading = ChannelReading(
            id: "team-proxy",
            name: "团队代理",
            type: "custom",
            status: .ok,
            enabled: true,
            quotaEnabled: true,
            tiers: [ChannelTier(label: "周限额", left: 55)],
            stale: false,
            hasSnapshot: true
        )
        let model = StubRailChannelModel(floatingChannels: [jwipcReading, customReading])
        let ringState = ShellRingState(numbers: false)
        let ringActions = ShellRingActions(state: ringState, preferences: prefs) {}

        // Logo mapping & size checks.
        #expect(RailRings.logoID(for: "channel:new-api") == "jwipc")
        #expect(RailRings.logoID(for: jwipcReading) == "jwipc")
        #expect(abs(RailRings.logoSize(for: "channel:new-api") - Metrics.ring * 0.36) < 0.001)
        #expect(RailRings.logoID(for: customReading) == "team-proxy")

        // Selection & tooltip for JWIPC channel ring.
        let selection = model.shellRingSelection("channel:new-api")
        #expect(selection.left == 86)
        #expect(selection.available)
        #expect(!selection.stale)
        #expect(RailRings.channelTooltip(jwipcReading).contains("JWIPC"))
        #expect(RailRings.channelTooltip(jwipcReading).contains("86%"))

        // Visible ring list includes channel:new-api and opens/closes cleanly when hidden.
        #expect(RailRings.visibleRingIDs(model: model, ringConfig: ringConfig).contains("channel:new-api"))
        ringState.open = "channel:new-api"
        let railHost = NSHostingView(rootView: RailRings(model: model, state: ringState,
                                                         actions: ringActions, ringConfig: ringConfig)
            .frame(width: Metrics.rail, height: 420))
        railHost.frame = NSRect(x: 0, y: 0, width: Metrics.rail, height: 420)
        railHost.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        railHost.layoutSubtreeIfNeeded()
        #expect(Self.axIdentifiers(in: railHost).contains("ring-channel:new-api"))
        #expect(ringState.open == "channel:new-api")

        // Hiding channel:new-api removes it from visible rings and closes the open card immediately.
        #expect(ringConfig.setShown("channel:new-api", false))
        #expect(!RailRings.visibleRingIDs(model: model, ringConfig: ringConfig).contains("channel:new-api"))
        railHost.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        railHost.layoutSubtreeIfNeeded()
        #expect(ringState.open == nil)
        #expect(!Self.axIdentifiers(in: railHost).contains("ring-channel:new-api"))
    }

    @Test func localConfigChannelEditBindingAndSaveRoundTripsInTempDir() throws {
        let (tempDir, defaults, suite) = try makeIsolatedEnvironment()
        defer {
            defaults.removePersistentDomain(forName: suite)
            try? FileManager.default.removeItem(at: tempDir)
        }

        let configURL = tempDir.appendingPathComponent("local-config.json")
        let initial = LocalConfig(
            enabled: true,
            rings: [LocalConfig.Ring(id: "opencode-go", channels: ["new-api"])],
            channels: [
                LocalConfig.Channel(
                    id: "new-api",
                    name: "JWIPC",
                    type: "new-api",
                    endpoint: "https://api.example.invalid",
                    keychainAccount: "jwipc-subscription",
                    enabled: true,
                    usageEnabled: false,
                    quotaEnabled: true
                ),
            ]
        )
        try initial.save(to: configURL)

        let loaded = LocalConfig.load(from: configURL)
        let settings = SettingsState(
            config: loaded,
            selection: .channel("new-api"),
            keychainOptions: ["jwipc-subscription"],
            saveURL: configURL,
            persistChanges: true
        )

        var savedSnapshot: LocalConfig?
        settings.onSaved = { savedSnapshot = $0 }

        // Toggle binding to include kimi and disable channel, then save.
        settings.toggleDraftBind("kimi")
        settings.updateDraft {
            $0.name = "JWIPC 研发网关"
            $0.enabled = false
            $0.usageEnabled = true
        }
        #expect(settings.saveDraft())
        #expect(settings.draftError == nil)
        #expect(savedSnapshot != nil)

        // Reload from disk and verify exact round-trip consistency.
        let reloaded = LocalConfig.load(from: configURL)
        #expect(reloaded.enabled)
        let channel = try #require(reloaded.channel("new-api"))
        #expect(channel.name == "JWIPC 研发网关")
        #expect(!channel.enabled)
        #expect(channel.usageEnabled)
        #expect(reloaded.ring("opencode-go")?.channels.contains("new-api") == true)
        #expect(reloaded.ring("kimi")?.channels.contains("new-api") == true)

        // Verify QuotaRingSettingsView renders both subtabs cleanly with channelSettings.
        let prefs = ShellPreferences(defaults: defaults)
        let ringConfig = QuotaRingPreferences(preferences: prefs, hiddenSourcesURL: nil,
                                              ringVisibilityURL: tempDir.appendingPathComponent("ring-visibility.json"),
                                              localConfigURL: configURL)
        let ringsTabHost = NSHostingView(rootView: QuotaRingSettingsView(
            preferences: prefs,
            ringConfig: ringConfig,
            channelSettings: settings,
            initialSubtab: .rings
        ).padding(Space.l).frame(width: 469, height: 520))
        ringsTabHost.frame = NSRect(x: 0, y: 0, width: 469, height: 520)
        ringsTabHost.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        ringsTabHost.layoutSubtreeIfNeeded()
        let ringIDs = Self.axIdentifiers(in: ringsTabHost)
        #expect(ringIDs.contains("quota-settings-subtabs"))
        #expect(ringIDs.contains("quota-ring-visible-channel:new-api"))

        let channelsTabHost = NSHostingView(rootView: QuotaRingSettingsView(
            preferences: prefs,
            ringConfig: ringConfig,
            channelSettings: settings,
            initialSubtab: .channels
        ).padding(Space.l).frame(width: 469, height: 520))
        channelsTabHost.frame = NSRect(x: 0, y: 0, width: 469, height: 520)
        channelsTabHost.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        channelsTabHost.layoutSubtreeIfNeeded()
        let channelIDs = Self.axIdentifiers(in: channelsTabHost)
        #expect(channelIDs.contains("quota-channel-add"))
        #expect(channelIDs.contains("quota-channel-item-new-api"))
        #expect(channelIDs.contains("quota-channel-save"))
    }

    private static func axIdentifiers(in root: Any) -> Set<String> {
        var result: Set<String> = []
        func walk(_ element: Any, _ depth: Int) {
            guard depth < 60 else { return }
            let obj = element as AnyObject
            if let id = obj.accessibilityIdentifier?(), !id.isEmpty {
                result.insert(id)
            }
            for child in (obj.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
        }
        walk(root, 0)
        return result
    }
}

@MainActor
private final class StubRailChannelModel: ShellChannelDataSource {
    var rows: [QuotaRow]
    var shownPersonal: [QuotaRow]
    var floatingChannels: [ChannelReading]
    var localConfig: LocalConfig = .builtIn
    var showsCompany: Bool { false }
    var companyRows: [QuotaRow] { [] }
    var companyTightest: UsageQuota? { nil }
    var lastRefresh: Date? { nil }
    var isRefreshing: Bool { false }
    var wantsYear: Bool { false }

    init(floatingChannels: [ChannelReading]) {
        let claude = QuotaRow(id: "claude")
        let codex = QuotaRow(id: "codex")
        self.rows = [claude, codex]
        self.shownPersonal = [claude, codex]
        self.floatingChannels = floatingChannels
    }

    func makeChannelSettingsState(saveURL: URL?) -> SettingsState {
        SettingsState(config: localConfig, saveURL: saveURL, persistChanges: saveURL != nil)
    }

    func applyConfig(_ updated: LocalConfig) {
        localConfig = updated
    }

    func refresh() async {}
    func showYear() async {}
}
