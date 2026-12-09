import AppKit
import LiangUI
import SwiftUI

public struct ShellView: View {
    let store: ProjectStore
    let quota: any QuotaDataSource
    let preferences: ShellPreferences
    let state: ShellState
    let ringState: ShellRingState
    let ringActions: ShellRingActions

    public init(store: ProjectStore, quota: any QuotaDataSource, preferences: ShellPreferences, state: ShellState,
                ringState: ShellRingState, ringActions: ShellRingActions) {
        self.store = store
        self.quota = quota
        self.preferences = preferences
        self.state = state
        self.ringState = ringState
        self.ringActions = ringActions
    }

    /// The open card's height, measured once it is laid out, so it can be centered on its ring.
    @State private var cardHeight: CGFloat = 0
    @State private var conversation = ConversationModel.local()
    @State private var panelActions = PanelActionStore.local()
    @State private var pluginSettings = PluginSettingsModel.local()
    @State private var workspaceWizard = WorkspaceWizardModel.local()
    @State private var decisionsShown = false
    @State private var eventsShown = false
    @State private var settingsPresentation = SettingsPresentation()

    /// What the quit guard needs: who is answering, what has no receipt yet,
    /// work still running on the board, and drafts the settings sheet holds.
    private struct QuitWork: Equatable {
        var workers: [String] = []
        var unnamedTurns = 0
        var unconfirmed = false
        var running = false
        var unsavedSettings: String?
    }

    private var quitWork: QuitWork {
        var work = QuitWork()
        // Every conversation, including background turns, not just the selected one.
        let turns: [(sessionID: String, state: String)] = conversation.turns.map { turn in
            (sessionID: turn.sessionID, state: turn.state)
        }
        let running = QuitActivity.running(turns: turns) { session in
            Self.staffName(for: session, sessions: conversation.sessions, bots: conversation.bots)
        }
        work.workers = running.names
        work.unnamedTurns = running.unnamed
        work.unconfirmed = conversation.hasUnconfirmedSends || conversation.retryAnswerAvailable
        work.running = conversation.work.tasks.contains { conversation.work.state($0) == "running" }
        work.unsavedSettings = unsavedSettings
        return work
    }

    private static func staffName(for session: String, sessions: [AnpaiAPI.Session],
                                  bots: [AnpaiAPI.Bot]) -> String? {
        guard let botID = sessions.first(where: { $0.id == session })?.bot_id,
              let name = bots.first(where: { $0.id == botID })?.name else { return nil }
        return String(DisplayText.clean(name).prefix(60))
    }

    /// The settings reminder's title (14.2); only for edits that are not saved.
    private var unsavedSettings: String? {
        let dirty = pluginSettings.plugins.filter { pluginSettings.isDirty($0.id) }
        if dirty.count == 1, let name = dirty.first?.displayName { return "\(name)的改动还没保存" }
        if dirty.count > 1 { return "\(dirty.count) 个插件的改动还没保存" }
        return pluginSettings.planDraft == nil ? nil : "定时计划还没保存"
    }

    private func publishQuitWork() {
        let work = quitWork
        let activity = TerminationActivity.shared
        activity.busyWorkers = work.workers
        activity.unnamedTurns = work.unnamedTurns
        activity.hasUnconfirmedReply = work.unconfirmed
        activity.hasRunningWork = work.running
        activity.unsavedSettingsTitle = work.unsavedSettings
    }

    public var body: some View {
        GeometryReader { geometry in
            let dark = preferences.appearance.isDark
            let colors = preferences.accent.colors(dark: dark)
            let showsContext = !eventsShown && (preferences.contextVisible ?? ColumnLayout.defaultsContext(width: geometry.size.width))
            let layout = ColumnLayout.make(width: geometry.size.width,
                                           showsContext: showsContext && !state.showsBoard,
                                           quotaNumbers: preferences.quotaNumbers)
            ZStack(alignment: .bottomLeading) {
                HStack(spacing: 0) {
                    RailView(quota: quota, ringState: ringState, ringActions: ringActions,
                             preferences: preferences, state: state)
                        .frame(width: layout.rail)
                    if state.showsBoard {
                        // The board takes the columns' place; its own back button (and Esc)
                        // brings them back. Its header shares the columns' 48-point row.
                        FullDashboardView(model: quota, showsBrandMark: false, minimumSize: nil,
                                          onClose: { state.showsBoard = false }, headerHeight: Metrics.header)
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                    } else {
                        Group {
                            if state.showsWork {
                                WorkList(model: conversation.work)
                            } else if state.route.section == .conversation {
                                ConversationList(store: store, preferences: preferences, state: state,
                                                 model: conversation, decisionsShown: $decisionsShown, eventsShown: $eventsShown)
                            } else {
                                ListColumn(store: store, preferences: preferences, state: state)
                            }
                        }.frame(width: layout.list)
                        if state.showsWork {
                            WorkView(model: conversation.work,
                                     onOpenConversation: { state.showsWork = false; eventsShown = false; decisionsShown = false; state.select(section: .conversation) })
                                .frame(width: layout.main)
                        } else if eventsShown && state.route.section == .conversation {
                            EventCenterView(model: conversation.events, decisions: conversation.decisions, bots: conversation.bots,
                                            openSettings: { settingsPresentation.open($0, state: state) }) { id in
                                conversation.focusedDecisionID = id
                                eventsShown = false; decisionsShown = true
                            }.frame(width: layout.main)
                        } else {
                        MainColumn(store: store, state: state, showsContext: showsContext,
                                   accent: colors.accent, ink: colors.ink,
                                   conversation: conversation, decisionsShown: decisionsShown) {
                            preferences.contextVisible = !showsContext
                        }
                        .frame(width: layout.main)
                        }
                        if showsContext {
                            ContextColumn(store: store, state: state, actions: panelActions,
                                          pluginSettings: pluginSettings) {
                                preferences.contextVisible = false
                            }
                            .frame(width: layout.context)
                        }
                    }
                }
                // Liang draws this action inside a menu. That menu does not
                // open for a sent click, so the same action is a plain
                // button only when a test asks for it.
                if !state.showsBoard, ringState.open != nil,
                   getenv("ANPAI_UITEST").map({ String(cString: $0) == "1" }) == true {
                    TestNumberButton(title: ringState.numbers ? "只显示圆环" : "显示数字") {
                        ringActions.toggleNumbers()
                    }
                    .frame(width: 120, height: 28)
                    .offset(x: layout.rail + 24, y: -80)
                }
            }
            .safeAreaInset(edge: .bottom, spacing: 0) {
                if conversation.unreadableSnapshotRows > 0 {
                    Text("快照读取失败：\(conversation.unreadableSnapshotRows)").font(.caption)
                        .foregroundStyle(ShellPalette.blockedText(dark)).padding(.vertical, Space.xs)
                        .accessibilityIdentifier("shell-snapshot-failures")
                }
            }
            .background(ShellPalette.background(dark))
            .foregroundStyle(ShellPalette.text(dark))
            // Hovering a ring shows its system tooltip and nothing else; a press
            // opens the card beside that ring, like a popover from the rail.
            .overlayPreferenceValue(RingFramesKey.self) { frames in
                GeometryReader { proxy in
                    if !state.showsBoard, let id = ringState.open, let anchor = frames[id] {
                        let rect = proxy[anchor]
                        QuotaDetailView(model: quota, state: ringState, actions: ringActions) {
                            AnyView(Button(ringState.numbers ? "只显示圆环" : "显示数字") { ringActions.toggleNumbers() })
                        }
                        .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { cardHeight = $0 }
                        .accessibilityElement(children: .contain)
                        .accessibilityIdentifier("quota-card")
                        .offset(x: layout.rail + Space.xs,
                                y: PopoverPlacement.top(midY: rect.midY, height: cardHeight,
                                                        windowHeight: proxy.size.height))
                    }
                }
            }
            .sheet(isPresented: Binding(get: { state.showsSettings }, set: {
                settingsPresentation.setPresented($0, state: state)
            })) {
                SettingsView(preferences: preferences, pluginSettings: pluginSettings,
                             initialSection: settingsPresentation.section)
            }
            .sheet(isPresented: Binding(get: { workspaceWizard.presented }, set: { if !$0 { workspaceWizard.cancel() } })) {
                WorkspaceWizardView(model: workspaceWizard)
            }
        }
        .environment(\.colorScheme, preferences.appearance.colorScheme)
        .preferredColorScheme(preferences.appearance.colorScheme)
        .onChange(of: state.route.section) { _, _ in decisionsShown = false; eventsShown = false }
        .onChange(of: state.route.nodeID) { _, id in if id != nil { decisionsShown = false; eventsShown = false } }
        .onChange(of: quitWork) { _, _ in publishQuitWork() }
        .task {
            publishQuitWork()
            let env = ProcessInfo.processInfo.environment
            if env["ANPAI_RENDER"] == nil && env["ANPAI_RENDER_QUOTA"] == nil && env["ANPAI_RENDER_LIVE"] == nil {
                _ = await workspaceWizard.presentIfNeeded()
                await conversation.run()
            }
        }
    }
}

/// A plain AppKit button. SwiftUI's button stops the process when a test
/// clicks it, so the test-only control uses this instead.
private struct TestNumberButton: NSViewRepresentable {
    let title: String
    let action: () -> Void

    func makeNSView(context: Context) -> NSButton {
        let button = NSButton(title: title, target: context.coordinator, action: #selector(Coordinator.press))
        button.bezelStyle = .rounded
        button.setButtonType(.momentaryPushIn)
        button.setAccessibilityIdentifier("toggle-numbers")
        return button
    }

    func updateNSView(_ button: NSButton, context: Context) {
        button.title = title
        context.coordinator.action = action
    }

    func makeCoordinator() -> Coordinator { Coordinator(action) }

    final class Coordinator: NSObject {
        var action: () -> Void
        init(_ action: @escaping () -> Void) { self.action = action }
        @objc func press() { action() }
    }
}
