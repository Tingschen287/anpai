import Foundation
import Testing
@testable import AnpaiShell

struct LayoutTests {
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
}
