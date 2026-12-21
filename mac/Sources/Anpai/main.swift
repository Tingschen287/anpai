import AnpaiShell
import AppKit
import LiangUI
import SwiftUI
import Darwin

@MainActor private enum AppRuntime {
    static let packaged = Bundle.main.bundleURL.pathExtension == "app"
    static let service = LocalServiceLauncher(configuration: LocalServiceConfiguration(
        resources: Bundle.main.resourceURL ?? Bundle.main.bundleURL,
        pythonPath: Bundle.main.object(forInfoDictionaryKey: "AnpaiPythonPath") as? String ?? "~/.local/bin/python3.12"))
}

@MainActor final class AppLifecycle: NSObject, NSApplicationDelegate {
    private var terminateSignal: (any DispatchSourceProtocol)?
    func applicationDidFinishLaunching(_ notification: Notification) {
        // Shell-driven launches should have the same cleanup as the normal Quit command.
        signal(SIGTERM, SIG_IGN)
        installTerminationSource(DispatchSource.makeSignalSource(signal: SIGTERM, queue: .main)) {
            NSApplication.shared.terminate(nil)
        }
    }

    // The source must deliver events on the main queue.
    func installTerminationSource(_ source: any DispatchSourceProtocol, terminate: @escaping @MainActor () -> Void) {
        source.setEventHandler { MainActor.assumeIsolated { terminate() } }
        source.resume()
        terminateSignal = source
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
    private let sessionDefaults: UserDefaults?
    private let screenshot: Bool
    /// Frame timing for the windowed UI run; nil, and nothing runs, unless the run asked for it.
    private let frameMeter: FrameMeter?

    init() {
        let environment = ProcessInfo.processInfo.environment
        let rendering = environment["ANPAI_RENDER"] != nil
        let liveRendering = environment["ANPAI_RENDER_LIVE"] != nil
        let quotaShots = environment["ANPAI_RENDER_QUOTA"] != nil
        let screenshot = rendering || liveRendering || quotaShots
        let isolatedTest = environment["ANPAI_PACKAGE_TEST_MODE"] == "1"
        self.screenshot = screenshot
        sessionDefaults = screenshot || isolatedTest ? nil : .standard
        frameMeter = FrameMeter.logURL(in: environment).flatMap { FrameMeter.start(writingTo: $0) }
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

    private var startFailed: Bool {
        if case .failed = service.state { true } else { false }
    }

    var body: some Scene {
        WindowGroup("安排") {
            WindowRoot(service: service, packaged: AppRuntime.packaged, screenshot: screenshot, frameMeter: frameMeter,
                       start: { await service.start() }) {
                ShellView(store: store, quota: quota, preferences: preferences, state: state,
                          ringState: ringState, ringActions: ringActions, sessionDefaults: sessionDefaults)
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
            } launchWords: {
                // The launch words live in an overlay that outlives `.starting`, so one that appeared
                // keeps its minimum stay even when the service is ready sooner; the shell branch above
                // still swaps in at once, so its tasks start on time. Once the hold ends the slot is
                // empty and shows nothing. A failed start takes the slot away, so 再试一次 gets a new,
                // empty one that waits its own 300ms.
                if !screenshot && AppRuntime.packaged && !startFailed {
                    LoadingSlot(owner: LoadingSlotOwner.startup, reading: service.state == .starting) {
                        HStack(spacing: Space.xs) {
                            ProgressView().controlSize(.small)
                            Text("正在启动本机服务…")
                        }
                    }
                    .allowsHitTesting(false)
                }
            }
        }
        .windowStyle(.hiddenTitleBar)
        .defaultSize(width: 1440, height: 900)
    }
}

/// What the window holds from its first frame. The ground is always there, so the first window has
/// solid content to mount and draw before the service answers; the shell or the failed page comes in
/// over it. The service start hangs on this chain, which is never swapped out or empty, so it runs
/// once the window is there and not only if an empty branch happened to be mounted.
struct WindowRoot<Content: View, LaunchWords: View>: View {
    /// Its state is what the window waits on.
    let service: LocalServiceLauncher
    /// A package waits for the service before it shows the shell; a bare run shows it at once.
    let packaged: Bool
    /// A rendering run shows the shell at once and never starts the service.
    let screenshot: Bool
    /// Frame timing for the windowed UI run; nil, and nothing is drawn for it.
    let frameMeter: FrameMeter?
    /// Starts the service.
    let start: () async -> Void
    /// The shell.
    @ViewBuilder let content: () -> Content
    /// The launch words, over everything.
    @ViewBuilder let launchWords: () -> LaunchWords

    var body: some View {
        ZStack {
            // The ground. It fills the window from the first frame; the shell paints over it.
            Rectangle().fill(.background).accessibilityHidden(true)
            if screenshot || !packaged || service.state == .ready {
                content().transition(Motion.fade)
            } else {
                switch service.state {
                case .starting: EmptyView()
                case .failed: ServiceFailureView(service: service).transition(Motion.fade)
                case .ready: EmptyView()
                }
            }
        }
        .animation(Motion.animation(.fade), value: service.state)
        .overlay { launchWords() }
        .frame(minWidth: 1100, minHeight: 700)
        .background {
            if let frameMeter { FrameMeterView(meter: frameMeter).accessibilityHidden(true) }
        }
        .task {
            if packaged && !screenshot { await start() }
        }
    }
}

private struct ServiceFailureView: View {
    let service: LocalServiceLauncher

    var body: some View {
        VStack(spacing: Space.m) {
            Image(systemName: "exclamationmark.triangle")
                .font(.system(size: 28, weight: .medium))
                .foregroundStyle(.orange)
                .accessibilityHidden(true)
            Text("本机服务没起来")
                .font(.system(size: 20, weight: .semibold))
                .accessibilityAddTraits(.isHeader)
            if let failure = service.failure, failure.portInUse != nil {
                Text(failure.reason)
            }
            Text(service.failure?.recovery ?? LocalServiceFailure.retryInstructions)
                .foregroundStyle(.secondary)
                .multilineTextAlignment(.center)
                .fixedSize(horizontal: false, vertical: true)

            HStack(spacing: Space.m) {
                Button("退出") { NSApplication.shared.terminate(nil) }
                    .buttonStyle(ChatSecondaryButtonStyle())
                Button("再试一次") { Task { await service.retry() } }
                    .buttonStyle(ChatPrimaryButtonStyle())
                    .keyboardShortcut(.defaultAction)
            }
            if let detail = service.failure?.detail {
                DisclosureGroup("详细") {
                    ScrollView {
                        Text(detail)
                            .font(.caption)
                            .textSelection(.enabled)
                            .frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .frame(maxHeight: 120)
                }
                .font(.callout)
            }
        }
        .padding(Space.l)
        .frame(maxWidth: 460)
        .background(.background.secondary, in: RoundedRectangle(cornerRadius: 16))
    }
}

AnpaiApp.main()
