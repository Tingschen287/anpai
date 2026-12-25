import AppKit
import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

@MainActor struct WorkBoardTests {
    // MARK: - cardTitle

    @Test func cardTitleCleansMultilinePathsBackticksAndBoilerplate() {
        #expect(WorkModel.cardTitle("\n  \n修复看板布局\n第二行详细要求\n第三行") == "修复看板布局")

        let longPrompt = "在 /Users/demo/workspace/assets 串行合入 230e960(97行) 与分支 dispatch-arch-upgrade 到本地 main（只合本地禁 push）"
        let cleaned = WorkModel.cardTitle(longPrompt)
        #expect(!cleaned.contains("/Users/"))
        #expect(cleaned.hasPrefix("串行合入 230e960(97行)"))

        let combined = "请帮我在 `~/workspace/anpai` 里修复 `mac/Sources/AnpaiShell/WorkViews.swift` 的卡片高度\n补充说明"
        let cleanedCombined = WorkModel.cardTitle(combined)
        #expect(!cleanedCombined.contains("~/"))
        #expect(!cleanedCombined.contains("`"))
        #expect(!cleanedCombined.contains("请帮我"))
        #expect(cleanedCombined == "修复 的卡片高度")

        let polite = "请你核查 /Users/demo/workspace/docs/foo.md 并回报"
        let cleanedPolite = WorkModel.cardTitle(polite)
        #expect(!cleanedPolite.contains("请你"))
        #expect(!cleanedPolite.contains("/Users/"))
        #expect(cleanedPolite == "核查 并回报")

        // Chinese word boundaries: do not strip 「下」「中」「内」 when they start a verb/noun.
        #expect(WorkModel.cardTitle("在 ~/repo 下载文件") == "下载文件")
        #expect(WorkModel.cardTitle("在 ~/repo 中断构建") == "中断构建")
        #expect(WorkModel.cardTitle("在 ~/repo 内容审核") == "内容审核")
        #expect(WorkModel.cardTitle("在 ~/repo 下，执行脚本") == "执行脚本")

        // Normal titles starting with 「在」 stay intact.
        #expect(WorkModel.cardTitle("在线查看工单进度") == "在线查看工单进度")

        // Blank or pure-path inputs fall back to "未命名任务" without echoing raw paths.
        #expect(WorkModel.cardTitle("   \n  ") == "未命名任务")
        #expect(WorkModel.cardTitle("/Users/demo/workspace/assets") == "未命名任务")
        #expect(WorkModel.cardTitle("在 ~/repo") == "未命名任务")
    }

    // MARK: - Status, Owner & Search Filters

    @Test func statusOwnerAndSearchFiltersWorkTogether() throws {
        let (model, token) = try makeModel(transport: PatchTaskTransport())
        defer { try? FileManager.default.removeItem(at: token) }

        model.bots = [
            try makeBot(id: "sup-1", name: "平台工程师 Felix", type: "supervisor"),
            try makeBot(id: "sup-2", name: "测试主管 Nova", type: "supervisor"),
            try makeBot(id: "wrk-1", name: "后端小弟 Orion", type: "worker"),
        ]
        model.tasks = [
            try makeTask(id: "t1", title: "在 /Users/demo/workspace/repo 合并发布分支", owner: "sup-1", state: "running"),
            try makeTask(id: "t2", title: "补齐契约回归测试", owner: "sup-2", state: "new"),
            try makeTask(id: "t3", title: "项目计划验收单", owner: "sup-1", state: "waiting", graph: true),
            try makeTask(id: "t4", title: "已完成的旧单", owner: "sup-2", state: "done"),
        ]
        model.projections["t3"] = try makeProjection("submitted")
        model.boardRuns["t1"] = try makeRun(id: "r1", taskID: "t1", executor: "wrk-1", status: "running")

        #expect(model.filteredTasks.map(\.id) == ["t1", "t2", "t3", "t4"])
        #expect(model.statusCount(.all) == 4)
        #expect(model.statusCount(.new) == 1)
        #expect(model.statusCount(.running) == 1)
        #expect(model.statusCount(.waiting) == 1) // submitted (pending) counts under waiting
        #expect(model.statusCount(.done) == 1)
        #expect(model.activeOwners.map(\.id).sorted() == ["sup-1", "sup-2"])
        #expect(model.allOwnersCount == 4)

        // Status filter: waiting includes pending (submitted graph tasks).
        model.statusFilter = .waiting
        #expect(model.filteredTasks.map(\.id) == ["t3"])

        // Owner filter combined with status filter.
        model.statusFilter = .all
        model.ownerFilter = "sup-1"
        #expect(model.filteredTasks.map(\.id) == ["t1", "t3"])
        #expect(model.statusCount(.running) == 1)
        #expect(model.statusCount(.new) == 0)

        // Search filter matches supervisor name, executor name, or title.
        model.clearFilters()
        model.searchQuery = "Felix"
        #expect(model.filteredTasks.map(\.id) == ["t1", "t3"])
        model.searchQuery = "Orion"
        #expect(model.filteredTasks.map(\.id) == ["t1"])
        model.searchQuery = "契约回归"
        #expect(model.filteredTasks.map(\.id) == ["t2"])

        model.clearFilters()
        #expect(!model.hasActiveFilters)
        #expect(model.filteredTasks.count == 4)
    }

    @Test func cardAssigneeAndBadgeReflectLatestRunOrFallbackToOwner() throws {
        let (model, token) = try makeModel(transport: PatchTaskTransport())
        defer { try? FileManager.default.removeItem(at: token) }

        model.bots = [
            try makeBot(id: "sup-1", name: "平台工程师 Felix", type: "supervisor"),
            try makeBot(id: "wrk-1", name: "前端小弟 Echo", type: "worker"),
        ]
        let running = try makeTask(id: "t1", title: "修复卡片布局", owner: "sup-1", state: "running")
        let fresh = try makeTask(id: "t2", title: "待派工任务", owner: "sup-1", state: "new")
        model.tasks = [running, fresh]

        // Without a run, assignee falls back to supervisor.
        let fallback = model.cardAssignee(for: fresh)
        #expect(!fallback.isExecutor)
        #expect(fallback.botID == "sup-1")
        #expect(fallback.name == "平台工程师 Felix")
        #expect(model.shortOwnerLabel("sup-1") == "Felix")
        #expect(model.cardBadge(for: fresh) == .init(text: "待开始", tone: .neutral))

        // With an unknown-status run, assignee is worker and badge says 超时待确认.
        model.boardRuns["t1"] = try makeRun(id: "r1", taskID: "t1", executor: "wrk-1", status: "unknown")
        let assigned = model.cardAssignee(for: running)
        #expect(assigned.isExecutor)
        #expect(assigned.botID == "wrk-1")
        #expect(assigned.name == "前端小弟 Echo")
        #expect(model.cardBadge(for: running) == .init(text: "超时待确认", tone: .warning))

        model.boardRuns["t1"] = try makeRun(id: "r2", taskID: "t1", executor: "wrk-1", status: "failed")
        #expect(model.cardBadge(for: running) == .init(text: "失败", tone: .failure))

        model.boardRuns["t1"] = try makeRun(id: "r3", taskID: "t1", executor: "wrk-1", status: "done", verdict: "pending")
        #expect(model.cardBadge(for: running) == .init(text: "待验收", tone: .warning))
    }

    @Test func boardStateSeparatesRunningFromFinishedOrStalledRuns() throws {
        let (model, token) = try makeModel(transport: PatchTaskTransport())
        defer { try? FileManager.default.removeItem(at: token) }

        model.bots = [
            try makeBot(id: "sup-1", name: "平台工程师 Felix", type: "supervisor"),
            try makeBot(id: "wrk-1", name: "后端小弟 Orion", type: "worker"),
        ]
        let noRun = try makeTask(id: "t-no-run", title: "尚未派 run 的任务", owner: "sup-1", state: "running")
        let runActive = try makeTask(id: "t-run-active", title: "run 运行中", owner: "sup-1", state: "running")
        let runQueued = try makeTask(id: "t-run-queued", title: "run 排队中", owner: "sup-1", state: "running")
        let runDonePending = try makeTask(id: "t-done-pending", title: "待验收的任务", owner: "sup-1", state: "running")
        let runDoneRework = try makeTask(id: "t-done-rework", title: "要返工的任务", owner: "sup-1", state: "running")
        let runDoneFail = try makeTask(id: "t-done-fail", title: "不通过的任务", owner: "sup-1", state: "running")
        let runUnknown = try makeTask(id: "t-unknown", title: "超时待确认的任务", owner: "sup-1", state: "running")
        let runFailed = try makeTask(id: "t-failed", title: "失败的任务", owner: "sup-1", state: "running")
        let ledgerWaiting = try makeTask(id: "t-waiting", title: "账本等待中", owner: "sup-1", state: "waiting")
        let doneTask = try makeTask(id: "t-done", title: "已完成的任务", owner: "sup-1", state: "done")

        model.tasks = [
            noRun, runActive, runQueued, runDonePending, runDoneRework, runDoneFail,
            runUnknown, runFailed, ledgerWaiting, doneTask,
        ]
        model.boardRuns[runActive.id] = try makeRun(id: "r-active", taskID: runActive.id, executor: "wrk-1", status: "running")
        model.boardRuns[runQueued.id] = try makeRun(id: "r-queued", taskID: runQueued.id, executor: "wrk-1", status: "queued")
        model.boardRuns[runDonePending.id] = try makeRun(id: "r-pending", taskID: runDonePending.id, executor: "wrk-1", status: "done", verdict: "pending")
        model.boardRuns[runDoneRework.id] = try makeRun(id: "r-rework", taskID: runDoneRework.id, executor: "wrk-1", status: "done", verdict: "rework")
        model.boardRuns[runDoneFail.id] = try makeRun(id: "r-fail", taskID: runDoneFail.id, executor: "wrk-1", status: "done", verdict: "fail")
        model.boardRuns[runUnknown.id] = try makeRun(id: "r-unknown", taskID: runUnknown.id, executor: "wrk-1", status: "unknown")
        model.boardRuns[runFailed.id] = try makeRun(id: "r-failed", taskID: runFailed.id, executor: "wrk-1", status: "failed")
        model.boardRuns[doneTask.id] = try makeRun(id: "r-done", taskID: doneTask.id, executor: "wrk-1", status: "done", verdict: "pass")

        // Truly running tasks stay in 进行中.
        for task in [noRun, runActive, runQueued] {
            #expect(model.boardState(task) == "running")
        }
        #expect(model.cardBadge(for: runActive) == .init(text: "运行中", tone: .pending))
        #expect(model.cardBadge(for: runQueued) == .init(text: "排队中", tone: .pending))

        // Finished / timed-out / failed runs under ledger `running` move to 等待中.
        for task in [runDonePending, runDoneRework, runDoneFail, runUnknown, runFailed] {
            #expect(model.boardState(task) == "waiting")
            #expect(model.state(task) == "running")
            #expect(model.canMarkDone(task))
            #expect(model.canCancelTask(task))
            #expect(model.canCloseOut(task))
        }
        #expect(model.cardBadge(for: runDonePending) == .init(text: "待验收", tone: .warning))
        #expect(model.cardBadge(for: runDoneRework) == .init(text: "要返工", tone: .warning))
        #expect(model.cardBadge(for: runDoneFail) == .init(text: "不通过", tone: .failure))
        #expect(model.cardBadge(for: runUnknown) == .init(text: "超时待确认", tone: .warning))
        #expect(model.cardBadge(for: runFailed) == .init(text: "失败", tone: .failure))

        #expect(model.boardState(ledgerWaiting) == "waiting")
        #expect(model.boardState(doneTask) == "done")
        #expect(model.cardBadge(for: doneTask) == .init(text: "已完成", tone: .success))
        #expect(!model.canMarkDone(doneTask))
        #expect(!model.canCancelTask(doneTask))

        // Sidebar counts and filtered lists stay in sync with board columns.
        let expectedRunningIDs = Set([noRun.id, runActive.id, runQueued.id])
        let expectedWaitingIDs = Set([
            runDonePending.id, runDoneRework.id, runDoneFail.id, runUnknown.id, runFailed.id, ledgerWaiting.id,
        ])
        #expect(model.statusCount(.running) == expectedRunningIDs.count)
        #expect(model.statusCount(.waiting) == expectedWaitingIDs.count)
        #expect(model.statusCount(.done) == 1)

        model.statusFilter = .running
        #expect(Set(model.filteredTasks.map(\.id)) == expectedRunningIDs)

        model.statusFilter = .waiting
        #expect(Set(model.filteredTasks.map(\.id)) == expectedWaitingIDs)

        model.statusFilter = .done
        #expect(model.filteredTasks.map(\.id) == [doneTask.id])

        // Graph-managed tasks keep their projection-based state mapping.
        let graphTask = try makeTask(id: "g1", title: "项目托管任务", owner: "sup-1", state: "running", graph: true)
        model.tasks.append(graphTask)
        model.boardRuns[graphTask.id] = try makeRun(id: "r-g1", taskID: graphTask.id, executor: "wrk-1", status: "done")
        model.projections[graphTask.id] = try makeProjection("submitted")
        #expect(model.boardState(graphTask) == "pending")
        model.projections[graphTask.id] = try makeProjection("running")
        #expect(model.boardState(graphTask) == "running")
    }

    // MARK: - PATCH /v1/tasks/{id} Closeout Actions

    @Test func markDoneAndCancelSendIfMatchAndIdempotencyKeyAndRefreshBoard() async throws {
        let transport = PatchTaskTransport(initialState: "running", initialRevision: 3)
        let (model, token) = try makeModel(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }

        await model.refresh()
        await model.select("t1")
        let task = try #require(model.selected)
        #expect(model.canCloseOut(task))
        #expect(model.boardState(task) == "running")

        await model.updateTaskState(task, to: "done")

        let patches = await transport.patches
        #expect(patches.count == 1)
        let sent = try #require(patches.first)
        #expect(sent.method == "PATCH")
        #expect(sent.path == "/v1/tasks/t1")
        #expect(sent.ifMatch == "\"3\"")
        #expect(!sent.idempotencyKey.isEmpty)
        #expect(sent.state == "done")
        #expect(model.taskActionError == nil)

        let updated = try #require(model.tasks.first { $0.id == "t1" })
        #expect(updated.state == "done")
        #expect(model.boardState(updated) == "done")
        #expect(!model.canCloseOut(updated))

        // Cancel flow on a waiting task.
        let cancelTransport = PatchTaskTransport(initialState: "waiting", initialRevision: 5)
        let (cancelModel, cancelToken) = try makeModel(transport: cancelTransport)
        defer { try? FileManager.default.removeItem(at: cancelToken) }
        await cancelModel.refresh()
        await cancelModel.select("t1")
        let waitingTask = try #require(cancelModel.selected)
        #expect(cancelModel.canCloseOut(waitingTask))

        await cancelModel.updateTaskState(waitingTask, to: "dropped")
        let cancelPatch = try #require(await cancelTransport.patches.first)
        #expect(cancelPatch.ifMatch == "\"5\"")
        #expect(!cancelPatch.idempotencyKey.isEmpty)
        #expect(cancelPatch.state == "dropped")
        #expect(cancelModel.tasks.first?.state == "dropped")
        #expect(cancelModel.taskActionError == nil)
    }

    @Test func server409RefusalsSurfaceClearChineseErrorsWithoutSwallowing() async throws {
        let cases: [(code: String, expectedFragment: String)] = [
            ("GRAPH_OWNED", "项目计划托管"),
            ("TURN_STOP_UNCONFIRMED", "仍在执行"),
            ("REVIEW_REQUIRED", "独立验收"),
            ("CONFLICT", "刚刚发生变化"),
        ]

        for entry in cases {
            let transport = PatchTaskTransport(initialState: "running", initialRevision: 2,
                                               patchError: (409, entry.code))
            let (model, token) = try makeModel(transport: transport)
            defer { try? FileManager.default.removeItem(at: token) }

            await model.refresh()
            await model.select("t1")
            let task = try #require(model.selected)

            await model.updateTaskState(task, to: "done")

            let patch = try #require(await transport.patches.first)
            #expect(patch.ifMatch == "\"2\"")
            #expect(!patch.idempotencyKey.isEmpty)
            let message = try #require(model.taskActionError, "code=\(entry.code) 必须展示报错")
            #expect(message.contains(entry.expectedFragment), "code=\(entry.code) 报错应包含 \(entry.expectedFragment)，实际：\(message)")
            // Failed closeout keeps task in its original state.
            #expect(model.tasks.first?.state == "running")
        }
    }

    @Test func newTaskCannotBeMarkedDoneDirectlyOnlyCancelled() async throws {
        let transport = PatchTaskTransport(initialState: "new", initialRevision: 1)
        let (model, token) = try makeModel(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }

        await model.refresh()
        await model.select("t1")
        let fresh = try #require(model.selected)
        #expect(!model.canMarkDone(fresh))
        #expect(model.canCancelTask(fresh))
        #expect(model.canCloseOut(fresh))

        // Direct mark-done on a `new` task must not send an invalid PATCH request.
        await model.updateTaskState(fresh, to: "done")
        #expect(await transport.patches.isEmpty)
        #expect(model.taskActionError(for: "t1")?.contains("待开始") == true)

        // Cancelling a `new` task still succeeds and clears its error.
        await model.updateTaskState(fresh, to: "dropped")
        let patch = try #require(await transport.patches.first)
        #expect(patch.state == "dropped")
        #expect(patch.ifMatch == "\"1\"")
        #expect(model.tasks.first?.state == "dropped")
        #expect(model.taskActionError(for: "t1") == nil)
    }

    @Test func unknownOutcomeRetryReusesIdempotencyKeyAndErrorsStayScopedPerTask() async throws {
        let transport = PatchTaskTransport(initialState: "running", initialRevision: 4,
                                           failPatchWithTimeoutCount: 1)
        let (model, token) = try makeModel(transport: transport)
        defer { try? FileManager.default.removeItem(at: token) }

        model.tasks = [
            try makeTask(id: "t1", title: "旧单甲", owner: "sup-1", state: "running", revision: 4),
            try makeTask(id: "t2", title: "旧单乙", owner: "sup-1", state: "running", revision: 1),
        ]
        model.beginSelecting("t1")
        let firstTask = try #require(model.selected)

        // First attempt times out (outcome unknown) -> error recorded for t1.
        await model.updateTaskState(firstTask, to: "done")
        let firstError = try #require(model.taskActionError(for: "t1"))
        #expect(!firstError.isEmpty)

        // Switching to t2 and back to t1 preserves t1's unread error without leaking it onto t2.
        model.beginSelecting("t2")
        #expect(model.taskActionError(for: "t2") == nil)
        #expect(model.taskActionError == nil)
        #expect(model.taskActionError(for: "t1") == firstError)

        model.beginSelecting("t1")
        #expect(model.taskActionError == firstError)

        // Retry at the same revision reuses the exact same Idempotency-Key and succeeds.
        await model.updateTaskState(firstTask, to: "done")
        let patches = await transport.patches
        #expect(patches.count == 2)
        #expect(patches[0].idempotencyKey == patches[1].idempotencyKey)
        #expect(patches[0].ifMatch == "\"4\"")
        #expect(patches[1].ifMatch == "\"4\"")
        #expect(model.taskActionError(for: "t1") == nil)
        #expect(model.tasks.first { $0.id == "t1" }?.state == "done")
    }

    // MARK: - Windowless UI Structure & Compact Height Checks

    @Test func workListIsMinimalFilterSidebarWithoutLongPromptDump() throws {
        let (model, token) = try makeModel(transport: PatchTaskTransport())
        defer { try? FileManager.default.removeItem(at: token) }

        let longPrompt = String(repeating: "这是一段非常长的原始提示词内容不要铺在左栏 ", count: 15)
        model.bots = [try makeBot(id: "sup-1", name: "平台工程师 Felix", type: "supervisor")]
        model.tasks = [try makeTask(id: "t1", title: longPrompt, owner: "sup-1", state: "running")]

        let host = hostView(WorkList(model: model), width: 260, height: 700)
        let nodes = accessibilityNodes(host)
        let ids = Set(nodes.compactMap { $0.accessibilityIdentifier?() })
        #expect(ids.contains("work-search"))
        #expect(ids.contains("work-filter-status-all"))
        #expect(ids.contains("work-filter-status-new"))
        #expect(ids.contains("work-filter-status-running"))
        #expect(ids.contains("work-filter-status-waiting"))
        #expect(ids.contains("work-filter-status-done"))
        #expect(ids.contains("work-filter-owner-all"))
        #expect(ids.contains("work-filter-owner-sup-1"))
        // The old duplicate task rows are gone from the left sidebar.
        #expect(!ids.contains("work-task-t1"))
        let values = nodes.compactMap(accessibilityText)
        #expect(!values.contains { $0.contains("不要铺在左栏") })
    }

    @Test func kanbanCardsStayCompactEmptyColumnsShowPlaceholderAndDrawerShowsCloseout() throws {
        let (model, token) = try makeModel(transport: PatchTaskTransport())
        defer { try? FileManager.default.removeItem(at: token) }

        let hugePrompt = "在 /Users/demo/workspace/assets " + String(repeating: "串行合入分支并跑定向测试检查回归状态确认结果 ", count: 20)
        model.bots = [
            try makeBot(id: "sup-1", name: "平台工程师 Felix", type: "supervisor"),
            try makeBot(id: "wrk-1", name: "构建小弟 Orion", type: "worker"),
        ]
        model.tasks = [
            try makeTask(id: "t1", title: hugePrompt, owner: "sup-1", state: "running"),
            try makeTask(id: "t2", title: "已经完成的活", owner: "sup-1", state: "done"),
            try makeTask(id: "t3", title: "刚建好的待开始任务", owner: "sup-1", state: "new"),
        ]
        model.boardRuns["t1"] = try makeRun(id: "r1", taskID: "t1", executor: "wrk-1", status: "running")
        model.listPhase = .loaded

        var measuredCards: [String: CGSize] = [:]
        let host = hostView(WorkView(model: model, measureCard: { id, size in
            measuredCards[id] = size
        }), width: 1120, height: 760)
        let nodes = accessibilityNodes(host)
        let ids = Set(nodes.compactMap { $0.accessibilityIdentifier?() })
        #expect(ids.contains("work-card-t1"))
        #expect(ids.contains("work-card-t2"))
        #expect(ids.contains("work-card-t3"))
        // Empty column (`waiting`) shows gentle placeholder instead of bare 0.
        let texts = nodes.compactMap(accessibilityText)
        #expect(texts.contains("暂无"))

        // Verify the 300-word prompt card stays strictly <= 96pt tall.
        let cardNode = try #require(nodes.first { $0.accessibilityIdentifier?() == "work-card-t1" })
        let cardSize = try #require(measuredCards["t1"], "未测到看板卡片尺寸")
        #expect(cardSize.height > 0 && cardSize.height <= 96, "看板卡片过高：\(cardSize.height)pt")

        // Open card t1 -> detail drawer shows full prompt and both closeout buttons.
        #expect(cardNode.accessibilityPerformPress?() == true)
        settle(host)
        let detailIDs = Set(accessibilityNodes(host).compactMap { $0.accessibilityIdentifier?() })
        #expect(detailIDs.contains("work-detail-full-body"))
        #expect(detailIDs.contains("work-mark-done-t1"))
        #expect(detailIDs.contains("work-cancel-task-t1"))

        // Switch to `new` task t3 -> only cancel button appears; mark-done is hidden.
        model.beginSelecting("t3")
        settle(host)
        let newIDs = Set(accessibilityNodes(host).compactMap { $0.accessibilityIdentifier?() })
        #expect(!newIDs.contains("work-mark-done-t3"))
        #expect(newIDs.contains("work-cancel-task-t3"))

        // Switch to completed task t2 -> closeout buttons must NOT appear.
        model.beginSelecting("t2")
        settle(host)
        let doneIDs = Set(accessibilityNodes(host).compactMap { $0.accessibilityIdentifier?() })
        #expect(!doneIDs.contains("work-mark-done-t2"))
        #expect(!doneIDs.contains("work-cancel-task-t2"))

        // Switch to List mode -> compact single-line rows render.
        model.displayMode = .list
        settle(host)
        let listIDs = Set(accessibilityNodes(host).compactMap { $0.accessibilityIdentifier?() })
        #expect(listIDs.contains("work-list-row-t1"))
        #expect(listIDs.contains("work-list-row-t2"))
    }

    // MARK: - Helpers

    private func makeModel(transport: some APITransport) throws -> (WorkModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data(UUID().uuidString.utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
        return (WorkModel(client: client), token)
    }

    private func makeBot(id: String, name: String, type: String) throws -> AnpaiAPI.Bot {
        try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: [
            "id": id, "name": name, "avatar": "circle", "type": type, "mode": "auto",
            "executors": [], "studio": "main", "brief": "合成员工",
            "listen": ["version": 1, "rules": []], "trust": "owner", "version": 1,
        ]))
    }

    private func makeTask(id: String, title: String, owner: String, state: String,
                          revision: Int = 1, graph: Bool = false) throws -> AnpaiAPI.Task {
        try JSONDecoder().decode(AnpaiAPI.Task.self, from: JSONSerialization.data(withJSONObject: [
            "id": id, "title": title, "owner_bot": owner, "change": true, "line_id": NSNull(),
            "graph_ref": graph ? ["project": "p", "node": "n"] : NSNull(), "state": state,
            "evidence": [], "external_ref": NSNull(), "created_by": "owner", "revision": revision,
        ]))
    }

    private func makeRun(id: String, taskID: String, executor: String, status: String,
                         verdict: String = "pending") throws -> AnpaiAPI.Run {
        try JSONDecoder().decode(AnpaiAPI.Run.self, from: JSONSerialization.data(withJSONObject: [
            "id": id, "task_id": taskID, "executor": executor, "model": "claude-opus", "effort": "high",
            "status": status, "tokens_in": NSNull(), "tokens_out": NSNull(), "out_dir": "out",
            "verdict": verdict, "session_id": "s1", "bot_version": 1, "task_revision": 1,
        ]))
    }

    private func makeProjection(_ state: String, applied: Bool = true) throws -> WorkModel.Projection {
        try JSONDecoder().decode(WorkModel.Projection.self, from: JSONSerialization.data(withJSONObject: [
            "source_state": state, "applied": applied, "blocked_reason": NSNull(),
        ]))
    }

    private func hostView<V: View>(_ view: V, width: CGFloat, height: CGFloat) -> NSHostingView<V> {
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: width, height: height)
        host.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
        host.layoutSubtreeIfNeeded()
        return host
    }

    private func settle(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
        host.layoutSubtreeIfNeeded()
    }

    private func accessibilityNodes(_ root: Any) -> [AnyObject] {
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

    private func accessibilityText(_ node: AnyObject) -> String? {
        let selector = NSSelectorFromString("accessibilityValue")
        guard let item = node as? NSObject, item.responds(to: selector) else { return nil }
        return item.perform(selector)?.takeUnretainedValue() as? String
    }
}

private actor PatchTaskTransport: APITransport {
    struct RecordedPatch: Sendable, Equatable {
        let method: String
        let path: String
        let ifMatch: String
        let idempotencyKey: String
        let state: String
    }

    private var state: String
    private var revision: Int
    private let patchError: (status: Int, code: String)?
    private var remainingTimeouts: Int
    private(set) var patches: [RecordedPatch] = []

    init(initialState: String = "running", initialRevision: Int = 1,
         patchError: (status: Int, code: String)? = nil,
         failPatchWithTimeoutCount: Int = 0) {
        self.state = initialState
        self.revision = initialRevision
        self.patchError = patchError
        self.remainingTimeouts = failPatchWithTimeoutCount
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        let url = request.url!
        let path = url.path
        let method = request.httpMethod ?? "GET"

        if method == "PATCH", path == "/v1/tasks/t1" {
            let body = try JSONSerialization.jsonObject(with: request.httpBody ?? Data()) as? [String: Any] ?? [:]
            let targetState = body["state"] as? String ?? ""
            patches.append(RecordedPatch(
                method: method,
                path: path,
                ifMatch: request.value(forHTTPHeaderField: "If-Match") ?? "",
                idempotencyKey: request.value(forHTTPHeaderField: "Idempotency-Key") ?? "",
                state: targetState
            ))
            if remainingTimeouts > 0 {
                remainingTimeouts -= 1
                throw URLError(.timedOut)
            }
            if let patchError {
                let errorJSON: [String: Any] = ["error": ["code": patchError.code, "message": patchError.code]]
                return (try JSONSerialization.data(withJSONObject: errorJSON),
                        HTTPURLResponse(url: url, statusCode: patchError.status, httpVersion: nil, headerFields: nil)!)
            }
            state = targetState
            if targetState != "done" { revision += 1 }
            return (try JSONSerialization.data(withJSONObject: taskJSON()),
                    HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
        }

        let value: [String: Any]
        switch path {
        case "/v1/tasks":
            value = ["items": [taskJSON()], "next_after": NSNull()]
        case "/v1/tasks/t1/runs", "/v1/tasks/t1/reviews", "/v1/tasks/t1/dispatch-blocks":
            value = ["items": [], "next_after": NSNull()]
        case "/v1/tasks/t1/owner-reviews":
            value = ["items": [], "next_after": NSNull(), "awaiting": false, "run_watermark": 0]
        default:
            throw URLError(.badServerResponse)
        }
        return (try JSONSerialization.data(withJSONObject: value),
                HTTPURLResponse(url: url, statusCode: 200, httpVersion: nil, headerFields: nil)!)
    }

    private func taskJSON() -> [String: Any] {
        [
            "id": "t1", "title": "合成旧单", "owner_bot": "sup-1", "change": true, "line_id": NSNull(),
            "graph_ref": NSNull(), "state": state, "evidence": [], "external_ref": NSNull(),
            "created_by": "owner", "revision": revision,
        ]
    }
}
