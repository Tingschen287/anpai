import LiangCore
import LiangUI
import SwiftUI

enum QuotaSettingsSubtab: String, Hashable {
    case rings
    case channels
}

/// Settings pane for configuring sidebar quota rings (personal + custom channels,
/// synced with Liang's `ring-visibility.json` and compatible with `hidden-sources.json`)
/// and channel bindings/definitions (backed by `LiangCore.SettingsState` & `local-config.json`).
struct QuotaRingSettingsView: View {
    let preferences: ShellPreferences
    let ringConfig: QuotaRingPreferences
    var presentPersonalRows: [QuotaRow] = []
    var floatingChannels: [ChannelReading] = []
    var channelSettings: SettingsState? = nil
    @State private var subtab: QuotaSettingsSubtab
    @State private var selectedCLIID: String = ""
    @State private var newRouteText: String = ""
    @Environment(\.colorScheme) private var scheme

    init(preferences: ShellPreferences,
         ringConfig: QuotaRingPreferences,
         presentPersonalRows: [QuotaRow] = [],
         floatingChannels: [ChannelReading] = [],
         channelSettings: SettingsState? = nil,
         initialSubtab: QuotaSettingsSubtab = .rings) {
        self.preferences = preferences
        self.ringConfig = ringConfig
        self.presentPersonalRows = presentPersonalRows
        self.floatingChannels = floatingChannels
        self.channelSettings = channelSettings
        _subtab = State(initialValue: initialSubtab)
    }

    var body: some View {
        let dark = scheme == .dark

        VStack(alignment: .leading, spacing: Space.m) {
            ChoiceSegmented(
                options: [(.rings, "圆环显示"), (.channels, "渠道与绑定")],
                selection: $subtab
            )
            .frame(maxWidth: 260)
            .accessibilityElement(children: .contain)
            .accessibilityIdentifier("quota-settings-subtabs")

            switch subtab {
            case .rings:
                ringsTab(dark: dark)
            case .channels:
                channelsTab(dark: dark)
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .onAppear {
            ringConfig.reload()
            if selectedCLIID.isEmpty, let first = channelSettings?.bindableCLIs.first?.id {
                selectedCLIID = first
            }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("quota-ring-settings")
    }

    // MARK: - Subtab 1: Ring Display

    private struct ChannelDisplayItem: Identifiable {
        let id: String
        let ringID: String
        let name: String
        let logoID: String
        let statusText: String
        let isWarning: Bool
        let active: Bool
    }

    private var channelDisplayItems: [ChannelDisplayItem] {
        var items: [ChannelDisplayItem] = []
        var seen: Set<String> = []

        if let settings = channelSettings {
            for channel in settings.sidebarChannels where seen.insert(channel.id).inserted {
                let isolated = settings.isIsolated(channel.id)
                let boundCount = settings.boundCLIs(for: channel.id).count
                let statusText: String
                if isolated {
                    statusText = "不可用"
                } else if !channel.enabled {
                    statusText = "已停用"
                } else if boundCount > 0 {
                    statusText = "已启用 · \(boundCount) CLI"
                } else {
                    statusText = "已启用"
                }
                let trimmed = channel.name.trimmingCharacters(in: .whitespacesAndNewlines)
                let name = trimmed.isEmpty ? (channel.id == "new-api" ? "JWIPC" : channel.id) : trimmed
                let syntheticReading = ChannelReading(id: channel.id, name: name, type: channel.type, status: .ok)
                items.append(ChannelDisplayItem(
                    id: channel.id,
                    ringID: QuotaRingPreferences.channelRingID(channel.id),
                    name: name,
                    logoID: RailRings.logoID(for: syntheticReading),
                    statusText: statusText,
                    isWarning: isolated,
                    active: channel.enabled && !isolated
                ))
            }
        }

        for reading in floatingChannels where seen.insert(reading.id).inserted {
            let boundCount = reading.binds.count
            let statusText = boundCount > 0 ? "已启用 · \(boundCount) CLI" : "已启用"
            items.append(ChannelDisplayItem(
                id: reading.id,
                ringID: QuotaRingPreferences.channelRingID(reading.id),
                name: RailRings.channelDisplayName(reading),
                logoID: RailRings.logoID(for: reading),
                statusText: statusText,
                isWarning: reading.status == .isolated,
                active: reading.enabled
            ))
        }

        let orderedRingIDs = ringConfig.orderedIDs(items.map(\.ringID))
        var byRingID: [String: ChannelDisplayItem] = [:]
        for item in items where byRingID[item.ringID] == nil {
            byRingID[item.ringID] = item
        }
        return orderedRingIDs.compactMap { byRingID[$0] }
    }

    @ViewBuilder
    private func ringsTab(dark: Bool) -> some View {
        let sourceIDs = ringConfig.personalSourceIDs(presentRows: presentPersonalRows)
        let channels = channelDisplayItems

        displayOptionsSection(dark: dark)

        Divider()

        personalRingsSection(sourceIDs: sourceIDs, dark: dark)

        Divider()

        customChannelRingsSection(channels: channels, dark: dark)

        if let error = ringConfig.saveError {
            errorBanner(error, dark: dark)
        }

        Divider()

        HStack(alignment: .top, spacing: Space.s) {
            Text("圆环显隐与本机「量」共用 ring-visibility.json（并兼容 hidden-sources.json）；独立渠道与绑定共用 local-config.json。显隐与排序在左侧栏立即生效。")
                .font(.system(size: 11))
                .foregroundStyle(ShellPalette.soft(dark))
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("quota-rings-footnote")
            Spacer(minLength: Space.xs)
            Button("恢复默认") {
                ringConfig.resetDefaults(restoreVisibility: true)
            }
            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
            .disabled(!ringConfig.hasCustomOrder && !ringConfig.hasCustomVisibility)
            .help("清空自定义排序并恢复显示全部圆环")
            .accessibilityIdentifier("quota-rings-reset")
        }
    }

    private func displayOptionsSection(dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            Text("显示选项")
                .font(.system(size: 13, weight: .semibold))

            Toggle("侧栏显示剩余百分比数字", isOn: Binding(
                get: { preferences.quotaNumbers },
                set: { preferences.quotaNumbers = $0 }
            ))
            .toggleStyle(.switch)
            .controlSize(.small)
            .accessibilityIdentifier("quota-rings-show-numbers")

            Toggle("显示公司额度圆环", isOn: Binding(
                get: { ringConfig.isShown(QuotaRingPreferences.companyID) },
                set: { ringConfig.setShown(QuotaRingPreferences.companyID, $0) }
            ))
            .toggleStyle(.switch)
            .controlSize(.small)
            .accessibilityIdentifier("quota-rings-show-company")
        }
    }

    private func personalRingsSection(sourceIDs: [String], dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            Text("个人来源圆环")
                .font(.system(size: 13, weight: .semibold))

            VStack(spacing: 0) {
                ForEach(Array(sourceIDs.enumerated()), id: \.element) { index, id in
                    personalRingRow(id: id, index: index, total: sourceIDs.count, allIDs: sourceIDs, dark: dark)
                    if index < sourceIDs.count - 1 {
                        Divider()
                    }
                }
            }
        }
    }

    private func customChannelRingsSection(channels: [ChannelDisplayItem], dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                Text("自定义渠道圆环")
                    .font(.system(size: 13, weight: .semibold))
                Spacer()
                if channelSettings != nil {
                    Button("管理渠道…") { subtab = .channels }
                        .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                        .accessibilityIdentifier("quota-rings-manage-channels")
                }
            }

            if channels.isEmpty {
                Text("暂无已配置渠道，可切换至「渠道与绑定」查看或新增。")
                    .font(.system(size: 12))
                    .foregroundStyle(ShellPalette.soft(dark))
                    .padding(.vertical, Space.xxs)
                    .accessibilityIdentifier("quota-rings-no-channels")
            } else {
                let allChannelRingIDs = channels.map(\.ringID)
                VStack(spacing: 0) {
                    ForEach(Array(channels.enumerated()), id: \.element.id) { index, item in
                        channelRingRow(item: item, index: index, total: channels.count,
                                       allRingIDs: allChannelRingIDs, dark: dark)
                        if index < channels.count - 1 {
                            Divider()
                        }
                    }
                }
            }
        }
    }

    private func personalRingRow(id: String, index: Int, total: Int, allIDs: [String], dark: Bool) -> some View {
        let visible = ringConfig.isShown(id)
        let usageOnly = QuotaRingPreferences.isUsageOnlySource(id)
        let name = LiangUI.Theme.source(id).name

        return HStack(spacing: Space.xs) {
            SourceLogo(id: RailRings.logoID(for: id), size: 16)
                .frame(width: 22, height: 22)
                .opacity(visible ? 1 : 0.45)
                .accessibilityHidden(true)

            Text(name)
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(visible ? ShellPalette.text(dark) : ShellPalette.soft(dark))
                .lineLimit(1)

            Spacer(minLength: Space.xs)

            if usageOnly {
                Text("仅本地用量")
                    .font(.system(size: 11))
                    .foregroundStyle(ShellPalette.soft(dark))
                    .padding(.horizontal, Space.xxs)
                    .accessibilityIdentifier("quota-ring-usage-only-\(id)")
            } else {
                Toggle("停查官方额度", isOn: Binding(
                    get: { ringConfig.isQuotaOff(id) },
                    set: { ringConfig.setQuotaOff(id, $0) }
                ))
                .toggleStyle(.checkbox)
                .controlSize(.small)
                .font(.system(size: 11))
                .foregroundStyle(ShellPalette.soft(dark))
                .help("仅保留本地用量统计，不查询官方额度接口")
                .accessibilityIdentifier("quota-ring-quota-off-\(id)")
            }

            HStack(spacing: 2) {
                orderButton(symbol: "chevron.up", help: "上移", label: "上移 \(name)", disabled: index == 0) {
                    ringConfig.movePersonal(id, offset: -1, within: allIDs)
                }
                .accessibilityIdentifier("quota-ring-up-\(id)")

                orderButton(symbol: "chevron.down", help: "下移", label: "下移 \(name)", disabled: index >= total - 1) {
                    ringConfig.movePersonal(id, offset: 1, within: allIDs)
                }
                .accessibilityIdentifier("quota-ring-down-\(id)")
            }

            Toggle("显示 \(name)", isOn: Binding(
                get: { ringConfig.isShown(id) },
                set: { ringConfig.setShown(id, $0) }
            ))
            .labelsHidden()
            .toggleStyle(.switch)
            .controlSize(.small)
            .help(visible ? "隐藏 \(name) 圆环" : "显示 \(name) 圆环")
            .accessibilityLabel("显示 \(name)")
            .accessibilityIdentifier("quota-ring-visible-\(id)")
        }
        .padding(.vertical, Space.xs)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("quota-ring-row-\(id)")
    }

    private func channelRingRow(item: ChannelDisplayItem, index: Int, total: Int,
                                allRingIDs: [String], dark: Bool) -> some View {
        let visible = ringConfig.isShown(item.ringID)
        let logoSize: CGFloat = item.logoID == "jwipc" ? 13 : 16

        return HStack(spacing: Space.xs) {
            ShellRingLogoView(logoID: item.logoID, label: item.name, size: logoSize)
                .frame(width: 22, height: 22)
                .opacity(visible && item.active ? 1 : 0.45)
                .accessibilityHidden(true)

            Text(item.name)
                .font(.system(size: 13, weight: .medium))
                .foregroundStyle(visible ? ShellPalette.text(dark) : ShellPalette.soft(dark))
                .lineLimit(1)

            Text(item.statusText)
                .font(.system(size: 10.5, weight: .medium))
                .foregroundStyle(item.isWarning ? ShellPalette.blockedText(dark) : ShellPalette.soft(dark))
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(
                    Capsule().fill(item.isWarning
                                   ? (ChatTone.failure.hint(dark: dark) ?? .clear)
                                   : ShellPalette.sidebar(dark))
                )
                .lineLimit(1)

            Spacer(minLength: Space.xs)

            HStack(spacing: 2) {
                orderButton(symbol: "chevron.up", help: "上移", label: "上移 \(item.name)", disabled: index == 0) {
                    ringConfig.movePersonal(item.ringID, offset: -1, within: allRingIDs)
                }
                .accessibilityIdentifier("quota-ring-up-\(item.ringID)")

                orderButton(symbol: "chevron.down", help: "下移", label: "下移 \(item.name)", disabled: index >= total - 1) {
                    ringConfig.movePersonal(item.ringID, offset: 1, within: allRingIDs)
                }
                .accessibilityIdentifier("quota-ring-down-\(item.ringID)")
            }

            Toggle("显示 \(item.name)", isOn: Binding(
                get: { ringConfig.isShown(item.ringID) },
                set: { ringConfig.setShown(item.ringID, $0) }
            ))
            .labelsHidden()
            .toggleStyle(.switch)
            .controlSize(.small)
            .help(visible ? "隐藏 \(item.name) 圆环" : "显示 \(item.name) 圆环")
            .accessibilityLabel("显示 \(item.name)")
            .accessibilityIdentifier("quota-ring-visible-\(item.ringID)")
        }
        .padding(.vertical, Space.xs)
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("quota-ring-row-\(item.ringID)")
    }

    // MARK: - Subtab 2: Channels & Bindings

    @ViewBuilder
    private func channelsTab(dark: Bool) -> some View {
        if let settings = channelSettings {
            channelListSection(settings: settings, dark: dark)
            Divider()
            channelEditorSection(settings: settings, dark: dark)
            Divider()
            cliBindingsSection(settings: settings, dark: dark)
            Divider()
            Text("渠道配置直接读写与本机「量」共用的 local-config.json，凭据仅引用条目名，不读取或展示任何明文密钥。")
                .font(.system(size: 11))
                .foregroundStyle(ShellPalette.soft(dark))
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("quota-channels-footnote")
        } else {
            Text("当前处于离线演示模式，渠道配置仅在连接本地额度模型时可编辑。")
                .font(.system(size: 12))
                .foregroundStyle(ShellPalette.soft(dark))
                .padding(.vertical, Space.s)
                .accessibilityIdentifier("quota-channels-unavailable")
        }
    }

    private func channelListSection(settings: SettingsState, dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                Text("已配置渠道")
                    .font(.system(size: 13, weight: .semibold))
                Spacer()
                Button {
                    newRouteText = ""
                    settings.select(.newChannel)
                } label: {
                    Label("新增渠道", systemImage: "plus")
                }
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .accessibilityIdentifier("quota-channel-add")
            }

            if settings.sidebarChannels.isEmpty {
                Text("尚未配置自定义渠道，可点击「新增渠道」创建。")
                    .font(.system(size: 12))
                    .foregroundStyle(ShellPalette.soft(dark))
            } else {
                VStack(spacing: Space.xxs) {
                    ForEach(settings.sidebarChannels, id: \.id) { channel in
                        let selected = settings.selection == .channel(channel.id)
                        let isolated = settings.isIsolated(channel.id)
                        let boundCount = settings.boundCLIs(for: channel.id).count
                        let trimmed = channel.name.trimmingCharacters(in: .whitespacesAndNewlines)
                        let title = trimmed.isEmpty ? channel.id : trimmed
                        let synthetic = ChannelReading(id: channel.id, name: title, type: channel.type, status: .ok)
                        let logoID = RailRings.logoID(for: synthetic)

                        Button {
                            newRouteText = ""
                            settings.select(.channel(channel.id))
                        } label: {
                            HStack(spacing: Space.xs) {
                                ShellRingLogoView(logoID: logoID, label: title,
                                                  size: logoID == "jwipc" ? 13 : 16)
                                    .frame(width: 22, height: 22)
                                Text(title)
                                    .font(.system(size: 13, weight: .medium))
                                    .lineLimit(1)
                                Text(channel.type)
                                    .font(.system(size: 11))
                                    .foregroundStyle(ShellPalette.soft(dark))
                                    .lineLimit(1)
                                Spacer(minLength: Space.xs)
                                if boundCount > 0 {
                                    Text("\(boundCount) CLI")
                                        .font(.system(size: 11))
                                        .foregroundStyle(ShellPalette.soft(dark))
                                }
                                Text(isolated ? "不可用" : (channel.enabled ? "已启用" : "已停用"))
                                    .font(.system(size: 11, weight: .medium))
                                    .foregroundStyle(isolated ? ShellPalette.blockedText(dark)
                                                     : (channel.enabled ? ShellPalette.running : ShellPalette.soft(dark)))
                            }
                            .padding(.horizontal, Space.xs)
                            .padding(.vertical, 6)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .buttonStyle(RowButtonStyle(selected: selected))
                        .accessibilityAddTraits(selected ? [.isSelected] : [])
                        .accessibilityIdentifier("quota-channel-item-\(channel.id)")
                    }
                }
            }
        }
    }

    private func channelEditorSection(settings: SettingsState, dark: Bool) -> some View {
        let draft = settings.draft
        let isolatedMessage = settings.isIsolated(draft.id) ? settings.isolatedChannel(draft.id)?.message : nil
        let errorBannerText = settings.draftError ?? isolatedMessage
        let bindable = settings.bindableCLIs
        let columns = [GridItem(.adaptive(minimum: 112), spacing: Space.xs)]

        return VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                Text(settings.draftIsNew ? "新建渠道" : "编辑渠道：\(draft.name.isEmpty ? draft.id : draft.name)")
                    .font(.system(size: 13, weight: .semibold))
                    .lineLimit(1)
                Spacer()
                Toggle("启用", isOn: draftBinding(settings, \.enabled))
                    .toggleStyle(.switch)
                    .controlSize(.small)
                    .accessibilityIdentifier("quota-channel-enabled")
            }

            if let errorBannerText {
                errorBanner(errorBannerText, dark: dark)
            }

            if let status = settings.statusMessage {
                Text(status)
                    .font(.system(size: 12))
                    .foregroundStyle(ShellPalette.running)
                    .accessibilityIdentifier("quota-channel-status")
            } else if let check = settings.checkMessage {
                Text(check)
                    .font(.system(size: 12))
                    .foregroundStyle(ShellPalette.soft(dark))
                    .accessibilityIdentifier("quota-channel-check-message")
            }

            VStack(alignment: .leading, spacing: Space.xs) {
                formRow("名称", dark: dark) {
                    TextField("例如 JWIPC / 团队网关", text: draftBinding(settings, \.name))
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 12))
                        .accessibilityIdentifier("quota-channel-name")
                }

                formRow("协议", dark: dark) {
                    Text(draft.type)
                        .font(.system(size: 12))
                        .foregroundStyle(ShellPalette.soft(dark))
                        .frame(maxWidth: .infinity, alignment: .leading)
                }

                formRow("额度地址", dark: dark) {
                    TextField("输入 HTTPS 接口地址", text: draftBinding(settings, \.endpoint))
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 12))
                        .accessibilityIdentifier("quota-channel-endpoint")
                }

                formRow("用量地址", dark: dark) {
                    TextField("选填，留空沿用额度主机", text: draftBinding(settings, \.usageEndpoint))
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 12))
                        .accessibilityIdentifier("quota-channel-usage-endpoint")
                }

                formRow("凭据条目", dark: dark) {
                    Menu {
                        if settings.keychainOptions.isEmpty {
                            Text("暂无可选条目")
                        } else {
                            ForEach(settings.keychainOptions, id: \.self) { account in
                                Button(account) {
                                    settings.updateDraft { $0.keychainAccount = account }
                                }
                            }
                        }
                    } label: {
                        HStack(spacing: Space.xxs) {
                            Image(systemName: "key")
                                .font(.system(size: 10))
                                .foregroundStyle(ShellPalette.soft(dark))
                            Text(draft.keychainAccount.isEmpty
                                 ? (settings.keychainOptions.isEmpty ? "暂无可选条目" : "选择已有条目")
                                 : draft.keychainAccount)
                                .font(.system(size: 12))
                                .lineLimit(1)
                            Spacer(minLength: Space.xxs)
                            Image(systemName: "chevron.up.chevron.down")
                                .font(.system(size: 9))
                                .foregroundStyle(ShellPalette.soft(dark))
                        }
                        .padding(.horizontal, Space.xs)
                        .frame(height: 24)
                        .background(ShellPalette.sidebar(dark),
                                    in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
                        .overlay(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                            .strokeBorder(ShellPalette.line(dark)))
                    }
                    .menuStyle(.button)
                    .buttonStyle(.plain)
                    .disabled(settings.keychainOptions.isEmpty)
                    .accessibilityIdentifier("quota-channel-credential-ref")
                }

                HStack(spacing: Space.m) {
                    Toggle("额度查询", isOn: draftBinding(settings, \.quotaEnabled))
                        .toggleStyle(.checkbox)
                        .controlSize(.small)
                        .font(.system(size: 12))
                        .accessibilityIdentifier("quota-channel-quota-enabled")
                    Toggle("用量查询（不计入本机）", isOn: draftBinding(settings, \.usageEnabled))
                        .toggleStyle(.checkbox)
                        .controlSize(.small)
                        .font(.system(size: 12))
                        .accessibilityIdentifier("quota-channel-usage-enabled")
                }
                .padding(.top, 2)
            }

            VStack(alignment: .leading, spacing: Space.xs) {
                Text("绑定 CLI（共选 \(settings.draftBinds.count) 项）")
                    .font(.system(size: 12, weight: .medium))
                LazyVGrid(columns: columns, alignment: .leading, spacing: Space.xs) {
                    ForEach(bindable) { cli in
                        let bound = settings.draftBinds.contains(cli.id)
                        Button {
                            settings.toggleDraftBind(cli.id)
                        } label: {
                            HStack(spacing: 5) {
                                SourceLogo(id: RailRings.logoID(for: cli.id), size: 13)
                                Text(cli.name)
                                    .font(.system(size: 11.5))
                                    .lineLimit(1)
                                Spacer(minLength: 2)
                                if bound {
                                    Image(systemName: "checkmark")
                                        .font(.system(size: 9.5, weight: .bold))
                                }
                            }
                            .padding(.horizontal, Space.xs)
                            .frame(height: 26)
                            .background(
                                RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                                    .fill(bound ? ShellPalette.selected(dark) : ShellPalette.sidebar(dark))
                            )
                            .overlay(
                                RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                                    .strokeBorder(bound ? ShellPalette.text(dark).opacity(0.45) : ShellPalette.line(dark))
                            )
                        }
                        .buttonStyle(.plain)
                        .accessibilityAddTraits(bound ? [.isSelected] : [])
                        .accessibilityIdentifier("quota-channel-bind-\(cli.id)")
                    }
                }
            }

            VStack(alignment: .leading, spacing: Space.xxs) {
                Text("路由标识（选填，用于按周匹配套餐档位）")
                    .font(.system(size: 11.5))
                    .foregroundStyle(ShellPalette.soft(dark))
                HStack(spacing: Space.xs) {
                    TextField("逗号分隔，如 jwipc", text: $newRouteText)
                        .textFieldStyle(.roundedBorder)
                        .font(.system(size: 12))
                        .onSubmit { commitNewRoute(settings) }
                    Button("添加") { commitNewRoute(settings) }
                        .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                        .disabled(newRouteText.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
                if !draft.modelRoutes.isEmpty {
                    LazyVGrid(columns: [GridItem(.adaptive(minimum: 88), spacing: Space.xxs)],
                              alignment: .leading, spacing: Space.xxs) {
                        ForEach(draft.modelRoutes, id: \.self) { route in
                            HStack(spacing: 4) {
                                Text(route)
                                    .font(.system(size: 11, design: .monospaced))
                                    .lineLimit(1)
                                Button {
                                    settings.removeDraftModelRoute(route)
                                } label: {
                                    Image(systemName: "xmark")
                                        .font(.system(size: 8.5, weight: .semibold))
                                }
                                .buttonStyle(.plain)
                                .accessibilityLabel("移除路由 \(route)")
                            }
                            .padding(.horizontal, 6)
                            .padding(.vertical, 3)
                            .background(ShellPalette.sidebar(dark),
                                        in: RoundedRectangle(cornerRadius: 4, style: .continuous))
                            .overlay(RoundedRectangle(cornerRadius: 4, style: .continuous)
                                .strokeBorder(ShellPalette.line(dark)))
                        }
                    }
                }
            }

            HStack(spacing: Space.xs) {
                Button("检查配置") {
                    commitNewRoute(settings)
                    settings.checkConnection()
                }
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .accessibilityIdentifier("quota-channel-check")

                Spacer()

                Button("取消") {
                    newRouteText = ""
                    settings.cancelChannelDraft()
                }
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .accessibilityIdentifier("quota-channel-cancel")

                Button("保存") {
                    commitNewRoute(settings)
                    _ = settings.saveDraft()
                }
                .buttonStyle(ChatPrimaryButtonStyle())
                .accessibilityIdentifier("quota-channel-save")
            }
            .padding(.top, Space.xxs)
        }
    }

    private func cliBindingsSection(settings: SettingsState, dark: Bool) -> some View {
        let bindable = settings.bindableCLIs
        let activeCLIID = bindable.contains(where: { $0.id == selectedCLIID })
            ? selectedCLIID
            : (bindable.first?.id ?? "")

        return VStack(alignment: .leading, spacing: Space.s) {
            Text("CLI 主渠道与套餐档位")
                .font(.system(size: 13, weight: .semibold))

            if !activeCLIID.isEmpty {
                let ring = settings.ring(activeCLIID)
                let primaryOptions = settings.primaryOptions(for: activeCLIID)
                let planOptions = settings.planOptions(for: activeCLIID)
                let boundIDs = settings.boundChannelIDs(for: activeCLIID)

                formRow("目标 CLI", dark: dark) {
                    Picker("目标 CLI", selection: Binding(
                        get: { activeCLIID },
                        set: { selectedCLIID = $0 }
                    )) {
                        ForEach(bindable) { cli in
                            Text(cli.name).tag(cli.id)
                        }
                    }
                    .labelsHidden()
                    .pickerStyle(.menu)
                    .controlSize(.small)
                    .accessibilityIdentifier("quota-channel-cli-picker")
                }

                formRow("主环来源", dark: dark) {
                    HStack(spacing: Space.xs) {
                        Menu {
                            ForEach(primaryOptions, id: \.value) { option in
                                Button(option.label) {
                                    settings.setPrimary(activeCLIID, option.value)
                                }
                            }
                        } label: {
                            HStack(spacing: Space.xxs) {
                                Text(settings.primaryLabel(for: activeCLIID))
                                    .font(.system(size: 12))
                                    .lineLimit(1)
                                Spacer(minLength: Space.xxs)
                                Image(systemName: "chevron.up.chevron.down")
                                    .font(.system(size: 9))
                                    .foregroundStyle(ShellPalette.soft(dark))
                            }
                            .padding(.horizontal, Space.xs)
                            .frame(height: 24)
                            .background(ShellPalette.sidebar(dark),
                                        in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
                            .overlay(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                                .strokeBorder(ShellPalette.line(dark)))
                        }
                        .menuStyle(.button)
                        .buttonStyle(.plain)
                        .accessibilityIdentifier("quota-channel-cli-primary")

                        if ring.primary != "auto" {
                            Button("重置") { settings.resetPrimary(activeCLIID) }
                                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                        }
                    }
                }

                formRow("套餐档位", dark: dark) {
                    HStack(spacing: Space.xs) {
                        Menu {
                            ForEach(planOptions, id: \.value) { option in
                                Button(option.label) {
                                    settings.setPlan(activeCLIID, option.value)
                                }
                            }
                        } label: {
                            HStack(spacing: Space.xxs) {
                                Text(settings.planLabel(for: activeCLIID))
                                    .font(.system(size: 12))
                                    .lineLimit(1)
                                Spacer(minLength: Space.xxs)
                                Image(systemName: "chevron.up.chevron.down")
                                    .font(.system(size: 9))
                                    .foregroundStyle(ShellPalette.soft(dark))
                            }
                            .padding(.horizontal, Space.xs)
                            .frame(height: 24)
                            .background(ShellPalette.sidebar(dark),
                                        in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
                            .overlay(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                                .strokeBorder(ShellPalette.line(dark)))
                        }
                        .menuStyle(.button)
                        .buttonStyle(.plain)
                        .accessibilityIdentifier("quota-channel-cli-plan")

                        if !ring.plan.isEmpty {
                            Button("重置") { settings.resetPlan(activeCLIID) }
                                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                        }
                    }
                }

                if !boundIDs.isEmpty {
                    let names = boundIDs.map { id in
                        let name = settings.config.channel(id)?.name ?? id
                        return name.isEmpty ? id : name
                    }.joined(separator: "、")
                    Text("已绑定渠道：\(names)")
                        .font(.system(size: 11))
                        .foregroundStyle(ShellPalette.soft(dark))
                }
            }
        }
    }

    // MARK: - Helpers

    private func draftBinding<T>(_ settings: SettingsState, _ keyPath: WritableKeyPath<LocalConfig.Channel, T>) -> Binding<T> {
        Binding(
            get: { settings.draft[keyPath: keyPath] },
            set: { value in settings.updateDraft { $0[keyPath: keyPath] = value } }
        )
    }

    private func commitNewRoute(_ settings: SettingsState) {
        let trimmed = newRouteText.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else { return }
        settings.addDraftModelRoutes(from: trimmed)
        newRouteText = ""
    }

    private func formRow<Content: View>(_ label: String, dark: Bool, @ViewBuilder content: () -> Content) -> some View {
        HStack(alignment: .center, spacing: Space.s) {
            Text(label)
                .font(.system(size: 12))
                .foregroundStyle(ShellPalette.soft(dark))
                .frame(width: 64, alignment: .leading)
            content()
                .frame(maxWidth: .infinity, alignment: .leading)
        }
    }

    private func orderButton(symbol: String, help: String, label: String, disabled: Bool,
                             action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Image(systemName: symbol)
                .font(.system(size: 10, weight: .semibold))
                .frame(width: 22, height: 22)
        }
        .buttonStyle(RowButtonStyle())
        .disabled(disabled)
        .help(help)
        .accessibilityLabel(label)
    }

    private func errorBanner(_ message: String, dark: Bool) -> some View {
        HStack(alignment: .top, spacing: Space.xs) {
            Image(systemName: ChatTone.failure.symbol)
                .font(.system(size: 12))
                .foregroundStyle(ShellPalette.blockedText(dark))
                .accessibilityHidden(true)
            Text(message)
                .font(.system(size: 12))
                .foregroundStyle(ShellPalette.blockedText(dark))
                .fixedSize(horizontal: false, vertical: true)
        }
        .padding(Space.xs)
        .frame(maxWidth: .infinity, alignment: .leading)
        .background(ChatTone.failure.hint(dark: dark) ?? .clear,
                    in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
        .accessibilityElement(children: .combine)
        .accessibilityIdentifier("quota-rings-save-error")
    }
}
