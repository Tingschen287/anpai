import AppKit
import SwiftUI

/// The one question before a rerun, which opens a new attempt that cannot be
/// taken back (G2). The exact click is captured when asked; it is sent only
/// while the node still offers that same rerun.
struct GraphRerunQuestion: Identifiable, Equatable {
    let request: PanelActionRequest
    let projectID: String
    let nodeID: String
    let name: String
    let attempt: Int

    init(projectID: String, node: GraphNode, attempt: Int) {
        self.projectID = projectID
        nodeID = node.id
        name = node.displayName
        self.attempt = attempt
        request = .rerun(projectID: projectID, nodeID: node.id, expectedAttempt: attempt)
    }

    var id: PanelActionKey { request.key }
    var title: String { "重新运行「\(name)」？" }
    var message: String { "会开第 \(attempt + 1) 轮。" }

    /// Same project, and the node still waits for rework at the attempt that was asked about.
    func stillAsked(projectID current: String?, nodes: [GraphNode]) -> Bool {
        guard current == projectID, let node = nodes.first(where: { $0.id == nodeID }) else { return false }
        return node.status == "rework" && node.latest_attempt == attempt
    }
}

struct GraphPanelView: View {
    let panel: PluginPanel
    let graph: GraphPanelStore
    let actions: PanelActionStore
    var openSettings: ((SettingsSection) -> Void)? = nil
    @State private var question: GraphRerunQuestion?
    @Environment(\.colorScheme) private var scheme

    private var soft: Color { ShellPalette.soft(scheme == .dark) }

    var body: some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            Text(verbatim: panel.title).font(.system(size: 13, weight: .semibold))
            // Back in the window: nothing read earlier shows until access is checked again.
            if !graph.suspended {
                failureLine
                if graph.authorized {
                    projectList
                    if let projectID = graph.projectID { nodeList(projectID) }
                    evidenceSection
                }
            }
        }
        .font(.system(size: 12))
        .frame(maxWidth: .infinity, alignment: .leading)
        .task { await graph.run() }
        .alert(question?.title ?? "", isPresented: Binding(get: { question != nil }, set: { if !$0 { question = nil } }),
               presenting: question) { asked in
            Button("重新运行") { confirm(asked) }
            Button("取消", role: .cancel) { question = nil }
        } message: { asked in
            Text(verbatim: asked.message)
        }
        .onChange(of: graph.nodes) { _, _ in dropStaleQuestion() }
        .onChange(of: graph.projectID) { _, _ in dropStaleQuestion() }
        .onChange(of: graph.authorized) { _, _ in dropStaleQuestion() }
    }

    @ViewBuilder private var failureLine: some View {
        if let failure = graph.failure {
            switch failure.place {
            case .access:
                GraphAccessLine(graph: graph, openSettings: openSettings)
            case .read(let layer) where layer != .detail:
                HStack(spacing: Space.xs) {
                    Text(verbatim: failure.error.shownMessage).foregroundStyle(soft)
                    Button("重新读取") { graph.reread() }.buttonStyle(.plain)
                }
            default:
                EmptyView()
            }
        }
    }

    @ViewBuilder private var projectList: some View {
        if graph.projects.isEmpty {
            if graph.reading == .projects {
                ReadingSlot("正在读取…")
            } else if graph.failure == nil {
                Text("还没有项目").foregroundStyle(soft)
            }
        } else {
            LazyVStack(alignment: .leading, spacing: Space.xxs) {
                ForEach(graph.projects) { project in
                    Button { graph.selectProject(project.id) } label: {
                        HStack {
                            Text(verbatim: project.displayName)
                            if project.short_name?.isEmpty == false {
                                Text(verbatim: project.displayID).foregroundStyle(soft)
                            }
                            if graph.projectID == project.id { Image(systemName: "checkmark") }
                        }
                    }.buttonStyle(.plain)
                }
            }
        }
    }

    @ViewBuilder private func nodeList(_ projectID: String) -> some View {
        if graph.nodes.isEmpty {
            if graph.reading == .nodes {
                ReadingSlot("正在读取…").padding(.leading, Space.s)
            } else if graph.failure == nil {
                Text("还没有节点").foregroundStyle(soft).padding(.leading, Space.s)
            }
        } else {
            LazyVStack(alignment: .leading, spacing: Space.xxs) {
                ForEach(graph.nodes) { node in nodeRow(node, projectID) }
            }.padding(.leading, Space.s)
        }
    }

    private func nodeRow(_ node: GraphNode, _ projectID: String) -> some View {
        HStack(spacing: Space.xs) {
            Button { graph.selectNode(node.id) } label: {
                HStack {
                    Text(verbatim: node.displayName)
                    if node.short_name?.isEmpty == false {
                        Text(verbatim: node.displayID).foregroundStyle(soft)
                    }
                    Text(verbatim: node.displayStatus).foregroundStyle(soft)
                    if let latest = node.latest_attempt { Text("第 \(latest) 轮").foregroundStyle(soft) }
                    if graph.nodeID == node.id { Image(systemName: "checkmark") }
                }
            }.buttonStyle(.plain)
            rerunControls(node, projectID)
        }
    }

    @ViewBuilder private func rerunControls(_ node: GraphNode, _ projectID: String) -> some View {
        if let request = actions.pendingRerun(projectID: projectID, nodeID: node.id,
                                              status: node.status,
                                              latestAttempt: node.latest_attempt) {
            actionStatus(actions.phase(for: request)) {
                actions.retry(request) { graph.refreshNodes(for: projectID) }
            }
        } else if let attempt = node.recoverableRerunAttempt {
            let request = PanelActionRequest.rerun(projectID: projectID, nodeID: node.id,
                                                   expectedAttempt: attempt)
            Button("核对本轮") {
                actions.press(request) { graph.refreshNodes(for: projectID) }
            }
            .buttonStyle(.plain)
            .disabled(actions.isRunning(request.key))
            actionStatus(actions.phase(for: request)) {
                actions.retry(request) { graph.refreshNodes(for: projectID) }
            }
        } else if let latest = node.latest_attempt, node.status == "rework" {
            let asked = GraphRerunQuestion(projectID: projectID, node: node, attempt: latest)
            // A rerun cannot be taken back: the button only asks; the dialog sends.
            Button("重新运行") { question = asked }
                .buttonStyle(.plain)
                .disabled(actions.isRunning(asked.request.key))
            actionStatus(actions.phase(for: asked.request)) {
                actions.retry(asked.request) { graph.refreshNodes(for: projectID) }
            }
        }
    }

    @ViewBuilder private var evidenceSection: some View {
        if let nodeID = graph.nodeID,
           let latest = graph.nodes.first(where: { $0.id == nodeID })?.latest_attempt,
           let selected = graph.attempt, latest > 0 {
            Stepper(value: Binding(get: { selected }, set: { graph.selectAttempt($0) }), in: 1...latest) {
                Text("第 \(selected) 轮")
            }
            if graph.evidence.isEmpty {
                if graph.reading == .evidence {
                    ReadingSlot("正在读取…")
                } else if graph.failure == nil {
                    Text("这一轮还没有证据").foregroundStyle(soft)
                }
            } else {
                LazyVStack(alignment: .leading, spacing: Space.xxs) {
                    ForEach(graph.evidence) { item in evidenceRow(item) }
                }
            }
            if graph.evidenceGone { Text("这一轮里已经没有刚才打开的那份证据").foregroundStyle(soft) }
        }
    }

    private func evidenceRow(_ item: GraphEvidence) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            Button { graph.selectEvidence(item.id) } label: {
                HStack {
                    Text(verbatim: item.displayName)
                    if graph.evidenceID == item.id { Image(systemName: "checkmark") }
                }
            }.buttonStyle(.plain)
            if graph.evidenceID == item.id { verification(item) }
        }
    }

    /// Only the opened evidence says anything about its check (G4).
    @ViewBuilder private func verification(_ item: GraphEvidence) -> some View {
        if let detail = graph.detail, detail.id == item.id {
            Text("和提交时一致").foregroundStyle(soft)
            HStack(spacing: Space.xs) {
                Text(verbatim: item.displayPath).textSelection(.enabled)
                if item.isDirectory { Text("（目录）").foregroundStyle(soft) }
                Button("拷贝路径") { copy(item.displayPath) }.buttonStyle(.plain)
            }
            hashDetail(item)
        } else if graph.reading == .detail {
            ReadingSlot("正在核验…")
        } else if let failure = graph.failure, failure.place == .read(.detail) {
            Text(verbatim: failure.error.shownMessage).foregroundStyle(soft)
            if failure.error == .evidenceChanged { hashDetail(item) }
        }
    }

    private func hashDetail(_ item: GraphEvidence) -> some View {
        DisclosureGroup("详细") {
            Text(verbatim: "SHA-256: \(item.displayHash)").textSelection(.enabled)
        }
        .foregroundStyle(soft)
    }

    private func copy(_ text: String) {
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(text, forType: .string)
    }

    /// Every way out of the question clears it: an answer, a dismissal, or the
    /// node, project or access moving on while it is open.
    private func dropStaleQuestion() {
        if let asked = question, !(graph.authorized && asked.stillAsked(projectID: graph.projectID, nodes: graph.nodes)) {
            question = nil
        }
    }

    private func confirm(_ asked: GraphRerunQuestion) {
        question = nil
        guard graph.authorized, asked.stillAsked(projectID: graph.projectID, nodes: graph.nodes) else { return }
        let projectID = asked.projectID
        actions.press(asked.request) { graph.refreshNodes(for: projectID) }
    }

    @ViewBuilder private func actionStatus(_ phase: PanelActionPhase,
                                           retry: @escaping () -> Void) -> some View {
        switch phase {
        case .idle:
            EmptyView()
        case .running:
            Text("提交中…").font(.system(size: 11)).foregroundStyle(soft)
        case .succeeded(let result):
            HStack(spacing: Space.xxs) {
                Text(verbatim: result.message).font(.system(size: 11)).foregroundStyle(soft)
                if result.status == "unknown" {
                    Button("核对本轮", action: retry).buttonStyle(.plain).font(.system(size: 11))
                }
            }
        case .failed(let failure):
            HStack(spacing: Space.xxs) {
                Text(verbatim: failure.message).font(.system(size: 11)).foregroundStyle(soft)
                if !failure.isDefiniteNotStarted {
                    Button(failure.isRerunUnconfirmed ? "核对本轮" : "再试一次", action: retry)
                        .buttonStyle(.plain).font(.system(size: 11))
                }
            }
        }
    }
}

/// 项目访问已关闭, with 去设置 when settings can open it again. The panel shows
/// it; so does the right column alone once the service has hidden the panel.
struct GraphAccessLine: View {
    let graph: GraphPanelStore
    var openSettings: ((SettingsSection) -> Void)? = nil
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        if let failure = graph.failure, case .access(let fixable) = failure.place {
            HStack(spacing: Space.xs) {
                Text(verbatim: failure.error.shownMessage).foregroundStyle(ShellPalette.soft(scheme == .dark))
                if fixable, failure.error == .forbidden, let openSettings {
                    Button("去设置") { openSettings(.plugins) }.buttonStyle(.plain)
                }
            }
        }
    }
}

/// A layer being read for the first time stays an empty slot for 300 ms and
/// only then says so, so a quick read never flashes (audit 10.5).
private struct ReadingSlot: View {
    let text: String
    @State private var shown = false
    @Environment(\.colorScheme) private var scheme

    init(_ text: String) { self.text = text }

    var body: some View {
        Text(verbatim: shown ? text : " ")
            .foregroundStyle(ShellPalette.soft(scheme == .dark))
            .task {
                do { try await Task.sleep(for: .milliseconds(300)) } catch { return }
                shown = true
            }
    }
}
