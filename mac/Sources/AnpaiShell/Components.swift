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
