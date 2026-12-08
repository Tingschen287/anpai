import Foundation
import Testing
@testable import AnpaiShell

private actor BlockTransport: APITransport {
    struct Options: Sendable {
        var paged = false
        var badTask = false
        var holdFirst = false
        var failRuns = false
        var empty = false
    }
    let options: Options
    var requests: [URL] = []
    var blocksUnavailable: Bool
    private(set) var reportReads = 0
    private var firstReportHeld = false
    private var heldReport: CheckedContinuation<Void, Never>?
    private var reportWaiters: [ReportWaiter] = []
    private let secondGate: AsyncStream<Void>?
    private let secondEntered: TestLatch?

    init(options: Options = .init(), unavailable: Bool = false,
         secondGate: AsyncStream<Void>? = nil, secondEntered: TestLatch? = nil) {
        self.options = options
        self.blocksUnavailable = unavailable
        self.secondGate = secondGate
        self.secondEntered = secondEntered
    }

    func setBlocksUnavailable(_ value: Bool) { blocksUnavailable = value }
    private struct ReportWaiter { let id: UUID; let continuation: CheckedContinuation<Void, Never> }
    /// Resumes once more than `before` dispatch-block reads have arrived; the first task-1 read stays held.
    /// Bounded: a read that never comes is reported after a minute instead of holding the run.
    func waitForReportRead(after before: Int = 0) async throws {
        try await BoundedWait.until("dispatch-block read \(before + 1)") { await self.parkUntilReportRead(after: before) }
    }
    private func parkUntilReportRead(after before: Int) async {
        let id = UUID()
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                guard !Task.isCancelled else { continuation.resume(); return }
                if reportReads > before { continuation.resume() }
                else { reportWaiters.append(ReportWaiter(id: id, continuation: continuation)) }
            }
        } onCancel: {
            Task { await self.cancelReportWait(id: id) }
        }
    }
    /// Ends only the cancelled wait; the other waits stay registered.
    private func cancelReportWait(id: UUID) {
        guard let index = reportWaiters.firstIndex(where: { $0.id == id }) else { return }
        reportWaiters.remove(at: index).continuation.resume()
    }
    func releaseHeldReportRead() { heldReport?.resume(); heldReport = nil }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let path = request.url!.path
        requests.append(request.url!)
        let value: [String: Any]
        switch path {
        case "/v1/tasks":
            let task: [String: Any] = ["id": "task-1", "title": "合成活", "owner_bot": "bot-1", "change": false,
                "line_id": NSNull(), "graph_ref": NSNull(), "state": "new", "evidence": [],
                "external_ref": NSNull(), "created_by": "owner", "revision": 1]
            value = ["items": [task, task.merging(["id": "task-2"]) { _, new in new }], "next_after": NSNull()]
        case "/v1/tasks/task-1/runs", "/v1/tasks/task-2/runs":
            if options.failRuns { throw URLError(.notConnectedToInternet) }
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/task-1/reviews", "/v1/tasks/task-2/reviews":
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/task-1/dispatch-blocks", "/v1/tasks/task-2/dispatch-blocks":
            reportReads += 1
            let waiters = reportWaiters; reportWaiters = []
            waiters.forEach { $0.continuation.resume() }
            if options.holdFirst && path.contains("task-1") && !firstReportHeld {
                firstReportHeld = true
                await withCheckedContinuation { heldReport = $0 }
            }
            if path.contains("task-2"), let secondGate {
                secondEntered?.open()
                // The test releases this stream explicitly; it has no competing deadline.
                for await _ in secondGate {}
            }
            if blocksUnavailable { throw URLError(.notConnectedToInternet) }
            let taskID = path.contains("task-1") ? "task-1" : "task-2"
            let after = URLComponents(url: request.url!, resolvingAgainstBaseURL: false)?.queryItems?
                .first(where: { $0.name == "after" })?.value
            let firstPage = options.paged && after == "0"
            let block: [String: Any] = ["id": firstPage ? "block-old" : "block-\(taskID)",
                "task_id": options.badTask ? "wrong-task" : taskID, "task_revision": 1, "role": "code",
                "stage": "selection", "reason_code": "NO_ELIGIBLE_EXECUTOR", "summary": "没有可派出的合格执行者。",
                "next_action": "请登记该岗位的执行者。", "evidence_refs": [], "created_at": "2026-11-30T10:00:00Z",
                "request_id": "request-1"]
            value = ["items": options.empty ? [] : [block], "next_after": firstPage ? 1 : NSNull()]
        default: throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: value),
            HTTPURLResponse(url: request.url!, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }
}

// This boundary is shared with the regression that simulates a stuck selection.
@MainActor private func selectTaskTwo(_ selection: Task<Void, Never>,
                                      limit: Duration = BoundedWait.limit) async throws {
    try await BoundedWait.until("task-2 selection to finish", limit: limit) { await selection.value }
}

@MainActor struct WorkDispatchBlockTests {
    private func client(_ transport: BlockTransport) throws -> (APIClient, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data(UUID().uuidString.utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        return (try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport), token)
    }

    @Test func selectingTaskRequestsItsDispatchBlocks() async throws {
        let transport = BlockTransport()
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        await model.refresh()
        await model.select("task-1")
        #expect(model.selected?.id == "task-1")
        #expect(await transport.requests.contains { $0.path == "/v1/tasks/task-1/dispatch-blocks" })
        #expect(model.dispatchBlocks.first?.summary == "没有可派出的合格执行者。")
        #expect(model.dispatchBlocks.first?.next_action == "请登记该岗位的执行者。")
        #expect(!model.dispatchBlocksUnavailable)
    }

    @Test func allPagesAndLatestReasonAreAvailable() async throws {
        let transport = BlockTransport(options: .init(paged: true))
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        await model.refresh(); await model.select("task-1")
        #expect(model.dispatchBlocks.map(\.id) == ["block-old", "block-task-1"])
        let paths = await transport.requests.filter { $0.path.hasSuffix("/dispatch-blocks") }
        #expect(paths.count == 2)
        #expect(paths.last?.query?.contains("after=1") == true)
    }

    @Test func unavailableReportCanRecoverWithoutHidingRuns() async throws {
        let transport = BlockTransport(unavailable: true)
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        await model.refresh(); await model.select("task-1")
        #expect(model.dispatchBlocks.isEmpty && model.dispatchBlocksUnavailable)
        #expect(model.error == nil)
        await transport.setBlocksUnavailable(false)
        await model.refreshDetail()
        #expect(!model.dispatchBlocksUnavailable && model.dispatchBlocks.count == 1)
    }

    @Test func failureOfRunsDoesNotHideDispatchReason() async throws {
        let transport = BlockTransport(options: .init(failRuns: true))
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        await model.refresh(); await model.select("task-1")
        #expect(model.error == "执行或验收读取失败")
        #expect(model.dispatchBlocks.first?.summary == "没有可派出的合格执行者。")
    }

    @Test func unrelatedTaskRecordIsNeverShown() async throws {
        let transport = BlockTransport(options: .init(badTask: true))
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        await model.refresh(); await model.select("task-1")
        #expect(model.dispatchBlocks.isEmpty && model.dispatchBlocksUnavailable)
    }

    // Each event wait has its own bound; the whole test must not race those bounds.
    @Test func switchingTaskDoesNotShowStaleReports() async throws {
        let transport = BlockTransport(options: .init(holdFirst: true))
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        await model.refresh()
        let first = Task { await model.select("task-1") }
        defer { first.cancel() }
        // task-1's report read is in flight and held: the switch happens while it is outstanding.
        try await transport.waitForReportRead()
        let selection = Task { await model.select("task-2") }
        defer { selection.cancel() }
        do {
            try await selectTaskTwo(selection)
        } catch {
            await transport.releaseHeldReportRead()
            try? await BoundedWait.until("the old dispatch-block read to finish after a failed switch") { await first.value }
            throw error
        }
        await transport.releaseHeldReportRead()
        try await BoundedWait.until("the old dispatch-block read to finish") { await first.value }
        #expect(model.selectedID == "task-2")
        #expect(model.dispatchBlocks.map(\.task_id) == ["task-2"])
    }

    @Test func stalledSecondSelectionReportsItsOwnTimeout() async throws {
        let started = TestLatch()
        let (gate, release) = AsyncStream<Void>.makeStream()
        let transport = BlockTransport(secondGate: gate, secondEntered: started)
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        await model.refresh()
        let selection = Task { await model.select("task-2") }
        defer { release.finish(); selection.cancel() }
        // Start the one-second guard only after the request is actually held; scheduling cannot beat it.
        try await started.wait()
        var message: String?
        do {
            try await selectTaskTwo(selection, limit: .seconds(1))
        } catch let error as BoundedWait.TimedOut {
            message = error.what
        }
        #expect(message == "task-2 selection to finish")
    }

    @Test func emptyHistoryDoesNotInventABlock() async throws {
        let transport = BlockTransport(options: .init(empty: true))
        let (client, token) = try client(transport)
        defer { try? FileManager.default.removeItem(at: token) }
        let model = WorkModel(client: client)
        await model.refresh(); await model.select("task-1")
        #expect(model.dispatchBlocks.isEmpty && !model.dispatchBlocksUnavailable)
    }
}
