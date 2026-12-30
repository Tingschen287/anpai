import AppKit
import SwiftUI

public enum AccentTheme: String, CaseIterable, Codable, Sendable {
    case neutral, blue, purple, orange, teal

    public var title: String {
        switch self {
        case .neutral: "中性"
        case .blue: "蓝"
        case .purple: "紫"
        case .orange: "橙"
        case .teal: "青"
        }
    }

    public func colors(dark: Bool) -> (accent: Color, ink: Color, text: Color) {
        let values: (UInt32, UInt32, UInt32)
        switch (self, dark) {
        case (.neutral, false): values = (0x18181B, 0xFFFFFF, 0x18181B)
        case (.neutral, true): values = (0xE4E4E7, 0x111111, 0xE4E4E7)
        case (.blue, false): values = (0x2556CC, 0xFFFFFF, 0x2556CC)
        case (.blue, true): values = (0x8EB0FF, 0x0B1020, 0x8EB0FF)
        case (.purple, false): values = (0x5F43D6, 0xFFFFFF, 0x5F43D6)
        case (.purple, true): values = (0xB9A8FF, 0x120B24, 0xB9A8FF)
        case (.orange, false): values = (0xA84312, 0xFFFFFF, 0xA84312)
        case (.orange, true): values = (0xFFAB7D, 0x1F0E04, 0xFFAB7D)
        case (.teal, false): values = (0x0B6F66, 0xFFFFFF, 0x0B6F66)
        case (.teal, true): values = (0x5FE0D0, 0x04201C, 0x5FE0D0)
        }
        return (Color(hex: values.0), Color(hex: values.1), Color(hex: values.2))
    }

    public static func contrast(_ first: UInt32, _ second: UInt32) -> Double {
        func luminance(_ hex: UInt32) -> Double {
            func channel(_ shift: UInt32) -> Double {
                let value = Double((hex >> shift) & 0xFF) / 255
                return value <= 0.04045 ? value / 12.92 : pow((value + 0.055) / 1.055, 2.4)
            }
            return 0.2126 * channel(16) + 0.7152 * channel(8) + 0.0722 * channel(0)
        }
        let a = luminance(first), b = luminance(second)
        return (max(a, b) + 0.05) / (min(a, b) + 0.05)
    }

    public func contrastPairs(dark: Bool) -> (accentInk: Double, textOnBackground: Double) {
        let values: (UInt32, UInt32, UInt32)
        switch (self, dark) {
        case (.neutral, false): values = (0x18181B, 0xFFFFFF, 0x18181B)
        case (.neutral, true): values = (0xE4E4E7, 0x111111, 0xE4E4E7)
        case (.blue, false): values = (0x2556CC, 0xFFFFFF, 0x2556CC)
        case (.blue, true): values = (0x8EB0FF, 0x0B1020, 0x8EB0FF)
        case (.purple, false): values = (0x5F43D6, 0xFFFFFF, 0x5F43D6)
        case (.purple, true): values = (0xB9A8FF, 0x120B24, 0xB9A8FF)
        case (.orange, false): values = (0xA84312, 0xFFFFFF, 0xA84312)
        case (.orange, true): values = (0xFFAB7D, 0x1F0E04, 0xFFAB7D)
        case (.teal, false): values = (0x0B6F66, 0xFFFFFF, 0x0B6F66)
        case (.teal, true): values = (0x5FE0D0, 0x04201C, 0x5FE0D0)
        }
        return (Self.contrast(values.0, values.1), Self.contrast(values.2, dark ? 0x151515 : 0xFFFFFF))
    }
}

public enum AppearancePreference: String, CaseIterable, Codable, Sendable {
    case light, dark, system

    public var colorScheme: ColorScheme? {
        switch self {
        case .light: .light
        case .dark: .dark
        case .system: nil
        }
    }
}

public enum LogoPreference: String, CaseIterable, Codable, Sendable {
    case a4, an, dot, custom
}

public enum ShellPalette {
    public static func background(_ dark: Bool) -> Color { Color(hex: dark ? 0x151515 : 0xFFFFFF) }
    public static func sidebar(_ dark: Bool) -> Color { Color(hex: dark ? 0x1C1C1D : 0xF7F7F8) }
    public static func line(_ dark: Bool) -> Color { Color(hex: dark ? 0x2A2A2C : 0xECECEE) }
    public static func text(_ dark: Bool) -> Color { Color(hex: dark ? 0xECECEE : 0x141414) }
    public static func muted(_ dark: Bool) -> Color { Color(hex: dark ? 0x8E8E94 : 0x8A8A90) }
    public static func soft(_ dark: Bool) -> Color { Color(hex: dark ? 0xB4B4BA : 0x5C5C62) }
    public static func hover(_ dark: Bool) -> Color { Color(hex: dark ? 0x252527 : 0xEFEFF1) }
    public static func selected(_ dark: Bool) -> Color { Color(hex: dark ? 0x2C2C2F : 0xE9E9EC) }
    public static let running = Color(hex: 0x3F9B4F)
    public static let waiting = Color(hex: 0xC88A1A)
    public static let blocked = Color(hex: 0xD24B3D)
    public static let unread = Color(hex: 0x3B78D8)
    // Status dots above (and tinted fills) may take any semantic color. Words take
    // these instead: the system `.red` / `.orange` / `.blue` miss 4.5:1 as text on
    // the shell's surfaces, so each keeps its hue and only moves in lightness.
    // ContrastTests checks every surface in both appearances.
    public static func blockedText(_ dark: Bool) -> Color { Color(hex: dark ? 0xFF8F83 : 0xA42B20) }
    public static func warningText(_ dark: Bool) -> Color { Color(hex: dark ? 0xFF9F0A : 0x864B00) }
    public static func pendingText(_ dark: Bool) -> Color { Color(hex: dark ? 0x7FB0FF : 0x244FB8) }
}

/// The chat page's surfaces and inks. The values come from the merged mock-up (chat-redesign/merged/index.html);
/// the chat views take their colors here from unit 2 on. The other pages keep `ShellPalette` until their
/// own re-skin. `ContrastTests` checks every `Ink` against every `Surface` for 4.5.
public enum ChatPalette {
    /// The surfaces the chat page writes on.
    public enum Surface: CaseIterable, Sendable {
        /// The paper the body text sits on.
        case paper
        /// The rail and the list.
        case sidebar
        /// Under the mouse, and the fill of code blocks and secondary buttons.
        case hover
        /// A chosen row or option.
        case selected
        /// A card raised over the paper: a decision, the composer.
        case card
        /// The message I sent.
        case bubble
        /// The supervisor's reply bubble on the left.
        case replyBubble
        /// A control that cannot be used.
        case disabled
    }

    /// The chat page's words, heaviest first: `primary` for body text, `secondary` for the note beside a
    /// conclusion, `mute` for times and tool summaries.
    public enum Ink: CaseIterable, Sendable {
        case primary, secondary, mute, disabled
    }

    /// Whether the sidebar lets what is behind it show. With the system's "reduce transparency" on it does
    /// not, and takes the mock-up's solid color.
    public enum SidebarFill: Equatable, Sendable {
        case translucent
        case solid

        public static func resolve(reduceTransparency: Bool) -> Self { reduceTransparency ? .solid : .translucent }
    }

    /// How much of the tint a translucent sidebar keeps: the mock-up's solid color at this opacity, so a
    /// hint of the window behind shows through.
    public static let sidebarTintOpacity = 0.97

    public static func surface(_ surface: Surface, dark: Bool) -> Color { Color(hex: hex(surface, dark: dark)) }
    public static func ink(_ ink: Ink, dark: Bool) -> Color { Color(hex: hex(ink, dark: dark)) }
    /// Rules and card strokes: `line` is light, `edge` one step heavier.
    public static func line(_ dark: Bool) -> Color { Color(hex: dark ? 0x323235 : 0xE8E8EB) }
    public static func edge(_ dark: Bool) -> Color { Color(hex: dark ? 0x424248 : 0xDCDCE0) }
    static func composer(_ dark: Bool) -> Color { Color(hex: dark ? 0x1B1B1D : 0xFFFFFF) }
    static func composerEdge(focused: Bool, dark: Bool) -> Color {
        focused ? ink(.mute, dark: dark) : edge(dark)
    }
    static func rowHover(_ dark: Bool) -> Color { Color(hex: dark ? 0x27272A : 0xEFEFF1) }
    static func rowPress(_ dark: Bool) -> Color { Color(hex: dark ? 0x3A3A3E : 0xDDDDE1) }
    static func controlHover(_ dark: Bool) -> Color { Color(hex: dark ? 0xFFFFFF : 0x303034) }
    public static func replyBubbleEdge(dark: Bool) -> Color { Color(hex: dark ? 0x303238 : 0xE5E7EB) }
    public static func systemNoticeFill(dark: Bool) -> Color { Color(hex: dark ? 0x1D1E22 : 0xF8F9FB) }
    public static func systemNoticeEdge(dark: Bool) -> Color { Color(hex: dark ? 0x2E3036 : 0xE5E7EB) }
    public static func inlineCodeFill(dark: Bool) -> Color { Color(hex: dark ? 0x2F3138 : 0xEAECEF) }
    public static func quoteFill(dark: Bool) -> Color { Color(hex: dark ? 0x1A1B1F : 0xF0F2F5) }
    public static func tableHeaderFill(dark: Bool) -> Color { Color(hex: dark ? 0x2A2C32 : 0xECEEF2) }

    /// A primary control's fill and the words on it.
    public static func control(_ dark: Bool) -> Color { Color(hex: dark ? 0xE4E4E7 : 0x18181B) }
    public static func inverse(_ dark: Bool) -> Color { Color(hex: dark ? 0x151517 : 0xFFFFFF) }
    /// The keyboard's focus ring.
    public static func focus(_ dark: Bool) -> Color { Color(hex: dark ? 0xA3BCFF : 0x315BC0) }

    /// The sidebar's fill. `solid` is the mock-up's color, fully opaque; `translucent` leaves some alpha
    /// for the native material under it.
    public static func sidebar(_ dark: Bool, fill: SidebarFill = .solid) -> Color {
        let solid = NSColor(hex: hex(.sidebar, dark: dark))
        return Color(nsColor: solid.withAlphaComponent(fill == .solid ? 1 : sidebarTintOpacity))
    }

    /// The color table. The tests feed it to the original contrast formula (`AccentTheme.contrast`).
    static func hex(_ surface: Surface, dark: Bool) -> UInt32 {
        switch (surface, dark) {
        case (.paper, false): 0xFFFFFF
        case (.paper, true): 0x151515
        case (.sidebar, false): 0xF7F7F8
        case (.sidebar, true): 0x1C1C1D
        case (.hover, false): 0xF6F6F7
        case (.hover, true): 0x232325
        case (.selected, false): 0xE9E9EC
        case (.selected, true): 0x303034
        case (.card, false): 0xFFFFFF
        case (.card, true): 0x202022
        case (.bubble, false): 0xE8EEF7
        case (.bubble, true): 0x2E3138
        case (.replyBubble, false): 0xF5F6F8
        case (.replyBubble, true): 0x212226
        case (.disabled, false): 0xDEDEE2
        case (.disabled, true): 0x39393E
        }
    }

    static func hex(_ ink: Ink, dark: Bool) -> UInt32 {
        switch (ink, dark) {
        case (.primary, false): 0x1F2329
        case (.primary, true): 0xF0F0F1
        case (.secondary, false): 0x505056
        case (.secondary, true): 0xCACACF
        case (.mute, false): 0x61616A
        case (.mute, true): 0xAAAAB3
        case (.disabled, false): 0x55555C
        case (.disabled, true): 0xC2C2C9
        }
    }
}

/// Status words of the chat: green, amber and red each pair with a light hint fill; blue (waiting) has no
/// hint and sits on a regular surface. Status dots do not come from here — those take `ShellPalette`'s
/// dot colors; only words need 4.5.
public enum ChatTone: CaseIterable, Sendable, Equatable {
    case success, warning, failure, pending

    /// The line icon drawn beside the words. The four differ, so the tone survives without color.
    public var symbol: String {
        switch self {
        case .success: "checkmark.circle"
        case .warning: "exclamationmark.triangle"
        case .failure: "xmark.circle"
        case .pending: "clock"
        }
    }

    public func text(dark: Bool) -> Color { Color(hex: textHex(dark: dark)) }

    /// The hint fill. `pending` has none and returns `nil`.
    public func hint(dark: Bool) -> Color? {
        guard let hex = hintHex(dark: dark) else { return nil }
        return Color(hex: hex)
    }

    func textHex(dark: Bool) -> UInt32 {
        switch (self, dark) {
        case (.success, false): 0x247142
        case (.success, true): 0x80D79B
        case (.warning, false): 0x885100
        case (.warning, true): 0xFFC56E
        case (.failure, false): 0xA42B20
        case (.failure, true): 0xFF9B91
        case (.pending, false): 0x244FB8
        case (.pending, true): 0x7FB0FF
        }
    }

    func hintHex(dark: Bool) -> UInt32? {
        switch (self, dark) {
        case (.success, false): 0xEBF7EE
        case (.success, true): 0x1F382A
        case (.warning, false): 0xFFF3DA
        case (.warning, true): 0x3C2F1C
        case (.failure, false): 0xFDF1F0
        case (.failure, true): 0x412624
        case (.pending, _): nil
        }
    }
}

/// One status: its words and its mark together, and `StatusLabel` draws both. Color alone does not count
/// as saying it.
public struct ChatStatus: Equatable, Sendable {
    public let tone: ChatTone
    public let text: String
    public let symbol: String

    public init(_ tone: ChatTone, _ text: String) {
        self.tone = tone
        self.text = text
        self.symbol = tone.symbol
    }
}

extension Color {
    public init(hex: UInt32) {
        self.init(nsColor: NSColor(hex: hex))
    }
}

extension NSColor {
    convenience init(hex: UInt32) {
        self.init(srgbRed: CGFloat((hex >> 16) & 0xFF) / 255,
                  green: CGFloat((hex >> 8) & 0xFF) / 255,
                  blue: CGFloat(hex & 0xFF) / 255, alpha: 1)
    }
}
