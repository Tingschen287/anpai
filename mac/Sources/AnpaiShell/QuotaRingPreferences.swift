import Darwin
import Foundation
import LiangCore
import LiangUI
import Observation

/// Manages quota ring visibility, official-quota opt-out (shared with Liang's
/// `hidden-sources.json`), and personal ring display ordering (stored in `ShellPreferences`).
@MainActor
@Observable
public final class QuotaRingPreferences {
    public static let companyID = HiddenSources.companyGroup
    public static var defaultHiddenSourcesURL: URL { HiddenSources.defaultURL }

    public private(set) var hidden: Set<String>
    public private(set) var quotaOff: Set<String>
    public private(set) var saveError: String?

    public let preferences: ShellPreferences
    public let hiddenSourcesURL: URL?

    public init(preferences: ShellPreferences, hiddenSourcesURL: URL? = HiddenSources.defaultURL) {
        self.preferences = preferences
        self.hiddenSourcesURL = hiddenSourcesURL
        if let url = hiddenSourcesURL {
            let loaded = HiddenSources.load(from: url)
            self.hidden = loaded.hidden
            self.quotaOff = loaded.quotaOff
        } else {
            self.hidden = []
            self.quotaOff = []
        }
    }

    /// Sources that only read local logs and have no official quota query of their own.
    public static func isUsageOnlySource(_ id: String) -> Bool {
        QuotaModel.usageOnly.contains(id) || id == QuotaModel.minimaxId
    }

    public func isHidden(_ id: String) -> Bool {
        hidden.contains(id)
    }

    public func isQuotaOff(_ id: String) -> Bool {
        quotaOff.contains(id)
    }

    public var hasCustomOrder: Bool {
        !preferences.quotaRingOrder.isEmpty
    }

    /// Reloads `hidden` and `quotaOff` from disk if a file URL is configured.
    public func reload() {
        guard let url = hiddenSourcesURL else { return }
        let loaded = HiddenSources.load(from: url)
        hidden = loaded.hidden
        quotaOff = loaded.quotaOff
        saveError = nil
    }

    @discardableResult
    public func setHidden(_ id: String, _ isHidden: Bool) -> Bool {
        var next = hidden
        if isHidden { next.insert(id) } else { next.remove(id) }
        return persist(hidden: next, quotaOff: quotaOff)
    }

    @discardableResult
    public func setQuotaOff(_ id: String, _ isOff: Bool) -> Bool {
        guard !Self.isUsageOnlySource(id) else { return false }
        var next = quotaOff
        if isOff { next.insert(id) } else { next.remove(id) }
        return persist(hidden: hidden, quotaOff: next)
    }

    /// Filters out hidden rows and orders visible personal rows by `preferences.quotaRingOrder`,
    /// appending any sources absent from the saved order in their original relative order.
    public func orderedPersonal(_ rows: [QuotaRow]) -> [QuotaRow] {
        let visible = rows.filter { !hidden.contains($0.id) }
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

    /// Returns the ordered list of personal source IDs to present in settings:
    /// all standard personal sources (`QuotaModel.personal`), plus any present extra rows
    /// (such as `minimax-code`) or previously configured `minimax-code`.
    public func personalSourceIDs(presentRows: [QuotaRow] = []) -> [String] {
        var baseline = QuotaModel.personal
        for row in presentRows where !baseline.contains(row.id) && row.id != Self.companyID {
            baseline.append(row.id)
        }
        let minimax = QuotaModel.minimaxId
        if !baseline.contains(minimax),
           hidden.contains(minimax) || quotaOff.contains(minimax) || preferences.quotaRingOrder.contains(minimax) {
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
        // Keep any previously ordered IDs not currently shown (e.g. minimax-code when absent) at the end.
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
        guard restoreVisibility, !hidden.isEmpty else {
            saveError = nil
            return true
        }
        return persist(hidden: [], quotaOff: quotaOff)
    }

    // MARK: - Persistence

    private struct HiddenSourcesPayload: Codable {
        var hidden: [String]
        var quotaOff: [String]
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

    private func persist(hidden nextHidden: Set<String>, quotaOff nextQuotaOff: Set<String>) -> Bool {
        guard let url = hiddenSourcesURL else {
            hidden = nextHidden
            quotaOff = nextQuotaOff
            saveError = nil
            return true
        }

        let payload = HiddenSourcesPayload(hidden: nextHidden.sorted(), quotaOff: nextQuotaOff.sorted())
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        do {
            var data = try encoder.encode(payload)
            data.append(0x0A)
            try Self.writeAtomically(data, to: url)
            hidden = nextHidden
            quotaOff = nextQuotaOff
            saveError = nil
            return true
        } catch {
            saveError = error.localizedDescription
            return false
        }
    }

    /// Atomically writes `data` to `url` using a `0600` temp file with `O_NOFOLLOW`,
    /// refusing to follow or overwrite a symlink target.
    private static func writeAtomically(_ data: Data, to url: URL) throws {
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

        let tempURL = parent.appendingPathComponent(".hidden-sources-\(UUID().uuidString).tmp")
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
