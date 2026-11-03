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
        let offline: OfflineProviderBuilder?
        if quotaShots {
            // 额度截图全部走离线替身：文件当接口、环境变量当钥匙、JSONL 当
            // 历史（构造路径与量 App 同一条，见 OfflineProviderBuilder）。
            // UNKNOWN 变体一个来源都不给：全部来源保持未知。
            let home = FileManager.default.temporaryDirectory
                .appendingPathComponent("anpai-render-quota-\(UUID().uuidString)", isDirectory: true)
            let samples = environment["ANPAI_QUOTA_UNKNOWN"] == "1" ? [] : OfflineProviderBuilder.screenshotSamples()
            offline = OfflineProviderBuilder(home: home, samples: samples)
        } else {
            offline = nil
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
        // Layout shots stay on the synthetic fixture. A quota shot reads its
        // offline sources through the same live model a normal launch uses;
        // so does a live launch, with the real embedded 量 builder.
        let builder: ProviderBuilding = offline ?? LiangProviderBuilder()
        let kept = quotaShots ? LiangKeptQuotas(url: nil) : LiangKeptQuotas()
        _quota = State(initialValue: rendering ? SyntheticQuotaModel() : LiveQuotaModel(builder: builder, kept: kept))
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
