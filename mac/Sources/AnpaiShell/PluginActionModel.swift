import Foundation
import Observation

/// A right-column button is identified by its panel and its panel-local ID.
struct PanelActionKey: Hashable, Sendable {
    let pluginID: String
    let panelID: String
    let buttonID: String
    let contextID: String?

    init(pluginID: String, panelID: String, buttonID: String, contextID: String? = nil) {
        self.pluginID = pluginID
        self.panelID = panelID
        self.buttonID = buttonID
        self.contextID = contextID
    }
}

/// One submit to the service action endpoint. Arguments are routing values
/// (project, node, attempt), never display text from a panel.
struct PanelActionRequest: Equatable, Sendable {
    let key: PanelActionKey
    let pluginID: String
    let action: String
    let arguments: [String: AnpaiAPI.JSONValue]

    static func button(pluginID: String, panelID: String,
                       button: PluginPanel.ActionButton) -> PanelActionRequest {
        PanelActionRequest(key: PanelActionKey(pluginID: pluginID, panelID: panelID, buttonID: button.id),
                           pluginID: pluginID, action: button.action, arguments: [:])
    }

    /// Graph rerun is an ordinary registered plugin action. The service gate
    /// decides whether it is a legal local call; the client only states the
    /// selection it shows.
    static func rerun(projectID: String, nodeID: String, expectedAttempt: Int) -> PanelActionRequest {
        PanelActionRequest(
            key: PanelActionKey(pluginID: "graph", panelID: "directory", buttonID: "rerun:" + nodeID,
                                contextID: projectID),
            pluginID: "graph", action: "rerun_node",
            arguments: ["project": .string(projectID), "node": .string(nodeID),
                        "expected_status": .string("rework"),
                        "expected_attempt": .integer(expectedAttempt)])
    }

    var path: [String] { ["v1", "plugins", pluginID, "actions", action] }
    /// The request as recorded by the transport.
    var route: String { "/" + path.joined(separator: "/") }
}

/// A decoded action response, reduced to display text. Every service string
/// passes the one safe display exit; identifiers stay in the request only.
struct PanelActionResult: Equatable, Sendable {
    let actionID: String
    let effect: String
    let outcome: String
    let status: String
    let shadow: Bool
    let executed: Bool
    let outputPath: String?

    /// The service must never report an external action as executed. A response
    /// that does is not a success, whatever its status says.
    var isCoherent: Bool {
        ["local", "external"].contains(effect) && (!shadow || !executed)
            && (effect != "external" || shadow)
    }

    init(_ action: AnpaiAPI.Action) {
        actionID = action.id
        effect = PanelDisplayText.display(action.effect)
        outcome = PanelDisplayText.display(action.outcome)
        status = PanelDisplayText.display(action.status)
        shadow = action.shadow
        executed = action.executed
        outputPath = action.output_ref.map { PanelDisplayText.display($0.path) }
    }

    var message: String {
        let text: String
        if !isCoherent {
            text = "服务返回不一致：影子动作报告已执行"
        } else if status == "denied" || outcome == "deny" {
            text = "服务拒绝 · \(status)"
        } else if status == "awaiting_decision" || outcome == "decision" {
            text = "等待决定 · \(status)"
        } else if status == "unknown" {
            text = "待核对（结果未知） · \(status)"
        } else if status == "failed" {
            text = "执行失败 · \(status)"
        } else if status == "running" {
            text = "执行中 · \(status)"
        } else if status == "succeeded" && executed {
            text = "已执行 · \(status)"
        } else if status == "shadowed" && shadow {
            text = "草稿（未外发） · \(status)"
        } else {
            text = "未执行 · \(status)"
        }
        return PanelDisplayText.display(text)
    }
}

struct PanelActionFailure: Equatable, Sendable {
    let message: String
    let isDefiniteNotStarted: Bool
    let isRerunUnconfirmed: Bool

    /// Service refusals keep their status and code so an operator can tell a
    /// stale attempt (409) from a missing action (404) or a lost grant (403).
    init(_ error: any Error) {
        if case APIClientError.remote(let status, let code) = error {
            isDefiniteNotStarted = status == 409 && code == "GRAPH_RERUN_NOT_STARTED"
            isRerunUnconfirmed = status == 409 && code == "GRAPH_RERUN_UNCONFIRMED"
        } else {
            isDefiniteNotStarted = false
            isRerunUnconfirmed = false
        }
        let text: String
        switch error {
        case APIClientError.remote(status: 409, code: "GRAPH_RERUN_UNCONFIRMED"):
            text = "待核对（结果未知）"
        case APIClientError.remote(status: 409, code: "GRAPH_RERUN_NOT_STARTED"):
            text = "未开工，可以重新运行"
        case APIClientError.remote(let status, let code):
            text = "服务拒绝 · HTTP \(status) · \(PanelDisplayText.display(code))"
        case APIClientError.invalidResponse:
            text = "动作响应无效"
        case APIClientError.invalidRequest:
            text = "动作请求无效"
        case APIClientError.invalidEndpoint, APIClientError.insecureToken:
            text = "本地服务不可用"
        default:
            text = "动作请求失败"
        }
        message = PanelDisplayText.display(text)
    }
}

enum PanelActionPhase: Equatable, Sendable {
    case idle
    case running
    case succeeded(PanelActionResult)
    case failed(PanelActionFailure)
}

/// The only writer for panel buttons. A click keeps one idempotency key until
/// it finishes, so a repeated press or an explicit retry can never start a
/// second submit for the same button while one is in flight.
@MainActor @Observable
final class PanelActionStore {
    private let client: APIClient
    private(set) var phases: [PanelActionKey: PanelActionPhase] = [:]
    private var inFlight: Set<PanelActionKey> = []
    private var clickKeys: [PanelActionKey: (request: PanelActionRequest, key: String)] = [:]

    init(client: APIClient) { self.client = client }

    static func local() -> PanelActionStore {
        let configuration = LocalServiceConfiguration(resources: Bundle.main.resourceURL ?? Bundle.main.bundleURL)
        return PanelActionStore(client: try! APIClient(baseURL: configuration.endpoint,
                                                       tokenFile: configuration.tokenFile))
    }

    func phase(_ key: PanelActionKey) -> PanelActionPhase { phases[key] ?? .idle }

    /// A result belongs to the exact click that produced it. When a panel
    /// update changes the action, its arguments or the Graph attempt, the old
    /// outcome is no longer shown: the user has not clicked the new action yet.
    func phase(for request: PanelActionRequest) -> PanelActionPhase {
        // Read the observable phase first: a view that only shows the idle
        // state must still redraw when a click starts or settles.
        let phase = phases[request.key] ?? .idle
        guard clickKeys[request.key]?.request == request else { return .idle }
        return phase
    }

    /// Keep the original click available when Graph refresh reveals that its
    /// new attempt is already running. A later attempt is a different request.
    func pendingRerun(projectID: String, nodeID: String, status: String,
                      latestAttempt: Int?) -> PanelActionRequest? {
        let key = PanelActionKey(pluginID: "graph", panelID: "directory", buttonID: "rerun:" + nodeID,
                                 contextID: projectID)
        guard let request = clickKeys[key]?.request,
              case .integer(let expected)? = request.arguments["expected_attempt"],
              let latest = latestAttempt,
              (status == "rework" && latest == expected ||
               status == "running" && expected < Int.max && latest == expected + 1) else { return nil }
        switch phases[key] ?? .idle {
        case .failed(let failure) where failure.isDefiniteNotStarted:
            return nil
        case .running, .failed:
            return request
        case .succeeded(let result) where result.status == "unknown":
            return request
        default:
            return nil
        }
    }

    func isRunning(_ key: PanelActionKey) -> Bool { inFlight.contains(key) }

    /// A fresh click. Ignored while the same button already has a submit in
    /// flight, so a double press produces exactly one request.
    func press(_ request: PanelActionRequest, onSuccess: (() -> Void)? = nil) {
        guard !inFlight.contains(request.key) else { return }
        let key = UUID().uuidString
        clickKeys[request.key] = (request, key)
        start(request, key: key, onSuccess: onSuccess)
    }

    /// Re-send exactly the same click after a failed or unknown outcome. The
    /// original key is kept so the service can reuse an already-recorded call.
    /// A different request under the same button is not a retry: it needs a
    /// fresh user click and a fresh key.
    func retry(_ request: PanelActionRequest, onSuccess: (() -> Void)? = nil) {
        guard !inFlight.contains(request.key),
              let previous = clickKeys[request.key], previous.request == request else { return }
        start(request, key: previous.key, onSuccess: onSuccess)
    }

    /// Tests and panel teardown use this instead of sleeping on the network.
    func waitForIdle() async {
        while !inFlight.isEmpty {
            await Task.yield()
            try? await Task.sleep(for: .milliseconds(5))
        }
    }

    private func start(_ request: PanelActionRequest, key: String, onSuccess: (() -> Void)?) {
        inFlight.insert(request.key)
        phases[request.key] = .running
        let body = AnpaiAPI.ActionInput(
            target: AnpaiAPI.ActionTarget(kind: "plugin", plugin_id: request.pluginID),
            action: request.action, arguments: request.arguments)
        Task { @MainActor [weak self] in
            guard let self else { return }
            let phase: PanelActionPhase
            do {
                let action = try await self.client.write(request.path, method: .post, body: body,
                                                         key: key, as: AnpaiAPI.Action.self)
                let result = PanelActionResult(action)
                phase = result.isCoherent ? .succeeded(result) : .failed(.init(APIClientError.invalidResponse))
            } catch {
                phase = .failed(PanelActionFailure(error))
            }
            // Only the owner of this click may publish its outcome.
            if self.clickKeys[request.key]?.key == key {
                self.phases[request.key] = phase
                if case .succeeded(let result) = phase, result.status == "succeeded", result.executed {
                    onSuccess?()
                }
            }
            self.inFlight.remove(request.key)
        }
    }
}
