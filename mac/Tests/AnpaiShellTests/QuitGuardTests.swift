import AppKit
import Foundation
import Testing
@testable import Anpai
@testable import AnpaiShell

/// N1: the App asks before quitting with work in flight, and never asks when the
/// system sends SIGTERM or asks for a logout/shutdown quit.
struct QuitGuardTests {
    @Test @MainActor func sigtermQuitsWithoutAsking() async {
        let lifecycle = AppLifecycle()
        lifecycle.activity = TerminationActivity()
        lifecycle.activity.busyWorkers = ["主管"]
        var asked = 0
        lifecycle.askBeforeQuitting = { _ in
            asked += 1
            return .cancel
        }
        // With work in flight the normal path asks first.
        guard case .ask = lifecycle.terminationDecision() else {
            Issue.record("有活在跑时没有先问")
            return
        }

        let source = DispatchSource.makeUserDataAddSource(queue: .main)
        let (decisions, continuation) = AsyncStream<Bool>.makeStream()
        lifecycle.installTerminationSource(source) {
            // The flag must be recorded before the terminate call, so this read
            // sees it. A prompt here would hang the harness that sent SIGTERM.
            continuation.yield(lifecycle.terminationDecision() == .now)
            continuation.finish()
        }
        defer { source.cancel() }
        source.add(data: 1)

        var iterator = decisions.makeAsyncIterator()
        #expect(await iterator.next() == true)
        #expect(asked == 0)
        #expect(lifecycle.shouldTerminate())
        #expect(asked == 0)
    }

    @Test @MainActor func cancelKeepsTheAppAndQuitLetsItGo() {
        let lifecycle = AppLifecycle()
        lifecycle.activity = TerminationActivity()
        lifecycle.activity.busyWorkers = ["主管"]
        lifecycle.askBeforeQuitting = { _ in .cancel }
        #expect(!lifecycle.shouldTerminate())

        lifecycle.askBeforeQuitting = { warning in
            #expect(warning.kind == .work)
            #expect(warning.title == "主管还在干活，退出会把它停下")
            #expect(warning.body == "停下的那一轮不会自己接着做。")
            return .quit
        }
        #expect(lifecycle.shouldTerminate())
        // The answer is remembered: quitting again does not ask twice.
        #expect(lifecycle.terminationDecision() == .now)
    }

    @Test @MainActor func quittingWithNothingInFlightNeverAsks() {
        let lifecycle = AppLifecycle()
        lifecycle.activity = TerminationActivity()
        var asked = 0
        lifecycle.askBeforeQuitting = { _ in asked += 1; return .quit }
        #expect(lifecycle.shouldTerminate())
        #expect(asked == 0)
    }

    /// Every conversation counts, and the title uses the real number: two staff
    /// plus one turn whose name is not known yet.
    @Test @MainActor func sharedActivityAsksBeforeQuittingWithEveryConversation() {
        let activity = TerminationActivity.shared
        defer { activity.busyWorkers = []; activity.unnamedTurns = 0; activity.hasUnconfirmedReply = false
                activity.hasRunningWork = false; activity.unsavedSettingsTitle = nil }
        var asked: QuitWarning?
        let lifecycle = AppLifecycle()
        lifecycle.activity = activity
        lifecycle.askBeforeQuitting = { asked = $0; return .cancel }

        activity.busyWorkers = ["主管", "写手"]
        activity.unnamedTurns = 1
        #expect(!lifecycle.shouldTerminate())
        #expect(asked?.title == "还有 3 个员工在干活，退出会把它们停下")

        // Nothing in flight: no prompt.
        activity.busyWorkers = []
        activity.unnamedTurns = 0
        asked = nil
        #expect(lifecycle.shouldTerminate())
        #expect(asked == nil)

        // A receipt that never came back also counts, without a name to show.
        activity.hasUnconfirmedReply = true
        lifecycle.askBeforeQuitting = { warning in
            asked = warning
            return .cancel
        }
        #expect(!lifecycle.shouldTerminate())
        #expect(asked?.title == "还有 1 个员工在干活，退出会把它们停下")
    }

    @Test func workTitleNamesOneOrCountsMany() {
        #expect(AppLifecycle.workTitle(["主管"], count: 1) == "主管还在干活，退出会把它停下")
        #expect(AppLifecycle.workTitle(["主管", "写手"], count: 2) == "还有 2 个员工在干活，退出会把它们停下")
        #expect(AppLifecycle.workTitle([], count: 1) == "还有 1 个员工在干活，退出会把它们停下")
        #expect(AppLifecycle.workTitle([], count: 2) == "还有 2 个员工在干活，退出会把它们停下")
    }

    /// Turns from every conversation, including background ones; a turn that is
    /// already `unknown` is history, not work in flight.
    @Test func onlyRunningOrInterruptingTurnsCount() {
        let running = QuitActivity.running(turns: [
            (sessionID: "s1", state: "running"),
            (sessionID: "s2", state: "cancel_pending"),
            (sessionID: "s3", state: "running"),
            (sessionID: "s4", state: "unknown"),
            (sessionID: "s5", state: "succeeded"),
        ]) { id in ["s1": "主管", "s2": "主管", "s4": "写手"][id] }
        #expect(running.names == ["主管"])
        #expect(running.unnamed == 1)
        #expect(running.count == 2)

        #expect(QuitActivity.running(turns: [(sessionID: "s1", state: "unknown")]) { _ in "主管" } == .init())
    }

    /// §22.3: the settings reminder says what is lost and never offers to save.
    @Test @MainActor func settingsDraftReminderSaysWhatIsLost() {
        let lifecycle = AppLifecycle()
        lifecycle.activity = TerminationActivity()
        lifecycle.activity.unsavedSettingsTitle = "「日志」的改动还没保存"
        guard case .ask(let warning) = lifecycle.terminationDecision() else {
            Issue.record("有草稿时没有提醒")
            return
        }
        #expect(warning.kind == .settings)
        #expect(warning.title == "「日志」的改动还没保存")
        #expect(warning.body == "现在关掉，设置里没存上的都会丢掉。")
    }

    /// Item 1, probed on the real alert: Return and Esc both land on「回到设置」,
    /// and no key reaches「不保存，关掉」.
    @Test @MainActor func settingsReminderKeysGoBackToSettings() throws {
        let alert = QuitPrompt.alert(for: QuitWarning(kind: .settings, title: "「日志」的改动还没保存",
                                                      body: "现在关掉，设置里没存上的都会丢掉。"))
        #expect(alert.buttons.map(\.title) == ["回到设置", "不保存，关掉"])
        #expect(alert.buttons.filter { $0.keyEquivalent == "\r" }.map(\.title) == ["回到设置"])
        #expect(alert.buttons.last?.keyEquivalent == "")
        #expect(alert.buttons.last?.hasDestructiveAction == true)

        let escape = try #require(Self.key("\u{1b}", code: 53))
        #expect(QuitPrompt.button(for: escape, in: alert, kind: .settings)?.title == "回到设置")
        // Return is left to AppKit, which only finds it on「回到设置」.
        let enter = try #require(Self.key("\r", code: 36))
        #expect(QuitPrompt.button(for: enter, in: alert, kind: .settings) == nil)

        let first = NSApplication.ModalResponse.alertFirstButtonReturn.rawValue
        let second = NSApplication.ModalResponse.alertSecondButtonReturn.rawValue
        #expect(QuitPrompt.choice(for: .settings, response: first) == .cancel)
        #expect(QuitPrompt.choice(for: .settings, response: second) == .discard)
        #expect(QuitPrompt.choice(for: .settings, response: NSApplication.ModalResponse.abort.rawValue) == .cancel)
    }

    /// The work reminder keeps its buttons and keys.
    @Test @MainActor func workReminderIsUnchanged() throws {
        let alert = QuitPrompt.alert(for: QuitWarning(kind: .work, title: "主管还在干活，退出会把它停下",
                                                      body: "停下的那一轮不会自己接着做。"))
        #expect(alert.buttons.map(\.title) == ["取消", "仍然退出"])
        #expect(alert.buttons.filter { $0.keyEquivalent == "\r" }.map(\.title) == ["取消"])
        let escape = try #require(Self.key("\u{1b}", code: 53))
        #expect(QuitPrompt.button(for: escape, in: alert, kind: .work) == nil)
        #expect(QuitPrompt.choice(for: .work, response: NSApplication.ModalResponse.alertFirstButtonReturn.rawValue) == .cancel)
        #expect(QuitPrompt.choice(for: .work, response: NSApplication.ModalResponse.alertSecondButtonReturn.rawValue) == .quit)
    }

    private static func key(_ characters: String, code: UInt16) -> NSEvent? {
        NSEvent.keyEvent(with: .keyDown, location: .zero, modifierFlags: [], timestamp: 0, windowNumber: 0,
                         context: nil, characters: characters, charactersIgnoringModifiers: characters,
                         isARepeat: false, keyCode: code)
    }

    /// Item 2: logout, shutdown and restart arrive as a quit Apple event whose
    /// reason is an attribute. Those go through; a quit without a reason and ⌘Q
    /// (no Apple event at all) still ask.
    @Test @MainActor func logoutAndShutdownQuitWithoutAsking() {
        func quitEvent(_ reason: OSType?) -> NSAppleEventDescriptor {
            let event = NSAppleEventDescriptor(eventClass: AEEventClass(kCoreEventClass),
                                               eventID: AEEventID(kAEQuitApplication), targetDescriptor: nil,
                                               returnID: AEReturnID(kAutoGenerateReturnID),
                                               transactionID: AETransactionID(kAnyTransactionID))
            if let reason {
                event.setAttribute(NSAppleEventDescriptor(typeCode: reason), forKeyword: AEKeyword(kAEQuitReason))
            }
            return event
        }
        let lifecycle = AppLifecycle()
        lifecycle.activity = TerminationActivity()
        lifecycle.activity.busyWorkers = ["主管"]
        var asked = 0
        lifecycle.askBeforeQuitting = { _ in asked += 1; return .cancel }
        for reason in [kAELogOut, kAEReallyLogOut, kAEShowRestartDialog, kAEShowShutdownDialog, kAERestart, kAEShutDown] {
            lifecycle.currentQuitEvent = { quitEvent(reason) }
            #expect(lifecycle.shouldTerminate())
        }
        #expect(asked == 0)

        lifecycle.currentQuitEvent = { quitEvent(nil) }
        #expect(!lifecycle.shouldTerminate())
        lifecycle.currentQuitEvent = { nil }
        #expect(!lifecycle.shouldTerminate())
        #expect(asked == 2)
    }

    /// Item 4: the named sentence only fits one person. When the count is larger
    /// than the names, the counted sentence carries the real number.
    @Test func titleCountsPeopleWhenNamesFallShort() {
        #expect(AppLifecycle.workTitle(["主管"], count: 2) == "还有 2 个员工在干活，退出会把它们停下")
        #expect(AppLifecycle.workTitle(["主管"], count: 1) == "主管还在干活，退出会把它停下")
    }

    /// Item 4 through the models: two turns in flight, only one staff name known.
    @Test @MainActor func twoTurnsWithOneKnownNameAreCountedAsTwo() throws {
        let (conversation, token) = try Self.conversation()
        defer { try? FileManager.default.removeItem(at: token) }
        conversation.bots = [try Self.bot("b1", "主管")]
        conversation.sessions = [try Self.session("s1", bot: "b1"), try Self.session("s2", bot: "gone")]
        conversation.turns = [.init(id: "t1", sessionID: "s1"), .init(id: "t2", sessionID: "s2")]
        #expect(Self.decision(conversation) == "还有 2 个员工在干活，退出会把它们停下")
    }

    /// Item 3: the board has not been opened this launch, so no project state was
    /// read. A project task that is running still keeps the App from quitting.
    @Test @MainActor func runningProjectTaskAsksBeforeTheBoardIsOpened() throws {
        let (conversation, token) = try Self.conversation()
        defer { try? FileManager.default.removeItem(at: token) }
        conversation.bots = [try Self.bot("b1", "主管"), try Self.bot("b2", "写手")]
        conversation.work.bots = conversation.bots
        conversation.work.tasks = [try Self.task("t1", owner: "b2", state: "running", graph: true)]
        #expect(conversation.work.projections.isEmpty)
        #expect(Self.decision(conversation) == "还有 1 个员工在干活，退出会把它们停下")

        // A state this build does not know is not taken as idle either.
        conversation.work.tasks = [try Self.task("t1", owner: "b2", state: "paused", graph: true)]
        #expect(Self.decision(conversation) == "还有 1 个员工在干活，退出会把它们停下")

        // Two running tasks are at least two people.
        conversation.work.tasks = [try Self.task("t1", owner: "b2", state: "running", graph: true),
                                   try Self.task("t2", owner: "b1", state: "running", graph: false)]
        #expect(Self.decision(conversation) == "还有 2 个员工在干活，退出会把它们停下")
    }

    /// Item 4 with the board: the task is owned by one staff and run by another,
    /// whose turn is in flight. That is one person, not two.
    @Test @MainActor func boardTaskRunByAnotherStaffIsOnePerson() throws {
        let (conversation, token) = try Self.conversation()
        defer { try? FileManager.default.removeItem(at: token) }
        conversation.bots = [try Self.bot("b1", "主管"), try Self.bot("b2", "写手")]
        conversation.work.bots = conversation.bots
        conversation.sessions = [try Self.session("s1", bot: "b1")]
        conversation.turns = [.init(id: "run-1", sessionID: "s1")]
        conversation.work.tasks = [try Self.task("t1", owner: "b2", state: "running", graph: true)]
        #expect(Self.decision(conversation) == "主管还在干活，退出会把它停下")
    }

    /// The other side of item 3: a project task whose last known state is settled
    /// does not make every quit ask.
    @Test @MainActor func settledProjectTasksDoNotAsk() throws {
        let (conversation, token) = try Self.conversation()
        defer { try? FileManager.default.removeItem(at: token) }
        conversation.bots = [try Self.bot("b2", "写手")]
        conversation.work.tasks = try ["new", "waiting", "done", "dropped"].enumerated().map { index, state in
            try Self.task("t\(index)", owner: "b2", state: state, graph: true)
        }
        #expect(Self.decision(conversation) == nil)
    }

    /// The title the quit guard would show for these models, or nil when it lets go.
    @MainActor private static func decision(_ conversation: ConversationModel) -> String? {
        let activity = TerminationActivity()
        QuitWork(conversation: conversation, unsavedSettings: nil).publish(to: activity)
        let lifecycle = AppLifecycle()
        lifecycle.activity = activity
        lifecycle.currentQuitEvent = { nil }
        guard case .ask(let warning) = lifecycle.terminationDecision() else { return nil }
        return warning.title
    }

    private struct Proof: HumanProofProviding {
        func answer(decisionID: String, answer: String) async throws -> String { "" }
        func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { "" }
    }

    @MainActor private static func conversation() throws -> (ConversationModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data(UUID().uuidString.utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token)
        return (ConversationModel(client: client, proof: Proof()), token)
    }

    private static func decode<T: Decodable>(_ type: T.Type, _ object: [String: Any]) throws -> T {
        try JSONDecoder().decode(type, from: JSONSerialization.data(withJSONObject: object))
    }

    private static func bot(_ id: String, _ name: String) throws -> AnpaiAPI.Bot {
        try decode(AnpaiAPI.Bot.self, [
            "id": id, "name": name, "avatar": "circle", "type": "lead", "mode": "resident",
            "executors": [["cli": "fake", "model": "fake", "effort": "high"]], "studio": "fixture",
            "brief": "fixture", "listen": ["version": 1, "rules": []], "trust": "owner", "version": 1,
        ])
    }

    private static func session(_ id: String, bot: String) throws -> AnpaiAPI.Session {
        try decode(AnpaiAPI.Session.self, [
            "id": id, "bot_id": bot, "bot_version": 1, "cli": "fake", "cli_session_id": NSNull(),
            "state": "busy", "origin": "owner", "workdir": "/tmp", "started_at": "2026-12-10T00:00:00Z",
        ])
    }

    private static func task(_ id: String, owner: String, state: String, graph: Bool) throws -> AnpaiAPI.Task {
        try decode(AnpaiAPI.Task.self, [
            "id": id, "title": "一件活", "owner_bot": owner, "change": true, "line_id": NSNull(),
            "graph_ref": graph ? ["project": "p", "node": id] : NSNull(), "state": state,
            "evidence": [], "external_ref": NSNull(), "created_by": "owner", "revision": 1,
        ])
    }
}
