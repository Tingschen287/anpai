import SwiftUI

public struct ContextColumn: View {
    let store: ProjectStore
    let state: ShellState
    let close: () -> Void
    @State private var panels = SidebarPanelStore.local()
    @Environment(\.colorScheme) private var scheme

    public init(store: ProjectStore, state: ShellState, close: @escaping () -> Void) {
        self.store = store
        self.state = state
        self.close = close
    }

    public var body: some View {
        let dark = scheme == .dark
        VStack(spacing: 0) {
            HStack(spacing: Space.xxs) {
                Text("面板").font(.system(size: 15, weight: .semibold))
                    .accessibilityIdentifier("context-title")
                Spacer()
                SmallIconButton("arrow.clockwise", help: "刷新") {
                    panels.graph.reload()
                    Task { await panels.refresh() }
                }
                SmallIconButton("xmark", help: "收起", action: close)
            }
            .padding(.leading, Space.m).padding(.trailing, Space.xs)
            .frame(height: Metrics.header)
            .overlay(alignment: .bottom) { Hairline() }

            if panels.loading && panels.entries.isEmpty {
                ProgressView().controlSize(.small).frame(maxWidth: .infinity, maxHeight: .infinity)
            } else if panels.entries.isEmpty {
                Text(panels.hasError ? "面板读取失败" : "暂无面板")
                    .font(.system(size: 12)).foregroundStyle(ShellPalette.muted(dark))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            } else {
                ScrollView {
                    VStack(alignment: .leading, spacing: Space.m) {
                        if panels.hasError {
                            Text("面板读取失败").font(.caption).foregroundStyle(ShellPalette.muted(dark))
                        }
                        ForEach(panels.entries) { entry in
                            switch entry {
                            case .panel(let panel):
                                if panel.id == GraphPanelStore.panelKey {
                                    GraphPanelView(panel: panel, graph: panels.graph, actions: panels.actions)
                                } else {
                                    PluginPanelView(panel: panel, actions: panels.actions)
                                }
                            case .failure(let failure):
                                VStack(alignment: .leading, spacing: Space.xxs) {
                                    Text(verbatim: failure.title).font(.system(size: 13, weight: .semibold))
                                    Text(verbatim: failure.message).font(.system(size: 12))
                                        .foregroundStyle(ShellPalette.muted(dark))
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
        .frame(maxHeight: .infinity)
        .background(ShellPalette.background(dark))
        .overlay(alignment: .leading) { Hairline(vertical: true) }
        .task {
            let env = ProcessInfo.processInfo.environment
            if env["ANPAI_RENDER"] == nil && env["ANPAI_RENDER_QUOTA"] == nil && env["ANPAI_RENDER_LIVE"] == nil {
                await panels.run()
            }
        }
    }
}
