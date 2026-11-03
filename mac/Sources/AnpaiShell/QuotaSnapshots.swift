import DataSources
import Foundation
import LiangUI
import Quotas

/// 量写在这台 Mac 上的「最后一次成功额度」（`~/.liang/quota-snapshots.json`），
/// 按量自己的格式与归属规则读。这是内嵌量模块的快照保持层：键带归属指纹
/// （`AttributionFingerprint`，量包公开的同一函数），换账号后不再命中旧账号
/// 的条目（评审 3 R6）。
///
/// 磁盘格式与量 `LastSuccessfulSnapshots`（8a224dd 起）逐字段一致；量的这份
/// 类型在其可执行目标里、不在任何库产品中，安排侧只能以最薄的一层按同一
/// 公开类型（`AttributionFingerprint`、`UsageSnapshot`、`QuotaStaleness`）
/// 读写同一文件。量若把 `LastSuccessfulSnapshots` 挪进库目标，这一层即可
/// 删除（见交回说明）。
@MainActor
public final class LiangKeptQuotas {
    /// 量的默认路径；`ANPAI_QUOTA_SNAPSHOT` 指向另一份（渲染与测试用）。
    public static var defaultURL: URL {
        if let path = ProcessInfo.processInfo.environment["ANPAI_QUOTA_SNAPSHOT"], !path.isEmpty {
            return URL(fileURLWithPath: path)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".liang/quota-snapshots.json")
    }

    private let url: URL?
    private var saved: [String: Kept]

    public init(url: URL? = LiangKeptQuotas.defaultURL) {
        self.url = url
        let stored = url.flatMap { try? Data(contentsOf: $0) }.flatMap {
            try? JSONDecoder().decode([String: Kept].self, from: $0)
        }
        saved = stored ?? [:]
        tightenPermissions()
    }

    private func tightenPermissions() {
        guard let url else { return }
        let manager = FileManager.default
        if manager.fileExists(atPath: url.path) {
            try? manager.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        }
        let directory = url.deletingLastPathComponent().path
        if manager.fileExists(atPath: directory) {
            try? manager.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory)
        }
    }

    /// 量自己的键规则：一条 keep 键由来源 id 与其当前归属（域分隔 SHA-256
    /// 指纹）组成。归属读不出来（`nil`）时键为 `nil`——数字不能复用；无身份
    /// 来源（空串）用它的纯 id 槽。
    public static func key(_ id: String, ownership: String?) -> String? {
        guard let ownership else { return nil }
        guard !ownership.isEmpty else { return id }
        return id + "@" + AttributionFingerprint.of(ownership)
    }

    /// 冷启动恢复：只回放当前归属仍持有的键，多键取最新。归属列表为空的
    /// 来源（身份存在但本轮读不出）不回放任何条目；完全没有条目的来源用
    /// 它的纯 id 槽。
    public func restoring(_ rows: [QuotaRow], ownerships: [String: [String]]) -> [QuotaRow] {
        rows.map { row -> QuotaRow in
            guard row.snapshot == nil else { return row }
            guard let owners = ownerships[row.id] else { return restored(row, key: row.id) }
            let best = owners.compactMap { owner in
                Self.key(row.id, ownership: owner).flatMap { key in
                    saved[key]?.snapshot.map { (key: key, capturedAt: $0.capturedAt) }
                }
            }.max { $0.capturedAt < $1.capturedAt }
            guard let best else { return row }
            return restored(row, key: best.key)
        }
    }

    private func restored(_ row: QuotaRow, key: String) -> QuotaRow {
        guard let kept = saved[key], let snapshot = kept.snapshot else { return row }
        var restored = row
        restored.snapshot = snapshot
        restored.available = true
        restored.staleness = kept.staleness?.staleness
            ?? QuotaStaleness(reason: .restored, lastSuccessAt: snapshot.capturedAt)
        return restored
    }

    /// 一轮取数后的合并：成功按当前归属落盘；失败只在当前仍持有的键里找
    /// 最新一条顶上，找不到就不显示（不造数）。
    public func merging(_ row: QuotaRow, failure: Error? = nil, sourceUnavailable: Bool = false,
                        ownership: String? = "", ownerships: [String] = []) -> QuotaRow {
        if failure == nil, let snapshot = row.snapshot {
            if let key = Self.key(row.id, ownership: ownership) {
                saved[key] = Kept(snapshot)
                persist()
            }
            var fresh = row
            fresh.staleness = nil
            return fresh
        }

        let reason = failure.map(Self.reason) ?? (sourceUnavailable ? QuotaRefreshFailure.credentials : nil)
        guard let reason else { return row }
        let candidates: [String?] = ownerships.isEmpty ? [ownership] : ownerships.map { Optional($0) }
        let found = candidates.compactMap { owner in
            Self.key(row.id, ownership: owner).flatMap { key in saved[key].map { (key: key, stored: $0) } }
        }.max { $0.stored.capturedAt < $1.stored.capturedAt }
        guard var kept = found?.stored ?? row.snapshot.map(Kept.init) else { return row }
        kept.staleness = KeptStaleness(QuotaStaleness(reason: reason, lastSuccessAt: kept.capturedAt))
        if let key = found?.key {
            saved[key] = kept
            persist()
        }
        var stale = row
        stale.snapshot = kept.snapshot
        stale.available = true
        stale.staleness = kept.staleness?.staleness
            ?? QuotaStaleness(reason: reason, lastSuccessAt: kept.capturedAt)
        stale.error = nil
        stale.needsSignIn = false
        return stale
    }

    private func persist() {
        guard let url else { return }
        do {
            let directory = url.deletingLastPathComponent()
            try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            try? FileManager.default.setAttributes([.posixPermissions: 0o700], ofItemAtPath: directory.path)
            let encoder = JSONEncoder()
            encoder.outputFormatting = [.sortedKeys]
            let data = try encoder.encode(saved)
            try data.write(to: url, options: .atomic)
            try? FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: url.path)
        } catch {
            // 写不进就当没有：下一次成功再试。
        }
    }

    /// 量 `LastSuccessfulSnapshots.reason` 的搬运：错误到过时原因的映射，
    /// 驱动恢复条目的 `staleness`。
    private static func reason(for error: Error) -> QuotaRefreshFailure {
        if let error = error as? DataSourceError {
            switch error.reason {
            case .rateLimited: return .rateLimited
            case .timeout: return .timeout
            case .parseFailed: return .decoding
            case .authenticationRequired, .sessionExpired: return .credentials
            case .executionFailed(let message): return reason(forMessage: message, step: error.step)
            default:
                switch error.step {
                case .lookup: return .credentials
                case .mapping: return .decoding
                case .fetch: return .other
                }
            }
        }
        if let error = error as? UsageError {
            switch error {
            case .rateLimited: return .rateLimited
            case .timeout: return .timeout
            case .parseFailed: return .decoding
            case .authenticationRequired, .sessionExpired: return .credentials
            case .executionFailed(let message): return reason(forMessage: message, step: nil)
            default: return .other
            }
        }
        if error is DecodingError { return .decoding }
        if error is URLError { return .network }
        let nsError = error as NSError
        if nsError.domain == NSURLErrorDomain {
            return nsError.code == NSURLErrorTimedOut ? .timeout : .network
        }
        return .other
    }

    private static func reason(forMessage message: String, step: DataSourceError.Step?) -> QuotaRefreshFailure {
        let text = message.lowercased()
        if text.contains("timed out") || text.contains("timeout") { return .timeout }
        if text.contains("network") || text.contains("internet") || text.contains("offline")
            || text.contains("connection") || text.contains("connect") { return .network }
        if text.contains("decode") || text.contains("decoding") || text.contains("parse") { return .decoding }
        if step == .lookup { return .credentials }
        return .other
    }
}

/// 量在磁盘上的一条 keep（`StoredSnapshot` 的字段一一对应）：只有数字，
/// 没有账号名、没有 key。
public struct Kept: Sendable, Equatable, Codable {
    public var providerId: String
    public var quotas: [KeptQuota]
    public var capturedAt: Date
    public var staleness: KeptStaleness?
    public var accountTier: String?
    public var costUsage: KeptCostUsage?
    public var dailyUsageReport: KeptDailyUsageReport?
    public var extensionMetrics: [ExtensionMetric]?

    public init(_ snapshot: UsageSnapshot) {
        providerId = snapshot.providerId
        quotas = snapshot.quotas.map(KeptQuota.init)
        capturedAt = snapshot.capturedAt
        staleness = nil
        accountTier = snapshot.accountTier.map(Kept.tier)
        costUsage = snapshot.costUsage.map(KeptCostUsage.init)
        dailyUsageReport = snapshot.dailyUsageReport.map(KeptDailyUsageReport.init)
        extensionMetrics = snapshot.extensionMetrics
    }

    /// 是否回得出一条有效快照（额度全部可解）。
    public var kept: Bool { snapshot != nil }

    public var snapshot: UsageSnapshot? {
        let quotas = quotas.compactMap(\.quota)
        guard quotas.count == self.quotas.count else { return nil }
        return UsageSnapshot(providerId: providerId, quotas: quotas, capturedAt: capturedAt,
                             accountTier: accountTier.map(Kept.tier),
                             costUsage: costUsage?.costUsage, dailyUsageReport: dailyUsageReport?.report,
                             extensionMetrics: extensionMetrics)
    }

    static func tier(_ tier: AccountTier) -> String {
        switch tier {
        case .claudeMax: "claudeMax"
        case .claudePro: "claudePro"
        case .claudeApi: "claudeApi"
        case .custom(let name): "custom:\(name)"
        }
    }

    static func tier(_ stored: String) -> AccountTier {
        switch stored {
        case "claudeMax": .claudeMax
        case "claudePro": .claudePro
        case "claudeApi": .claudeApi
        default: .custom(String(stored.dropFirst(stored.hasPrefix("custom:") ? 7 : 0)))
        }
    }
}

/// 磁盘上的过时原因（量 `StoredStaleness`）。
public struct KeptStaleness: Sendable, Equatable, Codable {
    public var reason: String
    public var lastSuccessAt: Date

    public init(_ staleness: QuotaStaleness) {
        reason = staleness.reason.rawValue
        lastSuccessAt = staleness.lastSuccessAt
    }

    /// 夹具构造：磁盘同形的直接写法。
    public init(reason: String, lastSuccessAt: Date) {
        self.reason = reason
        self.lastSuccessAt = lastSuccessAt
    }

    public var staleness: QuotaStaleness? {
        guard let reason = QuotaRefreshFailure(rawValue: reason) else { return nil }
        return QuotaStaleness(reason: reason, lastSuccessAt: lastSuccessAt)
    }
}

/// 磁盘上的一条额度（量 `StoredQuota`）。`dollar*` 兼容数与串两种写法。
public struct KeptQuota: Sendable, Equatable, Codable {
    public var percentRemaining: Double
    public var quotaKey: String
    public var providerId: String
    public var resetsAt: Date?
    public var resetText: String?
    public var windowDuration: Double?
    public var dollarRemaining: FlexDecimal?
    public var dollarUsed: FlexDecimal?
    public var dollarCap: FlexDecimal?
    public var group: String?
    public var compactTitle: String?
    public var menuBarTitle: String?
    public var currency: String?

    public init(_ quota: UsageQuota) {
        percentRemaining = quota.percentRemaining
        quotaKey = quota.quotaType.quotaKey
        providerId = quota.providerId
        resetsAt = quota.resetsAt
        resetText = quota.resetText
        windowDuration = quota.windowDuration
        dollarRemaining = quota.dollarRemaining.map(FlexDecimal.init)
        dollarUsed = quota.dollarUsed.map(FlexDecimal.init)
        dollarCap = quota.dollarCap.map(FlexDecimal.init)
        group = quota.group
        compactTitle = quota.compactTitle
        menuBarTitle = quota.menuBarTitle
        currency = quota.currency
    }

    public var quota: UsageQuota? {
        guard let type = QuotaType(quotaKey: quotaKey) else { return nil }
        return UsageQuota(percentRemaining: percentRemaining, quotaType: type, providerId: providerId,
                          resetsAt: resetsAt, resetText: resetText, windowDuration: windowDuration,
                          dollarRemaining: dollarRemaining?.decimal, dollarUsed: dollarUsed?.decimal,
                          dollarCap: dollarCap?.decimal, group: group, compactTitle: compactTitle,
                          menuBarTitle: menuBarTitle, currency: currency)
    }
}

/// 磁盘上的一条费用（量 `StoredCostUsage`）。
public struct KeptCostUsage: Sendable, Equatable, Codable {
    public struct Line: Sendable, Equatable, Codable {
        public var label: String
        public var amount: Decimal
        public var detail: String?
    }

    public var kind: String
    public var totalCost: Decimal
    public var budget: Decimal?
    public var apiDuration: Double
    public var wallDuration: Double
    public var linesAdded: Int
    public var linesRemoved: Int
    public var providerId: String
    public var capturedAt: Date
    public var resetsAt: Date?
    public var resetText: String?
    public var lines: [Line]

    public init(_ cost: CostUsage) {
        kind = cost.kind == .apiCost ? "apiCost" : "extraUsage"
        totalCost = cost.totalCost
        budget = cost.budget
        apiDuration = cost.apiDuration
        wallDuration = cost.wallDuration
        linesAdded = cost.linesAdded
        linesRemoved = cost.linesRemoved
        providerId = cost.providerId
        capturedAt = cost.capturedAt
        resetsAt = cost.resetsAt
        resetText = cost.resetText
        lines = cost.lines.map { Line(label: $0.label, amount: $0.amount, detail: $0.detail) }
    }

    public var costUsage: CostUsage {
        CostUsage(totalCost: totalCost, budget: budget, apiDuration: apiDuration, wallDuration: wallDuration,
                  linesAdded: linesAdded, linesRemoved: linesRemoved, providerId: providerId,
                  kind: kind == "extraUsage" ? .extraUsage : .apiCost, capturedAt: capturedAt,
                  resetsAt: resetsAt, resetText: resetText,
                  lines: lines.map { CostLine(label: $0.label, amount: $0.amount, detail: $0.detail) })
    }
}

/// 磁盘上的一份日报（量 `StoredDailyUsageReport`）：`DailyUsageReport`
/// 本体不是 Codable，量的落盘也带这一层包装。
public struct KeptDailyUsageReport: Sendable, Equatable, Codable {
    public var today: DailyUsageStat
    public var previous: DailyUsageStat

    public init(_ report: DailyUsageReport) {
        today = report.today
        previous = report.previous
    }

    public var report: DailyUsageReport { DailyUsageReport(today: today, previous: previous) }
}

/// JSON 里的金额可写成数或串。
public struct FlexDecimal: Sendable, Equatable, Codable {
    public var decimal: Decimal

    public init(_ decimal: Decimal) { self.decimal = decimal }

    public init(from decoder: Decoder) throws {
        let box = try decoder.singleValueContainer()
        if let number = try? box.decode(Double.self) {
            decimal = Decimal(number)
            return
        }
        if let text = try? box.decode(String.self), let decimal = Decimal(string: text) {
            self.decimal = decimal
            return
        }
        throw DecodingError.dataCorruptedError(in: box, debugDescription: "not a number")
    }

    public func encode(to encoder: Encoder) throws {
        var container = encoder.singleValueContainer()
        try container.encode(decimal)
    }
}

/// 截图与测试用的样例数据：按量自己的键规则（`id@归属指纹`）写成一份
/// 磁盘 keep，键用公开的 `LiangKeptQuotas.key` 算出，与真实落盘的文件
/// 同一格式。没有任何账号、钥匙串或真实数值。
@MainActor
public enum QuotaSnapshotFixture {
    /// 每个来源的样例归属（固定字符串，只为算指纹，不是任何人的账号）。
    public static let ownerships: [String: String] = [
        "grok": "fixture-grok", "kimi": "fixture-kimi", "antigravity": "local:antigravity:fixture",
        "opencode-go": "fixture-opencode", "jwipc": "fixture-jwipc",
        "grok-team": "fixture-grok-team", "minimax": "fixture-minimax",
        "zai": "fixture-zai", "deepseek": "fixture-deepseek",
    ]

    public static func writeSample(to url: URL) throws {
        let now = Date()
        var saved: [String: Kept] = [:]
        func kept(_ id: String, owner: String?, tier: String? = nil,
                  _ quotas: [[String: Any]], staleness: KeptStaleness? = nil) throws {
            guard let key = owner.flatMap({ LiangKeptQuotas.key(id, ownership: $0) }) else { return }
            saved[key] = try Kept(id: id, capturedAt: now, tier: tier,
                                   quotas: quotas, staleness: staleness)
        }
        try kept("grok", owner: ownerships["grok"],
                 [["percentRemaining": 40, "quotaKey": "weekly", "providerId": "grok"]],
                 staleness: KeptStaleness(reason: "timeout", lastSuccessAt: now - 3600))
        try kept("kimi", owner: ownerships["kimi"],
                 [["percentRemaining": 14, "quotaKey": "session", "providerId": "kimi",
                   "dollarUsed": 69.34, "dollarCap": 500, "currency": "CNY"]])
        try kept("antigravity", owner: ownerships["antigravity"],
                 [["percentRemaining": 80, "quotaKey": "session", "providerId": "antigravity"]])
        try kept("opencode-go", owner: ownerships["opencode-go"],
                 [["percentRemaining": 86, "quotaKey": "weekly", "providerId": "opencode-go"]])
        try kept("jwipc", owner: ownerships["jwipc"], tier: "custom:员工周限额",
                 [["percentRemaining": 86, "quotaKey": "weekly", "providerId": "jwipc",
                   "dollarUsed": 69.34, "dollarCap": 500, "dollarRemaining": 430.66, "currency": "CNY"]])
        try kept("grok-team", owner: ownerships["grok-team"],
                 [["percentRemaining": 70, "quotaKey": "session", "providerId": "grok-team"]])
        try kept("minimax", owner: ownerships["minimax"],
                 [["percentRemaining": 44, "quotaKey": "session", "providerId": "minimax"]])
        try kept("zai", owner: ownerships["zai"],
                 [["percentRemaining": 23, "quotaKey": "session", "providerId": "zai"]])
        try kept("deepseek", owner: ownerships["deepseek"],
                 [["percentRemaining": 100, "quotaKey": "time:余额", "providerId": "deepseek",
                   "dollarRemaining": 38.2, "currency": "CNY"]])
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try encoder.encode(saved).write(to: url, options: .atomic)
    }

    public static func writeUnknown(to url: URL) throws {
        try FileManager.default.createDirectory(at: url.deletingLastPathComponent(), withIntermediateDirectories: true)
        try Data("{}".utf8).write(to: url, options: .atomic)
    }
}

extension Kept {
    /// 夹具构造：字段与磁盘解码同一路径（`KeptQuota` 的 Codable）。
    init(id: String, capturedAt: Date, tier: String?, quotas: [[String: Any]], staleness: KeptStaleness?) throws {
        let quotaData = try JSONSerialization.data(withJSONObject: quotas)
        self.init(providerId: id, quotas: try JSONDecoder().decode([KeptQuota].self, from: quotaData),
                  capturedAt: capturedAt, staleness: staleness, accountTier: tier, costUsage: nil,
                  dailyUsageReport: nil, extensionMetrics: nil)
    }

    init(providerId: String, quotas: [KeptQuota], capturedAt: Date,
                     staleness: KeptStaleness?, accountTier: String?, costUsage: KeptCostUsage?,
                     dailyUsageReport: KeptDailyUsageReport?, extensionMetrics: [ExtensionMetric]?) {
        self.providerId = providerId
        self.quotas = quotas
        self.capturedAt = capturedAt
        self.staleness = staleness
        self.accountTier = accountTier
        self.costUsage = costUsage
        self.dailyUsageReport = dailyUsageReport
        self.extensionMetrics = extensionMetrics
    }
}
