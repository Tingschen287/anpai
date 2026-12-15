import SwiftUI

public struct ContextColumn: View {
    let store: ProjectStore
    let state: ShellState
    /// Owned by the shell so an in-flight submit keeps its key while the right
    /// column is collapsed and rebuilt.
    let actions: PanelActionStore
    let pluginSettings: PluginSettingsModel?
    let openSettings: ((SettingsSection) -> Void)?
    let close: () -> Void
    /// The shell passes its own store, so the column can close and reopen, or
    /// step aside for the events page or the board, and keep what is open (H2).
    /// The shell then also runs its stream; a column without one runs its own.
    @State var panels: SidebarPanelStore
    private let ownsPanels: Bool
    @Environment(\.colorScheme) private var scheme

    init(store: ProjectStore, state: ShellState, actions: PanelActionStore,
         panels: SidebarPanelStore? = nil,
         pluginSettings: PluginSettingsModel? = nil,
         openSettings: ((SettingsSection) -> Void)? = nil,
         close: @escaping () -> Void) {
        self.store = store
        self.state = state
        self.actions = actions
        self.pluginSettings = pluginSettings
        self.openSettings = openSettings
        self.close = close
        ownsPanels = panels == nil
        _panels = State(initialValue: panels ?? SidebarPanelStore.local(actions: actions))
    }

    private func reload() {
        panels.graph.reread()
        Task { await panels.refresh() }
    }

    private func collapse() {
        withAnimation(Motion.animation(.structure)) { close() }
    }

    public var body: some View {
        let dark = scheme == .dark
        let chat = state.route.section == .conversation && !state.showsWork
        VStack(spacing: 0) {
            HStack(spacing: Space.xxs) {
                Text(chat ? "关联项目" : "项目").font(.system(size: chat ? Metrics.chatTitle : 15, weight: .semibold))
                    .accessibilityIdentifier("context-title")
                Spacer()
                if chat {
                    ChatIconButton("arrow.clockwise", help: "重新读取", action: reload)
                    ChatIconButton("xmark", help: "收起关联项目", action: collapse)
                } else {
                    SmallIconButton("arrow.clockwise", help: "重新读取", action: reload)
                    SmallIconButton("xmark", help: "收起", action: collapse)
                }
            }
            .padding(.leading, Space.m).padding(.trailing, Space.xs)
            .frame(height: chat ? Metrics.chatHeader : Metrics.header)
            .background { if chat { Color.clear.contentShape(Rectangle()).gesture(WindowDragGesture()) } }
            .overlay(alignment: .bottom) { Hairline() }

            let graphClosed = Self.showsGraphAccess(panels)
            // The content is mounted the moment it is in, so what it starts (the graph panel's access
            // check) starts then, once. The loading slot lies over it and only covers it while its
            // words keep their minimum stay.
            Group {
            if panels.loading && panels.entries.isEmpty && !graphClosed {
                Color.clear
            } else if panels.entries.isEmpty && !graphClosed {
                Text(panels.hasError ? "面板读取失败" : "暂无面板")
                    .font(.system(size: 12)).foregroundStyle(ShellPalette.soft(dark))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: Space.m) {
                        if panels.hasError {
                            Text("面板读取失败").font(.caption).foregroundStyle(ShellPalette.soft(dark))
                        }
                        if graphClosed {
                            GraphAccessLine(graph: panels.graph, openSettings: openSettings)
                                .font(.system(size: 12))
                                .task { await panels.graph.run() }
                        }
                        ForEach(panels.entries) { entry in
                            switch entry {
                            case .panel(let panel):
                                if panel.id == GraphPanelStore.panelKey {
                                    GraphPanelView(panel: panel, graph: panels.graph, actions: actions,
                                                   openSettings: openSettings)
                                } else {
                                    PluginPanelView(panel: panel, actions: actions)
                                }
                            case .failure(let failure):
                                VStack(alignment: .leading, spacing: Space.xxs) {
                                    Text(verbatim: failure.title).font(.system(size: 13, weight: .semibold))
                                    Text(verbatim: failure.message).font(.system(size: 12))
                                        .foregroundStyle(ShellPalette.soft(dark))
                                }
                                .frame(maxWidth: .infinity, alignment: .leading)
                            }
                        }
                    }
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .padding(Space.m)
                }
            }
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .overlay {
                LoadingSlot(owner: ObjectIdentifier(panels), reading: panels.loading && panels.entries.isEmpty && !graphClosed) {
                    ProgressView().controlSize(.small).frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(ShellPalette.background(dark))
                }
            }
        }
        .frame(maxHeight: .infinity)
        .background {
            if chat { ChatSidebarFill() } else { ShellPalette.background(dark) }
        }
        .overlay(alignment: .leading) { Hairline(vertical: true) }
        .task {
            let env = ProcessInfo.processInfo.environment
            if ownsPanels && env["ANPAI_RENDER"] == nil && env["ANPAI_RENDER_QUOTA"] == nil && env["ANPAI_RENDER_LIVE"] == nil {
                await panels.run()
            }
        }
        .task {
            if ownsPanels, let pluginSettings { await panels.observeSettings(pluginSettings) }
        }
        .task {
            if ownsPanels, let pluginSettings { await panels.graph.observeSettings(pluginSettings) }
        }
    }

    /// When settings closed project access the service hides the project panel
    /// itself; the column still says so and offers the way back.
    static func showsGraphAccess(_ panels: SidebarPanelStore) -> Bool {
        panels.graph.closedForSettings && !panels.entries.contains { $0.id == GraphPanelStore.panelKey }
    }
}
