import Foundation
import Darwin

public enum APIClientError: Error, Equatable {
    case invalidEndpoint, insecureToken, invalidResponse, invalidRequest
    case remote(status: Int, code: String), streamAlreadyRunning, unverifiedStreamStart
    /// Only the session-message write opts into carrying the service's displayable reason.
    case remoteWithMessage(status: Int, code: String, message: String?)

    public var remoteStatus: Int? {
        switch self {
        case .remote(let status, _), .remoteWithMessage(let status, _, _): status
        default: nil
        }
    }
    public var remoteCode: String? {
        switch self {
        case .remote(_, let code), .remoteWithMessage(_, let code, _): code
        default: nil
        }
    }
}

/// The service refused a signed answer and said why. APIClient.answer carries the message:
/// the window signs in time, and the answer can still reach the service after the decision expired.
public struct APIRefusal: Error, Equatable, Sendable {
    public let status: Int, code: String, message: String?
}

/// A rejected session image can show the service's displayable reason and, during upload,
/// which picture in the ordered batch it belongs to.
public struct APIImageRejection: Error, Equatable, Sendable {
    public let index: Int?
    public let reason: String?
}

public protocol APIEventSocket: Sendable {
    func receive() async throws -> Data
    func close()
}
public protocol APITransport: Sendable {
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse)
    func socket(for request: URLRequest) async throws -> any APIEventSocket
}

/// No shared cookie jar, cache, proxy or redirects. Credentials stay on loopback.
public final class APILocalTransport: NSObject, APITransport, URLSessionTaskDelegate, Sendable {
    private let session: URLSession
    public override init() {
        let config = URLSessionConfiguration.ephemeral
        config.httpCookieStorage = nil; config.httpShouldSetCookies = false
        config.urlCache = nil; config.connectionProxyDictionary = [:]
        session = URLSession(configuration: config)
        super.init()
    }
    public func urlSession(_ session: URLSession, task: URLSessionTask,
                           willPerformHTTPRedirection response: HTTPURLResponse,
                           newRequest request: URLRequest,
                           completionHandler: @escaping @Sendable (URLRequest?) -> Void) { completionHandler(nil) }
    public func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let (data, response) = try await session.data(for: request, delegate: self)
        guard let http = response as? HTTPURLResponse else { throw APIClientError.invalidResponse }
        return (data, http)
    }
    public func socket(for request: URLRequest) async throws -> any APIEventSocket {
        let task = session.webSocketTask(with: request)
        task.delegate = self
        task.resume()
        return LocalSocket(task: task)
    }
    private struct LocalSocket: APIEventSocket {
        let task: URLSessionWebSocketTask
        func receive() async throws -> Data {
            switch try await task.receive() {
            case .data(let data): return data
            case .string(let text): return Data(text.utf8)
            @unknown default: throw APIClientError.invalidResponse
            }
        }
        func close() { task.cancel(with: .goingAway, reason: nil) }
    }
}

/// The `{"items": [...]}` page `GET /v1/connectors` answers with, in both the plain and the catalog shape.
public struct ConnectorList: Decodable, Sendable {
    public let items: [AnpaiAPI.Connector]
}

public struct APIClient: Sendable {
    public enum Method: String, Sendable { case post = "POST", put = "PUT", patch = "PATCH" }
    public enum StreamAuthentication: Sendable { case bearer, cookie }
    private let baseURL: URL
    private let tokenFile: URL
    private let transport: any APITransport
    public init(baseURL: URL, tokenFile: URL, transport: any APITransport = APILocalTransport()) throws {
        guard baseURL.scheme == "http", baseURL.host == "127.0.0.1", baseURL.port != nil,
              baseURL.user == nil, baseURL.query == nil,
              baseURL.fragment == nil, ["", "/"].contains(baseURL.path) else { throw APIClientError.invalidEndpoint }
        self.baseURL = baseURL; self.tokenFile = tokenFile; self.transport = transport
    }
    /// Validate the opened inode, not a path checked before opening it.
    static func readToken(_ url: URL) throws -> String {
        let fd = open(url.path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
        guard fd >= 0 else { throw APIClientError.insecureToken }
        defer { close(fd) }
        var info = stat()
        guard fstat(fd, &info) == 0, info.st_mode & S_IFMT == S_IFREG,
              info.st_mode & 0o7777 == 0o600, info.st_uid == getuid(),
              info.st_size > 0, info.st_size <= 4096 else { throw APIClientError.insecureToken }
        var bytes = [UInt8](repeating: 0, count: 4097)
        let count = read(fd, &bytes, bytes.count)
        guard count > 0, count <= 4096, var token = String(bytes: bytes.prefix(count), encoding: .utf8) else {
            throw APIClientError.insecureToken
        }
        if token.hasSuffix("\n") { token.removeLast() }
        guard !token.isEmpty, token.utf8.allSatisfy({ $0 > 32 && $0 < 127 }) else { throw APIClientError.insecureToken }
        return token
    }
    private func request(_ path: [String], query: [String: String] = [:]) throws -> URLRequest {
        guard !path.isEmpty, path.allSatisfy({ !$0.isEmpty && $0 != "." && $0 != ".." && !$0.contains("/") }) else {
            throw APIClientError.invalidRequest
        }
        var url = baseURL
        for component in path { url.appendPathComponent(component) }
        var parts = URLComponents(url: url, resolvingAgainstBaseURL: false)!
        parts.queryItems = query.isEmpty ? nil : query.sorted { $0.key < $1.key }.map { URLQueryItem(name: $0.key, value: $0.value) }
        var request = URLRequest(url: parts.url!)
        request.timeoutInterval = 15
        request.httpShouldHandleCookies = false
        request.setValue("Bearer \(try Self.readToken(tokenFile))", forHTTPHeaderField: "Authorization")
        return request
    }
    private struct Failure: Decodable {
        struct Detail: Decodable { let code: String; let message: String? }
        let error: Detail
    }
    private func send<T: Decodable>(_ request: URLRequest, as: T.Type,
                                    reportImageRejection: Bool = false,
                                    pictureIndex: Int? = nil,
                                    reportMessage: Bool = false) async throws -> (T, HTTPURLResponse) {
        let (data, response) = try await transport.data(for: request)
        guard (200..<300).contains(response.statusCode) else {
            let detail = try? JSONDecoder().decode(Failure.self, from: data).error
            let code = detail?.code ?? "INVALID_RESPONSE"
            if reportImageRejection, code == "IMAGE_REJECTED" {
                throw APIImageRejection(index: pictureIndex, reason: detail?.message)
            }
            if reportMessage {
                throw APIClientError.remoteWithMessage(status: response.statusCode, code: code, message: detail?.message)
            }
            // Do not expose remote error.message, request body, proof, or credentials.
            throw APIClientError.remote(status: response.statusCode, code: code)
        }
        return (try JSONDecoder().decode(T.self, from: data), response)
    }
    public func get<T: Decodable & Sendable>(_ path: [String], query: [String: String] = [:], lease: AnpaiAPI.LeaseHandle? = nil, as: T.Type) async throws -> T {
        var r = try request(path, query: query)
        if path.starts(with: ["v1", "sessions"]), path.count >= 4, ["messages", "turns"].contains(path[3]) {
            r.setValue("images", forHTTPHeaderField: "X-Anpai-Features")
        }
        if let lease {
            r.setValue(lease.lease_id, forHTTPHeaderField: "X-Anpai-Lease")
            r.setValue(String(lease.generation), forHTTPHeaderField: "X-Anpai-Fence")
        }
        return try await send(r, as: T.self).0
    }
    /// Caller retains the same key and body when retrying an unknown write result.
    public func write<B: Encodable & Sendable, T: Decodable & Sendable>(
        _ path: [String], method: Method = .post, body: B, key: String,
        version: Int? = nil, lease: AnpaiAPI.LeaseHandle? = nil,
        reportImageRejection: Bool = false, pictureIndex: Int? = nil, as: T.Type
    ) async throws -> T {
        let reportsMessage = method == .post && path.count == 4
            && path[0] == "v1" && path[1] == "sessions" && path[3] == "messages"
        return try await send(try writeRequest(path, method: method, body: body, key: key, version: version, lease: lease),
                              as: T.self, reportImageRejection: reportImageRejection, pictureIndex: pictureIndex,
                              reportMessage: reportsMessage).0
    }
    /// POST /v1/decisions/{id}/answer. The refusal is the service's own text, and a late
    /// answer is told so instead of a bare code.
    public func answer(decisionID: String, body: AnpaiAPI.AnswerInput, key: String) async throws -> AnpaiAPI.Decision {
        let r = try writeRequest(["v1", "decisions", decisionID, "answer"], method: .post, body: body, key: key)
        let (data, response) = try await transport.data(for: r)
        guard (200..<300).contains(response.statusCode) else {
            let detail = try? JSONDecoder().decode(Failure.self, from: data).error
            throw APIRefusal(status: response.statusCode, code: detail?.code ?? "INVALID_RESPONSE", message: detail?.message)
        }
        return try JSONDecoder().decode(AnpaiAPI.Decision.self, from: data)
    }
    private func writeRequest<B: Encodable>(_ path: [String], method: Method, body: B, key: String,
                                            version: Int? = nil, lease: AnpaiAPI.LeaseHandle? = nil) throws -> URLRequest {
        guard !key.isEmpty, !key.contains("\r"), !key.contains("\n"),
              method == .post || (version ?? 0) > 0 else { throw APIClientError.invalidRequest }
        var r = try request(path); r.httpMethod = method.rawValue
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys]
        r.httpBody = try encoder.encode(body)
        r.setValue("application/json", forHTTPHeaderField: "Content-Type")
        r.setValue(key, forHTTPHeaderField: "Idempotency-Key")
        if let version { r.setValue("\"\(version)\"", forHTTPHeaderField: "If-Match") }
        if let lease {
            r.setValue(lease.lease_id, forHTTPHeaderField: "X-Anpai-Lease")
            r.setValue(String(lease.generation), forHTTPHeaderField: "X-Anpai-Fence")
        }
        return r
    }
    /// POST /v1/tasks/{id}/owner-review. The proof comes from the signed bridge, bound to this exact
    /// task, revision, verdict and reason.
    public func ownerReview(taskID: String, body: AnpaiAPI.OwnerReviewInput, key: String) async throws -> AnpaiAPI.OwnerReview {
        try await write(["v1", "tasks", taskID, "owner-review"], body: body, key: key, as: AnpaiAPI.OwnerReview.self)
    }
    public func ownerReviews(taskID: String) async throws -> AnpaiAPI.OwnerReviewPage {
        try await get(["v1", "tasks", taskID, "owner-reviews"], query: ["after": "0", "limit": "100"],
                      as: AnpaiAPI.OwnerReviewPage.self)
    }
    /// PATCH /v1/tasks/{id}. Updates a task's state with `If-Match: "<revision>"` and `Idempotency-Key`.
    public func patchTask(taskID: String, state: String, revision: Int, key: String) async throws -> AnpaiAPI.Task {
        struct Body: Encodable, Sendable { let state: String }
        return try await write(["v1", "tasks", taskID], method: .patch, body: Body(state: state),
                               key: key, version: revision, as: AnpaiAPI.Task.self)
    }
    public func status() async throws -> AnpaiAPI.Status { try await get(["v1", "status"], as: AnpaiAPI.Status.self) }
    /// The connector list, with the read-only model catalog when the service offers it.
    public func connectors() async throws -> [AnpaiAPI.Connector] {
        try await get(["v1", "connectors"], as: ConnectorList.self).items
    }
    /// `GET /v1/connectors?catalog=1`, plus `&refresh=1` to re-read past the service's own cache.
    /// A service that does not know the query or the catalog shape answers with an error or the plain
    /// list, so the editor falls back to `GET /v1/connectors` and keeps every model it already had.
    /// The catalog never saves, starts a session or calls a model.
    public func connectorsCatalog(refresh: Bool = false) async throws -> [AnpaiAPI.Connector] {
        var query = ["catalog": "1"]
        if refresh { query["refresh"] = "1" }
        do {
            return try await get(["v1", "connectors"], query: query, as: ConnectorList.self).items
        } catch {
            return try await get(["v1", "connectors"], as: ConnectorList.self).items
        }
    }
    /// `GET /v1/mcps`: read-only catalog of locally configured MCP servers (names, sources and transport only).
    public func localMCPs() async throws -> [AnpaiAPI.LocalMCPItem] {
        try await get(["v1", "mcps"], as: AnpaiAPI.LocalMCPList.self).items
    }
    public func snapshot() async throws -> AnpaiAPI.Snapshot { try await get(["v1", "snapshot"], as: AnpaiAPI.Snapshot.self) }
    public func actionInvocations(eventID: String, after: Int = 0, limit: Int = 100) async throws -> AnpaiAPI.Page<AnpaiAPI.Action> {
        try await get(["v1", "action-invocations"], query: ["event_id": eventID, "after": String(after), "limit": String(limit)], as: AnpaiAPI.Page<AnpaiAPI.Action>.self)
    }
    public func events(after cursor: AnpaiAPI.Cursor, limit: Int = 50) async throws -> AnpaiAPI.Page<AnpaiAPI.StreamEvent> {
        try await get(["v1", "stream", "events"], query: ["epoch": cursor.epoch, "after": String(cursor.seq), "limit": String(limit)], as: AnpaiAPI.Page<AnpaiAPI.StreamEvent>.self)
    }
    public func subscribe(after cursor: AnpaiAPI.Cursor, authentication: StreamAuthentication = .bearer) async throws -> any APIEventSocket {
        var r = try request(["v1", "stream"], query: ["epoch": cursor.epoch, "after": String(cursor.seq)])
        if case .cookie = authentication {
            struct Bootstrap: Decodable { let expires_in: Int }
            var auth = try request(["v1", "auth", "browser"]); auth.httpMethod = "POST"
            auth.setValue(UUID().uuidString, forHTTPHeaderField: "Idempotency-Key")
            let (_, response) = try await send(auth, as: Bootstrap.self)
            let headers = response.allHeaderFields.reduce(into: [String: String]()) { $0[String(describing: $1.key)] = String(describing: $1.value) }
            guard let cookie = HTTPCookie.cookies(withResponseHeaderFields: headers, for: baseURL).first(where: {
                $0.name == "anpai_browser" && $0.isHTTPOnly && $0.path == "/v1" && ($0.expiresDate ?? .distantPast) > Date()
            }) else { throw APIClientError.invalidResponse }
            r.setValue(nil, forHTTPHeaderField: "Authorization")
            r.setValue("\(cookie.name)=\(cookie.value)", forHTTPHeaderField: "Cookie")
            r.setValue(baseURL.absoluteString.trimmingCharacters(in: CharacterSet(charactersIn: "/")), forHTTPHeaderField: "Origin")
        }
        var parts = URLComponents(url: r.url!, resolvingAgainstBaseURL: false)!
        parts.scheme = "ws"; r.url = parts.url
        return try await transport.socket(for: r)
    }
}

extension APIClient {
    private struct Upload: Decodable, Sendable {
        let upload_id: String
        let chunk_max_bytes: Int?
        let image: AnpaiAPI.ImageRef?
    }
    private struct Start: Encodable { let media_type: String, total_bytes: Int }
    private struct ChunkReceipt: Decodable { let upload_id: String, index: Int }
    private struct Original: Decodable, Sendable { let id: String, sha256: String, data: Data }

    func upload(_ pictures: [ChatPicture], session: String) async throws -> [AnpaiAPI.ImageRef] {
        let path = ["v1", "sessions", session, "images"]
        var refs = [AnpaiAPI.ImageRef]()
        for (pictureIndex, picture) in pictures.enumerated() {
            let start = try await write(path, body: Start(media_type: picture.media, total_bytes: picture.bytes.count),
                                        key: UUID().uuidString, reportImageRejection: true,
                                        pictureIndex: pictureIndex, as: Upload.self)
            guard let size = start.chunk_max_bytes, size == 524288 else { throw APIClientError.invalidResponse }
            let base = path + [start.upload_id]
            for offset in stride(from: 0, to: picture.bytes.count, by: size) {
                let index = offset / size
                let bytes = picture.bytes.subdata(in: offset..<min(offset + size, picture.bytes.count))
                // Chunk PUTs are idempotent by index, with no resource version.
                var r = try request(base + ["chunks", String(index)])
                r.httpMethod = "PUT"
                r.setValue("application/json", forHTTPHeaderField: "Content-Type")
                r.setValue(UUID().uuidString, forHTTPHeaderField: "Idempotency-Key")
                // Escaping every slash in Base64 can push a full chunk past the 1 MiB HTTP limit.
                let encoder = JSONEncoder()
                encoder.outputFormatting = .withoutEscapingSlashes
                r.httpBody = try encoder.encode(["data": bytes])
                let chunk = try await send(r, as: ChunkReceipt.self, reportImageRejection: true, pictureIndex: pictureIndex).0
                guard chunk.index == index, chunk.upload_id == start.upload_id else { throw APIClientError.invalidResponse }
            }
            let done = try await write(base + ["complete"], body: ["sha256": ChatPicture.digest(picture.bytes)],
                                       key: UUID().uuidString, reportImageRejection: true,
                                       pictureIndex: pictureIndex, as: Upload.self)
            guard done.upload_id == start.upload_id, let image = done.image else { throw APIClientError.invalidResponse }
            refs.append(image)
        }
        return refs
    }

    func original(_ ref: AnpaiAPI.ImageRef, session: String) async throws -> ChatPicture {
        let value = try await get(["v1", "sessions", session, "images", ref.id], as: Original.self)
        guard value.id == ref.id, value.sha256 == ref.sha256, ChatPicture.digest(value.data) == ref.sha256 else {
            throw APIClientError.invalidResponse
        }
        return try ChatPicture.decode(value.data)
    }
}
