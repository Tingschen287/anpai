import Foundation
import SwiftUI

/// What the conversation timeline needs so that a change animates only when it should
/// (plan-part2 动1a): one identity per drawn row, one identity for a turn's reply from its first
/// streamed chunk to the stored record, and what makes a whole history arrive as one block.
/// Curves and transitions come from `Motion`; only the read-only wrapper is test support.
enum ConversationMotion {
#if DEBUG
    @MainActor static var testWrapper: (@MainActor (AnyView) -> AnyView)?
#endif

    @MainActor @ViewBuilder static func testProbe<Content: View>(_ content: Content) -> some View {
#if DEBUG
        if let testWrapper { testWrapper(AnyView(content)) } else { AnyView(content) }
#else
        content
#endif
    }

    /// A reply row as a turn draws it. The first stored reply keeps the identity the streamed text
    /// had, so nothing is removed and inserted again when the stored record arrives (B1).
    struct Reply: Identifiable, Equatable {
        let id: String
        let message: ConversationModel.History
    }

    /// The identity of a turn's reply text; `index` tells the stored replies apart.
    static func replyID(_ turnID: String, index: Int = 0) -> String {
        index == 0 ? "reply-" + turnID : "reply-" + turnID + "-" + String(index)
    }

    /// The stored replies a turn row draws. The first one is the streamed text's row; the others
    /// are keyed by their own message, so a re-read that inserts an earlier reply does not move them.
    static func storedReplies(_ stored: [ConversationModel.History], of turn: ConversationModel.Turn) -> [Reply] {
        stored.enumerated().map { index, message in
            Reply(id: index == 0 ? replyID(turn.id) : "msg-" + message.id, message: message)
        }
    }

    /// The reply a turn row draws while its text is still streaming; none once the stored record
    /// carries it, or while there is no text yet.
    static func streamedReply(of turn: ConversationModel.Turn, inHistory: Bool) -> [Reply] {
        guard !inHistory, !turn.text.isEmpty else { return [] }
        return [Reply(id: replyID(turn.id), message: .init(id: replyID(turn.id), text: turn.text, outgoing: false, turnID: turn.id))]
    }

    /// One drawn message row: a stored message, or the echo of one just sent. Both carry one
    /// identity, so an echo turning into the stored message changes only its opacity (B2).
    struct Message: Equatable {
        let id: String
        let body: ConversationModel.History
        let echo: ConversationModel.Echo?

        static func stored(_ row: ConversationModel.History) -> Message {
            Message(id: "msg-" + row.id, body: row, echo: nil)
        }

        static func echo(_ echo: ConversationModel.Echo) -> Message {
            Message(id: "msg-" + echo.id, body: .init(id: echo.id, text: echo.text, outgoing: true), echo: echo)
        }

        /// The row an own message is drawn by: its echo, or the stored message that replaced it.
        /// One branch draws both, so the echo turning into the stored message does not rebuild the
        /// bubble (B2). Nil for every other row.
        static func own(of row: ConversationRow, drawn: Set<String>) -> Message? {
            switch row {
            case .echo(let echo): return .echo(echo)
            case .message(let message) where message.outgoing && !drawn.contains(message.id): return .stored(message)
            default: return nil
            }
        }

        /// The echo is faint until the service has taken the message.
        var isFaint: Bool { echo.map { $0.phase != .sent } ?? false }
        /// What the echo says about where it is; nil for a stored message.
        var line: String? { echo?.line }
    }

    /// The identity of the block of rows: the open conversation, and whether its read has settled.
    /// A block is replaced as a whole, so a whole history arrives at once instead of row by row,
    /// and the old conversation's rows go at once instead of fading out over the new ones.
    struct Block: Equatable, Hashable {
        let sessionID: String?
        let settled: Bool

        static func of(sessionID: String?, reading: ConversationModel.TimelineReading) -> Block {
            Block(sessionID: sessionID, settled: reading == .none)
        }
    }

    /// Whether a turn is streaming output; the frame meter's stream segment (K1).
    static func isStreaming(_ turns: [ConversationModel.Turn]) -> Bool {
        turns.contains { $0.state == "running" }
    }

    /// Coalesces rapid streaming scroll-to-bottom requests to display cadence (~30Hz, R4),
    /// eliminating redundant layout passes when bursts of chunks arrive inside one frame.
    struct StreamScrollThrottle: Equatable, Sendable {
        static let defaultInterval: Duration = .milliseconds(33)
        let interval: Duration
        private(set) var lastScroll: ContinuousClock.Instant?

        init(interval: Duration = defaultInterval) {
            self.interval = interval
        }

        mutating func shouldScroll(at now: ContinuousClock.Instant) -> Bool {
            if let lastScroll, lastScroll.duration(to: now) < interval {
                return false
            }
            lastScroll = now
            return true
        }

        func remaining(at now: ContinuousClock.Instant) -> Duration? {
            guard let lastScroll else { return nil }
            let elapsed = lastScroll.duration(to: now)
            return elapsed < interval ? interval - elapsed : nil
        }

        mutating func reset() { lastScroll = nil }
    }
}
