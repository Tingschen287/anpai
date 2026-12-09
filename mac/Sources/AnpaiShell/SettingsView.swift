import AppKit
import SwiftUI

public enum SettingsSection: String, Sendable, Equatable, Hashable {
    case appearance
    case plugins
    case workspace
}

@MainActor @Observable
final class SettingsPresentation {
    var section: SettingsSection?
    private(set) var showsUnsavedCloseAlert = false
    private(set) var closeSaveInFlight = false

    func open(_ target: SettingsSection, state: ShellState) {
        section = target
        state.showsSettings = true
    }

    func setPresented(_ presented: Bool, state: ShellState) {
        state.showsSettings = presented
        if !presented { section = nil }
    }

    func unsavedCloseTitle(_ model: PluginSettingsModel) -> String {
        if model.hasUnsavedPlanChanges { return "定时计划还没保存" }
        let ids = model.dirtyPluginIDs
        if ids.count == 1, let entry = model.entry(ids[0]) {
            return "\(entry.displayName)的改动还没保存"
        }
        return "\(ids.count) 个插件的改动还没保存"
    }

    func requestClose(state: ShellState, model: PluginSettingsModel) {
        guard !closeSaveInFlight else { return }
        if model.hasUnsavedChanges {
            showsUnsavedCloseAlert = true
        } else {
            setPresented(false, state: state)
        }
    }

    func cancelClose() {
        showsUnsavedCloseAlert = false
    }

    func discardAndClose(state: ShellState, model: PluginSettingsModel) {
        guard model.discardUnsavedChanges() else { return }
        showsUnsavedCloseAlert = false
        setPresented(false, state: state)
    }

    func saveAndClose(state: ShellState, model: PluginSettingsModel) async {
        guard !closeSaveInFlight else { return }
        closeSaveInFlight = true
        defer {
            closeSaveInFlight = false
            showsUnsavedCloseAlert = false
        }
        if await model.saveUnsavedChanges() {
            setPresented(false, state: state)
        }
    }
}

public struct SettingsView: View {
    let preferences: ShellPreferences
    var chooseFile: () -> URL?
    var pluginSettings: PluginSettingsModel?
    let initialSection: SettingsSection?
    var onRequestClose: (() -> Void)?
    @Environment(\.colorScheme) private var scheme
    @Environment(\.dismiss) private var dismiss
    @State private var imageFailed = false
    @State private var workspaceSettings: WorkspaceSettingsModel?
    @State private var workspaceWizard: WorkspaceWizardModel?

    public init(preferences: ShellPreferences, initialSection: SettingsSection? = nil,
                chooseFile: @escaping () -> URL? = { SettingsView.chooseWithPanel() }) {
        self.preferences = preferences
        self.chooseFile = chooseFile
        self.pluginSettings = nil
        self.initialSection = initialSection
        onRequestClose = nil
    }

    init(preferences: ShellPreferences, pluginSettings: PluginSettingsModel,
         initialSection: SettingsSection? = nil,
         onRequestClose: (() -> Void)? = nil,
         chooseFile: @escaping () -> URL? = { SettingsView.chooseWithPanel() }) {
        self.preferences = preferences
        self.chooseFile = chooseFile
        self.pluginSettings = pluginSettings
        self.initialSection = initialSection
        self.onRequestClose = onRequestClose
        _workspaceSettings = State(initialValue: WorkspaceSettingsModel.local())
        _workspaceWizard = State(initialValue: WorkspaceWizardModel.local())
    }

    public var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: Space.l) {
            HStack {
                Text("设置").font(.system(size: 15, weight: .semibold))
                Spacer()
                SmallIconButton("xmark", help: "关闭") {
                    if let onRequestClose { onRequestClose() } else { dismiss() }
                }
            }

            if let workspaceSettings, let workspaceWizard {
                ScrollViewReader { proxy in
                    ScrollView {
                        VStack(alignment: .leading, spacing: Space.l) {
                            appearanceSections(dark: dark)
                                .id(SettingsSection.appearance)
                            if let pluginSettings {
                                Divider()
                                PluginSettingsView(model: pluginSettings)
                                    .id(SettingsSection.plugins)
                                    .accessibilityElement(children: .contain)
                                    .accessibilityIdentifier("settings-section-plugins")
                                    .task { await pluginSettings.observeWhileOpen() }
                            }
                            Divider()
                            workspaceSection(workspaceSettings, wizard: workspaceWizard)
                                .id(SettingsSection.workspace)
                        }
                    }
                    .frame(maxHeight: 620)
                    .onAppear {
                        if let section = initialSection { proxy.scrollTo(section, anchor: .top) }
                    }
                    .onChange(of: initialSection) { _, section in
                        if let section { proxy.scrollTo(section, anchor: .top) }
                    }
                }
            } else {
                appearanceSections(dark: dark)
            }
        }
        .padding(Space.l)
        .frame(width: 520)
        .background(ShellPalette.background(dark))
        .foregroundStyle(ShellPalette.text(dark))
    }

    @ViewBuilder
    private func appearanceSections(dark: Bool) -> some View {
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
                Text("图片读取失败").font(.system(size: 12)).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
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
    }

    private func workspaceSection(_ model: WorkspaceSettingsModel, wizard: WorkspaceWizardModel) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                Text("工作空间").font(.system(size: 13, weight: .semibold))
                Spacer()
                if wizard.selection == nil {
                    Button("设置工作空间") { Task { await wizard.presentIfNeeded() } }
                }
                if model.loading {
                    ProgressView().controlSize(.small)
                } else {
                    Button("重新检查") { Task { try? await model.reload() } }
                }
            }
            if let health = model.diagnostics.health {
                VStack(alignment: .leading, spacing: Space.xs) {
                    reportTitle("规约体检", passed: health.passed)
                    ForEach(health.issues.indices, id: \.self) { index in
                        let issue = health.issues[index]
                        Text("\(issue.path) · \(issue.code)").textSelection(.enabled)
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("workspace-health")
            } else if model.healthFailed {
                Text("无法读取规约体检").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
            } else if wizard.selection?.mode == .disabled {
                Text("规约未启用").foregroundStyle(ShellPalette.soft(scheme == .dark))
            }
            if let distribution = model.diagnostics.distribution {
                VStack(alignment: .leading, spacing: Space.xs) {
                    reportTitle("分发检查", passed: distribution.passed)
                    ForEach(distribution.issues.indices, id: \.self) { index in
                        Text(verbatim: distribution.issues[index]).textSelection(.enabled)
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("workspace-distribution")
            } else if model.distributionFailed {
                Text("无法读取分发检查").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
            }
        }
        .font(.system(size: 12))
        .frame(maxWidth: .infinity, alignment: .leading)
        .task(id: wizard.selection) { try? await model.reload() }
        .sheet(isPresented: Binding(get: { wizard.presented }, set: { if !$0 { wizard.cancel() } })) {
            WorkspaceWizardView(model: wizard)
        }
    }

    private func reportTitle(_ title: String, passed: Bool) -> some View {
        HStack {
            Text(title).fontWeight(.medium)
            Text(passed ? "通过" : "发现问题")
                .foregroundStyle(passed ? ShellPalette.soft(scheme == .dark) : ShellPalette.blockedText(scheme == .dark))
        }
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
