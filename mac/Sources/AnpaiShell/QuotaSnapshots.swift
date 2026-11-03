import Foundation
import LiangUI
import Quotas

/// One source's last successful quota, as 量 wrote it. Figures only:
/// no account name, no key.
public struct KeptQuota: Sendable, Equatable {
    public var snapshot: UsageSnapshot
    public var staleness: QuotaStaleness?

    public init(snapshot: UsageSnapshot, staleness: QuotaStaleness?) {
        self.snapshot = snapshot
        self.staleness = staleness
    }
}

/// Reads 量's on-disk quota keep. The shell never asks a provider that
/// would open a credential store; this file is the figures those sources
/// last showed.
public protocol QuotaSnapshotReading: Sendable {
    func load() -> [String: KeptQuota]
}

public struct LiangQuotaSnapshots: QuotaSnapshotReading, Sendable {
    public var url: URL

    public init(url: URL = LiangQuotaSnapshots.defaultURL) {
        self.url = url
    }

    /// Same path 量 uses for `quota-snapshots.json`.
    /// `ANPAI_QUOTA_SNAPSHOT` points a render or a test at another file.
    /// The shell still never opens a credential store.
    public static var defaultURL: URL {
        if let path = ProcessInfo.processInfo.environment["ANPAI_QUOTA_SNAPSHOT"], !path.isEmpty {
            return URL(fileURLWithPath: path)
        }
        return FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent(".liang/quota-snapshots.json")
    }

    /// Newest keep per source. A key is `id` or `id@fingerprint`. The
    /// fingerprint is not recomputed here — that would need the credential
    /// the shell does not read. Several keeps for one id: the newest
    /// `capturedAt` wins. A missing file is an empty catalogue.
    public func load() -> [String: KeptQuota] {
        guard let data = try? Data(contentsOf: url),
              let stored = try? JSONDecoder().decode([String: DiskKeep].self, from: data) else { return [:] }
        var best: [String: (Date, KeptQuota)] = [:]
        for (key, keep) in stored {
            guard let snapshot = keep.snapshot else { continue }
            let id = String(key.split(separator: "@", maxSplits: 1).first ?? Substring(key))
            let staleness = keep.staleness?.value
                ?? QuotaStaleness(reason: .restored, lastSuccessAt: snapshot.capturedAt)
            let kept = KeptQuota(snapshot: snapshot, staleness: staleness)
            if let current = best[id], current.0 >= snapshot.capturedAt { continue }
            best[id] = (snapshot.capturedAt, kept)
        }
        return best.mapValues(\.1)
    }
}

/// 量's on-disk keep. Field names match `LastSuccessfulSnapshots` at 8a224dd.
private struct DiskKeep: Decodable {
    var providerId: String
    var quotas: [DiskQuota]
    var capturedAt: Date
    var staleness: DiskStale?
    var accountTier: String?

    var snapshot: UsageSnapshot? {
        let quotas = quotas.compactMap(\.quota)
        guard !quotas.isEmpty else { return nil }
        return UsageSnapshot(providerId: providerId, quotas: quotas, capturedAt: capturedAt,
                             accountTier: Self.tier(accountTier))
    }

    private static func tier(_ stored: String?) -> AccountTier? {
        switch stored {
        case nil: return nil
        case "claudeMax": return .claudeMax
        case "claudePro": return .claudePro
        case "claudeApi": return .claudeApi
        default:
            let name = stored ?? ""
            return .custom(name.hasPrefix("custom:") ? String(name.dropFirst(7)) : name)
        }
    }
}

private struct DiskStale: Decodable {
    var reason: String
    var lastSuccessAt: Date

    var value: QuotaStaleness? {
        guard let reason = QuotaRefreshFailure(rawValue: reason) else { return nil }
        return QuotaStaleness(reason: reason, lastSuccessAt: lastSuccessAt)
    }
}

private struct DiskQuota: Decodable {
    var percentRemaining: Double
    var quotaKey: String
    var providerId: String
    var resetsAt: Date?
    var resetText: String?
    var windowDuration: Double?
    var dollarRemaining: FlexDecimal?
    var dollarUsed: FlexDecimal?
    var dollarCap: FlexDecimal?
    var group: String?
    var compactTitle: String?
    var menuBarTitle: String?
    var currency: String?

    var quota: UsageQuota? {
        guard let type = QuotaType(quotaKey: quotaKey) else { return nil }
        return UsageQuota(percentRemaining: percentRemaining, quotaType: type, providerId: providerId,
                          resetsAt: resetsAt, resetText: resetText, windowDuration: windowDuration,
                          dollarRemaining: dollarRemaining?.decimal, dollarUsed: dollarUsed?.decimal,
                          dollarCap: dollarCap?.decimal, group: group, compactTitle: compactTitle,
                          menuBarTitle: menuBarTitle, currency: currency)
    }
}

private struct FlexDecimal: Decodable {
    var decimal: Decimal

    init(from decoder: Decoder) throws {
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
}
