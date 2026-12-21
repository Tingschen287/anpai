import Foundation
import Observation

@MainActor
@Observable
public final class WorkspaceSettingsModel {
    public struct Diagnostics: Codable, Equatable, Sendable {
        public let health: AnpaiAPI.WorkspaceHealth?
        public let distribution: AnpaiAPI.Check?
    }

    static func issueExplanation(_ code: String) -> String {
        switch code {
        case "root_extra": "顶层有额外的文件或文件夹"
        case "frontmatter_invalid": "文件开头的说明格式有问题"
        case "number_conflict": "编号重复"
        case "chain_hash": "项目记录不完整或校验失败"
        case "symlink_escape": "链接指向工作空间之外"
        case "symlink_broken": "链接指向的位置无法读取"
        default: "这里出了点问题，暂时没法判断原因"
        }
    }

    private let client: APIClient
    private var currentReload: UUID?
    public private(set) var diagnostics = Diagnostics(health: nil, distribution: nil)
    private(set) var healthFailed = false
    private(set) var distributionFailed = false
    var loading: Bool { currentReload != nil }

    public init(client: APIClient) {
        self.client = client
    }

    static func local() -> WorkspaceSettingsModel {
        let configuration = LocalServiceConfiguration(resources: Bundle.main.resourceURL ?? Bundle.main.bundleURL)
        let client = try! APIClient(baseURL: configuration.endpoint, tokenFile: configuration.tokenFile)
        return WorkspaceSettingsModel(client: client)
    }

    public func reload() async throws {
        let request = UUID()
        currentReload = request
        defer { if currentReload == request { currentReload = nil } }

        async let health = Self.read { [client] in try await Self.workspaceHealth(client) }
        async let distribution = Self.read { [client] in try await client.distributionCheck() }
        let (healthResult, distributionResult) = await (health, distribution)
        try Task.checkCancellation()
        guard currentReload == request else { return }

        diagnostics = Diagnostics(health: try? healthResult.get(), distribution: try? distributionResult.get())
        healthFailed = Self.failed(healthResult)
        distributionFailed = Self.failed(distributionResult)
        _ = try healthResult.get()
        _ = try distributionResult.get()
    }

    private nonisolated static func workspaceHealth(_ client: APIClient) async throws -> AnpaiAPI.WorkspaceHealth? {
        do {
            return try await client.workspaceHealth()
        } catch APIClientError.remote(status: 404, code: "NOT_FOUND") {
            return nil
        }
    }

    private nonisolated static func read<Value: Sendable>(
        _ load: @Sendable () async throws -> Value
    ) async -> Result<Value, any Error> {
        do {
            return .success(try await load())
        } catch {
            return .failure(error)
        }
    }

    private static func failed<Value>(_ result: Result<Value, any Error>) -> Bool {
        if case .failure = result { return true }
        return false
    }
}
