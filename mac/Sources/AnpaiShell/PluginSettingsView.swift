import SwiftUI

/// Plugin grants, runtime state and schedule plans, all read from and written
/// to the local service. The view owns no copy of a setting: the model reloads
/// from the service whenever the settings sheet opens.
struct PluginSettingsView: View {
    let model: PluginSettingsModel
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                Text("插件").font(.system(size: 13, weight: .semibold))
                Spacer()
                if model.loading {
                    ProgressView().controlSize(.small)
                } else {
                    Button("重新读取") { Task { await model.reload() } }
                        .buttonStyle(.plain)
                        .font(.system(size: 12))
                        .foregroundStyle(ShellPalette.muted(dark))
                }
            }
            if let failure = model.loadFailure {
                Text(failure).font(.system(size: 12))
                    .foregroundStyle(ShellPalette.blocked)
                    .accessibilityIdentifier("plugin-settings-error")
            }
            ScrollView {
                VStack(alignment: .leading, spacing: Space.s) {
                    ForEach(model.plugins) { entry in
                        pluginRow(entry, dark: dark)
                        if entry.id != model.plugins.last?.id {
                            Divider().overlay(ShellPalette.line(dark))
                        }
                    }
                    if model.plugins.isEmpty && model.loadFailure == nil && !model.loading {
                        Text("没有已安装插件").font(.system(size: 12))
                            .foregroundStyle(ShellPalette.muted(dark))
                    }
                }
            }
            .frame(maxHeight: 300)

            Divider().overlay(ShellPalette.line(dark))
            planSection(dark: dark)
        }
        .accessibilityIdentifier("plugin-settings")
    }

    @ViewBuilder
    private func pluginRow(_ entry: PluginSettingsEntry, dark: Bool) -> some View {
        let enabled = model.draft(for: entry.id)?.enabled ?? entry.enabled
        VStack(alignment: .leading, spacing: Space.xs) {
            HStack(alignment: .firstTextBaseline, spacing: Space.xs) {
                Text(entry.displayName).font(.system(size: 13, weight: .medium))
                if entry.bundled {
                    Text("内置").font(.system(size: 10))
                        .foregroundStyle(ShellPalette.muted(dark))
                        .padding(.horizontal, 4)
                        .overlay(RoundedRectangle(cornerRadius: 3).stroke(ShellPalette.line(dark)))
                }
                Spacer()
                Text(entry.displayRuntime).font(.system(size: 11))
                    .foregroundStyle(ShellPalette.muted(dark))
                Toggle("启用", isOn: Binding(get: { enabled },
                                            set: { model.setEnabled(entry.id, $0) }))
                    .labelsHidden()
                    .controlSize(.small)
                    .disabled(model.busy.contains(entry.id))
                    .accessibilityIdentifier("plugin-enabled-\(entry.id)")
            }
            Text("v" + entry.displayVersion).font(.system(size: 11))
                .foregroundStyle(ShellPalette.muted(dark))
            if !entry.permissions.isEmpty {
                HStack(spacing: Space.xxs) {
                    ForEach(entry.permissions, id: \.self) { permission in
                        grantChip(PanelDisplayText.display(permission),
                                  granted: model.grantIsEnabled(entry.id, permission), dark: dark) {
                            model.toggleGrant(entry.id, permission)
                        }
                    }
                }
                .disabled(model.busy.contains(entry.id))
            }
            if model.isDirty(entry.id) {
                HStack(spacing: Space.s) {
                    Button("保存") { Task { await model.save(entry.id) } }
                        .buttonStyle(.borderedProminent)
                        .controlSize(.small)
                        .disabled(model.busy.contains(entry.id))
                        .accessibilityIdentifier("plugin-save-\(entry.id)")
                    Button("取消") { model.discard(entry.id) }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                        .disabled(model.busy.contains(entry.id))
                        .accessibilityIdentifier("plugin-cancel-\(entry.id)")
                    if let conflict = model.conflict(entry.id) {
                        Text(conflict).font(.system(size: 11))
                            .foregroundStyle(ShellPalette.blocked)
                    }
                }
                .padding(.top, Space.xxs)
            } else if let conflict = model.conflict(entry.id) {
                Text(conflict).font(.system(size: 11))
                    .foregroundStyle(ShellPalette.blocked)
            }
        }
        .padding(.vertical, Space.xxs)
    }

    private func grantChip(_ label: String, granted: Bool, dark: Bool,
                           action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(label)
                .font(.system(size: 10))
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(RoundedRectangle(cornerRadius: 4)
                    .fill(granted ? ShellPalette.hover(dark) : .clear))
                .overlay(RoundedRectangle(cornerRadius: 4)
                    .stroke(granted ? ShellPalette.muted(dark) : ShellPalette.line(dark)))
                .foregroundStyle(granted ? ShellPalette.text(dark) : ShellPalette.muted(dark))
        }
        .buttonStyle(.plain)
        .help(granted ? "撤销该项授权" : "授予该项权限")
    }

    @ViewBuilder
    private func planSection(dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                Text("定时").font(.system(size: 13, weight: .semibold))
                Spacer()
                Button("新建计划") { model.startNewPlan() }
                    .buttonStyle(.plain)
                    .font(.system(size: 12))
                    .foregroundStyle(ShellPalette.muted(dark))
                    .disabled(model.scheduleSaving || model.planAwaitingConfirmation)
                    .accessibilityIdentifier("schedule-new")
            }
            ForEach(model.plans) { plan in
                HStack(alignment: .firstTextBaseline) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(plan.displayKind).font(.system(size: 12, weight: .medium))
                        Text(plan.displaySchedule + " · " + plan.displayTimezone)
                            .font(.system(size: 11))
                            .foregroundStyle(ShellPalette.muted(dark))
                    }
                    Spacer()
                    Button("查看") { model.beginPlanEdit(plan.id) }
                        .buttonStyle(.plain)
                        .font(.system(size: 11))
                        .foregroundStyle(ShellPalette.muted(dark))
                        .disabled(model.scheduleSaving || model.planAwaitingConfirmation)
                }
            }
            if model.plans.isEmpty {
                Text("没有定时计划").font(.system(size: 11))
                    .foregroundStyle(ShellPalette.muted(dark))
            }
            if let draft = model.planDraft {
                planForm(draft, dark: dark)
            }
            if let message = model.planMessage {
                Text(message).font(.system(size: 11))
                    .foregroundStyle(model.planConflict ? ShellPalette.blocked : ShellPalette.muted(dark))
                    .accessibilityIdentifier("schedule-message")
            }
        }
    }

    @ViewBuilder
    private func planForm(_ draft: SchedulePlanDraft, dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            HStack(spacing: Space.xs) {
                TextField("ID", text: Binding(get: { model.planDraft?.displayID ?? draft.displayID },
                                              set: { model.updatePlanDraft(id: $0) }))
                    .textFieldStyle(.roundedBorder)
                    .frame(width: 140)
                    .disabled(draft.mode == .edit)
                Picker("", selection: Binding(get: { model.planDraft?.kind ?? draft.kind },
                                              set: { model.updatePlanDraft(kind: $0) })) {
                    ForEach(SchedulePlanDraft.kinds, id: \.self) { Text($0).tag($0) }
                }
                .labelsHidden()
                .frame(width: 100)
                .disabled(draft.mode == .edit)
            }
            TextField("五段定时，例如 5 0 * * *",
                      text: Binding(get: { model.planDraft?.schedule ?? draft.schedule },
                                    set: { model.updatePlanDraft(schedule: $0) }))
                .textFieldStyle(.roundedBorder)
                .disabled(draft.mode == .edit)
            TextField("时区，例如 Asia/Taipei",
                      text: Binding(get: { model.planDraft?.timezone ?? draft.timezone },
                                    set: { model.updatePlanDraft(timezone: $0) }))
                .textFieldStyle(.roundedBorder)
                .disabled(draft.mode == .edit)
            HStack(spacing: Space.s) {
                Button("保存计划") { Task { await model.savePlan() } }
                    .buttonStyle(.borderedProminent)
                    .controlSize(.small)
                    .disabled(draft.mode == .edit || model.scheduleSaving)
                    .accessibilityIdentifier("schedule-save")
                Button("取消") { model.cancelPlanDraft() }
                    .buttonStyle(.bordered)
                    .controlSize(.small)
                    .accessibilityIdentifier("schedule-cancel")
            }
        }
        .disabled(model.scheduleSaving)
        .padding(.top, Space.xxs)
    }
}
