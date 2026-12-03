import AppKit
import SwiftUI

struct WorkspaceWizardView: View {
    let model: WorkspaceWizardModel
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        VStack(alignment: .leading, spacing: Space.l) {
            Text("选择工作空间").font(.system(size: 20, weight: .semibold))
            Picker("工作空间", selection: binding(\.mode)) {
                Text("按规约新建").tag(WorkspaceWizardModel.Mode.create)
                Text("挂已有目录").tag(WorkspaceWizardModel.Mode.mount)
                Text("不启用规约").tag(WorkspaceWizardModel.Mode.disabled)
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
                TextField("工作室目录名", text: binding(\.studio))
                    .accessibilityIdentifier("workspace-studio")
                TextField("Brief 路径，例如 studio/brief.md", text: binding(\.brief))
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
        if model.failure != nil { return "重试" }
        return model.mode == .mount ? "挂载并体检" : "创建工作空间"
    }

    private var explanation: String {
        switch model.mode {
        case .create: "生成 00–08 目录、规约文件、工作室和 brief。"
        case .mount: "只报告已有目录的问题，不修改其中内容。"
        case .disabled: "只建立工作室和 brief，不生成规约目录。"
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
        case "permission_denied": "目录权限不足。恢复权限后可以重试，也可以另选目录。"
        case "path_conflict": "同名文件已存在，或目录已有内容。请另选位置，或挂载已有目录。"
        case "path_not_found": "目录不存在，请重新选择。"
        default: "未能完成，请检查本机服务后重试。"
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
