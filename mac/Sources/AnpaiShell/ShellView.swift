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
    let sessionDefaults: UserDefaults?

    public init(store: ProjectStore, quota: any QuotaDataSource, preferences: ShellPreferences, state: ShellState,
                ringState: ShellRingState, ringActions: ShellRingActions, sessionDefaults: UserDefaults? = nil) {
        self.sessionDefaults = sessionDefaults
        self.store = store
        self.quota = quota
        self.preferences = preferences
        self.state = state
        self.ringState = ringState
        self.ringActions = ringActions
    }

    // The open card's height and readiness live inside `MeasuredQuotaCard`, rebuilt per ring below.
    @State private var conversation = ConversationModel.local()
    /// The right column's panels and their actions live as long as the shell.
    /// Closing the column, or the events page or the board taking its place,
    /// keeps a submit in flight and what is open in the project panel (H2).
    @State private var panels = ShellView.sidePanels()
    @State private var pluginSettings = PluginSettingsModel.local()
    @State private var workspaceWizard = WorkspaceWizardModel.local()
    @State private var decisionsShown = false
    @State private var eventsShown = false
    @State private var settingsPresentation = SettingsPresentation()

    private var chat: Bool {
        state.route.section == .conversation && !state.showsBoard && !state.showsWork
    }

    public var body: some View {
        GeometryReader { geometry in
            let dark = preferences.appearance.isDark
            let colors = preferences.accent.colors(dark: dark)
            let showsContext = ChatLayout.showsProject(width: geometry.size.width, preference: preferences.contextVisible,
                                                      events: chat && eventsShown)
            let layout = ColumnLayout.make(width: geometry.size.width,
                                           showsContext: showsContext && !state.showsBoard,
                                           quotaNumbers: preferences.quotaNumbers)
            // The rail width springs with the numbers flag (C2), never with the window width: it
            // hangs on the flag, so dragging across the auto-open width lands at once.
            ZStack(alignment: .bottomLeading) {
                HStack(spacing: 0) {
                    RailView(quota: quota, ringState: ringState, ringActions: ringActions,
                             preferences: preferences, state: state,
                             pendingDecisions: conversation.showsPendingDecisionDot,
                             returnToChat: {
                                 conversation.closeExpandedDecision()
                                 eventsShown = false; decisionsShown = false
                             })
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
                                                 model: conversation, decisionsShown: $decisionsShown, eventsShown: $eventsShown,
                                                 railWidth: layout.rail)
                            } else {
                                ListColumn(store: store, preferences: preferences, state: state)
                            }
                        }.frame(width: layout.list)
                        if state.showsWork {
                            WorkView(model: conversation.work,
                                     onOpenConversation: {
                                         state.showsWork = false
                                         eventsShown = false
                                         decisionsShown = false
                                         if state.route.section != .conversation { state.select(section: .conversation) }
                                     })
                                .frame(width: layout.main)
                        } else if eventsShown && state.route.section == .conversation {
                            EventCenterView(model: conversation.events, decisions: conversation.decisions, bots: conversation.bots,
                                            openSettings: { settingsPresentation.open($0, state: state) }) { id in
                                conversation.focusDecisionFromEvent(id)
                                eventsShown = false; decisionsShown = true
                            }
                            // The event center keeps its shared header. Align its title with the chat list.
                            .padding(.top, (Metrics.chatHeader - Metrics.header) / 2)
                            .frame(width: layout.main)
                        } else {
                            MainColumn(store: store, state: state, showsContext: showsContext,
                                       accent: colors.accent, ink: colors.ink,
                                       conversation: conversation, decisionsShown: decisionsShown) {
                                preferences.contextVisible = !showsContext
                            }
                            .frame(width: layout.main)
                        }
                        if showsContext {
                            ContextColumn(store: store, state: state, actions: panels.actions, panels: panels,
                                          pluginSettings: pluginSettings,
                                          openSettings: { section in settingsPresentation.open(section, state: state) }) {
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
                        toggleNumbersAnimated()
                    }
                    .frame(width: 120, height: 28)
                    .offset(x: layout.rail + 24, y: -80)
                }
            }
            .safeAreaInset(edge: .bottom, spacing: 0) {
                // 自动补读一次还补不上才写这一行；补读期间不闪。「要你定」页真画着、页里已说决定没读出来时只留页里那句。
                let decisionsPageShown = !state.showsBoard && !state.showsWork && !eventsShown
                    && state.route.section == .conversation && decisionsShown
                if let count = conversation.snapshotFooterCount(decisionsPageShown: decisionsPageShown) {
                    HStack(spacing: Space.xs) {
                        Text("有 \(count) 项没读出来").font(.caption)
                            .contentTransition(Motion.content(.number(Double(count))))
                            .animation(Motion.animation(.micro), value: count)
                        Button("重新读取") { Task { await conversation.rereadSnapshot() } }
                            .accessibilityIdentifier("shell-snapshot-reread")
                    }
                    .foregroundStyle(ShellPalette.blockedText(dark)).padding(.vertical, Space.xs)
                    .accessibilityIdentifier("shell-snapshot-failures")
                    .transition(Motion.banner)
                    .animation(Motion.animation(.standard), value: count)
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
                        // A fresh card per ring: it measures itself, then fades in at that height (A1).
                        MeasuredQuotaCard(midY: rect.midY, railWidth: layout.rail,
                                          windowHeight: proxy.size.height) {
                            QuotaDetailView(model: quota, state: ringState, actions: ringActions) {
                                AnyView(Button(ringState.numbers ? "只显示圆环" : "显示数字") { toggleNumbersAnimated() })
                            }
                            .accessibilityElement(children: .contain)
                            .accessibilityIdentifier("quota-card")
                        }
                        .id(id)
                    }
                }
            }
            .sheet(isPresented: Binding(get: { state.showsSettings }, set: { presented in
                if presented {
                    settingsPresentation.setPresented(true, state: state)
                } else {
                    settingsPresentation.requestClose(state: state, model: pluginSettings)
                }
            })) {
                SettingsView(preferences: preferences, pluginSettings: pluginSettings,
                             initialSection: settingsPresentation.section,
                             onRequestClose: { settingsPresentation.requestClose(state: state, model: pluginSettings) })
                    .alert(settingsPresentation.unsavedCloseTitle(pluginSettings),
                           isPresented: Binding(get: { settingsPresentation.showsUnsavedCloseAlert },
                                                set: { if !$0 { settingsPresentation.cancelClose() } })) {
                        Button("不保存，关掉", role: .destructive) {
                            settingsPresentation.discardAndClose(state: state, model: pluginSettings)
                        }
                        Button("回到设置", role: .cancel) { settingsPresentation.cancelClose() }
                            .keyboardShortcut(.defaultAction)
                    } message: {
                        Text("现在关掉，设置里没存上的都会丢掉。")
                    }
            }
            .sheet(isPresented: Binding(get: { workspaceWizard.presented }, set: { if !$0 { workspaceWizard.cancel() } })) {
                WorkspaceWizardView(model: workspaceWizard)
            }
        }
        .ignoresSafeArea(.container, edges: chat ? .top : [])
        .environment(\.colorScheme, preferences.appearance.colorScheme)
        .preferredColorScheme(preferences.appearance.colorScheme)
        .onChange(of: state.route.section) { _, _ in
            conversation.closeExpandedDecision()
            decisionsShown = false; eventsShown = false
        }
        .onChange(of: state.route.nodeID) { _, id in
            if id != nil {
                conversation.closeExpandedDecision()
                decisionsShown = false; eventsShown = false
            }
        }
        .task {
            let env = ProcessInfo.processInfo.environment
            if env["ANPAI_RENDER"] == nil && env["ANPAI_RENDER_QUOTA"] == nil && env["ANPAI_RENDER_LIVE"] == nil {
                _ = await workspaceWizard.presentIfNeeded()
                conversation.prepareForLaunch(leadID: state.route.leadID, defaults: sessionDefaults)
                await conversation.run()
            }
        }
        // The shell keeps the panel stream and the settings watch for as long as
        // it lives, so the right column never restarts them when it reappears.
        .task {
            let env = ProcessInfo.processInfo.environment
            if env["ANPAI_RENDER"] == nil && env["ANPAI_RENDER_QUOTA"] == nil && env["ANPAI_RENDER_LIVE"] == nil {
                await panels.run()
            }
        }
        .task {
            let env = ProcessInfo.processInfo.environment
            if env["ANPAI_RENDER"] == nil && env["ANPAI_RENDER_QUOTA"] == nil && env["ANPAI_RENDER_LIVE"] == nil {
                await panels.observeSettings(pluginSettings)
            }
        }
        // A settings save closes the project panel at once, before the panel list is read again.
        .task {
            let env = ProcessInfo.processInfo.environment
            if env["ANPAI_RENDER"] == nil && env["ANPAI_RENDER_QUOTA"] == nil && env["ANPAI_RENDER_LIVE"] == nil {
                await panels.graph.observeSettings(pluginSettings)
            }
        }
    }

    /// Number mode from a button in the shell (C2): widening springs the rail at once and the
    /// numbers follow; narrowing fades the numbers out first, then springs the rail.
    private func toggleNumbersAnimated() {
        if ringState.numbers {
            withAnimation(Motion.animation(.structure, after: .micro)) { ringActions.toggleNumbers() }
        } else {
            withAnimation(Motion.animation(.structure)) { ringActions.toggleNumbers() }
        }
    }

    /// The project panel remembers the project chosen last, for the next launch (G6).
    private static func sidePanels() -> SidebarPanelStore {
        let panels = SidebarPanelStore.local()
        panels.graph.projectMemory = .defaults(.standard)
        return panels
    }
}

/// The quota card beside its ring (A1): the caller rebuilds this per ring (`.id(id)`), so the
/// measured height and the readiness are this card's own — a ring switched to is measured afresh,
/// never shown at the previous ring's height or left waiting on a height that did not change.
/// Shown only once measured, at that height, fading in there; the placement itself never animates.
struct MeasuredQuotaCard<Content: View>: View {
    let midY: CGFloat
    let railWidth: CGFloat
    let windowHeight: CGFloat
    @State private var height: CGFloat = 0
    @State private var ready = false
    @ViewBuilder let content: () -> Content

    var body: some View {
        content()
            .onGeometryChange(for: CGFloat.self) { $0.size.height } action: { newHeight in
                height = newHeight
                ready = true
            }
            .opacity(ready ? 1 : 0)
            .accessibilityHidden(!ready)
            .animation(Motion.animation(.fade), value: ready)
            .offset(x: railWidth + Space.xs,
                    y: PopoverPlacement.top(midY: midY, height: height, windowHeight: windowHeight))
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

/// Coordinates are measured from the leading edge of the window's content, not the list.
enum ChatLayout {
    static func showsProject(width: CGFloat, preference: Bool?, events: Bool) -> Bool {
        !events && (preference ?? ColumnLayout.defaultsContext(width: width))
    }

    static func brandFrame(rail: CGFloat, buttonsRight: CGFloat) -> CGRect {
        CGRect(x: max(rail + Space.s, buttonsRight + Space.m), y: (Metrics.chatHeader - Metrics.logo) / 2,
               width: Metrics.logo, height: Metrics.logo)
    }

    static func readingWidth(_ width: CGFloat) -> CGFloat {
        min(768, max(0, width - 2 * (width <= 690 ? 20 : 32)))
    }
}

/// Just the native buttons' occupied width. AppKit keeps ownership of dragging, zoom,
/// close, minimize and full screen. Re-measure on layout including full-screen transitions.
struct WindowButtonBounds: NSViewRepresentable {
    @Binding var right: CGFloat
    let search: (() -> Void)?

    final class Probe: NSView {
        var changed: ((CGFloat) -> Void)?
        private var last: CGFloat?
        var search: (() -> Void)?

        override func performKeyEquivalent(with event: NSEvent) -> Bool {
            guard let search, let window, window.isKeyWindow, window.attachedSheet == nil,
                  !(window.firstResponder is NSTextView),
                  event.modifierFlags.intersection(.deviceIndependentFlagsMask) == .command,
                  ["f", "k"].contains(event.charactersIgnoringModifiers ?? "") else {
                return super.performKeyEquivalent(with: event)
            }
            search()
            return true
        }
        override func hitTest(_ point: NSPoint) -> NSView? { nil }
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            needsLayout = true
        }
        override func layout() {
            super.layout()
            guard let window else { return }
            let kinds: [NSWindow.ButtonType] = [.closeButton, .miniaturizeButton, .zoomButton]
            let edge = kinds.compactMap { window.standardWindowButton($0) }
                .filter { !$0.isHiddenOrHasHiddenAncestor }
                .map { $0.convert($0.bounds, to: nil).maxX }.max() ?? 0
            guard last != edge else { return }
            last = edge
            Task { @MainActor [weak self] in self?.changed?(edge) }
        }
    }

    func makeNSView(context: Context) -> Probe { Probe() }
    func updateNSView(_ view: Probe, context: Context) {
        view.search = search
        view.changed = { right = $0 }
    }
}

extension View {
    func chatTitleBar() -> some View {
        frame(height: Metrics.chatHeader)
            .background { Color.clear.contentShape(Rectangle()).gesture(WindowDragGesture()) }
    }
}
