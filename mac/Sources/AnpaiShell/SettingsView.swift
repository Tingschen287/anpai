import AppKit
import SwiftUI

public struct SettingsView: View {
    let preferences: ShellPreferences
    var chooseFile: () -> URL?
    @Environment(\.colorScheme) private var scheme
    @Environment(\.dismiss) private var dismiss
    @State private var imageFailed = false

    public init(preferences: ShellPreferences, chooseFile: @escaping () -> URL? = { SettingsView.chooseWithPanel() }) {
        self.preferences = preferences
        self.chooseFile = chooseFile
    }

    public var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: 24) {
            HStack {
                Text("设置").font(.system(size: 17, weight: .semibold))
                Spacer()
                SmallIconButton("xmark", help: "关闭") { dismiss() }
            }

            VStack(alignment: .leading, spacing: 12) {
                Text("主题色").font(.system(size: 13, weight: .semibold))
                HStack(spacing: 16) {
                    ForEach(AccentTheme.allCases, id: \.self) { accent in
                        Button {
                            preferences.accent = accent
                        } label: {
                            VStack(spacing: 6) {
                                Circle()
                                    .fill(accent.colors(dark: dark).accent)
                                    .frame(width: 34, height: 34)
                                    .overlay(Circle().stroke(ShellPalette.line(dark)))
                                    .overlay {
                                        if preferences.accent == accent {
                                            Image(systemName: "checkmark")
                                                .font(.system(size: 13, weight: .bold))
                                                .foregroundStyle(accent.colors(dark: dark).ink)
                                        }
                                    }
                                Text(accent.title).font(.system(size: 12))
                            }
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel(accent.title)
                    }
                }
            }

            VStack(alignment: .leading, spacing: 12) {
                Text("Logo").font(.system(size: 13, weight: .semibold))
                HStack(spacing: 14) {
                    ForEach([LogoPreference.a4, .an, .dot], id: \.self) { logo in
                        Button { preferences.logo = logo } label: {
                            BrandLogo(preference: logo, customPath: preferences.customLogoPath,
                                      accent: preferences.accent.colors(dark: dark).accent,
                                      ink: preferences.accent.colors(dark: dark).ink)
                                .overlay {
                                    RoundedRectangle(cornerRadius: 11)
                                        .stroke(preferences.logo == logo ? ShellPalette.text(dark) : .clear, lineWidth: 2)
                                        .padding(-4)
                                }
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel(logo == .a4 ? "A4" : logo == .an ? "安" : "圆点")
                    }
                    if preferences.logo == .custom, preferences.customLogoPath != nil {
                        BrandLogo(preference: .custom, customPath: preferences.customLogoPath,
                                  accent: preferences.accent.colors(dark: dark).accent,
                                  ink: preferences.accent.colors(dark: dark).ink)
                    }
                    SmallIconButton("square.and.arrow.up", help: "上传图片") { chooseImage() }
                        .accessibilityIdentifier("upload-logo")
                }
                if imageFailed {
                    Text("图片读取失败").font(.system(size: 12)).foregroundStyle(ShellPalette.blocked)
                }
            }

            VStack(alignment: .leading, spacing: 12) {
                Text("外观").font(.system(size: 13, weight: .semibold))
                Picker("外观", selection: Binding(
                    get: { preferences.appearance },
                    set: { preferences.appearance = $0 }
                )) {
                    Text("浅色").tag(AppearancePreference.light)
                    Text("深色").tag(AppearancePreference.dark)
                }
                .pickerStyle(.segmented)
                .labelsHidden()
                .frame(width: 240)
            }
        }
        .padding(24)
        .frame(width: 520)
        .background(ShellPalette.background(dark))
        .foregroundStyle(ShellPalette.text(dark))
    }

    private func chooseImage() {
        guard let url = chooseFile() else { return }
        do {
            try preferences.importLogo(from: url)
            imageFailed = false
        } catch {
            imageFailed = true
        }
    }

    public static func chooseWithPanel() -> URL? {
        let panel = NSOpenPanel()
        panel.allowedContentTypes = [.image]
        panel.allowsMultipleSelection = false
        panel.canChooseDirectories = false
        guard panel.runModal() == .OK else { return nil }
        return panel.url
    }
}
