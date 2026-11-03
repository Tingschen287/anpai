import Foundation
import Providers
import Testing
@testable import AnpaiShell

@MainActor
struct QuotaSnapshotTests {
    @Test func newestKeepWinsAndMissingSourcesStayUnknown() throws {
        let now = Date().timeIntervalSinceReferenceDate
        let older = now - 3600
        let json = """
        {"grok@older":{"providerId":"grok","capturedAt":\(older),"quotas":[{"percentRemaining":11,"quotaKey":"session","providerId":"grok"}]},
         "grok@newer":{"providerId":"grok","capturedAt":\(now),"accountTier":"custom:SuperGrok","quotas":[{"percentRemaining":40,"quotaKey":"weekly","providerId":"grok"}],"staleness":{"reason":"timeout","lastSuccessAt":\(now)}},
         "kimi@one":{"providerId":"kimi","capturedAt":\(now),"quotas":[{"percentRemaining":14,"quotaKey":"session","providerId":"kimi","dollarUsed":69.34,"dollarCap":500,"currency":"CNY"}]},
         "antigravity@one":{"providerId":"antigravity","capturedAt":\(now),"quotas":[{"percentRemaining":80,"quotaKey":"session","providerId":"antigravity"}]},
         "opencode-go":{"providerId":"opencode-go","capturedAt":\(now),"quotas":[{"percentRemaining":1,"quotaKey":"not-a-real-key","providerId":"opencode-go"}]},
         "jwipc@plan":{"providerId":"jwipc","capturedAt":\(now),"accountTier":"custom:员工周限额","quotas":[{"percentRemaining":86,"quotaKey":"weekly","providerId":"jwipc","dollarUsed":69.34,"dollarCap":500,"dollarRemaining":430.66,"currency":"CNY"}]},
         "grok-team@one":{"providerId":"grok-team","capturedAt":\(now),"quotas":[{"percentRemaining":70,"quotaKey":"session","providerId":"grok-team"}]},
         "minimax@one":{"providerId":"minimax","capturedAt":\(now),"quotas":[{"percentRemaining":44,"quotaKey":"session","providerId":"minimax"}]},
         "zai@one":{"providerId":"zai","capturedAt":\(now),"quotas":[{"percentRemaining":23,"quotaKey":"session","providerId":"zai"}]},
         "deepseek@one":{"providerId":"deepseek","capturedAt":\(now),"quotas":[{"percentRemaining":100,"quotaKey":"time:余额","providerId":"deepseek","dollarRemaining":38.2,"currency":"CNY"}]}}
        """
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("quota-\(UUID().uuidString).json")
        try json.write(to: url, atomically: true, encoding: .utf8)
        defer { try? FileManager.default.removeItem(at: url) }

        let loaded = LiangQuotaSnapshots(url: url).load()
        #expect(loaded["grok"]?.snapshot.quotas.first?.percentRemaining == 40)
        #expect(loaded["grok"]?.staleness?.reason == .timeout)
        #expect(loaded["opencode-go"] == nil)

        let model = LiveQuotaModel(builder: RefusingBuilder(), snapshots: LiangQuotaSnapshots(url: url))
        #expect(model.shownPersonal.map(\.id) == ["claude", "codex", "grok", "kimi", "antigravity", "opencode-go"])
        let grok = try #require(model.shownPersonal.first { $0.id == "grok" })
        #expect(grok.available)
        #expect(grok.tightest?.percentRemaining == 40)
        #expect(grok.staleness?.reason == .timeout)
        #expect(model.shownPersonal.first { $0.id == "kimi" }?.available == true)
        #expect(model.shownPersonal.first { $0.id == "antigravity" }?.available == true)
        #expect(model.shownPersonal.first { $0.id == "claude" }?.available == false)
        #expect(model.shownPersonal.first { $0.id == "claude" }?.snapshot == nil)
        let openCode = try #require(model.shownPersonal.first { $0.id == "opencode-go" })
        #expect(openCode.available)
        #expect(model.plan(for: "opencode-go")?.quota?.percentRemaining == 86)
        #expect(model.showsCompany)
        #expect(model.companyRows.allSatisfy { $0.available })
        #expect(model.companyTightest?.percentRemaining == 23)
    }

    @Test func shippedFixtureFillsRejectedSourcesAndLeavesClaudeUnknown() throws {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("fixture-\(UUID().uuidString).json")
        try QuotaSnapshotFixture.writeSample(to: url)
        defer { try? FileManager.default.removeItem(at: url) }
        let model = LiveQuotaModel(builder: RefusingBuilder(), snapshots: LiangQuotaSnapshots(url: url))
        #expect(model.shownPersonal.map(\.id) == ["claude", "codex", "grok", "kimi", "antigravity", "opencode-go"])
        #expect(model.shownPersonal.first { $0.id == "grok" }?.tightest?.percentRemaining == 40)
        #expect(model.shownPersonal.first { $0.id == "kimi" }?.available == true)
        #expect(model.shownPersonal.first { $0.id == "antigravity" }?.available == true)
        #expect(model.shownPersonal.first { $0.id == "opencode-go" }?.available == true)
        #expect(model.plan(for: "opencode-go")?.quota?.percentRemaining == 86)
        #expect(model.shownPersonal.first { $0.id == "claude" }?.available == false)
        #expect(model.shownPersonal.first { $0.id == "codex" }?.snapshot == nil)
        #expect(model.companyRows.map(\.id) == ["grok-team", "minimax", "zai", "deepseek"])
        #expect(model.companyRows.allSatisfy { $0.available })
        #expect(model.showsCompany)
    }

    @Test func aMissingSnapshotFileLeavesEveryEntryUnknown() {
        let url = FileManager.default.temporaryDirectory.appendingPathComponent("missing-\(UUID().uuidString).json")
        let model = LiveQuotaModel(builder: RefusingBuilder(), snapshots: LiangQuotaSnapshots(url: url))
        #expect(model.shownPersonal.allSatisfy { !$0.available && $0.snapshot == nil })
        #expect(model.companyRows.allSatisfy { !$0.available })
        #expect(model.showsCompany)
        #expect(model.plan(for: "opencode-go")?.quota == nil)
    }
}

@MainActor
private final class RefusingBuilder: ProviderBuilding {
    func readableIDs(from ids: [String]) -> [String] { [] }
    func make(_ id: String) -> Provider? { nil }
}
