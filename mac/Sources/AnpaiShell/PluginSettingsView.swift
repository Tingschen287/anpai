import AppKit
import SwiftUI

/// Plugin grants, runtime state and schedule plans, all read from and written
/// to the local service. The view owns no copy of a setting: the model reloads
/// from the service whenever the settings sheet opens.
struct PluginSettingsView: View {
    static let planAnchor = "schedule-editor"

    let model: PluginSettingsModel
    var onRevealPlan: () -> Void = {}
    @Environment(\.colorScheme) private var scheme
    @FocusState private var planKindFocused: Bool

    var body: some View {
        let dark = scheme == .dark
        let entries = model.settingsPlugins
        VStack(alignment: .leading, spacing: Space.m) {
            HStack {
                Text("插件").font(.system(size: 13, weight: .semibold))
                Spacer()
                Button {
                    Task { await model.reload() }
                } label: {
                    HStack(spacing: Space.xs) {
                        Text("重新读取")
                        LoadingSlot(owner: "plugins-read", reading: model.loading) {
                            ProgressView().controlSize(.small).accessibilityLabel("正在读取")
                        }
                        .frame(width: 16, height: 16)
                    }
                }
                .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                .disabled(model.loading)
            }
            if let issue = model.loadIssue {
                issueView(issue, dark: dark).accessibilityIdentifier("plugin-settings-error")
            }
            ForEach(entries) { entry in
                pluginRow(entry, dark: dark)
                if entry.id != entries.last?.id { Divider() }
            }
            if entries.isEmpty && model.loadIssue == nil && !model.loading {
                Text("还没有已安装插件").font(.system(size: 12))
                    .foregroundStyle(ShellPalette.soft(dark))
            }
            if !model.diagnosticPlugins.isEmpty {
                DisclosureGroup("诊断") {
                    ForEach(model.diagnosticPlugins) { entry in pluginRow(entry, dark: dark) }
                }
                .font(.system(size: 12))
            }
            ForEach(model.dirtyPluginIDs.filter { model.entry($0) == nil }, id: \.self) { id in
                if let issue = model.conflicts[id] { issueView(issue, dark: dark) }
            }

            Divider()
            planSection(dark: dark)
                .alert("定时计划还没保存",
                       isPresented: Binding(get: { model.showsPlanSwitchAlert },
                                            set: { if !$0 { model.cancelPlanSwitch() } })) {
                    Button("不保存，继续", role: .destructive) { model.discardAndSwitchPlan() }
                    Button("留在这里", role: .cancel) { model.cancelPlanSwitch() }
                        .keyboardShortcut(.defaultAction)
                } message: {
                    Text("切换计划会丢掉当前的改动。")
                }
        }
        .accessibilityElement(children: .contain)
        .accessibilityIdentifier("plugin-settings")
    }

    private func pluginRow(_ entry: PluginSettingsEntry, dark: Bool) -> some View {
        let enabled = model.draft(for: entry.id)?.enabled ?? entry.enabled
        let dirty = model.isDirty(entry.id)
        return VStack(alignment: .leading, spacing: Space.s) {
            HStack(alignment: .firstTextBaseline, spacing: Space.xs) {
                Text(entry.displayName).font(.system(size: 13, weight: .medium))
                if !entry.displayVersion.isEmpty {
                    Text("v" + entry.displayVersion).font(.system(size: 11))
                        .foregroundStyle(ShellPalette.soft(dark))
                }
                Spacer()
                if dirty {
                    Text("未保存").font(.system(size: 11))
                        .foregroundStyle(ShellPalette.blockedText(dark))
                        .accessibilityIdentifier("plugin-dirty-\(entry.id)")
                        .transition(Motion.insert(.standard))
                }
            }
            .animation(Motion.animation(.standard), value: dirty)

            HStack(spacing: Space.m) {
                Text("运行状态 · \(entry.runtimeLabel)")
                    .font(.system(size: 12))
                    .foregroundStyle(ShellPalette.soft(dark))
                Spacer()
                Toggle("启用插件", isOn: Binding(get: { enabled },
                                                set: { model.setEnabled(entry.id, $0) }))
                    .toggleStyle(.switch)
                    .controlSize(.small)
                    .accessibilityIdentifier("plugin-enabled-\(entry.id)")
                    .disabled(model.savingPluginChanges || model.busy.contains(entry.id))
            }

            if !entry.permissions.isEmpty {
                LazyVGrid(columns: [GridItem(.adaptive(minimum: 125), spacing: Space.s, alignment: .leading)],
                          alignment: .leading, spacing: Space.xs) {
                    ForEach(entry.permissions, id: \.self) { permission in
                        capability(permission, granted: model.grantIsEnabled(entry.id, permission), dark: dark)
                    }
                }
                DisclosureGroup("调整权限") {
                    VStack(alignment: .leading, spacing: Space.xs) {
                        ForEach(entry.permissions, id: \.self) { permission in
                            let granted = model.grantIsEnabled(entry.id, permission)
                            Toggle(PluginPermissionDisplay.name(permission), isOn: Binding(
                                get: { model.grantIsEnabled(entry.id, permission) },
                                set: { value in
                                    if value != model.grantIsEnabled(entry.id, permission) {
                                        model.toggleGrant(entry.id, permission)
                                    }
                                }
                            ))
                            .help(PluginPermissionDisplay.toggleHelp(permission, granted: granted))
                        }
                    }
                    .padding(.vertical, Space.xxs)
                }
                .font(.system(size: 12))
                .disabled(model.savingPluginChanges || model.busy.contains(entry.id))
            }
            if let issue = model.conflicts[entry.id] {
                issueView(issue, dark: dark)
            } else if entry.runtimeReason?.isEmpty == false {
                DisclosureGroup("详细") {
                    Text(entry.displayRuntime).textSelection(.enabled)
                }
                .font(.system(size: 11))
            }
        }
        .padding(.vertical, Space.xxs)
    }

    private func capability(_ permission: String, granted: Bool, dark: Bool) -> some View {
        let name = PluginPermissionDisplay.name(permission)
        return HStack(alignment: .firstTextBaseline, spacing: Space.xxs) {
            Image(systemName: "checkmark")
                .font(.system(size: 11, weight: .semibold))
                .opacity(granted ? 1 : 0)
            Text(name).font(.system(size: 12))
                .fixedSize(horizontal: false, vertical: true)
        }
        .foregroundStyle(granted ? ShellPalette.text(dark) : ShellPalette.soft(dark))
        .animation(Motion.animation(.micro), value: granted)
        .accessibilityElement(children: .ignore)
        .accessibilityLabel(name)
        .accessibilityValue(granted ? "已允许" : "未允许")
    }

    private func issueView(_ issue: PluginSettingsIssue, dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            Text(issue.message)
                .foregroundStyle(ShellPalette.blockedText(dark))
            if let detail = issue.detail {
                DisclosureGroup("详细") {
                    Text(verbatim: detail).textSelection(.enabled)
                }
                .foregroundStyle(ShellPalette.soft(dark))
            }
        }
        .font(.system(size: 12))
    }

    @ViewBuilder
    private func planSection(dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack {
                Text("定时").font(.system(size: 13, weight: .semibold))
                Spacer()
                Button("新建计划") { model.startNewPlan() }
                    .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    .disabled(model.scheduleSaving || model.planAwaitingConfirmation)
                    .accessibilityIdentifier("schedule-new")
            }
            ForEach(model.plans) { plan in
                HStack(alignment: .firstTextBaseline) {
                    VStack(alignment: .leading, spacing: 2) {
                        Text(plan.displayKind).font(.system(size: 12, weight: .medium))
                        Text(plan.scheduleLabel())
                            .font(.system(size: 11))
                            .foregroundStyle(ShellPalette.soft(dark))
                        Text(plan.displayConfirmedLabel)
                            .font(.system(size: 11))
                            .foregroundStyle(ShellPalette.soft(dark))
                    }
                    Spacer()
                    Button("改期") { model.beginPlanReschedule(plan.id) }
                        .buttonStyle(TextButtonStyle())
                        .font(.system(size: 12))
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
                    .id(Self.planAnchor)
                    .transition(Motion.insert(.standard))
                    .task(id: draft.id) {
                        await Task.yield()
                        guard !Task.isCancelled else { return }
                        onRevealPlan()
                        if draft.mode == .create { planKindFocused = true }
                    }
            }
            if let issue = model.planIssue, model.planValidationIssue == nil {
                issueView(issue, dark: dark)
                    .accessibilityIdentifier("schedule-message")
            }
        }
        .animation(Motion.animation(.standard), value: model.planDraft != nil)
    }

    @ViewBuilder
    private func planForm(_ draft: SchedulePlanDraft, dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            Picker("计划类型", selection: Binding(get: { model.planDraft?.kind ?? draft.kind },
                                          set: { model.updatePlanDraft(kind: $0) })) {
                ForEach(SchedulePlanDraft.kinds, id: \.self) {
                    Text(SchedulePlanPresentation.kind($0)).tag($0)
                }
            }
            .labelsHidden()
            .frame(width: 160)
            .disabled(draft.mode != .create)
            .focused($planKindFocused)
            .accessibilityIdentifier("schedule-kind")
            if let detail = SchedulePlanPresentation.detail(draft.kind) {
                Text(detail).font(.system(size: 11))
                    .foregroundStyle(ShellPalette.soft(dark))
            }
            if draft.mode == .reschedule, draft.timezone != TimeZone.current.identifier {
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
                        Picker("重复频率", selection: Binding(
                            get: { draft.form.frequency == .weekly ? "weekly" : "daily" },
                            set: { model.updatePlanSchedule(frequency: $0 == "weekly" ? .weekly : .daily) })) {
                            Text("每天").tag("daily")
                            Text("每周").tag("weekly")
                        }
                        .labelsHidden()
                        .frame(width: 80)
                        .accessibilityIdentifier("schedule-frequency")
                        if draft.form.frequency == .weekly {
                            Picker("星期", selection: Binding(get: { draft.form.weekday },
                                                          set: { model.updatePlanSchedule(weekday: $0) })) {
                                ForEach(0..<7, id: \.self) { weekday in
                                    Text("周\(["日", "一", "二", "三", "四", "五", "六"][weekday])").tag(weekday)
                                }
                            }
                            .labelsHidden()
                            .frame(width: 80)
                            .accessibilityIdentifier("schedule-weekday")
                            .transition(Motion.fade)
                        }
                        DatePicker("时间", selection: Binding(
                            get: {
                                Calendar.current.date(from: DateComponents(hour: draft.form.hour,
                                                                          minute: draft.form.minute))
                                    ?? Date(timeIntervalSince1970: 0)
                            },
                            set: { model.updatePlanSchedule(time: $0) }), displayedComponents: .hourAndMinute)
                            .labelsHidden()
                            .accessibilityIdentifier("schedule-time")
                    }
                    .animation(Motion.animation(.standard), value: draft.form.frequency == .weekly)
                } else {
                    Button("按天或按周设置") { model.useSimplePlanSchedule() }
                        .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                        .accessibilityIdentifier("schedule-use-simple")
                }
                DisclosureGroup("自定义时间", isExpanded: Binding(
                    get: { model.planMoreExpanded },
                    set: { model.setPlanMoreExpanded($0) })) {
                    ScheduleTextField("要写五段，例如 0 8 * * *", identifier: "schedule-expression",
                                      text: Binding(get: { model.planDraft?.schedule ?? draft.schedule },
                                                    set: { model.updateCustomPlanSchedule($0) }))
                        .frame(maxWidth: .infinity)
                }
                .font(.system(size: 11))
                .animation(Motion.animation(.standard), value: model.planMoreExpanded)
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
                Button {
                    Task { await model.savePlan() }
                } label: {
                    HStack(spacing: Space.xs) {
                        Text(model.planSaveTitle)
                        LoadingSlot(owner: "schedule-save", reading: model.scheduleSaving) {
                            ProgressView().controlSize(.small).accessibilityLabel("正在保存")
                        }
                        .frame(width: 16, height: 16)
                    }
                }
                .buttonStyle(ChatPrimaryButtonStyle())
                .controlSize(.small)
                .disabled(draft.mode == .edit || model.scheduleSaving)
                .accessibilityIdentifier("schedule-save")
                Button("取消") { model.cancelPlanDraft() }
                    .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    .controlSize(.small)
                    .accessibilityIdentifier("schedule-cancel")
            }
        }
        .disabled(model.scheduleSaving)
        .animation(Motion.animation(.standard), value: draft.form.frequency == .custom)
        .padding(.top, Space.xxs)
    }
}

struct PluginSettingsSaveBar: View {
    let model: PluginSettingsModel

    var body: some View {
        VStack(spacing: 0) {
            if !model.dirtyPluginIDs.isEmpty {
                VStack(spacing: 0) {
                    Divider()
                    HStack(spacing: Space.s) {
                        Text("\(model.dirtyPluginIDs.count) 个插件有未保存的改动")
                            .font(.system(size: 12))
                        Spacer()
                        Button("还原") { model.discardPluginChanges() }
                            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                            .accessibilityIdentifier("plugin-restore")
                        Button(model.savingPluginChanges ? "正在保存…" : model.pluginSaveTitle) {
                            Task { await model.savePluginChanges() }
                        }
                        .buttonStyle(ChatPrimaryButtonStyle())
                        .accessibilityIdentifier("plugin-save")
                    }
                    .disabled(model.savingPluginChanges || !model.busy.isEmpty)
                    .padding(Space.s)
                }
                .transition(Motion.insert(.standard))
            }
        }
        .animation(Motion.animation(.standard), value: model.dirtyPluginIDs.isEmpty)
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
