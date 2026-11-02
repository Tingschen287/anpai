import SwiftUI

public struct RailIconButton: View {
    let symbol: String
    let help: String
    var selected = false
    let action: () -> Void
    @Environment(\.colorScheme) private var scheme

    public init(_ symbol: String, help: String, selected: Bool = false, action: @escaping () -> Void) {
        self.symbol = symbol
        self.help = help
        self.selected = selected
        self.action = action
    }

    public var body: some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 18, weight: .regular))
                .frame(width: 44, height: 44)
                .foregroundStyle(selected ? ShellPalette.text(scheme == .dark) : ShellPalette.muted(scheme == .dark))
                .background(RoundedRectangle(cornerRadius: 12)
                    .fill(selected ? ShellPalette.selected(scheme == .dark) : .clear))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(help)
        .accessibilityLabel(help)
    }
}

public struct SmallIconButton: View {
    let symbol: String
    let help: String
    var selected = false
    let action: () -> Void
    @Environment(\.colorScheme) private var scheme

    public init(_ symbol: String, help: String, selected: Bool = false, action: @escaping () -> Void) {
        self.symbol = symbol
        self.help = help
        self.selected = selected
        self.action = action
    }

    public var body: some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 14, weight: .regular))
                .frame(width: 32, height: 32)
                .foregroundStyle(ShellPalette.soft(scheme == .dark))
                .background(RoundedRectangle(cornerRadius: 9)
                    .fill(selected ? ShellPalette.selected(scheme == .dark) : .clear))
                .contentShape(Rectangle())
        }
        .buttonStyle(.plain)
        .help(help)
        .accessibilityLabel(help)
    }
}
