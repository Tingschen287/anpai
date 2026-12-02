import Foundation
import Observation

@MainActor
@Observable
public final class WorkspaceSettingsModel {
    public struct Diagnostics: Codable, Equatable, Sendable {
        public let health: AnpaiAPI.WorkspaceHealth?
        public let distribution: AnpaiAPI.Check?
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
