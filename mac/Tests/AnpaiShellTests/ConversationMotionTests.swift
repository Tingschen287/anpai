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
        // A second stored reply gets a row of its own.
        #expect(ConversationMotion.storedReplies([.init(id: "m9", text: "一", outgoing: false),
                                                  .init(id: "m10", text: "二", outgoing: false)], of: turn).map(\.id)
                == ["reply-t1", "reply-t1-1"])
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
        #expect(views.contains("LoadingSlot(waited: model.timelineReading == .reading)"))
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
}
