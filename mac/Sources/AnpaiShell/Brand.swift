import SwiftUI

public struct BrandLogo: View {
    let preference: LogoPreference
    let customPath: String?
    let accent: Color
    let ink: Color

    public init(preference: LogoPreference, customPath: String?, accent: Color, ink: Color) {
        self.preference = preference
        self.customPath = customPath
        self.accent = accent
        self.ink = ink
    }

    public var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: 11).fill(accent)
            content
        }
        .frame(width: 38, height: 38)
        .clipShape(RoundedRectangle(cornerRadius: 11))
        .accessibilityLabel("安排")
    }

    @ViewBuilder private var content: some View {
        switch preference {
        case .a4:
            A4Mark(ink: ink)
        case .an:
            Text("安").font(.system(size: 20, weight: .bold)).foregroundStyle(ink)
        case .dot:
            Circle().fill(ink).frame(width: 18, height: 18)
        case .custom:
            if let customPath, let image = NSImage(contentsOfFile: customPath) {
                Image(nsImage: image).resizable().scaledToFill()
            } else {
                A4Mark(ink: ink)
            }
        }
    }
}

private struct A4Mark: View {
    let ink: Color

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
        .frame(width: 26, height: 26)
    }
}

public struct BotAvatar: View {
    var size: CGFloat = 36
    var color: Color = Color(hex: 0x8B5CF6)
    var ink: Color = .white
    var status: String?

    public init(size: CGFloat = 36, color: Color = Color(hex: 0x8B5CF6), ink: Color = .white, status: String? = nil) {
        self.size = size
        self.color = color
        self.ink = ink
        self.status = status
    }

    public var body: some View {
        ZStack {
            RoundedRectangle(cornerRadius: size * 0.34).fill(color)
            HStack(spacing: size * 0.13) {
                Capsule().fill(ink).frame(width: size * 0.09, height: size * 0.18)
                Capsule().fill(ink).frame(width: size * 0.09, height: size * 0.18)
            }
            .offset(y: -size * 0.05)
        }
        .frame(width: size, height: size)
        .overlay(alignment: .bottomTrailing) {
            if let status {
                Circle()
                    .fill(StatusColor.color(status))
                    .frame(width: 11, height: 11)
                    .overlay(Circle().stroke(ShellPalette.sidebar(false), lineWidth: 2))
            }
        }
    }
}

public enum StatusColor {
    public static func color(_ status: String) -> Color {
        switch status {
        case "running": ShellPalette.running
        case "ready", "rework", "submitted": ShellPalette.waiting
        case "blocked", "failed": ShellPalette.blocked
        default: ShellPalette.soft(false)
        }
    }
}
