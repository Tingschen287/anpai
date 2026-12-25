import LiangUI
import SwiftUI

/// Settings pane for configuring sidebar quota rings: visibility, ordering,
/// company ring toggle, number display, and official-quota polling opt-out.
struct QuotaRingSettingsView: View {
    let preferences: ShellPreferences
    let ringConfig: QuotaRingPreferences
    var presentPersonalRows: [QuotaRow] = []
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let sourceIDs = ringConfig.personalSourceIDs(presentRows: presentPersonalRows)

        VStack(alignment: .leading, spacing: Space.m) {
            displayOptionsSection(dark: dark)

            Divider()

            personalRingsSection(sourceIDs: sourceIDs, dark: dark)

            if let error = ringConfig.saveError {
                errorBanner(error, dark: dark)
            }

            Divider()

            Text("配置与本机「量」共用（hidden-sources.json）；圆环显示与顺序立即生效，开关「停查官方额度」或恢复已隐藏来源的实时拉取将在下次重启后完全生效。")
                .font(.system(size: 11))
                .foregroundStyle(ShellPalette.soft(dark))
                .fixedSize(horizontal: false, vertical: true)
                .accessibilityIdentifier("quota-rings-footnote")
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .onAppear { ringConfig.reload() }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("quota-ring-settings")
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
                get: { !ringConfig.isHidden(QuotaRingPreferences.companyID) },
                set: { ringConfig.setHidden(QuotaRingPreferences.companyID, !$0) }
            ))
            .toggleStyle(.switch)
            .controlSize(.small)
            .accessibilityIdentifier("quota-rings-show-company")
        }
    }

    private func personalRingsSection(sourceIDs: [String], dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                Text("个人圆环")
                    .font(.system(size: 13, weight: .semibold))
                Spacer()
                Button("恢复默认") {
                    ringConfig.resetDefaults(restoreVisibility: true)
                }
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .disabled(!ringConfig.hasCustomOrder && ringConfig.hidden.isEmpty)
                .help("清空自定义排序并恢复显示全部圆环")
                .accessibilityIdentifier("quota-rings-reset")
            }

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

    private func personalRingRow(id: String, index: Int, total: Int, allIDs: [String], dark: Bool) -> some View {
        let visible = !ringConfig.isHidden(id)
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
                get: { !ringConfig.isHidden(id) },
                set: { ringConfig.setHidden(id, !$0) }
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
