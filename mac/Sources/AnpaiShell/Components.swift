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
        let fill: Color = selected || configuration.isPressed ? ShellPalette.selected(dark)
            : lit ? ShellPalette.hover(dark) : .clear
        configuration.label
            .foregroundStyle(selected || lit ? ShellPalette.text(dark) : ShellPalette.muted(dark))
            .background(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous).fill(fill))
            .contentShape(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
            .onHover { tracking = $0 }
            .animation(Motion.animation(.micro), value: lit)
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

/// The chat page's fills for anything pressable: clear at rest, the chat's `selected` fill under the
/// mouse, pressed or chosen — the mock-up uses one fill for all three. Only the fill changes; the
/// label's own colors stay, so rows decide their text.
struct ChatButtonStyle: ButtonStyle {
    var selected = false
    var radius: CGFloat = Metrics.radius

    func makeBody(configuration: Configuration) -> some View {
        ChatButtonBody(configuration: configuration, selected: selected, radius: radius)
    }
}

/// A row of the chat list: `ChatButtonStyle` across the whole row, with the option row's corners.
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
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let lit = tracking || configuration.isPressed
        configuration.label
            .background(RoundedRectangle(cornerRadius: radius, style: .continuous)
                .fill(selected || lit ? ChatPalette.surface(.selected, dark: dark) : .clear))
            .contentShape(RoundedRectangle(cornerRadius: radius, style: .continuous))
            .onHover { tracking = $0 }
            .animation(Motion.animation(.micro), value: lit)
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
            if focused {
                RoundedRectangle(cornerRadius: Metrics.radius + Space.xxs, style: .continuous)
                    .strokeBorder(ChatPalette.focus(scheme == .dark), lineWidth: 2)
                    .padding(-Space.xxs)
            }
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
