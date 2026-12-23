import SwiftUI

public struct BrandLogo: View {
    let preference: LogoPreference
    let customPath: String?
    let accent: Color
    let ink: Color
    let size: CGFloat

    public init(preference: LogoPreference, customPath: String?, accent: Color, ink: Color, size: CGFloat = Metrics.logo) {
        self.preference = preference
        self.customPath = customPath
        self.accent = accent
        self.ink = ink
        self.size = size
    }

    /// A rounded square in the app icon's proportion.
    static func shape(_ size: CGFloat) -> RoundedRectangle {
        RoundedRectangle(cornerRadius: size * 0.27, style: .continuous)
    }

    public var body: some View {
        ZStack {
            Self.shape(size).fill(accent)
            content
        }
        .frame(width: size, height: size)
        .clipShape(Self.shape(size))
        .accessibilityLabel("安排")
    }

    @ViewBuilder private var content: some View {
        switch preference {
        case .a4:
            A4Mark(ink: ink, size: size * 0.68)
        case .an:
            Text("安").font(.system(size: size * 0.52, weight: .bold)).foregroundStyle(ink)
        case .dot:
            Circle().fill(ink).frame(width: size * 0.46, height: size * 0.46)
        case .custom:
            if let customPath, let image = NSImage(contentsOfFile: customPath) {
                Image(nsImage: image).resizable().scaledToFill()
            } else {
                A4Mark(ink: ink, size: size * 0.68)
            }
        }
    }
}

private struct A4Mark: View {
    let ink: Color
    let size: CGFloat

    var body: some View {
        Canvas { context, size in
            func point(_ x: CGFloat, _ y: CGFloat) -> CGPoint {
                CGPoint(x: x / 48 * size.width, y: y / 48 * size.height)
            }
            var left = Path()
            left.move(to: point(11.5, 8))
            left.addLine(to: point(17, 8))
            left.addLine(to: point(14, 40))
            left.addLine(to: point(5, 40))
            left.closeSubpath()
            context.fill(left, with: .color(ink))
            context.fill(Path(CGRect(x: size.width * 13 / 48, y: size.height * 29 / 48,
                                     width: size.width * 5 / 48, height: size.height * 6 / 48)), with: .color(ink))
            var right = Path()
            right.move(to: point(20, 8))
            right.addLine(to: point(27, 8))
            right.addCurve(to: point(27, 40), control1: point(43, 8), control2: point(43, 40))
            right.addLine(to: point(20, 40))
            right.closeSubpath()
            context.fill(right, with: .color(ink))
            context.blendMode = .destinationOut
            context.fill(Path(CGRect(x: size.width * 24 / 48, y: size.height * 29 / 48,
                                     width: size.width * 6 / 48, height: size.height * 6 / 48)), with: .color(.black))
        }
        .compositingGroup()
        .frame(width: size, height: size)
    }
}

/// A stable hash: FNV-1a over the UTF-8 bytes, the same on every launch. `hashValue` is seeded per
/// process and would hand a bot a new face each time.
enum StableHash {
    static func fnv1a32(_ text: String) -> UInt32 {
        var hash: UInt32 = 0x811C_9DC5
        for byte in text.utf8 {
            hash ^= UInt32(byte)
            hash = hash &* 0x0100_0193
        }
        return hash
    }
}

/// An avatar's outline, drawn on a 36-point design grid. The outlines come from the merged mock-up.
public enum AvatarShape: String, CaseIterable, Sendable, Equatable {
    /// The supervisor's rounded square.
    case rounded
    case circle, arch, bloom, tilt, gem, squircle

    /// What a staff avatar may take: everything but the supervisor's `rounded`, so a supervisor and a
    /// staff member still differ by outline alone.
    public static let staff: [AvatarShape] = [.circle, .arch, .bloom, .tilt, .gem, .squircle]

    /// How far the eyes turn with the outline, in degrees.
    public var eyeTurn: Double {
        switch self {
        case .rounded, .arch, .squircle: 0
        case .circle: -18
        case .tilt: 10
        case .bloom: 12
        case .gem: -8
        }
    }

    /// How far the outline itself turns. Only the tilted square does.
    private var outlineTurn: Double { self == .tilt ? 12 : 0 }

    /// The outline fitted into `frame`, centered and kept square.
    public func path(in frame: CGRect) -> Path { fitted(outline, into: frame) }

    /// The two eyes: short upright strokes, turned with the outline.
    public func eyesPath(in frame: CGRect) -> Path { fitted(eyes, into: frame) }

    private func fitted(_ design: Path, into frame: CGRect) -> Path {
        let scale = min(frame.width, frame.height) / 36
        let move = CGAffineTransform(translationX: frame.midX - 18 * scale, y: frame.midY - 18 * scale)
        return design.applying(CGAffineTransform(scaleX: scale, y: scale).concatenating(move))
    }

    /// Turns a design-grid path by `degrees` about the grid's center.
    private static func turned(_ degrees: Double, _ path: Path) -> Path {
        path.applying(CGAffineTransform(translationX: -18, y: -18)
            .concatenating(CGAffineTransform(rotationAngle: degrees * .pi / 180))
            .concatenating(CGAffineTransform(translationX: 18, y: 18)))
    }

    private var outline: Path {
        var path = Path()
        switch self {
        case .rounded:
            path = Path(roundedRect: CGRect(x: 1, y: 1, width: 34, height: 34), cornerRadius: 11)
        case .circle:
            path = Path(ellipseIn: CGRect(x: 1, y: 1, width: 34, height: 34))
        case .arch:
            path.move(to: CGPoint(x: 2, y: 22))
            path.addQuadCurve(to: CGPoint(x: 17, y: 2), control: CGPoint(x: 2, y: 4))
            path.addQuadCurve(to: CGPoint(x: 35, y: 22), control: CGPoint(x: 32, y: 0))
            path.addQuadCurve(to: CGPoint(x: 25, y: 34), control: CGPoint(x: 36, y: 34))
            path.addLine(to: CGPoint(x: 11, y: 34))
            path.addQuadCurve(to: CGPoint(x: 2, y: 22), control: CGPoint(x: 1, y: 34))
            path.closeSubpath()
        case .bloom:
            path.move(to: CGPoint(x: 18, y: 1))
            path.addQuadCurve(to: CGPoint(x: 26, y: 6), control: CGPoint(x: 24, y: 1))
            path.addQuadCurve(to: CGPoint(x: 34, y: 12), control: CGPoint(x: 33, y: 5))
            path.addQuadCurve(to: CGPoint(x: 33, y: 21), control: CGPoint(x: 37, y: 16))
            path.addQuadCurve(to: CGPoint(x: 29, y: 30), control: CGPoint(x: 36, y: 28))
            path.addQuadCurve(to: CGPoint(x: 18, y: 33), control: CGPoint(x: 24, y: 36))
            path.addQuadCurve(to: CGPoint(x: 7, y: 31), control: CGPoint(x: 11, y: 37))
            path.addQuadCurve(to: CGPoint(x: 3, y: 22), control: CGPoint(x: 0, y: 29))
            path.addQuadCurve(to: CGPoint(x: 3, y: 12), control: CGPoint(x: -1, y: 16))
            path.addQuadCurve(to: CGPoint(x: 10, y: 6), control: CGPoint(x: 4, y: 5))
            path.addQuadCurve(to: CGPoint(x: 18, y: 1), control: CGPoint(x: 12, y: 1))
            path.closeSubpath()
        case .tilt:
            path = Self.turned(outlineTurn, Path(roundedRect: CGRect(x: 2, y: 2, width: 32, height: 32), cornerRadius: 12))
        case .gem:
            path.move(to: CGPoint(x: 7, y: 5))
            path.addQuadCurve(to: CGPoint(x: 25, y: 4), control: CGPoint(x: 13, y: -1))
            path.addLine(to: CGPoint(x: 33, y: 12))
            path.addQuadCurve(to: CGPoint(x: 32, y: 25), control: CGPoint(x: 37, y: 17))
            path.addLine(to: CGPoint(x: 24, y: 33))
            path.addQuadCurve(to: CGPoint(x: 10, y: 32), control: CGPoint(x: 18, y: 37))
            path.addLine(to: CGPoint(x: 3, y: 24))
            path.addQuadCurve(to: CGPoint(x: 4, y: 11), control: CGPoint(x: -1, y: 18))
            path.closeSubpath()
        case .squircle:
            path = RoundedRectangle(cornerRadius: 14, style: .continuous).path(in: CGRect(x: 1, y: 1, width: 34, height: 34))
        }
        return path
    }

    /// The eyes on the design grid, turned with the outline. Three points wide, round caps.
    private var eyes: Path {
        var eyes = Path()
        for x in [14.0, 22.0] {
            eyes.move(to: CGPoint(x: x, y: 14))
            eyes.addLine(to: CGPoint(x: x, y: 18))
        }
        return Self.turned(eyeTurn, eyes)
    }
}

/// How one avatar looks: which outline, what fills it, what color the eyes are. Plain numbers, so it
/// compares and travels.
public struct AvatarStyle: Equatable, Sendable {
    public let shape: AvatarShape
    public let fill: UInt32
    public let eyes: UInt32

    public init(shape: AvatarShape, fill: UInt32, eyes: UInt32) {
        self.shape = shape
        self.fill = fill
        self.eyes = eyes
    }

    /// The staff palette: a fixed list, and the only place these colors appear.
    /// Every fill clears white eyes by at least 3:1 in both appearances.
    public enum Tint: String, CaseIterable, Sendable, Equatable {
        case violet, jade, clay, cobalt, slate, plum
        case emerald, coral
        case lagoon = "teal"
        case amber, rose
        case iris = "indigo"

        public var hex: UInt32 {
            switch self {
            case .violet: 0x7256C8
            case .jade: 0x198675
            case .clay: 0xBB6347
            case .cobalt: 0x4575CE
            case .slate: 0x707480
            case .plum: 0xA55783
            case .emerald: 0x1C9D63
            case .coral: 0xD45546
            case .lagoon: 0x0F8B99
            case .amber: 0xBD7216
            case .rose: 0xC7447B
            case .iris: 0x4C52C8
            }
        }
    }

    static let white: UInt32 = 0xFFFFFF

    /// The supervisor: a neutral rounded square, the same for every id. Dark fill with white eyes in
    /// the light appearance, the reverse in the dark one.
    public static func lead(dark: Bool) -> AvatarStyle {
        AvatarStyle(shape: .rounded, fill: dark ? 0xE4E4E7 : 0x232326, eyes: dark ? 0x222224 : white)
    }

    /// A staff member's default avatar: the id's UTF-8 bytes hash to one outline and one tint from the
    /// lists above. A rename, a new order or a relaunch gives the same pair for the same id.
    public static func staff(id: String) -> AvatarStyle {
        let hash = StableHash.fnv1a32(id)
        let shapes = AvatarShape.staff
        let tints = Tint.allCases
        let shape = shapes[Int(hash % UInt32(shapes.count))]
        let tint = tints[Int((hash / UInt32(shapes.count)) % UInt32(tints.count))]
        return AvatarStyle(shape: shape, fill: tint.hex, eyes: white)
    }

    /// An avatar value the window does not know: the local neutral eyes, a gray circle. The value is
    /// never read as a path or an address.
    public static let fallback = AvatarStyle(shape: .circle, fill: Tint.slate.hex, eyes: white)
}

/// Which face a bot gets.
public enum BotAvatarStyle {
    /// What the staff editor writes for a new bot: the default, meaning "pick for me".
    public static let defaultAvatar = "circle"
    /// The service's supervisor types (core/store/sqlite.py, SUPERVISOR_TYPES).
    static let supervisorTypes: Set<String> = ["supervisor", "lead"]

    /// Parses an explicit `"<shape>:<tint>"` token against the closed staff whitelists.
    /// Anything outside the closed enums returns nil so unknown text, paths or addresses never load.
    public static func parseExplicit(_ avatar: String) -> (shape: AvatarShape, tint: AvatarStyle.Tint)? {
        let parts = avatar.split(separator: ":", omittingEmptySubsequences: false)
        guard parts.count == 2,
              let shape = AvatarShape(rawValue: String(parts[0])),
              AvatarShape.staff.contains(shape),
              let tint = AvatarStyle.Tint(rawValue: String(parts[1])) else { return nil }
        return (shape, tint)
    }

    /// Formats a staff outline and tint into its canonical safe token.
    public static func token(shape: AvatarShape, tint: AvatarStyle.Tint) -> String {
        "\(shape.rawValue):\(tint.rawValue)"
    }

    /// A supervisor is always neutral. A staff member with the default value is picked by id; an
    /// explicit `"<shape>:<tint>"` token picks that whitelisted pair; any other value — the old 「主」
    /// and 「S」, an address, a path — falls back to the local eyes.
    public static func resolve(id: String, type: String, avatar: String, dark: Bool) -> AvatarStyle {
        if supervisorTypes.contains(type) { return .lead(dark: dark) }
        if avatar == defaultAvatar { return .staff(id: id) }
        if let pair = parseExplicit(avatar) {
            return AvatarStyle(shape: pair.shape, fill: pair.tint.hex, eyes: AvatarStyle.white)
        }
        return .fallback
    }
}

/// The face drawn from an `AvatarStyle`: the outline filled, the eyes stroked. Nothing here loads.
struct AvatarFace: View {
    let style: AvatarStyle

    var body: some View {
        Canvas { context, size in
            let frame = CGRect(origin: .zero, size: size)
            context.fill(style.shape.path(in: frame), with: .color(Color(hex: style.fill)))
            context.stroke(style.shape.eyesPath(in: frame), with: .color(Color(hex: style.eyes)),
                           style: StrokeStyle(lineWidth: min(size.width, size.height) / 36 * 3, lineCap: .round))
        }
    }
}

public struct BotAvatar: View {
    private enum Face {
        case themed(color: Color, ink: Color)
        case styled(AvatarStyle)
    }

    private let size: CGFloat
    private let face: Face
    private var status: String?
    private var statusAlignment: Alignment
    private var statusMuted: Bool
    private var ringColor: Color?
    @Environment(\.colorScheme) private var scheme
    @Environment(\.chatRowFill) private var rowFill

    /// The themed rounded square the other pages still show. The chat list moves to `init(style:)` in
    /// unit 2.
    public init(size: CGFloat = 36, color: Color = Color(hex: 0x8B5CF6), ink: Color = .white, status: String? = nil) {
        self.size = size
        self.face = .themed(color: color, ink: ink)
        self.status = status
        self.statusAlignment = .bottomTrailing
        self.statusMuted = false
    }

    /// The chat list's avatar: outline and tint fixed per bot, the supervisor neutral.
    public init(style: AvatarStyle, size: CGFloat = Metrics.chatAvatar, status: String? = nil,
                statusAlignment: Alignment = .bottomTrailing, statusMuted: Bool = false, ringColor: Color? = nil) {
        self.size = size
        self.face = .styled(style)
        self.status = status
        self.statusAlignment = statusAlignment
        self.statusMuted = statusMuted
        self.ringColor = ringColor
    }

    public var body: some View {
        ZStack {
            switch face {
            case .themed(let color, let ink):
                RoundedRectangle(cornerRadius: size * 0.3, style: .continuous).fill(color)
                HStack(spacing: size * 0.13) {
                    Capsule().fill(ink).frame(width: size * 0.09, height: size * 0.18)
                    Capsule().fill(ink).frame(width: size * 0.09, height: size * 0.18)
                }
                .offset(y: -size * 0.05)
            case .styled(let style):
                AvatarFace(style: style)
            }
        }
        .frame(width: size, height: size)
        .overlay(alignment: statusAlignment) {
            let stroke = rowFill ?? ringColor ?? ShellPalette.sidebar(scheme == .dark)
            let dotSize: CGFloat = statusAlignment == .topLeading ? 10 : 11
            ZStack {
                if let status {
                    Circle()
                        .fill(StatusColor.color(status))
                        .saturation(statusMuted ? 0.25 : 1)
                        .opacity(statusMuted ? 0.5 : 1)
                        .frame(width: dotSize, height: dotSize)
                        .overlay(Circle().strokeBorder(stroke, lineWidth: 2))
                        .animation(Motion.animation(.micro), value: status)
                        .animation(Motion.animation(.micro), value: statusMuted)
                        .transition(Motion.popover)
                }
            }
            .animation(Motion.animation(.micro), value: stroke)
            .motionPresence(status != nil, tier: .quick)
        }
    }
}

public enum StatusColor {
    public static func color(_ status: String) -> Color {
        switch status {
        case "running": ShellPalette.running
        case "ready", "rework", "submitted", "unknown": ShellPalette.waiting
        case "blocked", "failed": ShellPalette.blocked
        default: ShellPalette.soft(false)
        }
    }
}

/// Model provider brands drawn locally with vector paths (zero external assets).
public enum ModelBrand: String, CaseIterable, Sendable, Equatable {
    case openai, deepseek, minimax, kimi, glm, grok, claude

    /// Strips a leading provider prefix such as `jwipc/`, `opencode/`, `opencode-go/`, `kimi-code/`.
    public static func stripProviderPrefix(_ raw: String) -> String {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard let slash = trimmed.firstIndex(of: "/") else { return trimmed }
        let tail = trimmed[trimmed.index(after: slash)...]
        return tail.isEmpty ? trimmed : String(tail)
    }

    /// Identifies the model family from its model id, falling back to the CLI id only for bare aliases.
    public static func detect(model: String, cli: String = "") -> ModelBrand? {
        let raw = model.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        let base = stripProviderPrefix(raw)
        let tool = cli.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()

        if base.contains("deepseek") || raw.contains("deepseek") { return .deepseek }
        if base.contains("minimax") || raw.contains("minimax") { return .minimax }
        if base.contains("kimi") || base.hasPrefix("k2") || base.hasPrefix("k3")
            || raw.hasPrefix("kimi-code/") || raw.contains("moonshot") { return .kimi }
        if base.contains("glm") || raw.contains("zhipu") || raw.contains("chatglm") { return .glm }
        if base.contains("grok") || raw.hasPrefix("xai/") { return .grok }
        if base.contains("claude") || base.hasPrefix("sonnet") || base.hasPrefix("opus")
            || base.hasPrefix("haiku") { return .claude }
        if base.hasPrefix("gpt") || base.hasPrefix("o1") || base.hasPrefix("o3")
            || base.hasPrefix("o4") || base.contains("codex") || raw.hasPrefix("openai/") {
            return .openai
        }

        switch tool {
        case "claude-code", "claude": return .claude
        case "codex": return .openai
        case "kimi-acp", "kimi": return .kimi
        case "grok": return .grok
        default: return nil
        }
    }

    /// Subtle harmonious vector tint on light and dark sidebars.
    public func hex(dark: Bool) -> UInt32 {
        switch (self, dark) {
        case (.openai, false): 0x202024
        case (.openai, true): 0xE2E2E6
        case (.deepseek, false): 0x3D5FE0
        case (.deepseek, true): 0x829FFF
        case (.minimax, false): 0xD94B5C
        case (.minimax, true): 0xF28492
        case (.kimi, false): 0x2D3142
        case (.kimi, true): 0xD5D8E4
        case (.glm, false): 0x3564D4
        case (.glm, true): 0x7EA4FF
        case (.grok, false): 0x232326
        case (.grok, true): 0xE4E4E7
        case (.claude, false): 0xC46546
        case (.claude, true): 0xE69377
        }
    }

    /// Hand-drawn vector path on a 16x16 coordinate grid, fitted to `frame`.
    public func path(in frame: CGRect) -> Path {
        let scale = min(frame.width, frame.height) / 16
        let move = CGAffineTransform(translationX: frame.midX - 8 * scale, y: frame.midY - 8 * scale)
        let transform = CGAffineTransform(scaleX: scale, y: scale).concatenating(move)
        return designPath.applying(transform)
    }

    public var isFilled: Bool {
        switch self {
        case .deepseek, .minimax, .kimi, .glm: true
        case .openai, .grok, .claude: false
        }
    }

    private var designPath: Path {
        var p = Path()
        switch self {
        case .openai:
            // Six-petal hexagonal knot: six evenly rotated rounded petals around a hollow core.
            let center = CGPoint(x: 8, y: 8)
            for step in 0..<6 {
                let angle = Double(step) * (.pi / 3)
                var petal = Path()
                petal.move(to: CGPoint(x: 8, y: 5.2))
                petal.addCurve(to: CGPoint(x: 11.4, y: 3.3),
                               control1: CGPoint(x: 8.6, y: 2.2),
                               control2: CGPoint(x: 10.6, y: 1.9))
                petal.addCurve(to: CGPoint(x: 10.6, y: 8.0),
                               control1: CGPoint(x: 13.0, y: 4.5),
                               control2: CGPoint(x: 12.6, y: 7.0))
                let rotated = petal.applying(
                    CGAffineTransform(translationX: -center.x, y: -center.y)
                        .concatenating(CGAffineTransform(rotationAngle: angle))
                        .concatenating(CGAffineTransform(translationX: center.x, y: center.y))
                )
                p.addPath(rotated)
            }
        case .deepseek:
            // Stylized whale silhouette facing left with a sweeping forked tail on the right.
            p.move(to: CGPoint(x: 2.0, y: 9.2))
            p.addCurve(to: CGPoint(x: 7.4, y: 3.6),
                       control1: CGPoint(x: 2.0, y: 5.4),
                       control2: CGPoint(x: 4.4, y: 3.6))
            p.addCurve(to: CGPoint(x: 11.4, y: 7.4),
                       control1: CGPoint(x: 9.6, y: 3.6),
                       control2: CGPoint(x: 10.7, y: 5.5))
            p.addQuadCurve(to: CGPoint(x: 14.3, y: 4.5), control: CGPoint(x: 12.7, y: 6.4))
            p.addQuadCurve(to: CGPoint(x: 13.0, y: 8.4), control: CGPoint(x: 14.6, y: 6.8))
            p.addQuadCurve(to: CGPoint(x: 14.4, y: 11.4), control: CGPoint(x: 14.5, y: 9.8))
            p.addQuadCurve(to: CGPoint(x: 11.1, y: 9.8), control: CGPoint(x: 12.4, y: 11.4))
            p.addCurve(to: CGPoint(x: 5.6, y: 12.6),
                       control1: CGPoint(x: 9.8, y: 11.8),
                       control2: CGPoint(x: 7.8, y: 12.6))
            p.addCurve(to: CGPoint(x: 2.0, y: 9.2),
                       control1: CGPoint(x: 3.4, y: 12.6),
                       control2: CGPoint(x: 2.0, y: 11.2))
            p.closeSubpath()
        case .minimax:
            // Five-bar wave M equalizer mark.
            let bars: [(x: CGFloat, y: CGFloat, h: CGFloat)] = [
                (1.8, 5.2, 7.6),
                (4.4, 3.0, 9.8),
                (7.0, 6.0, 6.8),
                (9.6, 3.0, 9.8),
                (12.2, 5.2, 7.6),
            ]
            for bar in bars {
                p.addRoundedRect(in: CGRect(x: bar.x, y: bar.y, width: 1.9, height: bar.h),
                                 cornerSize: CGSize(width: 0.95, height: 0.95))
            }
        case .kimi:
            // Geometric K with Moonshot accent dot in upper right.
            p.addRoundedRect(in: CGRect(x: 2.4, y: 2.4, width: 2.4, height: 11.2),
                             cornerSize: CGSize(width: 1.1, height: 1.1))
            var upper = Path()
            upper.move(to: CGPoint(x: 5.6, y: 8.1))
            upper.addLine(to: CGPoint(x: 10.6, y: 2.6))
            upper.addLine(to: CGPoint(x: 13.0, y: 2.6))
            upper.addLine(to: CGPoint(x: 7.6, y: 8.4))
            upper.closeSubpath()
            p.addPath(upper)
            var lower = Path()
            lower.move(to: CGPoint(x: 6.4, y: 7.7))
            lower.addLine(to: CGPoint(x: 8.5, y: 7.2))
            lower.addLine(to: CGPoint(x: 13.4, y: 13.6))
            lower.addLine(to: CGPoint(x: 10.8, y: 13.6))
            lower.closeSubpath()
            p.addPath(lower)
            p.addEllipse(in: CGRect(x: 11.6, y: 5.2, width: 2.4, height: 2.4))
        case .glm:
            // Crisp geometric Z-prism emblem.
            p.move(to: CGPoint(x: 2.6, y: 2.8))
            p.addLine(to: CGPoint(x: 13.4, y: 2.8))
            p.addLine(to: CGPoint(x: 13.4, y: 5.0))
            p.addLine(to: CGPoint(x: 6.2, y: 11.0))
            p.addLine(to: CGPoint(x: 13.4, y: 11.0))
            p.addLine(to: CGPoint(x: 13.4, y: 13.2))
            p.addLine(to: CGPoint(x: 2.6, y: 13.2))
            p.addLine(to: CGPoint(x: 2.6, y: 11.0))
            p.addLine(to: CGPoint(x: 9.8, y: 5.0))
            p.addLine(to: CGPoint(x: 2.6, y: 5.0))
            p.closeSubpath()
        case .grok:
            // Open ring cut by a bold diagonal slash.
            p.addArc(center: CGPoint(x: 8, y: 8.2), radius: 5.2,
                     startAngle: .degrees(32), endAngle: .degrees(325), clockwise: false)
            p.move(to: CGPoint(x: 3.0, y: 13.2))
            p.addLine(to: CGPoint(x: 13.6, y: 2.4))
        case .claude:
            // Eight-ray starburst sparkle mark.
            let center = CGPoint(x: 8, y: 8)
            for step in 0..<8 {
                let angle = Double(step) * (.pi / 4)
                let radius: CGFloat = step.isMultiple(of: 2) ? 6.0 : 4.7
                p.move(to: center)
                p.addLine(to: CGPoint(x: center.x + cos(angle) * radius,
                                      y: center.y + sin(angle) * radius))
            }
        }
        return p
    }
}

/// Renders a crisp 12-13pt vector model provider mark without loading external resources.
public struct ModelBrandIcon: View {
    public let brand: ModelBrand
    public var size: CGFloat
    @Environment(\.colorScheme) private var scheme

    public init(brand: ModelBrand, size: CGFloat = 12.5) {
        self.brand = brand
        self.size = size
    }

    public var body: some View {
        let color = Color(hex: brand.hex(dark: scheme == .dark))
        Canvas { context, canvasSize in
            let frame = CGRect(origin: .zero, size: canvasSize)
            let path = brand.path(in: frame)
            if brand.isFilled {
                context.fill(path, with: .color(color))
            } else {
                let stroke = max(1.15, min(canvasSize.width, canvasSize.height) / 16 * 1.55)
                context.stroke(path, with: .color(color),
                               style: StrokeStyle(lineWidth: stroke, lineCap: .round, lineJoin: .round))
            }
        }
        .frame(width: size, height: size)
        .accessibilityHidden(true)
    }
}
