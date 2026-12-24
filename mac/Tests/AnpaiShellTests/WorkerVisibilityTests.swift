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
private func taskJSON(_ id: String, owner: String, state: String = "running", revision: Int = 1,
                      title: String = "修好登录页") -> [String: Any] {
    ["title": title, "owner_bot": owner, "change": false, "line_id": NSNull(), "graph_ref": NSNull(),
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

/// The turn-status reads of one turn. The first `failures` reads are lost; a held read waits for the
/// test, and is lost too if the test says so.
private actor TurnStatusTransport: APITransport {
    private(set) var turnReads = 0
    private var failures = 0
    private var hold = false
    private var loseHeld = false
    var state = "succeeded"
    let parked = TestLatch()
    private let release = TestLatch()
    func failNext(_ count: Int) { failures = count }
    func holdFollowing() { hold = true }
    func loseHeldRead() { loseHeld = true }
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
                if loseHeld { throw URLError(.networkConnectionLost) }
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

/// Serves `GET /v1/tasks/{id}/runs` from what the test staged, and an empty history. A held read
/// waits for the test and answers what was staged when it was asked, as a slow service would.
private actor RunsTransport: APITransport {
    private var runs: [String: [[String: Any]]] = [:]
    private(set) var runReads: [String] = []
    private var held: Set<String> = []
    private var parked = TestLatch()
    private var gate = TestLatch()
    func stage(_ rows: [[String: Any]], for task: String) { runs[task] = rows }
    func holdNext(of task: String) { held.insert(task); parked = TestLatch(); gate = TestLatch() }
    func waitParked() async throws { try await parked.wait() }
    func releaseParked() { gate.open() }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = request.url!
        let ok = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
        let parts = url.path.split(separator: "/").map(String.init)
        if parts.count == 4, parts[0] == "v1", parts[1] == "tasks", parts[3] == "runs" {
            runReads.append(parts[2])
            let rows = runs[parts[2]] ?? []
            if held.remove(parts[2]) != nil {
                let parked = self.parked, gate = self.gate
                parked.open()
                try await gate.wait()
            }
            return (try JSONSerialization.data(withJSONObject: ["items": rows, "next_after": NSNull()]), ok)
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

/// The accessibility label of the element with this identifier, drawn windowless.
@MainActor private func label(_ identifier: String, in host: NSView) -> String? {
    host.layoutSubtreeIfNeeded()
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
    var found: String?
    func visit(_ node: AnyObject, _ depth: Int) {
        guard depth < 50, found == nil else { return }
        if node.accessibilityIdentifier?() == identifier {
            found = node.accessibilityLabel?()
            return
        }
        for child in (node.accessibilityChildren?() ?? nil) ?? [] { visit(child as AnyObject, depth + 1) }
    }
    visit(host, 0)
    return found
}

/// The idle session the stream sends for `s1` of `bot`.
private func idleSessionJSON() -> [String: Any] {
    ["id": "s1", "bot_id": "bot", "bot_version": 1, "cli": "codex", "cli_session_id": "native",
     "state": "idle", "origin": "human", "workdir": "fixture", "started_at": "2026-11-09T00:00:00Z"]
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
        model.sessions = [try session(state: "busy")]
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
                model.apply(try streamEvent(2, "session.state", idleSessionJSON()))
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

    /// A read still away when the turn settles or the session comes to rest, and then lost, does
    /// not put the line back: the loop ends there, with nothing left to ask.
    @Test func aLostReadAfterTheTurnSettledEndsThePollWithoutTheLine() async throws {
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
            await transport.loseHeldRead()
            model.apply(try outputEvent(1))
            try await transport.parked.wait()
            #expect(model.chatFooter == ConversationModel.turnStatusNotice)
            // While the second read is held, the stream settles the turn, or the session comes to rest.
            if settlesTurn { model.applyTurnState(session: "s1", turn: "t1", state: "succeeded") }
            else { model.apply(try streamEvent(2, "session.state", idleSessionJSON())) }
            #expect(model.chatFooter == nil)
            // The held read is lost after all.
            await transport.releaseParked()
            try await BoundedWait.until("the poll to end") { await model.waitForPolls() }
            #expect(model.chatFooter == nil && model.footerMessage == nil && model.message == nil)
            #expect(await transport.turnReads == 2)
        }
    }

    // MARK: The roster row of a staff member

    /// A staff member's second line is its clean model name + Chinese thinking effort (with brand
    /// logo), never its CLI name, task summary or brief path. Its live activity still drives the
    /// avatar mark (`running`, `unknown`, `failed`, or nil).
    @Test func staffRowsShowCleanModelAndEffortAndTrackLiveStatusWithoutBriefPath() async throws {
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
        #expect(idle.line == "gpt-6.3-astra · 高" && idle.modelBrand == .openai && idle.status == nil && !idle.answering && idle.time == nil)
        #expect(!idle.line.contains("Codex"))
        #expect(model.detail(for: reviewer).line == "验收员" && model.detail(for: reviewer).modelBrand == nil)
        #expect(model.detail(for: unknownCLI).line == "执行员" && model.detail(for: unknownCLI).modelBrand == nil)
        #expect(!model.detail(for: coder).line.contains("ai/01.assets") && !model.detail(for: reviewer).line.contains("ai/01.assets"))
        // A supervisor keeps its own row: the last reply, never a worker line.
        #expect(model.detail(for: lead).line == path && model.workerActivity(for: "lead") == .idle)

        // A busy session with no known run sets status = running while line stays clean model+effort.
        model.sessions = [try session("s1", bot: "w1", state: "busy")]
        let busy = model.detail(for: coder)
        #expect(busy.line == "gpt-6.3-astra · 高" && busy.status == "running")
        #expect(model.workerActivity(for: "w1").phase == .running && model.workerActivity(for: "w1").runID == nil)
        // A starting one too.
        model.sessions = [try session("s1", bot: "w1", state: "starting")]
        #expect(model.detail(for: coder).status == "running")
        // A session the service cannot confirm asks for attention via status without polluting line 2.
        model.sessions = [try session("s1", bot: "w1", state: "unknown")]
        let unknown = model.detail(for: coder)
        #expect(unknown.line == "gpt-6.3-astra · 高" && unknown.status == "unknown")

        // A run the task list names: the roster reads the task's runs once per update.
        model.sessions = [try session("s1", bot: "w1", state: "busy")]
        await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
        model.apply(try streamEvent(1, "task.updated", taskJSON("t1", owner: "lead")))
        await model.waitForWorkerRuns()
        let running = model.detail(for: coder)
        #expect(running.line == "gpt-6.3-astra · 高" && running.status == "running")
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
        #expect(failed.line == "gpt-6.3-astra · 高" && failed.status == "failed")
        // Once the supervisor moves the task on, the row is at rest again.
        model.apply(try streamEvent(4, "task.updated", taskJSON("t1", owner: "lead", state: "waiting")))
        #expect(model.detail(for: coder).line == "gpt-6.3-astra · 高" && model.detail(for: coder).status == nil)
        // A run the service could not confirm.
        model.apply(try streamEvent(5, "task.updated", taskJSON("t1", owner: "lead")))
        await model.waitForWorkerRuns()
        model.apply(try streamEvent(6, "run.finished", runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "unknown")))
        let unconfirmed = model.detail(for: coder)
        #expect(unconfirmed.line == "gpt-6.3-astra · 高" && unconfirmed.status == "unknown")
        // A title with line breaks and control characters uses the first meaningful line and compresses concisely.
        #expect(WorkerActivity.shortTitle(String(repeating: "长", count: 60)) == String(repeating: "长", count: 7) + "…")
        #expect(WorkerActivity.shortTitle("  修好\n\t登录页  ") == "修好")
        // The other staff stay at rest: nothing of theirs ran.
        #expect(model.workerActivity(for: "w2") == .idle && model.detail(for: reviewer).status == nil)
    }

    /// Only a person's latest session speaks. An older one the service never confirmed does not hold
    /// the person once a newer one is at rest; a latest one that is busy or unconfirmed still does.
    @Test func aWorkerRowFollowsItsLatestSessionOnly() async throws {
        let transport = RunsTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let coder = try bot("w1", type: "worker", executors: [["cli": "codex", "model": "gpt-6.3-astra", "effort": "high"]])
        model.bots = [try bot("bot", type: "lead"), coder]
        model.selectedBotID = "bot"; model.connection = .connected
        let older = "2026-12-22T08:00:00Z", newer = "2026-12-22T09:00:00Z"
        // An older session left `unknown`, then a newer one at rest.
        model.sessions = [try session("s1", bot: "w1", state: "unknown", started: older),
                          try session("s2", bot: "w1", state: "idle", started: newer)]
        let atRest = model.detail(for: coder)
        #expect(atRest.line == "gpt-6.3-astra · 高" && atRest.status == nil)
        #expect(model.workerActivity(for: "w1") == .idle)
        // The other way round: the latest session is the one nobody confirmed.
        model.sessions = [try session("s1", bot: "w1", state: "idle", started: older),
                          try session("s2", bot: "w1", state: "unknown", started: newer)]
        #expect(model.detail(for: coder).line == "gpt-6.3-astra · 高" && model.detail(for: coder).status == "unknown")
        // The latest session busy without a known run is work; a busy one that is not the latest is not,
        // until its run is known.
        model.sessions = [try session("s1", bot: "w1", state: "busy", started: older),
                          try session("s2", bot: "w1", state: "idle", started: newer)]
        #expect(model.detail(for: coder).status == nil)
        model.sessions = [try session("s1", bot: "w1", state: "idle", started: older),
                          try session("s2", bot: "w1", state: "busy", started: newer)]
        #expect(model.detail(for: coder).line == "gpt-6.3-astra · 高" && model.detail(for: coder).status == "running")
        model.sessions = [try session("s1", bot: "w1", state: "busy", started: older),
                          try session("s2", bot: "w1", state: "idle", started: newer)]
        await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
        model.apply(try streamEvent(1, "task.updated", taskJSON("t1", owner: "bot")))
        await model.waitForWorkerRuns()
        #expect(model.detail(for: coder).line == "gpt-6.3-astra · 高" && model.detail(for: coder).status == "running")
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

        // The minimal tile strip shows ONLY active `.running` runs (done/failed/unknown leave immediately).
        model.selectedBotID = "bot"
        let tiles = model.supervisorWorkerTiles(dark: false)
        #expect(tiles.map(\.id) == ["r1"])
        #expect(tiles.map(\.name) == ["员工w1"])
        #expect(tiles.map(\.statusMark) == ["running"])
        #expect(tiles.allSatisfy { $0.kind == .running && $0.summary == "修好登录页" && $0.fullTitle == "修好登录页" })
        let ids = identifiers(barHost(model))
        #expect(ids.isSuperset(of: ["supervisor-workers", "supervisor-worker-r1"]))
        #expect(!ids.contains("supervisor-worker-r2") && !ids.contains("supervisor-worker-r5")
                && !ids.contains("supervisor-worker-r3") && !ids.contains("supervisor-workers-toggle"))

        // Once the last running run finishes, the top bar empties and hides with zero tiles.
        model.apply(try streamEvent(8, "run.finished", runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "done")))
        #expect(model.supervisorWorkerTiles(dark: false).isEmpty)
        #expect(identifiers(barHost(model)).isEmpty)

        model.selectedBotID = "w1"
        #expect(identifiers(barHost(model)).isEmpty)
    }

    /// One person running two of the supervisor's tasks gets two cards and is counted once.
    @Test func theSummaryCountsEachPersonOnceHoweverManyTasksTheyRun() async throws {
        let transport = RunsTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.bots = [try bot("bot", type: "lead"), try bot("w1", type: "worker"), try bot("w2", type: "worker")]
        model.selectedBotID = "bot"; model.connection = .connected
        await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
        await transport.stage([runJSON("r2", task: "t2", executor: "w1", session: "s2", status: "running")], for: "t2")
        await transport.stage([runJSON("r3", task: "t3", executor: "w2", session: "s3", status: "running")], for: "t3")
        for (seq, id, title) in [(1, "t1", "修好登录页"), (2, "t2", "补上测试"), (3, "t3", "写接口文档")] {
            model.apply(try streamEvent(seq, "task.updated", taskJSON(id, owner: "bot", title: title)))
        }
        await model.waitForWorkerRuns()
        let runs = model.supervisorRuns()
        #expect(runs.count == 3 && runs.map(\.botID).sorted() == ["w1", "w1", "w2"])
        #expect(SupervisorRun.summary(runs) == "手下动态 · 2 位在干活 · 3 项")
        #expect(SupervisorRun.summary(runs.filter { $0.botID == "w1" }) == "手下动态 · 1 位在干活 · 2 项")
        #expect(SupervisorRun.summary(runs.filter { $0.botID == "w2" }) == "手下动态 · 1 位在干活")
        #expect(SupervisorRun.summary([]) == "手下动态")
        // Each card is named after its task, so the same person's two read apart.
        let host = barHost(model)
        #expect(identifiers(host).isSuperset(of: ["supervisor-worker-r1", "supervisor-worker-r2", "supervisor-worker-r3"]))
        #expect(label("supervisor-worker-r1", in: host) == "员工w1，运行中，修好登录页")
        #expect(label("supervisor-worker-r2", in: host) == "员工w1，运行中，补上测试")
        #expect(label("supervisor-worker-r3", in: host) == "员工w2，运行中，写接口文档")
    }

    /// A read of a task's runs that began before the stream said a run ended answers the old state;
    /// the finish it already has is kept, and the run is not turned back to `running`.
    @Test func aRunsReadThatBeganBeforeAFinishKeepsTheFinishedRun() async throws {
        let transport = RunsTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.bots = [try bot("bot", type: "lead"), try bot("w1", type: "worker")]
        model.selectedBotID = "bot"; model.connection = .connected
        await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
        model.apply(try streamEvent(1, "task.updated", taskJSON("t1", owner: "bot")))
        await model.waitForWorkerRuns()
        #expect(model.supervisorRuns().map(\.kind) == [.running])
        // A re-read is asked for and held; while it is away the stream says r1 ended.
        await transport.holdNext(of: "t1")
        model.apply(try streamEvent(2, "task.updated", taskJSON("t1", owner: "bot")))
        try await transport.waitParked()
        model.apply(try streamEvent(3, "run.finished", runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "done")))
        #expect(model.supervisorRuns().map(\.kind) == [.done])
        // The held read answers what was staged when it was asked: r1 still running.
        await transport.releaseParked()
        await model.waitForWorkerRuns()
        #expect(await transport.runReads == ["t1", "t1"])
        #expect(model.taskRuns["t1"]?.map(\.status) == ["done"])
        #expect(model.supervisorRuns().map(\.id) == ["r1"] && model.supervisorRuns().first?.kind == .done)
    }

    /// An update that comes while a task's runs are being read, a new revision or a new run under the
    /// same one, is followed by one more read once the first ends; the first answer does not stand.
    @Test func aRunsReadThatBeganBeforeAnUpdateReadsOnceMoreAfterIt() async throws {
        for bumpsRevision in [false, true] {
            let transport = RunsTransport()
            let (model, token) = try Fixture.model(transport)
            defer { try? FileManager.default.removeItem(at: token) }
            model.bots = [try bot("bot", type: "lead"), try bot("w1", type: "worker")]
            model.selectedBotID = "bot"; model.connection = .connected
            await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
            model.apply(try streamEvent(1, "task.updated", taskJSON("t1", owner: "bot")))
            await model.waitForWorkerRuns()
            // A re-read is asked for and held; while it is away the task is updated again and a second
            // run has started under it.
            await transport.holdNext(of: "t1")
            model.apply(try streamEvent(2, "task.updated", taskJSON("t1", owner: "bot")))
            try await transport.waitParked()
            await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "failed"),
                                   runJSON("r2", task: "t1", executor: "w1", session: "s2", status: "running")], for: "t1")
            model.apply(try streamEvent(3, "task.updated", taskJSON("t1", owner: "bot", revision: bumpsRevision ? 2 : 1)))
            await transport.releaseParked()
            await model.waitForWorkerRuns()
            // The held read answers one running run from before the update; the follow-up has both.
            #expect(await transport.runReads == ["t1", "t1", "t1"])
            #expect(model.taskRuns["t1"]?.map(\.id) == ["r1", "r2"])
            #expect(model.supervisorRuns().map(\.run.id) == ["r2"] && model.supervisorRuns().first?.kind == .running)
            #expect(model.workerActivity(for: "w1").runID == "r2")
        }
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

    // MARK: Grok Bot internal notices & supervisor Markdown replies

    /// Worker handoff to supervisor (`from = worker, to = supervisor, kind = handoff`) is NOT outgoing
    /// and renders as a centered minimal notice (`消息来自 <小弟名>`). Supervisor dispatch renders as
    /// `已派任务给 <小弟名>`. Supervisor's reply triggered by the worker handoff (`to = worker`) renders
    /// left-aligned with full Markdown and updates the sidebar preview without raw `**`.
    @Test func botInternalMessagesRenderAsCenteredNoticesAndSupervisorHandoffReplyParsesMarkdown() async throws {
        actor LedgerTransport: APITransport {
            let bodies: [String: String] = [
                String(repeating: "1", count: 64): "帮我查一下今天的日志",
                String(repeating: "2", count: 64): "派工说明原文",
                String(repeating: "3", count: 64): String(repeating: "小弟汇报详情内容", count: 60),
                String(repeating: "4", count: 64): "### 巡检结论\n**已完成**：核对 `Orion` 的汇报，无异常。",
            ]
            func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
            func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
                let url = request.url!
                let ok = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
                func ref(_ ch: String) -> [String: Any] { ["path": "content/" + ch, "sha256": String(repeating: ch, count: 64)] }
                if url.path == "/v1/sessions/s-sup/messages" {
                    let items: [[String: Any]] = [
                        ["seq": 53, "session_id": "s-sup", "created_at": "2026-12-23T14:00:00Z", "turn_id": "t53",
                         "message": ["mid": "m53", "thread": "s-sup", "from": "local", "to": "felix", "kind": "question",
                                     "trust": "owner", "hop": 0, "body_ref": ref("1")]],
                        ["seq": 54, "session_id": "s-sup", "created_at": "2026-12-23T14:01:00Z", "turn_id": NSNull(),
                         "message": ["mid": "m54", "thread": "s-sup", "from": "felix", "to": "orion", "kind": "dispatch",
                                     "trust": "owner", "hop": 0, "body_ref": ref("2")]],
                        ["seq": 55, "session_id": "s-sup", "created_at": "2026-12-23T14:02:00Z", "turn_id": "t55",
                         "message": ["mid": "m55", "thread": "s-sup", "from": "orion", "to": "felix", "kind": "handoff",
                                     "trust": "owner", "hop": 0, "body_ref": ref("3")]],
                        ["seq": 56, "session_id": "s-sup", "created_at": "2026-12-23T14:03:00Z", "turn_id": "t55",
                         "message": ["mid": "m56", "thread": "s-sup", "from": "felix", "to": "orion", "kind": "handoff",
                                     "trust": "owner", "hop": 0, "body_ref": ref("4")]],
                    ]
                    return (try JSONSerialization.data(withJSONObject: ["items": items, "next_after": NSNull()]), ok)
                }
                if url.path == "/v1/sessions/s-sup/turns/t53" {
                    return (try JSONSerialization.data(withJSONObject: [
                        "id": "t53", "session_id": "s-sup", "state": "succeeded", "started_at": "2026-12-23T14:00:00Z",
                    ]), ok)
                }
                if url.path == "/v1/sessions/s-sup/turns/t55" {
                    return (try JSONSerialization.data(withJSONObject: [
                        "id": "t55", "session_id": "s-sup", "state": "succeeded", "started_at": "2026-12-23T14:02:00Z",
                    ]), ok)
                }
                if url.path.hasPrefix("/v1/content/") {
                    let sha = url.lastPathComponent
                    let ch = String(sha.prefix(1))
                    return (try JSONSerialization.data(withJSONObject: [
                        "body_ref": ref(ch), "media_type": "text/plain", "text": bodies[sha] ?? "",
                    ]), ok)
                }
                throw URLError(.badServerResponse)
            }
        }

        let (model, token) = try Fixture.model(LedgerTransport())
        defer { try? FileManager.default.removeItem(at: token) }
        var felix = try bot("felix", type: "supervisor")
        felix.name = "Felix"
        var orion = try bot("orion", type: "worker")
        orion.name = "Orion"
        orion.avatar = "arch:emerald"
        model.bots = [felix, orion]
        let supSession = try decoded(AnpaiAPI.Session.self, [
            "id": "s-sup", "bot_id": "felix", "bot_version": 1, "cli": "claude-code", "cli_session_id": "native",
            "state": "idle", "origin": "human", "workdir": "fixture", "started_at": "2026-12-23T14:00:00Z",
        ])
        let workerSession = try session("s-orion", bot: "orion", state: "idle")
        model.sessions = [supSession, workerSession]
        model.selectedBotID = "felix"
        model.selectedSessionID = "s-sup"
        model.connection = .connected

        #expect(await model.loadHistory("s-sup"))
        #expect(model.history.count == 4)

        // seq=53: local user question -> outgoing right bubble
        let m53 = model.history[0]
        #expect(m53.outgoing && m53.botNotice == nil)

        // seq=54: supervisor dispatch -> centered notice "已派任务给 Orion", NOT outgoing
        let m54 = model.history[1]
        #expect(!m54.outgoing && m54.botNotice == .dispatched(botID: "orion"))
        #expect(m54.botNotice?.prefix == "已派任务给")

        // seq=55: worker handoff -> centered notice "消息来自 Orion", NOT outgoing
        let m55 = model.history[2]
        #expect(!m55.outgoing && m55.botNotice == .received(botID: "orion"))
        #expect(m55.botNotice?.prefix == "消息来自")
        #expect(m55.triggersTurn)

        // seq=56: supervisor summary reply (to == orion) -> left-aligned Markdown reply!
        let m56 = model.history[3]
        #expect(!m56.outgoing && m56.botNotice == nil && m56.isReply)
        #expect(m56.confirmedReply)
        #expect(m56.richText != nil)

        // Sidebar preview extracts clean plain text without raw "**" or backticks.
        let preview = model.detail(for: felix)
        #expect(preview.line == "已完成：核对 Orion 的汇报，无异常。")
        #expect(!preview.line.contains("**") && !preview.line.contains("`"))

        // Windowless BotNoticeRow renders exact centered notice identifiers and labels (never human bubbles).
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let dispatchNotice = try #require(m54.botNotice)
        let handoffNotice = try #require(m55.botNotice)
        let host = NSHostingView(rootView: VStack {
            BotNoticeRow(row: m54, notice: dispatchNotice, model: model)
            BotNoticeRow(row: m55, notice: handoffNotice, model: model)
        }.frame(width: 640, height: 120))
        host.frame = NSRect(x: 0, y: 0, width: 640, height: 120)
        let ids = identifiers(host)
        #expect(ids.contains("conversation-bot-notice-m54"))
        #expect(ids.contains("conversation-bot-notice-m55"))
        #expect(label("conversation-bot-notice-m54", in: host) == "已派任务给 Orion")
        #expect(label("conversation-bot-notice-m55", in: host) == "消息来自 Orion")

        // Clicking a notice jumps directly to the peer worker's session.
        model.openWorker(botID: handoffNotice.peerBotID, sessionID: nil)
        #expect(model.selectedBotID == "orion" && model.selectedSessionID == "s-orion")
    }

    /// Sidebar preview never invokes `ChatRichText.parse` on unconfirmed handoffs (`trust != "owner"`,
    /// `hop != 0`, missing valid `turn_id` receipt, or unconfirmed `retryHistoryBody`), while confirmed
    /// replies (including after `retryHistoryBody`) reuse their parsed `richText` to strip Markdown.
    @Test func sidebarPreviewReusesConfirmedRichTextOnlyAndNeverParsesUnconfirmedHandoffs() async throws {
        struct Scenario {
            let name: String
            let trust: String
            let hop: Int
            let turnID: String?
            let failFirstBody: Bool
            let expectStripped: Bool
        }
        actor PreviewTransport: APITransport {
            let scenario: Scenario
            private var failedOnce = false
            init(scenario: Scenario) { self.scenario = scenario }
            func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
            func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
                let url = request.url!
                let ok = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
                func ref(_ ch: String) -> [String: Any] { ["path": "content/" + ch, "sha256": String(repeating: ch, count: 64)] }
                if url.path == "/v1/sessions/s-sup/messages" {
                    let items: [[String: Any]] = [
                        ["seq": 1, "session_id": "s-sup", "created_at": "2026-12-23T14:00:00Z",
                         "turn_id": scenario.turnID as Any? ?? NSNull(),
                         "message": ["mid": "m1", "thread": "s-sup", "from": "local", "to": "felix", "kind": "question",
                                     "trust": "owner", "hop": 0, "body_ref": ref("a")]],
                        ["seq": 2, "session_id": "s-sup", "created_at": "2026-12-23T14:01:00Z",
                         "turn_id": scenario.turnID as Any? ?? NSNull(),
                         "message": ["mid": "m2", "thread": "s-sup", "from": "felix", "to": "local", "kind": "handoff",
                                     "trust": scenario.trust, "hop": scenario.hop, "body_ref": ref("b")]],
                    ]
                    return (try JSONSerialization.data(withJSONObject: ["items": items, "next_after": NSNull()]), ok)
                }
                if url.path == "/v1/sessions/s-sup/turns/t1" {
                    return (try JSONSerialization.data(withJSONObject: [
                        "id": "t1", "session_id": "s-sup", "state": "succeeded", "started_at": "2026-12-23T14:00:00Z",
                    ]), ok)
                }
                if url.path.hasPrefix("/v1/content/") {
                    let ch = String(url.lastPathComponent.prefix(1))
                    if ch == "b", scenario.failFirstBody, !failedOnce {
                        failedOnce = true
                        throw APIClientError.remote(status: 404, code: "NOT_FOUND")
                    }
                    let text = ch == "a" ? "看看进度" : "**结论**：修复 `Markdown` 与 [链接](https://example.org)。"
                    return (try JSONSerialization.data(withJSONObject: [
                        "body_ref": ref(ch), "media_type": "text/plain", "text": text,
                    ]), ok)
                }
                throw URLError(.badServerResponse)
            }
        }

        let scenarios: [Scenario] = [
            .init(name: "untrusted", trust: "external", hop: 0, turnID: "t1", failFirstBody: false, expectStripped: false),
            .init(name: "hopped", trust: "owner", hop: 1, turnID: "t1", failFirstBody: false, expectStripped: false),
            .init(name: "missing-turn", trust: "owner", hop: 0, turnID: nil, failFirstBody: false, expectStripped: false),
            .init(name: "retry-unconfirmed", trust: "external", hop: 0, turnID: "t1", failFirstBody: true, expectStripped: false),
            .init(name: "confirmed", trust: "owner", hop: 0, turnID: "t1", failFirstBody: false, expectStripped: true),
            .init(name: "retry-confirmed", trust: "owner", hop: 0, turnID: "t1", failFirstBody: true, expectStripped: true),
        ]

        for scenario in scenarios {
            let (model, token) = try Fixture.model(PreviewTransport(scenario: scenario))
            defer { try? FileManager.default.removeItem(at: token) }
            var felix = try bot("felix", type: "supervisor")
            felix.name = "Felix"
            model.bots = [felix]
            let supSession = try decoded(AnpaiAPI.Session.self, [
                "id": "s-sup", "bot_id": "felix", "bot_version": 1, "cli": "claude-code", "cli_session_id": "native",
                "state": "idle", "origin": "human", "workdir": "fixture", "started_at": "2026-12-23T14:00:00Z",
            ])
            model.sessions = [supSession]
            model.selectedBotID = "felix"
            model.selectedSessionID = "s-sup"
            model.connection = .connected

            #expect(await model.loadHistory("s-sup"), "\(scenario.name)")
            if scenario.failFirstBody {
                #expect(model.history[1].failedBody != nil, "\(scenario.name)")
                await model.retryHistoryBody("m2")
                #expect(model.history[1].failedBody == nil, "\(scenario.name)")
            }

            let row = model.history[1]
            let preview = model.detail(for: felix).line
            if scenario.expectStripped {
                #expect(row.confirmedReply && row.richText != nil, "\(scenario.name)")
                #expect(preview == "结论：修复 Markdown 与 链接。", "\(scenario.name): \(preview)")
            } else {
                #expect(!row.confirmedReply && row.richText == nil, "\(scenario.name)")
                #expect(preview.contains("**结论**") && preview.contains("`Markdown`"), "\(scenario.name): \(preview)")
            }
        }
    }

    /// System notices (`from == "local", kind == "notice"`) never pose as human right-aligned bubbles,
    /// and offline supervisor tiles dim their status indicator and annotate `.help` with 「离线前的状态」.
    @Test func systemNoticeDoesNotPoseAsHumanBubbleAndOfflineTilesMarkStaleState() async throws {
        actor NoticeTransport: APITransport {
            func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
            func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
                let url = request.url!
                let ok = HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!
                func ref(_ ch: String) -> [String: Any] { ["path": "content/" + ch, "sha256": String(repeating: ch, count: 64)] }
                if url.path == "/v1/sessions/s-sup/messages" {
                    let items: [[String: Any]] = [
                        ["seq": 1, "session_id": "s-sup", "created_at": "2026-12-23T14:00:00Z", "turn_id": "t1",
                         "message": ["mid": "n1", "thread": "s-sup", "from": "local", "to": "felix", "kind": "notice",
                                     "trust": "owner", "hop": 0, "body_ref": ref("a")]],
                    ]
                    return (try JSONSerialization.data(withJSONObject: ["items": items, "next_after": NSNull()]), ok)
                }
                if url.path == "/v1/sessions/s-sup/turns/t1" {
                    return (try JSONSerialization.data(withJSONObject: [
                        "id": "t1", "session_id": "s-sup", "state": "succeeded", "started_at": "2026-12-23T14:00:00Z",
                    ]), ok)
                }
                if url.path.hasPrefix("/v1/content/") {
                    return (try JSONSerialization.data(withJSONObject: [
                        "body_ref": ref("a"), "media_type": "text/plain", "text": "待收后台结果\nRun-ID: r1",
                    ]), ok)
                }
                if url.path == "/v1/tasks/t1/runs" {
                    return (try JSONSerialization.data(withJSONObject: [
                        "items": [runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")],
                        "next_after": NSNull(),
                    ]), ok)
                }
                throw URLError(.badServerResponse)
            }
        }

        let (model, token) = try Fixture.model(NoticeTransport())
        defer { try? FileManager.default.removeItem(at: token) }
        model.bots = [try bot("felix", type: "supervisor"), try bot("w1", type: "worker")]
        let supSession = try decoded(AnpaiAPI.Session.self, [
            "id": "s-sup", "bot_id": "felix", "bot_version": 1, "cli": "claude-code", "cli_session_id": "native",
            "state": "idle", "origin": "human", "workdir": "fixture", "started_at": "2026-12-23T14:00:00Z",
        ])
        model.sessions = [supSession]
        model.selectedBotID = "felix"
        model.selectedSessionID = "s-sup"
        model.connection = .connected

        #expect(await model.loadHistory("s-sup"))
        let notice = try #require(model.history.first)
        #expect(!notice.outgoing && notice.botNotice == nil && notice.isSystemNotice && !notice.isReply && notice.triggersTurn)

        model.apply(try streamEvent(1, "task.updated", taskJSON("t1", owner: "felix", title: "查看板与日志")))
        await model.waitForWorkerRuns()
        let onlineTile = try #require(model.supervisorWorkerTiles(dark: false).first)
        #expect(!onlineTile.offline && onlineTile.helpText == "查看板与日志")

        model.connection = .unavailable
        let offlineTile = try #require(model.supervisorWorkerTiles(dark: false).first)
        #expect(offlineTile.offline && offlineTile.helpText == "查看板与日志（离线前的状态）")
    }

    // MARK: #37-UI-STAFF: active-only supervisor tiles & concise shortTitle

    /// Top supervisor worker tiles include ONLY `.running` runs; `.done`, `.failed`, and `.unknown`
    /// never appear in `supervisorWorkerTiles` and the bar hides completely when nothing is running.
    @Test func supervisorWorkerTilesIncludeRunningOnlyAndHideWhenFinished() async throws {
        let transport = RunsTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.bots = [try bot("lead", type: "supervisor"), try bot("w1", type: "worker"), try bot("w2", type: "worker")]
        model.selectedBotID = "lead"; model.connection = .connected

        await transport.stage([runJSON("r-run", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
        await transport.stage([runJSON("r-done", task: "t2", executor: "w2", session: "s2", status: "done")], for: "t2")
        await transport.stage([runJSON("r-fail", task: "t3", executor: "w2", session: "s3", status: "failed")], for: "t3")
        await transport.stage([runJSON("r-unk", task: "t4", executor: "w2", session: "s4", status: "unknown")], for: "t4")
        for (seq, id, title) in [(1, "t1", "巡检采集器"), (2, "t2", "合入路由分支"), (3, "t3", "修复样式"), (4, "t4", "旧账核查")] {
            model.apply(try streamEvent(seq, "task.updated", taskJSON(id, owner: "lead", title: title)))
        }
        await model.waitForWorkerRuns()
        model.apply(try streamEvent(5, "run.finished", runJSON("r-done", task: "t2", executor: "w2", session: "s2", status: "done")))

        let tiles = model.supervisorWorkerTiles(dark: false)
        #expect(tiles.map(\.id) == ["r-run"])
        #expect(tiles.allSatisfy { $0.kind == .running })
        let barIDs = identifiers(barHost(model))
        #expect(barIDs.contains("supervisor-workers") && barIDs.contains("supervisor-worker-r-run"))
        #expect(!barIDs.contains("supervisor-worker-r-done") && !barIDs.contains("supervisor-worker-r-fail")
                && !barIDs.contains("supervisor-worker-r-unk"))

        // Finish the last active run -> tile disappears immediately and bar renders empty.
        model.apply(try streamEvent(6, "run.finished", runJSON("r-run", task: "t1", executor: "w1", session: "s1", status: "done")))
        #expect(model.supervisorWorkerTiles(dark: false).isEmpty)
        #expect(identifiers(barHost(model)).isEmpty)
    }

    /// `WorkerActivity.shortTitle` keeps only the concise first-line brief, strips absolute/relative
    /// and backticked paths (including paths glued to CJK characters) plus polite prefixes without
    /// stripping real words like `请求`, never leaks `/Users/`, while `helpText` keeps the full title.
    @Test func workerShortTitleStripsPathsAndMultilineDetailsWhileTooltipKeepsFullTitle() async throws {
        let absPathTitle = "在 /Users/demo/workspace/01.assets 串行合入 230e960 和 9b3ce70 分支"
        let absShort = WorkerActivity.shortTitle(absPathTitle)
        #expect(!absShort.contains("/Users/") && !absShort.contains("01.assets"))
        #expect(absShort.hasPrefix("串行合入"))
        #expect(absShort.count <= 16)

        let exactAbs = WorkerActivity.shortTitle("在 /Users/demo/workspace/01.assets 串行合入 230e960")
        #expect(exactAbs == "串行合入 230e960")

        let multiline = "核查 Felix 看板\n详细要求：请检查 /Users/demo/workspace/00.projects/board.md 的全部新增条目与状态"
        #expect(WorkerActivity.shortTitle(multiline) == "核查 Felix 看板")

        let backticked = "只读核查 `/Users/demo/workspace/01.assets/skills/dispatch/routing.json` 中的路由规则"
        let backtickShort = WorkerActivity.shortTitle(backticked)
        #expect(!backtickShort.contains("/Users/") && !backtickShort.contains("`"))
        #expect(backtickShort == "核查路由规则")

        let prefixed = "请帮我在 ~/workspace/mac/Sources/AnpaiShell 巡检采集器，并输出详细报告"
        #expect(WorkerActivity.shortTitle(prefixed) == "巡检采集器")

        let relPath = "在 01.assets/skills/dispatch 合入路由分支"
        #expect(WorkerActivity.shortTitle(relPath) == "合入路由分支")

        // Glued paths next to CJK characters without spaces are stripped cleanly without eating Chinese text.
        #expect(WorkerActivity.shortTitle("核查/Users/demo/project 配置") == "核查配置")
        #expect(WorkerActivity.shortTitle("核查/Users/demo/project配置") == "核查配置")
        #expect(WorkerActivity.shortTitle("在/Users/demo/workspace/01.assets合入路由分支") == "合入路由分支")
        #expect(WorkerActivity.shortTitle("查看~/workspace/app.py 日志") == "查看日志")
        #expect(WorkerActivity.shortTitle("核查01.assets/routing.json配置") == "核查配置")

        // Only full polite prefixes ("请帮我"/"请你"/"帮我") are stripped; real words starting with "请" stay intact.
        #expect(WorkerActivity.shortTitle("请求日志排查") == "请求日志排查")
        #expect(WorkerActivity.shortTitle("请示审批流异常") == "请示审批流异常")
        #expect(WorkerActivity.shortTitle("请你核查 Felix 看板") == "核查 Felix 看板")
        #expect(WorkerActivity.shortTitle("帮我修好登录页") == "修好登录页")
        #expect(WorkerActivity.shortTitle("核查 CI/CD 流程") == "核查 CI/CD 流程")

        // Verify tile carries both concise summary and full cleaned tooltip.
        let transport = RunsTransport()
        let (model, token) = try Fixture.model(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.bots = [try bot("lead", type: "supervisor"), try bot("w1", type: "worker")]
        model.selectedBotID = "lead"; model.connection = .connected
        await transport.stage([runJSON("r1", task: "t1", executor: "w1", session: "s1", status: "running")], for: "t1")
        model.apply(try streamEvent(1, "task.updated", taskJSON("t1", owner: "lead", title: absPathTitle)))
        await model.waitForWorkerRuns()
        let tile = try #require(model.supervisorWorkerTiles(dark: false).first)
        #expect(tile.summary == absShort && !tile.summary.contains("/Users/"))
        #expect(tile.fullTitle == absPathTitle && tile.helpText == absPathTitle)
    }
}
