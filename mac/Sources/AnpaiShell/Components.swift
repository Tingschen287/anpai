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
            .animation(.easeOut(duration: 0.12), value: lit)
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
