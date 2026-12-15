import CoreGraphics

/// The shell's spacing: one 4-point grid. Insets and gaps come from `Space`,
/// sizes from `Metrics`; every value is a multiple of 4 (`MetricsTests`).
public enum Space {
    public static let xxs: CGFloat = 4
    public static let xs: CGFloat = 8
    public static let s: CGFloat = 12
    public static let m: CGFloat = 16
    public static let l: CGFloat = 24
}

public enum Metrics {
    /// Every column's top bar has this height, its controls on one center line:
    /// the rail's logo, the reserved list header, the main and context titles,
    /// and the full board's header when it replaces the columns.
    public static let header: CGFloat = 48
    /// The rail: one control and 12 points either side.
    public static let rail: CGFloat = 56
    /// The rail with each ring's number beside it.
    public static let railNumbers: CGFloat = 104
    /// A rail control's hit area — icons, rings and the avatar — and its hover
    /// and selection square. One per row, 4 points apart.
    public static let control: CGFloat = 32
    /// A header button's hit area.
    public static let headerControl: CGFloat = 28
    public static let ring: CGFloat = 24
    public static let logo: CGFloat = 28
    public static let avatar: CGFloat = 24
    /// A list row's icon or avatar, and the row's height. The main title's
    /// avatar is the same size.
    public static let rowIcon: CGFloat = 28
    public static let row: CGFloat = 40
    /// A node row in the context column.
    public static let textRow: CGFloat = 32
    /// Rounded squares: hover and selection, rows.
    public static let radius: CGFloat = 8
    /// The rail's group rule.
    public static let separator: CGFloat = 20

    /// The chat page, from unit 2 on. The other pages keep `header` (48) and `row` (40).
    /// The chat's top bar: the window buttons, the mark and the list title share it.
    public static let chatHeader: CGFloat = 56
    /// The list's first row, 要你定.
    public static let chatEntry: CGFloat = 56
    /// A person's row.
    public static let chatPerson: CGFloat = 60
    /// The avatar in a person's row.
    public static let chatAvatar: CGFloat = 36
    /// The controls in the composer: send, stop, add.
    public static let chatAction: CGFloat = 32
    /// Corner radii of the chat page: an option row, a card or a bubble, the composer. Controls keep `radius`.
    public static let chatOptionRadius: CGFloat = 12
    public static let chatCardRadius: CGFloat = 20
    public static let chatComposerRadius: CGFloat = 24
    /// The chat page's type sizes (not spacing): the title, body text, the list, the note beside a
    /// conclusion and tool summaries, captions and times. Body text is a step heavier than the list,
    /// so it outweighs the summaries beside it.
    public static let chatTitle: CGFloat = 16
    public static let chatBody: CGFloat = 15
    public static let chatList: CGFloat = 14
    public static let chatNote: CGFloat = 13
    public static let chatCaption: CGFloat = 12

    /// Symbol point sizes and the rings' stroke: type and stroke, not spacing.
    public static let railSymbol: CGFloat = 15
    public static let headerSymbol: CGFloat = 13
    public static let ringStroke: CGFloat = 2
}
