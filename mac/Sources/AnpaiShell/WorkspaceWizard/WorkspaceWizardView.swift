import AppKit
import SwiftUI

struct WorkspaceWizardView: View {
    let model: WorkspaceWizardModel
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        VStack(alignment: .leading, spacing: Space.l) {
            Text("选择工作空间").font(.system(size: 20, weight: .semibold))
            Picker("工作空间", selection: binding(\.mode)) {
                Text("新建全套目录").tag(WorkspaceWizardModel.Mode.create)
                Text("接入已有目录").tag(WorkspaceWizardModel.Mode.mount)
                Text("只建工作室").tag(WorkspaceWizardModel.Mode.disabled)
            }
            .pickerStyle(.inline)
            .labelsHidden()
            Text(explanation).foregroundStyle(ShellPalette.soft(scheme == .dark))
            HStack {
                TextField("工作空间目录", text: binding(\.path))
                    .accessibilityIdentifier("workspace-path")
                Button("选择…") { chooseDirectory() }
            }
            if model.mode != .mount {
                TextField("工作室", text: binding(\.studio))
                    .accessibilityIdentifier("workspace-studio")
                TextField("说明文件", text: binding(\.brief))
                    .accessibilityIdentifier("workspace-brief")
            }
            if let failure = model.failure {
                Text(message(for: failure.code)).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                    .accessibilityIdentifier("workspace-failure")
            }
            HStack {
                Button("暂不设置") { model.cancel() }
                    .keyboardShortcut(.cancelAction)
                    .accessibilityIdentifier("workspace-cancel")
                Spacer()
                if model.confirming { ProgressView().controlSize(.small) }
                Button(confirmTitle) {
                    Task {
                        guard model.presented else { return }
                        await model.confirm()
                    }
                }
                .keyboardShortcut(.defaultAction)
                .disabled(model.confirming || model.path.isEmpty
                          || (model.mode != .mount && (model.studio.isEmpty || model.brief.isEmpty)))
                .accessibilityIdentifier("workspace-confirm")
            }
        }
        .padding(Space.l)
        .frame(width: 520)
        .disabled(model.confirming)
        .background { WorkspaceWizardSheetTermination() }
    }

    private var confirmTitle: String {
        if model.failure != nil { return "再试一次" }
        return model.mode == .mount ? "接入这个目录" : "新建工作空间"
    }

    private var explanation: String {
        switch model.mode {
        case .create: "00 到 08 九个目录、说明文件、工作室"
        case .mount: "只检查，不改文件"
        case .disabled: "不建 00 到 08"
        }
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

    private func message(for code: String) -> String {
        switch code {
        case "permission_denied": "这里无法用作工作空间"
        case "path_conflict": model.mode == .mount ? "这里无法用作工作空间" : "没做成：这个目录里已经有东西，没有动它。可以改为接入，也可以另选一个目录。"
        case "path_not_found": "没做成：这个目录找不到了，可能被挪走或删掉了。"
        default: "没做成：原因没认出来"
        }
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
