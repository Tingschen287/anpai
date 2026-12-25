import AppKit
import LiangCore
import LiangUI
import SwiftUI

public enum SettingsSection: String, Sendable, Equatable, Hashable {
    case appearance
    case quotaRings
    case plugins
    case workspace

    var title: String {
        switch self {
        case .appearance: "外观"
        case .quotaRings: "额度圆环"
        case .plugins: "插件与定时"
        case .workspace: "工作空间"
        }
    }
}

@MainActor @Observable
final class SettingsPresentation {
    var section: SettingsSection?
    private(set) var showsUnsavedCloseAlert = false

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
}

public struct SettingsView: View {
    let preferences: ShellPreferences
    var chooseFile: () -> URL?
    var pluginSettings: PluginSettingsModel?
    let initialSection: SettingsSection?
    var onRequestClose: (() -> Void)?
    var quota: (any QuotaDataSource)?
    @Environment(\.colorScheme) private var scheme
    @Environment(\.dismiss) private var dismiss
    @State private var section = SettingsSection.appearance

    @State private var imageFailed = false
    @State private var copiedPath: UUID?
    @State private var workspaceSettings: WorkspaceSettingsModel?
    @State private var workspaceWizard: WorkspaceWizardModel?
    @State private var ringPreferences: QuotaRingPreferences
    @State private var channelSettings: SettingsState?

    public init(preferences: ShellPreferences, initialSection: SettingsSection? = nil,
                chooseFile: @escaping () -> URL? = { SettingsView.chooseWithPanel() }) {
        self.preferences = preferences
        self.chooseFile = chooseFile
        self.pluginSettings = nil
        self.initialSection = initialSection
        self.quota = nil
        _section = State(initialValue: initialSection ?? .appearance)
        _ringPreferences = State(initialValue: QuotaRingPreferences(preferences: preferences, hiddenSourcesURL: nil))
        _channelSettings = State(initialValue: nil)
        onRequestClose = nil
    }

    init(preferences: ShellPreferences, pluginSettings: PluginSettingsModel,
         initialSection: SettingsSection? = nil,
         onRequestClose: (() -> Void)? = nil,
         workspaceSettings: WorkspaceSettingsModel? = nil,
         workspaceWizard: WorkspaceWizardModel? = nil,
         ringPreferences: QuotaRingPreferences? = nil,
         quota: (any QuotaDataSource)? = nil,
         channelSettings: SettingsState? = nil,
         chooseFile: @escaping () -> URL? = { SettingsView.chooseWithPanel() }) {
        self.preferences = preferences
        self.chooseFile = chooseFile
        self.pluginSettings = pluginSettings
        self.initialSection = initialSection
        self.quota = quota
        _section = State(initialValue: initialSection ?? .appearance)
        self.onRequestClose = onRequestClose
        _workspaceSettings = State(initialValue: workspaceSettings ?? WorkspaceSettingsModel.local())
        _workspaceWizard = State(initialValue: workspaceWizard ?? WorkspaceWizardModel.local())
        let resolvedRings = ringPreferences
            ?? QuotaRingPreferences(preferences: preferences, hiddenSourcesURL: nil)
        _ringPreferences = State(initialValue: resolvedRings)
        if let channelSettings {
            _channelSettings = State(initialValue: channelSettings)
        } else if let channelSource = quota as? any ShellChannelDataSource {
            _channelSettings = State(initialValue: channelSource.makeChannelSettingsState(
                saveURL: resolvedRings.localConfigURL
            ))
        } else {
            _channelSettings = State(initialValue: nil)
        }
    }

    public var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("设置").font(.system(size: 15, weight: .semibold))
                Spacer()
                SmallIconButton("xmark", help: "关闭") {
                    if let onRequestClose { onRequestClose() } else { dismiss() }
                }
            }
            .padding(Space.l)

            if let pluginSettings, let workspaceSettings, let workspaceWizard {
                Divider()
                HStack(alignment: .top, spacing: 0) {
                    sidebar
                        .padding(Space.s)
                        .frame(maxHeight: .infinity, alignment: .topLeading)
                        .background(ShellPalette.sidebar(dark))
                    Divider()
                    VStack(spacing: 0) {
                        settingsScroll(pluginSettings, workspace: workspaceSettings, wizard: workspaceWizard, dark: dark)
                        PluginSettingsSaveBar(model: pluginSettings)
                    }
                }
                .frame(height: 480)
                .task { await pluginSettings.observeWhileOpen() }
            } else {
                VStack(alignment: .leading, spacing: Space.l) { appearanceSections(dark: dark) }
                    .padding([.horizontal, .bottom], Space.l)
            }
        }
        .frame(width: pluginSettings == nil ? 520 : 600)
        .background(ShellPalette.background(dark))
        .foregroundStyle(ShellPalette.text(dark))
        .motionSheetLanding()
        .onChange(of: initialSection) { _, target in
            if let target { section = target }
        }
    }

    private func settingsScroll(_ plugins: PluginSettingsModel, workspace: WorkspaceSettingsModel,
                                wizard: WorkspaceWizardModel, dark: Bool) -> some View {
        ScrollViewReader { proxy in
            ScrollView {
                VStack(alignment: .leading, spacing: Space.l) {
                    switch section {
                    case .appearance:
                        VStack(alignment: .leading, spacing: Space.l) { appearanceSections(dark: dark) }
                            .id(SettingsSection.appearance)
                    case .quotaRings:
                        QuotaRingSettingsView(preferences: preferences, ringConfig: ringPreferences,
                                              presentPersonalRows: quota?.shownPersonal ?? [],
                                              floatingChannels: quota?.shellFloatingChannels ?? [],
                                              channelSettings: channelSettings)
                            .accessibilityElement(children: .contain)
                            .accessibilityIdentifier("settings-section-quotaRings")
                            .id(SettingsSection.quotaRings)
                    case .plugins:
                        PluginSettingsView(model: plugins) {
                            withAnimation(Motion.scroll) {
                                proxy.scrollTo(PluginSettingsView.planAnchor, anchor: .top)
                            }
                        }
                        .accessibilityElement(children: .contain)
                        .accessibilityIdentifier("settings-section-plugins")
                        .id(SettingsSection.plugins)
                    case .workspace:
                        workspaceSection(workspace, wizard: wizard)
                            .id(SettingsSection.workspace)
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(Space.l)
                .background { OverlayScrollers().accessibilityHidden(true) }
            }
            .scrollIndicators(.never, axes: .vertical)
            .onChange(of: section) { _, section in
                withAnimation(Motion.scroll) { proxy.scrollTo(section, anchor: .top) }
            }
        }
    }

    private var sidebar: some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            ForEach([SettingsSection.appearance, .quotaRings, .plugins, .workspace], id: \.self) { target in
                Button {
                    section = target
                } label: {
                    Text(target.title)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .padding(.horizontal, Space.s)
                        .padding(.vertical, Space.xs)
                }
                .buttonStyle(RowButtonStyle(selected: section == target))
                .accessibilityAddTraits(section == target ? [.isSelected] : [])
                .accessibilityIdentifier("settings-nav-\(target.rawValue)")
            }
        }
        .frame(width: 106)
    }


    @ViewBuilder
    private func appearanceSections(dark: Bool) -> some View {
        let colors = preferences.accent.colors(dark: dark)
        VStack(alignment: .leading, spacing: Space.s) {
            Text("外观").font(.system(size: 13, weight: .semibold))
            ChoiceSegmented(options: [(AppearancePreference.system, "跟随系统"), (.light, "浅色"), (.dark, "深色")],
                             selection: Binding(get: { preferences.appearance }, set: { preferences.appearance = $0 }))
                .frame(width: 240)
                .accessibilityElement(children: .contain)
                .accessibilityLabel("外观")
        }

        Toggle("在侧栏显示额度数字", isOn: Binding(
            get: { preferences.quotaNumbers },
            set: { preferences.quotaNumbers = $0 }
        ))
        .toggleStyle(.switch)
        .accessibilityIdentifier("settings-quota-numbers")

        VStack(alignment: .leading, spacing: Space.s) {
            Text("标志").font(.system(size: 13, weight: .semibold))
            HStack(spacing: Space.s) {
                ForEach([LogoPreference.a4, .an, .dot], id: \.self) { logo in
                    logoOption(logo, dark: dark)
                }
                if preferences.customLogoPath != nil {
                    logoOption(.custom, dark: dark)
                }
                Button("上传图片…") { chooseImage() }
                    .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    .accessibilityIdentifier("upload-logo")
            }
            if imageFailed {
                Text("图片读取失败，请选另一张图片。")
                    .font(.system(size: 12))
                    .foregroundStyle(ShellPalette.blockedText(dark))
                    .transition(Motion.insert(.micro))
            }
        }
        .animation(Motion.animation(.micro), value: imageFailed)

        if preferences.logo != .custom {
            VStack(alignment: .leading, spacing: Space.s) {
                Text("标志色").font(.system(size: 13, weight: .semibold))
                HStack(alignment: .top, spacing: Space.s) {
                    ForEach(AccentTheme.allCases, id: \.self) { accent in
                        accentOption(accent, dark: dark)
                    }
                    Spacer()
                    BrandLogo(preference: preferences.logo, customPath: preferences.customLogoPath,
                              accent: colors.accent, ink: colors.ink, size: 44)
                        .animation(Motion.animation(.quick), value: preferences.accent)
                        .accessibilityLabel("标志预览")
                }
            }
        }
    }

    private func accentOption(_ accent: AccentTheme, dark: Bool) -> some View {
        let selected = preferences.accent == accent
        let colors = accent.colors(dark: dark)
        return Button {
            preferences.accent = accent
        } label: {
            VStack(spacing: Space.xs) {
                Circle()
                    .fill(colors.accent)
                    .frame(width: Metrics.control, height: Metrics.control)
                    .overlay {
                        Image(systemName: "checkmark")
                            .font(.system(size: 13, weight: .bold))
                            .foregroundStyle(colors.ink)
                            .opacity(selected ? 1 : 0)
                    }
                Text(accent.title).font(.system(size: 12))
            }
            .padding(Space.xs)
        }
        .buttonStyle(RowButtonStyle(selected: selected))
        .animation(Motion.animation(.quick), value: selected)
        .accessibilityLabel(accent.title)
        .accessibilityAddTraits(selected ? [.isSelected] : [])
    }

    private func logoOption(_ logo: LogoPreference, dark: Bool) -> some View {
        let selected = preferences.logo == logo
        let colors = preferences.accent.colors(dark: dark)
        let title: String = switch logo {
        case .a4: "A4"
        case .an: "安"
        case .dot: "圆点"
        case .custom: "自定义标志"
        }
        return Button {
            preferences.logo = logo
        } label: {
            BrandLogo(preference: logo, customPath: preferences.customLogoPath,
                      accent: colors.accent, ink: colors.ink, size: Metrics.control)
                .overlay {
                    BrandLogo.shape(Metrics.control + Space.xs)
                        .stroke(ShellPalette.text(dark), lineWidth: 1.5)
                        .padding(-Space.xxs)
                        .opacity(selected ? 1 : 0)
                }
                .padding(Space.xs)
        }
        .buttonStyle(RowButtonStyle(selected: selected))
        .animation(Motion.animation(.quick), value: selected)
        .accessibilityLabel(title)
        .accessibilityAddTraits(selected ? [.isSelected] : [])
    }

    private func workspaceSection(_ model: WorkspaceSettingsModel, wizard: WorkspaceWizardModel) -> some View {
        let dark = scheme == .dark
        return VStack(alignment: .leading, spacing: Space.m) {
            if let selection = wizard.selection {
                VStack(alignment: .leading, spacing: Space.xs) {
                    Text("当前目录（\(selection.mode.selectionTitle)）").fontWeight(.semibold)
                    Text(verbatim: (selection.path as NSString).abbreviatingWithTildeInPath)
                        .fixedSize(horizontal: false, vertical: true)
                        .textSelection(.enabled)
                    Button {
                        NSPasteboard.general.clearContents()
                        if NSPasteboard.general.setString(selection.path, forType: .string) {
                            copiedPath = UUID()
                        }
                    } label: {
                        Text(copiedPath == nil ? "复制路径" : "已复制")
                            .contentTransition(Motion.content(.text))
                    }
                    .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    .animation(Motion.animation(.micro), value: copiedPath != nil)
                    .task(id: copiedPath) {
                        guard copiedPath != nil else { return }
                        do { try await Task.sleep(for: .seconds(1.5)) } catch { return }
                        copiedPath = nil
                    }
                }
            } else {
                HStack {
                    Text("还没设置工作空间").fontWeight(.semibold)
                    Spacer()
                    Button("设置工作空间") { Task { await wizard.presentIfNeeded(fromSettings: true) } }
                        .buttonStyle(ChatPrimaryButtonStyle())
                        .accessibilityIdentifier("workspace-setup")
                }
            }

            Button {
                Task { try? await model.reload() }
            } label: {
                HStack(spacing: Space.xs) {
                    Text("重新检查")
                    LoadingSlot(owner: "workspace-check", reading: model.loading) {
                        ProgressView().controlSize(.small).accessibilityLabel("正在检查")
                    }
                    .frame(width: 16, height: 16)
                }
            }
            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
            .disabled(model.loading)
            .accessibilityIdentifier("workspace-check")

            if let health = model.diagnostics.health {
                VStack(alignment: .leading, spacing: Space.xs) {
                    reportTitle("工作空间检查", passed: health.passed)
                    ForEach(health.issues.indices, id: \.self) { index in
                        let issue = health.issues[index]
                        Text(WorkspaceSettingsModel.issueExplanation(issue.code))
                        Text(verbatim: issue.path)
                            .foregroundStyle(ShellPalette.soft(dark))
                            .textSelection(.enabled)
                    }
                    if !health.issues.isEmpty {
                        DisclosureGroup("详细") {
                            ForEach(health.issues.indices, id: \.self) { index in
                                let issue = health.issues[index]
                                Text("\(issue.path) · \(issue.code)").textSelection(.enabled)
                            }
                        }
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("workspace-health")
            } else if model.healthFailed {
                Text("工作空间检查结果读不到").foregroundStyle(ShellPalette.blockedText(dark))
            } else if wizard.selection?.mode == .disabled {
                Text("仅使用工作目录，跳过工作空间检查。").foregroundStyle(ShellPalette.soft(dark))
            }
            if let distribution = model.diagnostics.distribution {
                VStack(alignment: .leading, spacing: Space.xs) {
                    reportTitle("工具配置检查", passed: distribution.passed)
                    ForEach(distribution.issues.indices, id: \.self) { index in
                        Text(verbatim: distribution.issues[index]).textSelection(.enabled)
                    }
                }
                .accessibilityElement(children: .contain)
                .accessibilityIdentifier("workspace-distribution")
            } else if model.distributionFailed {
                Text("工具配置检查结果读不到").foregroundStyle(ShellPalette.blockedText(dark))
            }
        }
        .font(.system(size: 12))
        .frame(maxWidth: .infinity, alignment: .leading)
        .task(id: wizard.selection) { try? await model.reload() }
        .sheet(isPresented: Binding(get: { wizard.presented }, set: { if !$0 { wizard.cancel() } })) {
            WorkspaceWizardView(model: wizard)
                .motionSheetLanding()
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
