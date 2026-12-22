import AppKit
import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

// 34-B: the roster row of a staff member shows what it is running, the supervisor's conversation
// shows its staff's runs, and a status read that failed once never leaves its line spinning.

private func decoded<T: Decodable>(_ type: T.Type, _ object: Any) throws -> T {
    try JSONDecoder().decode(type, from: JSONSerialization.data(withJSONObject: object))
}
private func bot(_ id: String = "bot", type: String = "lead", brief: String = "fixture",
                 executors: [[String: String]]? = nil) throws -> AnpaiAPI.Bot {
    try decoded(AnpaiAPI.Bot.self, [
        "id": id, "name": id == "bot" ? "主管" : "员工" + id, "avatar": "circle", "type": type, "mode": "resident",
        "executors": executors ?? [["cli": "fake", "model": "fake", "effort": "high"]],
        "studio": "fixture", "brief": brief, "listen": ["version": 1, "rules": []], "trust": "owner", "version": 1,
    ])
}
private func session(_ id: String = "s1", bot: String = "bot", state: String = "idle",
                     started: String = "2026-12-22T10:00:00Z") throws -> AnpaiAPI.Session {
    try decoded(AnpaiAPI.Session.self, [
        "id": id, "bot_id": bot, "bot_version": 1, "cli": "codex", "cli_session_id": "native",
        "state": state, "origin": "dispatch", "workdir": "fixture", "started_at": started,
    ])
}
private func taskJSON(_ id: String, owner: String, state: String = "running", revision: Int = 1) -> [String: Any] {
    ["title": "修好登录页", "owner_bot": owner, "change": false, "line_id": NSNull(), "graph_ref": NSNull(),
     "id": id, "state": state, "evidence": [], "external_ref": NSNull(), "created_by": "bot", "revision": revision]
}
private func runJSON(_ id: String, task: String, executor: String, session: String, status: String) -> [String: Any] {
    ["task_id": task, "executor": executor, "model": "gpt-6.3-astra", "effort": "high", "id": id, "status": status,
     "tokens_in": NSNull(), "tokens_out": NSNull(), "out_dir": "runs/" + id, "verdict": "pending",
     "session_id": session, "bot_version": 1, "task_revision": 1]
}
private func streamEvent(_ seq: Int, _ type: String, _ data: [String: Any]) throws -> APIStream.Update {
    .event(try decoded(AnpaiAPI.StreamEvent.self, ["version": 1, "epoch": "e", "seq": seq, "type": type, "data": data]))
}
private func outputEvent(_ seq: Int) throws -> APIStream.Update {
    try streamEvent(seq, "session.output", ["session_id": "s1", "chunk": "好", "offset": 0, "turn_id": "t1", "late": false])
}

private actor NoProof: HumanProofProviding {
    func answer(decisionID: String, answer: String) async throws -> String { throw HumanProofError.unavailable }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { throw HumanProofError.unavailable }
}

private enum Fixture {
    /// A model on a transport that answers nothing, with its token file removed at the end.
    @MainActor static func model(_ transport: any APITransport) throws -> (ConversationModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-only".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        return (ConversationModel(client: client, proof: NoProof()), token)
    }
}

private struct OfflineTransport: APITransport {
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) { throw URLError(.notConnectedToInternet) }
}

/// The turn-status reads of one turn. The first `failures` reads are lost; a held read waits for the test.
private actor TurnStatusTransport: APITransport {
    private(set) var turnReads = 0
    private var failures = 0
    private var hold = false
    var state = "succeeded"
    let parked = TestLatch()
    private let release = TestLatch()
    func failNext(_ count: Int) { failures = count }
    func holdFollowing() { hold = true }
    func releaseParked() { release.open() }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = request.url!
        let ok = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
        if url.path.contains("/turns/") {
            turnReads += 1
            if failures > 0 { failures -= 1; throw URLError(.networkConnectionLost) }
            if hold {
                hold = false
                parked.open()
                try await release.wait()
            }
            let body = try JSONSerialization.data(withJSONObject: [
                "id": "t1", "session_id": "s1", "state": state, "started_at": "2026-11-09T00:00:00Z"])
            return (body, ok)
        }
        if url.path.hasSuffix("/messages") {
            return (try JSONSerialization.data(withJSONObject: ["items": [], "next_after": NSNull()]), ok)
        }
        throw URLError(.badServerResponse)
    }
}

/// Serves `GET /v1/tasks/{id}/runs` from what the test staged, and an empty history.
private actor RunsTransport: APITransport {
    private var runs: [String: [[String: Any]]] = [:]
    private(set) var runReads: [String] = []
    func stage(_ rows: [[String: Any]], for task: String) { runs[task] = rows }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = request.url!
        let ok = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
        let parts = url.path.split(separator: "/").map(String.init)
        if parts.count == 4, parts[0] == "v1", parts[1] == "tasks", parts[3] == "runs" {
            runReads.append(parts[2])
            return (try JSONSerialization.data(withJSONObject: ["items": runs[parts[2]] ?? [], "next_after": NSNull()]), ok)
        }
        if url.path.hasSuffix("/messages") {
            return (try JSONSerialization.data(withJSONObject: ["items": [], "next_after": NSNull()]), ok)
        }
        throw URLError(.badServerResponse)
    }
}

@MainActor private func barHost(_ model: ConversationModel) -> NSHostingView<some View> {
    NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
    let host = NSHostingView(rootView: SupervisorWorkersBar(model: model).frame(width: 640))
    host.frame = NSRect(x: 0, y: 0, width: 640, height: 160)
    return host
}

@MainActor private func identifiers(_ host: NSView) -> Set<String> {
    host.layoutSubtreeIfNeeded()
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
    host.layoutSubtreeIfNeeded()
    var ids: Set<String> = []
    func visit(_ node: AnyObject, _ depth: Int) {
        guard depth < 50 else { return }
        if let id = node.accessibilityIdentifier?(), !id.isEmpty { ids.insert(id) }
        for child in (node.accessibilityChildren?() ?? nil) ?? [] { visit(child as AnyObject, depth + 1) }
    }
    visit(host, 0)
    return ids
}

extension ConversationTests {
    // MARK: 「正在重新查这一轮的状态…」 never outlives the turn

    /// One lost read raises the line; the next read, whatever it says, takes it down. The poll
    /// ends on `succeeded` and leaves nothing behind.
    @Test func aLostStatusReadClearsItsLineOnceTheNextReadComesBack() async throws {
        let transport = TurnStatusTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.bots = [try bot()]
        model.sessions = [try session()]
        model.selectedBotID = "bot"; model.selectedSessionID = "s1"; model.connection = .connected
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await transport.failNext(1)
        await transport.holdFollowing()
        model.apply(try outputEvent(1))
        // The held read is the second one: the first was lost, and its line is up.
        try await transport.parked.wait()
        #expect(model.chatFooter == ConversationModel.turnStatusNotice)
        #expect(model.message == ConversationModel.turnStatusNotice)
        await transport.releaseParked()
        try await BoundedWait.until("the poll to end on succeeded") { await model.waitForPolls() }
        #expect(model.chatFooter == nil && model.footerMessage == nil && model.conversationMessage == nil)
        #expect(model.turns.first?.state == "succeeded")
        #expect(await transport.turnReads == 2)
    }

    /// A turn that settles from the stream, or a session that comes to rest, takes the line down
    /// while the poll is still waiting on its next read.
    @Test func aSettledTurnOrARestingSessionTakesTheStatusLineDown() async throws {
        for settlesTurn in [false, true] {
            let transport = TurnStatusTransport()
            let (model, token) = try Fixture.model(transport)
            defer { try? FileManager.default.removeItem(at: token) }
            model.bots = [try bot()]
            model.sessions = [try session(state: "busy")]
            model.selectedBotID = "bot"; model.selectedSessionID = "s1"; model.connection = .connected
            model.turns = [.init(id: "t1", sessionID: "s1")]
            await transport.failNext(1)
            await transport.holdFollowing()
            model.apply(try outputEvent(1))
            try await transport.parked.wait()
            #expect(model.chatFooter == ConversationModel.turnStatusNotice)
            if settlesTurn {
                model.apply(try streamEvent(2, "session.turn_event", [
                    "session_id": "s1", "turn_id": "t1", "kind": "done", "late": false, "payload": [:],
                    "ended_at": "2026-11-09T00:00:30Z", "duration_ms": 30000,
                ]))
            } else {
                model.apply(try streamEvent(2, "session.state", [
                    "id": "s1", "bot_id": "bot", "bot_version": 1, "cli": "codex", "cli_session_id": "native",
                    "state": "idle", "origin": "human", "workdir": "fixture", "started_at": "2026-11-09T00:00:00Z",
                ]))
            }
            #expect(model.chatFooter == nil)
            await transport.releaseParked()
            try await BoundedWait.until("the poll to end") { await model.waitForPolls() }
            #expect(model.chatFooter == nil)
        }
    }

    /// Whatever else happens, the line belongs to a turn still live: another conversation shows
    /// nothing of it, and a turn that settled without the notice being cleared takes it down.
    @Test func theStatusLineStaysWithItsLiveTurnAndNowhereElse() async throws {
        let transport = TurnStatusTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.bots = [try bot()]
        model.sessions = [try session(state: "busy"), try session("s2")]
        model.selectedBotID = "bot"; model.selectedSessionID = "s1"; model.connection = .connected
        model.turns = [.init(id: "t1", sessionID: "s1")]
        await transport.failNext(1)
        await transport.holdFollowing()
        model.apply(try outputEvent(1))
        try await transport.parked.wait()
        #expect(model.chatFooter == ConversationModel.turnStatusNotice)
        // Another conversation of the same supervisor shows nothing of it.
        model.selectSession("s2", load: false)
        #expect(model.chatFooter == nil)
        model.selectSession("s1", load: false)
        #expect(model.chatFooter == ConversationModel.turnStatusNotice)
        // The turn settles without the notice being cleared, as a missed event would leave it: the
        // conversation has no live turn and never shows the line.
        model.turns[0].state = "succeeded"
        #expect(model.chatFooter == nil)
        await transport.releaseParked()
        try await BoundedWait.until("the poll to end") { await model.waitForPolls() }
        #expect(model.chatFooter == nil)
    }

    // MARK: The roster row of a staff member

    /// A staff member's second line is its live state, else the CLI and model it runs on or its
    /// role. Its `brief`, a path in the skills directory, never reaches the row.
    @Test func staffRowsShowTheirLiveStateAndNeverTheirBriefPath() async throws {
        let transport = RunsTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let path = "ai/01.assets/skills/dispatch/worker-rules/SKILL.md"
        let lead = try bot("lead", type: "supervisor", brief: path)
        let coder = try bot("w1", type: "worker", brief: path, executors: [["cli": "codex", "model": "gpt-6.3-astra", "effort": "high"]])
        let reviewer = try bot("w2", type: "reviewer", brief: path, executors: [])
        let unknownCLI = try bot("w3", type: "worker", brief: path, executors: [["cli": "some-cli", "model": "", "effort": "low"]])
        model.bots = [lead, coder, reviewer, unknownCLI]
        model.selectedBotID = "lead"; model.connection = .connected

        let idle = model.detail(for: coder)
        #expect(idle.line == "Codex · gpt-6.3-astra" && idle.status == nil && !idle.answering && idle.time == nil)
        #expect(model.detail(for: reviewer).line == "验收员")
        #expect(model.detail(for: unknownCLI).line == "some-cli")
        #expect(!model.detail(for: coder).line.contains("ai/01.assets") && !model.detail(for: reviewer).line.contains("ai/01.assets"))
        // A supervisor keeps its own row: the last reply, never a worker line.
        #expect(model.detail(for: lead).line == path && model.workerActivity(for: "lead") == .idle)

        // A busy session with no known run is work.
        model.sessions = [try session("s1", bot: "w1", state: "busy")]
        let busy = model.detail(for: coder)
        #expect(busy.line == "正在干活" && busy.status == "running")
        #expect(model.workerActivity(for: "w1").phase == .running && model.workerActivity(for: "w1").runID == nil)
        // A starting one too.
        model.sessions = [try session("s1", bot: "w1", state: "starting")]
        #expect(model.detail(for: coder).line == "正在干活")
        // A session the service cannot confirm asks for attention.
        model.sessions = [try session("s1", bot: "w1", state: "unknown")]
        let unknown = model.detail(for: coder)
        #expect(unknown.line == "超时待确认" && unknown.status == "unknown")

        // A run the task list names: the roster reads the task's runs once per update.
        model.sessions = [try session("s1", bot: "w1", state: "busy")]
        await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
        model.apply(try streamEvent(1, "task.updated", taskJSON("t1", owner: "lead")))
        await model.waitForWorkerRuns()
        let running = model.detail(for: coder)
        #expect(running.line == "正在干活 · 修好登录页" && running.status == "running")
        #expect(model.workerActivity(for: "w1").taskID == "t1" && model.workerActivity(for: "w1").sessionID == "s1")
        // The same task again is read once more: a new run may have started under the same revision.
        model.apply(try streamEvent(2, "task.updated", taskJSON("t1", owner: "lead")))
        await model.waitForWorkerRuns()
        #expect(await transport.runReads == ["t1", "t1"])
        // A failed run under a task the supervisor still has `running`.
        await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "failed")], for: "t1")
        model.apply(try streamEvent(3, "run.finished", runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "failed")))
        model.sessions = []
        let failed = model.detail(for: coder)
        #expect(failed.line == "运行失败 · 修好登录页" && failed.status == "failed")
        // Once the supervisor moves the task on, the row is at rest again.
        model.apply(try streamEvent(4, "task.updated", taskJSON("t1", owner: "lead", state: "waiting")))
        #expect(model.detail(for: coder).line == "Codex · gpt-6.3-astra" && model.detail(for: coder).status == nil)
        // A run the service could not confirm.
        model.apply(try streamEvent(5, "task.updated", taskJSON("t1", owner: "lead")))
        await model.waitForWorkerRuns()
        model.apply(try streamEvent(6, "run.finished", runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "unknown")))
        let unconfirmed = model.detail(for: coder)
        #expect(unconfirmed.line == "超时待确认 · 修好登录页" && unconfirmed.status == "unknown")
        // A title with line breaks and control characters is cleaned and cut for one line.
        #expect(WorkerActivity.shortTitle(String(repeating: "长", count: 60)) == String(repeating: "长", count: 40) + "…")
        #expect(WorkerActivity.shortTitle("  修好\n\t登录页  ") == "修好 登录页")
        // The other staff stay at rest: nothing of theirs ran.
        #expect(model.workerActivity(for: "w2") == .idle && model.detail(for: reviewer).status == nil)
    }

    // MARK: The supervisor's live bar

    /// Only the open supervisor's own tasks are shown, newest run of each `running` task, running
    /// first, then what waits, then what just finished. A card opens that person at the run's session.
    @Test func theSupervisorBarShowsItsOwnRunsInOrderAndOpensTheWorkerThere() async throws {
        let transport = RunsTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let lead = try bot("bot", type: "lead")
        let other = try bot("lead2", type: "supervisor")
        let coder = try bot("w1", type: "worker", executors: [["cli": "codex", "model": "gpt-6.3-astra", "effort": "high"]])
        let checker = try bot("w2", type: "reviewer", executors: [])
        model.bots = [lead, other, coder, checker]
        model.sessions = [try session("s1", bot: "w1", state: "busy", started: "2026-12-22T09:30:00Z"),
                          try session("s2", bot: "w2", state: "idle")]
        model.selectedBotID = "bot"; model.connection = .connected
        #expect(model.supervisorRuns().isEmpty)

        await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
        await transport.stage([runJSON("r2", task: "t2", executor: "w2", session: "s2", status: "failed")], for: "t2")
        await transport.stage([runJSON("r3", task: "t3", executor: "w1", session: "s1", status: "done")], for: "t3")
        await transport.stage([runJSON("r9", task: "t9", executor: "w2", session: "s2", status: "running")], for: "t9")
        await transport.stage([runJSON("r5", task: "t5", executor: "w1", session: "s1", status: "unknown")], for: "t5")
        for (seq, id, owner, state) in [(1, "t1", "bot", "running"), (2, "t2", "bot", "running"), (3, "t3", "bot", "running"),
                                        (4, "t9", "lead2", "running"), (5, "t4", "bot", "waiting"), (6, "t5", "bot", "running")] {
            model.apply(try streamEvent(seq, "task.updated", taskJSON(id, owner: owner, state: state)))
        }
        await model.waitForWorkerRuns()
        let runs = model.supervisorRuns()
        // Every supervisor's `running` task is read once, whoever is open; t4 left `running` and is not.
        #expect(await transport.runReads.sorted() == ["t1", "t2", "t3", "t5", "t9"])
        // r3 ended before this window opened, so it is not "just finished" yet. Running first; then
        // what waits, unknown and failed alike; each in a fixed order.
        #expect(runs.map(\.id) == ["r1", "r2", "r5"])
        #expect(runs.map(\.kind) == [.running, .failed, .unknown])
        #expect(runs.allSatisfy { $0.task.owner_bot == "bot" })
        #expect(SupervisorRun.summary(runs) == "手下动态 · 1 位在干活 · 1 项超时待确认 · 1 项运行失败")

        // The stream's own record of r3's end makes it the one that just finished, after the rest.
        model.apply(try streamEvent(7, "run.finished", runJSON("r3", task: "t3", executor: "w1", session: "s1", status: "done")))
        let after = model.supervisorRuns()
        #expect(after.map(\.id) == ["r1", "r2", "r5", "r3"])
        #expect(after.last?.kind == .done && after.last?.finishedAt != nil)
        #expect(SupervisorRun.summary(after) == "手下动态 · 1 位在干活 · 1 项超时待确认 · 1 项运行失败 · 1 项刚完成")
        let anHourAgo = ISO8601DateFormatter().string(from: model.currentTime.addingTimeInterval(-3600))
        #expect(after.first?.time(sessionStartedAt: anHourAgo, now: model.currentTime) != nil)
        #expect(after.first?.time(sessionStartedAt: nil, now: model.currentTime) == nil)

        // A staff member's conversation is not a supervisor's: no bar there.
        model.selectedBotID = "w1"
        #expect(model.supervisorRuns().isEmpty)
        model.selectedBotID = "lead2"
        let foreign = model.supervisorRuns()
        #expect(foreign.map(\.id) == ["r9"] && foreign.first?.task.owner_bot == "lead2")

        // The card opens the person at the run's own session.
        model.selectedBotID = "bot"
        model.openWorker(botID: "w1", sessionID: "s1")
        #expect(model.selectedBotID == "w1" && model.selectedSessionID == "s1")
        // A session the list does not have opens the person's own latest conversation.
        model.openWorker(botID: "w2", sessionID: "not-there")
        #expect(model.selectedBotID == "w2" && model.selectedSessionID == "s2")

        // The bar draws one control per run and a toggle; nothing while nothing runs.
        model.selectedBotID = "bot"
        let ids = identifiers(barHost(model))
        #expect(ids.isSuperset(of: ["supervisor-workers", "supervisor-workers-toggle", "supervisor-worker-r1",
                                    "supervisor-worker-r5", "supervisor-worker-r2", "supervisor-worker-r3"]))
        model.selectedBotID = "w1"
        #expect(identifiers(barHost(model)).isEmpty)
    }

    /// While the service is away nothing is read, and the runs of a task are read once per revision,
    /// never once per person.
    @Test func workerRunsAreNotReadWhileOfflineAndOncePerTask() async throws {
        let transport = RunsTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.bots = [try bot("bot", type: "lead"), try bot("w1", type: "worker"), try bot("w2", type: "worker")]
        model.connection = .unavailable
        await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
        model.apply(try streamEvent(1, "task.updated", taskJSON("t1", owner: "bot")))
        await model.waitForWorkerRuns()
        #expect(await transport.runReads.isEmpty && model.supervisorRuns().isEmpty)
        model.connection = .connected
        model.refreshWorkerRuns()
        await model.waitForWorkerRuns()
        #expect(await transport.runReads == ["t1"])
        // Thirteen staff under one supervisor, one task: still one read.
        model.bots += try (2...13).map { try bot("w\($0)", type: "worker") }
        model.selectedBotID = "bot"
        model.refreshWorkerRuns()
        await model.waitForWorkerRuns()
        #expect(await transport.runReads == ["t1"])
        #expect(model.supervisorRuns().map(\.id) == ["r1"])
    }
}
