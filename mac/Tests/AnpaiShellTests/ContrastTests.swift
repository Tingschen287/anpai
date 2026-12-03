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
            let colors: [(String, Color)] = [
                ("text", ShellPalette.text(dark)),
                ("soft", ShellPalette.soft(dark)),
                ("blockedText", ShellPalette.blockedText(dark)),
            ]
            for (surfaceName, surface) in try shellSurfaces(dark) {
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

    /// Status, warning and error words. They used to be the system `.orange`,
    /// `.red` and `.blue`, which the shell wrote at 2.20:1, 3.55:1 and 4.02:1 on
    /// the light background.
    @Test func statusTextColorsMeetAAOnEverySurface() throws {
        for dark in [false, true] {
            let colors: [(String, Color)] = [
                ("warningText", ShellPalette.warningText(dark)),
                ("blockedText", ShellPalette.blockedText(dark)),
                ("pendingText", ShellPalette.pendingText(dark)),
            ]
            for (surfaceName, surface) in try shellSurfaces(dark) {
                for (colorName, color) in colors {
                    let value = try contrast(color, surface)
                    #expect(value >= 4.5, "\(colorName) on \(surfaceName), dark=\(dark): \(value)")
                }
            }
        }
    }

    /// Making a color readable only moves its lightness: orange stays orange and
    /// never reads as the red error, blue stays blue, and none of them turns gray.
    @Test func statusTextColorsKeepTheirHue() throws {
        for dark in [false, true] {
            let warning = try hue(ShellPalette.warningText(dark))
            let blocked = try hue(ShellPalette.blockedText(dark))
            let pending = try hue(ShellPalette.pendingText(dark))
            #expect((20.0...45.0).contains(warning), "warning should stay orange, dark=\(dark): \(warning)")
            #expect(blocked <= 15 || blocked >= 350, "blocked should stay red, dark=\(dark): \(blocked)")
            #expect((200.0...240.0).contains(pending), "pending should stay blue, dark=\(dark): \(pending)")
            #expect(abs(warning - blocked) >= 20, "warning must not read as the error, dark=\(dark)")
            for color in [ShellPalette.warningText(dark), ShellPalette.blockedText(dark), ShellPalette.pendingText(dark)] {
                let strength = try saturation(color)
                #expect(strength >= 0.6, "a status color must not turn gray, dark=\(dark)")
            }
        }
    }

    private struct SystemColor { let name: String; let light: UInt32; let dark: UInt32 }

    /// What `.red` and the other system colors resolve to in each appearance.
    /// Source: Apple Human Interface Guidelines › Color › Specifications, macOS
    /// system colors (sRGB).
    private static let systemColors: [SystemColor] = [
        SystemColor(name: "systemRed", light: 0xFF3B30, dark: 0xFF453A),
        SystemColor(name: "systemOrange", light: 0xFF9500, dark: 0xFF9F0A),
        SystemColor(name: "systemYellow", light: 0xFFCC00, dark: 0xFFD60A),
        SystemColor(name: "systemGreen", light: 0x28CD41, dark: 0x30D158),
        SystemColor(name: "systemBlue", light: 0x007AFF, dark: 0x0A84FF),
    ]

    /// Why the shell does not write words in the system colors. Light: none of
    /// the five reaches 4.5:1 even on the plain background. Dark: red and blue
    /// still miss it on a tinted card, so those two are lightened; orange clears
    /// every surface as it is, so the dark warning text keeps that value.
    @Test func systemColorsAreNotTextGrade() throws {
        let dark = try shellSurfaces(true)
        for color in Self.systemColors {
            let value = try contrast(Color(hex: color.light), ShellPalette.background(false))
            #expect(value < 4.5, "\(color.name) light would already be text grade: \(value)")
        }
        // The four numbers semantic-contrast.log recorded on the shell background.
        let recorded: [(hex: UInt32, dark: Bool, ratio: Double)] = [(0xFF9500, false, 2.199), (0xFF3B30, false, 3.547), (0xFF9F0A, true, 8.883), (0xFF453A, true, 5.360)]
        for (hex, dark, ratio) in recorded {
            let value = try contrast(Color(hex: hex), ShellPalette.background(dark))
            #expect(abs(value - ratio) < 0.001, "system color \(hex) dark=\(dark): \(value)")
        }
        let tinted = dark.filter { $0.0.hasPrefix("tinted") }
        for color in Self.systemColors where ["systemRed", "systemBlue"].contains(color.name) {
            for (surfaceName, surface) in tinted {
                let value = try contrast(Color(hex: color.dark), surface)
                #expect(value < 4.5, "\(color.name) dark would already be text grade on \(surfaceName): \(value)")
            }
        }
        for color in Self.systemColors where color.name == "systemOrange" {
            for (surfaceName, surface) in dark {
                let value = try contrast(Color(hex: color.dark), surface)
                #expect(value >= 4.5, "systemOrange dark should clear \(surfaceName): \(value)")
            }
        }
    }

    /// The system colors stay out of the shell's words: text takes its status
    /// color from ShellPalette, directly or through a helper's return value. A
    /// system color is still allowed where nothing is read — a tinted background,
    /// a dot's fill — and in the accent picker's own AccentTheme cases.
    @Test func shellWordsTakeNoSystemColor() throws {
        let lower = "(?:red|orange|yellow|green|blue|purple|pink|brown|mint|teal|indigo|cyan)"
        let upper = "(?:Red|Orange|Yellow|Green|Blue|Purple|Pink|Brown|Mint|Teal|Indigo|Cyan)"
        func expression(_ body: String) throws -> NSRegularExpression { try NSRegularExpression(pattern: body) }
        let bare = try expression(#"\.\#(lower)\b"#)
        let named = try expression(#"(?:Color\s*\.\s*\#(lower)|\.system\#(upper))\b"#)
        let shell = URL(fileURLWithPath: #filePath)          // Tests/AnpaiShellTests/ContrastTests.swift
            .deletingLastPathComponent()                     // Tests/AnpaiShellTests
            .deletingLastPathComponent()                     // Tests
            .deletingLastPathComponent()                     // mac
            .appendingPathComponent("Sources/AnpaiShell")
        let walker = try #require(FileManager.default.enumerator(at: shell, includingPropertiesForKeys: nil))
        var files: [URL] = []
        while let file = walker.nextObject() as? URL {
            if file.pathExtension == "swift" { files.append(file) }
        }
        #expect(!files.isEmpty)
        for file in files where file.lastPathComponent != "Theme.swift" {
            let text = try String(contentsOf: file, encoding: .utf8)
            for (index, line) in text.components(separatedBy: "\n").enumerated() {
                let code = line.components(separatedBy: "//")[0] // comments may name the colors
                if code.contains(".background(") || code.contains(".fill(") { continue }
                let range = NSRange(code.startIndex..., in: code)
                let place = "\(file.lastPathComponent):\(index + 1)"
                #expect(bare.firstMatch(in: code, range: range) == nil, "system color reaches text at \(place)")
                #expect(named.firstMatch(in: code, range: range) == nil, "system color reaches text at \(place)")
            }
        }
    }

    /// Every surface words are written on: the two grounds, the two fills, and
    /// each ground under a card tint.
    private func shellSurfaces(_ dark: Bool) throws -> [(String, Color)] {
        [
            ("background", ShellPalette.background(dark)),
            ("sidebar", ShellPalette.sidebar(dark)),
            ("hover", ShellPalette.hover(dark)),
            ("selected", ShellPalette.selected(dark)),
            ("tinted sidebar", try worstCaseTint(ShellPalette.sidebar(dark), opacity: 0.14, dark: dark)),
            ("tinted background", try worstCaseTint(ShellPalette.background(dark), opacity: 0.15, dark: dark)),
        ]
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

    /// Hue in degrees, as a color picker shows it.
    private func hue(_ color: Color) throws -> Double {
        let (red, green, blue) = try channels(color)
        let high = max(red, green, blue), low = min(red, green, blue), span = high - low
        guard span > 0 else { return 0 }
        var degrees: Double
        if high == red { degrees = 60 * ((green - blue) / span).truncatingRemainder(dividingBy: 6) }
        else if high == green { degrees = 60 * ((blue - red) / span + 2) }
        else { degrees = 60 * ((red - green) / span + 4) }
        return degrees < 0 ? degrees + 360 : degrees
    }

    /// Saturation as a color picker shows it.
    private func saturation(_ color: Color) throws -> Double {
        let (red, green, blue) = try channels(color)
        let high = max(red, green, blue), low = min(red, green, blue)
        return (high - low) / (1 - abs(high + low - 1))
    }

    private func channels(_ color: Color) throws -> (red: Double, green: Double, blue: Double) {
        let srgb = try #require(NSColor(color).usingColorSpace(.sRGB))
        return (Double(srgb.redComponent), Double(srgb.greenComponent), Double(srgb.blueComponent))
    }

    @Test func contrastDirectionDoesNotMatter() {
        #expect(abs(AccentTheme.contrast(0xFFFFFF, 0x000000) - 21) < 0.001)
        #expect(abs(AccentTheme.contrast(0x000000, 0xFFFFFF) - 21) < 0.001)
    }
}
