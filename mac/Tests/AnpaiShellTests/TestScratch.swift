import Darwin
import Foundation

/// Synthetic test fixtures may opt into an owned, symlink-free temporary root.
enum TestScratch {
    enum RootError: Error { case invalid }

    private static func ownedDirectory(_ url: URL) throws {
        let fm = FileManager.default
        var directory: ObjCBool = false
        guard fm.fileExists(atPath: url.path, isDirectory: &directory), directory.boolValue,
              url.standardizedFileURL.path == url.resolvingSymlinksInPath().standardizedFileURL.path else {
            throw RootError.invalid
        }
        let attributes = try fm.attributesOfItem(atPath: url.path)
        guard let owner = attributes[.ownerAccountID] as? NSNumber,
              let mode = attributes[.posixPermissions] as? NSNumber,
              owner.uint32Value == getuid(), mode.uint16Value & 0o022 == 0 else {
            throw RootError.invalid
        }
    }

    static func validated(_ raw: String, accountHome: String) throws -> URL {
        guard raw.hasPrefix("/"), !raw.split(separator: "/").contains(".."),
              accountHome.hasPrefix("/") else { throw RootError.invalid }
        let home = URL(fileURLWithPath: accountHome, isDirectory: true).standardizedFileURL
        guard home.path == home.resolvingSymlinksInPath().standardizedFileURL.path else {
            throw RootError.invalid
        }
        let anchor = home.appendingPathComponent("ai/tmp", isDirectory: true).standardizedFileURL
        let root = URL(fileURLWithPath: raw, isDirectory: true).standardizedFileURL
        guard root.path.hasPrefix(anchor.path + "/") else { throw RootError.invalid }
        try ownedDirectory(anchor)
        var cursor = anchor
        for part in root.path.dropFirst(anchor.path.count + 1).split(separator: "/") {
            cursor.appendPathComponent(String(part), isDirectory: true)
            try ownedDirectory(cursor)
        }
        return root
    }

    static func directory(fallback: URL, preferred: URL? = nil) throws -> URL {
        guard let raw = ProcessInfo.processInfo.environment["ANPAI_TEST_TMP_ROOT"] else {
            return preferred ?? fallback
        }
        guard let account = getpwuid(getuid()), let homePath = account.pointee.pw_dir else {
            throw RootError.invalid
        }
        let root = try validated(raw, accountHome: String(cString: homePath))
        return try preferred.map { try validatedPreferred($0, inside: root) } ?? root
    }

    static func validatedPreferred(_ preferred: URL, inside root: URL) throws -> URL {
        let candidate = preferred.standardizedFileURL
        guard candidate.path == root.path || candidate.path.hasPrefix(root.path + "/") else {
            throw RootError.invalid
        }
        try ownedDirectory(root)
        var cursor = root
        let relative = candidate.path.dropFirst(root.path.count)
        for part in relative.split(separator: "/") {
            cursor.appendPathComponent(String(part), isDirectory: true)
            try ownedDirectory(cursor)
        }
        return candidate
    }
}
