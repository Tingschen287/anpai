import AppKit
import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

private actor ArchiveTestProof: HumanProofProviding {
    func answer(decisionID: String, answer: String) async throws -> String { String(repeating: "p", count: 32) }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { String(repeating: "r", count: 32) }
    func resumeInbox(botID: String, recoveryID: String, serviceGeneration: String) async throws -> String { String(repeating: "i", count: 64) }
    func interrupt(runID: String, turnID: String) async throws -> String { String(repeating: "f", count: 64) }
}

private actor ArchiveStubTransport: APITransport {
    private let messagesBySession: [String: [[String: Any]]]
    private let contentsBySHA: [String: String]
    private(set) var requests: [URLRequest] = []

    init(messagesBySession: [String: [[String: Any]]] = [:], contentsBySHA: [String: String] = [:]) {
        self.messagesBySession = messagesBySession
        self.contentsBySHA = contentsBySHA
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket {
        throw URLError(.notConnectedToInternet)
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        requests.append(request)
        let url = request.url!
        let path = url.path
        func reply(_ value: Any, status: Int = 200) throws -> (Data, HTTPURLResponse) {
            (try JSONSerialization.data(withJSONObject: value),
             HTTPURLResponse(url: url, statusCode: status, httpVersion: nil, headerFields: nil)!)
        }
        if path.hasSuffix("/messages") {
            let parts = path.split(separator: "/").map(String.init)
            let sessionID = parts.count >= 3 ? parts[2] : ""
            return try reply(["items": messagesBySession[sessionID] ?? [], "next_after": NSNull()])
        }
        if path.hasPrefix("/v1/content/") {
            let sha = String(path.dropFirst("/v1/content/".count))
            let text = contentsBySHA[sha] ?? ""
            return try reply(["body_ref": ["path": "content/" + sha.prefix(1), "sha256": sha],
                              "media_type": "text/plain", "text": text])
        }
        if path.hasSuffix("/lease") {
            return try reply(["held": false, "holder": NSNull(), "lease_id": NSNull(),
                              "generation": 0, "expires_at": NSNull(), "can_write": false])
        }
        if path.hasPrefix("/v1/inbox/") && path.hasSuffix("/items") {
            return try reply(["items": [], "next_after": NSNull(), "recovery": NSNull()])
        }
        if path == "/v1/connectors" {
            return try reply(["items": []])
        }
        if path == "/v1/bots" {
            return try reply(["items": []])
        }
        return try reply(["items": [], "next_after": NSNull()])
    }
}

private func makeBot(id: String, name: String, type: String = "supervisor", brief: String = "负责安排") throws -> AnpaiAPI.Bot {
    let raw: [String: Any] = [
        "id": id,
        "name": name,
        "avatar": "circle",
        "type": type,
        "mode": type == "supervisor" || type == "lead" ? "resident" : "oneshot",
        "executors": [["cli": "claude-code", "model": "sonnet", "effort": "high"]],
        "studio": "fixture",
        "brief": brief,
        "listen": ["version": 1, "rules": []],
        "trust": "owner",
        "version": 1,
    ]
    return try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: raw))
}

private func makeSession(id: String, botID: String, state: String = "idle") throws -> AnpaiAPI.Session {
    let raw: [String: Any] = [
        "id": id,
        "bot_id": botID,
        "bot_version": 1,
        "cli": "claude-code",
        "cli_session_id": "native-\(id)",
        "state": state,
        "origin": "human",
        "workdir": "fixture",
        "started_at": "2026-12-20T09:00:00Z",
    ]
    return try JSONDecoder().decode(AnpaiAPI.Session.self, from: JSONSerialization.data(withJSONObject: raw))
}

private func makeClient(_ transport: ArchiveStubTransport = ArchiveStubTransport()) throws -> (APIClient, URL) {
    let token = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-archive-test-\(UUID().uuidString)")
    try Data("test-token".utf8).write(to: token)
    try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
    let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token, transport: transport)
    return (client, token)
}

@MainActor
private func hostView<V: View>(_ view: V, size: CGSize = CGSize(width: 300, height: 640)) -> NSHostingView<V> {
    NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
    let host = NSHostingView(rootView: view)
    host.frame = NSRect(origin: .zero, size: size)
    host.layoutSubtreeIfNeeded()
    RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
    host.layoutSubtreeIfNeeded()
    return host
}

@MainActor
private func accessibilityMap(_ root: Any) -> [String: AnyObject] {
    var result: [String: AnyObject] = [:]
    func walk(_ node: Any, _ depth: Int) {
        guard depth < 80 else { return }
        let object = node as AnyObject
        if let id = object.accessibilityIdentifier?(), !id.isEmpty, result[id] == nil {
            result[id] = object
        }
        for child in (object.accessibilityChildren?() ?? nil) ?? [] {
            walk(child, depth + 1)
        }
    }
    walk(root, 0)
    return result
}

@MainActor
struct SupervisorArchiveTests {
    // 1. 归档/恢复持久化 + prune 不误删未知项 + nil 纯内存模式
    @Test func archiveStorePersistsAcrossReloadsAndPrunesSafelyWithoutMutating() throws {
        let suiteName = "anpai.test.supervisor-archive.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let store = ArchivedSupervisorsStore(defaults: defaults)
        #expect(store.archivedIDs.isEmpty)
        #expect(!store.isArchived("lead-a"))

        store.archive("lead-a")
        store.archive("lead-b")
        store.archive("lead-a") // idempotent
        #expect(store.isArchived("lead-a"))
        #expect(store.isArchived("lead-b"))
        #expect(defaults.stringArray(forKey: ArchivedSupervisorsStore.storageKey) == ["lead-a", "lead-b"])

        // Reloading with the same defaults preserves archived IDs.
        let reloaded = ArchivedSupervisorsStore(defaults: defaults)
        #expect(reloaded.isArchived("lead-a"))
        #expect(reloaded.isArchived("lead-b"))
        #expect(reloaded.archivedIDs == Set(["lead-a", "lead-b"]))

        // prune only filters for display without removing unknown IDs from storage.
        let filtered = reloaded.prune(existingBotIDs: ["lead-a", "lead-c"])
        #expect(filtered == Set(["lead-a"]))
        #expect(reloaded.isArchived("lead-b"))
        #expect(defaults.stringArray(forKey: ArchivedSupervisorsStore.storageKey) == ["lead-a", "lead-b"])

        // Unarchiving updates state and persistence immediately.
        reloaded.unarchive("lead-a")
        #expect(!reloaded.isArchived("lead-a"))
        #expect(reloaded.isArchived("lead-b"))

        let afterUnarchive = ArchivedSupervisorsStore(defaults: defaults)
        #expect(!afterUnarchive.isArchived("lead-a"))
        #expect(afterUnarchive.isArchived("lead-b"))

        // In-memory mode (defaults: nil) never writes to the test suite or standard defaults.
        let memoryOnly = ArchivedSupervisorsStore(defaults: nil)
        memoryOnly.archive("lead-temp")
        #expect(memoryOnly.isArchived("lead-temp"))
        memoryOnly.unarchive("lead-temp")
        #expect(!memoryOnly.isArchived("lead-temp"))
    }

    // 2. 列表分区拆分：activeLeads 与 archivedLeads 顺序、全归档空态
    @Test func rosterPartitionSplitsActiveAndArchivedLeadsWhilePreservingOrder() throws {
        let lead1 = try makeBot(id: "lead-1", name: "产品主管")
        let lead2 = try makeBot(id: "lead-2", name: "研发主管")
        let lead3 = try makeBot(id: "lead-3", name: "测试主管", type: "lead")
        let worker = try makeBot(id: "worker-1", name: "前端执行员", type: "worker")
        let bots = [worker, lead1, lead2, lead3]

        let partial = ChatRoster(bots, query: "", archived: ["lead-2"])
        #expect(partial.activeLeads.map(\.id) == ["lead-1", "lead-3"])
        #expect(partial.archivedLeads.map(\.id) == ["lead-2"])
        #expect(!partial.showsAllArchivedEmptyState)
        #expect(partial.noMatch == nil)

        let allArchived = ChatRoster(bots, query: "", archived: ["lead-1", "lead-2", "lead-3"])
        #expect(allArchived.activeLeads.isEmpty)
        #expect(allArchived.archivedLeads.map(\.id) == ["lead-1", "lead-2", "lead-3"])
        #expect(allArchived.showsAllArchivedEmptyState)
        #expect(allArchived.noMatch == nil)
    }

    // 3. 选中态切换：归档当前选中自动切到第一个未归档主管；归档非当前选中不打断；恢复立即回到 activeLeads
    @Test func archivingUpdatesSelectionSafelyAndUnarchivingRestoresActiveList() throws {
        let (client, token) = try makeClient()
        defer { try? FileManager.default.removeItem(at: token) }

        let suiteName = "anpai.test.supervisor-selection.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suiteName))
        defer { defaults.removePersistentDomain(forName: suiteName) }

        let lead1 = try makeBot(id: "lead-1", name: "主管一")
        let lead2 = try makeBot(id: "lead-2", name: "主管二")
        let lead3 = try makeBot(id: "lead-3", name: "主管三")
        let store = ArchivedSupervisorsStore(defaults: defaults)
        let model = ConversationModel(client: client, proof: ArchiveTestProof(), archivedSupervisors: store)
        model.bots = [lead1, lead2, lead3]
        model.selectBot("lead-1")
        #expect(model.selectedBotID == "lead-1")

        // Archiving a non-selected supervisor does not interrupt the current selection.
        model.archiveSupervisor("lead-3")
        #expect(model.selectedBotID == "lead-1")
        #expect(model.activeSupervisors.map(\.id) == ["lead-1", "lead-2"])
        #expect(model.archivedSupervisorBots.map(\.id) == ["lead-3"])

        // Archiving the currently selected supervisor switches to the first unarchived supervisor.
        model.archiveSupervisor("lead-1")
        #expect(model.selectedBotID == "lead-2")
        #expect(model.activeSupervisors.map(\.id) == ["lead-2"])
        #expect(model.archivedSupervisorBots.map(\.id) == ["lead-1", "lead-3"])

        // Archiving the last remaining active supervisor stays safe (no crash / loop) and marks read-only.
        model.archiveSupervisor("lead-2")
        #expect(model.activeSupervisors.isEmpty)
        #expect(model.archivedSupervisorBots.map(\.id) == ["lead-1", "lead-2", "lead-3"])
        #expect(model.selectedSupervisorIsArchived)

        // Restoring an archived supervisor immediately returns it to activeLeads.
        model.unarchiveSupervisor("lead-1")
        #expect(model.activeSupervisors.map(\.id) == ["lead-1"])
        #expect(model.archivedSupervisorBots.map(\.id) == ["lead-2", "lead-3"])
        model.selectBot("lead-1")
        #expect(!model.selectedSupervisorIsArchived)
    }

    // 4. 搜索行为：搜索时区分在用与已归档主管，不把已归档主管混入在用主列表
    @Test func searchSeparatesActiveAndArchivedMatchesAndAutoExpandsArchivedGroup() throws {
        let leadActive = try makeBot(id: "lead-active", name: "平台主管")
        let leadArchived = try makeBot(id: "lead-archived", name: "旧平台主管")
        let leadOther = try makeBot(id: "lead-other", name: "增长主管")
        let bots = [leadActive, leadArchived, leadOther]

        let bothMatched = ChatRoster(bots, query: "平台", archived: ["lead-archived"])
        #expect(bothMatched.isSearching)
        #expect(bothMatched.activeLeads.map(\.id) == ["lead-active"])
        #expect(bothMatched.archivedLeads.map(\.id) == ["lead-archived"])
        #expect(bothMatched.showsArchivedExpandedBySearch)
        #expect(bothMatched.noMatch == nil)

        let onlyArchivedMatched = ChatRoster(bots, query: "旧平台", archived: ["lead-archived"])
        #expect(onlyArchivedMatched.activeLeads.isEmpty)
        #expect(onlyArchivedMatched.archivedLeads.map(\.id) == ["lead-archived"])
        #expect(onlyArchivedMatched.showsArchivedExpandedBySearch)
        #expect(!onlyArchivedMatched.showsAllArchivedEmptyState)
        #expect(onlyArchivedMatched.noMatch == nil)

        let noMatch = ChatRoster(bots, query: "不存在", archived: ["lead-archived"])
        #expect(noMatch.activeLeads.isEmpty)
        #expect(noMatch.archivedLeads.isEmpty)
        #expect(!noMatch.showsArchivedExpandedBySearch)
        #expect(noMatch.noMatch == "没找到「不存在」")
    }

    // 5. 账本零删数据：归档前后 model.bots 与历史消息计数完全一致，且不发任何删除请求
    @Test func archivingNeverDeletesLedgerBotsOrHistoryMessages() async throws {
        let sha1 = String(repeating: "a", count: 64)
        let sha2 = String(repeating: "b", count: 64)
        let messages: [[String: Any]] = [
            [
                "seq": 1,
                "session_id": "s1",
                "turn_id": "t1",
                "created_at": "2026-12-20T09:01:00Z",
                "message": [
                    "mid": "m1",
                    "thread": "s1",
                    "from": "local",
                    "to": "lead-1",
                    "kind": "question",
                    "body_ref": ["path": "content/a", "sha256": sha1],
                    "trust": "owner",
                    "hop": 0,
                ],
            ],
            [
                "seq": 2,
                "session_id": "s1",
                "turn_id": "t1",
                "created_at": "2026-12-20T09:01:05Z",
                "message": [
                    "mid": "m2",
                    "thread": "s1",
                    "from": "lead-1",
                    "to": "local",
                    "kind": "handoff",
                    "body_ref": ["path": "content/b", "sha256": sha2],
                    "trust": "owner",
                    "hop": 0,
                ],
            ],
        ]
        let transport = ArchiveStubTransport(
            messagesBySession: ["s1": messages],
            contentsBySHA: [sha1: "帮我看看今天进度", sha2: "已完成两项并同步记录"]
        )
        let (client, token) = try makeClient(transport)
        defer { try? FileManager.default.removeItem(at: token) }

        let lead1 = try makeBot(id: "lead-1", name: "测试主管")
        let session1 = try makeSession(id: "s1", botID: "lead-1", state: "idle")
        let model = ConversationModel(client: client, proof: ArchiveTestProof(),
                                      archivedSupervisors: ArchivedSupervisorsStore(defaults: nil))
        model.connection = .connected
        model.bots = [lead1]
        model.sessions = [session1]
        model.selectedBotID = "lead-1"
        model.selectSession("s1", load: false)
        let loaded = await model.loadHistory("s1")
        #expect(loaded)

        let botsBefore = model.bots
        let sessionsBefore = model.sessions
        let historyCountBefore = model.history.count
        let requestCountBefore = await transport.requests.count
        #expect(historyCountBefore == 2)
        #expect(model.canType && model.canSend)

        // Archive the supervisor: zero server requests, bots/sessions/history completely intact, read-only view.
        model.archiveSupervisor("lead-1")
        #expect(model.bots == botsBefore)
        #expect(model.sessions == sessionsBefore)
        #expect(model.history.count == historyCountBefore)
        #expect(await transport.requests.count == requestCountBefore)
        #expect(model.selectedSupervisorIsArchived)
        #expect(!model.canType && !model.canSend)

        // Unarchive restores write capability without touching history or bots.
        model.unarchiveSupervisor("lead-1")
        #expect(model.bots == botsBefore)
        #expect(model.history.count == historyCountBefore)
        #expect(!model.selectedSupervisorIsArchived)
        #expect(model.canType && model.canSend)
    }

    // 6. BotEditor 主管归档门禁与未保存草稿保护
    @Test func botEditorOffersArchiveOnlyForExistingSupervisorAndGuardsUnsavedDrafts() throws {
        let (client, token) = try makeClient()
        defer { try? FileManager.default.removeItem(at: token) }

        let supervisor = try makeBot(id: "lead-1", name: "主管甲", type: "supervisor")
        let worker = try makeBot(id: "worker-1", name: "执行员甲", type: "worker")

        let newSupervisor = BotEditorModel(client: client, bot: nil, defaultRole: "supervisor")
        #expect(!newSupervisor.canOfferSupervisorArchive)

        let existingWorker = BotEditorModel(client: client, bot: worker, defaultRole: "worker")
        #expect(!existingWorker.canOfferSupervisorArchive)

        let existingSupervisor = BotEditorModel(client: client, bot: supervisor, defaultRole: "supervisor")
        #expect(existingSupervisor.canOfferSupervisorArchive)
        #expect(existingSupervisor.archiveDisposition == .perform)

        existingSupervisor.brief = "修改后的职责说明"
        #expect(existingSupervisor.isDirty)
        #expect(existingSupervisor.archiveDisposition == .confirmDiscard)

        existingSupervisor.discardChanges()
        #expect(!existingSupervisor.isDirty)
        #expect(existingSupervisor.archiveDisposition == .perform)

        // Windowless view check: archive toggle appears in sheet for existing supervisor, not for new/worker.
        var toggled = 0
        let supervisorHost = hostView(
            BotEditor(client: client, bot: supervisor, isArchived: false, onToggleArchive: { toggled += 1 }) { _ in },
            size: CGSize(width: 580, height: 600)
        )
        let toggleButton = try #require(accessibilityMap(supervisorHost)["bot-archive-toggle"])
        #expect(toggleButton.accessibilityPerformPress?() == true)
        #expect(toggled == 1)

        let workerHost = hostView(
            BotEditor(client: client, bot: worker, isArchived: false, onToggleArchive: { toggled += 1 }) { _ in },
            size: CGSize(width: 580, height: 600)
        )
        #expect(accessibilityMap(workerHost)["bot-archive-toggle"] == nil)
    }

    // 7. 侧栏折叠入口与全归档空态的无窗口视图核验
    @Test func conversationListRendersCollapsedArchiveEntryAndAllArchivedEmptyState() throws {
        let (client, token) = try makeClient()
        defer { try? FileManager.default.removeItem(at: token) }

        let lead1 = try makeBot(id: "lead-1", name: "在用主管")
        let lead2 = try makeBot(id: "lead-2", name: "归档主管")
        let model = ConversationModel(client: client, proof: ArchiveTestProof(),
                                      archivedSupervisors: ArchivedSupervisorsStore(defaults: nil))
        model.bots = [lead1, lead2]
        model.selectBot("lead-1")
        model.archiveSupervisor("lead-2")

        let preferences = ShellPreferences(defaults: nil)
        let state = ShellState(preferences: preferences)
        let host = hostView(
            ConversationList(store: ProjectStore(snapshot: .fixture), preferences: preferences, state: state,
                             model: model, decisionsShown: .constant(false), eventsShown: .constant(false),
                             railWidth: 56)
        )
        var elements = accessibilityMap(host)
        #expect(elements["lead-lead-1"] != nil)
        #expect(elements["lead-lead-2"] == nil)
        #expect(elements["archived-lead-lead-2"] == nil)
        let toggle = try #require(elements["archived-supervisors-toggle"])
        #expect(toggle.accessibilityPerformPress?() == true)

        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        host.layoutSubtreeIfNeeded()
        elements = accessibilityMap(host)
        #expect(elements["archived-lead-lead-2"] != nil)

        // Archiving the last active supervisor renders the friendly empty state without crashing.
        model.archiveSupervisor("lead-1")
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        host.layoutSubtreeIfNeeded()
        elements = accessibilityMap(host)
        #expect(elements["lead-lead-1"] == nil)
        #expect(elements["active-supervisors-empty"] != nil)
        #expect(elements["archived-supervisors-toggle"] != nil)
    }
}
