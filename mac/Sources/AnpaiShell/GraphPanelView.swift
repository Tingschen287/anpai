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
    var message: String { "会开第 \(attempt + 1) 轮，之前的记录和证据都会保留。" }

    /// Same project, and the node still waits for rework at the attempt that was asked about.
    func stillAsked(projectID current: String?, nodes: [GraphNode]) -> Bool {
        guard current == projectID, let node = nodes.first(where: { $0.id == nodeID }) else { return false }
        return node.status == "rework" && node.latest_attempt == attempt
    }
}

private struct GraphEvidenceSlotOwner: Hashable {
    let project: String?
    let node: String?
    let attempt: Int?
    let evidence: String?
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
                    Text(verbatim: failure.error.shownMessage)
                        .foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                    Button("重新读取") { graph.reread() }.buttonStyle(TextButtonStyle()).fixedSize()
                }
            default:
                EmptyView()
            }
        }
    }

    @ViewBuilder private var projectList: some View {
        LoadingSlot(owner: panel.id, reading: graph.projects.isEmpty && graph.reading == .projects) {
            Text("正在读取…").foregroundStyle(soft)
        } content: {
            if graph.projects.isEmpty {
                if graph.failure == nil { Text("还没有项目").foregroundStyle(soft) }
            } else {
                projectRows
            }
        }
    }

    private var projectRows: some View {
        LazyVStack(alignment: .leading, spacing: Space.xxs) {
            ForEach(graph.projects) { project in
                Button { graph.selectProject(project.id) } label: {
                    HStack {
                        Text(verbatim: project.displayName).graphRefreshFade(project.displayName)
                        if project.short_name?.isEmpty == false {
                            Text(verbatim: project.displayID).foregroundStyle(soft)
                        }
                        if graph.projectID == project.id { Image(systemName: "checkmark") }
                    }
                }.buttonStyle(RowButtonStyle())
            }
        }
    }

    private func nodeList(_ projectID: String) -> some View {
        LoadingSlot(owner: projectID, reading: graph.nodes.isEmpty && graph.reading == .nodes) {
            Text("正在读取…").foregroundStyle(soft)
        } content: {
            if graph.nodes.isEmpty {
                if graph.failure == nil { Text("还没有节点").foregroundStyle(soft) }
            } else {
                LazyVStack(alignment: .leading, spacing: Space.xxs) {
                    ForEach(graph.nodes) { node in nodeRow(node, projectID) }
                }
            }
        }
        .padding(.leading, Space.s)
    }

    /// The node and its rerun button, and under them what became of the last press, on a line of its own.
    private func nodeRow(_ node: GraphNode, _ projectID: String) -> some View {
        let request = rerunRequest(node, projectID)
        return VStack(alignment: .leading, spacing: Space.xxs) {
            HStack(spacing: Space.xs) {
                Button { graph.selectNode(node.id) } label: {
                    HStack(alignment: .top, spacing: Space.xs) {
                        Circle().fill(nodeColor(node.status))
                            .frame(width: 8, height: 8).padding(.top, 3)
                            .accessibilityHidden(true)
                        VStack(alignment: .leading, spacing: Space.xxs) {
                            Text(verbatim: node.displayName)
                                .fontWeight(.medium).graphRefreshFade(node.displayName)
                            HStack(spacing: Space.xxs) {
                                Text(verbatim: node.displayStatus).graphRefreshFade(node.displayStatus)
                                if let latest = node.latest_attempt, latest > 0 {
                                    Text("·").accessibilityHidden(true)
                                    Text("第 \(latest) 轮").graphRefreshFade(latest)
                                }
                            }
                            .font(.system(size: 11.5)).foregroundStyle(soft)
                        }
                        Spacer(minLength: 0)
                        if graph.nodeID == node.id { Image(systemName: "checkmark").accessibilityLabel("已选中") }
                    }
                    .padding(.vertical, Space.xxs)
                    .frame(maxWidth: .infinity, alignment: .leading)
                }.buttonStyle(RowButtonStyle())
                rerunButton(node, projectID).fixedSize()
            }
            if let request {
                GraphActionStatus(phase: actions.phase(for: request)) {
                    actions.retry(request) { graph.refreshNodes(for: projectID) }
                }
            }
        }
    }

    private func nodeColor(_ state: String) -> Color {
        let dark = scheme == .dark
        switch state {
        case "accepted": return ChatTone.success.text(dark: dark)
        case "running", "ready": return ChatTone.pending.text(dark: dark)
        case "submitted", "rework", "blocked": return ChatTone.warning.text(dark: dark)
        case "failed": return ChatTone.failure.text(dark: dark)
        default: return soft
        }
    }

    /// The rerun this row speaks about: one still unsettled, else the one its button would send.
    private func rerunRequest(_ node: GraphNode, _ projectID: String) -> PanelActionRequest? {
        if let pending = actions.pendingRerun(projectID: projectID, nodeID: node.id,
                                              status: node.status,
                                              latestAttempt: node.latest_attempt) {
            return pending
        }
        if let attempt = node.recoverableRerunAttempt {
            return .rerun(projectID: projectID, nodeID: node.id, expectedAttempt: attempt)
        }
        if let latest = node.latest_attempt, node.status == "rework" {
            return .rerun(projectID: projectID, nodeID: node.id, expectedAttempt: latest)
        }
        return nil
    }

    /// No button while a press is unsettled: the status line carries its retry.
    @ViewBuilder private func rerunButton(_ node: GraphNode, _ projectID: String) -> some View {
        if actions.pendingRerun(projectID: projectID, nodeID: node.id, status: node.status,
                                latestAttempt: node.latest_attempt) != nil {
            EmptyView()
        } else if let attempt = node.recoverableRerunAttempt {
            let request = PanelActionRequest.rerun(projectID: projectID, nodeID: node.id,
                                                   expectedAttempt: attempt)
            Button("核对本轮") {
                actions.press(request) { graph.refreshNodes(for: projectID) }
            }
            .buttonStyle(TextButtonStyle())
            .disabled(actions.isRunning(request.key))
        } else if let latest = node.latest_attempt, node.status == "rework" {
            let asked = GraphRerunQuestion(projectID: projectID, node: node, attempt: latest)
            // A rerun cannot be taken back: the button only asks; the dialog sends.
            Button("重新运行") { question = asked }
                .buttonStyle(TextButtonStyle())
                .disabled(actions.isRunning(asked.request.key))
        }
    }

    @ViewBuilder private var evidenceSection: some View {
        if let nodeID = graph.nodeID,
           let node = graph.nodes.first(where: { $0.id == nodeID }),
           let latest = node.latest_attempt, latest > 0, let selected = graph.attempt {
            if node.allowsRoundSelection {
                Stepper(value: Binding(get: { selected }, set: { graph.selectAttempt($0) }), in: 1...latest) {
                    Text("第 \(selected) 轮")
                        .contentTransition(Motion.content(.number(Double(selected))))
                        .animation(Motion.animation(.micro), value: selected)
                        .id(nodeID)
                }
            } else {
                Text("第 1 轮").foregroundStyle(soft)
            }
            LoadingSlot(owner: GraphEvidenceSlotOwner(project: graph.projectID, node: nodeID,
                                                      attempt: selected, evidence: nil),
                        reading: graph.evidence.isEmpty && graph.reading == .evidence) {
                Text("正在读取…").foregroundStyle(soft)
            } content: {
                if graph.evidence.isEmpty {
                    if graph.failure == nil { Text("这一轮还没有证据").foregroundStyle(soft) }
                } else {
                    LazyVStack(alignment: .leading, spacing: Space.xxs) {
                        ForEach(graph.evidence) { item in evidenceRow(item) }
                    }
                }
            }
            if graph.evidenceGone { Text("这一轮里已经没有刚才打开的那份证据").foregroundStyle(soft) }
        }
    }

    private func evidenceRow(_ item: GraphEvidence) -> some View {
        VStack(alignment: .leading, spacing: Space.xxs) {
            Button { graph.selectEvidence(item.id) } label: {
                HStack {
                    Text(verbatim: item.displayName).graphRefreshFade(item.displayName)
                    if graph.evidenceID == item.id { Image(systemName: "checkmark") }
                }
            }.buttonStyle(RowButtonStyle())
            verificationSlot(item, open: graph.evidenceID == item.id)
        }
    }

    private func verificationSlot(_ item: GraphEvidence, open: Bool) -> some View {
        VStack(alignment: .leading, spacing: 0) {
            if open { verification(item).transition(Motion.fade) }
        }
        .animation(Motion.animation(.fade), value: open)
    }

    /// Only the opened evidence says anything about its check (G4).
    private func verification(_ item: GraphEvidence) -> some View {
        LoadingSlot(owner: GraphEvidenceSlotOwner(project: graph.projectID, node: graph.nodeID,
                                                  attempt: graph.attempt, evidence: item.id),
                    reading: graph.detail?.id != item.id && graph.reading == .detail) {
            Text("正在核验…").foregroundStyle(soft)
        } content: {
            if let detail = graph.detail, detail.id == item.id {
                Text("和提交时一致").foregroundStyle(soft)
                Text(verbatim: item.displayPath).textSelection(.enabled)
                HStack(spacing: Space.xs) {
                    CopyFeedbackButton(title: "复制路径", text: item.displayPath)
                    if item.isDirectory { Text("目录").foregroundStyle(soft) }
                }
                hashDetail(item)
            } else if let failure = graph.failure, failure.place == .read(.detail) {
                Text(verbatim: failure.error.shownMessage)
                    .foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                Button("重新读取") { graph.reread() }.buttonStyle(TextButtonStyle())
                if failure.error == .evidenceChanged { hashDetail(item) }
            }
        }
    }

    private func hashDetail(_ item: GraphEvidence) -> some View {
        DisclosureGroup("详细") {
            Text(verbatim: "SHA-256: \(item.displayHash)").textSelection(.enabled)
        }
        .foregroundStyle(soft)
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
}

/// What became of a rerun press: one line high in every state, so going from one to the next never moves
/// the rows below (the line itself arriving does, once). The words fade from one state to the next; the retry button comes and goes at once. A sentence too
/// long for the column is cut at its end and shown whole on hover.
struct GraphActionStatus: View {
    let phase: PanelActionPhase
    let retry: () -> Void
    @Environment(\.colorScheme) private var scheme

    private var retryTitle: String? {
        switch phase {
        case .idle, .running: nil
        case .succeeded(let result): result.status == "unknown" ? "核对本轮" : nil
        case .failed(let failure):
            failure.isDefiniteNotStarted ? nil : failure.isRerunUnconfirmed ? "核对本轮" : "再试一次"
        }
    }

    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            if let message = phase.statusMessage {
                HStack(spacing: Space.xxs) {
                    Text(verbatim: message)
                        .foregroundStyle(ShellPalette.soft(scheme == .dark))
                        .lineLimit(1)
                        .help(message)
                        .contentTransition(Motion.content(.text))
                        .animation(Motion.animation(.micro), value: message)
                    if let retryTitle {
                        Button(retryTitle, action: retry).buttonStyle(TextButtonStyle()).fixedSize()
                    }
                }
                .font(.system(size: 11))
                .transition(Motion.insert(.micro))
            }
        }
        .animation(Motion.animation(.micro), value: phase.statusMessage != nil)
    }
}

private extension View {
    /// A value a refresh may change in place (D6): the new words fade over the old ones. It hangs on the
    /// words alone, so rows, ticks and another project's list never animate.
    func graphRefreshFade<Value: Equatable>(_ value: Value) -> some View {
        contentTransition(Motion.content(.text)).animation(Motion.animation(.micro), value: value)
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
                    Button("去设置") { openSettings(.plugins) }.buttonStyle(TextButtonStyle())
                }
            }
        }
    }
}
