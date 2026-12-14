import AppKit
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
                        .foregroundStyle(ShellPalette.soft(dark))
                }
            }
            if let failure = model.loadFailure {
                Text(failure).font(.system(size: 12))
                    .foregroundStyle(ShellPalette.blockedText(dark))
                    .accessibilityIdentifier("plugin-settings-error")
            }
            ScrollView {
                VStack(alignment: .leading, spacing: Space.s) {
                    ForEach(model.settingsPlugins) { entry in
                        pluginRow(entry, dark: dark)
                        if entry.id != model.settingsPlugins.last?.id {
                            Divider().overlay(ShellPalette.line(dark))
                        }
                    }
                    if model.settingsPlugins.isEmpty && model.loadFailure == nil && !model.loading {
                        Text("还没有已安装插件").font(.system(size: 12))
                            .foregroundStyle(ShellPalette.soft(dark))
                    }
                    if !model.diagnosticPlugins.isEmpty {
                        DisclosureGroup("诊断") {
                            ForEach(model.diagnosticPlugins) { entry in
                                pluginRow(entry, dark: dark)
                            }
                        }
                        .font(.system(size: 11))
                        .foregroundStyle(ShellPalette.soft(dark))
                    }
                }
            }
            .frame(maxHeight: 300)

            Divider().overlay(ShellPalette.line(dark))
            planSection(dark: dark)
                .alert("定时计划还没保存",
                       isPresented: Binding(get: { model.showsPlanSwitchAlert },
                                            set: { if !$0 { model.cancelPlanSwitch() } })) {
                    Button("放弃", role: .destructive) { model.discardAndSwitchPlan() }
                    Button("留在当前计划", role: .cancel) { model.cancelPlanSwitch() }
                        .keyboardShortcut(.defaultAction)
                } message: {
                    Text("切换后，当前计划的改动会丢掉。")
                }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("plugin-settings")
    }

    @ViewBuilder
    private func pluginRow(_ entry: PluginSettingsEntry, dark: Bool) -> some View {
        let enabled = model.draft(for: entry.id)?.enabled ?? entry.enabled
        VStack(alignment: .leading, spacing: Space.xs) {
            HStack(alignment: .firstTextBaseline, spacing: Space.xs) {
                Text(entry.displayName).font(.system(size: 13, weight: .medium))
                if model.isDirty(entry.id) {
                    Circle().fill(ShellPalette.blockedText(dark)).frame(width: 5, height: 5)
                    Text("未保存").font(.system(size: 10))
                        .foregroundStyle(ShellPalette.blockedText(dark))
                        .accessibilityIdentifier("plugin-dirty-\(entry.id)")
                }
                if entry.bundled {
                    Text("内置").font(.system(size: 10))
                        .foregroundStyle(ShellPalette.soft(dark))
                        .padding(.horizontal, 4)
                        .overlay(RoundedRectangle(cornerRadius: 3).stroke(ShellPalette.line(dark)))
                }
                Spacer()
                Text(model.busy.contains(entry.id) ? "正在保存…" : entry.displayRuntime).font(.system(size: 11))
                    .foregroundStyle(ShellPalette.soft(dark))
                Toggle("启用", isOn: Binding(get: { enabled },
                                            set: { model.setEnabled(entry.id, $0) }))
                    .labelsHidden()
                    .controlSize(.small)
                    .disabled(model.busy.contains(entry.id))
                    .accessibilityIdentifier("plugin-enabled-\(entry.id)")
            }
            Text("v" + entry.displayVersion).font(.system(size: 11))
                .foregroundStyle(ShellPalette.soft(dark))
            if !entry.permissions.isEmpty {
                HStack(spacing: Space.xxs) {
                    ForEach(entry.permissions, id: \.self) { permission in
                        grantChip(permission,
                                  granted: model.grantIsEnabled(entry.id, permission), dark: dark) {
                            model.toggleGrant(entry.id, permission)
                        }
                    }
                }
                .disabled(model.busy.contains(entry.id))
            }
            if model.isDirty(entry.id) {
                HStack(spacing: Space.s) {
                    Button(model.saveTitle(for: entry.id)) { Task { await model.save(entry.id) } }
                        .buttonStyle(.borderedProminent)
                        .controlSize(.small)
                        .disabled(model.busy.contains(entry.id))
                        .accessibilityIdentifier("plugin-save-\(entry.id)")
                    Button("还原") { model.discard(entry.id) }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                        .disabled(model.busy.contains(entry.id))
                        .accessibilityIdentifier("plugin-cancel-\(entry.id)")
                    if let conflict = model.conflict(entry.id) {
                        Text(conflict).font(.system(size: 11))
                            .foregroundStyle(ShellPalette.blockedText(dark))
                    }
                }
                .padding(.top, Space.xxs)
            } else if let conflict = model.conflict(entry.id) {
                Text(conflict).font(.system(size: 11))
                    .foregroundStyle(ShellPalette.blockedText(dark))
            }
        }
        .padding(.vertical, Space.xxs)
    }

    private func grantChip(_ permission: String, granted: Bool, dark: Bool,
                           action: @escaping () -> Void) -> some View {
        Button(action: action) {
            Text(PluginPermissionDisplay.name(permission))
                .font(.system(size: 10))
                .padding(.horizontal, 6)
                .padding(.vertical, 2)
                .background(RoundedRectangle(cornerRadius: 4)
                    .fill(granted ? ShellPalette.hover(dark) : .clear))
                .overlay(RoundedRectangle(cornerRadius: 4)
                    .stroke(granted ? ShellPalette.muted(dark) : ShellPalette.line(dark)))
                .foregroundStyle(granted ? ShellPalette.text(dark) : ShellPalette.soft(dark))
        }
        .buttonStyle(.plain)
        .help(PluginPermissionDisplay.toggleHelp(permission, granted: granted))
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
                    .foregroundStyle(ShellPalette.soft(dark))
                    .disabled(model.scheduleSaving || model.planAwaitingConfirmation)
                    .accessibilityIdentifier("schedule-new")
            }
            ForEach(model.plans) { plan in
                HStack(alignment: .firstTextBaseline) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(plan.displayKind).font(.system(size: 12, weight: .medium))
                        Text(plan.displayScheduleAndTimezone)
                            .font(.system(size: 11))
                            .foregroundStyle(ShellPalette.soft(dark))
                        Text(plan.displayConfirmedLabel)
                            .font(.system(size: 11))
                            .foregroundStyle(ShellPalette.soft(dark))
                    }
                    Spacer()
                    Button("改期") { model.beginPlanReschedule(plan.id) }
                        .buttonStyle(.plain)
                        .font(.system(size: 11))
                        .foregroundStyle(ShellPalette.soft(dark))
                        .disabled(model.scheduleSaving || model.planAwaitingConfirmation)
                        .accessibilityIdentifier("schedule-change-\(plan.id)")
                }
            }
            if model.plans.isEmpty {
                Text("还没有定时计划").font(.system(size: 11))
                    .foregroundStyle(ShellPalette.soft(dark))
            }
            if let draft = model.planDraft {
                planForm(draft, dark: dark)
            }
            if let message = model.planMessage, model.planValidationIssue == nil {
                Text(message).font(.system(size: 11))
                    .foregroundStyle(model.planConflict ? ShellPalette.blockedText(dark) : ShellPalette.soft(dark))
                    .accessibilityIdentifier("schedule-message")
            }
        }
    }

    @ViewBuilder
    private func planForm(_ draft: SchedulePlanDraft, dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            Picker("", selection: Binding(get: { model.planDraft?.kind ?? draft.kind },
                                          set: { model.updatePlanDraft(kind: $0) })) {
                ForEach(SchedulePlanDraft.kinds, id: \.self) {
                    Text(SchedulePlanPresentation.kind($0)).tag($0)
                }
            }
            .labelsHidden()
            .frame(width: 160)
            .disabled(draft.mode != .create)
            .accessibilityIdentifier("schedule-kind")
            if let detail = SchedulePlanPresentation.detail(draft.kind) {
                Text(detail).font(.system(size: 11))
                    .foregroundStyle(ShellPalette.soft(dark))
            }
            if draft.mode == .reschedule {
                Text("按 " + draft.displayTimezone + " 时间").font(.system(size: 11))
                    .foregroundStyle(ShellPalette.soft(dark))
            }
            if draft.mode == .edit {
                ScheduleTextField("要写五段，例如 0 8 * * *", identifier: "schedule-expression",
                                  text: Binding(get: { model.planDraft?.schedule ?? draft.schedule },
                                                set: { model.updatePlanDraft(schedule: $0) }))
                    .frame(maxWidth: .infinity)
                    .disabled(true)
            } else {
                if draft.form.frequency != .custom {
                    HStack(spacing: Space.xs) {
                        Picker("", selection: Binding(
                            get: { draft.form.frequency == .weekly ? "weekly" : "daily" },
                            set: { model.updatePlanSchedule(frequency: $0 == "weekly" ? .weekly : .daily) })) {
                            Text("每天").tag("daily")
                            Text("每周").tag("weekly")
                        }
                        .labelsHidden()
                        .frame(width: 80)
                        .accessibilityIdentifier("schedule-frequency")
                        if draft.form.frequency == .weekly {
                            Picker("", selection: Binding(get: { draft.form.weekday },
                                                          set: { model.updatePlanSchedule(weekday: $0) })) {
                                ForEach(0..<7, id: \.self) { weekday in
                                    Text("周\(["日", "一", "二", "三", "四", "五", "六"][weekday])").tag(weekday)
                                }
                            }
                            .labelsHidden()
                            .frame(width: 80)
                            .accessibilityIdentifier("schedule-weekday")
                        }
                        DatePicker("", selection: Binding(
                            get: {
                                Calendar.current.date(from: DateComponents(hour: draft.form.hour,
                                                                          minute: draft.form.minute))
                                    ?? Date(timeIntervalSince1970: 0)
                            },
                            set: { model.updatePlanSchedule(time: $0) }), displayedComponents: .hourAndMinute)
                            .labelsHidden()
                            .accessibilityIdentifier("schedule-time")
                    }
                }
                DisclosureGroup("更多", isExpanded: Binding(
                    get: { model.planMoreExpanded },
                    set: { model.setPlanMoreExpanded($0) })) {
                    ScheduleTextField("要写五段，例如 0 8 * * *", identifier: "schedule-expression",
                                      text: Binding(get: { model.planDraft?.schedule ?? draft.schedule },
                                                    set: { model.updateCustomPlanSchedule($0) }))
                        .frame(maxWidth: .infinity)
                }
                .font(.system(size: 11))
                if let warning = model.planWarning(for: draft) {
                    Text(warning).font(.system(size: 11))
                        .foregroundStyle(ShellPalette.blockedText(dark))
                }
            }
            if let message = model.planMessage, let issue = model.planValidationIssue {
                Text(message).font(.system(size: 11))
                    .foregroundStyle(ShellPalette.blockedText(dark))
                    .accessibilityIdentifier(issue == .timezone ? "schedule-timezone-error" : "schedule-validation-error")
            }
            HStack(spacing: Space.s) {
                Button(model.planSaveTitle) { Task { await model.savePlan() } }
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

/// AppKit text fields let keyboard and accessibility edits use the same
/// model binding. SwiftUI's text field can otherwise expose an AX value that
/// never reaches its Binding setter.
private struct ScheduleTextField: NSViewRepresentable {
    let placeholder: String
    let identifier: String
    @Binding var text: String
    @Environment(\.isEnabled) private var isEnabled

    init(_ placeholder: String, identifier: String, text: Binding<String>) {
        self.placeholder = placeholder
        self.identifier = identifier
        self._text = text
    }

    func makeCoordinator() -> Coordinator { Coordinator(text: $text) }

    func makeNSView(context: Context) -> ScheduleAccessibleTextField {
        let field = ScheduleAccessibleTextField()
        field.isBezeled = true
        field.bezelStyle = .roundedBezel
        field.font = .systemFont(ofSize: NSFont.systemFontSize)
        field.placeholderString = placeholder
        field.setAccessibilityIdentifier(identifier)
        field.setAccessibilityLabel(placeholder)
        field.delegate = context.coordinator
        field.onAccessibilityEdit = { [weak coordinator = context.coordinator] value in
            coordinator?.update(value)
        }
        return field
    }

    func updateNSView(_ field: ScheduleAccessibleTextField, context: Context) {
        context.coordinator.text = $text
        field.isEnabled = isEnabled
        if field.stringValue != text { field.stringValue = text }
    }

    final class Coordinator: NSObject, NSTextFieldDelegate {
        var text: Binding<String>
        init(text: Binding<String>) { self.text = text }
        func update(_ value: String) { text.wrappedValue = value }
        func controlTextDidChange(_ notification: Notification) {
            guard let field = notification.object as? NSTextField else { return }
            update(field.stringValue)
        }
    }
}

private final class ScheduleAccessibleTextField: NSTextField {
    var onAccessibilityEdit: ((String) -> Void)?

    override func setAccessibilityValue(_ value: Any?) {
        guard isEnabled, isEditable, let value = value as? String else { return }
        currentEditor()?.string = value
        stringValue = value
        onAccessibilityEdit?(value)
        NSAccessibility.post(element: self, notification: .valueChanged)
    }

    override nonisolated func accessibilitySetValue(_ value: Any?, forAttribute attribute: NSAccessibility.Attribute) {
        guard attribute == .value, let text = value as? String else {
            super.accessibilitySetValue(value, forAttribute: attribute)
            return
        }
        if Thread.isMainThread {
            MainActor.assumeIsolated { self.setAccessibilityValue(text) }
        } else {
            DispatchQueue.main.sync { self.setAccessibilityValue(text) }
        }
    }
}
