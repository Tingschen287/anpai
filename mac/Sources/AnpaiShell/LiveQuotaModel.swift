import Darwin
import Foundation
import LiangCore
import LiangUI
import Observation
import Quotas
import SQLite3

private final class RefreshLoop {
    var task: Task<Void, Never>?
    deinit { task?.cancel() }
}

/// Adapts the shared Liang model to the display interface required by LiangUI.
/// Refresh, account attribution, snapshots, and history remain in LiangCore.
@MainActor
@Observable
public final class LiveQuotaModel: ShellChannelDataSource {
    private var core: QuotaModel
    private var configOverride: LocalConfig?
    private let persistentSnapshotURL: URL?
    private let usageDetailsURL: URL?
    private let now: @Sendable () -> Date
    private let refreshInterval: Duration
    /// Waits out the refresh interval. Tests substitute a pause they release themselves.
    private let pause: @Sendable (Duration) async throws -> Void
    private let refreshLoop = RefreshLoop()
    private let launch: (@escaping @MainActor () async -> Void) -> Task<Void, Never>
    @ObservationIgnored private var channelUsageCache: ChannelUsageCache?

    public convenience init(core: QuotaModel, refreshInterval: Duration = .seconds(180)) {
        self.init(core: core, persistentSnapshotURL: nil, usageDetailsURL: nil, refreshInterval: refreshInterval,
                  pause: { try await Task.sleep(for: $0) },
                  launch: { operation in Task { await operation() } })
    }

    init(core: QuotaModel, persistentSnapshotURL: URL? = nil, usageDetailsURL: URL? = nil,
         now: @escaping @Sendable () -> Date = { SyntheticRows.renderClock ?? Date() },
         refreshInterval: Duration = .seconds(180),
         pause: @escaping @Sendable (Duration) async throws -> Void = { try await Task.sleep(for: $0) },
         launch: @escaping (@escaping @MainActor () async -> Void) -> Task<Void, Never> = { operation in Task { await operation() } }) {
        self.core = core
        self.persistentSnapshotURL = persistentSnapshotURL
        self.usageDetailsURL = usageDetailsURL
        self.now = now
        self.refreshInterval = refreshInterval
        self.pause = pause
        self.launch = launch
    }

    public convenience init() {
        let home = FileManager.default.homeDirectoryForCurrentUser
        let configuredURL = Self.snapshotURL(in: home)
        let snapshotURL = Self.resolvedSnapshotURL(for: configuredURL)
        self.init(core: QuotaModel(snapshots: LastSuccessfulSnapshots(url: snapshotURL)),
                  persistentSnapshotURL: snapshotURL,
                  usageDetailsURL: Self.usageDetailsURL(in: home),
                  refreshInterval: .seconds(180),
                  pause: { try await Task.sleep(for: $0) },
                  launch: { operation in Task { await operation() } })
    }

    static func snapshotURL(in home: URL) -> URL {
        home.appendingPathComponent("Library/Application Support/Anpai", isDirectory: true)
            .appendingPathComponent("quota-snapshots.json")
    }

    static func usageDetailsURL(in home: URL) -> URL {
        home.appendingPathComponent(".liang/usage-details.sqlite")
    }

    static func legacySnapshotBackupURL(for snapshotURL: URL) -> URL {
        snapshotURL.deletingLastPathComponent().appendingPathComponent("quota-snapshots.v070.backup.json")
    }

    // v0.8.0 drops old employee-plan entries that lack its API marker and rewrites the file.
    // Keep one untouched byte-for-byte backup first; never modify the source or overwrite a backup.
    // Returns the URL that is safe to load, or nil when a needed backup could not be secured
    // (the caller then uses an in-memory store so the original file is never rewritten).
    static func resolvedSnapshotURL(for configuredURL: URL) -> URL? {
        var sourceInfo = Darwin.stat()
        if lstat(configuredURL.path, &sourceInfo) != 0 {
            return errno == ENOENT ? configuredURL : nil
        }
        guard let data = try? Data(contentsOf: configuredURL, options: []) else { return nil }
        guard !data.isEmpty, containsLegacySnapshotFormat(data) else { return configuredURL }
        let backupURL = legacySnapshotBackupURL(for: configuredURL)
        if fileOrSymlinkExists(at: backupURL.path) {
            return isOwnedNonEmptyRegularFile(at: backupURL.path) ? configuredURL : nil
        }

        let tempURL = configuredURL.deletingLastPathComponent()
            .appendingPathComponent(".quota-snapshots-backup-\(UUID().uuidString).tmp")
        let fd = open(tempURL.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, mode_t(0o600))
        guard fd >= 0 else {
            return backupFailedResult(configuredURL: configuredURL, backupURL: backupURL, failureErrno: errno)
        }
        var closed = false
        defer {
            if !closed { close(fd) }
            unlink(tempURL.path)
        }
        guard fchmod(fd, mode_t(0o600)) == 0 else {
            return backupFailedResult(configuredURL: configuredURL, backupURL: backupURL, failureErrno: errno)
        }
        do {
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
            try handle.write(contentsOf: data)
            try handle.synchronize()
        } catch {
            return nil
        }
        guard close(fd) == 0 else {
            closed = true
            return nil
        }
        closed = true
        // link(2) 只在目标路径不存在时成功：不覆盖已有备份，也不写入符号链接指向的目标。
        guard link(tempURL.path, backupURL.path) == 0 else {
            return backupFailedResult(configuredURL: configuredURL, backupURL: backupURL, failureErrno: errno)
        }
        return configuredURL
    }

    @discardableResult
    static func preserveLegacySnapshotIfNeeded(at snapshotURL: URL) -> Bool {
        resolvedSnapshotURL(for: snapshotURL) != nil
    }

    private static func backupFailedResult(configuredURL: URL, backupURL: URL, failureErrno: Int32) -> URL? {
        guard failureErrno == EEXIST, isOwnedNonEmptyRegularFile(at: backupURL.path) else { return nil }
        return configuredURL
    }

    private static func fileOrSymlinkExists(at path: String) -> Bool {
        var info = Darwin.stat()
        return lstat(path, &info) == 0
    }

    private static func isOwnedNonEmptyRegularFile(at path: String) -> Bool {
        var info = Darwin.stat()
        guard lstat(path, &info) == 0 else { return false }
        return (mode_t(info.st_mode) & S_IFMT) == S_IFREG
            && info.st_uid == geteuid()
            && info.st_size > 0
    }

    private static func containsLegacySnapshotFormat(_ data: Data) -> Bool {
        guard let object = try? JSONSerialization.jsonObject(with: data),
              let entries = object as? [String: Any] else {
            return true
        }
        guard entries.values.allSatisfy({ $0 is [String: Any] }) else { return true }
        return entries.contains { key, value in
            guard let entry = value as? [String: Any] else { return true }
            let providerId = (entry["providerId"] as? String)
                ?? key.split(separator: "@", maxSplits: 1).first.map(String.init) ?? key
            guard providerId == "jwipc" else { return false }
            guard let raw = entry["jwipcSubscriptionAPI"] as? NSNumber,
                  CFGetTypeID(raw) == CFBooleanGetTypeID(), raw.boolValue else { return true }
            return false
        }
    }

    public var localConfig: LocalConfig { configOverride ?? core.config }
    private var config: LocalConfig { localConfig }
    private var openCodePlanRow: QuotaRow? { rows.first { $0.id == QuotaModel.openCodePlan } }

    public var rows: [QuotaRow] { core.rows }
    public var lastRefresh: Date? { core.lastRefresh }
    public var isRefreshing: Bool { core.isRefreshing }
    public var wantsYear: Bool { core.wantsYear }
    public var quotaDisplayTime: Date { now() }

    // The shell keeps unavailable personal sources visible as unknown rings,
    // plus Liang's model-family ring when local logs or a shared plan give it data.
    public var shownPersonal: [QuotaRow] {
        let personal = rows.filter { QuotaModel.personal.contains($0.id) }
        guard let minimax = core.minimaxRow(at: quotaDisplayTime) else { return personal }
        let hasUsage = minimax.today != nil || !minimax.days.isEmpty
            || minimax.hours.contains { !$0.byModel.isEmpty || $0.total > 0 }
        let hasPlan = !(plan(for: QuotaModel.minimaxId)?.quotas.isEmpty ?? true)
        let hasSource = rows.contains { $0.id == "minimax" && ($0.available || $0.snapshot != nil) }
        return (hasUsage || hasPlan || hasSource) ? personal + [minimax] : personal
    }
    public var companyRows: [QuotaRow] { rows.filter { QuotaModel.company.contains($0.id) } }
    public var showsCompany: Bool { !companyRows.isEmpty }
    public var companyTightest: UsageQuota? {
        companyRows.compactMap(\.tightest).min { $0.percentRemaining < $1.percentRemaining }
    }

    /// Active, non-isolated independent channels (e.g. `new-api` = JWIPC), aligned with Liang v0.9.0.
    public var floatingChannels: [ChannelReading] {
        let sharedID = CLIAdapterCatalog.newAPI.channelID
        if !config.enabled {
            guard let plan = QuotaPlan.configuredJWIPC(openCodePlanRow, at: quotaDisplayTime) else { return [] }
            return [ChannelReading(legacyJWIPC: plan, id: sharedID,
                                   binds: CLIAdapterCatalog.displayers(of: sharedID))]
        }

        let readings = config.rings.flatMap { unfilteredChannelReadings(for: $0.id) }
        var seen = Set<String>()
        return config.channels.compactMap { channel in
            guard channel.enabled, seen.insert(channel.id).inserted,
                  !config.isolated.contains(where: {
                      $0.id == channel.id && ($0.kind == nil || $0.kind == .channel)
                  }),
                  !(config.hides(QuotaModel.openCodePlan) && channel.translated) else { return nil }

            let binds = ChannelBoard.binders(of: channel.id, config: config)
            if var reading = readings.first(where: { $0.id == channel.id }) {
                reading.binds = binds
                return reading
            }
            if let fact = core.channelFacts[channel.id] {
                return ChannelReading(
                    id: channel.id, name: channel.name, type: channel.type,
                    status: fact.status, enabled: true,
                    quotaEnabled: channel.quotaEnabled, usageEnabled: channel.usageEnabled,
                    tiers: channel.quotaEnabled ? fact.tiers : [],
                    stale: channel.quotaEnabled ? fact.stale : false,
                    lastSuccess: fact.lastSuccess, detail: fact.detail, note: fact.note,
                    bill: channel.usageEnabled ? fact.bill : nil,
                    binds: binds, failure: fact.failure, restriction: fact.restriction,
                    hasSnapshot: fact.hasSnapshot
                )
            }
            if channel.quotaEnabled, let plan = core.channelPlan(for: channel.id, at: quotaDisplayTime) {
                var reading = ChannelReading(legacyJWIPC: plan, id: channel.id, binds: binds)
                let trimmed = channel.name.trimmingCharacters(in: .whitespacesAndNewlines)
                if !trimmed.isEmpty { reading.name = trimmed }
                reading.type = channel.type
                reading.quotaEnabled = channel.quotaEnabled
                reading.usageEnabled = channel.usageEnabled
                return reading
            }
            return ChannelReading(id: channel.id, name: channel.name, type: channel.type,
                                  status: .pending, quotaEnabled: channel.quotaEnabled,
                                  usageEnabled: channel.usageEnabled, binds: binds)
        }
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

    public func refresh() async {
        await core.refresh()
        channelUsageCache = nil
    }
    public func showYear() async { await core.showYear() }

    public func applyConfig(_ updated: LocalConfig) {
        configOverride = updated
        channelUsageCache = nil
        guard let snapshotURL = persistentSnapshotURL else { return }
        core = QuotaModel(snapshots: .init(url: snapshotURL), config: updated)
        Task { @MainActor [weak self] in
            await self?.refresh()
        }
    }

    /// Reads local attributed usage for an independent channel from Liang's
    /// local usage detail store (`~/.liang/usage-details.sqlite`, read-only).
    /// Matches Liang's `RingUsage.project` semantics: explicit channel attribution only,
    /// excluding `"official"` and `"archive/*"`.
    public func shellChannelUsage(for channelID: String, span: UsageSpan) -> RingUsage? {
        _ = core.lastRefresh
        guard !channelID.isEmpty, channelID != "official", let usageDetailsURL else { return nil }
        let now = quotaDisplayTime
        let slices = cachedChannelUsageSlices(at: usageDetailsURL, now: now)
        return ChannelUsageProjection.project(slices, channelID: channelID, span: span, now: now)
    }

    private func cachedChannelUsageSlices(at url: URL, now: Date,
                                          timeZone: TimeZone = .current) -> [ChannelUsageSlice] {
        guard let stamp = ChannelUsageReader.fileStamp(at: url) else {
            channelUsageCache = nil
            return []
        }
        let window = ChannelUsageProjection.weekWindow(containing: now, timeZone: timeZone)
        if let cached = channelUsageCache,
           cached.stamp == stamp,
           cached.mondayKey == window.mondayKey,
           cached.todayKey == window.todayKey {
            return cached.slices
        }
        let slices = ChannelUsageReader.readSlices(at: url, fromDay: window.mondayKey, throughDay: window.todayKey)
        channelUsageCache = ChannelUsageCache(stamp: stamp, mondayKey: window.mondayKey,
                                              todayKey: window.todayKey, slices: slices)
        return slices
    }

    public func makeChannelSettingsState(saveURL: URL? = LocalConfig.defaultURL) -> SettingsState {
        makeChannelSettingsState(saveURL: saveURL, translated: nil)
    }

    public func makeChannelSettingsState(saveURL: URL?, translated: LocalConfig?) -> SettingsState {
        let current = localConfig
        let seed: LocalConfig
        if current.enabled {
            seed = current
        } else if let translated {
            seed = SettingsState.editingConfig(current, translated: translated)
        } else if saveURL != nil {
            seed = SettingsState.editingConfig(current, translated: LocalConfig.translate())
        } else {
            seed = current
        }
        let catalog = SettingsState.defaultCLIInfo(rows: rows)
        var readings: [String: [ChannelReading]] = [:]
        var official: [String: [String]] = [:]
        for cli in catalog {
            readings[cli.id] = unfilteredChannelReadings(for: cli.id)
            if readings[cli.id]?.isEmpty == true,
               CLIAdapterCatalog.displayers(of: CLIAdapterCatalog.newAPI.channelID).contains(cli.id),
               let channel = seed.channel(CLIAdapterCatalog.newAPI.channelID), channel.enabled,
               !seed.isolated.contains(where: { $0.id == channel.id && ($0.kind == nil || $0.kind == .channel) }),
               let plan = QuotaPlan.configuredJWIPC(openCodePlanRow, at: quotaDisplayTime), !plan.quotas.isEmpty {
                let tiers = plan.quotas.map { quota in
                    ChannelTier(label: quota.compactTitle ?? Format.quotaLabel(quota), left: quota.percentRemaining,
                                planKey: PlanTierSelection.key(of: quota), scope: quota.jwipcScope)
                }
                readings[cli.id] = [ChannelReading(id: channel.id, name: channel.name,
                                                   status: plan.isStale ? .failed : .ok,
                                                   tiers: tiers, stale: plan.isStale, lastSuccess: plan.capturedAt,
                                                   failure: plan.refreshFailure, restriction: plan.restriction,
                                                   hasSnapshot: plan.hasSnapshot)]
            }
            if let row = rows.first(where: { $0.id == cli.id }) {
                official[cli.id] = QuotaText.quotas(of: row).map(Format.quotaLabel)
            }
        }
        let initialSelection: SettingsState.Selection = seed.channels.first.map { .channel($0.id) }
            ?? seed.isolated.first(where: { $0.kind == nil || $0.kind == .channel }).map { .channel($0.id) }
            ?? .newChannel
        let state = SettingsState(config: seed, selection: initialSelection, cliCatalog: catalog,
                                  readings: readings, officialQuotaLabels: official,
                                  saveURL: saveURL, persistChanges: saveURL != nil,
                                  now: { [weak self] in self?.quotaDisplayTime ?? Date() })
        state.onSaved = { [weak self] updated in
            self?.applyConfig(updated)
        }
        return state
    }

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

    public func unfilteredChannelReadings(for id: String) -> [ChannelReading] {
        ChannelBoard.readings(for: id, config: config, facts: core.channelFacts)
    }

    public func channelReadings(for id: String) -> [ChannelReading] {
        let readings = unfilteredChannelReadings(for: id)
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
            if id == QuotaModel.mcodeId, !rows.contains(where: { $0.id == id }),
               config.ring(id) == nil { continue }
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

struct ChannelUsageSlice: Sendable, Equatable {
    let source: String
    let day: String
    let hour: Int?
    let model: String?
    let channel: String
    let input: Int
    let output: Int
    let cacheWrite: Int
    let cacheRead: Int
    let cost: Decimal?
}

private struct ChannelUsageCache {
    let stamp: ChannelUsageReader.FileStamp
    let mondayKey: String
    let todayKey: String
    let slices: [ChannelUsageSlice]
}

enum ChannelUsageProjection {
    struct WeekWindow {
        let today: Date
        let todayKey: String
        let mondayKey: String
        let week: [Date]
        let weekIndices: [String: Int]
    }

    static func weekWindow(containing now: Date, timeZone: TimeZone = .current) -> WeekWindow {
        var calendar = Calendar(identifier: .iso8601)
        calendar.timeZone = timeZone
        let today = calendar.startOfDay(for: now)
        let monday = calendar.dateInterval(of: .weekOfYear, for: now)?.start ?? today
        let week = (0..<7).compactMap { calendar.date(byAdding: .day, value: $0, to: monday) }
        let format = DateFormatter()
        format.calendar = calendar
        format.locale = Locale(identifier: "en_US_POSIX")
        format.timeZone = timeZone
        format.dateFormat = "yyyy-MM-dd"
        let todayKey = format.string(from: today)
        let mondayKey = format.string(from: monday)
        let weekIndices = Dictionary(uniqueKeysWithValues: week.enumerated().map {
            (format.string(from: $0.element), $0.offset)
        })
        return WeekWindow(today: today, todayKey: todayKey, mondayKey: mondayKey,
                          week: week, weekIndices: weekIndices)
    }

    /// Mirrors Liang's `RingUsage.project(_:scope:.channel(id),span:now:timeZone:)`.
    static func project(_ slices: [ChannelUsageSlice], channelID: String, span: UsageSpan,
                        now: Date, timeZone: TimeZone = .current) -> RingUsage? {
        guard !slices.isEmpty, !channelID.isEmpty, channelID != "official" else { return nil }
        let window = weekWindow(containing: now, timeZone: timeZone)
        let dates = span == .week
            ? window.week
            : (0..<24).map { window.today.addingTimeInterval(Double($0) * 3600) }
        var models = HourlyUsage(start: window.today)
        var sources = HourlyUsage(start: window.today)
        var modelBars = dates.map(HourlyUsage.init(start:))
        var sourceBars = dates.map(HourlyUsage.init(start:))
        var matched = false
        var hasUntimedUsage = false

        for slice in slices where slice.day <= window.todayKey {
            guard slice.channel == channelID, !slice.source.hasPrefix("archive/") else { continue }
            let index: Int?
            switch span {
            case .day:
                guard slice.day == window.todayKey else { continue }
                index = slice.hour
            case .week:
                guard let day = window.weekIndices[slice.day] else { continue }
                index = day
            }

            matched = true
            let model = slice.model ?? ""
            models.add(model: model, input: slice.input, output: slice.output,
                       cacheWrite: slice.cacheWrite, cacheRead: slice.cacheRead,
                       cost: slice.cost, estimated: slice.cost != nil)
            sources.add(model: slice.source, input: slice.input, output: slice.output,
                        cacheWrite: slice.cacheWrite, cacheRead: slice.cacheRead,
                        cost: slice.cost, estimated: slice.cost != nil)
            if let index, dates.indices.contains(index) {
                modelBars[index].add(model: model, input: slice.input, output: slice.output,
                                     cacheWrite: slice.cacheWrite, cacheRead: slice.cacheRead,
                                     cost: slice.cost, estimated: slice.cost != nil)
                sourceBars[index].add(model: slice.source, input: slice.input, output: slice.output,
                                      cacheWrite: slice.cacheWrite, cacheRead: slice.cacheRead,
                                      cost: slice.cost, estimated: slice.cost != nil)
            } else if slice.input != 0 || slice.output != 0 || slice.cacheWrite != 0
                || slice.cacheRead != 0 || slice.cost != nil {
                hasUntimedUsage = true
            }
        }

        guard matched else { return nil }
        var totals = UsageTotals()
        totals.add(models)
        return RingUsage(totals: totals, modelBars: modelBars, sourceBars: sourceBars,
                         modelTotals: models, sourceTotals: sources, hasUntimedUsage: hasUntimedUsage)
    }
}

enum ChannelUsageReader {
    struct FileStamp: Equatable {
        let inode: ino_t
        let size: off_t
        let mtimeSec: Int
        let mtimeNsec: Int
        let walInode: ino_t
        let walSize: off_t
        let walMtimeSec: Int
        let walMtimeNsec: Int
    }

    static func fileStamp(at url: URL) -> FileStamp? {
        var info = Darwin.stat()
        guard lstat(url.path, &info) == 0,
              (mode_t(info.st_mode) & S_IFMT) == S_IFREG,
              info.st_uid == geteuid() else {
            return nil
        }
        var walInfo = Darwin.stat()
        let hasWal = lstat(url.path + "-wal", &walInfo) == 0
            && (mode_t(walInfo.st_mode) & S_IFMT) == S_IFREG
            && walInfo.st_uid == geteuid()
        return FileStamp(
            inode: info.st_ino,
            size: info.st_size,
            mtimeSec: info.st_mtimespec.tv_sec,
            mtimeNsec: info.st_mtimespec.tv_nsec,
            walInode: hasWal ? walInfo.st_ino : 0,
            walSize: hasWal ? walInfo.st_size : -1,
            walMtimeSec: hasWal ? walInfo.st_mtimespec.tv_sec : 0,
            walMtimeNsec: hasWal ? walInfo.st_mtimespec.tv_nsec : 0
        )
    }

    static func readSlices(at url: URL, fromDay: String, throughDay: String) -> [ChannelUsageSlice] {
        guard fileStamp(at: url) != nil else { return [] }
        guard let parent = realpath(url.deletingLastPathComponent().path, nil) else { return [] }
        defer { free(parent) }
        let resolvedPath = String(cString: parent) + "/" + url.lastPathComponent

        var db: OpaquePointer?
        let flags = SQLITE_OPEN_READONLY | SQLITE_OPEN_NOFOLLOW
        guard sqlite3_open_v2(resolvedPath, &db, flags, nil) == SQLITE_OK, let db else {
            if let db { sqlite3_close(db) }
            return []
        }
        defer { sqlite3_close(db) }
        sqlite3_busy_timeout(db, 100)

        let sql = """
            SELECT source, day, CAST(strftime('%H', at, 'unixepoch', 'localtime') AS INTEGER),
                   NULLIF(lower(trim(model)), ''), channel,
                   sum(input), sum(output), sum(cache_write), sum(cache_read),
                   group_concat(cost)
            FROM usage_details
            WHERE day >= ? AND day <= ? AND channel IS NOT NULL AND channel != 'official'
                  AND source NOT GLOB 'archive/*'
            GROUP BY 1,2,3,4,5
            """
        var stmt: OpaquePointer?
        guard sqlite3_prepare_v2(db, sql, -1, &stmt, nil) == SQLITE_OK, let stmt else {
            return []
        }
        defer { sqlite3_finalize(stmt) }

        let transient = unsafeBitCast(-1, to: sqlite3_destructor_type.self)
        guard sqlite3_bind_text(stmt, 1, fromDay, Int32(fromDay.utf8.count), transient) == SQLITE_OK,
              sqlite3_bind_text(stmt, 2, throughDay, Int32(throughDay.utf8.count), transient) == SQLITE_OK else {
            return []
        }

        func string(_ col: Int32) -> String? {
            guard let ptr = sqlite3_column_text(stmt, col) else { return nil }
            let bytes = UnsafeBufferPointer(start: ptr, count: Int(sqlite3_column_bytes(stmt, col)))
            return String(decoding: bytes, as: UTF8.self)
        }
        func int(_ col: Int32) -> Int { Int(sqlite3_column_int64(stmt, col)) }

        let locale = Locale(identifier: "en_US_POSIX")
        var result: [ChannelUsageSlice] = []
        while true {
            let step = sqlite3_step(stmt)
            if step == SQLITE_DONE { return result }
            guard step == SQLITE_ROW else { return [] }
            guard let source = string(0), let day = string(1), let channel = string(4) else { continue }
            let hour = sqlite3_column_type(stmt, 2) == SQLITE_NULL ? nil : int(2)
            let cost: Decimal? = string(9).flatMap { values in
                var sum = Decimal.zero
                var any = false
                for raw in values.split(separator: ",") {
                    guard let amount = Decimal(string: String(raw), locale: locale) else { return nil }
                    sum += amount
                    any = true
                }
                return any ? sum : nil
            }
            result.append(ChannelUsageSlice(
                source: source, day: day, hour: hour, model: string(3), channel: channel,
                input: int(5), output: int(6), cacheWrite: int(7), cacheRead: int(8), cost: cost
            ))
        }
    }
}
