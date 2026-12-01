import Foundation

extension AnpaiAPI {
    /// Required nullable contract fields must encode JSON null, not disappear.
    @propertyWrapper public struct Null<Value: Codable & Sendable & Equatable>: Codable, Sendable, Equatable {
        public var wrappedValue: Value?
        public init(wrappedValue: Value?) { self.wrappedValue = wrappedValue }
        public init(from decoder: any Decoder) throws {
            wrappedValue = try decoder.singleValueContainer().decode(Value?.self)
        }
        public func encode(to encoder: any Encoder) throws {
            var c = encoder.singleValueContainer(); try c.encode(wrappedValue)
        }
    }
    /// Optional IDs may be omitted, but the contract does not permit null or an empty string.
    @propertyWrapper public struct OptionalID: Codable, Sendable, Equatable {
        public var wrappedValue: String?
        public init(wrappedValue: String? = nil) { self.wrappedValue = wrappedValue }
        public init(from decoder: any Decoder) throws {
            let c = try decoder.singleValueContainer()
            let value = try c.decode(String.self)
            guard !value.isEmpty else { throw DecodingError.dataCorruptedError(in: c, debugDescription: "Empty ID") }
            wrappedValue = value
        }
        public func encode(to encoder: any Encoder) throws {
            var c = encoder.singleValueContainer()
            guard let value = wrappedValue, !value.isEmpty else {
                throw EncodingError.invalidValue(wrappedValue as Any, .init(codingPath: encoder.codingPath, debugDescription: "Empty ID"))
            }
            try c.encode(value)
        }
    }
    /// Source conversation IDs are optional, but must contain 1–256 Unicode scalars when present.
    @propertyWrapper public struct OptionalConversationID: Codable, Sendable, Equatable {
        public var wrappedValue: String?
        public init(wrappedValue: String? = nil) { self.wrappedValue = wrappedValue }
        public init(from decoder: any Decoder) throws {
            let c = try decoder.singleValueContainer()
            let value = try c.decode(String.self)
            guard (1...256).contains(value.unicodeScalars.count) else {
                throw DecodingError.dataCorruptedError(in: c, debugDescription: "Invalid conversation ID length")
            }
            wrappedValue = value
        }
        public func encode(to encoder: any Encoder) throws {
            var c = encoder.singleValueContainer()
            guard let value = wrappedValue, (1...256).contains(value.unicodeScalars.count) else {
                throw EncodingError.invalidValue(wrappedValue as Any, .init(codingPath: encoder.codingPath, debugDescription: "Invalid conversation ID length"))
            }
            try c.encode(value)
        }
    }
    /// Generic tool/panel JSON stays inert; never turn strings into HTML or instructions.
    public indirect enum JSONValue: Codable, Sendable, Equatable {
        case null, bool(Bool), integer(Int), number(Double), string(String)
        case array([JSONValue]), object([String: JSONValue])
        public init(from decoder: any Decoder) throws {
            let c = try decoder.singleValueContainer()
            if c.decodeNil() { self = .null }
            else if let v = try? c.decode(Bool.self) { self = .bool(v) }
            else if let v = try? c.decode(Int.self) { self = .integer(v) }
            else if let v = try? c.decode(Double.self) { self = .number(v) }
            else if let v = try? c.decode(String.self) { self = .string(v) }
            else if let v = try? c.decode([JSONValue].self) { self = .array(v) }
            else { self = .object(try c.decode([String: JSONValue].self)) }
        }
        public func encode(to encoder: any Encoder) throws {
            var c = encoder.singleValueContainer()
            switch self {
            case .null: try c.encodeNil()
            case .bool(let v): try c.encode(v)
            case .integer(let v): try c.encode(v)
            case .number(let v): try c.encode(v)
            case .string(let v): try c.encode(v)
            case .array(let v): try c.encode(v)
            case .object(let v): try c.encode(v)
            }
        }
    }
    public struct Page<Item: Codable & Sendable>: Codable, Sendable {
        public var items: [Item]
        @Null public var next_after: Int?
    }
    public struct Cursor: Codable, Sendable, Equatable {
        public var epoch: String
        public var seq: Int
        public init(epoch: String, seq: Int) { self.epoch = epoch; self.seq = seq }
    }
    public struct StreamEvent: Codable, Sendable, Equatable {
        public enum Payload: Sendable, Equatable {
            case task(Task), output(Output), session(Session), run(Run), event(Event)
            case decisionCreated(Decision), decisionAnswered(Decision), decisionExpired(Decision), limit(Limit)
            case panel(PanelUpdate), check(Check), turn(TurnEvent), botCreated(Bot), botUpdated(Bot)
        }
        public let version: Int
        public let epoch: String
        public let seq: Int
        public let payload: Payload
        enum CodingKeys: String, CodingKey { case version, epoch, seq, type, data }
        public init(from decoder: any Decoder) throws {
            let c = try decoder.container(keyedBy: CodingKeys.self)
            version = try c.decode(Int.self, forKey: .version)
            epoch = try c.decode(String.self, forKey: .epoch)
            seq = try c.decode(Int.self, forKey: .seq)
            guard version == 1, !epoch.isEmpty, seq > 0 else { throw APIClientError.invalidResponse }
            // The event type fixes one field of its payload (ws.schema.json StreamEvent).
            func whole<T: Decodable>(_ type: T.Type, _ holds: (T) -> Bool) throws -> T {
                let value = try c.decode(type, forKey: .data)
                guard holds(value) else { throw APIClientError.invalidResponse }
                return value
            }
            switch try c.decode(String.self, forKey: .type) {
            case "task.updated": payload = .task(try c.decode(Task.self, forKey: .data))
            case "session.output": payload = .output(try c.decode(Output.self, forKey: .data))
            case "session.state": payload = .session(try c.decode(Session.self, forKey: .data))
            case "run.finished": payload = .run(try c.decode(Run.self, forKey: .data))
            case "event.received": payload = .event(try c.decode(Event.self, forKey: .data))
            case "decision.created": payload = .decisionCreated(try c.decode(Decision.self, forKey: .data))
            case "decision.answered": payload = .decisionAnswered(try whole(Decision.self) { $0.state == "answered" })
            case "decision.expired": payload = .decisionExpired(try whole(Decision.self) { $0.state == "expired" })
            case "limit.tripped": payload = .limit(try c.decode(Limit.self, forKey: .data))
            case "panel.updated": payload = .panel(try c.decode(PanelUpdate.self, forKey: .data))
            case "check.failed": payload = .check(try c.decode(Check.self, forKey: .data))
            case "session.turn_event": payload = .turn(try c.decode(TurnEvent.self, forKey: .data))
            case "bot.created": payload = .botCreated(try whole(Bot.self) { $0.version == 1 })
            case "bot.updated": payload = .botUpdated(try whole(Bot.self) { $0.version >= 2 })
            default: throw APIClientError.invalidResponse
            }
        }
        public func encode(to encoder: any Encoder) throws {
            var c = encoder.container(keyedBy: CodingKeys.self)
            try c.encode(version, forKey: .version); try c.encode(epoch, forKey: .epoch); try c.encode(seq, forKey: .seq)
            func put<T: Encodable>(_ type: String, _ value: T) throws {
                try c.encode(type, forKey: .type); try c.encode(value, forKey: .data)
            }
            switch payload {
            case .task(let v): try put("task.updated", v)
            case .output(let v): try put("session.output", v)
            case .session(let v): try put("session.state", v)
            case .run(let v): try put("run.finished", v)
            case .event(let v): try put("event.received", v)
            case .decisionCreated(let v): try put("decision.created", v)
            case .decisionAnswered(let v): try put("decision.answered", v)
            case .decisionExpired(let v): try put("decision.expired", v)
            case .limit(let v): try put("limit.tripped", v)
            case .panel(let v): try put("panel.updated", v)
            case .check(let v): try put("check.failed", v)
            case .turn(let v): try put("session.turn_event", v)
            case .botCreated(let v): try put("bot.created", v)
            case .botUpdated(let v): try put("bot.updated", v)
            }
        }
    }
}

extension KeyedDecodingContainer {
    func decode(_ type: AnpaiAPI.OptionalID.Type, forKey key: Key) throws -> AnpaiAPI.OptionalID {
        guard contains(key) else { return .init() }
        return try .init(from: superDecoder(forKey: key))
    }
}
extension KeyedDecodingContainer {
    func decode(_ type: AnpaiAPI.OptionalConversationID.Type, forKey key: Key) throws -> AnpaiAPI.OptionalConversationID {
        guard contains(key) else { return .init() }
        return try .init(from: superDecoder(forKey: key))
    }
}
extension KeyedEncodingContainer {
    mutating func encode(_ value: AnpaiAPI.OptionalConversationID, forKey key: Key) throws {
        guard value.wrappedValue != nil else { return }
        try value.encode(to: superEncoder(forKey: key))
    }
}
extension KeyedEncodingContainer {
    mutating func encode(_ value: AnpaiAPI.OptionalID, forKey key: Key) throws {
        guard value.wrappedValue != nil else { return }
        try value.encode(to: superEncoder(forKey: key))
    }
}
