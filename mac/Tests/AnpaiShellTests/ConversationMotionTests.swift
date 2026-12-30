import AppKit
import Foundation
import Observation
import os
import SwiftUI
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

    @Test func toolStepsDoNotPairAcrossTurns() throws {
        let call = try event("tool_call", ["id": "step", "name": "Read"])
        let otherTurn = try JSONDecoder().decode(AnpaiAPI.TurnEvent.self, from: JSONSerialization.data(withJSONObject: [
            "session_id": call.session_id, "turn_id": "another-turn", "kind": "tool_result", "late": false,
            "payload": ["tool_use_id": "step", "content": "完成"]
        ]))
        var tools: [ToolActivity] = []
        ToolActivity.record(call, in: &tools, fallbackID: "seq-1")
        ToolActivity.record(otherTurn, in: &tools, fallbackID: "seq-2")
        #expect(tools.count == 2)
        #expect(tools.first?.outcomeKind == nil)
    }

    @Test func toolStepsDoNotExposeRawPayloads() throws {
        let call = try event("tool_call", ["id": "step", "name": "Read", "input": ["file_path": "/outside/probe.txt", "extra": "hidden"]])
        let result = try event("tool_result", ["tool_use_id": "step", "content": "回执", "extra": "hidden"])
        var tools: [ToolActivity] = []
        ToolActivity.record(call, in: &tools, fallbackID: "seq-1")
        ToolActivity.record(result, in: &tools, fallbackID: "seq-2")
        let tool = try #require(tools.first)
        #expect(!tool.call.contains("/outside/") && !tool.call.contains("hidden"))
        #expect(tool.result == "回执")
    }

    @Test func toolStepsUseOneSummaryAndKeepRoomForMeasuredDuration() throws {
        let blank = TurnSteps([])
        #expect(blank.title == nil && blank.status == nil && blank.duration == nil)
        let durationOnly = TurnSteps([], formattedDuration: "59 秒")
        #expect(durationOnly.title == nil && durationOnly.duration == "用时 59 秒")

        let call = try event("tool_call", ["id": "a", "name": "Read", "input": ["file_path": "private/probe.md"]])
        let single = ConversationModel.rebuildTools([1: call])
        #expect(TurnSteps(single).title == "读文件")
        #expect(TurnSteps(single).status == "结果待确认")
        #expect(TurnSteps(single).duration == nil)
        #expect(single.first?.title == "读 probe.md")

        let calls = try ["a", "b", "c"].map { try event("tool_call", ["id": $0, "name": "Read"]) }
        let results = try ["c", "a", "b"].map { try event("tool_result", ["tool_use_id": $0]) }
        let ordered = Dictionary(uniqueKeysWithValues: zip(1...6, calls + results))
        let tools = ConversationModel.rebuildTools(ordered)
        let total = TurnSteps(tools, formattedDuration: "1 分 12 秒")
        #expect(tools.count == 3)
        #expect(total.title == "完成 3 个步骤" && total.status == nil)
        #expect(total.duration == "用时 1 分 12 秒")
        #expect(TurnSteps(tools).duration == nil)
    }

    @Test func toolStepsKeepFailureAndUnconfirmedCountsSeparateFromUnpairedResults() throws {
        let tools = ConversationModel.rebuildTools([
            1: try event("tool_call", ["id": "a"]),
            2: try event("tool_call", ["id": "b"]),
            3: try event("tool_call", ["id": "c"]),
            4: try event("tool_result", ["tool_use_id": "a"]),
            5: try event("tool_result", ["tool_use_id": "b", "status": "cancelled"]),
            6: try event("tool_result", ["tool_use_id": "d", "content": "未配对"]),
        ])
        let summary = TurnSteps(tools)
        #expect(summary.title == "完成 1 个步骤")
        #expect(summary.status == "1 个失败 · 1 个结果待确认 · 1 条补充结果")
        #expect(tools.map(\.status) == ["完成", "失败", "结果待确认", "完成"])
        let resultOnly = TurnSteps(tools.filter { !$0.isCall })
        #expect(resultOnly.title == "工具结果" && resultOnly.status == "1 条补充结果")
    }

    @Test func toolStepsPairInStreamOrderAndMatchIDLessResultsToTheLatestPendingCall() throws {
        let call = try event("tool_call", ["id": "a", "name": "Read"])
        let result = try event("tool_result", ["tool_use_id": "a", "content": "先收到结果"])
        let first = ConversationModel.rebuildTools([2: result])
        let afterReplay = ConversationModel.rebuildTools([2: result, 1: call])
        #expect(first.map(\.eventID) == ["seq-2"] && first.first?.isCall == false)
        #expect(afterReplay.map(\.eventID) == ["seq-1"] && afterReplay.first?.outcome == "完成")

        let noID = try event("tool_result", ["content": ["unknown_format": "隐藏"]])
        let unpaired = ConversationModel.rebuildTools([1: result, 2: call, 3: call])
        #expect(unpaired.map(\.eventID) == ["seq-1", "seq-2", "seq-3"])
        #expect(unpaired.map(\.isCall) == [false, true, true])
        let all = ConversationModel.rebuildTools([1: result, 2: call, 3: call, 4: noID, 5: noID])
        #expect(all.map(\.eventID) == unpaired.map(\.eventID))
        #expect(all.map(\.outcome) == ["完成", "完成", "完成"])
        let one = ConversationModel.rebuildTools([1: result, 2: call, 3: call, 4: noID])
        #expect(one.map(\.outcome) == ["完成", "", "完成"])
        #expect(one.last?.result == "")
    }

    @Test func acpToolUpdatesAndCompletionShareOneStep() throws {
        let events = [
            1: try event("tool_call", [
                "sessionUpdate": "tool_call", "toolCallId": "step", "kind": "read", "status": "pending",
            ]),
            2: try event("tool_call", [
                "sessionUpdate": "tool_call_update", "toolCallId": "step", "status": "in_progress",
            ]),
            3: try event("tool_call", [
                "sessionUpdate": "tool_call_update", "toolCallId": "step", "status": "in_progress",
            ]),
            4: try event("tool_result", [
                "sessionUpdate": "tool_call_update", "toolCallId": "step", "status": "completed", "content": "完成",
            ]),
        ]
        let tools = ConversationModel.rebuildTools(events)
        #expect(tools.map(\.eventID) == ["seq-1"])
        #expect(tools.map(\.outcomeKind) == [.completed])
        #expect(tools.first?.result == "完成")
        #expect(TurnSteps(tools).title == "读文件" && TurnSteps(tools).status == "完成")
    }

    @Test func acpToolUpdatesAndResultsCanArriveOutOfOrder() throws {
        let call = try event("tool_call", [
            "sessionUpdate": "tool_call", "toolCallId": "step", "kind": "read", "status": "pending",
        ])
        let update = try event("tool_call", [
            "sessionUpdate": "tool_call_update", "toolCallId": "step", "status": "in_progress",
        ])
        let result = try event("tool_result", [
            "sessionUpdate": "tool_call_update", "toolCallId": "step", "status": "completed", "content": "完成",
        ])
        var received = [3: result]
        #expect(ConversationModel.rebuildTools(received).first?.isCall == false)
        received[2] = update
        received[1] = call
        let replayed = ConversationModel.rebuildTools(received)
        #expect(replayed.map(\.eventID) == ["seq-1"])
        #expect(TurnSteps(replayed).title == "读文件" && TurnSteps(replayed).status == "完成")

        let resultFirst = ConversationModel.rebuildTools([1: result, 2: update, 3: call])
        #expect(resultFirst.map(\.eventID) == ["seq-1"])
        #expect(resultFirst.first?.result == "完成")
        #expect(TurnSteps(resultFirst).title == "读文件" && TurnSteps(resultFirst).status == "完成")
    }

    @Test func acpToolUpdatesWithoutCompletionLeaveOneUnconfirmedStep() throws {
        let update = try event("tool_call", [
            "sessionUpdate": "tool_call_update", "toolCallId": "step", "status": "in_progress",
        ])
        let tools = ConversationModel.rebuildTools([1: update, 2: update])
        #expect(tools.map(\.eventID) == ["seq-1"])
        #expect(tools.map(\.status) == ["结果待确认"])
        #expect(TurnSteps(tools).status == "结果待确认")
    }

    @Test func otherToolEventsKeepTheirExistingPairingWithTheSameToolCallId() throws {
        let call = try event("tool_call", ["type": "tool_call", "toolCallId": "step", "kind": "read"])
        let result = try event("tool_result", [
            "type": "tool_call_update", "toolCallId": "step", "status": "completed",
        ])
        let tools = ConversationModel.rebuildTools([1: call, 2: call, 3: result])
        #expect(tools.map(\.eventID) == ["seq-1", "seq-2"])
        #expect(tools.map(\.outcomeKind) == [nil, .completed])
    }

    @Test func toolDisclosureUsesTheTurnAndEventIdentities() throws {
        let turn = ConversationModel.Turn(id: "t1", sessionID: "s1")
        #expect(turn.key != ConversationModel.Turn(id: "t2", sessionID: "s1").key)
        #expect(turn.key != ConversationModel.Turn(id: "t1", sessionID: "s2").key)
        let source = try views()
        #expect(source.contains("ForEach(turn.tools, id: \\.eventID)"))
        #expect(source.contains(".id(turn.key)"))
        #expect(source.contains("Text(verbatim: tool.title)") && source.contains("Text(verbatim: tool.result)"))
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
        #expect(views.contains("LazyVStack(alignment: .leading, spacing: Space.l)"))
        #expect(views.contains("StreamingTurnView("))
        #expect(views.contains("StreamFollowObserver("))
        #expect(views.contains(".onScrollGeometryChange(for: TimelineFollow.ScrollSnapshot.self)"))
        #expect(views.contains(".measuresScroll()"))
        #expect(!views.contains("TimelineBottomKey"))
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

    // MARK: R1..R5 streaming performance & isolation

    @Test func turnStreamStateAppendsInOrderAndRebuildsOutOfOrderWithMonotonicVersion() {
        var turn = ConversationModel.Turn(id: "t1", sessionID: "s1")
        #expect(turn.text == "" && turn.textVersion == 0)
        for i in 0..<200 {
            turn.stream.append("第 \(i + 1) 行：测试\n", offset: i)
        }
        #expect(turn.textVersion == 200)
        #expect(turn.text.hasPrefix("第 1 行：测试\n"))
        #expect(turn.text.hasSuffix("第 200 行：测试\n"))

        // Duplicate offset with same content is a no-op.
        let vBefore = turn.textVersion
        turn.stream.append("第 1 行：测试\n", offset: 0)
        #expect(turn.textVersion == vBefore)

        // Out-of-order insert rebuilds accurately.
        var ooo = ConversationModel.Turn(id: "t2", sessionID: "s1")
        ooo.stream.append("第二", offset: 20)
        ooo.stream.append("第一", offset: 10)
        #expect(ooo.text == "第一第二" && ooo.textVersion == 2)

        // Copy-on-write via `chunks` preserves Turn value semantics.
        let snapshot = ooo
        ooo.chunks[30] = "第三"
        #expect(snapshot.text == "第一第二" && ooo.text == "第一第二第三")
    }

    @Test func streamingChunksIsolateObservationFromModelTurnsAndTimeline() throws {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("token\n".utf8).write(to: token)
        defer { try? FileManager.default.removeItem(at: token) }
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token)
        let model = ConversationModel(client: client, proof: HumanProofBridge(socketPath: "unused"))
        model.selectedSessionID = "s1"
        model.history = (0..<58).map { i in
            ConversationModel.History(id: "m\(i)", text: "第 \(i) 条历史消息", outgoing: i % 2 == 0)
        }
        // Seed initial running turn.
        let firstStream = try JSONDecoder().decode(AnpaiAPI.StreamEvent.self, from: JSONSerialization.data(withJSONObject: [
            "version": 1, "epoch": "e1", "seq": 1, "type": "session.output",
            "data": ["session_id": "s1", "turn_id": "t-live", "offset": 0, "chunk": "第 1 行\n", "late": false]
        ]))
        model.apply(.event(firstStream))
        let liveTurn = try #require(model.turns.first(where: { $0.id == "t-live" }))

        let turnsInvalidated = OSAllocatedUnfairLock(initialState: 0)
        withObservationTracking {
            _ = model.turns.count
            _ = model.timeline.count
        } onChange: {
            turnsInvalidated.withLock { $0 += 1 }
        }
        let streamInvalidated = OSAllocatedUnfairLock(initialState: 0)
        withObservationTracking {
            _ = liveTurn.stream.textVersion
        } onChange: {
            streamInvalidated.withLock { $0 += 1 }
        }

        // Feed 200 streaming chunks (matching hand.py's 200-line stream).
        let refresh = 1.0 / 120.0
        var recorded: [[String: Any]] = []
        let meter = FrameMeter(origin: 0) { data in
            if let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any] { recorded.append(obj) }
        }
        var clock = 1.0
        meter.stream(true, at: clock)
        for i in 1...200 {
            let start = ContinuousClock.now
            liveTurn.stream.append("第 \(i + 1) 行：正在整理第二批要点，先别打断……\n", offset: i)
            let elapsed = start.duration(to: .now)
            let dt = max(refresh, Double(elapsed.components.seconds) + Double(elapsed.components.attoseconds) / 1e18)
            clock += dt
            meter.frame(at: clock, refresh: refresh)
        }
        meter.stream(false, at: clock)
        meter.frame(at: clock + refresh, refresh: refresh)

        #expect(turnsInvalidated.withLock { $0 } == 0, "流式 chunk 不应触发整表 model.turns / timeline 重建")
        #expect(streamInvalidated.withLock { $0 } == 1)
        #expect(liveTurn.textVersion == 201)
        let segment = try #require(recorded.first)
        #expect(segment["kind"] as? String == "stream")
        #expect(segment["ok"] as? Bool == true)
        #expect(segment["over_2x"] as? Int == 0)
        #expect((segment["hitch_ms_per_s"] as? Double ?? 99) < FrameMeter.maxHitchMsPerSecond)
    }

    @Test func streamScrollThrottleCoalescesBurstChunksAt30Hz() {
        var throttle = ConversationMotion.StreamScrollThrottle(interval: .milliseconds(33))
        let t0 = ContinuousClock.now
        let r0 = throttle.shouldScroll(at: t0)
        let r1 = throttle.shouldScroll(at: t0 + .milliseconds(8))
        let r2 = throttle.shouldScroll(at: t0 + .milliseconds(16))
        let r3 = throttle.shouldScroll(at: t0 + .milliseconds(32))
        let r4 = throttle.shouldScroll(at: t0 + .milliseconds(33))
        #expect(r0 && !r1 && !r2 && !r3 && r4)
        throttle.reset()
        let r5 = throttle.shouldScroll(at: t0 + .milliseconds(34))
        #expect(r5)
    }

    // MARK: X3 — Chat motion refinements (M11..M34) & Reduce Motion

    private func shellSource(_ name: String) throws -> String {
        let file = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell/\(name)")
        return try String(contentsOf: file, encoding: .utf8)
    }

    @Test func chatMotionFilesKeepSourceGuardZeroPlainButtonsAndUseLoadingSlot() throws {
        for name in ["ConversationViews.swift", "ChatImageInput.swift", "MainColumn.swift", "Brand.swift", "WorkViews.swift"] {
            let source = try shellSource(name)
            let violations = try MotionSourceGuard.violations(in: source)
            #expect(violations.isEmpty, "\(name): \(violations.joined(separator: "\n"))")
        }
        for name in ["ConversationViews.swift", "ChatImageInput.swift", "MainColumn.swift", "Brand.swift"] {
            let code = ViewSourceGuard.code(try shellSource(name))
            #expect(!code.contains(".buttonStyle(.plain)"), "\(name) 不应残留裸 .buttonStyle(.plain)")
        }
        let views = ViewSourceGuard.code(try shellSource("ConversationViews.swift"))
        #expect(!views.contains("Task.sleep(for: .milliseconds(300))"), "首读等待统一走 LoadingSlot（M14/M33）")
        #expect(!views.contains("DisclosureGroup("), "聊天与要你定折叠行统一走自定义箭头旋转（M20/M31/M34）")
    }

    @Test func chatMotionM11ThroughM34UseUnifiedMotionDefinitions() throws {
        let views = try shellSource("ConversationViews.swift")
        let images = try shellSource("ChatImageInput.swift")
        let main = try shellSource("MainColumn.swift")
        let brand = try shellSource("Brand.swift")
        let components = try shellSource("Components.swift")

        // M11, M12: sidebar search toggle & keyboard highlight scroll
        #expect(views.contains(".motionPresence(searchOpen, tier: .quick)"))
        #expect(views.contains("withAnimation(Motion.animation(.quick)) { proxy.scrollTo(id) }"))
        #expect(components.contains(".opacity(focused ? 1 : 0)"))
        // M13: the sidebar and decision options share the existing row button states.
        #expect(ButtonFill(selected: true, hovered: true, pressed: true).tier == .instant)
        #expect(ButtonFill(selected: false, hovered: true, pressed: false) == .hovered)
        #expect(ButtonFill(selected: true, hovered: false, pressed: false) == .selected)
        // M14, M15: pinned decisions LoadingSlot + badge popover/number + avatar status dot
        #expect(views.contains(#"LoadingSlot(owner: "decisions-pinned""#))
        #expect(views.contains("Motion.content(.number(Double(count)))"))
        #expect(views.contains(".transition(Motion.popover)"))
        #expect(brand.contains(".transition(Motion.popover)") && brand.contains(".motionPresence(status != nil, tier: .quick)"))
        #expect(brand.contains(".animation(Motion.animation(.micro), value: stroke)"))
        // M16, M17, M25: directional top/bottom banners & header start button presence
        #expect(views.contains(".transition(Motion.banner(.top))"))
        #expect(views.contains(".transition(Motion.banner(.bottom))"))
        #expect(views.contains(".motionPresence(hasFooter, tier: .standard)"))
        #expect(views.contains(".motionPresence(hasRecovered, tier: .standard)"))
        #expect(main.contains(".motionPresence(showsStart, tier: .quick)") && main.contains(".transition(Motion.appear)"))
        // M18: unconfirmed dashed border opacity & echo/picture status rows
        #expect(views.contains(".opacity(unconfirmed ? 1 : 0)") && views.contains(".animation(Motion.animation(.micro), value: unconfirmed)"))
        #expect(views.contains(".animation(Motion.animation(.standard), value: row.echo?.phase)"))
        #expect(views.contains(".animation(Motion.animation(.standard), value: pictureStatus)"))
        // M20, M31, M34: 0.7x exit curve on disclosure collapse + controlled chevron rotation
        #expect(views.components(separatedBy: "withAnimation(Motion.exit(.standard))").count >= 6)
        #expect(views.contains(".motionDisclosureRotation(expanded)"))
        #expect(views.contains(".motionDisclosureRotation(settledExpanded)"))
        #expect(views.contains(".motionDisclosureRotation(candidateDetailShown)"))
        // M21, M22: just the caret fades, and the copy button swaps its confirmation symbol.
        #expect(views.contains(".textRenderer(ReplyCaretOnly())"))
        #expect(views.contains("withAnimation(Motion.exit(.fade))"))
        #expect(views.contains(".animation(Motion.animation(.micro), value: isCopied)"))
        // M23: history picture LoadingSlot + fade inside fixed frame
        #expect(images.contains(#"LoadingSlot(owner: "\(session)-\(ref.id)-\(attempt)""#))
        #expect(images.contains(".animation(Motion.animation(.fade), value: previewVisible)"))
        // M24: new messages capsule rise (disabled under Reduce Motion) + instant-remove appear
        #expect(views.contains(".offset(y: (showsLatest || Motion.reduced) ? 0 : Motion.rise)"))
        #expect(views.contains(".motionPresence(showsLatest, tier: .quick)"))
        #expect(views.contains("if phase == .interacting {") && views.contains("latestScroll = nil") && views.contains("cancelTrailingScroll()"))
        // M26, M27, M28: emphasis micro, draft pictures insert(.quick) + remove button style, stop guard
        #expect(views.contains(".animation(Motion.animation(.micro), value: emphasized)"))
        #expect(views.contains("DraftPictureRemoveButtonStyle()"))
        #expect(views.contains(".transition(Motion.insert(.quick))"))
        #expect(views.contains(".opacity(armed || stopping ? 1 : 0.55)"))
        // M29: in-chat decision drawer + animated height
        #expect(views.contains(".transition(Motion.drawer)") && views.contains(".motionPresence(hasDrawer, tier: .standard)"))
        #expect(views.contains("previous.width == measured.width"))
        #expect(views.contains("withAnimation(Motion.animation(.standard)) { decisionCardSize = measured }"))
        // M30, M32, M33, M34: decisions tab fade, LoadingSlot, in-place departed crossfade, submit spinner, jump highlight
        #expect(views.contains(#"LoadingSlot(owner: "decisions-page""#))
        #expect(views.contains("ForEach(rows, id: \\.decision.id)") && views.contains(".animation(Motion.animation(.standard), value: row.isDeparted)"))
        #expect(views.contains(#"LoadingSlot(owner: decision.id + "-submit""#))
        #expect(views.contains(".animation(Motion.animation(.micro), value: submission.title)"))
        #expect(views.contains(".transition(Motion.insert(.micro))"))
        #expect(views.contains("highlighted: jump?.decisionID == decision.id"))
    }

    @Test func pendingRowKeepsDecisionIdentityWhenCardBecomesDeparted() throws {
        func decision(id: String, state: String, answer: String? = nil) throws -> AnpaiAPI.Decision {
            let payload: [String: Any] = [
                "id": id, "context": "标题\n正文", "options": ["A", "B"], "recommend": "A", "state": state,
                "action": NSNull(), "action_approve_option": NSNull(),
                "answer": answer ?? NSNull(), "answered_by": answer != nil ? "local" : NSNull(),
                "answered_via": answer != nil ? "mac_signed" : NSNull(),
            ]
            return try JSONDecoder().decode(AnpaiAPI.Decision.self, from: JSONSerialization.data(withJSONObject: payload))
        }
        let open = try decision(id: "d1", state: "open")
        let answered = try decision(id: "d1", state: "answered", answer: "A")
        let expired = try decision(id: "d1", state: "expired")

        let before = DecisionRow.pendingRows([open], kept: ["d1"])
        let afterAnswer = DecisionRow.pendingRows([answered], kept: ["d1"])
        let afterExpire = DecisionRow.pendingRows([expired], kept: ["d1"])

        #expect(before.count == 1 && !before[0].isDeparted && before[0].decision.id == "d1")
        #expect(afterAnswer.count == 1 && afterAnswer[0].isDeparted && afterAnswer[0].decision.id == "d1")
        #expect(afterExpire.count == 1 && afterExpire[0].isDeparted && afterExpire[0].decision.id == "d1")
        #expect(before[0].id != afterAnswer[0].id)
    }

    @Test func reduceMotionDegradesEveryChatMotionUseWithoutDisplacement() {
        let shared = MotionSwitch.shared
        let before = shared.override
        defer { shared.override = before }

        shared.override = false
        #expect(Motion.animation(.instant) != nil)
        #expect(Motion.animation(.quick) != nil)
        #expect(Motion.exit(.quick) != nil)
        #expect(Motion.animation(.standard) != nil)
        #expect(Motion.exit(.standard) != nil)
        #expect(Motion.scroll != nil)
        #expect(Motion.travels)

        shared.override = true
        #expect(Motion.animation(.instant) == nil)
        #expect(Motion.animation(.quick) == nil)
        #expect(Motion.exit(.quick) == nil)
        #expect(Motion.animation(.standard) == nil)
        #expect(Motion.exit(.standard) == nil)
        #expect(Motion.scroll == nil)
        #expect(!Motion.travels)
        // Pure color/opacity fades stay active under Reduce Motion.
        #expect(Motion.animation(.micro) != nil)
        #expect(Motion.animation(.fade) != nil)
        let micro = Motion.Curve(shape: .easeOut, duration: 0.12)
        #expect(Motion.describe(.directionalBanner(.top), reduced: true) == .passage(.fadeIn(micro)))
        #expect(Motion.describe(.directionalBanner(.bottom), reduced: true) == .passage(.fadeIn(micro)))
        #expect(Motion.describe(.drawer, reduced: true) == .passage(.fadeIn(micro)))
        #expect(Motion.describe(.popover, reduced: true) == .passage(.fade))
        #expect(Motion.describe(.insert(.quick), reduced: true) == .passage(.fadeIn(micro)))
        #expect(Motion.describe(.content(.number(3)), reduced: true) == .swap(.identity))
        #expect(Motion.describe(.content(.symbol), reduced: true) == .swap(.identity))
        #expect(Motion.describe(.content(.text), reduced: true) == .swap(.opacity))
    }

    @Test func chatAndDecisionsViewsRenderCleanlyInNormalAndReducedMotion() throws {
        let shared = MotionSwitch.shared
        let before = shared.override
        defer { shared.override = before }

        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-only\n".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        defer { try? FileManager.default.removeItem(at: token) }
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:9")!, tokenFile: token,
                                   transport: OfflineChatMotionTransport())
        let model = ConversationModel(client: client, proof: HumanProofBridge(socketPath: "unused"))
        let bot = try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: [
            "id": "b1", "name": "主管", "avatar": "circle", "type": "supervisor", "mode": "resident", "version": 1,
            "executors": [], "studio": "ai", "brief": "测试简介",
            "listen": ["version": 1, "rules": []], "trust": "owner",
        ]))
        let session = try JSONDecoder().decode(AnpaiAPI.Session.self, from: JSONSerialization.data(withJSONObject: [
            "id": "s1", "bot_id": "b1", "bot_version": 1, "cli": "fake", "cli_session_id": "c1",
            "state": "idle", "origin": "human", "workdir": "ui", "started_at": "2026-12-17T09:00:00Z",
        ]))
        let openDecision = try JSONDecoder().decode(AnpaiAPI.Decision.self, from: JSONSerialization.data(withJSONObject: [
            "id": "d1", "context": "发布前要不要先备份？\n这是依据说明。", "options": ["先备份", "直接发"],
            "recommend": "先备份", "state": "open",
            "action": NSNull(), "action_approve_option": NSNull(),
            "answer": NSNull(), "answered_by": NSNull(), "answered_via": NSNull(),
        ]))
        let settledDecision = try JSONDecoder().decode(AnpaiAPI.Decision.self, from: JSONSerialization.data(withJSONObject: [
            "id": "d2", "context": "旧决定标题\n说明", "options": ["A", "B"],
            "recommend": "A", "state": "answered", "action": NSNull(), "action_approve_option": NSNull(),
            "answer": "A", "answered_by": "local", "answered_via": "mac_signed",
        ]))
        model.bots = [bot]
        model.sessions = [session]
        model.selectedBotID = "b1"
        model.selectedSessionID = "s1"
        model.connection = .connected
        model.unreadableMessages = 1
        model.decisions = [openDecision, settledDecision]
        model.history = [.init(id: "m1", text: "你好", outgoing: true)]

        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        func axIDs(in root: Any) -> Set<String> {
            var found = Set<String>()
            func walk(_ element: Any, _ depth: Int) {
                guard depth < 60 else { return }
                let node = element as AnyObject
                if let id = node.accessibilityIdentifier?(), !id.isEmpty { found.insert(id) }
                for child in (node.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
            }
            walk(root, 0)
            return found
        }

        for reduced in [false, true] {
            shared.override = reduced
            let chatHost = NSHostingView(rootView: ConversationView(model: model, projectName: "安排"))
            chatHost.frame = NSRect(x: 0, y: 0, width: 900, height: 700)
            chatHost.layoutSubtreeIfNeeded()
            let chatIDs = axIDs(in: chatHost)
            #expect(chatIDs.contains("conversation-banner"), "reduced=\(reduced)")
            #expect(chatIDs.contains("conversation-composer"), "reduced=\(reduced)")
            #expect(chatIDs.contains("conversation-send"), "reduced=\(reduced)")

            model.focusedDecisionID = "d2"
            let decisionsHost = NSHostingView(rootView: DecisionsView(model: model, projectName: "安排"))
            decisionsHost.frame = NSRect(x: 0, y: 0, width: 900, height: 700)
            decisionsHost.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
            decisionsHost.layoutSubtreeIfNeeded()
            let decisionIDs = axIDs(in: decisionsHost)
            #expect(decisionIDs.contains("decisions-tab-open"), "reduced=\(reduced)")
            #expect(decisionIDs.contains("decisions-tab-settled"), "reduced=\(reduced)")
            #expect(model.focusedDecisionID == nil, "事件跳转应消费 focusedDecisionID (reduced=\(reduced))")
        }
    }
}

private struct OfflineChatMotionTransport: APITransport {
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) { throw URLError(.notConnectedToInternet) }
}
