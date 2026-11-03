import DataSources
import Foundation
import LiangUI
import Observation
import Providers
import Quotas

/// 内嵌的量模块驱动的外壳额度数据源：取数、账号归属、历史全部经量包
/// （LiangKit）的 provider 走，与量 App 同一条代码路径。快照落盘与冷启动
/// 恢复经 `LiangKeptQuotas`（同一归属键规则）。
@MainActor
@Observable
public final class LiveQuotaModel: QuotaDataSource {
    public private(set) var rows: [QuotaRow]
    public private(set) var lastRefresh: Date?
    public private(set) var isRefreshing = false
    public private(set) var wantsYear = false

    private static let personal = ["claude", "codex", "grok", "kimi", "antigravity", "opencode-go"]
    private static let company = ["grok-team", "minimax", "zai", "deepseek"]
    private static let openCodePlan = "jwipc"
    private static let archive = ["claude-code-3p"]
    private static let usageOnly: Set = ["opencode-go"]
    private let providers: [String: Provider]
    private let kept: LiangKeptQuotas
    private var refreshing: Task<Void, Never>?

    public init(builder: ProviderBuilding = LiangProviderBuilder(),
                kept: LiangKeptQuotas = LiangKeptQuotas()) {
        self.kept = kept
        let wanted = Self.personal + Self.company + [Self.openCodePlan] + Self.archive
        var made: [String: Provider] = [:]
        for id in wanted {
            if let provider = builder.make(id) { made[id] = provider }
        }
        providers = made
        rows = kept.restoring(wanted.map { id in
            var row = QuotaRow(id: id)
            if Self.usageOnly.contains(id) {
                row.isUsageOnly = true
                row.colorsByModel = true
            }
            return row
        }, ownerships: Self.ownerships(of: made))
    }

    /// Personal rings, including a source with no figures yet. That one draws
    /// as unavailable.
    public var shownPersonal: [QuotaRow] { rows.filter { Self.personal.contains($0.id) } }
    public var showsCompany: Bool { !companyRows.isEmpty }
    public var companyRows: [QuotaRow] { rows.filter { Self.company.contains($0.id) } }
    public var companyTightest: UsageQuota? {
        companyRows.compactMap(\.tightest).min { $0.percentRemaining < $1.percentRemaining }
    }
    public var tightest: UsageQuota? {
        rows.compactMap(\.tightest).min { $0.percentRemaining < $1.percentRemaining }
    }

    public func start() {
        Task { await refresh() }
    }

    public func refresh() async {
        if let refreshing {
            await refreshing.value
            return
        }
        let task = Task { @MainActor in await self.load() }
        refreshing = task
        await task.value
        refreshing = nil
    }

    public func showYear() async {
        guard !wantsYear else { return }
        wantsYear = true
        for (id, provider) in providers {
            guard let history = provider.usageHistory else { continue }
            await history.readYear()
            if let index = rows.firstIndex(where: { $0.id == id }) { rows[index].year = history.lastYear?.stats ?? [] }
        }
    }

    public func plan(for id: String) -> QuotaPlan? {
        guard id == "opencode-go" else { return nil }
        let row = rows.first { $0.id == Self.openCodePlan }
        let quota = row?.snapshot?.quotas.first { $0.dollarCap != nil && !$0.isBalance }
        let title = row?.snapshot?.accountTier?.displayName ?? "员工周限额"
        let spent = quota.flatMap { quota -> String? in
            guard let used = quota.dollarUsed, let cap = quota.dollarCap else { return nil }
            return Format.amount(used, currency: quota.currency) + " / " + Format.amount(cap, currency: quota.currency)
        }
        let hover = quota.map { "\(title) \(Int($0.percentRemaining.rounded()))%" } ?? "套餐未知"
        return QuotaPlan(title: title, quota: quota, unknown: "套餐未知", hover: hover, spent: spent,
                         isStale: row?.isStale ?? false, capturedAt: row?.snapshot?.capturedAt,
                         staleness: row?.staleness)
    }

    private func load() async {
        guard !isRefreshing else { return }
        isRefreshing = true
        defer { isRefreshing = false }
        let year = wantsYear
        let reads = (Self.personal + Self.company + [Self.openCodePlan] + Self.archive).compactMap { id in
            providers[id].map { provider in Task { @MainActor in await Self.read(provider, id: id, year: year) } }
        }
        for read in reads {
            let result = await read.value
            // 归属在取数之后读：成功按实际回答的来源定键，失败只在本轮确认
            // 过的键里找退路（量的规则，AppModel 同款）。
            let provider = providers[result.row.id]
            let ownership = provider.map { Self.ownership(of: $0, answeredBy: result.answeredBy) } ?? ""
            let held = provider.map(Self.ownerships(of:)) ?? []
            let row = kept.merging(result.row, failure: result.failure, sourceUnavailable: result.sourceUnavailable,
                                   ownership: ownership, ownerships: held)
            if let index = rows.firstIndex(where: { $0.id == row.id }) { rows[index] = row }
        }
        lastRefresh = Date()
        for provider in providers.values { provider.closeCredentialRound() }
    }

    private struct ReadResult {
        var row: QuotaRow
        var failure: Error?
        var sourceUnavailable = false
        var answeredBy: String?
    }

    private static func read(_ provider: Provider, id: String, year: Bool) async -> ReadResult {
        var row = QuotaRow(id: id)
        row.isUsageOnly = usageOnly.contains(id)
        row.colorsByModel = id == "opencode-go"
        var failure: Error?
        var sourceUnavailable = false
        var answeredBy: String?
        let account = provider.defaultAccount
        if !usageOnly.contains(id), !archive.contains(id) {
            if await provider.isAvailable(account) {
                row.available = true
                do {
                    row.snapshot = try await provider.refresh(account, .background)
                    answeredBy = account.answeredBy
                } catch {
                    failure = error
                    row.error = String(describing: error)
                    row.needsSignIn = row.error?.contains("authenticationRequired") == true
                }
            } else {
                sourceUnavailable = true
            }
        }
        if let history = provider.usageHistory {
            await history.read()
            if let readFailure = history.readError {
                if row.error == nil { row.error = readFailure }
                row.available = true
            } else {
                if let today = history.report?.today { row.today = increment(today) }
                row.days = history.lastThirtyDays?.stats ?? []
                if year {
                    await history.readYear()
                    row.year = history.lastYear?.stats ?? []
                }
                row.hours = history.todayHours
                if !row.available { row.available = row.today != nil || row.days.contains { !$0.isEmpty } }
            }
        }
        return ReadResult(row: row, failure: failure, sourceUnavailable: sourceUnavailable, answeredBy: answeredBy)
    }

    // MARK: - 归属（量的规则，AppModel 同款，全部调量包公开类型）

    /// 每个来源当前可能属于谁：登录文件的账号，或本轮确认过的每把 key 的
    /// 指纹，或本机账户目录。
    static func ownerships(of providers: [String: Provider]) -> [String: [String]] {
        var owners: [String: [String]] = [:]
        for (id, provider) in providers {
            owners[id] = ownerships(of: provider)
        }
        return owners
    }

    static func ownership(of provider: Provider, answeredBy: String? = nil) -> String? {
        if let signedIn = provider.definition.accounts?.folder?.signedInAs {
            let sources = provider.dataSources(for: provider.defaultAccount)
            guard !sources.isEmpty else { return nil }
            let id = sources.compactMap { $0.value(of: signedIn.id) }.first ?? ""
            guard !id.isEmpty else { return nil }
            let email = sources.compactMap { $0.value(of: signedIn.email) }.first ?? ""
            return id + "|" + email
        }
        let sources = provider.dataSources(for: provider.defaultAccount)
        if let answeredBy, let answered = sources.first(where: { $0.kind == answeredBy }) {
            return attribution(of: answered, providerId: provider.id)
        }
        var kind: String? = provider.configuration.activeKind
        var seen: Set<String> = []
        var attribution: String?
        while let current = kind, seen.insert(current).inserted,
              let source = sources.first(where: { $0.kind == current }) {
            if let owner = Self.attribution(of: source, providerId: provider.id) {
                attribution = owner
            }
            kind = source.definition.fallback?.to
        }
        return attribution
    }

    static func ownerships(of provider: Provider) -> [String] {
        if provider.definition.accounts?.folder?.signedInAs != nil {
            if let owner = ownership(of: provider) { return [owner] }
            return []
        }
        let sources = provider.dataSources(for: provider.defaultAccount)
        var owners: [String] = []
        for source in sources.sorted(by: { $0.kind == provider.configuration.activeKind && $1.kind != provider.configuration.activeKind }) {
            guard let owner = attribution(of: source, providerId: provider.id), !owners.contains(owner) else { continue }
            owners.append(owner)
        }
        return owners
    }

    private static func attribution(of source: DataSource, providerId: String) -> String? {
        guard source.needsCredential else {
            return AttributionFingerprint.of("local:" + providerId + ":" + NSUserName())
        }
        return source.tokenFingerprint
    }

    private static func increment(_ day: DailyUsageStat) -> Int {
        day.inputTokens + day.outputTokens + day.cacheCreationTokens
    }
}
