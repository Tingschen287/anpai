import Foundation
import Observation

@MainActor
@Observable
public final class WorkspaceWizardModel {
    public enum Mode: String, Codable, CaseIterable, Sendable {
        case create, mount, disabled

        var title: String {
            switch self {
            case .create: "新建完整工作空间"
            case .mount: "接入已有目录"
            case .disabled: "只设工作目录"
            }
        }

        var explanation: String {
            switch self {
            case .create: "自动建好项目、资料和日常文件夹。"
            case .mount: "只读取检查，保留原文件。"
            case .disabled: "建好工作目录和员工说明文件，就可以开始用。"
            }
        }

        var confirmTitle: String {
            switch self {
            case .create: "新建工作空间"
            case .mount: "接入这个目录"
            case .disabled: "完成设置"
            }
        }

        var selectionTitle: String {
            switch self {
            case .create: "完整工作空间"
            case .mount: "已接入"
            case .disabled: "仅工作目录"
            }
        }

        var needsWorkFiles: Bool { self != .mount }
    }

    public struct Selection: Codable, Equatable, Sendable {
        public let id: String
        public let mode: Mode
        public let path: String
    }

    public struct Failure: Error, Equatable, Sendable {
        public let code: String

        var message: String {
            switch code {
            case "permission_denied": "没有权限使用这个目录，请另选位置。"
            case "path_conflict": "同名文件已存在，或目录已有内容。请另选位置，或接入已有目录。"
            case "path_not_found": "这个目录找不到了，请检查位置或另选目录。"
            case "timeout": "还没确认设置完成，可以再试一次。"
            case "service_unavailable": "连不上本机服务，请稍后再试。"
            default: "出了点问题，暂时没法判断原因。"
            }
        }
    }

    private struct Pending {
        let mode: Mode
        let path: String
        let studio: String
        let brief: String
        let key: String
    }

    private static let selectionKey = "workspaceWizard.selection.v1"
    private static let deferredKey = "workspaceWizard.deferred.v1"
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
    public func presentIfNeeded(fromSettings: Bool = false) async -> Bool {
        guard fromSettings || (!cancelled && preferences?.bool(forKey: Self.deferredKey) != true) else { return false }
        if selection == nil { restoreSelection() }
        presented = selection == nil
        if presented { cancelled = false }
        return presented
    }

    var canConfirm: Bool {
        !confirming && !path.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
            && (!mode.needsWorkFiles
                || [studio, brief].allSatisfy { !$0.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty })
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
        guard selection == nil, canConfirm, !cancelled else { return }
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

    // Only the explicit “暂不设置” action survives a restart. Ordinary cancellation is retryable.
    func deferSetup() {
        guard !confirming, selection == nil else { return }
        preferences?.set(true, forKey: Self.deferredKey)
        cancel()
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
