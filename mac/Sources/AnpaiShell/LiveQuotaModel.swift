import Foundation
import LiangCore
import LiangUI
import Observation
import Quotas

private final class RefreshLoop {
    var task: Task<Void, Never>?
    deinit { task?.cancel() }
}

/// Adapts the shared Liang model to the display interface required by LiangUI.
/// Refresh, account attribution, snapshots, and history remain in LiangCore.
@MainActor
@Observable
public final class LiveQuotaModel: QuotaDataSource {
    private let core: QuotaModel
    private let refreshInterval: Duration
    private let refreshLoop = RefreshLoop()

    public init(core: QuotaModel, refreshInterval: Duration = .seconds(180)) {
        self.core = core
        self.refreshInterval = refreshInterval
    }

    public convenience init() {
        let snapshotURL = Self.snapshotURL(in: FileManager.default.homeDirectoryForCurrentUser)
        self.init(core: QuotaModel(snapshots: LastSuccessfulSnapshots(url: snapshotURL)))
    }

    static func snapshotURL(in home: URL) -> URL {
        home.appendingPathComponent("Library/Application Support/Anpai", isDirectory: true)
            .appendingPathComponent("quota-snapshots.json")
    }

    public var rows: [QuotaRow] { core.rows }
    public var lastRefresh: Date? { core.lastRefresh }
    public var isRefreshing: Bool { core.isRefreshing }
    public var wantsYear: Bool { core.wantsYear }

    // The shell keeps unavailable personal sources visible as unknown rings.
    public var shownPersonal: [QuotaRow] { rows.filter { QuotaModel.personal.contains($0.id) } }
    public var companyRows: [QuotaRow] { rows.filter { QuotaModel.company.contains($0.id) } }
    public var showsCompany: Bool { !companyRows.isEmpty }
    public var companyTightest: UsageQuota? {
        companyRows.compactMap(\.tightest).min { $0.percentRemaining < $1.percentRemaining }
    }

    public func start() {
        guard refreshLoop.task == nil else { return }
        let interval = refreshInterval
        refreshLoop.task = Task { [weak self] in
            while !Task.isCancelled {
                guard self != nil else { return }
                await self?.refresh()
                do {
                    try await Task.sleep(for: interval)
                } catch {
                    return
                }
            }
        }
    }

    public func refresh() async { await core.refresh() }
    public func showYear() async { await core.showYear() }

    public func plan(for id: String) -> QuotaPlan? {
        guard id == QuotaModel.openCodeId else { return nil }
        let row = rows.first { $0.id == QuotaModel.openCodePlan }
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
}
