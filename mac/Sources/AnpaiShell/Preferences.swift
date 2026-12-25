import AppKit
import Foundation
import Observation

public struct ShellRoute: Codable, Equatable, Sendable {
    public enum Section: String, Codable, Sendable { case conversation, staff }
    public var section: Section
    public var leadID: String
    public var workerID: String?
    public var nodeID: String?

    public init(section: Section = .conversation, leadID: String = "main", workerID: String? = nil, nodeID: String? = nil) {
        self.section = section
        self.leadID = leadID
        self.workerID = workerID
        self.nodeID = nodeID
    }

    fileprivate var restoredForConversation: ShellRoute {
        guard section == .staff else { return self }
        return ShellRoute(leadID: leadID)
    }
}

@MainActor
@Observable
public final class ShellPreferences {
    public var accent: AccentTheme { didSet { saveText(accent.rawValue, "accent") } }
    public var appearance: AppearancePreference { didSet { saveText(appearance.rawValue, "appearance") } }
    public var logo: LogoPreference { didSet { saveText(logo.rawValue, "logo") } }
    public var customLogoPath: String? { didSet { saveText(customLogoPath, "customLogoPath") } }
    public var route: ShellRoute { didSet { saveCodable(route, "route") } }
    public var contextVisible: Bool? { didSet { saveFlag(contextVisible, "contextVisible") } }
    public var quotaNumbers: Bool { didSet { saveFlag(quotaNumbers, "quotaNumbers") } }
    public var quotaRingOrder: [String] { didSet { saveStrings(quotaRingOrder, "quotaRingOrder") } }
    /// Where an uploaded logo is copied. The app uses its support folder.
    /// Tests point this at a temporary directory.
    public var logoDirectory: URL?

    private let defaults: UserDefaults?

    /// Pass nil for an in-memory-only session, such as offline screenshots.
    public init(defaults: UserDefaults? = .standard) {
        self.defaults = defaults
        accent = defaults.flatMap { Self.value(AccentTheme.self, for: "accent", in: $0) } ?? .neutral
        appearance = defaults.flatMap { Self.value(AppearancePreference.self, for: "appearance", in: $0) } ?? .light
        logo = defaults.flatMap { Self.value(LogoPreference.self, for: "logo", in: $0) } ?? .a4
        customLogoPath = defaults?.string(forKey: "customLogoPath")
        let saved = defaults.flatMap { Self.codable(ShellRoute.self, for: "route", in: $0) } ?? ShellRoute()
        route = saved.restoredForConversation
        contextVisible = defaults?.object(forKey: "contextVisible") as? Bool
        quotaNumbers = defaults?.bool(forKey: "quotaNumbers") ?? false
        quotaRingOrder = defaults?.stringArray(forKey: "quotaRingOrder") ?? []
        if route != saved { saveCodable(route, "route") }
    }

    public func remember(_ route: ShellRoute) { self.route = route }

    public func importLogo(from source: URL) throws {
        let data = try Data(contentsOf: source)
        guard NSImage(data: data) != nil else { throw LogoImportError.invalidImage }
        let folder = logoDirectory ?? FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
            .appendingPathComponent("Anpai", isDirectory: true)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
        let target = folder.appendingPathComponent("owner-logo.png")
        guard let image = NSImage(data: data), let tiff = image.tiffRepresentation,
              let bitmap = NSBitmapImageRep(data: tiff), let png = bitmap.representation(using: .png, properties: [:]) else {
            throw LogoImportError.invalidImage
        }
        try png.write(to: target, options: .atomic)
        customLogoPath = target.path
        logo = .custom
    }

    public enum LogoImportError: Error { case invalidImage }

    private nonisolated static func value<T: RawRepresentable>(_ type: T.Type, for key: String, in defaults: UserDefaults) -> T? where T.RawValue == String {
        defaults.string(forKey: key).flatMap(T.init(rawValue:))
    }

    private nonisolated static func codable<T: Decodable>(_ type: T.Type, for key: String, in defaults: UserDefaults) -> T? {
        defaults.data(forKey: key).flatMap { try? JSONDecoder().decode(T.self, from: $0) }
    }

    private func saveText(_ value: String?, _ key: String) { defaults?.set(value, forKey: key) }
    private func saveFlag(_ value: Bool?, _ key: String) { defaults?.set(value, forKey: key) }
    private func saveStrings(_ value: [String], _ key: String) {
        if value.isEmpty {
            defaults?.removeObject(forKey: key)
        } else {
            defaults?.set(value, forKey: key)
        }
    }
    private func saveCodable<T: Encodable>(_ value: T, _ key: String) {
        defaults?.set(try? JSONEncoder().encode(value), forKey: key)
    }
}
