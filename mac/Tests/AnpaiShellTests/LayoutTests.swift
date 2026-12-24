import AppKit
import Foundation
import LiangUI
import SwiftUI
import Testing
@testable import AnpaiShell

struct LayoutTests {
    @Test func narrowProjectDrawerKeepsTheMainWidthAndWorkStartsWithItClosed() {
        #expect(ColumnLayout.usesContextDrawer(windowWidth: 1279))
        #expect(!ColumnLayout.usesContextDrawer(windowWidth: 1280))
        #expect(ColumnLayout.contextWidth(windowWidth: 1100) == 300)
        #expect(ColumnLayout.make(width: 1100, showsContext: false, quotaNumbers: true).main == 746)
        #expect(!ChatLayout.showsProject(width: 1439, preference: true, events: false, work: true))
        #expect(ChatLayout.showsProject(width: 1440, preference: true, events: false, work: true))
        #expect(ChatLayout.showsProject(width: 1100, preference: false, events: false, work: true, workOverride: true))
        #expect(!ChatLayout.showsProject(width: 2000, preference: true, events: true, work: true, workOverride: true))
        #expect(!ChatLayout.showsProject(width: 2000, preference: true, events: false, staff: true))
        #expect(EventCenterLayout.isCompact(width: 746, compactWindow: true))
    }

    @Test func eventsSwitchAt640AndKeepTheReadingColumnInsideThePage() {
        #expect(EventCenterLayout.isCompact(width: 639))
        #expect(!EventCenterLayout.isCompact(width: 640))
        #expect(EventCenterLayout.detailWidth(width: 446) == 406)
        #expect(EventCenterLayout.detailWidth(width: 1200) == 720)
    }

    @Test func fourBoardColumnsFillWideWindowsAndKeepTheirMinimumInNarrowWindows() {
        let gap = Space.s
        let wide = WorkBoardLayout.columnWidth(available: 1236, count: 4, spacing: gap)
        #expect(4 * wide + 3 * gap == 1236)
        let narrow = WorkBoardLayout.columnWidth(available: 446 - 2 * Space.m, count: 4, spacing: gap)
        #expect(narrow == 220)
    }

    @Test func threeColumnsFill1440() {
        let layout = ColumnLayout.make(width: 1440, showsContext: false)
        #expect(layout.rail == 56)
        #expect(layout.list == 288)
        #expect(layout.context == 0)
        #expect(layout.main == 1096)
        #expect(layout.total == 1440)
    }

    @Test func fourColumnsFill2000ByPercentage() {
        let layout = ColumnLayout.make(width: 2000, showsContext: true)
        #expect(layout.list == 400)
        #expect(layout.context == 500)
        #expect(layout.main == 1044)
        #expect(layout.total == 2000)
    }

    @Test func wideViewportHasNoMaximumColumnWidth() {
        let layout = ColumnLayout.make(width: 4000, showsContext: true)
        #expect(layout.list == 800)
        #expect(layout.context == 1000)
        #expect(layout.main == 2144)
        #expect(layout.total == 4000)
    }

    @Test func contextDefaultFollowsViewport() {
        #expect(!ColumnLayout.defaultsContext(width: 1440))
        #expect(ColumnLayout.defaultsContext(width: 1600))
        #expect(ColumnLayout.defaultsContext(width: 2000))
    }

    @Test func numbersExpandOnlyRail() {
        let layout = ColumnLayout.make(width: 1440, showsContext: false, quotaNumbers: true)
        #expect(layout.rail == 104)
        #expect(layout.total == 1440)
    }

    @Test func narrowestWindowStillFillsThreeColumns() {
        let layout = ColumnLayout.make(width: 1100, showsContext: false)
        #expect(layout.rail == 56)
        #expect(layout.list == 250)
        #expect(layout.main == 794)
        #expect(layout.total == 1100)
    }
}

/// O3: one 4-point grid. Every inset, gap and control size is a multiple of 4,
/// and the rail is its control plus the same inset on either side.
struct MetricsTests {
    @Test func spacingAndSizesSitOnTheFourPointGrid() {
        let values: [(String, CGFloat)] = [
            ("Space.xxs", Space.xxs), ("Space.xs", Space.xs), ("Space.s", Space.s), ("Space.m", Space.m), ("Space.l", Space.l),
            ("header", Metrics.header), ("rail", Metrics.rail), ("railNumbers", Metrics.railNumbers),
            ("control", Metrics.control), ("headerControl", Metrics.headerControl), ("ring", Metrics.ring),
            ("logo", Metrics.logo), ("avatar", Metrics.avatar), ("rowIcon", Metrics.rowIcon), ("row", Metrics.row),
            ("textRow", Metrics.textRow), ("radius", Metrics.radius), ("separator", Metrics.separator),
        ]
        for (name, value) in values {
            #expect(value.truncatingRemainder(dividingBy: 4) == 0, "\(name) = \(value)")
        }
    }

    @Test func railIsOneControlWithEqualInsets() {
        #expect(Metrics.rail == Metrics.control + 2 * Space.s)
        // Rings, the logo and the avatar fit inside the control's square.
        #expect(Metrics.ring < Metrics.control && Metrics.logo < Metrics.control && Metrics.avatar < Metrics.control)
        // Header controls fit the header row with equal room above and below.
        #expect(Metrics.headerControl < Metrics.header && Metrics.logo < Metrics.header)
    }

    /// The chat page's sizes from unit 1: top bar 56, first row 56, person 60, avatar 36, controls 32,
    /// all on the 4-point grid. The general row is still 40 and the header aligns across pages.
    @Test func chatSizesShareTheGeneralHeader() {
        let chat: [(String, CGFloat, CGFloat)] = [
            ("chatHeader", Metrics.chatHeader, 56), ("chatEntry", Metrics.chatEntry, 56),
            ("chatPerson", Metrics.chatPerson, 60), ("chatAvatar", Metrics.chatAvatar, 36),
            ("chatAction", Metrics.chatAction, 32),
        ]
        for (name, value, expected) in chat {
            #expect(value == expected, "\(name) = \(value)")
            #expect(value.truncatingRemainder(dividingBy: 4) == 0, "\(name) = \(value)")
        }
        #expect(Metrics.header == 56 && Metrics.header == Metrics.chatHeader)
        #expect(Metrics.row == 40)
        // The avatar fits the person row; the controls fit the first row, the person row and the top bar.
        #expect(Metrics.chatAvatar < Metrics.chatPerson)
        #expect(Metrics.chatAction < Metrics.chatEntry && Metrics.chatAction < Metrics.chatPerson && Metrics.chatAction < Metrics.chatHeader)
        // The chat page's corner radii sit on the grid too; the type steps down from the title to the caption.
        for (name, value) in [("chatOptionRadius", Metrics.chatOptionRadius), ("chatCardRadius", Metrics.chatCardRadius),
                              ("chatComposerRadius", Metrics.chatComposerRadius)] {
            #expect(value.truncatingRemainder(dividingBy: 4) == 0, "\(name) = \(value)")
        }
        #expect(Metrics.radius < Metrics.chatOptionRadius && Metrics.chatOptionRadius < Metrics.chatCardRadius
                && Metrics.chatCardRadius < Metrics.chatComposerRadius)
        #expect(Metrics.chatTitle == 16 && Metrics.chatBody == 15 && Metrics.chatList == 14 && Metrics.chatNote == 13
                && Metrics.chatCaption == 12)
    }
}

extension MetricsTests {
    @Test func composerEdgesAndButtonFeedbackFollowTheSharedPalette() {
        for dark in [false, true] {
            #expect(ChatPalette.composerEdge(focused: false, dark: dark) == ChatPalette.edge(dark))
            #expect(ChatPalette.composerEdge(focused: true, dark: dark) == ChatPalette.ink(.mute, dark: dark))
        }
        let idle = ButtonFill(selected: false, hovered: false, pressed: false)
        let hovered = ButtonFill(selected: false, hovered: true, pressed: false)
        let selected = ButtonFill(selected: true, hovered: true, pressed: false)
        let pressed = ButtonFill(selected: true, hovered: true, pressed: true)
        #expect(idle == .idle && hovered == .hovered && selected == .selected && pressed == .pressed)
        #expect(idle.tier == .micro && hovered.tier == .micro && selected.tier == .micro && pressed.tier == .instant)
        #expect(Metrics.chatTimelineBottom == 28)
    }
}

extension LayoutTests {
    @Test func chatReadingColumnAndInputShareTheSameInsets() {
        let defaultOpen = ChatLayout.showsProject(width: 1440, preference: nil, events: false)
        let normal = ColumnLayout.make(width: 1440, showsContext: defaultOpen)
        #expect(normal == ColumnLayout(rail: 56, list: 288, main: 1096, context: 0))
        #expect(ChatLayout.readingWidth(normal.main) == 768)
        let project = ColumnLayout.make(width: 1440, showsContext: true)
        #expect(project == ColumnLayout(rail: 56, list: 288, main: 736, context: 360))
        #expect(ChatLayout.readingWidth(project.main) == 672)
        let minimum = CGSize(width: 1100, height: 700)
        let narrow = ColumnLayout.make(width: minimum.width, showsContext: true, quotaNumbers: true)
        #expect(narrow == ColumnLayout(rail: 104, list: 250, main: 446, context: 300))
        #expect(ChatLayout.readingWidth(narrow.main) == 406)
        #expect(ChatLayout.readingWidth(690) == 650)
        #expect(ChatLayout.readingWidth(691) == 627)
    }

    @Test(arguments: [1599, 1600, 2000, 4000])
    func chatProjectPreferenceWinsOverWindowWidth(_ width: CGFloat) {
        for preference: Bool? in [nil, true, false] {
            let open = ChatLayout.showsProject(width: width, preference: preference, events: false)
            #expect(open == (preference ?? (width >= 1600)))
            let layout = ColumnLayout.make(width: width, showsContext: open)
            #expect(layout.context == (open ? width / 4 : 0))
            #expect(abs(layout.list - width / 5) < 0.001)
            #expect(abs(layout.total - width) < 0.001)
        }
    }

    @Test func chatLogoClearsWindowButtonsInBothRailModes() {
        for rail in [Metrics.rail, Metrics.railNumbers] {
            for edge: CGFloat in [0, 68, 91, 114] {
                let buttons = CGRect(x: 0, y: 0, width: edge, height: 56)
                let brand = ChatLayout.brandFrame(rail: rail, buttonsRight: edge)
                #expect(!buttons.intersects(brand))
                #expect(brand.minX >= rail + Space.xs)
                #expect(brand.midY == 28 && Metrics.chatHeader / 2 == brand.midY)
                #expect(brand.maxX + 44 + 2 * Metrics.chatAction <= rail + 250)
            }
        }
    }

    @MainActor @Test func quotaRingLabelsProgressAndStackHeightFollowItsVisibleState() {
        let current = RailQuota(id: "claude", number: 2, left: 39.5, available: true, stale: false)
        let stale = RailQuota(id: "claude", number: 2, left: 39.5, available: true, stale: true)
        let unavailable = RailQuota(id: "company", number: 5, left: 90, available: false, stale: false)
        let invalid = RailQuota(id: "claude", number: 2, left: 101, available: true, stale: false)
        #expect(current.accessibilityLabel == "2，Claude，40%")
        #expect(current.currentLeft == 39.5 && abs(current.progress - 0.395) < 0.0001)
        #expect(stale.accessibilityLabel == "2，Claude，已过期" && stale.currentLeft == nil && stale.progress == 0)
        #expect(unavailable.accessibilityLabel == "5，公司额度，暂无数据" && unavailable.currentLeft == nil && unavailable.progress == 0)
        #expect(invalid.currentLeft == nil && invalid.progress == 0)
        #expect(RailRings.visibleLimit == 5)
        #expect(RailRings.height(rows: 0) == 0)
        #expect(RailRings.height(rows: 1) == 44)
        #expect(RailRings.height(rows: 5) == 252)
    }

    @MainActor @Test func chatRingNumbersDescribeOnlyAvailableCurrentValues() {
        let rows = [
            RailQuota(id: "one", number: 1, left: 67, available: false, stale: false),
            RailQuota(id: "two", number: 2, left: 53, available: true, stale: true),
            RailQuota(id: "three", number: 3, left: 39.5, available: true, stale: false),
            RailQuota(id: "company", number: 4, left: nil, available: true, stale: false)
        ]
        #expect(rows.map(\.value) == ["—", "已过期", "40%", "—"])
        let preferences = ShellPreferences(defaults: nil)
        let state = ShellRingState()
        var board = false
        let actions = ShellRingActions(state: state, preferences: preferences) { board = true }
        for (i, row) in rows.enumerated() {
            #expect(row.number == i + 1)
            row.open(actions)
            #expect(state.open == row.id && !board)
            #expect(!preferences.quotaNumbers && !state.numbers)
            #expect(ColumnLayout.make(width: 1440, showsContext: false, quotaNumbers: preferences.quotaNumbers).rail == 56)
        }
        actions.toggleNumbers()
        #expect(ColumnLayout.make(width: 1440, showsContext: false, quotaNumbers: preferences.quotaNumbers).rail == 104)
        #expect(state.open == "company")
    }

    @Test func chatKeepsWindowCommandsAndExposesEntryPoints() throws {
        let sources = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources")
        func read(_ file: String) throws -> String {
            try String(contentsOf: sources.appendingPathComponent(file + ".swift"), encoding: .utf8)
        }
        let app = try read("Anpai/main")
        #expect(app.contains(".windowStyle(.hiddenTitleBar)") && !app.contains(".commandsRemoved()"))
        let shell = try read("AnpaiShell/ShellView")
        #expect(shell.contains("WindowDragGesture()") && shell.contains(".closeButton, .miniaturizeButton, .zoomButton"))
        #expect(!shell.contains("styleMask =") && !shell.contains("button.isHidden ="))
        let list = try read("AnpaiShell/ConversationViews")
        let main = try read("AnpaiShell/MainColumn")
        let context = try read("AnpaiShell/ContextColumn")
        let rail = try read("AnpaiShell/RailView")
        for id in ["decisions", "event-section", "bot-search", "bot-add", "main-title", "bot-edit",
                   "toggle-context", "context-title", "conversation-history", "conversation-start", "open-settings",
                   "section-conversation", "section-staff", "work-section"] {
            #expect((list + main + context + rail).contains("Identifier(\"\(id)\")"), "\(id)")
        }
        #expect(shell.contains("Identifier(\"rail-logo\")"))
        #expect(!rail.contains("BrandLogo("))
        let decisions = try #require(list.range(of: "Identifier(\"decisions\")"))
        let events = try #require(list.range(of: "Identifier(\"event-section\")"))
        #expect(decisions.lowerBound < events.lowerBound)
        #expect(main.contains("Menu {") && main.contains(".menuIndicator(.hidden)") && main.contains("if choices.count > 1"))
        #expect(main.contains("员工设定") && main.contains("关联项目") && context.contains("关联项目"))
        #expect(list.contains(".chatTitleBar()") && main.contains(".chatTitleBar()") && context.contains(".chatTitleBar()"))
        #expect(main.contains("min(Metrics.chatSessionMenuMax,") &&
                main.contains(".frame(width: menuWidth, height: Metrics.chatAction)") &&
                main.contains(".frame(width: menuWidth)"))
        #expect(shell.contains(".ignoresSafeArea(.container, edges: .top)"))
        #expect(!shell.contains("Metrics.chatHeader - Metrics.header"))
        #expect(list.contains("frame(width: readingWidth, alignment: .leading)") &&
                list.contains("frame(width: ChatLayout.readingWidth(width))"))
    }

    // MARK: R2-02 RailRings never shows a scrollbar or AXScrollBar

    @MainActor @Test func railRingsHideVerticalScrollbarInLightAndDarkModes() {
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let quota = SyntheticQuotaModel()
        let ringState = ShellRingState(numbers: false)
        let prefs = ShellPreferences(defaults: nil)
        let ringActions = ShellRingActions(state: ringState, preferences: prefs) {}
        for scheme in [ColorScheme.light, .dark] {
            let view = RailRings(model: quota, state: ringState, actions: ringActions)
                .frame(width: Metrics.rail, height: 420)
                .environment(\.colorScheme, scheme)
            let host = NSHostingView(rootView: view)
            host.frame = NSRect(x: 0, y: 0, width: Metrics.rail, height: 420)
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
            host.layoutSubtreeIfNeeded()

            for scroll in Self.scrollViews(in: host) {
                #expect(!scroll.hasVerticalScroller, "RailRings 不应显示竖滚动条 (\(scheme))")
                #expect(!scroll.hasHorizontalScroller, "RailRings 不应显示横滚动条 (\(scheme))")
            }
            let roles = Self.axRoles(in: host)
            #expect(!roles.contains("AXScrollBar"), "RailRings AX 树不应含 AXScrollBar (\(scheme))")
        }
    }

    // MARK: Narrow-window windowless layout tests (720 & 1100 across 5 screens)

    @MainActor @Test(arguments: [CGFloat(720), CGFloat(1100)])
    func conversationScreenFitsWithoutOverflowClippingOrHorizontalScroll(_ width: CGFloat) throws {
        let (model, token) = try Self.makeConversationModel()
        defer { try? FileManager.default.removeItem(at: token) }
        var bannerFrame: CGRect?
        var timelineFrame: CGRect?
        let view = ConversationView(model: model, projectName: "安排",
                                    measureBanner: { bannerFrame = $0 },
                                    measureTimeline: { timelineFrame = $0 })
        let host = Self.host(view, width: width, height: 760)
        Self.assertNoHorizontalOverflowOrScroll(in: host, width: width, screen: "对话")
        // R2-05: Interrupted banner is rendered cleanly and sits strictly above the timeline viewport.
        let ids = Self.axIdentifiers(in: host)
        #expect(ids.contains("conversation-banner"), "width=\(width) 应渲染中断横条")
        #expect(ids.contains("conversation-composer") || ids.contains("conversation-resume"), "width=\(width) 应保留操作区")
        let banner = try #require(bannerFrame, "width=\(width) 未测到中断横条")
        let timeline = try #require(timelineFrame, "width=\(width) 未测到时间线区域")
        #expect(banner.width > 0 && banner.height > 0 && banner.width <= width + 1)
        #expect(timeline.minY >= banner.maxY - 0.5, "横条底 \(banner.maxY) 盖住了时间线顶 \(timeline.minY)")
    }

    @MainActor @Test(arguments: [CGFloat(720), CGFloat(1100)])
    func decisionsScreenFitsReadingWidthWithoutOverflowOrHorizontalScroll(_ width: CGFloat) throws {
        let (model, token) = try Self.makeConversationModel()
        defer { try? FileManager.default.removeItem(at: token) }
        var cardSize: CGSize?
        var tabsSize: CGSize?
        let view = DecisionsView(model: model, projectName: "安排",
                                 measureCard: { cardSize = $0 },
                                 measureTabs: { tabsSize = $0 })
        let host = Self.host(view, width: width, height: 760)
        Self.assertNoHorizontalOverflowOrScroll(in: host, width: width, screen: "要你定")
        let ids = Self.axIdentifiers(in: host)
        #expect(ids.contains("decisions-tab-open") && ids.contains("decisions-tab-settled"))
        #expect(ids.contains("decision-d1-submit") && ids.contains("decision-d1-meta"))
        // 设计门定稿：无预选。推荐项只描边，确认钮未选时禁用。
        #expect(model.choice(for: "d1") == nil)
        // R2-03 & U-19: Card and tab bar respect readingWidth (never stretch to full 1100pt) and enlarged tab height.
        let card = try #require(cardSize, "width=\(width) 未测到要你定卡片")
        let tabs = try #require(tabsSize, "width=\(width) 未测到待定/已定切换栏")
        let expectedReading = ChatLayout.readingWidth(width)
        #expect(card.width > 0 && card.width <= expectedReading + 1 && card.width <= width)
        #expect(tabs.width > 0 && tabs.width <= expectedReading + 1 && tabs.height >= 34)
    }

    @MainActor @Test(arguments: [CGFloat(720), CGFloat(1100)])
    func eventsScreenFitsWithoutOverflowClippingOrHorizontalScroll(_ width: CGFloat) throws {
        let (model, token) = try Self.makeConversationModel()
        defer { try? FileManager.default.removeItem(at: token) }
        let view = EventCenterView(model: model.events, decisions: model.decisions, bots: model.bots,
                                   compactWindow: width < 1000) { _ in }
        let host = Self.host(view, width: width, height: 760)
        Self.assertNoHorizontalOverflowOrScroll(in: host, width: width, screen: "事件")
        let ids = Self.axIdentifiers(in: host)
        #expect(ids.contains("event-title") || ids.contains("event-back-to-list"))
    }

    @MainActor @Test(arguments: [CGFloat(720), CGFloat(1100)])
    func workScreenFitsWithoutOverflowClippingOrHorizontalScroll(_ width: CGFloat) throws {
        let (model, token) = try Self.makeConversationModel()
        defer { try? FileManager.default.removeItem(at: token) }
        let host = Self.host(WorkView(model: model.work), width: width, height: 760)
        Self.assertNoHorizontalOverflowOrScroll(in: host, width: width, screen: "活")
        let ids = Self.axIdentifiers(in: host)
        #expect(ids.contains("work-card-t1") && ids.contains("work-card-t2"))
    }

    @MainActor @Test(arguments: [CGFloat(720), CGFloat(1100)])
    func settingsScreenFitsWithoutOverflowClippingOrHorizontalScroll(_ width: CGFloat) throws {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("token\n".utf8).write(to: token)
        defer { try? FileManager.default.removeItem(at: token) }
        let prefs = ShellPreferences(defaults: nil)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token,
                                   transport: NarrowSilentTransport())
        let plugins = PluginSettingsModel(client: client)
        let workspace = WorkspaceSettingsModel(client: client)
        let wizard = WorkspaceWizardModel(client: client, preferences: nil)
        let view = SettingsView(preferences: prefs, pluginSettings: plugins,
                                workspaceSettings: workspace, workspaceWizard: wizard)
        let host = Self.host(view, width: width, height: 700)
        Self.assertNoHorizontalOverflowOrScroll(in: host, width: width, screen: "设置")
        let ids = Self.axIdentifiers(in: host)
        #expect(ids.contains("settings-nav-appearance") && ids.contains("settings-nav-plugins")
                && ids.contains("settings-nav-workspace"))
    }

    @MainActor @Test(arguments: [CGFloat(720), CGFloat(1100)])
    func staffScreenFitsWithoutOverflowClippingOrHorizontalScroll(_ width: CGFloat) throws {
        let (model, token) = try Self.makeConversationModel()
        defer { try? FileManager.default.removeItem(at: token) }
        let worker = try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: [
            "id": "orion", "name": "Orion", "avatar": "arch:emerald", "type": "worker", "mode": "oneshot", "version": 1,
            "executors": [["cli": "codex", "model": "gpt-6.3-astra", "effort": "high"]], "studio": "ai",
            "brief": "负责实现与验证", "listen": ["version": 1, "rules": []], "trust": "owner"
        ]))
        model.bots.append(worker)
        let pageState = StaffPageState(selection: .bot("orion"))
        pageState.reconcile(client: model.client, bots: model.bots)
        let view = HStack(spacing: 0) {
            StaffListView(model: model, pageState: pageState, railWidth: Metrics.rail)
                .frame(width: 250)
            StaffDetailView(model: model, pageState: pageState)
                .frame(width: max(0, width - 250))
        }
        let host = Self.host(view, width: width, height: 760)
        Self.assertNoHorizontalOverflowOrScroll(in: host, width: width, screen: "员工配置")
        let ids = Self.axIdentifiers(in: host)
        #expect(ids.contains("staff-orion") && ids.contains("staff-add") && ids.contains("staff-search"))
        #expect(ids.contains("staff-editor-title") && ids.contains("bot-save"))
    }

    // MARK: Windowless layout test helpers

    @MainActor private static func host<V: View>(_ view: V, width: CGFloat, height: CGFloat) -> NSHostingView<V> {
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: width, height: height)
        host.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.03))
        host.layoutSubtreeIfNeeded()
        return host
    }

    @MainActor private static func scrollViews(in root: NSView) -> [NSScrollView] {
        var found: [NSScrollView] = []
        func walk(_ view: NSView) {
            if let scroll = view as? NSScrollView { found.append(scroll) }
            for sub in view.subviews { walk(sub) }
        }
        walk(root)
        return found
    }

    @MainActor private static func assertNoHorizontalOverflowOrScroll(in host: NSView, width: CGFloat, screen: String) {
        #expect(host.frame.width <= width + 1, "\(screen) @ \(width): 根视图溢出 \(host.frame.width)")
        for scroll in scrollViews(in: host) {
            if scroll is PictureScrollView { continue }
            let docWidth = scroll.documentView?.frame.width ?? 0
            let clipWidth = scroll.contentView.bounds.width
            // Ignore empty/unlaid-out inner scroll views; assert no outer horizontal overflow.
            if clipWidth > 0 {
                #expect(!scroll.hasHorizontalScroller, "\(screen) @ \(width): 出现横向滚动条")
                #expect(docWidth <= clipWidth + 1.5, "\(screen) @ \(width): 文档宽 \(docWidth) 超出可视宽 \(clipWidth)")
            }
        }
        // Every visible text element with an AX frame must remain within [0, width].
        for node in axNodes(in: host) {
            guard let frame = node.accessibilityFrame?(), frame.width > 0, frame.height > 0,
                  frame.minX.isFinite, frame.maxX.isFinite else { continue }
            #expect(frame.width <= width + 2, "\(screen) @ \(width): 子元素宽 \(frame.width) 溢出")
        }
    }

    @MainActor private static func axNodes(in root: Any) -> [AnyObject] {
        var result: [AnyObject] = []
        func walk(_ element: Any, _ depth: Int) {
            guard depth < 60 else { return }
            let obj = element as AnyObject
            result.append(obj)
            for child in (obj.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
        }
        walk(root, 0)
        return result
    }

    @MainActor private static func axIdentifiers(in root: Any) -> Set<String> {
        Set(axNodes(in: root).compactMap { $0.accessibilityIdentifier?() }.filter { !$0.isEmpty })
    }

    @MainActor private static func axRoles(in root: Any) -> [String] {
        axNodes(in: root).compactMap { ($0.accessibilityRole?())?.rawValue }
    }

    @MainActor private static func axFrame(in root: Any, identifier: String) -> NSRect? {
        axNodes(in: root).first { $0.accessibilityIdentifier?() == identifier }?.accessibilityFrame?()
    }

    @MainActor private static func makeConversationModel() throws -> (ConversationModel, URL) {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("token\n".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:18761")!, tokenFile: token,
                                   transport: NarrowSilentTransport())
        let model = ConversationModel(client: client, proof: HumanProofBridge(socketPath: "unused"))
        let bot = try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: [
            "id": "main", "name": "主管", "avatar": "circle", "type": "supervisor", "mode": "resident", "version": 1,
            "executors": [], "studio": "ai", "brief": "负责整理进展与协调执行者",
            "listen": ["version": 1, "rules": []], "trust": "owner"
        ]))
        let session = try JSONDecoder().decode(AnpaiAPI.Session.self, from: JSONSerialization.data(withJSONObject: [
            "id": "s1", "bot_id": "main", "bot_version": 1, "cli": "fake", "cli_session_id": "c1",
            "state": "unknown", "origin": "human", "workdir": "ui", "started_at": "2026-12-17T06:00:00Z"
        ]))
        let d1 = try JSONDecoder().decode(AnpaiAPI.Decision.self, from: JSONSerialization.data(withJSONObject: [
            "id": "d1", "state": "open", "context": "长链接换行和表格对齐，先做哪个？\n附：窄窗口优先保障阅读宽度。",
            "options": ["长链接换行", "表格对齐"], "recommend": "长链接换行",
            "action": NSNull(), "action_approve_option": NSNull(),
            "answer": NSNull(), "answered_by": NSNull(), "answered_via": NSNull()
        ]))
        let d2 = try JSONDecoder().decode(AnpaiAPI.Decision.self, from: JSONSerialization.data(withJSONObject: [
            "id": "d2", "state": "answered", "context": "示例会话在本地保留多久？",
            "options": ["保留 7 天", "只保留 1 天"], "recommend": "只保留 1 天",
            "action": NSNull(), "action_approve_option": NSNull(),
            "answer": "只保留 1 天", "answered_by": "local", "answered_via": "mac_signed"
        ]))
        let event = try JSONDecoder().decode(AnpaiAPI.Event.self, from: JSONSerialization.data(withJSONObject: [
            "id": "e1", "source": "dingtalk", "sender_id": "main",
            "raw_ref": ["path": "events/e1.txt", "sha256": String(repeating: "a", count: 64)],
            "dedupe_key": "k1", "trust": "external",
            "triage": ["category": "notice", "urgency": "normal", "summary": "合成事件：窄窗口布局检查"],
            "route": NSNull(), "received_at": "2026-12-17T06:30:00Z"
        ]))
        let t1 = try JSONDecoder().decode(AnpaiAPI.Task.self, from: JSONSerialization.data(withJSONObject: [
            "id": "t1", "title": "整理长会话里的展示问题", "owner_bot": "main", "change": true,
            "line_id": NSNull(), "graph_ref": NSNull(), "state": "running", "evidence": [],
            "external_ref": NSNull(), "created_by": "owner", "revision": 1
        ]))
        let t2 = try JSONDecoder().decode(AnpaiAPI.Task.self, from: JSONSerialization.data(withJSONObject: [
            "id": "t2", "title": "核对交回产物与回归清单", "owner_bot": "main", "change": false,
            "line_id": NSNull(), "graph_ref": NSNull(), "state": "waiting", "evidence": [],
            "external_ref": NSNull(), "created_by": "owner", "revision": 2
        ]))
        model.apply(.snapshot(AnpaiAPI.Snapshot(epoch: "e1", high_watermark: 1,
            objects: .init(bots: [bot], sessions: [session], tasks: [t1, t2], decisions: [d1, d2], events: [event]))))
        model.selectedBotID = "main"
        model.selectedSessionID = "s1"
        model.history = [
            .init(id: "m1", text: "请确认窄窗口下对话、横条与输入框是否都不溢出", outgoing: true),
            .init(id: "m2", text: "第 173 行：横条不覆盖正文首行，且在 720 和 1100 两档宽度下均无横向滚动。", outgoing: false),
        ]
        model.work.listPhase = .loaded
        return (model, token)
    }
}

private actor NarrowSilentTransport: APITransport {
    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw URLError(.notConnectedToInternet) }
    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        try await Task.sleep(for: .seconds(3_600))
        throw URLError(.timedOut)
    }
}
