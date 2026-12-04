import Foundation

extension AnpaiAPI {
    public struct WorkspaceInitialization: Codable, Sendable, Equatable {
        public let id: String
    }

    public struct WorkspaceHealth: Codable, Sendable, Equatable {
        public struct Issue: Codable, Sendable, Equatable {
            public let code: String
            public let path: String
        }

        public let id: String
        public let passed: Bool
        public let issues: [Issue]
        public let default_project: String?
    }
}

public struct WorkspaceActionError: Error, Equatable {
    public let id: String
    public let status: String
    public let code: String
}

extension APIClient {
    public func initializeWorkspace(path: String, studio: String, brief: String, enabled: Bool, key: String)
        async throws -> AnpaiAPI.WorkspaceInitialization {
        try await workspaceAction("initialize", arguments: [
            "path": .string(path), "studio": .string(studio), "brief": .string(brief), "enabled": .bool(enabled)
        ], key: key, as: AnpaiAPI.WorkspaceInitialization.self)
    }

    public func mountWorkspace(path: String, key: String) async throws -> AnpaiAPI.WorkspaceHealth {
        try await workspaceAction("mount", arguments: ["path": .string(path)], key: key,
                                  as: AnpaiAPI.WorkspaceHealth.self)
    }

    public func checkWorkspace(path: String, key: String) async throws -> AnpaiAPI.WorkspaceHealth {
        try await workspaceAction("check", arguments: ["path": .string(path)], key: key,
                                  as: AnpaiAPI.WorkspaceHealth.self)
    }

    public func workspaceHealth() async throws -> AnpaiAPI.WorkspaceHealth {
        try await get(["v1", "workspace", "check"], as: AnpaiAPI.WorkspaceHealth.self)
    }

    public func distributionCheck() async throws -> AnpaiAPI.Check {
        try await get(["v1", "distribution", "check"], as: AnpaiAPI.Check.self)
    }

    private func workspaceAction<Result: Decodable>(
        _ name: String, arguments: [String: AnpaiAPI.JSONValue], key: String, as: Result.Type
    ) async throws -> Result {
        let target = AnpaiAPI.ActionTarget(kind: "plugin", plugin_id: "workspace")
        let input = AnpaiAPI.ActionInput(target: target, action: name, arguments: arguments)
        try Task.checkCancellation()
        var action = try await write(["v1", "plugins", "workspace", "actions", name],
                                     body: input, key: key, as: AnpaiAPI.Action.self)
        let id = action.id
        let clock = ContinuousClock()
        let deadline = clock.now + .seconds(15)
        while true {
            try Task.checkCancellation()
            guard !id.isEmpty, action.id == id, action.target == target, action.action == name,
                  action.effect == "local", !action.shadow else { throw APIClientError.invalidResponse }
            switch action.status {
            case "queued", "running":
                guard clock.now < deadline else {
                    throw WorkspaceActionError(id: id, status: action.status, code: "timeout")
                }
                // Read the recorded invocation only. The caller retains the same key for a retry.
                try await Task.sleep(for: .milliseconds(200))
                action = try await get(["v1", "actions", id], as: AnpaiAPI.Action.self)
            case "succeeded":
                guard action.executed, let ref = action.output_ref else { throw APIClientError.invalidResponse }
                let data = try await workspaceReceipt(ref)
                return try JSONDecoder().decode(Result.self, from: data)
            case "failed":
                var code = action.status
                if action.executed, let ref = action.output_ref {
                    let data = try await workspaceReceipt(ref)
                    if let failure = try? JSONDecoder().decode(WorkspaceReceiptFailure.self, from: data),
                       !failure.error.code.isEmpty {
                        code = failure.error.code
                    }
                }
                throw WorkspaceActionError(id: id, status: action.status, code: code)
            default:
                throw WorkspaceActionError(id: id, status: action.status, code: action.status)
            }
        }
    }

    private struct WorkspaceReceiptFailure: Decodable {
        struct Detail: Decodable { let code: String }
        let error: Detail
    }

    private func workspaceReceipt(_ ref: AnpaiAPI.Ref) async throws -> Data {
        let content = try await get(["v1", "content", ref.sha256], as: AnpaiAPI.Content.self)
        guard content.body_ref == ref, content.media_type == "text/plain" else {
            throw APIClientError.invalidResponse
        }
        return Data(content.text.utf8)
    }
}
