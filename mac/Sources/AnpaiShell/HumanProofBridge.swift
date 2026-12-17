import Darwin
import Foundation

/// A proof is only issued by the local signed-peer bridge, after an explicit confirmation.
protocol HumanProofProviding: Sendable {
    func answer(decisionID: String, answer: String) async throws -> String
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String
    func resumeInbox(botID: String, recoveryID: String, serviceGeneration: String) async throws -> String
    func interrupt(runID: String, turnID: String) async throws -> String
    func ownerReview(taskID: String, revision: Int, verdict: String, reason: String,
                     runWatermark: Int) async throws -> String
}

extension HumanProofProviding {
    func resumeInbox(botID: String, recoveryID: String, serviceGeneration: String) async throws -> String {
        throw HumanProofError.unavailable
    }
    func interrupt(runID: String, turnID: String) async throws -> String {
        throw HumanProofError.unavailable
    }
    func ownerReview(taskID: String, revision: Int, verdict: String, reason: String,
                     runWatermark: Int) async throws -> String {
        throw HumanProofError.unavailable
    }
}

enum HumanProofError: Error { case unavailable, identityMismatch, expired, rejected, invalidResponse }

struct HumanProofBridge: HumanProofProviding {
    let socketPath: String
    private struct Request: Encodable {
        var type: String
        var request_id: String
        var decision_id: String? = nil
        var answer: String? = nil
        var session_id: String? = nil
        var lease_id: String? = nil
        var generation: Int? = nil
        var bot_id: String? = nil
        var recovery_id: String? = nil
        var service_generation: String? = nil
        var run_id: String? = nil
        var turn_id: String? = nil
        var task_id: String? = nil
        var revision: Int? = nil
        var verdict: String? = nil
        var reason: String? = nil
        var run_watermark: Int? = nil
    }
    private struct Response: Decodable {
        let type: String
        let request_id: String
        let proof: String?
        let expires_at: String?
        let code: String?
    }
    func answer(decisionID: String, answer: String) async throws -> String {
        try await issue(Request(type: "issue", request_id: Self.requestID(), decision_id: decisionID, answer: answer))
    }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String {
        try await issue(Request(type: "issue_resume", request_id: Self.requestID(), session_id: sessionID,
                                lease_id: lease.lease_id, generation: lease.generation))
    }
    func resumeInbox(botID: String, recoveryID: String, serviceGeneration: String) async throws -> String {
        try await issue(Request(type: "issue_inbox_resume", request_id: Self.requestID(), bot_id: botID,
                                recovery_id: recoveryID, service_generation: serviceGeneration))
    }
    func interrupt(runID: String, turnID: String) async throws -> String {
        try await issue(Request(type: "issue_run_interrupt", request_id: Self.requestID(),
                                run_id: runID, turn_id: turnID))
    }
    func ownerReview(taskID: String, revision: Int, verdict: String, reason: String,
                     runWatermark: Int) async throws -> String {
        try await issue(Request(type: "issue_owner_review", request_id: Self.requestID(), task_id: taskID,
                                revision: revision, verdict: verdict, reason: reason, run_watermark: runWatermark))
    }
    private static func requestID() -> String { UUID().uuidString.replacingOccurrences(of: "-", with: "").lowercased() }
    private static func expiration(_ value: String) -> Date? {
        let fractional = ISO8601DateFormatter()
        fractional.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        return fractional.date(from: value) ?? ISO8601DateFormatter().date(from: value)
    }
    private func issue(_ request: Request) async throws -> String {
        let path = socketPath
        var data = try JSONEncoder().encode(request)
        data.append(10)
        let line = try await Task.detached { try Self.exchange(path: path, data: data) }.value
        let response = try JSONDecoder().decode(Response.self, from: line)
        let earlyIdentityRefusal = response.type == "error" && response.code == "FORBIDDEN" &&
            response.request_id == String(repeating: "0", count: 32)
        guard response.request_id == request.request_id || earlyIdentityRefusal else { throw HumanProofError.invalidResponse }
        guard response.type == "issued" else {
            if earlyIdentityRefusal { throw HumanProofError.identityMismatch }
            if response.code == "UNAVAILABLE" { throw HumanProofError.unavailable }
            throw HumanProofError.rejected
        }
        guard let proof = response.proof, proof.utf8.count >= 32, let expires = response.expires_at else {
            throw HumanProofError.invalidResponse
        }
        guard let date = Self.expiration(expires) else { throw HumanProofError.invalidResponse }
        guard date > Date() else { throw HumanProofError.expired }
        return proof
    }
    private static func exchange(path: String, data: Data) throws -> Data {
        var directory = stat(), entry = stat()
        let parent = (path as NSString).deletingLastPathComponent
        guard lstat(parent, &directory) == 0, directory.st_mode & S_IFMT == S_IFDIR,
              directory.st_uid == getuid(), directory.st_mode & 0o777 == 0o700,
              lstat(path, &entry) == 0, entry.st_mode & S_IFMT == S_IFSOCK,
              entry.st_uid == getuid(), entry.st_mode & 0o777 == 0o600 else { throw HumanProofError.unavailable }
        let fd = socket(AF_UNIX, SOCK_STREAM, 0)
        guard fd >= 0 else { throw HumanProofError.unavailable }
        defer { close(fd) }
        var noSignal: Int32 = 1
        setsockopt(fd, SOL_SOCKET, SO_NOSIGPIPE, &noSignal, socklen_t(MemoryLayout<Int32>.size))
        var timeout = timeval(tv_sec: 90, tv_usec: 0)
        setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))
        setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &timeout, socklen_t(MemoryLayout<timeval>.size))
        var address = sockaddr_un()
        address.sun_family = sa_family_t(AF_UNIX)
        address.sun_len = UInt8(MemoryLayout<sockaddr_un>.size)
        let bytes = Array(path.utf8)
        guard bytes.count < MemoryLayout.size(ofValue: address.sun_path) else { throw HumanProofError.unavailable }
        withUnsafeMutableBytes(of: &address.sun_path) { target in bytes.withUnsafeBytes { target.copyMemory(from: $0) } }
        let length = socklen_t(MemoryLayout<sockaddr_un>.offset(of: \.sun_path)! + bytes.count + 1)
        let connected = withUnsafePointer(to: &address) { $0.withMemoryRebound(to: sockaddr.self, capacity: 1) { connect(fd, $0, length) } }
        guard connected == 0 else { throw HumanProofError.unavailable }
        var sent = 0
        while sent < data.count {
            let n = data.withUnsafeBytes { Darwin.send(fd, $0.baseAddress!.advanced(by: sent), data.count - sent, 0) }
            guard n > 0 else { throw HumanProofError.unavailable }
            sent += n
        }
        var result = Data(), buffer = [UInt8](repeating: 0, count: 4096)
        while result.count <= 1_048_576 {
            let n = Darwin.read(fd, &buffer, buffer.count)
            guard n > 0 else { throw HumanProofError.unavailable }
            result.append(contentsOf: buffer.prefix(n))
            if let newline = result.firstIndex(of: 10) { return Data(result[..<newline]) }
        }
        throw HumanProofError.invalidResponse
    }
}
