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

    // MARK: Chat page, unit 1: colors, sizes and avatars

    /// Five themes, three appearances and four marks: every combination survives the preferences store, and
    /// what an older version wrote still reads back. The five themes keep their original colors.
    @Test @MainActor func fiveThemesThreeAppearancesAndTheLogoRoundTrip() throws {
        #expect(AccentTheme.allCases.count == 5)
        #expect(AppearancePreference.allCases == [.light, .dark, .system])
        #expect(LogoPreference.allCases == [.a4, .an, .dot, .custom])
        for accent in AccentTheme.allCases {
            #expect(try JSONDecoder().decode(AccentTheme.self, from: JSONEncoder().encode(accent)) == accent)
            for appearance in AppearancePreference.allCases {
                for logo in LogoPreference.allCases {
                    let (defaults, suite) = Self.freshDefaults()
                    defer { defaults.removePersistentDomain(forName: suite) }
                    let preferences = ShellPreferences(defaults: defaults)
                    preferences.accent = accent
                    preferences.appearance = appearance
                    preferences.logo = logo
                    let restored = ShellPreferences(defaults: defaults)
                    #expect(restored.accent == accent && restored.appearance == appearance && restored.logo == logo,
                            "\(accent) \(appearance) \(logo)")
                    #expect(defaults.string(forKey: "accent") == accent.rawValue)
                    #expect(defaults.string(forKey: "appearance") == appearance.rawValue)
                    #expect(defaults.string(forKey: "logo") == logo.rawValue)
                }
            }
        }
        // An older version stored only the theme and the mark: both read back, the appearance stays light.
        let (defaults, suite) = Self.freshDefaults()
        defer { defaults.removePersistentDomain(forName: suite) }
        defaults.set("teal", forKey: "accent")
        defaults.set("an", forKey: "logo")
        let legacy = ShellPreferences(defaults: defaults)
        #expect(legacy.accent == .teal && legacy.logo == .an && legacy.appearance == .light)
        // The original theme colors as (accent, ink, text), light then dark.
        let original: [AccentTheme: [[UInt32]]] = [
            .neutral: [[0x18181B, 0xFFFFFF, 0x18181B], [0xE4E4E7, 0x111111, 0xE4E4E7]],
            .blue: [[0x2556CC, 0xFFFFFF, 0x2556CC], [0x8EB0FF, 0x0B1020, 0x8EB0FF]],
            .purple: [[0x5F43D6, 0xFFFFFF, 0x5F43D6], [0xB9A8FF, 0x120B24, 0xB9A8FF]],
            .orange: [[0xA84312, 0xFFFFFF, 0xA84312], [0xFFAB7D, 0x1F0E04, 0xFFAB7D]],
            .teal: [[0x0B6F66, 0xFFFFFF, 0x0B6F66], [0x5FE0D0, 0x04201C, 0x5FE0D0]],
        ]
        for accent in AccentTheme.allCases {
            for dark in [false, true] {
                let colors = accent.colors(dark: dark)
                let expected = original[accent]![dark ? 1 : 0]
                #expect(try hex(colors.accent) == expected[0], "\(accent) dark=\(dark) accent")
                #expect(try hex(colors.ink) == expected[1], "\(accent) dark=\(dark) ink")
                #expect(try hex(colors.text) == expected[2], "\(accent) dark=\(dark) text")
            }
        }
    }

    /// Every chat ink on every chat surface: the original contrast formula, each pair at least 4.5. The
    /// `Color` the views receive matches the table, body text always outweighs description, description
    /// always outweighs the summary.
    @Test func chatInkMeetsAAOnEveryChatSurface() throws {
        for dark in [false, true] {
            for surface in ChatPalette.Surface.allCases {
                let ground = ChatPalette.hex(surface, dark: dark)
                for ink in ChatPalette.Ink.allCases {
                    let value = AccentTheme.contrast(ChatPalette.hex(ink, dark: dark), ground)
                    #expect(value >= 4.5, "\(ink) on \(surface), dark=\(dark): \(value)")
                    let drawn = try contrast(ChatPalette.ink(ink, dark: dark), ChatPalette.surface(surface, dark: dark))
                    #expect(abs(drawn - value) < 0.01, "\(ink) on \(surface), dark=\(dark): \(drawn) vs \(value)")
                }
                let primary = AccentTheme.contrast(ChatPalette.hex(.primary, dark: dark), ground)
                let secondary = AccentTheme.contrast(ChatPalette.hex(.secondary, dark: dark), ground)
                let mute = AccentTheme.contrast(ChatPalette.hex(.mute, dark: dark), ground)
                #expect(primary > secondary && secondary > mute, "hierarchy on \(surface), dark=\(dark)")
            }
        }
    }

    @Test func chatInkMeetsAAOnCompositedSidebar() throws {
        let linearRGB = try #require(CGColorSpace(name: CGColorSpace.extendedLinearSRGB))
        let linearSpace = try #require(NSColorSpace(cgColorSpace: linearRGB))
        for dark in [false, true] {
            let sidebar = NSColor(ChatPalette.sidebar(dark, fill: .translucent))
            // Bound the native material with black and white, and include the shell's own backdrop.
            for space in [NSColorSpace.sRGB, linearSpace] {
                let tint = try #require(sidebar.usingColorSpace(space))
                for backdrop in [Color.black, ShellPalette.background(dark), Color.white] {
                    let base = try #require(NSColor(backdrop).usingColorSpace(space))
                    let a = tint.alphaComponent
                    let components = [a * tint.redComponent + (1 - a) * base.redComponent,
                                      a * tint.greenComponent + (1 - a) * base.greenComponent,
                                      a * tint.blueComponent + (1 - a) * base.blueComponent, 1]
                    let blend = Color(nsColor: NSColor(colorSpace: space, components: components, count: components.count))
                    for ink in ChatPalette.Ink.allCases {
                        let ratio = try contrast(ChatPalette.ink(ink, dark: dark), blend)
                        #expect(ratio >= 4.5, "\(ink) on \(backdrop), \(space), dark=\(dark): \(ratio)")
                    }
                }
            }
        }
    }

    /// Status text reaches 4.5 on its own hint fill and on every regular surface (the disabled fill only
    /// ever carries the disabled ink). Every status object carries both words and a mark, and the four
    /// marks differ.
    @Test func chatStatusTextMeetsAAOnItsHintAndAlwaysCarriesAMark() throws {
        let marks = ChatTone.allCases.map(\.symbol)
        #expect(!marks.contains("") && Set(marks).count == ChatTone.allCases.count)
        for dark in [false, true] {
            for tone in ChatTone.allCases {
                if let hint = tone.hintHex(dark: dark) {
                    let value = AccentTheme.contrast(tone.textHex(dark: dark), hint)
                    #expect(value >= 4.5, "\(tone) on its hint, dark=\(dark): \(value)")
                    let fill = try #require(tone.hint(dark: dark))
                    #expect(abs(try contrast(tone.text(dark: dark), fill) - value) < 0.01, "\(tone) dark=\(dark)")
                } else {
                    #expect(tone == .pending, "only the pending tone has no hint, dark=\(dark)")
                }
                for surface in ChatPalette.Surface.allCases where surface != .disabled {
                    let value = AccentTheme.contrast(tone.textHex(dark: dark), ChatPalette.hex(surface, dark: dark))
                    #expect(value >= 4.5, "\(tone) on \(surface), dark=\(dark): \(value)")
                }
            }
            // The inverted words on a primary control clear 4.5 too.
            let control = try contrast(ChatPalette.inverse(dark), ChatPalette.control(dark))
            #expect(control >= 4.5, "inverse on control, dark=\(dark): \(control)")
        }
        for tone in ChatTone.allCases {
            let status = ChatStatus(tone, "已送达")
            #expect(status.text == "已送达")
            #expect(status.symbol == tone.symbol && !status.symbol.isEmpty)
        }
    }

    /// The focus ring clears every regular surface by 3. With "reduce transparency" on, the sidebar falls
    /// back to the mock-up's solid color, fully opaque.
    @Test func chatFocusRingClearsEverySurfaceAndReduceTransparencyGoesSolid() throws {
        #expect(ChatPalette.SidebarFill.resolve(reduceTransparency: true) == .solid)
        #expect(ChatPalette.SidebarFill.resolve(reduceTransparency: false) == .translucent)
        for dark in [false, true] {
            for surface in ChatPalette.Surface.allCases {
                let value = try contrast(ChatPalette.focus(dark), ChatPalette.surface(surface, dark: dark))
                #expect(value >= 3, "focus on \(surface), dark=\(dark): \(value)")
            }
            let solid = try #require(NSColor(ChatPalette.sidebar(dark, fill: .solid)).usingColorSpace(.sRGB))
            let translucent = try #require(NSColor(ChatPalette.sidebar(dark, fill: .translucent)).usingColorSpace(.sRGB))
            #expect(solid.alphaComponent == 1, "dark=\(dark)")
            #expect(translucent.alphaComponent < 1 && translucent.alphaComponent > 0, "dark=\(dark)")
            // The same color, only the alpha differs.
            #expect(abs(solid.redComponent - translucent.redComponent) < 0.001
                    && abs(solid.greenComponent - translucent.greenComponent) < 0.001
                    && abs(solid.blueComponent - translucent.blueComponent) < 0.001, "dark=\(dark)")
        }
    }

    /// A staff member's default avatar comes from a stable hash of the id's UTF-8 bytes: a rename, a new
    /// order or a relaunch gives the same pair for the same id.
    @Test func staffAvatarFollowsTheIDNotTheNameOrTheOrder() {
        var bots = (0..<12).map { (id: "bot-\($0)", name: "员工\($0)") }
        let before = Dictionary(uniqueKeysWithValues: bots.map { ($0.id, AvatarStyle.staff(id: $0.id)) })
        bots.shuffle()
        for index in bots.indices { bots[index].name = "改名\(index)" }
        for bot in bots { #expect(AvatarStyle.staff(id: bot.id) == before[bot.id], "\(bot.id)") }
        // Pinned results for a few ids (FNV-1a 32-bit, computed again outside Swift): a changed hash
        // shows up here.
        #expect(StableHash.fnv1a32("bot-1") == 0xCA21B948)
        #expect(StableHash.fnv1a32("工程师") == 0xC2C8C25B)
        #expect(AvatarStyle.staff(id: "bot-1") == AvatarStyle(shape: .circle, fill: AvatarStyle.Tint.lagoon.hex, eyes: 0xFFFFFF))
        #expect(AvatarStyle.staff(id: "worker-7") == AvatarStyle(shape: .tilt, fill: AvatarStyle.Tint.violet.hex, eyes: 0xFFFFFF))
        #expect(AvatarStyle.staff(id: "b0e4a1c2-3d5f-4a6b-8c9d-0e1f2a3b4c5d")
                == AvatarStyle(shape: .gem, fill: AvatarStyle.Tint.jade.hex, eyes: 0xFFFFFF))
        #expect(AvatarStyle.staff(id: "工程师") == AvatarStyle(shape: .arch, fill: AvatarStyle.Tint.iris.hex, eyes: 0xFFFFFF))
        // The hash spreads: 60 ids cover all six outlines and all twelve tints, and none takes the
        // supervisor's rounded square.
        let styles = (0..<60).map { AvatarStyle.staff(id: "bot-\($0)") }
        #expect(Set(styles.map(\.shape)) == Set(AvatarShape.staff))
        #expect(Set(styles.map(\.fill)) == Set(AvatarStyle.Tint.allCases.map(\.hex)))
        #expect(!styles.contains { $0.shape == .rounded })
        // Every listed outline sits in the 36-point grid, near its center, and differs from the others; a
        // turned outline and the eyes turn about the grid's center and stay on the face. In a frame that
        // is not square the outline stays square, scaled by the short side, grid center on frame center.
        let box = CGRect(x: 0, y: 0, width: 36, height: 36)
        var signatures: [String: [AvatarShape]] = [:]
        for shape in AvatarShape.allCases {
            let bounds = shape.path(in: box).cgPath.boundingBoxOfPath
            // Where the outline sits in the grid: how far the grid's center lies from the bounding box,
            // carried over to any frame.
            let offset = CGPoint(x: bounds.midX - box.midX, y: bounds.midY - box.midY)
            func placed(in frame: CGRect) -> (box: CGRect, scale: CGFloat) {
                (shape.path(in: frame).cgPath.boundingBoxOfPath, min(frame.width, frame.height) / 36)
            }
            #expect(bounds.minX >= 0.5 && bounds.minY >= 0.5 && bounds.maxX <= 35.5 && bounds.maxY <= 35.5, "\(shape): \(bounds)")
            #expect(bounds.width >= 30 && bounds.height >= 30, "\(shape): \(bounds)")
            #expect(abs(offset.x) < 1 && abs(offset.y) < 1, "\(shape): \(bounds)")
            let eyes = shape.eyesPath(in: box).cgPath.boundingBoxOfPath
            #expect(box.contains(eyes), "\(shape) eyes: \(eyes)")
            #expect(abs(eyes.midX - 18) < 0.8 && abs(eyes.midY - 16) < 0.8, "\(shape) eyes: \(eyes)")
            // Wide, tall, small and off-center frames.
            for frame in [CGRect(x: 10, y: 20, width: 100, height: 36), CGRect(x: 0, y: 0, width: 36, height: 72),
                          CGRect(x: 0, y: 0, width: 20, height: 20), CGRect(x: -3, y: 5, width: 54, height: 18)] {
                let (fitted, scale) = placed(in: frame)
                #expect(abs(fitted.midX - (frame.midX + offset.x * scale)) < 0.01, "\(shape) in \(frame): \(fitted)")
                #expect(abs(fitted.midY - (frame.midY + offset.y * scale)) < 0.01, "\(shape) in \(frame): \(fitted)")
                #expect(abs(fitted.width - bounds.width * scale) < 0.01, "\(shape) in \(frame): \(fitted)")
                #expect(abs(fitted.height - bounds.height * scale) < 0.01, "\(shape) in \(frame): \(fitted)")
            }
            signatures[Self.signature(shape.path(in: box)), default: []].append(shape)
        }
        for (signature, shapes) in signatures { #expect(shapes.count == 1, "\(shapes) 画出来一样：\(signature)") }
        // The eyes clear their own fill by 3: the supervisor's two appearances, the six staff tints.
        for dark in [false, true] {
            let lead = AvatarStyle.lead(dark: dark)
            #expect(AccentTheme.contrast(lead.eyes, lead.fill) >= 3, "dark=\(dark)")
        }
        for tint in AvatarStyle.Tint.allCases {
            #expect(AccentTheme.contrast(0xFFFFFF, tint.hex) >= 3, "\(tint)")
        }
    }

    /// An avatar value the window does not know always falls back to the local neutral eyes — an address,
    /// a path or an old default alike — and nothing external is read. A supervisor is always neutral,
    /// inverted in the dark appearance.
    @Test func unknownAvatarValuesFallBackToLocalEyes() throws {
        let unknown = ["https://cdn.example.invalid/face.png", "file:///Users/example/face.png", "/tmp/face.png",
                       "data:image/png;base64,AAAA", "主", "S", "fixture", "Circle", "circle ", ""]
        for value in unknown {
            let style = BotAvatarStyle.resolve(id: "bot-1", type: "worker", avatar: value, dark: false)
            #expect(style == .fallback, "avatar=\(value)")
            #expect(style.shape == .circle && style.fill == AvatarStyle.Tint.slate.hex && style.eyes == 0xFFFFFF)
        }
        // Only the known default is picked by id; the other staff types behave the same.
        for type in ["worker", "reviewer"] {
            let picked = BotAvatarStyle.resolve(id: "bot-1", type: type, avatar: "circle", dark: true)
            #expect(picked == AvatarStyle.staff(id: "bot-1"), "\(type)")
        }
        #expect(AvatarStyle.lead(dark: false) == AvatarStyle(shape: .rounded, fill: 0x232326, eyes: 0xFFFFFF))
        #expect(AvatarStyle.lead(dark: true) == AvatarStyle(shape: .rounded, fill: 0xE4E4E7, eyes: 0x222224))
        for type in ["supervisor", "lead"] {
            for value in ["circle", "主", unknown[0]] {
                for dark in [false, true] {
                    let style = BotAvatarStyle.resolve(id: "bot-1", type: type, avatar: value, dark: dark)
                    #expect(style == AvatarStyle.lead(dark: dark), "\(type) \(value) dark=\(dark)")
                }
            }
        }
        // The avatar code loads no image, builds no address and reads no file.
        let brand = try Self.shellSource("Brand.swift")
        let avatar = String(brand[brand.range(of: "enum StableHash")!.lowerBound...])
        for token in ["NSImage", "Image(", "AsyncImage", "URL", "Data(", "contentsOf", "session"] {
            #expect(!avatar.contains(token), "头像代码里出现 \(token)")
        }
    }

    private static func freshDefaults() -> (UserDefaults, String) {
        let suite = "AnpaiTests.\(UUID().uuidString)"
        return (UserDefaults(suiteName: suite)!, suite)
    }

    private static func shellSource(_ name: String) throws -> String {
        let file = URL(fileURLWithPath: #filePath)          // Tests/AnpaiShellTests/ContrastTests.swift
            .deletingLastPathComponent()                     // Tests/AnpaiShellTests
            .deletingLastPathComponent()                     // Tests
            .deletingLastPathComponent()                     // mac
            .appendingPathComponent("Sources/AnpaiShell/\(name)")
        return try String(contentsOf: file, encoding: .utf8)
    }

    /// A color as its sRGB hex, rounded to the nearest 8-bit step.
    private func hex(_ color: Color) throws -> UInt32 {
        let srgb = try #require(NSColor(color).usingColorSpace(.sRGB))
        func channel(_ value: CGFloat) -> UInt32 { UInt32((Double(value) * 255).rounded()) }
        return channel(srgb.redComponent) << 16 | channel(srgb.greenComponent) << 8 | channel(srgb.blueComponent)
    }

    /// A path's points in tenths, so two outlines that draw the same compare equal.
    private static func signature(_ path: Path) -> String {
        var out: [String] = []
        func point(_ p: CGPoint) -> String { "\(Int((p.x * 10).rounded())):\(Int((p.y * 10).rounded()))" }
        path.forEach { element in
            switch element {
            case .move(let p): out.append("M" + point(p))
            case .line(let p): out.append("L" + point(p))
            case .quadCurve(let p, let control): out.append("Q" + point(control) + point(p))
            case .curve(let p, let control1, let control2): out.append("C" + point(control1) + point(control2) + point(p))
            case .closeSubpath: out.append("Z")
            }
        }
        return out.joined(separator: " ")
    }

    /// Every surface words are written on: the two grounds, the two fills, and
    /// each ground under a card tint.
    /// The floating layer writes on the card surface: its accent words (the hand-typed model id, the
    /// chosen level), every ink and the error hint all clear 4.5 in both appearances.
    @Test func pickerWordsMeetAAOnTheFloatingLayer() throws {
        for dark in [false, true] {
            let card = ChatPalette.surface(.card, dark: dark)
            #expect(try contrast(ChatPalette.focus(dark), card) >= 4.5, "accent, dark=\(dark)")
            for ink in ChatPalette.Ink.allCases {
                #expect(try contrast(ChatPalette.ink(ink, dark: dark), card) >= 4.5, "\(ink), dark=\(dark)")
            }
            #expect(try contrast(ShellPalette.blockedText(dark), card) >= 4.5, "hint, dark=\(dark)")
        }
    }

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

    @Test func chatBubbleAndRichAuxiliaryFillsMeetAA() throws {
        for dark in [false, true] {
            let reply = try hex(ChatPalette.surface(.replyBubble, dark: dark))
            let user = try hex(ChatPalette.surface(.bubble, dark: dark))
            let paper = try hex(ChatPalette.surface(.paper, dark: dark))
            #expect(reply != user, "replyBubble and user bubble should differ, dark=\(dark)")
            #expect(reply != paper, "replyBubble should lift softly from paper, dark=\(dark)")
            #expect(user != paper, "user bubble should lift from paper, dark=\(dark)")

            let auxFills: [(String, Color)] = [
                ("systemNoticeFill", ChatPalette.systemNoticeFill(dark: dark)),
                ("inlineCodeFill", ChatPalette.inlineCodeFill(dark: dark)),
                ("quoteFill", ChatPalette.quoteFill(dark: dark)),
                ("tableHeaderFill", ChatPalette.tableHeaderFill(dark: dark)),
            ]
            for (name, fill) in auxFills {
                for ink in ChatPalette.Ink.allCases {
                    let ratio = try contrast(ChatPalette.ink(ink, dark: dark), fill)
                    #expect(ratio >= 4.5, "\(ink) on \(name), dark=\(dark): \(ratio)")
                }
            }
        }
    }
}
