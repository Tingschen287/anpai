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
                ringState: ShellRingState, ringActions: ShellRingActions, sessionDefaults: UserDefaults? = nil,
                ringPreferences: QuotaRingPreferences? = nil) {
        self.sessionDefaults = sessionDefaults
        self.store = store
        self.quota = quota
        self.preferences = preferences
        self.state = state
        self.ringState = ringState
        self.ringActions = ringActions
        let env = ProcessInfo.processInfo.environment
        let isolated = env["ANPAI_RENDER"] != nil || env["ANPAI_RENDER_QUOTA"] != nil
            || env["ANPAI_RENDER_LIVE"] != nil || env["ANPAI_PACKAGE_TEST_MODE"] == "1"
        _ringPreferences = State(initialValue: ringPreferences
            ?? QuotaRingPreferences(
                preferences: preferences,
                hiddenSourcesURL: isolated ? nil : QuotaRingPreferences.defaultHiddenSourcesURL,
                ringVisibilityURL: isolated ? nil : QuotaRingPreferences.defaultRingVisibilityURL,
                localConfigURL: isolated ? nil : QuotaRingPreferences.defaultLocalConfigURL
            ))
    }

    // The open card's height and readiness live inside `MeasuredQuotaCard`, rebuilt per ring below.
    @State private var ringPreferences: QuotaRingPreferences
    @State private var conversation = ConversationModel.local()
    /// The right column's panels and their actions live as long as the shell.
    /// Closing the column, or the events page or the board taking its place,
    /// keeps a submit in flight and what is open in the project panel (H2).
    @State private var panels = ShellView.sidePanels()
    @State private var workspaceWizard = WorkspaceWizardModel.local()
    @State private var pluginSettings = PluginSettingsModel.local()
    @Environment(\.colorScheme) private var scheme
    @State private var buttonsRight: CGFloat = 72
    @State private var decisionsShown = false
    @State private var eventsShown = false
    @State private var staffPage = StaffPageState()
    @State private var workContextOverride: Bool?
    @State private var settingsPresentation = SettingsPresentation()
    @State private var manualSnapshotCount: Int?

    private var chat: Bool {
        state.route.section == .conversation && !state.showsBoard && !state.showsWork
    }

    public var body: some View {
        GeometryReader { geometry in
            let dark = (preferences.appearance.colorScheme ?? scheme) == .dark
            let colors = preferences.accent.colors(dark: dark)
            let brand = ChatLayout.brandFrame(rail: Metrics.rail, buttonsRight: buttonsRight)
            let width = geometry.size.width
            let isStaff = state.route.section == .staff && !state.showsBoard && !state.showsWork
            let showsContext = ChatLayout.showsProject(width: width, preference: preferences.contextVisible,
                                                      events: chat && eventsShown, work: state.showsWork,
                                                      workOverride: workContextOverride, staff: isStaff)
            let drawer = showsContext && ColumnLayout.usesContextDrawer(windowWidth: width)
            let layout = ColumnLayout.make(width: width, showsContext: showsContext && !drawer && !state.showsBoard,
                                           quotaNumbers: preferences.quotaNumbers)
            // The rail width springs with the numbers flag (C2), never with the window width: it
            // hangs on the flag, so dragging across the auto-open width lands at once.
            ZStack(alignment: .bottomLeading) {
                HStack(spacing: 0) {
                    let pending = conversation.showsPendingDecisionDot
                    RailView(quota: quota, ringState: ringState, ringActions: ringActions,
                             preferences: preferences, state: state,
                             pendingDecisions: pending,
                             ringPreferences: ringPreferences,
                             returnToChat: {
                                 conversation.closeExpandedDecision()
                                 eventsShown = false; decisionsShown = false
                             })
                        .frame(width: layout.rail)
                    ZStack {
                        if state.showsBoard {
                            FullDashboardView(model: quota, showsBrandMark: false, minimumSize: nil,
                                              onClose: { state.showsBoard = false }, headerHeight: Metrics.header)
                                .padding(.leading, max(0, brand.maxX - layout.rail))
                                .frame(maxWidth: .infinity, maxHeight: .infinity)
                                .safeAreaInset(edge: .bottom, spacing: 0) { snapshotBar }
                                .transition(Motion.fade)
                                .zIndex(1)
                        } else {
                            HStack(spacing: 0) {
                                Group {
                                    if state.showsWork {
                                        WorkList(model: conversation.work, titleInset: max(Space.m, brand.maxX - layout.rail + Space.s))
                                    } else if state.route.section == .conversation {
                                        ConversationList(store: store, preferences: preferences, state: state,
                                                         model: conversation, decisionsShown: $decisionsShown, eventsShown: $eventsShown,
                                                         railWidth: layout.rail, shellBrand: brand)
                                    } else if state.route.section == .staff {
                                        StaffListView(model: conversation, pageState: staffPage,
                                                      railWidth: layout.rail, shellBrand: brand)
                                    } else {
                                        ListColumn(store: store, preferences: preferences, state: state)
                                    }
                                }
                                .frame(width: layout.list)
                                mainRegion(showsContext: showsContext, compactWindow: ColumnLayout.usesContextDrawer(windowWidth: width),
                                           accent: colors.accent, ink: colors.ink)
                                    .frame(width: layout.main)
                                    .safeAreaInset(edge: .bottom, spacing: 0) { snapshotBar }
                                if showsContext && !drawer {
                                    contextColumn(width: layout.context)
                                }
                            }
                            .overlay(alignment: .trailing) {
                                if drawer {
                                    ZStack(alignment: .trailing) {
                                        Color.black.opacity(0.08)
                                            .onTapGesture { setContext(false) }
                                            .accessibilityHidden(true)
                                        contextColumn(width: ColumnLayout.contextWidth(windowWidth: width))
                                            .shadow(color: .black.opacity(0.12), radius: Space.s, x: -Space.xs)
                                    }
                                    .transition(Motion.still)
                                }
                            }
                            .transition(Motion.still)
                        }
                    }
                    .motionPresence(state.showsBoard, tier: .fade)
                }
                if !state.showsBoard, ringState.open != nil {
                    Color.clear
                        .contentShape(Rectangle())
                        .padding(.leading, layout.rail)
                        .onTapGesture { ringActions.close() }
                        .accessibilityHidden(true)
                        .background(alignment: .bottomTrailing) {
                            Button("关闭额度详情") { ringActions.close() }
                                .keyboardShortcut(.cancelAction)
                                .frame(width: 1, height: 1)
                                .clipped()
                                .opacity(0.01)
                                .accessibilityHidden(true)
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
            .overlay(alignment: .topLeading) {
                BrandLogo(preference: preferences.logo, customPath: preferences.customLogoPath,
                          accent: colors.accent, ink: colors.ink)
                    .frame(width: brand.width, height: brand.height)
                    .accessibilityIdentifier("rail-logo")
                    .allowsHitTesting(false)
                    .offset(x: brand.minX, y: brand.minY)
            }
            .background(WindowButtonBounds(right: $buttonsRight, search: nil))
            .motionObserveWindowSheets()
            .background(ShellPalette.background(dark))
            .foregroundStyle(ShellPalette.text(dark))
            // Hovering a ring shows its system tooltip and nothing else; a press
            // opens the card beside that ring, like a popover from the rail.
            .overlayPreferenceValue(RingFramesKey.self) { frames in
                GeometryReader { proxy in
                    let open = state.showsBoard ? nil : ringState.open
                    ZStack(alignment: .topLeading) {
                        if let id = open, let anchor = frames[id] {
                            let rect = proxy[anchor]
                            MeasuredQuotaCard(midY: rect.midY, railWidth: layout.rail,
                                              windowHeight: proxy.size.height) {
                                let channelReading = quota.shellChannelReading(for: id)
                                let selectedTier = channelReading.flatMap { ringState.channelTiers[$0.id] }
                                let isStale = quota.shellRingIsStale(id, selectedChannelTier: selectedTier)
                                VStack(alignment: .leading, spacing: Space.xs) {
                                    if let channelReading {
                                        ShellChannelDetailCard(
                                            reading: channelReading,
                                            model: quota,
                                            ringState: ringState,
                                            ringActions: ringActions,
                                            maxHeight: ShellChannelDetailCard.maxHeight(forWindowHeight: proxy.size.height),
                                            toggleNumbers: { toggleNumbersAnimated() }
                                        )
                                    } else {
                                        QuotaDetailView(model: quota, state: ringState, actions: ringActions) {
                                            AnyView(Button(ringState.numbers ? "只显示圆环" : "显示数字") { toggleNumbersAnimated() })
                                        }
                                    }
                                    if isStale || channelReading != nil {
                                        HStack(spacing: Space.xs) {
                                            if isStale {
                                                Label("数据已过期", systemImage: "clock")
                                                    .font(.system(size: Metrics.chatCaption))
                                                    .foregroundStyle(ChatTone.warning.text(dark: dark))
                                                    .padding(.horizontal, Space.s).padding(.vertical, Space.xxs)
                                                    .background(ShellPalette.background(dark), in: Capsule())
                                                    .overlay(Capsule().strokeBorder(ChatPalette.edge(dark)))
                                            }
                                            if channelReading != nil {
                                                Spacer(minLength: 0)
                                                Button {
                                                    Task { await quota.refresh() }
                                                } label: {
                                                    Label(quota.isRefreshing ? "刷新中…" : "刷新额度",
                                                          systemImage: "arrow.clockwise")
                                                        .font(.system(size: Metrics.chatCaption))
                                                }
                                                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                                                .background(ShellPalette.background(dark),
                                                            in: RoundedRectangle(cornerRadius: 9, style: .continuous))
                                                .disabled(quota.isRefreshing)
                                                .accessibilityIdentifier("channel-card-refresh")
                                            }
                                        }
                                        .frame(width: channelReading != nil ? 340 : nil, alignment: .leading)
                                    }
                                }
                                .fixedSize(horizontal: false, vertical: true)
                                .accessibilityElement(children: .contain)
                                .accessibilityIdentifier("quota-card")
                                .accessibilityHidden(ringState.open != id || state.showsBoard)
                                .allowsHitTesting(ringState.open == id && !state.showsBoard)
                            }
                            .id(id)
                            .transition(Motion.fade)
                        }
                    }
                    .animation(Motion.quotaCardChange(open: open != nil), value: open)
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
                             onRequestClose: { settingsPresentation.requestClose(state: state, model: pluginSettings) },
                             ringPreferences: ringPreferences,
                             quota: quota)
                    .motionSheetLanding()
                    .alert(settingsPresentation.unsavedCloseTitle(pluginSettings),
                           isPresented: Binding(get: { settingsPresentation.showsUnsavedCloseAlert },
                                                set: { if !$0 { settingsPresentation.cancelClose() } })) {
                        Button("不保存，关掉", role: .destructive) {
                            settingsPresentation.discardAndClose(state: state, model: pluginSettings)
                        }
                        Button("留在这里", role: .cancel) { settingsPresentation.cancelClose() }
                            .keyboardShortcut(.defaultAction)
                    } message: {
                        Text("现在关掉，设置里没存上的都会丢掉。")
                    }
            }
        }
        .sheet(isPresented: Binding(get: { workspaceWizard.presented }, set: { if !$0 { workspaceWizard.cancel() } })) {
            WorkspaceWizardView(model: workspaceWizard)
                .motionSheetLanding()
        }
        // Check once when the first snapshot arrives. Returning to an empty chat must never trigger setup.
        .onChange(of: conversation.hasLoadedSnapshot) { _, loaded in
            guard loaded else { return }
            Task { @MainActor in
                guard chat, !state.showsSettings, state.route.nodeID == nil, !eventsShown, !decisionsShown,
                      conversation.canPresentStartupWizard else { return }
                await workspaceWizard.presentIfNeeded()
            }
        }
        .ignoresSafeArea(.container, edges: .top)
        .preferredColorScheme(preferences.appearance.colorScheme)
        .onChange(of: preferences.quotaNumbers) { _, numbers in
            if numbers != ringState.numbers { toggleNumbersAnimated() }
        }
        .onChange(of: state.showsWork) { _, _ in workContextOverride = nil }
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

    private func contextColumn(width: CGFloat) -> some View {
        ContextColumn(store: store, state: state, actions: panels.actions, panels: panels,
                      pluginSettings: pluginSettings,
                      openSettings: { section in settingsPresentation.open(section, state: state) }) {
            setContext(false)
        }
        .frame(width: width)
        .transition(Motion.panel(.trailing))
    }

    private func setContext(_ open: Bool) {
        withAnimation(Motion.panelChange(opening: open)) {
            if state.showsWork { workContextOverride = open }
            else { preferences.contextVisible = open }
        }
    }

    @ViewBuilder private func mainRegion(showsContext: Bool, compactWindow: Bool, accent: Color, ink: Color) -> some View {
        if state.showsWork {
            WorkView(model: conversation.work,
                     onOpenConversation: {
                         state.showsWork = false
                         eventsShown = false
                         decisionsShown = false
                         if state.route.section != .conversation { state.select(section: .conversation) }
                     },
                     showsContext: showsContext,
                     toggleContext: { setContext(!showsContext) })
        } else if state.route.section == .staff {
            StaffDetailView(model: conversation, pageState: staffPage)
        } else if eventsShown && state.route.section == .conversation {
            EventCenterView(model: conversation.events, decisions: conversation.decisions, bots: conversation.bots,
                            compactWindow: compactWindow, openSettings: { settingsPresentation.open($0, state: state) }) { id in
                conversation.focusDecisionFromEvent(id)
                eventsShown = false; decisionsShown = true
            }
        } else {
            MainColumn(store: store, state: state, showsContext: showsContext,
                       accent: accent, ink: ink, conversation: conversation, decisionsShown: decisionsShown,
                       openWorkspace: { settingsPresentation.open(.workspace, state: state) }) {
                setContext(!showsContext)
            }
        }
    }

    private var snapshotBar: some View {
        let decisionsPageShown = chat && !eventsShown && decisionsShown
        let count = conversation.snapshotFooterCount(decisionsPageShown: decisionsPageShown) ?? manualSnapshotCount
        let dark = (preferences.appearance.colorScheme ?? scheme) == .dark
        return VStack(spacing: 0) {
            if let count {
                HStack(spacing: Space.xs) {
                    Image(systemName: ChatTone.failure.symbol).accessibilityHidden(true)
                    Text("有 \(count) 项没读出来").font(.system(size: Metrics.chatCaption))
                        .contentTransition(Motion.content(.number(Double(count))))
                        .animation(Motion.animation(.micro), value: count)
                    Spacer(minLength: 0)
                    Button(manualSnapshotCount == nil ? "重新读取" : "正在读取…") {
                        guard manualSnapshotCount == nil else { return }
                        manualSnapshotCount = count
                        Task {
                            await conversation.rereadSnapshot()
                            await conversation.waitForSnapshotRereads()
                            manualSnapshotCount = nil
                        }
                    }
                    .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    .disabled(manualSnapshotCount != nil)
                    .accessibilityIdentifier("shell-snapshot-reread")
                }
                .foregroundStyle(ChatTone.failure.text(dark: dark))
                .padding(.horizontal, Space.m).frame(minHeight: Metrics.control)
                .background(ChatTone.failure.hint(dark: dark) ?? .clear)
                .overlay(alignment: .top) { Hairline() }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("shell-snapshot-failures")
                .transition(Motion.banner(.bottom))
            }
        }
        .clipped()
        .motionPresence(count != nil)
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

/// Wraps LiangUI's `ChannelDetailCard` for an independent channel ring in the shell rail.
struct ShellChannelDetailCard: View {
    let reading: ChannelReading
    let model: any QuotaDataSource
    @Bindable var ringState: ShellRingState
    let ringActions: ShellRingActions
    let maxHeight: CGFloat
    let toggleNumbers: () -> Void
    @State private var span: UsageSpan
    @State private var byModel = false

    init(reading: ChannelReading, model: any QuotaDataSource, ringState: ShellRingState,
         ringActions: ShellRingActions, maxHeight: CGFloat, initialSpan: UsageSpan = .day,
         toggleNumbers: @escaping () -> Void) {
        self.reading = reading
        self.model = model
        self.ringState = ringState
        self.ringActions = ringActions
        self.maxHeight = maxHeight
        self.toggleNumbers = toggleNumbers
        _span = State(initialValue: initialSpan)
    }

    /// Leaves room for the outer margin and the compact refresh/staleness action bar below the card.
    static func maxHeight(forWindowHeight windowHeight: CGFloat) -> CGFloat {
        max(240, windowHeight - Space.l * 2 - 36)
    }

    var body: some View {
        let channel = FloatingChannel(reading: reading, selectedTier: ringState.channelTiers[reading.id])
        let usage = model.shellChannelUsage(for: reading.id, span: span)
        ChannelDetailCard(
            channel: channel,
            usage: usage,
            maxHeight: maxHeight,
            actions: ringActions,
            span: $span,
            selectedTier: Binding(
                get: { ringState.channelTiers[reading.id] },
                set: { ringState.channelTiers[reading.id] = $0 }
            ),
            byModel: $byModel
        ) {
            AnyView(Group {
                Button(ringState.numbers ? "只显示圆环" : "显示数字") { toggleNumbers() }
                Button(model.isRefreshing ? "刷新中…" : "刷新额度") {
                    Task { await model.refresh() }
                }
                .disabled(model.isRefreshing)
            })
        }
        .fixedSize()
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("channel-detail-card-\(reading.id)")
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
            .motionPopoverReady(ready)
            .accessibilityHidden(!ready)
            .allowsHitTesting(ready)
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
    static func showsProject(width: CGFloat, preference: Bool?, events: Bool,
                             work: Bool = false, workOverride: Bool? = nil, staff: Bool = false) -> Bool {
        guard !events, !staff else { return false }
        if work {
            if let workOverride { return workOverride }
            if width < 1440 { return false }
        }
        return preference ?? ColumnLayout.defaultsContext(width: width)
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
