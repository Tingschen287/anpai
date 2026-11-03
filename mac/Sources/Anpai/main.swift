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
        if quotaShots, environment["ANPAI_QUOTA_SNAPSHOT"] == nil {
            let url = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-quota-fixture.json")
            if environment["ANPAI_QUOTA_UNKNOWN"] == "1" {
                try? FileManager.default.removeItem(at: url)
            } else {
                try? QuotaSnapshotFixture.writeSample(to: url)
            }
            setenv("ANPAI_QUOTA_SNAPSHOT", url.path, 1)
        }
        let screenshot = rendering || liveRendering || quotaShots
        self.screenshot = screenshot
        let defaults = screenshot ? UserDefaults(suiteName: "Anpai.Render")! : .standard
        if screenshot { defaults.removePersistentDomain(forName: "Anpai.Render") }
        let preferences = ShellPreferences(defaults: defaults)
        _preferences = State(initialValue: preferences)
        // Layout and quota shots never touch the read service. Live rendering does.
        let projectStore = (rendering || quotaShots) ? ProjectStore(snapshot: .fixture) : ProjectStore(client: ReadServiceClient.local())
        let state = ShellState(preferences: preferences) { [weak projectStore] in projectStore?.selectedNode = nil }
        let ringState = ShellRingState(numbers: preferences.quotaNumbers)
        _store = State(initialValue: projectStore)
        // Layout shots stay on the synthetic fixture. Quota shots, a normal
        // launch and the live-read shot use the snapshot-backed model.
        _quota = State(initialValue: rendering ? SyntheticQuotaModel() : LiveQuotaModel())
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
                        await store.refresh()
                        await store.restoreSelection(state.route)
                        (quota as? LiveQuotaModel)?.start()
                    }
                }
        }
        .defaultSize(width: 1440, height: 900)
    }
}

AnpaiApp.main()
