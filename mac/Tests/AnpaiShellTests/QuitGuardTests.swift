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

    /// §22.3: the settings reminder says what is lost, never offers to save, and
    /// both Return and Esc go back to the settings.
    @Test @MainActor func settingsDraftReminderGoesBackByDefaultAndOnEscape() {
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

        let first = NSApplication.ModalResponse.alertFirstButtonReturn.rawValue
        let second = NSApplication.ModalResponse.alertSecondButtonReturn.rawValue
        let escape = NSApplication.ModalResponse.abort.rawValue
        // Return lands on the default, which is「回到设置」; Esc is the safe side too.
        #expect(QuitPrompt.choice(for: .settings, response: second) == .cancel)
        #expect(QuitPrompt.choice(for: .settings, response: escape) == .cancel)
        #expect(QuitPrompt.choice(for: .settings, response: first) == .discard)
        // The work reminder is unchanged: only「仍然退出」quits.
        #expect(QuitPrompt.choice(for: .work, response: second) == .quit)
        #expect(QuitPrompt.choice(for: .work, response: escape) == .cancel)

        lifecycle.askBeforeQuitting = { _ in QuitPrompt.choice(for: .settings, response: second) }
        #expect(!lifecycle.shouldTerminate())
    }

    /// Logout, shutdown and restart arrive as a quit Apple event carrying a reason.
    @Test func logoutAndShutdownQuitWithoutAsking() {
        let quit = AEEventID(kAEQuitApplication)
        let core = AEEventClass(kCoreEventClass)
        #expect(AppLifecycle.isSystemQuit(eventClass: core, eventID: quit, quitReason: OSType(kAELogOut)))
        #expect(AppLifecycle.isSystemQuit(eventClass: core, eventID: quit, quitReason: OSType(kAEShutDown)))
        // ⌘Q carries no reason, so it still asks.
        #expect(!AppLifecycle.isSystemQuit(eventClass: core, eventID: quit, quitReason: nil))
        // Anything that is not a quit event is not a system quit.
        #expect(!AppLifecycle.isSystemQuit(eventClass: AEEventClass(kAECoreSuite), eventID: quit,
                                           quitReason: OSType(kAELogOut)))
    }
}
