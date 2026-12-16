import Foundation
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
                   "section-conversation", "work-section"] {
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
}
