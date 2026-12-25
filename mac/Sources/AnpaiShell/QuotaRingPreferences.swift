import Darwin
import Foundation
import LiangCore
import LiangUI
import Observation

/// Manages quota ring visibility (shared with Liang v0.9.0's `ring-visibility.json`
/// and backward-compatible with `hidden-sources.json`), official-quota opt-out,
/// and sidebar ring display ordering (stored in `ShellPreferences`).
@MainActor
@Observable
public final class QuotaRingPreferences {
    public static let companyID = HiddenSources.companyGroup
    public nonisolated static let channelPrefix = "channel:"
    public nonisolated static let ringVisibilityVersion = 1

    public static var defaultHiddenSourcesURL: URL { HiddenSources.defaultURL }
    public static var defaultRingVisibilityURL: URL {
        FileManager.default.homeDirectoryForCurrentUser
            .appendingPathComponent("Library/Application Support/Liang/ring-visibility.json")
    }
    public static var defaultLocalConfigURL: URL { LocalConfig.defaultURL }

    public nonisolated static func channelRingID(_ channelID: String) -> String {
        channelPrefix + channelID
    }

    public nonisolated static func rawChannelID(from ringID: String) -> String? {
        guard ringID.hasPrefix(channelPrefix) else { return nil }
        let raw = String(ringID.dropFirst(channelPrefix.count))
        return raw.isEmpty ? nil : raw
    }

    public private(set) var hidden: Set<String>
    public private(set) var quotaOff: Set<String>
    public private(set) var ringVisibilityOverrides: [String: Bool]
    public private(set) var saveError: String?

    public let preferences: ShellPreferences
    public let hiddenSourcesURL: URL?
    public let ringVisibilityURL: URL?
    public let localConfigURL: URL?

    private var legacyHidden: Set<String>

    public init(
        preferences: ShellPreferences,
        hiddenSourcesURL: URL? = HiddenSources.defaultURL,
        ringVisibilityURL: URL? = nil,
        localConfigURL: URL? = nil
    ) {
        self.preferences = preferences
        self.hiddenSourcesURL = hiddenSourcesURL
        let usesStandardDefault = hiddenSourcesURL == HiddenSources.defaultURL
        let resolvedRingURL = ringVisibilityURL ?? (usesStandardDefault ? Self.defaultRingVisibilityURL : nil)
        let resolvedLocalConfigURL = localConfigURL ?? (usesStandardDefault ? Self.defaultLocalConfigURL : nil)
        self.ringVisibilityURL = resolvedRingURL
        self.localConfigURL = resolvedLocalConfigURL

        let loadedHidden: HiddenSources
        if let url = hiddenSourcesURL {
            loadedHidden = HiddenSources.load(from: url)
        } else {
            loadedHidden = HiddenSources()
        }
        let loadedVisibility: [String: Bool]
        if let url = resolvedRingURL {
            loadedVisibility = Self.loadRingVisibility(from: url)
        } else {
            loadedVisibility = [:]
        }

        self.legacyHidden = loadedHidden.hidden
        self.quotaOff = loadedHidden.quotaOff
        self.ringVisibilityOverrides = loadedVisibility
        self.hidden = Self.effectiveHidden(overrides: loadedVisibility, legacyHidden: loadedHidden.hidden)
    }

    /// Sources that only read local logs and have no official quota query of their own.
    public static func isUsageOnlySource(_ id: String) -> Bool {
        QuotaModel.usageOnly.contains(id) || id == QuotaModel.minimaxId
    }

    /// Whether the ring with `id` should be shown in the sidebar.
    /// Missing keys default to `true`.
    public func isShown(_ id: String) -> Bool {
        guard !id.isEmpty else { return true }
        if let explicit = ringVisibilityOverrides[id] {
            return explicit
        }
        return !legacyHidden.contains(id)
    }

    public func isHidden(_ id: String) -> Bool {
        !isShown(id)
    }

    public func isQuotaOff(_ id: String) -> Bool {
        quotaOff.contains(id)
    }

    public var hasCustomOrder: Bool {
        !preferences.quotaRingOrder.isEmpty
    }

    public var hasCustomVisibility: Bool {
        !hidden.isEmpty || ringVisibilityOverrides.values.contains(false)
    }

    /// Reloads `ring-visibility.json` and `hidden-sources.json` from disk when configured.
    public func reload() {
        if let url = hiddenSourcesURL {
            let loaded = HiddenSources.load(from: url)
            legacyHidden = loaded.hidden
            quotaOff = loaded.quotaOff
        }
        if let url = ringVisibilityURL {
            ringVisibilityOverrides = Self.loadRingVisibility(from: url)
        }
        hidden = Self.effectiveHidden(overrides: ringVisibilityOverrides, legacyHidden: legacyHidden)
        saveError = nil
    }

    @discardableResult
    public func setShown(_ id: String, _ shown: Bool) -> Bool {
        guard !id.isEmpty else { return false }
        if let ringURL = ringVisibilityURL {
            var nextOverrides = ringVisibilityOverrides
            nextOverrides[id] = shown
            guard persistRingVisibility(nextOverrides, to: ringURL) else { return false }
            var nextLegacyHidden = legacyHidden
            if shown, Self.rawChannelID(from: id) == nil, nextLegacyHidden.contains(id) {
                nextLegacyHidden.remove(id)
                if let hiddenURL = hiddenSourcesURL {
                    _ = persistHiddenSources(hidden: nextLegacyHidden, quotaOff: quotaOff, to: hiddenURL)
                }
            }
            ringVisibilityOverrides = nextOverrides
            legacyHidden = nextLegacyHidden
            hidden = Self.effectiveHidden(overrides: nextOverrides, legacyHidden: nextLegacyHidden)
            saveError = nil
            return true
        }

        var nextLegacyHidden = legacyHidden
        if shown { nextLegacyHidden.remove(id) } else { nextLegacyHidden.insert(id) }
        if let hiddenURL = hiddenSourcesURL {
            guard persistHiddenSources(hidden: nextLegacyHidden, quotaOff: quotaOff, to: hiddenURL) else {
                return false
            }
        }
        legacyHidden = nextLegacyHidden
        ringVisibilityOverrides[id] = shown
        hidden = Self.effectiveHidden(overrides: ringVisibilityOverrides, legacyHidden: nextLegacyHidden)
        saveError = nil
        return true
    }

    @discardableResult
    public func setHidden(_ id: String, _ isHidden: Bool) -> Bool {
        setShown(id, !isHidden)
    }

    @discardableResult
    public func setQuotaOff(_ id: String, _ isOff: Bool) -> Bool {
        guard !Self.isUsageOnlySource(id) else { return false }
        var next = quotaOff
        if isOff { next.insert(id) } else { next.remove(id) }
        if let hiddenURL = hiddenSourcesURL {
            guard persistHiddenSources(hidden: legacyHidden, quotaOff: next, to: hiddenURL) else {
                return false
            }
        }
        quotaOff = next
        saveError = nil
        return true
    }

    /// Filters out hidden rows and orders visible personal rows by `preferences.quotaRingOrder`,
    /// appending any sources absent from the saved order in their original relative order.
    public func orderedPersonal(_ rows: [QuotaRow]) -> [QuotaRow] {
        let visible = rows.filter { isShown($0.id) }
        let customOrder = preferences.quotaRingOrder
        guard !customOrder.isEmpty else { return visible }

        var rank: [String: Int] = [:]
        for id in customOrder where rank[id] == nil {
            rank[id] = rank.count
        }
        let ranked = visible
            .filter { rank[$0.id] != nil }
            .sorted { (rank[$0.id] ?? Int.max) < (rank[$1.id] ?? Int.max) }
        let unranked = visible.filter { rank[$0.id] == nil }
        return ranked + unranked
    }

    /// Filters out hidden channels and orders visible independent channels by `preferences.quotaRingOrder`.
    public func orderedChannels(_ channels: [ChannelReading]) -> [ChannelReading] {
        let visible = channels.filter { isShown(Self.channelRingID($0.id)) }
        let customOrder = preferences.quotaRingOrder
        guard !customOrder.isEmpty else { return visible }

        var rank: [String: Int] = [:]
        for id in customOrder where rank[id] == nil {
            rank[id] = rank.count
        }
        let ranked = visible
            .filter { rank[Self.channelRingID($0.id)] != nil }
            .sorted {
                (rank[Self.channelRingID($0.id)] ?? Int.max) < (rank[Self.channelRingID($1.id)] ?? Int.max)
            }
        let unranked = visible.filter { rank[Self.channelRingID($0.id)] == nil }
        return ranked + unranked
    }

    /// Returns the ordered list of personal source IDs to present in settings:
    /// all standard personal sources (`QuotaModel.personal`), plus any present extra rows
    /// (such as `minimax-code`) or previously configured `minimax-code`.
    public func personalSourceIDs(presentRows: [QuotaRow] = []) -> [String] {
        var baseline = QuotaModel.personal
        for row in presentRows where !baseline.contains(row.id) && row.id != Self.companyID
            && Self.rawChannelID(from: row.id) == nil {
            baseline.append(row.id)
        }
        let minimax = QuotaModel.minimaxId
        if !baseline.contains(minimax),
           hidden.contains(minimax) || quotaOff.contains(minimax)
            || ringVisibilityOverrides[minimax] != nil || preferences.quotaRingOrder.contains(minimax) {
            baseline.append(minimax)
        }
        return orderedIDs(baseline)
    }

    /// Orders an arbitrary list of source IDs using `preferences.quotaRingOrder`,
    /// preserving relative order for any IDs not in the saved order.
    public func orderedIDs(_ ids: [String]) -> [String] {
        let customOrder = preferences.quotaRingOrder
        guard !customOrder.isEmpty else { return ids }
        var rank: [String: Int] = [:]
        for id in customOrder where rank[id] == nil {
            rank[id] = rank.count
        }
        let ranked = ids
            .filter { rank[$0] != nil }
            .sorted { (rank[$0] ?? Int.max) < (rank[$1] ?? Int.max) }
        let unranked = ids.filter { rank[$0] == nil }
        return ranked + unranked
    }

    /// Moves `id` one slot up (`offset == -1`) or down (`offset == 1`) within `currentIDs`
    /// and persists the resulting order to `preferences.quotaRingOrder`.
    public func movePersonal(_ id: String, offset: Int, within currentIDs: [String]) {
        guard let index = currentIDs.firstIndex(of: id) else { return }
        let target = index + offset
        guard currentIDs.indices.contains(target), target != index else { return }
        var next = currentIDs
        let moved = next.remove(at: index)
        next.insert(moved, at: target)
        // Keep any previously ordered IDs not currently shown (e.g. other sections or absent rows) at the end.
        for extra in preferences.quotaRingOrder where !next.contains(extra) {
            next.append(extra)
        }
        preferences.quotaRingOrder = next
    }

    public func setCustomOrder(_ order: [String]) {
        var seen: Set<String> = []
        preferences.quotaRingOrder = order.filter { seen.insert($0).inserted }
    }

    public func resetOrder() {
        preferences.quotaRingOrder = []
    }

    @discardableResult
    public func resetDefaults(restoreVisibility: Bool = true) -> Bool {
        preferences.quotaRingOrder = []
        guard restoreVisibility else {
            saveError = nil
            return true
        }
        if let ringURL = ringVisibilityURL, !ringVisibilityOverrides.isEmpty {
            guard persistRingVisibility([:], to: ringURL) else { return false }
        }
        if let hiddenURL = hiddenSourcesURL, !legacyHidden.isEmpty {
            guard persistHiddenSources(hidden: [], quotaOff: quotaOff, to: hiddenURL) else { return false }
        }
        ringVisibilityOverrides = [:]
        legacyHidden = []
        hidden = []
        saveError = nil
        return true
    }

    // MARK: - Persistence

    private struct HiddenSourcesPayload: Codable {
        var hidden: [String]
        var quotaOff: [String]
    }

    private struct RingVisibilityPayload: Codable {
        var shown: [String: Bool]
        var version: Int
    }

    public enum SaveError: LocalizedError, Sendable, Equatable {
        case symlinkRejected
        case notRegularFile
        case parentNotDirectory
        case ioError(Int32)
        case writeFailed(String)

        public var errorDescription: String? {
            switch self {
            case .symlinkRejected:
                "无法保存圆环配置：目标路径是符号链接，已拒绝覆盖。"
            case .notRegularFile:
                "无法保存圆环配置：目标路径不是普通文件。"
            case .parentNotDirectory:
                "无法保存圆环配置：配置目录不可用。"
            case .ioError(let code):
                "无法保存圆环配置：\(String(cString: strerror(code)))。"
            case .writeFailed(let detail):
                "无法保存圆环配置：\(detail)"
            }
        }
    }

    private static func effectiveHidden(overrides: [String: Bool], legacyHidden: Set<String>) -> Set<String> {
        var result = legacyHidden
        for (id, shown) in overrides {
            if shown {
                result.remove(id)
            } else {
                result.insert(id)
            }
        }
        return result
    }

    private static func loadRingVisibility(from url: URL) -> [String: Bool] {
        guard let data = try? Data(contentsOf: url),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let version = object["version"] as? Int, version == Self.ringVisibilityVersion,
              let shown = object["shown"] as? [String: Any] else {
            return [:]
        }
        var result: [String: Bool] = [:]
        for (key, value) in shown where !key.isEmpty {
            if let number = value as? NSNumber, CFGetTypeID(number) == CFBooleanGetTypeID() {
                result[key] = number.boolValue
            }
        }
        return result
    }

    private func persistRingVisibility(_ overrides: [String: Bool], to url: URL) -> Bool {
        let payload = RingVisibilityPayload(shown: overrides, version: Self.ringVisibilityVersion)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        do {
            var data = try encoder.encode(payload)
            data.append(0x0A)
            try Self.writeAtomically(data, to: url, tempPrefix: ".ring-visibility-")
            return true
        } catch {
            saveError = error.localizedDescription
            return false
        }
    }

    private func persistHiddenSources(hidden nextHidden: Set<String>, quotaOff nextQuotaOff: Set<String>,
                                      to url: URL) -> Bool {
        let payload = HiddenSourcesPayload(hidden: nextHidden.sorted(), quotaOff: nextQuotaOff.sorted())
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        do {
            var data = try encoder.encode(payload)
            data.append(0x0A)
            try Self.writeAtomically(data, to: url, tempPrefix: ".hidden-sources-")
            return true
        } catch {
            saveError = error.localizedDescription
            return false
        }
    }

    /// Atomically writes `data` to `url` using a `0600` temp file with `O_NOFOLLOW`,
    /// refusing to follow or overwrite a symlink target.
    private static func writeAtomically(_ data: Data, to url: URL, tempPrefix: String) throws {
        let parent = url.deletingLastPathComponent()
        let targetPath = url.path

        try verifyTargetPath(targetPath)

        var parentInfo = Darwin.stat()
        if lstat(parent.path, &parentInfo) == 0 {
            let parentType = mode_t(parentInfo.st_mode) & S_IFMT
            if parentType == S_IFLNK { throw SaveError.symlinkRejected }
            if parentType != S_IFDIR { throw SaveError.parentNotDirectory }
        } else if errno == ENOENT {
            do {
                try FileManager.default.createDirectory(at: parent, withIntermediateDirectories: true,
                                                        attributes: [.posixPermissions: 0o700])
            } catch {
                throw SaveError.writeFailed(error.localizedDescription)
            }
        } else {
            throw SaveError.ioError(errno)
        }

        let tempURL = parent.appendingPathComponent("\(tempPrefix)\(UUID().uuidString).tmp")
        let fd = open(tempURL.path, O_WRONLY | O_CREAT | O_EXCL | O_NOFOLLOW, mode_t(0o600))
        guard fd >= 0 else {
            throw SaveError.ioError(errno)
        }
        var closed = false
        var renamed = false
        defer {
            if !closed { close(fd) }
            if !renamed { unlink(tempURL.path) }
        }
        guard fchmod(fd, mode_t(0o600)) == 0 else {
            throw SaveError.ioError(errno)
        }
        do {
            let handle = FileHandle(fileDescriptor: fd, closeOnDealloc: false)
            try handle.write(contentsOf: data)
            try handle.synchronize()
        } catch {
            throw SaveError.writeFailed(error.localizedDescription)
        }
        guard close(fd) == 0 else {
            closed = true
            throw SaveError.ioError(errno)
        }
        closed = true

        try verifyTargetPath(targetPath)

        guard rename(tempURL.path, targetPath) == 0 else {
            throw SaveError.ioError(errno)
        }
        renamed = true
    }

    private static func verifyTargetPath(_ path: String) throws {
        var info = Darwin.stat()
        if lstat(path, &info) == 0 {
            let fileType = mode_t(info.st_mode) & S_IFMT
            if fileType == S_IFLNK { throw SaveError.symlinkRejected }
            if fileType != S_IFREG { throw SaveError.notRegularFile }
        } else if errno != ENOENT {
            throw SaveError.ioError(errno)
        }
    }
}
