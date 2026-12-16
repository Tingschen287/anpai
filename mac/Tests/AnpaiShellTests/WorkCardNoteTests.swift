import AppKit
import Foundation
import LiangUI
import Observation
import SwiftUI
import Testing
@testable import AnpaiShell

/// The card note is the one line under a card's title. It is computed separately
/// from the column (`WorkModel.state`, which the frozen tests pin) so the board,
/// the detail and the project panel can use the same words.
@MainActor struct WorkCardNoteTests {
    private func model() throws -> (WorkModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data(UUID().uuidString.utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token)
        return (WorkModel(client: client), token)
    }

    private func task(graph: Bool = true, revision: Int = 1, state: String = "new") throws -> AnpaiAPI.Task {
        try JSONDecoder().decode(AnpaiAPI.Task.self, from: JSONSerialization.data(withJSONObject: [
            "id": "t1", "title": "一件活", "owner_bot": "b1", "change": true, "line_id": NSNull(),
            "graph_ref": graph ? ["project": "p", "node": "n"] : NSNull(), "state": state,
            "evidence": [], "external_ref": NSNull(), "created_by": "owner", "revision": revision,
        ]))
    }

    private func projection(_ state: String, applied: Bool = true,
                            blocked: String? = nil) throws -> WorkModel.Projection {
        try JSONDecoder().decode(WorkModel.Projection.self, from: JSONSerialization.data(withJSONObject: [
            "source_state": state, "applied": applied, "blocked_reason": (blocked as Any?) ?? NSNull(),
        ]))
    }

    private func block(revision: Int = 1, reason: String? = "NO_ELIGIBLE_EXECUTOR") -> WorkModel.DispatchBlock {
        .init(id: "b", task_id: "t1", task_revision: revision, role: "code",
              summary: "没有可派出的合格执行者。", next_action: "请登记该岗位的执行者。",
              reason_code: reason, created_at: "2026-11-30T10:00:00Z")
    }

    private func run(_ id: String, version: Int) throws -> AnpaiAPI.Run {
        try JSONDecoder().decode(AnpaiAPI.Run.self, from: JSONSerialization.data(withJSONObject: [
            "id": id, "task_id": "t1", "executor": "b1", "model": "m", "effort": "low",
            "status": "done", "tokens_in": NSNull(), "tokens_out": NSNull(), "out_dir": "o",
            "verdict": "pending", "session_id": "s", "bot_version": version, "task_revision": 1,
        ]))
    }

    @Test func waitingCardsSayWhatHappened() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        model.projections["t1"] = try projection("submitted")
        #expect(model.note(work) == .init(word: "待验收", sentence: nil))
        model.projections["t1"] = try projection("rework")
        #expect(model.note(work) == .init(word: "要返工", sentence: nil))
        model.projections["t1"] = try projection("blocked")
        #expect(model.note(work) == .init(word: "卡住了", sentence: "点开看卡在哪"))
        model.projections["t1"] = try projection("failed")
        #expect(model.note(work) == .init(word: "失败", sentence: "这一轮没做成，点开看原因"))
    }

    @Test func columnsThatAlreadySayItGetNoExtraWord() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        for state in ["planned", "running", "accepted"] {
            model.projections["t1"] = try projection(state)
            #expect(model.note(work) == .empty)
        }
        let standalone = try task(graph: false)
        #expect(model.note(standalone) == .empty)
    }

    @Test func aReadyCardOnlySaysItCannotDispatchForTheCurrentRevision() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task(revision: 2)
        model.projections["t1"] = try projection("ready")
        #expect(model.note(work) == .init(word: "可以开工", sentence: nil))
        model.boardBlocks["t1"] = [block(revision: 1)]
        #expect(model.note(work) == .init(word: "可以开工", sentence: nil))
        model.boardBlocks["t1"] = [block(revision: 2)]
        #expect(model.note(work) == .init(word: "派不出去", sentence: "没有能接这件活的员工"))
    }

    @Test func aDispatchReasonIsTranslatedFromItsCode() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        #expect(model.blockSentence(block(reason: "QUOTA_UNAVAILABLE")) == "额度用完了，恢复后再派")
        #expect(model.blockSentence(block(reason: "GRAPH_START_UNCONFIRMED")) == "没确认项目里是不是已经开工")
        #expect(model.blockSentence(block(reason: "SESSION_UNAVAILABLE")) == "没能为这位员工开好对话")
        #expect(model.blockSentence(block(reason: "SOMETHING_NEW")) == "出了点问题，暂时没法判断原因")
        // Old records have no code: only "派不出去", never the server's own sentence.
        #expect(model.blockSentence(block(reason: nil)) == nil)
        let work = try task()
        model.projections["t1"] = try projection("ready")
        model.boardBlocks["t1"] = [block(reason: nil)]
        #expect(model.note(work) == .init(word: "派不出去", sentence: nil))
    }

    @Test func theVersionLabelOnlyAppearsWhenTwoRunsDiffer() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        model.runs = [try run("r1", version: 1), try run("r2", version: 1)]
        #expect(model.runVersionLabel(at: 0) == nil)
        #expect(model.runVersionLabel(at: 1) == nil)
        model.runs = [try run("r1", version: 1), try run("r2", version: 2)]
        #expect(model.runVersionLabel(at: 1) == "v2")
    }

    @Test func unreachedProjectStateKeepsTheAwaitingReviewWord() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        model.projections["t1"] = try projection("accepted", applied: false, blocked: "REVIEW_REQUIRED")
        #expect(model.note(work) == .init(word: "待验收", sentence: "项目里已通过，这里还缺一次验收"))
        model.projections["t1"] = try projection("superseded", applied: false, blocked: "REVIEW_REQUIRED")
        #expect(model.note(work) == .init(word: "待验收", sentence: "项目里已被取代，这里还缺一次验收"))
    }

    @Test func anUnreadProjectStateSaysSoAndStaysOffTheBoard() throws {
        let (model, token) = try model(); defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        #expect(model.note(work) == .init(word: "项目状态暂不可用", sentence: nil))
        #expect(!model.isPlaceable(work))
        model.projections["t1"] = try projection("planned")
        #expect(model.isPlaceable(work))
    }

    @Test func aFailedProjectionReadKeepsTheLastKnownColumn() async throws {
        let transport = FlakyTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        await model.refresh()
        #expect(model.state(work) == "waiting")
        await transport.breakProjection()
        await model.refresh()
        #expect(model.state(work) == "waiting")
        #expect(model.note(work).word == "待验收")
    }

    @Test func aFailedDetailReadAdmitsItAndARetryRecovers() async throws {
        let transport = FlakyTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        await transport.breakRuns(true)
        await model.select("t1")
        // Not loaded and nothing read: the view may not write "还没有执行记录".
        #expect(model.detailPhase == .failed)
        #expect(model.runs.isEmpty && model.reviews.isEmpty)
        await transport.breakRuns(false)
        await model.refreshDetail()
        #expect(model.detailPhase == .loaded)
        #expect(model.runs.isEmpty)
    }

    @Test func aFirstProjectionFailureKeepsTheCardOnTheBoard() async throws {
        let transport = FlakyTransport()
        await transport.breakProjection()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let work = try task()
        await model.refresh()
        #expect(model.projectionFailures.contains("t1"))
        #expect(model.isPlaceable(work))
        #expect(model.state(work) == "unknown")
        #expect(model.note(work) == .init(word: "项目状态暂不可用", sentence: nil))
    }

    @Test func aFailedBlockReadKeepsTheLastDispatchRecord() async throws {
        let transport = FlakyTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        await model.select("t1")
        #expect(model.dispatchBlocks.map(\.id) == ["block-1"])
        await transport.breakBlocks(true)
        await model.refreshDetail()
        #expect(model.dispatchBlocks.map(\.id) == ["block-1"])
        #expect(model.dispatchBlocksUnavailable)
    }

    @Test func aLiveTaskUpdateIsNotOverwrittenByTheListRead() async throws {
        let transport = GatedProjectionTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let refresh = Task { await model.refresh() }
        try await transport.entered.wait()
        model.update(try task(revision: 2))
        await transport.releaseProjection()
        await refresh.value
        #expect(model.tasks.map(\.revision) == [2])
    }

    @Test func aSameRevisionLiveStateSurvivesAnOlderListRead() async throws {
        let transport = ListMergeTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let refresh = Task { await model.refresh() }
        defer { refresh.cancel(); Task { await transport.releaseProjection() } }
        try await transport.entered.wait()
        model.update(try task(graph: false, revision: 1, state: "running"))
        await transport.releaseProjection()
        await refresh.value
        let task = try #require(model.tasks.first { $0.id == "t1" })
        #expect(task.revision == 1)
        #expect(task.state == "running")
        #expect(model.state(task) == "running")
    }

    @Test func aLaterOlderLiveRevisionDoesNotEraseANewerOneDuringTheRead() async throws {
        let transport = ListMergeTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let refresh = Task { await model.refresh() }
        defer { refresh.cancel(); Task { await transport.releaseProjection() } }
        try await transport.entered.wait()
        model.update(try task(graph: false, revision: 2, state: "new"))
        model.update(try task(graph: false, revision: 2, state: "running"))
        model.update(try task(graph: false, revision: 1, state: "waiting"))
        await transport.releaseProjection()
        await refresh.value
        let task = try #require(model.tasks.first { $0.id == "t1" })
        #expect(task.revision == 2)
        #expect(model.state(task) == "running")
    }

    @Test func aLowerLiveRevisionDoesNotEraseAHigherPreReadRevision() async throws {
        let transport = ListMergeTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.update(try task(graph: false, revision: 2, state: "running"))
        let refresh = Task { await model.refresh() }
        defer { refresh.cancel(); Task { await transport.releaseProjection() } }
        try await transport.entered.wait()
        model.update(try task(graph: false, revision: 1, state: "waiting"))
        await transport.releaseProjection()
        await refresh.value
        let task = try #require(model.tasks.first { $0.id == "t1" })
        #expect(task.revision == 2)
        #expect(model.state(task) == "running")
    }

    @Test func listReadRespectsItsStartAndHigherSnapshotRevisions() async throws {
        for earlierEvent in [true, false] {
            let transport = ListMergeTransport(revision: earlierEvent ? 1 : 2)
            let (model, token) = try model(transport: transport)
            defer { try? FileManager.default.removeItem(at: token) }
            if earlierEvent { model.update(try task(graph: false, state: "running")) }
            let refresh = Task { await model.refresh() }
            defer { refresh.cancel(); Task { await transport.releaseProjection() } }
            try await transport.entered.wait()
            if !earlierEvent { model.update(try task(graph: false, revision: 1, state: "running")) }
            await transport.releaseProjection()
            await refresh.value
            let task = try #require(model.tasks.first { $0.id == "t1" })
            #expect(task.revision == (earlierEvent ? 1 : 2))
            #expect(task.state == "new")
            #expect(model.state(task) == "new")
        }
    }

    @Test func aSnapshotTaskWaitsForTheSlowReadAndShowsListFailure() async throws {
        let transport = GatedProjectionTransport()
        let clock = WorkListClock()
        let (model, token) = try model(transport: transport, listSleep: { try await clock.sleep($0) })
        defer { try? FileManager.default.removeItem(at: token) }
        model.tasks = [try task()]
        #expect(!workNodes(model).contains { $0.value == "正在读取…" })
        let refresh = Task { await model.refresh() }
        defer { refresh.cancel(); Task { await transport.releaseProjection(); await clock.advance(.seconds(1)) } }
        try await transport.entered.wait()
        try await clock.entered.wait()
        #expect(await clock.requested == .milliseconds(300))
        #expect(model.listPhase == .loading && !model.listShowsProgress)
        await clock.advance(.milliseconds(299))
        #expect(!workNodes(model).contains { $0.value == "正在读取…" })
        let progress = TestLatch()
        withObservationTracking { _ = model.listShowsProgress } onChange: { progress.open() }
        await clock.advance(.milliseconds(1))
        try await progress.wait()
        #expect(model.listShowsProgress)
        #expect(workNodes(model).contains { $0.value == "正在读取…" })
        await transport.releaseProjection()
        await refresh.value

        let failure = FlakyTransport()
        await failure.breakTasks(true)
        let (failedModel, failedToken) = try self.model(transport: failure)
        defer { try? FileManager.default.removeItem(at: failedToken) }
        failedModel.update(try task())
        await failedModel.refresh()
        #expect(failedModel.listPhase == .failed)
        let nodes = workNodes(failedModel)
        #expect(!nodes.contains { $0.value == "正在读取…" })
        #expect(nodes.contains { $0.value == "读不到活的列表" })
        #expect(nodes.contains { $0.id == "work-board-retry" && $0.label == "重新读取" })
    }

    @Test func aFailedPollKeepsCardsAndShowsOneRetryUntilItRecovers() async throws {
        let transport = FlakyTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        await model.refresh()
        let saved = model.tasks
        #expect(!saved.isEmpty)
        await transport.breakTasks(true)
        await model.refresh()
        #expect(model.listPhase == .loaded)
        #expect(model.tasks == saved)
        #expect(model.listReadFailed)
        let nodes = workNodes(model)
        #expect(nodes.filter { $0.value == "暂时连不上最新进展，当前显示上次结果" }.count == 1)
        #expect(nodes.filter { $0.id == "work-board-retry" }.count == 1)
        await transport.breakTasks(false)
        await model.refresh()
        #expect(!model.listReadFailed)
        #expect(!workNodes(model).contains { $0.id == "work-board-retry" })
    }

    @Test func retryingContentVerifiesItsReferenceAndIgnoresAnEarlierFailure() async throws {
        let transport = WorkContentTransport()
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let first = AnpaiAPI.Ref(path: "fixture/first.txt", sha256: String(repeating: "a", count: 64))
        let second = AnpaiAPI.Ref(path: "fixture/second.txt", sha256: String(repeating: "b", count: 64))
        let readFirst = Task { await model.open(first) }
        defer { transport.releaseFirst.open(); readFirst.cancel() }
        try await transport.firstArrived.wait(limit: .seconds(5))

        await model.open(second)
        #expect(model.contentReference == second)
        #expect(model.content?.body_ref == second)
        #expect(model.contentError == nil)

        transport.releaseFirst.open()
        await readFirst.value
        #expect(model.content?.body_ref == second)
        #expect(model.contentError == nil)

        let mismatched = AnpaiAPI.Ref(path: "fixture/mismatched.txt", sha256: second.sha256)
        await model.open(mismatched)
        #expect(model.contentReference == mismatched)
        #expect(model.content == nil)
        #expect(model.contentError == "读不到这份内容")

        await model.open(second)
        #expect(model.contentReference == second)
        #expect(model.content?.text == "已读到交回")
        #expect(model.contentError == nil)
    }

    @Test func theDetailActuallyShowsOnlyAChangedVersionWithoutAWindow() throws {
        let (model, token) = try model(transport: FlakyTransport()); defer { try? FileManager.default.removeItem(at: token) }
        model.tasks = [try task(graph: false)]
        model.selectedID = "t1"
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        for secondVersion in [1, 2] {
            model.runs = [try run("r1", version: 1), try run("r2", version: secondVersion)]
            let host = NSHostingView(rootView: WorkView(model: model))
            host.frame = NSRect(x: 0, y: 0, width: 1000, height: 700)
            host.layoutSubtreeIfNeeded()
            let toggle = try #require(accessibilityNodes(host).first {
                $0.accessibilityIdentifier?() == "work-view-toggle"
            })
            #expect(toggle.accessibilityPerformPress?() == true)
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
            host.layoutSubtreeIfNeeded()
            let nodes = accessibilityNodes(host)
            #expect(!nodes.contains { $0.accessibilityIdentifier?() == "work-run-version-r1" })
            let label = nodes.first { $0.accessibilityIdentifier?() == "work-run-version-r2" }
            if secondVersion == 1 { #expect(label == nil) }
            else { #expect(label.map(accessibilityText) == "v2") }
        }
    }

    @Test func goingToConversationLeavesEventsAndDecisions() throws {
        // The hosted view has no window. Its local service points at a nonexistent
        // synthetic directory, and the shell's service task is disabled.
        let keys = ["ANPAI_RENDER", "ANPAI_DATA_DIR", "ANPAI_API_PORT"]
        let saved = Dictionary(uniqueKeysWithValues: keys.map { ($0, getenv($0).map { String(cString: $0) }) })
        defer {
            for key in keys {
                if let value = saved[key] ?? nil { setenv(key, value, 1) } else { unsetenv(key) }
            }
        }
        setenv("ANPAI_RENDER", "1", 1)
        setenv("ANPAI_DATA_DIR", FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).path, 1)
        setenv("ANPAI_API_PORT", "1", 1)
        let suite = "Anpai.WorkNavigation.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        let store = ProjectStore(snapshot: .fixture)
        let state = ShellState(preferences: preferences)
        state.select(section: .conversation)
        let ring = ShellRingState(numbers: false)
        let root = ShellView(store: store, quota: SyntheticQuotaModel(), preferences: preferences, state: state,
                             ringState: ring, ringActions: ShellRingActions(state: ring, preferences: preferences) {})
        let box = try #require(Mirror(reflecting: root).children.first { $0.label == "_conversation" }?.value
                               as? State<ConversationModel>)
        box.wrappedValue.work.listPhase = .loaded
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: root)
        host.frame = NSRect(x: 0, y: 0, width: 1440, height: 900)
        func settle() {
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
            host.layoutSubtreeIfNeeded()
        }
        func press(_ identifier: String) throws {
            settle()
            let node = try #require(accessibilityNodes(host).first { $0.accessibilityIdentifier?() == identifier })
            #expect(node.accessibilityPerformPress?() == true)
            settle()
        }
        for page in ["event-section", "decisions"] {
            try press(page)
            let initial = accessibilityNodes(host)
            if page == "event-section" { #expect(initial.contains { $0.accessibilityIdentifier?() == "event-title" }) }
            else { #expect(initial.contains { $0.accessibilityIdentifier?() == "decisions-tab-open" }) }
            try press("work-section")
            try press("work-open-conversation")
            let result = accessibilityNodes(host)
            #expect(!state.showsWork)
            #expect(state.route.section == .conversation)
            #expect(!result.contains { $0.accessibilityIdentifier?() == "event-title" })
            #expect(!result.contains { $0.accessibilityIdentifier?() == "decisions-tab-open" })
        }
    }

    @Test func aLiveTaskDoesNotLeaveTheFirstListReadUnfinished() async throws {
        let transport = FlakyTransport()
        await transport.breakTasks(true)
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.update(try task())
        await model.refresh()
        #expect(model.listPhase == .failed)
    }

    @Test func aLiveRunDoesNotLeaveTheFirstDetailReadUnfinished() async throws {
        let transport = FlakyTransport()
        await transport.breakRuns(true)
        let (model, token) = try model(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }
        model.beginSelecting("t1")
        model.update(try run("live", version: 1))
        await model.refreshDetail()
        #expect(model.detailPhase == .failed)
        #expect(model.runs.map(\.id) == ["live"])
    }

    private func model(transport: some APITransport,
                       listSleep: @escaping @Sendable (Duration) async throws -> Void = {
                           try await Task.sleep(for: $0)
                       }) throws -> (WorkModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data(UUID().uuidString.utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        return (WorkModel(client: client, listSleep: listSleep), token)
    }
}

private struct WorkContentTransport: APITransport {
    let firstArrived = TestLatch()
    let releaseFirst = TestLatch()

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = try #require(request.url)
        let hash = url.lastPathComponent
        if hash == String(repeating: "a", count: 64) {
            firstArrived.open()
            try await releaseFirst.wait()
            throw URLError(.networkConnectionLost)
        }
        #expect(url.path == "/v1/content/\(String(repeating: "b", count: 64))")
        let body = try JSONSerialization.data(withJSONObject: [
            "body_ref": ["path": "fixture/second.txt", "sha256": hash],
            "text": "已读到交回", "media_type": "text/plain",
        ])
        return (body, HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}

private actor FlakyTransport: APITransport {
    private var projectionBroken = false
    private var runsBroken = false
    private var tasksBroken = false
    private var blocksBroken = false
    func breakProjection() { projectionBroken = true }
    func breakRuns(_ value: Bool) { runsBroken = value }
    func breakTasks(_ value: Bool) { tasksBroken = value }
    func breakBlocks(_ value: Bool) { blocksBroken = value }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let path = request.url!.path
        let value: Any
        switch path {
        case "/v1/tasks":
            if tasksBroken { throw URLError(.notConnectedToInternet) }
            value = ["items": [[
                "id": "t1", "title": "一件活", "owner_bot": "b1", "change": true, "line_id": NSNull(),
                "graph_ref": ["project": "p", "node": "n"], "state": "waiting", "evidence": [],
                "external_ref": NSNull(), "created_by": "owner", "revision": 1,
            ]], "next_after": NSNull()]
        case "/v1/tasks/t1/projection":
            if projectionBroken { throw URLError(.notConnectedToInternet) }
            value = ["source_state": "submitted", "applied": true, "blocked_reason": NSNull()]
        case "/v1/tasks/t1/runs":
            if runsBroken { throw URLError(.notConnectedToInternet) }
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/t1/reviews":
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/t1/dispatch-blocks":
            if blocksBroken { throw URLError(.notConnectedToInternet) }
            value = ["items": [[
                "id": "block-1", "task_id": "t1", "task_revision": 1, "role": "code",
                "stage": "selection", "reason_code": "NO_ELIGIBLE_EXECUTOR",
                "summary": "没有可派出的合格执行者。", "next_action": "请登记该岗位的执行者。",
                "evidence_refs": [], "created_at": "2026-11-30T10:00:00Z", "request_id": "r1",
            ]], "next_after": NSNull()]
        default:
            throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: value),
                HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}

/// Holds the projection read open so a live task update can land in the window
/// between the list response and the list being applied.
private actor GatedProjectionTransport: APITransport {
    let entered = TestLatch()
    private let gate: AsyncStream<Void>
    private let release: AsyncStream<Void>.Continuation
    init() {
        (gate, release) = AsyncStream<Void>.makeStream()
    }
    func releaseProjection() { release.finish() }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let path = request.url!.path
        let value: Any
        switch path {
        case "/v1/tasks":
            value = ["items": [[
                "id": "t1", "title": "一件活", "owner_bot": "b1", "change": true, "line_id": NSNull(),
                "graph_ref": ["project": "p", "node": "n"], "state": "waiting", "evidence": [],
                "external_ref": NSNull(), "created_by": "owner", "revision": 1,
            ]], "next_after": NSNull()]
        case "/v1/tasks/t1/projection":
            entered.open()
            // The test releases this stream explicitly; it has no competing deadline.
            for await _ in gate {}
            value = ["source_state": "submitted", "applied": true, "blocked_reason": NSNull()]
        case "/v1/tasks/t1/runs", "/v1/tasks/t1/reviews", "/v1/tasks/t1/dispatch-blocks":
            value = ["items": [], "next_after": NSNull()]
        default:
            throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: value),
                HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}

/// Builds the SwiftUI accessibility tree in memory, without an NSWindow.
@MainActor private func workNodes(_ model: WorkModel) -> [(id: String, label: String, value: String)] {
    NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
    let host = NSHostingView(rootView: WorkView(model: model))
    host.frame = NSRect(x: 0, y: 0, width: 1000, height: 700)
    host.layoutSubtreeIfNeeded()
    var nodes: [(id: String, label: String, value: String)] = []
    func walk(_ element: Any, _ depth: Int) {
        guard depth < 60 else { return }
        let object = element as AnyObject
        let value: String
        if let item = element as? NSObject, item.responds(to: NSSelectorFromString("accessibilityValue")) {
            value = item.perform(NSSelectorFromString("accessibilityValue"))?.takeUnretainedValue() as? String ?? ""
        } else { value = "" }
        nodes.append((object.accessibilityIdentifier?() ?? "", object.accessibilityLabel?() ?? "", value))
        for child in (object.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
    }
    walk(host, 0)
    return nodes
}

@MainActor private func accessibilityNodes(_ root: Any) -> [AnyObject] {
    var result: [AnyObject] = []
    func walk(_ element: Any, _ depth: Int) {
        guard depth < 60 else { return }
        let node = element as AnyObject
        result.append(node)
        for child in (node.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
    }
    walk(root, 0)
    return result
}

@MainActor private func accessibilityText(_ node: AnyObject) -> String? {
    guard let item = node as? NSObject, item.responds(to: NSSelectorFromString("accessibilityValue")) else { return nil }
    return item.perform(NSSelectorFromString("accessibilityValue"))?.takeUnretainedValue() as? String
}

/// The first task is standalone; a second task keeps the list read suspended.
private actor ListMergeTransport: APITransport {
    let entered = TestLatch()
    private let gate: AsyncStream<Void>
    private let release: AsyncStream<Void>.Continuation
    private let revision: Int
    init(revision: Int = 1) {
        self.revision = revision
        (gate, release) = AsyncStream<Void>.makeStream()
    }
    func releaseProjection() { release.finish() }
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let value: Any
        switch request.url!.path {
        case "/v1/tasks":
            let common: [String: Any] = ["title": "合成活", "owner_bot": "b1", "change": true,
                "line_id": NSNull(), "evidence": [], "external_ref": NSNull(), "created_by": "owner"]
            let first = common.merging(["id": "t1", "graph_ref": NSNull(), "state": "new", "revision": revision]) { _, new in new }
            let second = common.merging(["id": "t2", "graph_ref": ["project": "p", "node": "n"],
                                         "state": "new", "revision": 1]) { _, new in new }
            value = ["items": [first, second], "next_after": NSNull()]
        case "/v1/tasks/t2/projection":
            entered.open()
            for await _ in gate {}
            value = ["source_state": "running", "applied": true, "blocked_reason": NSNull()]
        default: throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: value),
                HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}

/// A controllable monotonic timer for the 300 ms list-progress delay.
private actor WorkListClock {
    let entered = TestLatch()
    private let gate: AsyncStream<Void>
    private let release: AsyncStream<Void>.Continuation
    private(set) var requested: Duration?
    private var time: Duration = .zero
    private var deadline: Duration = .zero
    init() { (gate, release) = AsyncStream<Void>.makeStream() }
    func sleep(_ duration: Duration) async throws {
        requested = duration
        deadline = time + duration
        entered.open()
        for await _ in gate {}
        try Task.checkCancellation()
    }
    func advance(_ duration: Duration) {
        time += duration
        if time >= deadline { release.finish() }
    }
}
