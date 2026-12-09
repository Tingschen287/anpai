import Foundation
import Testing
@testable import Anpai
@testable import AnpaiShell

/// N1: the App asks before quitting with work in flight, and never asks when the
/// system sends SIGTERM (logout, shutdown, and the milestone harness all use it).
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

    @Test func workTitleNamesOneOrCountsMany() {
        #expect(AppLifecycle.workTitle(["主管"], count: 1) == "主管还在干活，退出会把它停下")
        #expect(AppLifecycle.workTitle(["主管", "写手"], count: 2) == "还有 2 个员工在干活，退出会把它们停下")
        // No name known: the counted sentence with the number in flight.
        #expect(AppLifecycle.workTitle([], count: 1) == "还有 1 个员工在干活，退出会把它们停下")
        #expect(AppLifecycle.workTitle([], count: 2) == "还有 2 个员工在干活，退出会把它们停下")
    }

    /// The shell writes the shared snapshot; the guard reads it. This is the path
    /// a real quit takes, so it is checked here rather than through a view.
    @Test @MainActor func sharedActivityAsksBeforeQuitting() {
        let activity = TerminationActivity.shared
        defer {
            activity.busyWorkers = []
            activity.hasUnconfirmedReply = false
            activity.hasRunningWork = false
            activity.unsavedSettingsTitle = nil
        }
        var asked: QuitWarning?
        let lifecycle = AppLifecycle()
        lifecycle.activity = activity
        lifecycle.askBeforeQuitting = { asked = $0; return .cancel }

        activity.busyWorkers = ["主管"]
        #expect(!lifecycle.shouldTerminate())
        #expect(asked?.title == "主管还在干活，退出会把它停下")
        #expect(asked?.body == "停下的那一轮不会自己接着做。")

        // Nothing in flight: no prompt.
        activity.busyWorkers = []
        asked = nil
        #expect(lifecycle.shouldTerminate())
        #expect(asked == nil)

        // A receipt that never came back also counts, without a name to show.
        activity.hasUnconfirmedReply = true
        do {
            var titled: String?
            lifecycle.askBeforeQuitting = { warning in
                titled = warning.title
                return .cancel
            }
            #expect(!lifecycle.shouldTerminate())
            #expect(titled == "还有 1 个员工在干活，退出会把它们停下")
        }
    }

    @Test @MainActor func unsavedSettingsRemindBeforeWorkAndCanSave() {
        let lifecycle = AppLifecycle()
        lifecycle.activity = TerminationActivity()
        lifecycle.activity.unsavedSettingsTitle = "「日志」的改动还没保存"
        var saved = 0
        lifecycle.activity.saveUnsavedSettings = { saved += 1; return true }
        lifecycle.askBeforeQuitting = { warning in
            #expect(warning.kind == .settings)
            #expect(warning.title == "「日志」的改动还没保存")
            #expect(warning.body == "不保存的话，这些改动会丢掉。")
            #expect(warning.canSave)
            return .save
        }
        #expect(lifecycle.shouldTerminate())
        #expect(saved == 1)
    }

    @Test @MainActor func failedSaveKeepsTheAppOpen() {
        let lifecycle = AppLifecycle()
        lifecycle.activity = TerminationActivity()
        lifecycle.activity.unsavedSettingsTitle = "定时计划还没保存"
        lifecycle.activity.saveUnsavedSettings = { false }
        lifecycle.askBeforeQuitting = { _ in .save }
        #expect(!lifecycle.shouldTerminate())
    }
}
