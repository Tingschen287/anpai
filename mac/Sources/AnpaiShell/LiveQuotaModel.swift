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
    /// Waits out the refresh interval. Tests substitute a pause they release themselves.
    private let pause: @Sendable (Duration) async throws -> Void
    private let refreshLoop = RefreshLoop()
    private let launch: (@escaping @MainActor () async -> Void) -> Task<Void, Never>

    public convenience init(core: QuotaModel, refreshInterval: Duration = .seconds(180)) {
        self.init(core: core, refreshInterval: refreshInterval, pause: { try await Task.sleep(for: $0) },
                  launch: { operation in Task { await operation() } })
    }

    init(core: QuotaModel, refreshInterval: Duration,
         pause: @escaping @Sendable (Duration) async throws -> Void,
         launch: @escaping (@escaping @MainActor () async -> Void) -> Task<Void, Never>) {
        self.core = core
        self.refreshInterval = refreshInterval
        self.pause = pause
        self.launch = launch
    }

    public convenience init() {
        let snapshotURL = Self.snapshotURL(in: FileManager.default.homeDirectoryForCurrentUser)
        self.init(core: QuotaModel(snapshots: LastSuccessfulSnapshots(url: snapshotURL)))
    }

    static func snapshotURL(in home: URL) -> URL {
        home.appendingPathComponent("Library/Application Support/Anpai", isDirectory: true)
            .appendingPathComponent("quota-snapshots.json")
    }

    private var config: LocalConfig { core.config }
    private var openCodePlanRow: QuotaRow? { rows.first { $0.id == QuotaModel.openCodePlan } }

    public var rows: [QuotaRow] { core.rows }
    public var lastRefresh: Date? { core.lastRefresh }
    public var isRefreshing: Bool { core.isRefreshing }
    public var wantsYear: Bool { core.wantsYear }
    public var quotaDisplayTime: Date { SyntheticRows.renderClock ?? Date() }

    // The shell keeps unavailable personal sources visible as unknown rings,
    // plus Liang's model-family ring built from local logs.
    public var shownPersonal: [QuotaRow] {
        let personal = rows.filter { QuotaModel.personal.contains($0.id) }
        return personal + [core.minimaxRow(at: quotaDisplayTime)].compactMap { $0 }
    }
    public var companyRows: [QuotaRow] { rows.filter { QuotaModel.company.contains($0.id) } }
    public var showsCompany: Bool { !companyRows.isEmpty }
    public var companyTightest: UsageQuota? {
        companyRows.compactMap(\.tightest).min { $0.percentRemaining < $1.percentRemaining }
    }

    public var tightest: UsageQuota? { summaryQuota?.quota }
    public var tightestRow: QuotaRow? { summaryQuota?.row }

    public func start() {
        guard refreshLoop.task == nil else { return }
        let interval = refreshInterval, pause = pause
        refreshLoop.task = launch { [weak self] in
            while !Task.isCancelled {
                guard self != nil else { return }
                await self?.refresh()
                do {
                    try await pause(interval)
                } catch {
                    return
                }
            }
        }
    }

    public func refresh() async { await core.refresh() }
    public func showYear() async { await core.showYear() }

    public func plan(for id: String) -> QuotaPlan? {
        if id == QuotaModel.minimaxId {
            let now = quotaDisplayTime
            return QuotaPlan(jwipc: core.minimaxPlanRow(at: now), at: now)
        }
        let channels = channelReadings(for: id)
        let base: QuotaPlan?
        if config.enabled, channels.count == 1 {
            base = core.channelPlan(for: channels[0].id, at: quotaDisplayTime)
        } else if CLIAdapterCatalog.displayers(of: CLIAdapterCatalog.newAPI.channelID).contains(id) {
            base = QuotaPlan.configuredJWIPC(openCodePlanRow, at: quotaDisplayTime)
        } else {
            base = nil
        }
        return selectedPlan(base, for: id, channelID: channels.count == 1 ? channels[0].id : CLIAdapterCatalog.newAPI.channelID)
    }

    private func selectedPlan(_ base: QuotaPlan?, for id: String, channelID: String) -> QuotaPlan? {
        guard let base, !base.quotas.isEmpty,
              CLIAdapterCatalog.displayers(of: CLIAdapterCatalog.newAPI.channelID).contains(id) else {
            return base
        }
        let mode = PlanTierMode(stored: config.enabled ? (config.ring(id)?.plan ?? "") : "")
        let outcome = PlanTierSelection.select(quotas: base.quotas, models: weekModels(for: id, channelID: channelID),
                                               mode: PlanTierSelection.mode(mode, forChannel: channelID))
        switch outcome {
        case .selected(let quotas):
            return base.selectingTiers(quotas, pending: nil)
        case .allUnattributed:
            return base.showingAllTiers(note: tierFallbackNote(for: channelID))
        case .pending(let quotas, let note):
            return base.selectingTiers(quotas, pending: note)
        }
    }

    private func tierFallbackNote(for channelID: String) -> String {
        guard config.enabled, let channel = config.channel(channelID),
              channel.modelRoutes.contains(where: { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty }) else {
            return PlanTierSelection.noRoutesNote
        }
        return PlanTierSelection.noRecordsNote
    }

    private func weekModels(for id: String, channelID: String) -> [String] {
        guard config.enabled, let row = rows.first(where: { $0.id == id }),
              let channel = config.channel(channelID) else { return [] }
        let now = quotaDisplayTime
        let start = JWIPCUsage.weekStart(containing: now)
        let routes = Set(channel.modelRoutes.filter { !$0.isEmpty })
        let records = row.routedModels.filter { $0.at >= start && $0.at <= now && routes.contains($0.route) }
        let knownChannels = config.channels + config.isolated.compactMap(\.channel)
        guard !records.contains(where: { record in
            knownChannels.filter { $0.modelRoutes.contains(record.route) }.count != 1
        }) else { return [""] }
        return records.map(\.model)
    }

    public func channelReadings(for id: String) -> [ChannelReading] {
        let readings = ChannelBoard.readings(for: id, config: config, facts: core.channelFacts)
        guard config.enabled, !readings.isEmpty,
              CLIAdapterCatalog.displayers(of: CLIAdapterCatalog.newAPI.channelID).contains(id) else {
            return readings
        }
        return ChannelTierSelection.applying(readings, modelsForChannel: { self.weekModels(for: id, channelID: $0) },
                                             mode: PlanTierMode(stored: config.ring(id)?.plan ?? ""),
                                             fallbackNoteForChannel: { self.tierFallbackNote(for: $0) })
    }

    public func usesChannelLayout(for id: String) -> Bool {
        channelReadings(for: id).count >= 2
    }

    public func channelPrimary(for id: String) -> String {
        config.ring(id)?.primary ?? "auto"
    }

    private var summaryQuota: (row: QuotaRow, quota: UsageQuota)? {
        let now = quotaDisplayTime
        if !config.enabled {
            return rows.flatMap { row in
                row.meteredQuotas(at: now).map { (row: row, quota: $0) }
            }.min { $0.quota.percentRemaining < $1.quota.percentRemaining }
        }
        var candidates = rows.filter { $0.id != QuotaModel.openCodePlan }.flatMap { row in
            row.meteredQuotas(at: now).map { (row: row, quota: $0) }
        }
        func add(_ plan: QuotaPlan?) {
            guard let plan, let quota = plan.quota else { return }
            var source = QuotaRow(id: QuotaModel.openCodePlan)
            source.available = true
            source.snapshot = UsageSnapshot(providerId: QuotaModel.openCodePlan, quotas: [quota],
                                            capturedAt: plan.capturedAt ?? now)
            source.staleness = plan.staleness
            source.jwipcPlanStaleness = plan.staleness
            candidates.append((source, quota))
        }
        for id in CLIAdapterCatalog.displayers(of: CLIAdapterCatalog.newAPI.channelID) {
            let readings = channelReadings(for: id)
            if readings.count >= 2 {
                for reading in readings where reading.enabled && reading.quotaEnabled
                    && (reading.status == .ok || (reading.status == .failed && reading.stale)) {
                    add(selectedPlan(core.channelPlan(for: reading.id, at: now), for: id, channelID: reading.id))
                }
            } else {
                add(plan(for: id))
            }
        }
        return candidates.min { $0.quota.percentRemaining < $1.quota.percentRemaining }
    }
}
