import AppKit
import SwiftUI

/// A rail control's square: clear at rest, a light fill under the mouse, the
/// selection fill when chosen or pressed. Icons, rings and the avatar share it,
/// so the rail reads as one column of equal steps.
struct RailButtonStyle: ButtonStyle {
    var selected = false
    /// Hover driven from outside (the rings share theirs with the shell's state).
    /// `nil` tracks the mouse here.
    var hovered: Bool?

    func makeBody(configuration: Configuration) -> some View {
        RailButtonBody(configuration: configuration, selected: selected, hovered: hovered)
    }
}

private struct RailButtonBody: View {
    let configuration: ButtonStyleConfiguration
    let selected: Bool
    let hovered: Bool?
    @State private var tracking = false
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let lit = hovered ?? tracking
        let fill = ButtonFill(selected: selected, hovered: lit, pressed: configuration.isPressed)
        let color = switch fill {
        case .pressed: ChatPalette.rowPress(dark)
        case .selected: ShellPalette.selected(dark)
        case .hovered: ShellPalette.hover(dark)
        case .idle: Color.clear
        }
        configuration.label
            .foregroundStyle(selected || lit ? ShellPalette.text(dark) : ShellPalette.muted(dark))
            .background(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous).fill(color))
            .contentShape(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
            .onHover { tracking = $0 }
            .animation(Motion.animation(fill.tier), value: fill)
    }
}

/// A row you can press: the hover fill under the mouse, fading in on the micro curve; the selection fill
/// at once while pressed or when chosen. Only the fill changes, never the row's size or padding.
/// `ListRow` draws its own selection, so a `ListRow` label needs only the default here.
struct RowButtonStyle: ButtonStyle {
    var selected = false

    func makeBody(configuration: Configuration) -> some View {
        FillButtonBody(configuration: configuration, selected: selected, radius: Metrics.radius, bleed: 0)
    }
}

/// A text button: the same fills, reaching a little past the words, so the layout does not move.
struct TextButtonStyle: ButtonStyle {
    func makeBody(configuration: Configuration) -> some View {
        FillButtonBody(configuration: configuration, selected: false, radius: Space.xxs, bleed: Space.xxs)
    }
}

private struct FillButtonBody: View {
    let configuration: ButtonStyleConfiguration
    let selected: Bool
    let radius: CGFloat
    /// How far the fill reaches past the label on each side, without taking layout space.
    let bleed: CGFloat
    @State private var tracking = false
    @Environment(\.colorScheme) private var scheme
    @Environment(\.isEnabled) private var enabled

    var body: some View {
        let dark = scheme == .dark
        let fill: Color = selected || configuration.isPressed ? ShellPalette.selected(dark)
            : tracking && enabled ? ShellPalette.hover(dark) : .clear
        configuration.label
            .opacity(enabled ? 1 : 0.5)
            .background(RoundedRectangle(cornerRadius: radius, style: .continuous).fill(fill).padding(-bleed))
            .contentShape(Rectangle())
            .onHover { tracking = $0 }
            .animation(Motion.animation(.micro), value: tracking)
    }
}

public struct RailIconButton: View {
    let symbol: String
    let help: String
    var selected = false
    let action: () -> Void

    public init(_ symbol: String, help: String, selected: Bool = false, action: @escaping () -> Void) {
        self.symbol = symbol
        self.help = help
        self.selected = selected
        self.action = action
    }

    public var body: some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: Metrics.railSymbol, weight: .regular))
                .frame(width: Metrics.control, height: Metrics.control)
        }
        .buttonStyle(RailButtonStyle(selected: selected))
        .help(help)
        .accessibilityLabel(help)
    }
}

/// A header's icon button: the same square as the rail's, a size down.
public struct SmallIconButton: View {
    let symbol: String
    let help: String
    var selected = false
    let action: () -> Void

    public init(_ symbol: String, help: String, selected: Bool = false, action: @escaping () -> Void) {
        self.symbol = symbol
        self.help = help
        self.selected = selected
        self.action = action
    }

    public var body: some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: Metrics.headerSymbol, weight: .regular))
                .frame(width: Metrics.headerControl, height: Metrics.headerControl)
        }
        .buttonStyle(RailButtonStyle(selected: selected))
        .help(help)
        .accessibilityLabel(help)
    }
}

enum ButtonFill: Equatable {
    case idle, hovered, selected, pressed

    init(selected: Bool, hovered: Bool, pressed: Bool) {
        if pressed { self = .pressed }
        else if selected { self = .selected }
        else { self = hovered ? .hovered : .idle }
    }

    var tier: Motion.Tier { self == .pressed ? .instant : .micro }

    func chatColor(dark: Bool) -> Color {
        switch self {
        case .idle: .clear
        case .hovered: ChatPalette.rowHover(dark)
        case .selected: ChatPalette.surface(.selected, dark: dark)
        case .pressed: ChatPalette.rowPress(dark)
        }
    }
}

extension EnvironmentValues {
    @Entry var chatRowFill: Color? = nil
}

/// The ghost button: keeps its label's layout, and paints a surface only on interaction.
struct ChatButtonStyle: ButtonStyle {
    var selected = false
    var radius: CGFloat = Metrics.radius

    func makeBody(configuration: Configuration) -> some View {
        ChatButtonBody(configuration: configuration, selected: selected, radius: radius)
    }
}

struct ChatRowButtonStyle: ButtonStyle {
    var selected = false

    func makeBody(configuration: Configuration) -> some View {
        ChatButtonStyle(selected: selected, radius: Metrics.chatOptionRadius).makeBody(configuration: configuration)
    }
}

private struct ChatButtonBody: View {
    let configuration: ButtonStyleConfiguration
    let selected: Bool
    let radius: CGFloat
    @State private var tracking = false
    @Environment(\.isEnabled) private var enabled
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let fill = ButtonFill(selected: selected, hovered: tracking && enabled, pressed: configuration.isPressed && enabled)
        let color = fill.chatColor(dark: dark)
        let shape = RoundedRectangle(cornerRadius: radius, style: .continuous)
        configuration.label
            .environment(\.chatRowFill, fill == .idle ? nil : color)
            .opacity(enabled ? 1 : 0.55)
            .background(shape.fill(color))
            .contentShape(shape)
            .onHover { tracking = $0 }
            .animation(Motion.animation(fill.tier), value: fill)
    }
}

public struct ChatPrimaryButtonStyle: ButtonStyle {
    var icon: Bool

    public init(icon: Bool = false) { self.icon = icon }

    public func makeBody(configuration: Configuration) -> some View {
        ChatControlButtonBody(configuration: configuration, primary: true, icon: icon)
    }
}

public struct ChatSecondaryButtonStyle: ButtonStyle {
    var compact: Bool
    var capsule: Bool

    public init(compact: Bool = false, capsule: Bool = false) {
        self.compact = compact
        self.capsule = capsule
    }

    public func makeBody(configuration: Configuration) -> some View {
        ChatControlButtonBody(configuration: configuration, compact: compact, capsule: capsule)
    }
}

private struct ChatControlButtonBody: View {
    let configuration: ButtonStyleConfiguration
    var primary = false
    var icon = false
    var compact = false
    var capsule = false
    @State private var hovered = false
    @Environment(\.isEnabled) private var enabled
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let fill = ButtonFill(selected: false, hovered: hovered && enabled, pressed: configuration.isPressed && enabled)
        let background = primary
            ? (enabled ? (fill == .hovered ? ChatPalette.controlHover(dark) : ChatPalette.control(dark))
                       : ChatPalette.surface(.disabled, dark: dark))
            : (capsule && fill == .idle ? ChatPalette.surface(.card, dark: dark) : fill.chatColor(dark: dark))
        let ink = primary && enabled ? ChatPalette.inverse(dark)
            : ChatPalette.ink(enabled ? .primary : .disabled, dark: dark)
        let shape = RoundedRectangle(cornerRadius: icon || capsule ? Metrics.chatAction / 2 : (primary ? 10 : 9), style: .continuous)
        configuration.label
            .font(.system(size: compact ? Metrics.chatCaption : Metrics.chatNote, weight: .medium))
            .padding(.horizontal, icon ? 0 : (capsule ? 14 : (compact ? Space.xs : Space.s)))
            .frame(width: icon ? Metrics.chatAction : nil)
            .frame(minHeight: icon || capsule ? Metrics.chatAction : (compact ? 26 : 34))
            .foregroundStyle(ink)
            .background(background, in: shape)
            .overlay { if !primary { shape.strokeBorder(ChatPalette.edge(dark)) } }
            .shadow(color: capsule ? .black.opacity(dark ? 0.22 : 0.08) : .clear, radius: 10, y: 3)
            .contentShape(shape)
            .onHover { hovered = $0 }
            .animation(Motion.animation(fill.tier), value: fill)
            .animation(Motion.animation(.micro), value: enabled)
            .motionPressScale(primary && configuration.isPressed && enabled)
    }
}

/// Add inside the scrolled content to keep scrollers out of the layout on macOS.
/// When `hideVertical` is true, the vertical scroller view is removed completely so no track
/// or `AXScrollBar` (`IncrementPage`) appears while wheel/trackpad scrolling keeps working.
struct OverlayScrollers: NSViewRepresentable {
    var hideVertical = false
    var hideHorizontal = false

    func makeNSView(context: Context) -> Probe { Probe(hideVertical: hideVertical, hideHorizontal: hideHorizontal) }
    func updateNSView(_ view: Probe, context: Context) {
        view.hideVertical = hideVertical
        view.hideHorizontal = hideHorizontal
        view.configure()
    }

    final class Probe: NSView {
        var hideVertical: Bool
        var hideHorizontal: Bool

        init(hideVertical: Bool, hideHorizontal: Bool) {
            self.hideVertical = hideVertical
            self.hideHorizontal = hideHorizontal
            super.init(frame: .zero)
        }

        required init?(coder: NSCoder) { return nil }

        override func layout() {
            super.layout()
            configure()
        }

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            configure()
        }

        func configure() {
            guard let scroll = enclosingScrollView else { return }
            if scroll.scrollerStyle != .overlay { scroll.scrollerStyle = .overlay }
            if !scroll.autohidesScrollers { scroll.autohidesScrollers = true }
            if scroll.automaticallyAdjustsContentInsets { scroll.automaticallyAdjustsContentInsets = false }
            if !scroll.clipsToBounds { scroll.clipsToBounds = true }
            if !scroll.contentView.clipsToBounds { scroll.contentView.clipsToBounds = true }
            if hideVertical {
                if scroll.hasVerticalScroller { scroll.hasVerticalScroller = false }
                if let scroller = scroll.verticalScroller, !scroller.isHidden { scroller.isHidden = true }
            }
            if hideHorizontal {
                if scroll.hasHorizontalScroller { scroll.hasHorizontalScroller = false }
                if let scroller = scroll.horizontalScroller, !scroller.isHidden { scroller.isHidden = true }
            }
        }

        override func hitTest(_ point: NSPoint) -> NSView? { nil }
    }
}

/// A 32-point square control of the chat page — the top bar's, the list head's: `ChatButtonStyle`
/// around a line icon.
public struct ChatIconButton: View {
    let symbol: String
    let help: String
    var selected = false
    let action: () -> Void

    public init(_ symbol: String, help: String, selected: Bool = false, action: @escaping () -> Void) {
        self.symbol = symbol
        self.help = help
        self.selected = selected
        self.action = action
    }

    public var body: some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: Metrics.chatAction / 2, weight: .regular))
                .frame(width: Metrics.chatAction, height: Metrics.chatAction)
        }
        .buttonStyle(ChatButtonStyle(selected: selected))
        .help(help)
        .accessibilityLabel(help)
    }
}

/// A one-pixel rule in the shell's line color: column edges, header bottoms and
/// the rail's group rules all use this one.
struct Hairline: View {
    var vertical = false
    var length: CGFloat?
    @Environment(\.colorScheme) private var scheme
    @Environment(\.displayScale) private var scale

    var body: some View {
        let pixel = 1 / max(scale, 1)
        Rectangle().fill(ShellPalette.line(scheme == .dark))
            .frame(width: vertical ? pixel : length, height: vertical ? length : pixel)
    }
}

/// One status line of the chat page: the mark and the words side by side, so the tone survives without
/// color. `hinted` puts it on the tone's own light fill.
public struct StatusLabel: View {
    let status: ChatStatus
    var hinted = false
    @Environment(\.colorScheme) private var scheme

    public init(_ status: ChatStatus, hinted: Bool = false) {
        self.status = status
        self.hinted = hinted
    }

    public var body: some View {
        let dark = scheme == .dark
        HStack(spacing: Space.xxs) {
            Image(systemName: status.symbol).font(.system(size: Metrics.headerSymbol, weight: .medium))
            Text(status.text)
        }
        .foregroundStyle(status.tone.text(dark: dark))
        .padding(.horizontal, hinted ? Space.xs : 0)
        .padding(.vertical, hinted ? Space.xxs : 0)
        .background(RoundedRectangle(cornerRadius: Space.s, style: .continuous)
            .fill(hinted ? status.tone.hint(dark: dark) ?? .clear : .clear))
    }
}

/// The keyboard's focus ring: 2 points wide, 2 points outside the control, taking no layout. It clears
/// every regular surface by 3 (`ContrastTests`).
extension View {
    func chatFocusRing(_ focused: Bool) -> some View { modifier(ChatFocusRing(focused: focused)) }
}

private struct ChatFocusRing: ViewModifier {
    let focused: Bool
    @Environment(\.colorScheme) private var scheme

    func body(content: Content) -> some View {
        content.overlay {
            RoundedRectangle(cornerRadius: Metrics.radius + Space.xxs, style: .continuous)
                .strokeBorder(ChatPalette.focus(scheme == .dark), lineWidth: 2)
                .padding(-Space.xxs)
                .opacity(focused ? 1 : 0)
                .allowsHitTesting(false)
                .animation(Motion.animation(.micro), value: focused)
        }
    }
}

/// The chat sidebars' fill: a little of what is behind the window shows through, unless the system asks
/// to reduce transparency — then the mock-up's solid color, exactly.
public struct ChatSidebarFill: View {
    @Environment(\.colorScheme) private var scheme
    @Environment(\.accessibilityReduceTransparency) private var reduceTransparency

    public init() {}

    public var body: some View {
        let fill = ChatPalette.SidebarFill.resolve(reduceTransparency: reduceTransparency)
        ZStack {
            if fill == .translucent { Rectangle().fill(.ultraThinMaterial) }
            ChatPalette.sidebar(scheme == .dark, fill: fill)
        }
    }
}
