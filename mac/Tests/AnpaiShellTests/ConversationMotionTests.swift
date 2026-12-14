import Foundation
import Testing
@testable import AnpaiShell

/// The conversation timeline's identities and rules (plan-part2 动1a): one identity per drawn row,
/// one identity for a turn's reply from its first streamed chunk to the stored record, a stable
/// identity for a tool line, and the block that makes a whole history arrive at once.
@MainActor struct ConversationMotionTests {
    private func event(_ kind: String, _ payload: [String: Any]) throws -> AnpaiAPI.TurnEvent {
        let json = try JSONSerialization.data(withJSONObject: ["session_id": "s1", "turn_id": "t1", "kind": kind,
                                                              "late": false, "payload": payload])
        return try JSONDecoder().decode(AnpaiAPI.TurnEvent.self, from: json)
    }

    // MARK: B2 — an echo and the message it becomes are one row

    @Test func anEchoAndItsStoredMessageShareOneViewIdentity() {
        let echo = ConversationModel.Echo(id: "m1", botID: "b1", sessionID: "s1", text: "你好", phase: .sending)
        let message = ConversationModel.History(id: "m1", text: "你好", outgoing: true)
        #expect(ConversationRow.echo(echo).viewID == ConversationRow.message(message).viewID)
        #expect(ConversationRow.echo(echo).viewID == "msg-m1")
        // The row's own id stays as it was: tests pin its echo- and message- spellings.
        #expect(ConversationRow.echo(echo).id == "echo-m1")
        #expect(ConversationRow.message(message).id == "message-m1")
        #expect(ConversationRow.turn(.init(id: "t1", sessionID: "s1")).viewID == "turn-t1")
    }

    @Test func anEchoIsFaintUntilTheServiceTakesIt() {
        let sending = ConversationMotion.Message.echo(.init(id: "m1", botID: "b1", sessionID: "s1", text: "你好", phase: .sending))
        let sent = ConversationMotion.Message.echo(.init(id: "m1", botID: "b1", sessionID: "s1", text: "你好", phase: .sent))
        #expect(sending.isFaint && sending.line == "发送中")
        #expect(!sent.isFaint && sent.line == nil)
        #expect(!ConversationMotion.Message.stored(.init(id: "m1", text: "你好", outgoing: true)).isFaint)
        #expect(sending.id == sent.id)
    }

    // MARK: B1 — a reply keeps its row from the first chunk to the stored record

    @Test func aReplyKeepsOneIdentityFromStreamingToStored() {
        var turn = ConversationModel.Turn(id: "t1", sessionID: "s1")
        turn.chunks[0] = "答复"
        let streamed = ConversationMotion.streamedReply(of: turn, inHistory: false)
        let stored = ConversationMotion.storedReplies([.init(id: "m9", text: "答复", outgoing: false, turnID: "t1")], of: turn)
        #expect(streamed.map(\.id) == ["reply-t1"])
        #expect(stored.map(\.id) == ["reply-t1"])
        #expect(streamed.first?.message.text == stored.first?.message.text)
        // Once the stored record carries it, nothing is drawn twice.
        #expect(ConversationMotion.streamedReply(of: turn, inHistory: true).isEmpty)
        // A second stored reply gets a row of its own, keyed by its own message.
        #expect(ConversationMotion.storedReplies([.init(id: "m9", text: "一", outgoing: false),
                                                  .init(id: "m10", text: "二", outgoing: false)], of: turn).map(\.id)
                == ["reply-t1", "msg-m10"])
    }

    // MARK: A5 — a tool line keeps its identity when the table is rebuilt

    @Test func rebuildingTheToolTableKeepsEveryLineIdentity() throws {
        let call = try event("tool_call", ["name": "Read", "input": ["file_path": "a/b.md"]])
        let result = try event("tool_result", ["content": "完成"])
        var first: [ToolActivity] = []
        ToolActivity.record(call, in: &first, fallbackID: "seq-1")
        ToolActivity.record(result, in: &first, fallbackID: "seq-2")
        var again: [ToolActivity] = []
        ToolActivity.record(call, in: &again, fallbackID: "seq-1")
        ToolActivity.record(result, in: &again, fallbackID: "seq-2")
        #expect(first.count == 1)
        #expect(first.map(\.id) == ["seq-1"])
        #expect(again.map(\.id) == first.map(\.id))
        #expect(again.first?.outcome == "完成")
        // An event that names its own call keeps that name.
        var named: [ToolActivity] = []
        ToolActivity.record(try event("tool_call", ["id": "tool-1", "name": "Read"]), in: &named, fallbackID: "seq-7")
        #expect(named.map(\.id) == ["tool-1"])
        // Two-argument callers still work and still get a fresh identity.
        var plain: [ToolActivity] = []
        ToolActivity.record(call, in: &plain)
        #expect(plain.count == 1 && !plain[0].id.isEmpty)
    }

    // MARK: The block, and what the frame meter hears

    @Test func aHistoryIsOneBlockPerConversationAndRead() {
        #expect(ConversationMotion.Block.of(sessionID: "s1", reading: .none)
                != ConversationMotion.Block.of(sessionID: "s1", reading: .reading))
        #expect(ConversationMotion.Block.of(sessionID: "s1", reading: .slot)
                == ConversationMotion.Block.of(sessionID: "s1", reading: .reading))
        #expect(ConversationMotion.Block.of(sessionID: "s1", reading: .none)
                != ConversationMotion.Block.of(sessionID: "s2", reading: .none))
    }

    @Test func onlyARunningTurnCountsAsStreaming() {
        var running = ConversationModel.Turn(id: "t1", sessionID: "s1")
        running.state = "running"
        var done = ConversationModel.Turn(id: "t2", sessionID: "s1")
        done.state = "succeeded"
        #expect(ConversationMotion.isStreaming([done, running]))
        #expect(!ConversationMotion.isStreaming([done]))
    }

    // MARK: Source guard

    @Test func theTimelineSourcesKeepTheRules() throws {
        let sources = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell")
        var found: [String] = []
        for name in ["ConversationViews.swift", "ConversationMotion.swift", "ConversationPresentation.swift", "ConversationModel.swift"] {
            let source = try String(contentsOf: sources.appendingPathComponent(name), encoding: .utf8)
            found += try MotionSourceGuard.violations(in: source).map { "\(name): \($0)" }
        }
        #expect(found.isEmpty, "\(found.joined(separator: "\n"))")
    }

    @Test func theTimelineDrawsWhatThePlanSays() throws {
        let views = try String(contentsOf: URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Sources/AnpaiShell/ConversationViews.swift"), encoding: .utf8)
        #expect(views.contains("ForEach(model.timeline, id: \\.viewID)"))
        #expect(views.contains("LoadingSlot(owner: model.selectedSessionID, waited: model.timelineReading == .reading)"))
        #expect(views.contains(".transition(Motion.still)"))
        #expect(views.contains("withAnimation(Motion.scroll)"))
        #expect(views.contains(".defaultScrollAnchor(.bottom, for: .initialOffset)"))
        #expect(views.contains(".measuresStream("))
        #expect(!views.contains("echoBubble"))
        let model = try String(contentsOf: URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Sources/AnpaiShell/ConversationModel.swift"), encoding: .utf8)
        #expect(model.contains("fallbackID: \"seq-\" + String(key)"))
    }

    // MARK: 首评返工：回声与落库消息同一个分支、读取槽随对话换身份、带测试 id 的控件即时退场

    private func views() throws -> String {
        try String(contentsOf: URL(fileURLWithPath: #filePath).deletingLastPathComponent()
            .deletingLastPathComponent().deletingLastPathComponent()
            .appendingPathComponent("Sources/AnpaiShell/ConversationViews.swift"), encoding: .utf8)
    }

    /// An echo and the stored message it turns into are drawn by one branch, so that moment does
    /// not rebuild the bubble (B2). Every other row is left to the other branch.
    @Test func anEchoAndItsStoredMessageAreDrawnByOneBranch() {
        let echo = ConversationModel.Echo(id: "m1", botID: "b1", sessionID: "s1", text: "你好", phase: .sending)
        let message = ConversationModel.History(id: "m1", text: "你好", outgoing: true)
        let asEcho = ConversationMotion.Message.own(of: .echo(echo), drawn: [])
        let asMessage = ConversationMotion.Message.own(of: .message(message), drawn: [])
        #expect(asEcho != nil && asMessage != nil)
        #expect(asEcho?.id == asMessage?.id)
        #expect(asEcho?.body.text == asMessage?.body.text)
        #expect(asEcho?.isFaint == true && asMessage?.isFaint == false)
        // Somebody else's message, a reply a turn draws, and a turn are not drawn by this branch.
        #expect(ConversationMotion.Message.own(of: .message(.init(id: "m2", text: "答复", outgoing: false)), drawn: []) == nil)
        #expect(ConversationMotion.Message.own(of: .message(message), drawn: ["m1"]) == nil)
        #expect(ConversationMotion.Message.own(of: .turn(.init(id: "t1", sessionID: "s1")), drawn: []) == nil)
    }

    /// A re-read that inserts an earlier reply does not move the replies that were already there.
    @Test func laterStoredRepliesKeepTheirRowsWhenAnEarlierReplyArrives() {
        let turn = ConversationModel.Turn(id: "t1", sessionID: "s1")
        let second = ConversationModel.History(id: "m9", text: "二", outgoing: false)
        let before = ConversationMotion.storedReplies([.init(id: "m8", text: "一", outgoing: false), second], of: turn)
        let after = ConversationMotion.storedReplies([.init(id: "m7", text: "零", outgoing: false),
                                                      .init(id: "m8", text: "一", outgoing: false), second], of: turn)
        #expect(before.map(\.id) == ["reply-t1", "msg-m9"])
        #expect(after.map(\.id) == ["reply-t1", "msg-m8", "msg-m9"])
        #expect(after.last?.id == before.last?.id)
    }

    /// The reading slot belongs to the conversation: switching to another one starts an empty slot
    /// instead of going on with the previous conversation's 400ms stay.
    @Test func theReadingSlotChangesIdentityWithTheConversation() throws {
        let source = try views()
        let slot = try #require(source.range(of: "LoadingSlot(owner: model.selectedSessionID, waited: model.timelineReading == .reading)"))
        let after = source[slot.upperBound...].prefix(400)
        #expect(after.contains("conversation-reading"))
        #expect(after.contains(".id(model.selectedSessionID)"))
        // The slot only shows: the view waits on nothing it says.
        #expect(!after.contains("Task.sleep"))
    }

    /// Every control with a test id leaves at once, so it is never there twice (plan §3.2).
    @Test func controlsWithTestIdentifiersLeaveAtOnce() throws {
        let source = try views()
        #expect(source.contains("messageRow(own, width: width).transition(Motion.appear)"))
        #expect(source.contains("conversation-stream-gap-\\(gap.cursor.seq)") && source.contains(".transition(Motion.appear)"))
        #expect(source.contains("conversation-new-messages") && source.contains(".transition(Motion.appear)"))
        // The retry button's row leaves at once; the text it gives way to may fade.
        let retry = try #require(source.range(of: "conversation-retry-body-"))
        let after = source[retry.upperBound...].prefix(400)
        #expect(after.contains(".transition(Motion.appear)"))
        // The one branch that draws an echo no longer exists.
        #expect(!source.contains("messageRow(.echo(echo)"))
        #expect(source.contains("ConversationMotion.Message.own(of: item, drawn: drawn)"))
    }

    /// With reduced motion a layout change lands at once: nothing that changes a row's size is
    /// animated on a tier the reduced switch keeps.
    @Test func reducedMotionLandsLayoutAtOnce() throws {
        let source = try views()
        #expect(source.contains(".animation(Motion.animation(.standard), value: row.failedBody != nil)"))
        #expect(source.contains(".animation(Motion.animation(.standard), value: tool.outcomeKind)"))
        #expect(!source.contains(".animation(Motion.animation(.micro), value: row.failedBody != nil)"))
        #expect(!source.contains(".animation(Motion.animation(.micro), value: tool.outcomeKind)"))
        // The echo's opacity keeps its own micro curve; the row's layout is not in that modifier.
        #expect(source.contains(".opacity(row.isFaint ? 0.55 : 1)") && source.contains(".animation(Motion.animation(.micro), value: row.isFaint)"))
        #expect(!source.contains("}.frame(maxWidth: .infinity, alignment: .trailing)\n            .animation("))
    }
}
