import Foundation
import Observation

@MainActor
@Observable
public final class WorkspaceWizardModel {
    public enum Mode: String, Codable, CaseIterable, Sendable {
        case create, mount, disabled
    }

    public struct Selection: Codable, Equatable, Sendable {
        public let id: String
        public let mode: Mode
        public let path: String
    }

    public struct Failure: Error, Equatable, Sendable {
        public let code: String
    }

    private struct Pending {
        let mode: Mode
        let path: String
        let studio: String
        let brief: String
        let key: String
    }

    private static let selectionKey = "workspaceWizard.selection.v1"
    private let client: APIClient
    private let preferences: UserDefaults?
    private var pending: Pending?
    private var cancelled = false

    public private(set) var selection: Selection?
    public private(set) var health: AnpaiAPI.WorkspaceHealth?
    public private(set) var failure: Failure?
    public private(set) var presented = false
    public private(set) var confirming = false
    public private(set) var mode = Mode.create
    public private(set) var path = ""
    public private(set) var studio = "studio"
    public private(set) var brief = "studio/brief.md"

    public init(client: APIClient, preferences: UserDefaults?) {
        self.client = client
        self.preferences = preferences
        path = FileManager.default.homeDirectoryForCurrentUser.appendingPathComponent("ai").path
        restoreSelection()
    }

    private func restoreSelection() {
        guard let data = preferences?.data(forKey: Self.selectionKey),
              let saved = try? JSONDecoder().decode(Selection.self, from: data) else { return }
        selection = saved
        mode = saved.mode
        path = saved.path
    }

    static func local() -> WorkspaceWizardModel {
        let environment = ProcessInfo.processInfo.environment
        let rendering = ["ANPAI_RENDER", "ANPAI_RENDER_QUOTA", "ANPAI_RENDER_LIVE"]
            .contains(where: { environment[$0] != nil })
        let configuration = LocalServiceConfiguration(resources: Bundle.main.resourceURL ?? Bundle.main.bundleURL)
        let client = try! APIClient(baseURL: configuration.endpoint, tokenFile: configuration.tokenFile)
        return WorkspaceWizardModel(client: client, preferences: rendering ? nil : .standard)
    }

    @discardableResult
    public func presentIfNeeded() async -> Bool {
        if selection == nil { restoreSelection() }
        presented = selection == nil
        if presented { cancelled = false }
        return presented
    }

    public func select(_ mode: Mode, path: String, studio: String, brief: String) {
        guard !confirming, selection == nil else { return }
        cancelled = false
        guard self.mode != mode || self.path != path || self.studio != studio || self.brief != brief else { return }
        self.mode = mode
        self.path = path
        self.studio = studio
        self.brief = brief
        pending = nil
        failure = nil
        health = nil
    }

    public func confirm() async {
        guard selection == nil, !confirming, !cancelled else { return }
        let request = pending ?? Pending(mode: mode, path: path, studio: studio, brief: brief,
                                         key: UUID().uuidString)
        pending = request
        confirming = true
        failure = nil
        defer { confirming = false }
        do {
            let id: String
            switch request.mode {
            case .create:
                id = try await client.initializeWorkspace(path: request.path, studio: request.studio,
                                                          brief: request.brief, enabled: true, key: request.key).id
            case .mount:
                let report = try await client.mountWorkspace(path: request.path, key: request.key)
                health = report
                id = report.id
            case .disabled:
                id = try await client.initializeWorkspace(path: request.path, studio: request.studio,
                                                          brief: request.brief, enabled: false, key: request.key).id
            }
            let selected = Selection(id: id, mode: request.mode, path: request.path)
            if let preferences {
                try preferences.set(JSONEncoder().encode(selected), forKey: Self.selectionKey)
            }
            selection = selected
            pending = nil
            presented = false
        } catch {
            let code = Self.code(error)
            failure = Failure(code: code)
            // A path fix can make the same request succeed after a recorded rejection.
            if ["permission_denied", "path_conflict", "path_not_found"].contains(code) {
                pending = nil
            }
        }
    }

    public func cancel() {
        presented = false
        guard !confirming, selection == nil else { return }
        cancelled = true
        pending = nil
        failure = nil
        health = nil
    }

    private static func code(_ error: any Error) -> String {
        if let error = error as? WorkspaceActionError { return error.code }
        if let error = error as? APIClientError, case .remote(_, let code) = error { return code }
        if error is CancellationError { return "cancelled" }
        return "service_unavailable"
    }
}
