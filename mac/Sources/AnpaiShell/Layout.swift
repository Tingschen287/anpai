import CoreGraphics
import Foundation

public struct ColumnLayout: Equatable, Sendable {
    public var rail: CGFloat
    public var list: CGFloat
    public var main: CGFloat
    public var context: CGFloat

    public var total: CGFloat { rail + list + main + context }

    public static func make(width: CGFloat, showsContext: Bool, quotaNumbers: Bool = false) -> ColumnLayout {
        let rail = quotaNumbers ? Metrics.railNumbers : Metrics.rail
        let list = max(250, width * 0.20)
        let context = showsContext ? contextWidth(windowWidth: width) : 0
        return ColumnLayout(rail: rail, list: list, main: max(0, width - rail - list - context), context: context)
    }

    public static func defaultsContext(width: CGFloat) -> Bool { width >= 1600 }

    static func contextWidth(windowWidth: CGFloat) -> CGFloat { max(300, windowWidth * 0.25) }

    static func usesContextDrawer(windowWidth: CGFloat) -> Bool { windowWidth < 1280 }
}

enum EventCenterLayout {
    static func isCompact(width: CGFloat, compactWindow: Bool = false) -> Bool {
        compactWindow || width < 640
    }

    static func detailWidth(width: CGFloat) -> CGFloat {
        min(720, ChatLayout.readingWidth(width))
    }
}

enum WorkBoardLayout {
    static let maxCardWidth: CGFloat = 280

    static func columnWidth(available: CGFloat, count: Int, spacing: CGFloat) -> CGFloat {
        precondition(count > 0)
        return max(220, (available - spacing * CGFloat(count - 1)) / CGFloat(count))
    }
}
