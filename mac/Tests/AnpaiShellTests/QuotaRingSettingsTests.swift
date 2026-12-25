import AppKit
import Darwin
import Foundation
import LiangCore
import LiangUI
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
