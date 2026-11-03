import DataSources
import Foundation
import LiangUI
import Observation
import Providers
import Quotas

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
    private let snapshots: any QuotaSnapshotReading
    private var refreshing: Task<Void, Never>?

    public init(builder: ProviderBuilding = LiangProviderBuilder(),
                snapshots: any QuotaSnapshotReading = LiangQuotaSnapshots()) {
        let wanted = Self.personal + Self.company + [Self.openCodePlan] + Self.archive
        var made: [String: Provider] = [:]
        for id in wanted {
            // `nil` means the boundary refused the definition. It is not built
            // and never refreshed. Its ring still shows, from the snapshot
            // file or as unknown.
            if let provider = builder.make(id) { made[id] = provider }
        }
        providers = made
        self.snapshots = snapshots
        rows = wanted.map { id in
            var row = QuotaRow(id: id)
            if Self.usageOnly.contains(id) {
                row.isUsageOnly = true
                row.colorsByModel = true
            }
            return row
        }
        applySnapshots()
    }

    /// Personal rings, including a source with no figures yet. That one draws
    /// as unavailable. Hiding it was the missing entry (R1b).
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
                         isStale: row?.isStale ?? false, capturedAt: row?.snapshot?.capturedAt)
    }

    private func load() async {
        guard !isRefreshing else { return }
        isRefreshing = true
        defer { isRefreshing = false }
        let year = wantsYear
        applySnapshots()
        // Only providers the boundary allowed are in `providers`. The rest
        // keep the snapshot applied above, or stay unknown.
        let reads = providers.map { id, provider in
            Task { @MainActor in await Self.read(provider, id: id, year: year) }
        }
        for read in reads {
            var row = await read.value
            if let index = rows.firstIndex(where: { $0.id == row.id }) {
                if row.snapshot == nil, let kept = rows[index].snapshot {
                    let reason: QuotaRefreshFailure = row.error?.contains("rateLimited") == true ? .rateLimited : .other
                    row.snapshot = kept
                    row.available = true
                    row.staleness = rows[index].staleness ?? QuotaStaleness(reason: reason, lastSuccessAt: kept.capturedAt)
                    row.error = nil
                    row.needsSignIn = false
                }
                rows[index] = row
            }
        }
        lastRefresh = Date()
    }

    private static func read(_ provider: Provider, id: String, year: Bool) async -> QuotaRow {
        var row = QuotaRow(id: id)
        row.isUsageOnly = usageOnly.contains(id)
        row.colorsByModel = id == "opencode-go"
        let account = provider.defaultAccount
        if !usageOnly.contains(id), !archive.contains(id), await provider.isAvailable(account) {
            row.available = true
            do {
                row.snapshot = try await provider.refresh(account, .background)
            } catch {
                row.error = String(describing: error)
                row.needsSignIn = row.error?.contains("authenticationRequired") == true
            }
        }
        if let history = provider.usageHistory {
            await history.read()
            if let failure = history.readError {
                if row.error == nil { row.error = failure }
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
        return row
    }

    /// Fills rows from the snapshot file. A source with no keep stays
    /// unavailable (the ring is still listed). OpenCode has no keep of its
    /// own; its ring shows when the company plan keep is present.
    private func applySnapshots() {
        let kept = snapshots.load()
        for index in rows.indices {
            guard let item = kept[rows[index].id] else { continue }
            rows[index].snapshot = item.snapshot
            rows[index].available = true
            rows[index].staleness = item.staleness
            rows[index].error = nil
            rows[index].needsSignIn = false
        }
        if rows.first(where: { $0.id == Self.openCodePlan })?.snapshot != nil,
           let index = rows.firstIndex(where: { $0.id == "opencode-go" }) {
            rows[index].available = true
            rows[index].isUsageOnly = true
        }
    }

    private static func increment(_ day: DailyUsageStat) -> Int {
        day.inputTokens + day.outputTokens + day.cacheCreationTokens
    }
}
