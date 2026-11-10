import Foundation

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
    public struct Executor: Codable, Sendable, Equatable {
        public var cli: String
        public var model: String
        public var effort: String
        public init(cli: String, model: String, effort: String) {
            self.cli = cli
            self.model = model
            self.effort = effort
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
        public init(name: String, avatar: String, type: String, mode: String, executors: [Executor], studio: String, brief: String, listen: ListenRules, trust: String) {
            self.name = name
            self.avatar = avatar
            self.type = type
            self.mode = mode
            self.executors = executors
            self.studio = studio
            self.brief = brief
            self.listen = listen
            self.trust = trust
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
        public var id: String
        public var version: Int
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
    }
    public struct MessageInput: Codable, Sendable, Equatable {
        public var mid: String
        public var thread: String
        public var to: String
        public var kind: String
        public var body_ref: Ref
        public init(mid: String, thread: String, to: String, kind: String, body_ref: Ref) {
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
    public struct Connector: Codable, Sendable, Equatable {
        public var id: String
        @Null public var version: String?
        public var capabilities: ConnectorCapabilities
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
    public struct SessionTurn: Codable, Sendable, Equatable {
        public var id: String
        public var session_id: String
        public var state: String
        public var started_at: String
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
        public struct Objects: Codable, Sendable, Equatable {
            public var bots: [Bot]
            public var sessions: [Session]
            public var tasks: [Task]
            public var decisions: [Decision]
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
        public struct Triage: Codable, Sendable, Equatable {
            public var category: String
            public var urgency: String
            public var summary: String
        }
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
    }
    public struct Panel: Codable, Sendable, Equatable {
        public var id: String
        public var title: String
        public var slot: String
        public var kind: String
        public var data: [String: JSONValue]
    }
}
