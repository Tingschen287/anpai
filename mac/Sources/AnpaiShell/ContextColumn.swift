import AppKit
import SwiftUI

public struct ContextColumn: View {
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

    init(store _: ProjectStore, state _: ShellState, actions: PanelActionStore,
         panels: SidebarPanelStore? = nil,
         pluginSettings: PluginSettingsModel? = nil,
         openSettings: ((SettingsSection) -> Void)? = nil,
         close: @escaping () -> Void) {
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

    public var body: some View {
        let dark = scheme == .dark
        VStack(spacing: 0) {
            HStack(spacing: Space.xxs) {
                Text("关联项目").font(.system(size: Metrics.chatTitle, weight: .semibold))
                    .accessibilityIdentifier("context-title")
                Spacer(minLength: 0)
                ChatIconButton("arrow.clockwise", help: "重新读取", action: reload)
                ChatIconButton("xmark", help: "收起关联项目", action: close)
            }
            .padding(.leading, Space.m).padding(.trailing, Space.xs)
            .chatTitleBar()
            .overlay(alignment: .bottom) { Hairline() }

            let graphClosed = Self.showsGraphAccess(panels)
            // The content is mounted the moment it is in, so what it starts (the graph panel's access
            // check) starts then, once. The loading slot lies over it and only covers it while its
            // words keep their minimum stay.
            Group {
                if panels.entries.isEmpty && !graphClosed {
                    if panels.hasError {
                        VStack(alignment: .leading, spacing: Space.xs) {
                            readFailure("面板读取失败")
                        }
                        .padding(Space.m)
                    } else if panels.loading {
                        Color.clear
                    } else {
                        Text("暂无面板").foregroundStyle(ShellPalette.soft(dark))
                    }
                } else {
                    ScrollView {
                        VStack(alignment: .leading, spacing: Space.m) {
                            if panels.hasError { readFailure("面板读取失败") }
                            if graphClosed {
                                GraphAccessLine(graph: panels.graph, openSettings: openSettings)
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
                                            .buttonStyle(ChatPrimaryButtonStyle())
                                    }
                                case .failure(let failure):
                                    VStack(alignment: .leading, spacing: Space.xxs) {
                                        Text(verbatim: failure.title).fontWeight(.semibold)
                                        readFailure(failure.message)
                                    }
                                }
                            }
                        }
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(Space.m)
                    }
                }
            }
            .font(.system(size: 12))
            .frame(maxWidth: .infinity, maxHeight: .infinity)
            .overlay {
                LoadingSlot(owner: ObjectIdentifier(panels), reading: panels.loading && panels.entries.isEmpty && !graphClosed) {
                    ProgressView().controlSize(.small).frame(maxWidth: .infinity, maxHeight: .infinity)
                        .background(ShellPalette.background(dark))
                }
            }
        }
        .frame(maxHeight: .infinity)
        .background { ChatSidebarFill() }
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

    private func readFailure(_ message: String) -> some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            Text(verbatim: message).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
            Button("重新读取", action: reload).buttonStyle(TextButtonStyle())
        }
    }

    /// When settings closed project access the service hides the project panel
    /// itself; the column still says so and offers the way back.
    static func showsGraphAccess(_ panels: SidebarPanelStore) -> Bool {
        panels.graph.closedForSettings && !panels.entries.contains { $0.id == GraphPanelStore.panelKey }
    }
}

/// A successful copy keeps its button and location, even when clicked again
/// before the receipt has gone away.
struct CopyFeedbackButton: View {
    let title: String
    let text: String
    @State private var receipt: UUID?

    var body: some View {
        Button {
            NSPasteboard.general.clearContents()
            if NSPasteboard.general.setString(text, forType: .string) { receipt = UUID() }
        } label: {
            ZStack {
                Text(title).hidden().accessibilityHidden(true)
                Text("已复制").hidden().accessibilityHidden(true)
                Text(receipt == nil ? title : "已复制")
                    .contentTransition(Motion.content(.text))
                    .animation(Motion.animation(.micro), value: receipt != nil)
            }
        }
        .buttonStyle(TextButtonStyle())
        .fixedSize()
        .task(id: receipt) {
            guard let current = receipt else { return }
            do { try await Task.sleep(for: .milliseconds(1500)) } catch { return }
            if receipt == current { receipt = nil }
        }
        .onChange(of: text) { _, _ in receipt = nil }
    }
}

/// The shell owns the timing after an explicit action. Panel payloads can
/// supply display text but cannot select or start an animation themselves.
struct PluginActionStatusLine: View {
    let phase: PanelActionPhase
    let retry: () -> Void
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        return VStack(alignment: .leading, spacing: 0) {
            if let message = phase.statusMessage {
                HStack(alignment: .firstTextBaseline, spacing: Space.xs) {
                    Text(verbatim: message)
                        .foregroundStyle(phase.hasFailure ? ShellPalette.blockedText(dark) : ShellPalette.soft(dark))
                        .contentTransition(Motion.content(.text))
                        .animation(Motion.animation(.micro), value: message)
                    if phase.hasFailure {
                        Button("再试一次", action: retry).buttonStyle(TextButtonStyle()).fixedSize()
                    }
                }
                .font(.system(size: 11))
                .transition(Motion.insert(.micro))
            }
        }
        .animation(Motion.animation(.micro), value: phase.statusMessage != nil)
    }
}
