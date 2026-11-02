import Testing
@testable import AnpaiShell

struct LayoutTests {
    @Test func threeColumnsFill1440() {
        let layout = ColumnLayout.make(width: 1440, showsContext: false)
        #expect(layout.rail == 76)
        #expect(layout.list == 288)
        #expect(layout.context == 0)
        #expect(layout.main == 1076)
        #expect(layout.total == 1440)
    }

    @Test func fourColumnsFill2000ByPercentage() {
        let layout = ColumnLayout.make(width: 2000, showsContext: true)
        #expect(layout.list == 400)
        #expect(layout.context == 500)
        #expect(layout.main == 1024)
        #expect(layout.total == 2000)
    }

    @Test func wideViewportHasNoMaximumColumnWidth() {
        let layout = ColumnLayout.make(width: 4000, showsContext: true)
        #expect(layout.list == 800)
        #expect(layout.context == 1000)
        #expect(layout.main == 2124)
        #expect(layout.total == 4000)
    }

    @Test func contextDefaultFollowsViewport() {
        #expect(!ColumnLayout.defaultsContext(width: 1440))
        #expect(ColumnLayout.defaultsContext(width: 1600))
        #expect(ColumnLayout.defaultsContext(width: 2000))
    }

    @Test func numbersExpandOnlyRail() {
        let layout = ColumnLayout.make(width: 1440, showsContext: false, quotaNumbers: true)
        #expect(layout.rail == 132)
        #expect(layout.total == 1440)
    }
}
