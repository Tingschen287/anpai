import DataSources
import Foundation
import LiangCore
import LiangSupport
import LiangUI
import Observation
import Providers
import Quotas
import Testing
@testable import Anpai
@testable import AnpaiShell

/// Synthetic file sources exercise the public LiangCore model and the actual
/// shell adapter. All external connections are stubs; all files are temporary.
@MainActor
struct QuotaSnapshotTests {
    @Test func shellSnapshotsStaySeparateFromLiangSnapshots() async throws {
        let fixture = try OfflineScene()
        defer { fixture.cleanup() }
        fixture.account.set("fixture-account-a")
        let shellURL = LiveQuotaModel.snapshotURL(in: fixture.home)
        let liangURL = fixture.home.appendingPathComponent(".liang/quota-snapshots.json")
        #expect(shellURL == fixture.home.appendingPathComponent("Library/Application Support/Anpai/quota-snapshots.json"))
        #expect(shellURL != liangURL)

        try FileManager.default.createDirectory(at: liangURL.deletingLastPathComponent(), withIntermediateDirectories: true)
        let liangSentinel = Data("liang-fixture-unchanged".utf8)
        try liangSentinel.write(to: liangURL)
        let shell = LiveQuotaModel(core: fixture.makeModel(snapshotURL: shellURL))
        await shell.refresh()
        #expect(shell.rows.first?.snapshot?.quotas.first?.percentRemaining == 40)
        #expect(FileManager.default.fileExists(atPath: shellURL.path))
        #expect(try Data(contentsOf: liangURL) == liangSentinel)
        let restarted = LiveQuotaModel(core: fixture.makeModel(snapshotURL: shellURL))
        #expect(restarted.rows.first?.snapshot?.quotas.first?.percentRemaining == 40)
        #expect(restarted.rows.first?.staleness?.reason == .restored)
        #expect(fixture.connections.allCalls == 0)
    }

    @Test(.timeLimit(.minutes(5))) func startRefreshesRepeatedlyWithoutAddingLoops() async throws {
        let fixture = try OfflineScene()
        defer { fixture.cleanup() }
        let calls = StubCalls()
        let gate = RefreshGate()
        var launches = 0
        let shell = LiveQuotaModel(core: fixture.makeCountingModel(calls: calls),
                                   refreshInterval: .milliseconds(500), pause: { try await gate.hold($0) },
                                   launch: { operation in launches += 1; return Task { await operation() } })

        shell.start()
        // The first pass is over and the loop is inside its interval, which the test holds open.
        try await gate.waitForInterval()
        #expect(calls.allCalls == 1 && !shell.isRefreshing)
        #expect(await gate.intervals == [.milliseconds(500)])

        // Observe loop scheduling synchronously, before any extra task could run.
        shell.start()
        shell.start()
        #expect(launches == 1)
        #expect(await gate.intervals.count == 1)
        #expect(calls.allCalls == 1 && !shell.isRefreshing)

        await gate.advance(by: .milliseconds(499))
        #expect(await gate.pending == 1)
        #expect(calls.allCalls == 1)
        await gate.advance(by: .milliseconds(1))
        try await gate.waitForInterval(after: 1)
        #expect(calls.allCalls == 2 && !shell.isRefreshing)
        shell.start()
        #expect(launches == 1)
        await gate.advance(by: .milliseconds(499))
        #expect(await gate.pending == 1)
        #expect(await gate.intervals.count == 2)
        #expect(calls.allCalls == 2 && !shell.isRefreshing)
    }

    @Test func switchingAccountIsIsolatedInRunningAndRestartedModels() async throws {
        let fixture = try OfflineScene()
        defer { fixture.cleanup() }
        fixture.account.set("fixture-account-a")
        let core = fixture.makeModel()
        let shell = LiveQuotaModel(core: core)
        let changed = Flag()
        withObservationTracking { _ = shell.rows } onChange: { changed.set() }
        await shell.refresh()
        let original = try #require(shell.rows.first?.snapshot)
        #expect(original.quotas.first?.percentRemaining == 40)
        #expect(changed.value)
        #expect(shell.rows.first?.snapshot?.quotas == core.rows.first?.snapshot?.quotas)

        let coldA = LiveQuotaModel(core: fixture.makeModel())
        #expect(coldA.rows.first?.snapshot?.quotas == original.quotas)
        #expect(coldA.rows.first?.staleness?.reason == .restored)

        fixture.account.set("fixture-account-b")
        try fixture.breakQuotaFile()
        await shell.refresh()
        #expect(shell.rows.first?.snapshot == nil)
        #expect(shell.rows.first?.staleness == nil)
        let coldB = LiveQuotaModel(core: fixture.makeModel())
        #expect(coldB.rows.first?.snapshot == nil)
        await coldB.refresh()
        #expect(coldB.rows.first?.snapshot == nil)

        fixture.account.set("fixture-account-a")
        await shell.refresh()
        #expect(shell.rows.first?.snapshot?.quotas == original.quotas)
        #expect(shell.rows.first?.staleness != nil)
        #expect(fixture.connections.allCalls == 0)
    }

    @Test func deletingCredentialIsolatesCacheButPreservesLocalHistory() async throws {
        let fixture = try OfflineScene()
        defer { fixture.cleanup() }
        fixture.account.set("fixture-account-a")
        let shell = LiveQuotaModel(core: fixture.makeModel())
        await shell.refresh()
        #expect(shell.rows.first?.snapshot != nil)
        let saved = try Data(contentsOf: fixture.snapshotURL)

        fixture.account.set(nil)
        await shell.refresh()
        #expect(shell.rows.first?.snapshot == nil)
        #expect(shell.rows.first?.staleness == nil)
        #expect(shell.rows.first?.today == 1540)
        #expect(shell.rows.first?.available == true)
        #expect(try Data(contentsOf: fixture.snapshotURL) == saved)
        let cold = LiveQuotaModel(core: fixture.makeModel())
        #expect(cold.rows.first?.snapshot == nil)
        await cold.refresh()
        #expect(cold.rows.first?.snapshot == nil)
        #expect(cold.rows.first?.today == 1540)
        #expect(fixture.connections.allCalls == 0)
    }

    @Test func cardAndBoardReadNonzeroHistoryThroughSharedModel() async throws {
        let fixture = try OfflineScene()
        defer { fixture.cleanup() }
        fixture.account.set("fixture-account-a")
        let core = fixture.makeModel()
        let shell = LiveQuotaModel(core: core)
        await shell.refresh()
        let card = try #require(shell.rows.first)
        #expect(card.today == 1540)
        #expect(card.days.contains { $0.inputTokens == 1200 && $0.outputTokens == 340 })
        #expect(card.hours.reduce(0) { $0 + $1.total } == 1540)
        #expect(card.year.isEmpty)
        await shell.showYear()
        #expect(shell.wantsYear && core.wantsYear)
        #expect(shell.rows.first?.year.contains { $0.inputTokens == 1200 && $0.outputTokens == 340 } == true)
        #expect(shell.rows.first?.year == core.rows.first?.year)
        #expect(fixture.connections.allCalls == 0)
    }

    @Test func missingSourcesShowUnknown() {
        let core = QuotaModel(providers: [:], sourceIDs: QuotaModel.lineup,
                              snapshots: LastSuccessfulSnapshots(url: nil))
        let shell = LiveQuotaModel(core: core)
        #expect(shell.shownPersonal.allSatisfy { !$0.available && $0.snapshot == nil })
        #expect(shell.companyRows.allSatisfy { !$0.available })
        #expect(shell.plan(for: "opencode-go")?.quota == nil)
    }

    @Test func offlineFixtureExposesSharedJWIPCPlanAndKeepsKnownRings() async throws {
        let home = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-jwipc-fixture-\(UUID().uuidString)", isDirectory: true)
        defer { try? FileManager.default.removeItem(at: home) }
        let core = OfflineQuotaFixture.makeModel(home: home, samples: OfflineQuotaFixture.screenshotSamples())
        let shell = LiveQuotaModel(core: core)
        await shell.refresh()

        for id in ["opencode-go", "kimi"] {
            let plan = try #require(shell.plan(for: id))
            #expect(plan.quotas.count == 1)
            #expect(abs((plan.quota?.percentRemaining ?? 0) - 86) < 0.001)
            #expect(plan.quota?.currency == "CNY")
            #expect(!plan.isStale)
        }
        #expect(shell.plan(for: "claude") == nil)
        #expect(shell.plan(for: QuotaModel.minimaxId) != nil)
        #expect(shell.shownPersonal.contains { $0.id == QuotaModel.minimaxId && $0.isModelFamily })
        for id in ["claude", "codex", "grok", "kimi", "opencode-go"] {
            #expect(shell.shownPersonal.contains { $0.id == id })
        }
        #expect(shell.showsCompany && !shell.companyRows.isEmpty)
        #expect(shell.channelReadings(for: "opencode-go").isEmpty)
        #expect(shell.channelPrimary(for: "opencode-go") == "auto")
        #expect(!shell.usesChannelLayout(for: "opencode-go"))
    }

    @Test func legacyJWIPCSnapshotBackupKeepsBytesPermissionsAndOriginal() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-legacy-snap-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let snapshotURL = dir.appendingPathComponent("quota-snapshots.json")
        let backupURL = LiveQuotaModel.legacySnapshotBackupURL(for: snapshotURL)
        #expect(backupURL.lastPathComponent == "quota-snapshots.v070.backup.json")
        #expect(backupURL.deletingLastPathComponent() == snapshotURL.deletingLastPathComponent())

        let legacy = try JSONSerialization.data(withJSONObject: [
            "jwipc": ["providerId": "jwipc", "capturedAt": Date().timeIntervalSinceReferenceDate,
                      "quotas": [["percentRemaining": 72.0, "quotaKey": "weekly", "providerId": "jwipc"]]],
            "grok": ["providerId": "grok", "capturedAt": Date().timeIntervalSinceReferenceDate,
                     "quotas": [["percentRemaining": 40.0, "quotaKey": "weekly", "providerId": "grok"]]],
        ], options: [.sortedKeys])
        try legacy.write(to: snapshotURL)

        LiveQuotaModel.preserveLegacySnapshotIfNeeded(at: snapshotURL)
        #expect(try Data(contentsOf: snapshotURL) == legacy)
        #expect(try Data(contentsOf: backupURL) == legacy)
        let attrs = try FileManager.default.attributesOfItem(atPath: backupURL.path)
        #expect((attrs[.posixPermissions] as? Int) == 0o600)

        let updated = Data(#"{"grok":{"providerId":"grok"}}"#.utf8)
        try updated.write(to: snapshotURL)
        LiveQuotaModel.preserveLegacySnapshotIfNeeded(at: snapshotURL)
        #expect(try Data(contentsOf: backupURL) == legacy)
        #expect(try Data(contentsOf: snapshotURL) == updated)
    }

    @Test func legacySnapshotBackupNeverFollowsSymlinkOrOverwritesExisting() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-sym-snap-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let snapshotURL = dir.appendingPathComponent("quota-snapshots.json")
        let backupURL = LiveQuotaModel.legacySnapshotBackupURL(for: snapshotURL)
        let legacy = Data(#"{"jwipc":{"providerId":"jwipc","quotas":[]}}"#.utf8)
        try legacy.write(to: snapshotURL)

        let sentinel = dir.appendingPathComponent("sentinel.json")
        try Data("sentinel-unchanged".utf8).write(to: sentinel)
        try FileManager.default.createSymbolicLink(at: backupURL, withDestinationURL: sentinel)
        LiveQuotaModel.preserveLegacySnapshotIfNeeded(at: snapshotURL)
        #expect(try Data(contentsOf: sentinel) == Data("sentinel-unchanged".utf8))
        #expect(try FileManager.default.destinationOfSymbolicLink(atPath: backupURL.path) == sentinel.path)

        try FileManager.default.removeItem(at: backupURL)
        let dangling = dir.appendingPathComponent("must-not-exist.json")
        try FileManager.default.createSymbolicLink(at: backupURL, withDestinationURL: dangling)
        LiveQuotaModel.preserveLegacySnapshotIfNeeded(at: snapshotURL)
        #expect(!FileManager.default.fileExists(atPath: dangling.path))
        #expect(try FileManager.default.destinationOfSymbolicLink(atPath: backupURL.path) == dangling.path)
        #expect(try Data(contentsOf: snapshotURL) == legacy)
    }

    @Test func backupFailureReturnsNilAndLeavesOriginalBytes() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-fail-snap-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer {
            try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: dir.path)
            try? FileManager.default.removeItem(at: dir)
        }
        let snapshotURL = dir.appendingPathComponent("quota-snapshots.json")
        let backupURL = LiveQuotaModel.legacySnapshotBackupURL(for: snapshotURL)
        let legacy = Data(#"{"jwipc":{"providerId":"jwipc","quotas":[]}}"#.utf8)
        try legacy.write(to: snapshotURL)

        let dangling = dir.appendingPathComponent("must-not-exist.json")
        try FileManager.default.createSymbolicLink(at: backupURL, withDestinationURL: dangling)
        #expect(LiveQuotaModel.resolvedSnapshotURL(for: snapshotURL) == nil)
        _ = LastSuccessfulSnapshots(url: nil)
        #expect(try Data(contentsOf: snapshotURL) == legacy)

        try FileManager.default.removeItem(at: backupURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o500], ofItemAtPath: dir.path)
        #expect(LiveQuotaModel.resolvedSnapshotURL(for: snapshotURL) == nil)
        _ = LastSuccessfulSnapshots(url: nil)
        #expect(try Data(contentsOf: snapshotURL) == legacy)
    }

    @Test func unreadableLegacySnapshotReturnsNilWithoutBackupOrOverwrite() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-unreadable-snap-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let snapshotURL = dir.appendingPathComponent("quota-snapshots.json")
        defer {
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: snapshotURL.path)
            try? FileManager.default.removeItem(at: dir)
        }
        let backupURL = LiveQuotaModel.legacySnapshotBackupURL(for: snapshotURL)
        let legacy = Data(#"{"jwipc":{"providerId":"jwipc","quotas":[]}}"#.utf8)
        try legacy.write(to: snapshotURL)
        try FileManager.default.setAttributes([.posixPermissions: 0o200], ofItemAtPath: snapshotURL.path)

        #expect(LiveQuotaModel.resolvedSnapshotURL(for: snapshotURL) == nil)
        #expect(!FileManager.default.fileExists(atPath: backupURL.path))
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: snapshotURL.path)
        #expect(try Data(contentsOf: snapshotURL) == legacy)
    }

    @Test func numericAPIMarkerTriggersLegacyBackup() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-num-snap-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let snapshotURL = dir.appendingPathComponent("quota-snapshots.json")
        let backupURL = LiveQuotaModel.legacySnapshotBackupURL(for: snapshotURL)
        let legacy = Data(#"{"jwipc":{"providerId":"jwipc","jwipcSubscriptionAPI":1,"quotas":[]}}"#.utf8)
        try legacy.write(to: snapshotURL)

        #expect(LiveQuotaModel.resolvedSnapshotURL(for: snapshotURL) == snapshotURL)
        #expect(try Data(contentsOf: backupURL) == legacy)
        #expect(try Data(contentsOf: snapshotURL) == legacy)
    }

    @Test func incompatibleTopLevelStructureTriggersLegacyBackup() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-bad-snap-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let cases: [(String, Data)] = [
            ("array", Data(#"[{"providerId":"jwipc"}]"#.utf8)),
            ("entry", Data(#"{"jwipc":"not-an-object"}"#.utf8)),
        ]
        for (name, data) in cases {
            let sub = dir.appendingPathComponent(name, isDirectory: true)
            try FileManager.default.createDirectory(at: sub, withIntermediateDirectories: true)
            let snapshotURL = sub.appendingPathComponent("quota-snapshots.json")
            try data.write(to: snapshotURL)

            #expect(LiveQuotaModel.resolvedSnapshotURL(for: snapshotURL) == snapshotURL)
            let backupURL = LiveQuotaModel.legacySnapshotBackupURL(for: snapshotURL)
            #expect(try Data(contentsOf: backupURL) == data)
        }
    }

    @Test func upgradedOrNonJWIPCSnapshotSkipsLegacyBackup() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-new-snap-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }
        let snapshotURL = dir.appendingPathComponent("quota-snapshots.json")
        let backupURL = LiveQuotaModel.legacySnapshotBackupURL(for: snapshotURL)

        let upgraded = try JSONSerialization.data(withJSONObject: [
            "jwipc@abc": ["providerId": "jwipc", "jwipcSubscriptionAPI": true,
                          "capturedAt": Date().timeIntervalSinceReferenceDate, "quotas": []],
        ], options: [.sortedKeys])
        try upgraded.write(to: snapshotURL)
        LiveQuotaModel.preserveLegacySnapshotIfNeeded(at: snapshotURL)
        #expect(!FileManager.default.fileExists(atPath: backupURL.path))

        let grokOnly = Data(#"{"grok":{"providerId":"grok","quotas":[]}}"#.utf8)
        try grokOnly.write(to: snapshotURL)
        LiveQuotaModel.preserveLegacySnapshotIfNeeded(at: snapshotURL)
        #expect(!FileManager.default.fileExists(atPath: backupURL.path))

        try FileManager.default.removeItem(at: snapshotURL)
        LiveQuotaModel.preserveLegacySnapshotIfNeeded(at: snapshotURL)
        #expect(!FileManager.default.fileExists(atPath: backupURL.path))
    }

    @Test func multiChannelRingAndCardShareSelectedSourceStaleness() {
        let now = Date()
        let freshChannel = ChannelReading(id: "ch-a", name: "渠道A", status: .ok,
                                          tiers: [ChannelTier(label: "档", left: 25)], stale: false)
        let staleChannel = ChannelReading(id: "ch-a", name: "渠道A", status: .failed,
                                          tiers: [ChannelTier(label: "档", left: 25)], stale: true)
        let otherChannel = ChannelReading(id: "ch-b", name: "渠道B", status: .ok,
                                          tiers: [ChannelTier(label: "档", left: 60)], stale: false)

        func model(channels: [ChannelReading], primary: String, officialStale: Bool,
                   officialLeft: Double = 50, plan: QuotaPlan? = nil) -> StubChannelQuotaModel {
            var row = QuotaRow(id: "opencode-go")
            row.available = true
            row.snapshot = UsageSnapshot(providerId: "opencode-go",
                                         quotas: [UsageQuota(percentRemaining: officialLeft, quotaType: .session, providerId: "opencode-go")],
                                         capturedAt: now)
            if officialStale {
                row.staleness = QuotaStaleness(reason: .network, lastSuccessAt: now.addingTimeInterval(-120))
            }
            return StubChannelQuotaModel(row: row, channels: channels, primary: primary, plan: plan)
        }

        @MainActor func assertSelection(_ m: StubChannelQuotaModel, left: Double?, stale: Bool,
                             value: String, currentLeft: Double?) {
            let selection = m.shellRingSelection("opencode-go")
            #expect(selection.left == left)
            #expect(selection.stale == stale)
            #expect(m.shellRingIsStale("opencode-go") == stale)
            let rail = RailQuota(id: "opencode-go", number: 1, left: selection.left,
                                 available: selection.available, stale: selection.stale)
            #expect(rail.value == value)
            #expect(rail.currentLeft == currentLeft)
        }

        // 固定已过期渠道：侧栏圆环与卡片提示同时过期。
        assertSelection(model(channels: [staleChannel, otherChannel], primary: "ch-a:0", officialStale: false),
                        left: 25, stale: true, value: "已过期", currentLeft: nil)
        // 固定新鲜渠道：官方行过期不串到选中的渠道上。
        assertSelection(model(channels: [freshChannel, otherChannel], primary: "ch-a:0", officialStale: true),
                        left: 25, stale: false, value: "25%", currentLeft: 25)
        // 固定已过期官方额度：上游 ChannelRingPick 给官方返回 stale:false，这里按官方行修正，侧栏不再显示旧百分比。
        assertSelection(model(channels: [freshChannel, otherChannel], primary: "official:0", officialStale: true, officialLeft: 50),
                        left: 50, stale: true, value: "已过期", currentLeft: nil)
        // 自动模式选中更紧的过期渠道。
        let tightStale = ChannelReading(id: "ch-a", name: "渠道A", status: .failed,
                                        tiers: [ChannelTier(label: "档", left: 20)], stale: true)
        assertSelection(model(channels: [tightStale, otherChannel], primary: "auto", officialStale: false, officialLeft: 50),
                        left: 20, stale: true, value: "已过期", currentLeft: nil)
        // 自动模式选中已过期官方行：官方更紧时侧栏圆环与卡片提示一起报过期。
        let looseB = ChannelReading(id: "ch-b", name: "渠道B", status: .ok,
                                    tiers: [ChannelTier(label: "档", left: 60)], stale: false)
        let looseC = ChannelReading(id: "ch-c", name: "渠道C", status: .ok,
                                    tiers: [ChannelTier(label: "档", left: 70)], stale: false)
        assertSelection(model(channels: [looseB, looseC], primary: "auto", officialStale: true, officialLeft: 50),
                        left: 50, stale: true, value: "已过期", currentLeft: nil)
        // 非多渠道：套餐被选中时按套餐新鲜度，官方窗口被选中时按行新鲜度。
        let freshPlan = QuotaPlan(title: "员工订阅", quota: UsageQuota(percentRemaining: 30, quotaType: .weekly, providerId: "jwipc"),
                                  unknown: "套餐未知", hover: "", isStale: false)
        assertSelection(model(channels: [], primary: "auto", officialStale: true, officialLeft: 80, plan: freshPlan),
                        left: 30, stale: false, value: "30%", currentLeft: 30)
        let stalePlan = QuotaPlan(title: "员工订阅", quota: UsageQuota(percentRemaining: 70, quotaType: .weekly, providerId: "jwipc"),
                                  unknown: "套餐未知", hover: "", isStale: true)
        assertSelection(model(channels: [], primary: "auto", officialStale: false, officialLeft: 10, plan: stalePlan),
                        left: 10, stale: false, value: "10%", currentLeft: 10)
    }

    @Test func liveQuotaModelExposesEnabledJWIPCChannelAndAppliesUpdatedLocalConfig() async throws {
        let dir = FileManager.default.temporaryDirectory
            .appendingPathComponent("anpai-live-channels-\(UUID().uuidString)", isDirectory: true)
        try FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: dir) }

        let home = dir.appendingPathComponent("home", isDirectory: true)
        let core = OfflineQuotaFixture.makeModel(home: home, samples: OfflineQuotaFixture.screenshotSamples())
        let shell = LiveQuotaModel(core: core)
        await shell.refresh()

        // Without local-config overlay enabled, legacy configured JWIPC surfaces as channel:new-api.
        let legacyChannels = shell.floatingChannels
        #expect(legacyChannels.count == 1)
        #expect(legacyChannels[0].id == "new-api")
        #expect(legacyChannels[0].name == "JWIPC")
        #expect(abs((shell.shellRingSelection("channel:new-api").left ?? 0) - 86) < 0.001)

        // Applying an enabled LocalConfig via SettingsState persists to temp dir and updates floatingChannels.
        let configURL = dir.appendingPathComponent("local-config.json")
        let overlay = LocalConfig(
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
                    quotaEnabled: true
                ),
                LocalConfig.Channel(
                    id: "disabled-ch",
                    name: "停用渠道",
                    type: "new-api",
                    endpoint: "https://disabled.example.invalid",
                    keychainAccount: "disabled-item",
                    enabled: false,
                    quotaEnabled: true
                ),
            ]
        )
        shell.applyConfig(overlay)
        #expect(shell.floatingChannels.map(\.id) == ["new-api"])

        let state = shell.makeChannelSettingsState(saveURL: configURL, translated: LocalConfig.builtIn)
        state.select(.channel("new-api"))
        state.updateDraft { $0.enabled = false }
        #expect(state.saveDraft())
        #expect(shell.floatingChannels.isEmpty)
        let reloaded = LocalConfig.load(from: configURL)
        #expect(reloaded.channel("new-api")?.enabled == false)
    }

}

@MainActor
private final class StubChannelQuotaModel: QuotaDataSource {
    let row: QuotaRow
    let channels: [ChannelReading]
    let primary: String
    let planValue: QuotaPlan?

    init(row: QuotaRow, channels: [ChannelReading], primary: String, plan: QuotaPlan?) {
        self.row = row
        self.channels = channels
        self.primary = primary
        self.planValue = plan
    }

    var rows: [QuotaRow] { [row] }
    var shownPersonal: [QuotaRow] { [row] }
    var showsCompany: Bool { false }
    var companyRows: [QuotaRow] { [] }
    var companyTightest: UsageQuota? { nil }
    var lastRefresh: Date? { nil }
    var isRefreshing: Bool { false }
    var wantsYear: Bool { false }

    func plan(for id: String) -> QuotaPlan? { id == row.id ? planValue : nil }
    func channelReadings(for id: String) -> [ChannelReading] { id == row.id ? channels : [] }
    func channelPrimary(for id: String) -> String { id == row.id ? primary : "auto" }
    func refresh() async {}
    func showYear() async {}
}

/// Virtual time controls refresh intervals without depending on the machine's scheduling speed.
private actor RefreshGate {
    private(set) var intervals: [Duration] = []
    private var time: Duration = .zero
    private var held: [UUID: (deadline: Duration, continuation: CheckedContinuation<Void, Error>)] = [:]
    private struct IntervalWaiter { let id: UUID; let continuation: CheckedContinuation<Void, Never> }
    private var waiters: [IntervalWaiter] = []
    var pending: Int { held.count }

    func hold(_ interval: Duration) async throws {
        let id = UUID()
        try await withTaskCancellationHandler {
            try await withCheckedThrowingContinuation { (continuation: CheckedContinuation<Void, Error>) in
                guard !Task.isCancelled else { continuation.resume(throwing: CancellationError()); return }
                held[id] = (time + interval, continuation)
                intervals.append(interval)
                let waiters = self.waiters; self.waiters = []
                waiters.forEach { $0.continuation.resume() }
            }
        } onCancel: {
            Task { await self.cancelHold(id) }
        }
    }

    /// Resumes once more than `before` intervals have opened. Bounded: an interval that never opens is
    /// reported after a minute instead of holding the run.
    func waitForInterval(after before: Int = 0) async throws {
        try await BoundedWait.until("refresh interval \(before + 1) to open") { await self.parkUntilInterval(after: before) }
    }
    private func parkUntilInterval(after before: Int) async {
        let id = UUID()
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                guard !Task.isCancelled else { continuation.resume(); return }
                if intervals.count > before { continuation.resume() }
                else { waiters.append(IntervalWaiter(id: id, continuation: continuation)) }
            }
        } onCancel: {
            Task { await self.cancelWait(id: id) }
        }
    }

    func advance(by duration: Duration) {
        precondition(duration >= .zero)
        time += duration
        let due = held.filter { $0.value.deadline <= time }.map(\.key)
        for id in due { held.removeValue(forKey: id)?.continuation.resume() }
    }

    /// Ends only the cancelled wait; the other waits stay registered.
    private func cancelWait(id: UUID) {
        guard let index = waiters.firstIndex(where: { $0.id == id }) else { return }
        waiters.remove(at: index).continuation.resume()
    }
    private func cancelHold(_ id: UUID) {
        held.removeValue(forKey: id)?.continuation.resume(throwing: CancellationError())
    }
}

private final class ValueBox: @unchecked Sendable {
    private let lock = NSLock()
    private var stored: String?
    func set(_ value: String?) { lock.withLock { stored = value } }
    func get() -> String? { lock.withLock { stored } }
}

private final class Flag: @unchecked Sendable {
    private let lock = NSLock()
    private var stored = false
    func set() { lock.withLock { stored = true } }
    var value: Bool { lock.withLock { stored } }
}

private final class StubCalls: @unchecked Sendable {
    private let lock = NSLock()
    private var calls = 0
    func record() { lock.withLock { calls += 1 } }
    var allCalls: Int { lock.withLock { calls } }
}

@MainActor
private final class OfflineScene {
    let home = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-test-\(UUID().uuidString)")
    let account = ValueBox()
    let connections = StubCalls()
    let now = Date(timeIntervalSince1970: 1_793_708_000)
    var quotaURL: URL { home.appendingPathComponent("usage.json") }
    var snapshotURL: URL { home.appendingPathComponent("state/snapshots.json") }
    var historyURL: URL { home.appendingPathComponent("history.jsonl") }

    init() throws {
        try FileManager.default.createDirectory(at: home, withIntermediateDirectories: true)
        try Data(#"{"quotas":[{"type":"weekly","percentRemaining":40}]}"#.utf8).write(to: quotaURL)
        let formatter = ISO8601DateFormatter()
        let lines = [0, 29, 300].map { day -> String in
            let timestamp = formatter.string(from: now.addingTimeInterval(TimeInterval(-day * 86400) - 600))
            return #"{"t":"\#(timestamp)","m":"fixture-model","i":1200,"o":340}"#
        }
        try Data(lines.joined(separator: "\n").utf8).write(to: historyURL)
    }

    func makeModel(snapshotURL: URL? = nil) -> QuotaModel {
        let source = DataSourceDefinition(kind: "fixture", label: "Fixture",
                                          credential: .environment("FIXTURE_ACCOUNT"),
                                          fetch: .file(FileCall(path: PathPattern(quotaURL.path))),
                                          mapping: .usage(UsageMapping()))
        let definition = ProviderDefinition(profile: ProviderProfile(id: "grok", name: "Grok"),
                                            dataSources: [source], defaultDataSource: "fixture")
        let logDefinition = UsageLog.Definition(
            records: .init(files: historyURL.path, at: "$.t", model: "$.m",
                           tokens: .init(input: "$.i", output: "$.o")), sessionGap: 1800)
        let home = home, now = now, account = account, calls = connections
        let log = DataSources.makeUsageLog(logDefinition, environment: { _ in nil }, homeDirectory: home,
                                           now: { now })
        let provider = Provider(definition: definition, settings: InMemoryProviderSettings(),
                                makeDataSource: { source, _ in
            DataSources.make(source, providerId: definition.id, cliExecutor: NoCLI(calls: calls),
                             network: NoNetwork(calls: calls),
                             makeTransport: { _, _, _, _ in NoTransport(calls: calls) },
                             security: { _ in calls.record(); return (1, "") },
                             environment: { $0 == "FIXTURE_ACCOUNT" ? account.get() : nil },
                             homeDirectory: home, now: { now })
        }, usageHistory: UsageHistory(log: log), isExecutable: { _ in false }, locate: { _ in nil })
        return QuotaModel(providers: ["grok": provider], sourceIDs: ["grok"],
                          snapshots: LastSuccessfulSnapshots(url: snapshotURL ?? self.snapshotURL), now: { now })
    }

    func makeCountingModel(calls: StubCalls) -> QuotaModel {
        let source = DataSourceDefinition(kind: "fixture", label: "Fixture",
                                          fetch: .http(HTTPRequest(url: "https://example.invalid/usage")),
                                          mapping: .usage(UsageMapping()))
        let definition = ProviderDefinition(profile: ProviderProfile(id: "grok", name: "Grok"),
                                            dataSources: [source], defaultDataSource: "fixture")
        let home = home, now = now
        let provider = Provider(definition: definition, settings: InMemoryProviderSettings(),
                                makeDataSource: { source, _ in
            DataSources.make(source, providerId: definition.id, cliExecutor: NoCLI(calls: calls),
                             network: CountingNetwork(calls: calls),
                             makeTransport: { _, _, _, _ in NoTransport(calls: calls) },
                             security: { _ in calls.record(); return (1, "") },
                             environment: { _ in nil }, homeDirectory: home, now: { now })
        }, isExecutable: { _ in false }, locate: { _ in nil })
        return QuotaModel(providers: ["grok": provider], sourceIDs: ["grok"],
                          snapshots: LastSuccessfulSnapshots(url: nil), now: { now })
    }

    func breakQuotaFile() throws { try Data("not-json".utf8).write(to: quotaURL) }
    func cleanup() { try? FileManager.default.removeItem(at: home) }
}

private struct CountingNetwork: NetworkClient {
    let calls: StubCalls
    func request(_ request: URLRequest) async throws -> (Data, URLResponse) {
        calls.record()
        let response = HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!
        return (Data(#"{"quotas":[{"type":"weekly","percentRemaining":40}]}"#.utf8), response)
    }
}

private struct NoNetwork: NetworkClient {
    let calls: StubCalls
    func request(_ request: URLRequest) async throws -> (Data, URLResponse) {
        calls.record()
        throw URLError(.notConnectedToInternet)
    }
}

private struct NoCLI: CLIExecutor {
    let calls: StubCalls
    func locate(_ binary: String) -> String? { calls.record(); return nil }
    func execute(binary: String, args: [String], input: String?, timeout: TimeInterval,
                 workingDirectory: URL?, autoResponses: [String: String]) async throws -> CLIResult {
        calls.record()
        throw UsageError.noData
    }
}

private struct NoTransport: RPCTransport {
    let calls: StubCalls
    func send(_ data: Data) throws { calls.record(); throw UsageError.noData }
    func receive() async throws -> Data { calls.record(); throw UsageError.noData }
    func close() {}
}
