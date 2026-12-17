import AppKit
import SwiftUI

struct WorkspaceWizardView: View {
    let model: WorkspaceWizardModel
    @Environment(\.colorScheme) private var scheme

    private let fieldWidth: CGFloat = 520

    var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: Space.l) {
            Text("选择工作空间").font(.system(size: 20, weight: .semibold))
            VStack(alignment: .leading, spacing: Space.s) {
                Picker("工作空间", selection: binding(\.mode)) {
                    ForEach(WorkspaceWizardModel.Mode.allCases, id: \.self) { mode in
                        Text(mode.title).tag(mode)
                    }
                }
                .pickerStyle(.inline)
                .labelsHidden()
                Text(model.mode.explanation)
                    .foregroundStyle(ShellPalette.soft(dark))
                    .contentTransition(Motion.content(.text))
                    .animation(Motion.animation(.micro), value: model.mode)
            }

            VStack(alignment: .leading, spacing: Space.s) {
                VStack(alignment: .leading, spacing: Space.xxs) {
                    fieldLabel("目录位置")
                    HStack {
                        TextField("目录位置", text: binding(\.path))
                            .labelsHidden()
                            .accessibilityIdentifier("workspace-path")
                        Button("选择…") { chooseDirectory() }
                            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                    }
                }
                if model.mode.needsWorkFiles {
                    VStack(alignment: .leading, spacing: Space.s) {
                        field("工作目录", binding(\.studio), identifier: "workspace-studio")
                        field("员工说明文件", binding(\.brief), identifier: "workspace-brief")
                    }
                    .transition(Motion.insert(.standard))
                }
            }
            .animation(Motion.animation(.standard), value: model.mode.needsWorkFiles)

            VStack(alignment: .leading, spacing: Space.xs) {
                if let failure = model.failure {
                    Text(failure.message)
                        .foregroundStyle(ShellPalette.blockedText(dark))
                        .accessibilityIdentifier("workspace-failure")
                        .transition(Motion.insert(.micro))
                }
                Text("以后可在「设置 → 工作空间」里再设。")
                    .font(.system(size: 12))
                    .foregroundStyle(ShellPalette.soft(dark))
            }
            .animation(Motion.animation(.micro), value: model.failure)

            HStack {
                Button("暂不设置") { model.deferSetup() }
                    .buttonStyle(ChatSecondaryButtonStyle())
                    .keyboardShortcut(.cancelAction)
                    .accessibilityIdentifier("workspace-cancel")
                Spacer()
                LoadingSlot(owner: "workspace-confirm", reading: model.confirming) {
                    ProgressView().controlSize(.small).accessibilityLabel("正在设置")
                }
                Button(model.failure == nil ? model.mode.confirmTitle : "再试一次") {
                    Task {
                        guard model.presented else { return }
                        await model.confirm()
                    }
                }
                .buttonStyle(ChatPrimaryButtonStyle())
                .keyboardShortcut(.defaultAction)
                .disabled(!model.canConfirm)
                .accessibilityIdentifier("workspace-confirm")
            }
        }
        .padding(Space.l)
        .frame(width: fieldWidth)
        .disabled(model.confirming)
        .interactiveDismissDisabled(model.confirming)
        .background { WorkspaceWizardSheetTermination() }
    }

    private func field(_ title: String, _ value: Binding<String>, identifier: String) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            fieldLabel(title)
            TextField(title, text: value)
                .labelsHidden()
                .accessibilityIdentifier(identifier)
        }
    }

    private func fieldLabel(_ title: String) -> some View {
        Text(title).font(.system(size: 12, weight: .medium)).accessibilityHidden(true)
    }

    private func binding(_ keyPath: KeyPath<WorkspaceWizardModel, String>) -> Binding<String> {
        Binding(get: { model[keyPath: keyPath] }, set: { value in
            var values = [model.path, model.studio, model.brief]
            if keyPath == \WorkspaceWizardModel.path { values[0] = value }
            if keyPath == \WorkspaceWizardModel.studio { values[1] = value }
            if keyPath == \WorkspaceWizardModel.brief { values[2] = value }
            model.select(model.mode, path: values[0], studio: values[1], brief: values[2])
        })
    }

    private func binding(_ keyPath: KeyPath<WorkspaceWizardModel, WorkspaceWizardModel.Mode>) -> Binding<WorkspaceWizardModel.Mode> {
        Binding(get: { model[keyPath: keyPath] }, set: {
            model.select($0, path: model.path, studio: model.studio, brief: model.brief)
        })
    }

    private func chooseDirectory() {
        let panel = NSOpenPanel()
        panel.canChooseDirectories = true
        panel.canChooseFiles = false
        panel.allowsMultipleSelection = false
        guard panel.runModal() == .OK, let url = panel.url else { return }
        model.select(model.mode, path: url.path, studio: model.studio, brief: model.brief)
    }
}

@MainActor
protocol WorkspaceWizardSheetWindow: AnyObject {
    var preventsApplicationTerminationWhenModal: Bool { get set }
}

extension NSWindow: WorkspaceWizardSheetWindow {}

struct WorkspaceWizardSheetTermination: NSViewRepresentable {
    func makeNSView(context: Context) -> NSView { WindowObserver() }
    func updateNSView(_ nsView: NSView, context: Context) {}

    static func allowTermination(in window: any WorkspaceWizardSheetWindow) {
        // Only confirmed settings are persisted. This sheet has no draft to save before Quit.
        window.preventsApplicationTerminationWhenModal = false
    }

    private final class WindowObserver: NSView {
        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            if let window { WorkspaceWizardSheetTermination.allowTermination(in: window) }
        }
    }
}
