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
    private let rendering: Bool

    init() {
        let rendering = ProcessInfo.processInfo.environment["ANPAI_RENDER"] != nil
        self.rendering = rendering
        let defaults = rendering ? UserDefaults(suiteName: "Anpai.Render")! : .standard
        if rendering { defaults.removePersistentDomain(forName: "Anpai.Render") }
        let preferences = ShellPreferences(defaults: defaults)
        let state = ShellState(preferences: preferences)
        let ringState = ShellRingState(numbers: preferences.quotaNumbers)
        _preferences = State(initialValue: preferences)
        _store = State(initialValue: rendering ? ProjectStore(snapshot: .fixture) : ProjectStore(client: ReadServiceClient.local()))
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
                    if rendering {
                        if await Renderer.runIfAsked(store: store, quota: quota, preferences: preferences,
                                                     state: state, ringState: ringState, ringActions: ringActions) {
                            exit(0)
                        }
                    } else {
                        await store.refresh()
                        (quota as? LiveQuotaModel)?.start()
                    }
                }
        }
        .defaultSize(width: 1440, height: 900)
    }
}

AnpaiApp.main()
