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

public enum AppearancePreference: String, Codable, Sendable {
    case light, dark

    public var colorScheme: ColorScheme { self == .dark ? .dark : .light }
    public var isDark: Bool { self == .dark }
}

public enum LogoPreference: String, Codable, Sendable {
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
