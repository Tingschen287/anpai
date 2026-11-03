import DataSources
import Foundation
import LiangUI
import Providers
import Quotas
import Testing
@testable import AnpaiShell

/// 快照保持层与 R6/R1b 的回归：全部经离线测试替身（环境变量当钥匙、
/// 本地 JSON 文件当接口、本地 JSONL 当历史），不读真实钥匙串、不发网
/// 络请求。归属与历史走的是量包同一条代码路径（`LiveQuotaModel` 内嵌
/// 量模块），这里只替换数据从哪里来。
@MainActor
struct QuotaSnapshotTests {
    private func url() -> URL {
        FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString)
            .appendingPathComponent("quota-snapshots.json")
    }

    // MARK: - 冷启动恢复（新键格式，带归属指纹）

    @Test func coldStartRestoresOnlyTheOwnershipStillHeld() throws {
        let url = url()
        let grokOld = "team-a@example.com"
        let grokNow = "team-b@example.com"
        let store = LiangKeptQuotas(url: url)
        // grok：旧归属一条旧数字，当前归属一条新数字
        _ = store.merging(row(id: "grok", percent: 11, key: "session"), ownership: grokOld)
        _ = store.merging(row(id: "grok", percent: 40, key: "weekly"), ownership: grokNow)
        // kimi：无身份来源，纯 id 槽
        _ = store.merging(row(id: "kimi", percent: 14, key: "session"), ownership: "")

        // 冷启动只回放当前归属持有的键，多键取最新（R6：换账号后不显示
        // 旧账号的额度）。kimi 是无身份来源：不在归属表里，用纯 id 槽。
        let restored = LiangKeptQuotas(url: url)
            .restoring([QuotaRow(id: "grok"), QuotaRow(id: "kimi")],
                       ownerships: ["grok": [grokNow]])
        #expect(restored[0].snapshot?.quotas.first?.percentRemaining == 40)
        #expect(restored[0].isStale)
        #expect(restored[0].staleness?.reason == .restored)
        #expect(restored[1].snapshot?.quotas.first?.percentRemaining == 14)

        // 归属列表为空（身份在但本轮读不出）不回放任何条目
        let none = LiangKeptQuotas(url: url)
            .restoring([QuotaRow(id: "grok")], ownerships: ["grok": []])
        #expect(none[0].snapshot == nil)
        // 完全没有条目的来源用纯 id 槽
        let plain = LiangKeptQuotas(url: url).restoring([QuotaRow(id: "zai")], ownerships: [:])
        #expect(plain[0].snapshot == nil)
    }

    @Test func unreadableOwnershipNeverReusesAKeep() throws {
        let url = url()
        let owner = "person@example.com"
        _ = LiangKeptQuotas(url: url).merging(row(id: "claude", percent: 64, key: "weekly"), ownership: owner)

        // 登录文件缺失或读不出：不信任任何 keep；读不出的归属下成功也不落盘
        let other = LiangKeptQuotas(url: url)
        #expect(other.restoring([QuotaRow(id: "claude")], ownerships: ["claude": []])[0].snapshot == nil)
        var failed = QuotaRow(id: "claude")
        failed.available = true
        failed.error = "failed"
        #expect(other.merging(failed, failure: UsageError.timeout, ownership: nil).snapshot == nil)
        let fresh = other.merging(row(id: "claude", percent: 91, key: "weekly"), ownership: nil)
        #expect(fresh.staleness == nil)
        #expect(LiangKeptQuotas(url: url).restoring([QuotaRow(id: "claude")], ownerships: ["claude": []])[0].snapshot == nil)
    }

    @Test func persistedFileCarriesNoIdentityAndStaysPrivate() throws {
        let url = url()
        let token = "sk-live-plaintext-key-9f31"
        _ = LiangKeptQuotas(url: url).merging(row(id: "jwipc", percent: 86, key: "weekly", tier: "custom:员工周限额"),
                                             ownership: "liang-attribution-v1:" + token)

        let text = try String(contentsOf: url, encoding: .utf8)
        #expect(!text.contains(token))
        #expect(!text.contains("person@"))
        #expect(text.contains(AttributionFingerprint.of("liang-attribution-v1:" + token)))
        let file = try FileManager.default.attributesOfItem(atPath: url.path)[.posixPermissions] as? Int
        #expect(file == 0o600)
        let folder = try FileManager.default.attributesOfItem(atPath: url.deletingLastPathComponent().path)[.posixPermissions] as? Int
        #expect(folder == 0o700)
    }

    @Test func aMissingSnapshotFileLeavesEveryEntryUnknown() {
        let model = LiveQuotaModel(builder: RefusingBuilder(), kept: LiangKeptQuotas(url: nil))
        #expect(model.shownPersonal.allSatisfy { !$0.available && $0.snapshot == nil })
        #expect(model.companyRows.allSatisfy { !$0.available })
        #expect(model.plan(for: "opencode-go")?.quota == nil)
    }

    // MARK: - R6：换账号／删凭据后的缓存隔离（经外壳模型走量包路径）

    /// 一个来源全部经真实量包 provider：环境变量当钥匙（不碰钥匙串），
    /// 本地 JSON 文件当接口（不发网络请求）。换账号＝换环境变量的值。
    @Test func switchingTheAccountDoesNotShowThePreviousAccountsQuota() async throws {
        let scene = try OfflineScene()
        defer { scene.cleanup() }
        let url = url()

        // 账号 A 刷新成功：keep 落在 A 的指纹键上
        scene.token = "sk-account-a"
        let first = LiveQuotaModel(builder: scene.builder, kept: LiangKeptQuotas(url: url))
        await first.refresh()
        let quotaA = try #require(first.rows.first { $0.id == "grok" }?.snapshot?.quotas.first)
        #expect(Int(quotaA.percentRemaining.rounded()) == 40)

        // 换到账号 B：接口只回坏数据，刷新失败。B 冷启动不回放 A 的额度，
        // 失败后也不能拿 A 的旧数顶上。
        scene.token = "sk-account-b"
        scene.breakQuotaFile()
        let second = LiveQuotaModel(builder: scene.builder, kept: LiangKeptQuotas(url: url))
        #expect(second.rows.first { $0.id == "grok" }?.snapshot == nil)
        await second.refresh()
        let switched = second.rows.first { $0.id == "grok" }
        #expect(switched?.snapshot == nil)
        #expect(switched?.error != nil)

        // 换回账号 A：A 的 keep 还在
        scene.token = "sk-account-a"
        let back = LiveQuotaModel(builder: scene.builder, kept: LiangKeptQuotas(url: url))
        let restored = back.rows.first { $0.id == "grok" }
        #expect(restored?.available == true)
        #expect(Int((restored?.snapshot?.quotas.first?.percentRemaining ?? 0).rounded()) == 40)
    }

    /// 删除凭据（环境变量清空）：来源不可用、归属无法确认，旧 keep 不
    /// 复用，也不新写任何条目。
    @Test func deletingTheCredentialIsolatesTheKeptQuota() async throws {
        let scene = try OfflineScene()
        defer { scene.cleanup() }
        let url = url()

        scene.token = "sk-account-a"
        let first = LiveQuotaModel(builder: scene.builder, kept: LiangKeptQuotas(url: url))
        await first.refresh()
        #expect(first.rows.first { $0.id == "grok" }?.snapshot?.quotas.isEmpty == false)

        scene.token = nil
        let second = LiveQuotaModel(builder: scene.builder, kept: LiangKeptQuotas(url: url))
        #expect(second.rows.first { $0.id == "grok" }?.snapshot == nil)
        await second.refresh()
        let gone = second.rows.first { $0.id == "grok" }
        // 凭据删了：旧 keep 不复用，额度回到未知。历史文件还在，来源因此
        // 仍以「只有用量」的形态可用（available == true 而无快照）——这与
        // 量的语义一致，隔离的本质是不显示旧账号的数字。
        #expect(gone?.snapshot == nil)
        #expect(gone?.staleness == nil)
        #expect(gone?.today != nil)
    }

    // MARK: - R1b：卡片与看板的非零历史（本地 JSONL，经量的 UsageHistory）

    @Test func refreshFillsTodayDaysAndYearFromLocalHistory() async throws {
        let scene = try OfflineScene()
        defer { scene.cleanup() }

        let model = LiveQuotaModel(builder: scene.builder, kept: LiangKeptQuotas(url: nil))
        await model.refresh()
        let grok = try #require(model.rows.first { $0.id == "grok" })
        #expect(grok.available)
        // 卡片：今天与近 30 天
        #expect(grok.today != nil && grok.today! > 0)
        #expect(grok.days.contains { !$0.isEmpty })
        #expect(!grok.hours.isEmpty)
        // 看板：近一年（showYear 之后才读）
        await model.showYear()
        let year = try #require(model.rows.first { $0.id == "grok" })
        #expect(year.year.contains { !$0.isEmpty })
        #expect(model.wantsYear)
    }

    // MARK: - 小工具

    private func row(id: String, percent: Double, key: String, tier: String? = nil) -> QuotaRow {
        var row = QuotaRow(id: id)
        row.snapshot = UsageSnapshot(providerId: id, quotas: [
            UsageQuota(percentRemaining: percent, quotaType: key == "weekly" ? .weekly : .session, providerId: id),
        ], capturedAt: Date(), accountTier: tier.map { .custom($0) })
        row.available = true
        return row
    }
}

/// 可变的环境变量盒：测试里改它就是换账号／删凭据。
private final class EnvBox: @unchecked Sendable {
    var values: [String: String] = [:]
}

/// 账号 A 的钥匙与接口文件。`token` 就是「当前账号」：改它就是换账号，
/// 清空就是删凭据——全走环境变量，不碰真实钥匙串。
@MainActor
private final class OfflineScene {
    let home: URL
    private let quotaFile: URL
    private let historyFile: URL
    private let box = EnvBox()
    var token: String? {
        get { box.values["ANPAI_TEST_TOKEN"] }
        set { box.values["ANPAI_TEST_TOKEN"] = newValue }
    }
    let builder: OfflineQuotaBuilder

    init() throws {
        home = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-offline-\(UUID().uuidString)")
        let quotaDir = home.appendingPathComponent("quota")
        let historyDir = home.appendingPathComponent(".grok/sessions/today")
        try FileManager.default.createDirectory(at: quotaDir, withIntermediateDirectories: true)
        try FileManager.default.createDirectory(at: historyDir, withIntermediateDirectories: true)
        quotaFile = quotaDir.appendingPathComponent("usage.json")
        historyFile = historyDir.appendingPathComponent("updates.jsonl")
        // self 未就绪（builder 还没初始化），写文件全部当局部变量用。
        let json = #"{"quotas":[{"type":"weekly","percentRemaining":40}]}"#
        try? Data(json.utf8).write(to: quotaFile, options: .atomic)
        try? Data(Self.historyLines.joined(separator: "\n").utf8).write(to: historyFile, options: .atomic)
        let box = self.box
        let env: @Sendable (String) -> String? = { box.values[$0] }
        builder = OfflineQuotaBuilder(home: home, environment: env, quotaFile: quotaFile, historyFile: historyFile)
        box.values["ANPAI_TEST_TOKEN"] = "sk-account-a"
    }

    /// 今天、29 天前、300 天前各一条记录：卡片（今天/30 天）与看板（近
    /// 一年）都有非零历史。
    private static let historyLines: [String] = {
        let formatter = ISO8601DateFormatter()
        func entry(_ daysAgo: Int) -> String {
            let date = Date().addingTimeInterval(TimeInterval(-daysAgo * 86400) - 600)
            return #"{"t":"\#(formatter.string(from: date))","m":"grok-4","i":1200,"o":340}"#
        }
        return [entry(0), entry(0), entry(29), entry(300)]
    }()

    /// 坏数据：接口还在（可用），但内容解析失败——刷新失败而不是成功空手。
    func breakQuotaFile() {
        try? Data("not-json".utf8).write(to: quotaFile, options: .atomic)
    }

    func cleanup() {
        try? FileManager.default.removeItem(at: home)
    }
}

/// 全部经量包公开类型的离线来源：文件 fetch + usage 映射（无网络），
/// 环境变量凭据（无钥匙串），本地 JSONL 历史（`makeUsageLog`）。
@MainActor
private final class OfflineQuotaBuilder: ProviderBuilding {
    private let home: URL
    private let environment: @Sendable (String) -> String?
    private let quotaFile: URL
    private let historyFile: URL
    private let settings = ShellProviderSettings()

    init(home: URL, environment: @escaping @Sendable (String) -> String?, quotaFile: URL, historyFile: URL) {
        self.home = home
        self.environment = environment
        self.quotaFile = quotaFile
        self.historyFile = historyFile
    }

    func readableIDs(from ids: [String]) -> [String] { ids }

    func make(_ id: String) -> Provider? {
        guard id == "grok" else { return nil }
        let source = DataSourceDefinition(
            kind: "api",
            label: "Fixture",
            credential: .environment("ANPAI_TEST_TOKEN"),
            fetch: .file(FileCall(path: PathPattern(quotaFile.path))),
            mapping: .usage(UsageMapping())
        )
        let definition = ProviderDefinition(
            profile: ProviderProfile(id: "grok", name: "Grok"),
            dataSources: [source],
            defaultDataSource: "api"
        )
        let history = UsageLog.Definition(
            records: UsageLog.Records(
                files: historyFile.path,
                at: "$.t",
                model: "$.m",
                tokens: UsageLog.Tokens(input: "$.i", output: "$.o")
            ),
            sessionGap: 1800
        )
        let log = DataSources.makeUsageLog(history, environment: environment, homeDirectory: home)
        return ProviderFactory.make(definition, settings: settings, usageHistory: UsageHistory(log: log),
                                    environment: environment)
    }
}

@MainActor
private final class RefusingBuilder: ProviderBuilding {
    func readableIDs(from ids: [String]) -> [String] { [] }
    func make(_ id: String) -> Provider? { nil }
}
