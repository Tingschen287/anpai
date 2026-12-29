import Foundation

private struct ContractKey: CodingKey {
    var stringValue: String
    var intValue: Int? { nil }
    init?(stringValue: String) { self.stringValue = stringValue }
    init?(intValue: Int) { return nil }
}
private func requireKeys(_ decoder: any Decoder, _ allowed: Set<String>) throws {
    let container = try decoder.container(keyedBy: ContractKey.self)
    if let extra = container.allKeys.first(where: { !allowed.contains($0.stringValue) }) {
        throw DecodingError.dataCorruptedError(forKey: extra, in: container, debugDescription: "Unknown contract field")
    }
}

/// Contract field names are preserved. All strings are plain, untrusted data.
public enum AnpaiAPI {
    public struct Ref: Codable, Sendable, Equatable {
        public var path: String
        public var sha256: String
        public init(path: String, sha256: String) {
            self.path = path
            self.sha256 = sha256
        }
    }
    public struct Reasoning: Codable, Sendable, Equatable {
        public var `default`: String
        public var min: String
        public var max: String
    }
    public struct Executor: Codable, Sendable, Equatable {
        public var cli: String
        public var model: String
        public var effort: String
        public var reasoning: Reasoning?
        public init(cli: String, model: String, effort: String, reasoning: Reasoning? = nil) {
            self.cli = cli
            self.model = model
            self.effort = effort
            self.reasoning = reasoning
        }
    }
    public struct BotInput: Codable, Sendable, Equatable {
        public var name: String
        public var avatar: String
        public var type: String
        public var mode: String
        public var executors: [Executor]
        public var studio: String
        public var brief: String
        public var listen: ListenRules
        public var trust: String
        public var allowed_mcps: [String]?
        public var allow_slash_commands: Bool?
        public var workspace: String? = nil

        public init(name: String, avatar: String, type: String, mode: String, executors: [Executor],
                    studio: String, brief: String, listen: ListenRules, trust: String,
                    allowed_mcps: [String]? = nil, allow_slash_commands: Bool? = nil,
                    workspace: String? = nil) {
            self.name = name
            self.avatar = avatar
            self.type = type
            self.mode = mode
            self.executors = executors
            self.studio = studio
            self.brief = brief
            self.listen = listen
            self.trust = trust
            self.allowed_mcps = allowed_mcps
            self.allow_slash_commands = allow_slash_commands
            self.workspace = workspace
        }

        private enum CodingKeys: String, CodingKey {
            case name, avatar, type, mode, executors, studio, brief, listen, trust
            case allowed_mcps, allow_slash_commands, workspace
        }

        public func encode(to encoder: any Encoder) throws {
            var c = encoder.container(keyedBy: CodingKeys.self)
            try c.encode(name, forKey: .name)
            try c.encode(avatar, forKey: .avatar)
            try c.encode(type, forKey: .type)
            try c.encode(mode, forKey: .mode)
            try c.encode(executors, forKey: .executors)
            try c.encode(studio, forKey: .studio)
            try c.encode(brief, forKey: .brief)
            try c.encode(listen, forKey: .listen)
            try c.encode(trust, forKey: .trust)
            try c.encodeIfPresent(workspace, forKey: .workspace)
            // Non-owner roles must never send non-empty allowed_mcps or allow_slash_commands: true.
            if trust == "owner" {
                if let mcps = allowed_mcps, !mcps.isEmpty {
                    try c.encode(mcps, forKey: .allowed_mcps)
                }
                if allow_slash_commands == true {
                    try c.encode(true, forKey: .allow_slash_commands)
                }
            }
        }
    }
    public struct Bot: Codable, Sendable, Equatable {
        public var name: String
        public var avatar: String
        public var type: String
        public var mode: String
        public var executors: [Executor]
        public var studio: String
        public var brief: String
        public var listen: ListenRules
        public var trust: String
        public var allowed_mcps: [String]?
        public var allow_slash_commands: Bool?
        public var id: String
        public var version: Int
        public var workspace: String? = nil
    }
    public struct LocalMCPItem: Codable, Sendable, Equatable, Identifiable {
        public var name: String
        public var sources: [String]
        public var transport: String
        public var id: String { name }

        public init(name: String, sources: [String], transport: String) {
            self.name = name
            self.sources = sources
            self.transport = transport
        }
    }
    public struct LocalMCPList: Codable, Sendable, Equatable {
        public var items: [LocalMCPItem]
        public init(items: [LocalMCPItem]) {
            self.items = items
        }
    }
    public struct BotVersion: Codable, Sendable, Equatable {
        public var bot_id: String
        public var version: Int
        public var content_hash: String
        public var created_at: String
    }
    public struct SessionInput: Codable, Sendable, Equatable {
        public var bot_id: String
        public var workdir: String
        public init(bot_id: String, workdir: String) {
            self.bot_id = bot_id
            self.workdir = workdir
        }
    }
    public struct Session: Codable, Sendable, Equatable {
        public var id: String
        public var bot_id: String
        public var bot_version: Int
        public var cli: String
        @Null public var cli_session_id: String?
        public var state: String
        public var origin: String
        public var workdir: String
        public var started_at: String
        public var interrupted_turn: SessionTurn? = nil
    }
    public struct ImageRef: Codable, Equatable, Sendable, Identifiable {
        public let id: String
        public let sha256: String
    }
    struct ImageCapability: Decodable, Sendable {
        let state: String
        let reason: String?
        let max_images: Int
        let formats: [String]

        func block(_ images: [ChatPicture]) -> String? {
            guard state == "available", (1...4).contains(max_images) else {
                return reason ?? (state == "text_only" ? "这个会话只收文字" : "还不能确认能否看图")
            }
            if images.count > max_images { return "一次最多发 \(max_images) 张图片" }
            if images.contains(where: { !formats.contains($0.media) }) { return "这个会话不支持所选图片格式" }
            return nil
        }
    }
    public struct MessageInput: Codable, Sendable, Equatable {
        public var mid: String
        public var thread: String
        public var to: String
        public var kind: String
        public var body_ref: Ref?
        public var images: [ImageRef]?
        public init(mid: String, thread: String, to: String, kind: String, body_ref: Ref?, images: [ImageRef]? = nil) {
            self.images = images
            self.mid = mid
            self.thread = thread
            self.to = to
            self.kind = kind
            self.body_ref = body_ref
        }
    }
    public struct Message: Codable, Sendable, Equatable {
        public var mid: String
        public var thread: String
        public var to: String
        public var kind: String
        public var body_ref: Ref
        public var images: [ImageRef]? = nil
        public var from: String
        public var trust: String
        public var hop: Int
    }
    public struct DecisionInput: Codable, Sendable, Equatable {
        public var context: String
        public var options: [String]
        public var recommend: String
        public var action: ActionInput?
        public var action_approve_option: String?
        public init(context: String, options: [String], recommend: String, action: ActionInput? = nil, action_approve_option: String? = nil) {
            self.context = context
            self.options = options
            self.recommend = recommend
            self.action = action
            self.action_approve_option = action_approve_option
        }
    }
    public struct Decision: Codable, Sendable, Equatable {
        public var context: String
        public var options: [String]
        public var recommend: String
        @Null public var action: ActionInput?
        public var id: String
        public var state: String
        @Null public var answer: String?
        @Null public var answered_by: String?
        @Null public var answered_via: String?
        @Null public var action_approve_option: String?
        @OptionalID public var event_id: String?
    }
    public struct AnswerInput: Codable, Sendable, Equatable {
        public var answer: String
        public var proof: String
        public init(answer: String, proof: String) {
            self.answer = answer
            self.proof = proof
        }
    }
    public struct Status: Codable, Sendable, Equatable {
        public var service: String
        public var contract_version: String
        public var connectors: [Connector]
        public var plugins: [String]
        public var tripped: Bool
    }
    /// One model a connector's read-only catalog offers. `source` says where it came from:
    /// `configured` (this machine's credential-free configuration) or `bundled` (shipped with the CLI).
    /// `supported_efforts` is absent when nothing is known and empty when no level is proven.
    public struct ConnectorModel: Codable, Sendable, Equatable {
        public var id: String
        public var source: String
        public var supported_efforts: [String]?

        public init(id: String, source: String, supported_efforts: [String]? = nil) {
            self.id = id
            self.source = source
            self.supported_efforts = supported_efforts
        }

        /// The contract's model id: 1…160 characters, no whitespace, no control characters, no leading dash.
        public static func isValidID(_ value: String) -> Bool {
            guard !value.isEmpty, value.count <= 160, !value.hasPrefix("-") else { return false }
            for scalar in value.unicodeScalars {
                if scalar.value <= 0x20 || (0x7F...0x9F).contains(scalar.value) || scalar.value == 0xFEFF { return false }
                if CharacterSet.whitespacesAndNewlines.contains(scalar) { return false }
            }
            return true
        }

        public var isValid: Bool { Self.isValidID(id) && ["configured", "bundled"].contains(source) }
    }
    public struct Connector: Codable, Sendable, Equatable {
        public var id: String
        @Null public var version: String?
        public var capabilities: ConnectorCapabilities
        public var unavailable_reason: String?
        /// Only `GET /v1/connectors?catalog=1` adds these three; an older service omits them and the
        /// plain list decodes exactly as before.
        public var models: [ConnectorModel]?
        public var supported_efforts: [String]?
        public var model_discovery_error: String?

        /// The catalog's own models, keeping the first spelling of each id and dropping what the
        /// contract does not allow. `nil` means this connector never asked for a catalog.
        public var catalogModels: [ConnectorModel]? {
            guard let models else { return nil }
            var seen = Set<String>()
            return models.filter { $0.isValid && seen.insert($0.id).inserted }
        }
    }
    public struct ConnectorCapabilities: Codable, Sendable, Equatable {
        @Null public var resume: Bool?
        @Null public var stream_json: Bool?
        @Null public var interrupt: Bool?
        @Null public var json_schema: Bool?
        public var sandbox: String
        @Null public var native_resume_exclusive: Bool?
        @Null public var plan_mode_read_only: Bool?
        public var service_lease_required: Bool
    }
    public struct ContentInput: Codable, Sendable, Equatable {
        public var text: String
        public var media_type: String
        public init(text: String, media_type: String) {
            self.text = text
            self.media_type = media_type
        }
    }
    public struct Content: Codable, Sendable, Equatable {
        public var body_ref: Ref
        public var text: String
        public var media_type: String
    }
    public struct SessionMessage: Codable, Sendable, Equatable {
        public var seq: Int
        public var session_id: String
        public var created_at: String
        public var message: Message
        public var turn_id: String?

        // The service stamps these on direct messages. Never infer the sender from the text.
        func isDirectOwnerMessage(in session: Session, kind: String, from: String, to: String) -> Bool {
            session.origin == "human" && !session.id.isEmpty && session_id == session.id
                && message.thread == session.id && message.hop == 0 && message.trust == "owner"
                && message.kind == kind && message.from == from && message.to == to && from != to
                && !message.mid.isEmpty
        }
    }
    public struct ListenMatch: Codable, Sendable, Equatable {
        public var source: String?
        public var sender_id: String?
        public var text_contains: String?
        public init(source: String? = nil, sender_id: String? = nil, text_contains: String? = nil) {
            self.source = source
            self.sender_id = sender_id
            self.text_contains = text_contains
        }
    }
    public struct ListenRule: Codable, Sendable, Equatable {
        public var match: ListenMatch
        public var route: String
        public init(match: ListenMatch, route: String) {
            self.match = match
            self.route = route
        }
    }
    public struct ListenRules: Codable, Sendable, Equatable {
        public var version: Int
        public var rules: [ListenRule]
        public init(version: Int, rules: [ListenRule]) {
            self.version = version
            self.rules = rules
        }
    }
    public struct ImageDelivery: Codable, Sendable, Equatable {
        public enum State: String, Codable, Sendable {
            case pending, delivered, rejected, unconfirmed
        }
        public let state: State
        public let reason: String?
        enum CodingKeys: String, CodingKey { case state, reason }
        public init(from decoder: any Decoder) throws {
            try requireKeys(decoder, ["state", "reason"])
            let c = try decoder.container(keyedBy: CodingKeys.self)
            state = try c.decode(State.self, forKey: .state)
            reason = c.contains(.reason) ? try c.decode(String.self, forKey: .reason) : nil
            if let reason, reason.unicodeScalars.count > 256 {
                throw DecodingError.dataCorruptedError(forKey: .reason, in: c, debugDescription: "Image delivery reason too long")
            }
        }
    }
    public struct SessionTurn: Codable, Sendable, Equatable {
        public var id: String
        public var session_id: String
        public var state: String
        public var started_at: String
        public var ended_at: String? = nil
        public var duration_ms: Int? = nil
        public var duration_source: String? = nil
        public var delivery: ImageDelivery? = nil
    }
    public struct SessionSendReceipt: Codable, Sendable, Equatable {
        public var message: Message
        public var turn: SessionTurn
    }
    public struct LeaseRequest: Codable, Sendable, Equatable {
        public var holder: String
        public init(holder: String) {
            self.holder = holder
        }
    }
    public struct LeaseHandle: Codable, Sendable, Equatable {
        public var lease_id: String
        public var generation: Int
        public init(lease_id: String, generation: Int) {
            self.lease_id = lease_id
            self.generation = generation
        }
    }
    public struct LeaseView: Codable, Sendable, Equatable {
        public var session_id: String
        public var held: Bool
        @Null public var holder: String?
        @Null public var lease_id: String?
        public var generation: Int
        @Null public var expires_at: String?
        public var can_write: Bool
    }
    public struct ResumeInput: Codable, Sendable, Equatable {
        public var lease_id: String
        public var generation: Int
        public var confirm: Bool
        public var proof: String
        public init(lease_id: String, generation: Int, confirm: Bool, proof: String) {
            self.lease_id = lease_id
            self.generation = generation
            self.confirm = confirm
            self.proof = proof
        }
    }
    public struct Output: Codable, Sendable, Equatable {
        public var session_id: String
        public var chunk: String
        public var offset: Int
        public var turn_id: String
        public var late: Bool
    }
    public struct TurnEvent: Codable, Sendable, Equatable {
        public var session_id: String
        public var turn_id: String
        public var kind: String
        public var late: Bool
        public var payload: [String: JSONValue]
        public var ended_at: String? = nil
        public var duration_ms: Int? = nil
        public var duration_source: String? = nil
    }
    public struct Usage: Codable, Sendable, Equatable {
        @Null public var input_tokens: Int?
        @Null public var output_tokens: Int?
        @Null public var context_used: Int?
        @Null public var context_size: Int?
    }
    public struct Snapshot: Codable, Sendable, Equatable {
        public var epoch: String
        public var high_watermark: Int
        public var objects: Objects
        var unreadableRows = 0
        var unreadableDecisions = 0
        var unreadableSessions = 0
        private enum CodingKeys: String, CodingKey { case epoch, high_watermark, objects }
        public struct Objects: Codable, Sendable, Equatable {
            public var bots: [Bot]
            public var sessions: [Session]
            public var tasks: [Task]
            public var decisions: [Decision]
            public var events: [Event]?
        }
    }
    public struct Task: Codable, Sendable, Equatable {
        public var title: String
        public var owner_bot: String
        public var change: Bool
        @Null public var line_id: String?
        @Null public var graph_ref: GraphRef?
        public var id: String
        public var state: String
        public var evidence: [Ref]
        @Null public var external_ref: String?
        public var created_by: String
        public var revision: Int
    }
    public struct GraphRef: Codable, Sendable, Equatable {
        public var project: String
        public var node: String
    }
    public struct Run: Codable, Sendable, Equatable {
        public var task_id: String
        public var executor: String
        public var model: String
        public var effort: String
        public var id: String
        public var status: String
        @Null public var tokens_in: Int?
        @Null public var tokens_out: Int?
        public var out_dir: String
        public var verdict: String
        public var session_id: String
        public var bot_version: Int
        public var task_revision: Int
    }
    public struct Review: Codable, Sendable, Equatable {
        public var task_id: String
        public var revision: Int
        public var verdict: String
        public var notes_ref: Ref
        public var id: String
        public var reviewer_bot: String
        public var run_watermark: Int
    }
    /// The person's own verdict in the signed window. `reviewer` is always "owner", so it never
    /// reads as a reviewer bot's record.
    public struct OwnerReview: Codable, Sendable, Equatable {
        public var id: String
        public var task_id: String
        public var revision: Int
        public var verdict: String
        public var reason: String
        public var reviewer: String
        public var decided_by: String
        public var decided_at: String
        public var run_watermark: Int
    }
    public struct OwnerReviewInput: Codable, Sendable {
        public var revision: Int
        public var verdict: String
        public var reason: String
        public var proof: String
        /// The hand-back the window confirmed; the service refuses a verdict for any other one.
        public var run_watermark: Int
        public init(revision: Int, verdict: String, reason: String, proof: String, run_watermark: Int) {
            self.revision = revision; self.verdict = verdict; self.reason = reason; self.proof = proof
            self.run_watermark = run_watermark
        }
    }
    public struct OwnerReviewPage: Codable, Sendable, Equatable {
        public var items: [OwnerReview]
        @Null public var next_after: Int?
        /// The service still waits for the owner's verdict on this exact hand-back.
        public var awaiting: Bool
        /// The current hand-back, which the window binds its confirmation and proof to.
        public var run_watermark: Int
    }
    public struct Event: Codable, Sendable, Equatable {
        public var source: String
        public var sender_id: String
        public var raw_ref: Ref
        public var dedupe_key: String
        public var id: String
        public var trust: String
        @Null public var triage: Triage?
        @Null public var route: String?
        public var received_at: String
        public var processing: Processing?
        public var links: [Link]?
        @OptionalConversationID public var group_id: String?
        @OptionalConversationID public var thread_id: String?
        public struct Triage: Codable, Sendable, Equatable {
            public var category: String
            public var urgency: String
            public var summary: String
        }
        public struct Processing: Codable, Sendable, Equatable {
            public var stage: String
            public var status: String
            public var reason: String?
            enum CodingKeys: String, CodingKey { case stage, status, reason }
            public init(from decoder: any Decoder) throws {
                try requireKeys(decoder, ["stage", "status", "reason"])
                let c = try decoder.container(keyedBy: CodingKeys.self)
                stage = try c.decode(String.self, forKey: .stage)
                status = try c.decode(String.self, forKey: .status)
                reason = c.contains(.reason) ? try c.decode(String.self, forKey: .reason) : nil
                guard ["received", "triaged", "routed"].contains(stage),
                      ["pending", "processing", "failed", "limited", "recovered"].contains(status),
                      reason.map({ !$0.isEmpty }) ?? true else {
                    throw DecodingError.dataCorruptedError(forKey: .status, in: c, debugDescription: "Invalid event processing")
                }
            }
        }
        public struct Link: Codable, Sendable, Equatable {
            public var bot_id: String?
            public var session_id: String?
            public var message_id: String?
            public var action_id: String?
            public var decision_id: String?
            enum CodingKeys: String, CodingKey { case bot_id, session_id, message_id, action_id, decision_id }
            public init(from decoder: any Decoder) throws {
                try requireKeys(decoder, ["bot_id", "session_id", "message_id", "action_id", "decision_id"])
                let c = try decoder.container(keyedBy: CodingKeys.self)
                func value(_ key: CodingKeys) throws -> String? {
                    guard c.contains(key) else { return nil }
                    let value = try c.decode(String.self, forKey: key)
                    guard !value.isEmpty else { throw DecodingError.dataCorruptedError(forKey: key, in: c, debugDescription: "Empty link") }
                    return value
                }
                bot_id = try value(.bot_id); session_id = try value(.session_id); message_id = try value(.message_id)
                action_id = try value(.action_id); decision_id = try value(.decision_id)
                guard [bot_id, session_id, message_id, action_id, decision_id].contains(where: { $0 != nil }) else {
                    throw DecodingError.dataCorruptedError(forKey: .bot_id, in: c, debugDescription: "Empty link")
                }
            }
        }
    }
    public struct Action: Codable, Sendable, Equatable {
        public var id: String
        public var target: ActionTarget
        public var action: String
        public var arguments: [String: JSONValue]
        public var effect: String
        public var outcome: String
        public var status: String
        public var shadow: Bool
        public var executed: Bool
        @Null public var output_ref: Ref?
        @Null public var decision_id: String?
        public var created_at: String
        @OptionalID public var event_id: String?
    }
    public struct Plugin: Codable, Sendable, Equatable {
        public var id: String
        public var name: String
        public var version: String
        public var manifest_hash: String
        public var enabled: Bool
        public var revision: Int
        public var activation: [String]
        public var events: [String]
        public var panels: [PanelDescriptor]
        public var actions: [PluginActionDescriptor]
        public var permissions: [String]
        public var grants: [String]
        public var subscriptions: [String]
        public var runtime: PluginRuntime?
        public var capabilities_v1: PluginCapabilities?
    }
    public struct PluginRuntime: Codable, Sendable, Equatable {
        public var state: String
        public var reason: String?
        enum CodingKeys: String, CodingKey { case state, reason }
        public init(from decoder: any Decoder) throws {
            try requireKeys(decoder, ["state", "reason"])
            let c = try decoder.container(keyedBy: CodingKeys.self)
            state = try c.decode(String.self, forKey: .state)
            reason = c.contains(.reason) ? try c.decode(String.self, forKey: .reason) : nil
            guard ["running", "disconnected", "crashed", "timed_out", "quarantined"].contains(state),
                  reason.map({ !$0.isEmpty }) ?? true else {
                throw DecodingError.dataCorruptedError(forKey: .state, in: c, debugDescription: "Invalid plugin runtime")
            }
        }
    }
    public struct PluginCapabilities: Codable, Sendable, Equatable {
        public struct Activation: Codable, Sendable, Equatable {
            public var when: String
            public var event: String?
            public var panel_id: String?
        }
        public var activation: [Activation]?
        public var event_sources: [String]?
        public var permissions: [String]?
    }
    public struct PanelDescriptor: Codable, Sendable, Equatable {
        public var id: String
        public var title: String
        public var slot: String
        public var kind: String
    }
    public struct PluginActionDescriptor: Codable, Sendable, Equatable {
        public var id: String
        public var title: String
        public var parameters: [String: JSONValue]
        public var effect: String
    }
    public struct ActionInput: Codable, Sendable, Equatable {
        public var target: ActionTarget
        public var action: String
        public var arguments: [String: JSONValue]
        public init(target: ActionTarget, action: String, arguments: [String: JSONValue]) {
            self.target = target
            self.action = action
            self.arguments = arguments
        }
    }
    public struct ActionTarget: Codable, Sendable, Equatable {
        public var kind: String
        public var plugin_id: String?
        public init(kind: String, plugin_id: String? = nil) {
            self.kind = kind
            self.plugin_id = plugin_id
        }
    }
    public struct Limit: Codable, Sendable, Equatable {
        public var scope: String
        public var key: String
        public var maximum: Int
        public var used: Int
        public var tripped: Bool
        public var metric: String
        public var period: String
        public var timezone: String
        public var window_start: String
    }
    public struct Check: Codable, Sendable, Equatable {
        public var id: String
        public var passed: Bool
        public var issues: [String]
    }
    public struct PanelUpdate: Codable, Sendable, Equatable {
        public var plugin_id: String
        public var panel: Panel
        enum CodingKeys: String, CodingKey { case plugin_id, panel }
        public init(plugin_id: String, panel: Panel) { self.plugin_id = plugin_id; self.panel = panel }
        public init(from decoder: any Decoder) throws {
            try requireKeys(decoder, ["plugin_id", "panel"])
            let c = try decoder.container(keyedBy: CodingKeys.self)
            plugin_id = try c.decode(String.self, forKey: .plugin_id)
            panel = try c.decode(Panel.self, forKey: .panel)
        }
    }
    public struct Panel: Codable, Sendable, Equatable {
        public var id: String
        public var title: String
        public var slot: String
        public var kind: String
        public var data: [String: JSONValue]
        enum CodingKeys: String, CodingKey { case id, title, slot, kind, data }
        public init(from decoder: any Decoder) throws {
            try requireKeys(decoder, ["id", "title", "slot", "kind", "data"])
            let c = try decoder.container(keyedBy: CodingKeys.self)
            id = try c.decode(String.self, forKey: .id)
            title = try c.decode(String.self, forKey: .title)
            slot = try c.decode(String.self, forKey: .slot)
            kind = try c.decode(String.self, forKey: .kind)
            data = try c.decode([String: JSONValue].self, forKey: .data)
        }
    }
}
