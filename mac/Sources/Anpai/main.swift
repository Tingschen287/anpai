import AnpaiShell
import AppKit
import LiangUI
import SwiftUI
import Darwin

@MainActor private enum AppRuntime {
    static let packaged = Bundle.main.bundleURL.pathExtension == "app"
    /// The milestone harness starts this build and quits it from its own process.
    /// A prompt it cannot press would only hang the run, so it is skipped there.
    static let drivenByTestHarness = ProcessInfo.processInfo.environment["ANPAI_PACKAGE_TEST_MODE"] == "1"
    static let service = LocalServiceLauncher(configuration: LocalServiceConfiguration(
        resources: Bundle.main.resourceURL ?? Bundle.main.bundleURL,
        pythonPath: Bundle.main.object(forInfoDictionaryKey: "AnpaiPythonPath") as? String ?? "~/.local/bin/python3.12"))
}

/// The one reminder shown before quitting. Every line is a fixed sentence.
struct QuitWarning: Equatable {
    enum Kind: Equatable { case work, settings }
    let kind: Kind
    let title: String
    let body: String
}

enum QuitChoice: Equatable { case cancel, quit, discard }

@MainActor enum QuitPrompt {
    /// The alert as shown, built apart from `runModal` so its buttons and keys can
    /// be checked without opening a window.
    static func alert(for warning: QuitWarning) -> NSAlert {
        let alert = NSAlert()
        alert.messageText = warning.title
        alert.informativeText = warning.body
        alert.alertStyle = .warning
        switch warning.kind {
        case .work:
            alert.addButton(withTitle: "取消")
            alert.addButton(withTitle: "仍然退出")
            alert.buttons.first?.keyEquivalent = "\r"
        case .settings:
            // §22.3: going back is first and takes Return; no key reaches「不保存，关掉」.
            alert.addButton(withTitle: "回到设置")
            alert.addButton(withTitle: "不保存，关掉")
            alert.buttons.first?.keyEquivalent = "\r"
            alert.buttons.last?.keyEquivalent = ""
            alert.buttons.last?.hasDestructiveAction = true
        }
        return alert
    }

    /// The button a key press must reach that AppKit would not route by itself.
    /// AppKit gives Esc only to a button titled "Cancel", so in the settings
    /// reminder Esc is caught and pressed on「回到设置」, like Return.
    static func button(for event: NSEvent, in alert: NSAlert, kind: QuitWarning.Kind) -> NSButton? {
        guard kind == .settings, event.type == .keyDown, event.keyCode == 53 else { return nil }
        return alert.buttons.first
    }

    static func present(_ warning: QuitWarning) -> QuitChoice {
        let alert = alert(for: warning)
        let monitor = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { event in
            guard event.window === alert.window,
                  let button = button(for: event, in: alert, kind: warning.kind) else { return event }
            button.performClick(nil)
            return nil
        }
        defer { if let monitor { NSEvent.removeMonitor(monitor) } }
        return choice(for: warning.kind, response: alert.runModal().rawValue)
    }

    /// Esc and any unknown answer take the safe side; split out so the mapping is
    /// checked without opening a window.
    nonisolated static func choice(for kind: QuitWarning.Kind, response: Int) -> QuitChoice {
        let second = NSApplication.ModalResponse.alertSecondButtonReturn.rawValue
        switch kind {
        case .work:
            return response == second ? .quit : .cancel
        case .settings:
            return response == second ? .discard : .cancel
        }
    }
}

@MainActor final class AppLifecycle: NSObject, NSApplicationDelegate {
    private var terminateSignal: (any DispatchSourceProtocol)?
    /// Set by the SIGTERM handler. Logout and shutdown arrive the same way and
    /// must quit without asking; `tests/ui` closes the App this way too.
    private(set) var systemAskedToQuit = false
    private var quitConfirmed = false
    var activity = TerminationActivity.shared
    /// Replaced in tests; the real one is a modal alert.
    var askBeforeQuitting: @MainActor (QuitWarning) -> QuitChoice = QuitPrompt.present

    enum TerminationDecision: Equatable {
        case now
        case ask(QuitWarning)
    }

    func applicationDidFinishLaunching(_ notification: Notification) {
        // Shell-driven launches should have the same cleanup as the normal Quit command.
        signal(SIGTERM, SIG_IGN)
        installTerminationSource(DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)) {
            NSApplication.shared.terminate(nil)
        }
    }

    // The source must deliver events on the main queue.
    func installTerminationSource(_ source: any DispatchSourceProtocol, terminate: @escaping @MainActor () -> Void) {
        source.setEventHandler { MainActor.assumeIsolated {
            self.systemAskedToQuit = true
            terminate()
        } }
        source.resume()
        terminateSignal = source
    }

    /// Ask only when work would be lost, and never for a system quit.
    func terminationDecision() -> TerminationDecision {
        guard !quitConfirmed, !systemAskedToQuit, !AppRuntime.drivenByTestHarness, !systemQuitRequested else { return .now }
        if let title = activity.unsavedSettingsTitle {
            return .ask(QuitWarning(kind: .settings, title: title,
                                    body: "现在关掉，设置里没存上的都会丢掉。"))
        }
        guard activity.hasWorkInFlight else { return .now }
        return .ask(QuitWarning(kind: .work,
                                title: Self.workTitle(activity.busyWorkers, count: activity.runningCount),
                                body: "停下的那一轮不会自己接着做。"))
    }

    /// Where the quit Apple event is read from; replaced in tests.
    var currentQuitEvent: @MainActor () -> NSAppleEventDescriptor? = { NSAppleEventManager.shared().currentAppleEvent }

    /// Logout, shutdown and restart quit the App with a quit reason. Those must
    /// go through: cancelling them leaves the system waiting on this window.
    nonisolated static func isSystemQuit(_ event: NSAppleEventDescriptor?) -> Bool {
        guard let event, event.eventClass == AEEventClass(kCoreEventClass),
              event.eventID == AEEventID(kAEQuitApplication) else { return false }
        // The reason is an attribute of the event (`kAEQuitReason`); the parameter
        // is read too in case a sender puts it there.
        let why = AEKeyword(kAEQuitReason)
        return (event.attributeDescriptor(forKeyword: why) ?? event.paramDescriptor(forKeyword: why)) != nil
    }

    private var systemQuitRequested: Bool { Self.isSystemQuit(currentQuitEvent()) }

    /// The final words only had a named form and a counted form. The named form
    /// fits one person only; otherwise the counted form carries the real number.
    nonisolated static func workTitle(_ names: [String], count: Int) -> String {
        let people = max(names.count, count, 1)
        if names.count == 1 && people == 1 { return "\(names[0])还在干活，退出会把它停下" }
        return "还有 \(people) 个员工在干活，退出会把它们停下"
    }

    func applicationShouldTerminate(_ sender: NSApplication) -> NSApplication.TerminateReply {
        shouldTerminate() ? .terminateNow : .terminateCancel
    }

    /// Returns true when the App may quit now. Split from the AppKit reply so the
    /// decision can be exercised without starting AppKit.
    func shouldTerminate() -> Bool {
        switch terminationDecision() {
        case .now:
            return true
        case .ask(let warning):
            switch askBeforeQuitting(warning) {
            case .cancel:
                return false
            case .quit, .discard:
                quitConfirmed = true
                return true
            }
        }
    }

    func applicationWillTerminate(_ notification: Notification) { AppRuntime.service.stop() }
}

struct AnpaiApp: App {
    @NSApplicationDelegateAdaptor(AppLifecycle.self) private var appLifecycle
    @State private var service = AppRuntime.service
    @State private var preferences: ShellPreferences
    @State private var store: ProjectStore
    @State private var quota: any QuotaDataSource
    @State private var state: ShellState
    @State private var ringState: ShellRingState
    @State private var ringActions: ShellRingActions
    private let screenshot: Bool

    init() {
        let environment = ProcessInfo.processInfo.environment
        let rendering = environment["ANPAI_RENDER"] != nil
        let liveRendering = environment["ANPAI_RENDER_LIVE"] != nil
        let quotaShots = environment["ANPAI_RENDER_QUOTA"] != nil
        let screenshot = rendering || liveRendering || quotaShots
        let isolatedTest = environment["ANPAI_PACKAGE_TEST_MODE"] == "1"
        self.screenshot = screenshot
        // Rendering is temporary and must not change the user's preferences.
        let preferences = ShellPreferences(defaults: screenshot || isolatedTest ? nil : .standard)
        _preferences = State(initialValue: preferences)
        // Layout and quota shots never touch the read service. Live rendering does.
        let projectStore = (rendering || quotaShots || isolatedTest) ? ProjectStore(snapshot: .fixture) : ProjectStore(client: ReadServiceClient.local())
        let state = ShellState(preferences: preferences) { [weak projectStore] in projectStore?.selectedNode = nil }
        let ringState = ShellRingState(numbers: preferences.quotaNumbers)
        _store = State(initialValue: projectStore)
        // Only normal launches construct Liang's production model. Screenshot
        // launches use isolated fixture providers and in-memory snapshots.
        let quota: any QuotaDataSource
        if rendering || isolatedTest {
            quota = SyntheticQuotaModel()
        } else if quotaShots {
            let home = FileManager.default.temporaryDirectory
                .appendingPathComponent("anpai-render-quota-\(UUID().uuidString)", isDirectory: true)
            let samples = environment["ANPAI_QUOTA_UNKNOWN"] == "1" ? [] : OfflineQuotaFixture.screenshotSamples()
            quota = LiveQuotaModel(core: OfflineQuotaFixture.makeModel(home: home, samples: samples))
        } else {
            quota = LiveQuotaModel()
        }
        _quota = State(initialValue: quota)
        _state = State(initialValue: state)
        _ringState = State(initialValue: ringState)
        _ringActions = State(initialValue: ShellRingActions(state: ringState, preferences: preferences) {
            state.showsBoard = true
        })
    }

    var body: some Scene {
        WindowGroup("安排") {
            Group {
                if screenshot || !AppRuntime.packaged || service.state == .ready {
                    ShellView(store: store, quota: quota, preferences: preferences, state: state,
                              ringState: ringState, ringActions: ringActions)
                        .task {
                            if screenshot {
                                if await Renderer.runIfAsked(store: store, quota: quota, preferences: preferences,
                                                             state: state, ringState: ringState, ringActions: ringActions) {
                                    exit(0)
                                }
                            } else {
                                (quota as? LiveQuotaModel)?.start()
                                await store.refresh()
                                await store.restoreSelection(state.route)
                            }
                        }
                } else {
                    switch service.state {
                    case .starting: ProgressView("正在启动本机服务…")
                    case .failed: ServiceFailureView(service: service)
                    case .ready: EmptyView()
                    }
                }
            }
            .frame(minWidth: 1100, minHeight: 700)
            .task {
                if AppRuntime.packaged && !screenshot { await service.start() }
            }
        }
        .defaultSize(width: 1440, height: 900)
    }
}

/// W4: a failed start is not a dead end. The person retries or quits, and the
/// raw error stays behind「详细」.
private struct ServiceFailureView: View {
    let service: LocalServiceLauncher

    var body: some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            Text(service.failure?.reason ?? "本机服务没起来。")
                .font(.headline)
            if let detail = service.failure?.detail {
                DisclosureGroup("详细") {
                    Text(detail).font(.caption).textSelection(.enabled)
                }
            }
            HStack(spacing: Space.xs) {
                Button("再试一次") { Task { await service.retry() } }
                Button("退出") { NSApplication.shared.terminate(nil) }
            }
            .padding(.top, Space.xs)
        }
        .padding()
        .frame(maxWidth: 560, alignment: .leading)
    }
}

AnpaiApp.main()
