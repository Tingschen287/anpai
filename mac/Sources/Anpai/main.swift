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
            Group {
                if screenshot || !AppRuntime.packaged || service.state == .ready {
                    ShellView(store: store, quota: quota, preferences: preferences, state: state,
                              ringState: ringState, ringActions: ringActions)
                        .transition(Motion.fade)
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
                    case .starting: EmptyView()
                    case .failed: ServiceFailureView(service: service)
                    case .ready: EmptyView()
                    }
                }
            }
            .animation(Motion.animation(.fade), value: service.state == .ready)
            // The launch words live in an overlay that outlives `.starting`, so one that appeared
            // keeps its minimum stay even when the service is ready sooner; the shell branch above
            // still swaps in at once, so its tasks start on time. Once the hold ends the slot is
            // empty and shows nothing. A failed start takes the slot away, so 再试一次 gets a new,
            // empty one that waits its own 300ms.
            .overlay {
                if !screenshot && AppRuntime.packaged && !startFailed {
                    LoadingSlot(reading: service.state == .starting) {
                        HStack(spacing: Space.xs) {
                            ProgressView().controlSize(.small)
                            Text("正在启动本机服务…")
                        }
                    }
                    .allowsHitTesting(false)
                }
            }
            .frame(minWidth: 1100, minHeight: 700)
            .background {
                if let frameMeter { FrameMeterView(meter: frameMeter).accessibilityHidden(true) }
            }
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
