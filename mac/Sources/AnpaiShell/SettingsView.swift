import AppKit
import SwiftUI

public struct SettingsView: View {
    let preferences: ShellPreferences
    var chooseFile: () -> URL?
    var pluginSettings: PluginSettingsModel?
    @Environment(\.colorScheme) private var scheme
    @Environment(\.dismiss) private var dismiss
    @State private var imageFailed = false

    public init(preferences: ShellPreferences, chooseFile: @escaping () -> URL? = { SettingsView.chooseWithPanel() }) {
        self.preferences = preferences
        self.chooseFile = chooseFile
        self.pluginSettings = nil
    }

    init(preferences: ShellPreferences, pluginSettings: PluginSettingsModel,
         chooseFile: @escaping () -> URL? = { SettingsView.chooseWithPanel() }) {
        self.preferences = preferences
        self.chooseFile = chooseFile
        self.pluginSettings = pluginSettings
    }

    public var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: Space.l) {
            HStack {
                Text("设置").font(.system(size: 15, weight: .semibold))
                Spacer()
                SmallIconButton("xmark", help: "关闭") { dismiss() }
            }

            VStack(alignment: .leading, spacing: Space.s) {
                Text("主题色").font(.system(size: 13, weight: .semibold))
                HStack(spacing: Space.m) {
                    ForEach(AccentTheme.allCases, id: \.self) { accent in
                        Button {
                            preferences.accent = accent
                        } label: {
                            VStack(spacing: Space.xs) {
                                Circle()
                                    .fill(accent.colors(dark: dark).accent)
                                    .frame(width: Metrics.control, height: Metrics.control)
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

            VStack(alignment: .leading, spacing: Space.s) {
                Text("Logo").font(.system(size: 13, weight: .semibold))
                HStack(spacing: Space.m) {
                    ForEach([LogoPreference.a4, .an, .dot], id: \.self) { logo in
                        Button { preferences.logo = logo } label: {
                            BrandLogo(preference: logo, customPath: preferences.customLogoPath,
                                      accent: preferences.accent.colors(dark: dark).accent,
                                      ink: preferences.accent.colors(dark: dark).ink, size: Metrics.control)
                                .overlay {
                                    BrandLogo.shape(Metrics.control + Space.xs)
                                        .stroke(preferences.logo == logo ? ShellPalette.text(dark) : .clear, lineWidth: 2)
                                        .padding(-Space.xxs)
                                }
                        }
                        .buttonStyle(.plain)
                        .accessibilityLabel(logo == .a4 ? "A4" : logo == .an ? "安" : "圆点")
                    }
                    if preferences.logo == .custom, preferences.customLogoPath != nil {
                        BrandLogo(preference: .custom, customPath: preferences.customLogoPath,
                                  accent: preferences.accent.colors(dark: dark).accent,
                                  ink: preferences.accent.colors(dark: dark).ink, size: Metrics.control)
                    }
                    SmallIconButton("square.and.arrow.up", help: "上传图片") { chooseImage() }
                        .accessibilityIdentifier("upload-logo")
                }
                if imageFailed {
                    Text("图片读取失败").font(.system(size: 12)).foregroundStyle(ShellPalette.blocked)
                }
            }

            VStack(alignment: .leading, spacing: Space.s) {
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

            if let pluginSettings {
                Divider()
                PluginSettingsView(model: pluginSettings)
                    .task { await pluginSettings.observeWhileOpen() }
            }
        }
        .padding(Space.l)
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
