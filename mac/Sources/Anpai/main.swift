import AnpaiShell
import AppKit
import LiangUI
import SwiftUI

struct AnpaiApp: App {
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
        self.screenshot = screenshot
        // Rendering is temporary and must not change the user's preferences.
        let preferences = ShellPreferences(defaults: screenshot ? nil : .standard)
        _preferences = State(initialValue: preferences)
        // Layout and quota shots never touch the read service. Live rendering does.
        let projectStore = (rendering || quotaShots) ? ProjectStore(snapshot: .fixture) : ProjectStore(client: ReadServiceClient.local())
        let state = ShellState(preferences: preferences) { [weak projectStore] in projectStore?.selectedNode = nil }
        let ringState = ShellRingState(numbers: preferences.quotaNumbers)
        _store = State(initialValue: projectStore)
        // Only normal launches construct Liang's production model. Screenshot
        // launches use isolated fixture providers and in-memory snapshots.
        let quota: any QuotaDataSource
        if rendering {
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
            ShellView(store: store, quota: quota, preferences: preferences, state: state,
                      ringState: ringState, ringActions: ringActions)
                .frame(minWidth: 1100, minHeight: 700)
                .task {
                    if screenshot {
                        if await Renderer.runIfAsked(store: store, quota: quota, preferences: preferences,
                                                     state: state, ringState: ringState, ringActions: ringActions) {
                            exit(0)
                        }
                    } else {
                        // Start quota polling before waiting for the read service;
                        // a stalled socket must not hold the first pass up.
                        (quota as? LiveQuotaModel)?.start()
                        await store.refresh()
                        await store.restoreSelection(state.route)
                    }
                }
        }
        .defaultSize(width: 1440, height: 900)
    }
}

AnpaiApp.main()
