import AppKit
import SwiftUI
import Testing
@testable import AnpaiShell

struct ContrastTests {
    @Test func everyThemeHasReadableTextInLightAndDark() {
        for accent in AccentTheme.allCases {
            for dark in [false, true] {
                let ratios = accent.contrastPairs(dark: dark)
                #expect(ratios.accentInk >= 4.5, "\(accent) dark=\(dark) accent/ink")
                #expect(ratios.textOnBackground >= 4.5, "\(accent) dark=\(dark) text/background")
            }
        }
    }

    @Test func bodyColorsMeetAAAndPreserveHierarchy() throws {
        for dark in [false, true] {
            let surfaces: [(String, Color)] = [
                ("background", ShellPalette.background(dark)),
                ("sidebar", ShellPalette.sidebar(dark)),
                ("hover", ShellPalette.hover(dark)),
                ("selected", ShellPalette.selected(dark)),
                ("tinted sidebar", try worstCaseTint(ShellPalette.sidebar(dark), opacity: 0.14, dark: dark)),
                ("tinted background", try worstCaseTint(ShellPalette.background(dark), opacity: 0.15, dark: dark)),
            ]
            let colors: [(String, Color)] = [
                ("text", ShellPalette.text(dark)),
                ("soft", ShellPalette.soft(dark)),
                ("blockedText", ShellPalette.blockedText(dark)),
            ]
            for (surfaceName, surface) in surfaces {
                for (colorName, color) in colors {
                    let value = try contrast(color, surface)
                    #expect(value >= 4.5, "\(colorName) on \(surfaceName), dark=\(dark): \(value)")
                }
                let normal = try contrast(ShellPalette.text(dark), surface)
                let description = try contrast(ShellPalette.soft(dark), surface)
                #expect(description < normal, "description should remain less prominent, dark=\(dark)")
            }
        }
    }

    // Black is the worst tint on a light surface; white is the worst on a dark one.
    private func worstCaseTint(_ surface: Color, opacity: CGFloat, dark: Bool) throws -> Color {
        let color = try #require(NSColor(surface).usingColorSpace(.sRGB))
        let tint: CGFloat = dark ? 1 : 0
        func blend(_ channel: CGFloat) -> CGFloat { channel * (1 - opacity) + tint * opacity }
        return Color(nsColor: NSColor(srgbRed: blend(color.redComponent), green: blend(color.greenComponent),
                                      blue: blend(color.blueComponent), alpha: 1))
    }

    private func contrast(_ foreground: Color, _ background: Color) throws -> Double {
        let foreground = try #require(NSColor(foreground).usingColorSpace(.sRGB))
        let background = try #require(NSColor(background).usingColorSpace(.sRGB))
        #expect(foreground.alphaComponent == 1)
        #expect(background.alphaComponent == 1)
        func luminance(_ color: NSColor) -> Double {
            func linear(_ component: CGFloat) -> Double {
                let value = Double(component)
                return value <= 0.04045 ? value / 12.92 : pow((value + 0.055) / 1.055, 2.4)
            }
            return 0.2126 * linear(color.redComponent) + 0.7152 * linear(color.greenComponent)
                + 0.0722 * linear(color.blueComponent)
        }
        let first = luminance(foreground), second = luminance(background)
        return (max(first, second) + 0.05) / (min(first, second) + 0.05)
    }

    @Test func contrastDirectionDoesNotMatter() {
        #expect(abs(AccentTheme.contrast(0xFFFFFF, 0x000000) - 21) < 0.001)
        #expect(abs(AccentTheme.contrast(0x000000, 0xFFFFFF) - 21) < 0.001)
    }
}
