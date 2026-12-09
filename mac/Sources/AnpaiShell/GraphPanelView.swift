import SwiftUI

struct GraphPanelView: View {
    let panel: PluginPanel
    let graph: GraphPanelStore
    let actions: PanelActionStore
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            Text(verbatim: panel.title).font(.system(size: 13, weight: .semibold))
            if graph.loading { ProgressView().controlSize(.small) }
            if let error = graph.error {
                Text(verbatim: error.message).foregroundStyle(ShellPalette.soft(scheme == .dark))
                if graph.authorized {
                    Button("刷新") { graph.reload() }.buttonStyle(.plain)
                }
            }
            if graph.authorized {
                LazyVStack(alignment: .leading, spacing: Space.xxs) {
                    ForEach(graph.projects) { project in
                        Button { graph.selectProject(project.id) } label: {
                            HStack {
                                Text(verbatim: project.displayName)
                                if project.short_name?.isEmpty == false {
                                    Text(verbatim: project.displayID).foregroundStyle(ShellPalette.soft(scheme == .dark))
                                }
                                if graph.projectID == project.id { Image(systemName: "checkmark") }
                            }
                        }.buttonStyle(.plain)
                    }
                }
                if let projectID = graph.projectID {
                    LazyVStack(alignment: .leading, spacing: Space.xxs) {
                        ForEach(graph.nodes) { node in
                            VStack(alignment: .leading, spacing: Space.xxs) {
                                HStack(spacing: Space.xs) {
                                    Button { graph.selectNode(node.id) } label: {
                                        HStack {
                                            Text(verbatim: node.displayName)
                                            if node.short_name?.isEmpty == false {
                                                Text(verbatim: node.displayID).foregroundStyle(ShellPalette.soft(scheme == .dark))
                                            }
                                            Text(verbatim: node.displayStatus).foregroundStyle(ShellPalette.soft(scheme == .dark))
                                            if let latest = node.latest_attempt { Text("尝试 \(latest)").foregroundStyle(ShellPalette.soft(scheme == .dark)) }
                                            if graph.nodeID == node.id { Image(systemName: "checkmark") }
                                        }
                                    }.buttonStyle(.plain)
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
                                        let request = PanelActionRequest.rerun(projectID: projectID, nodeID: node.id,
                                                                               expectedAttempt: latest)
                                        Button("重新运行") {
                                            actions.press(request) { graph.refreshNodes(for: projectID) }
                                        }
                                        .buttonStyle(.plain)
                                        .disabled(actions.isRunning(request.key))
                                        actionStatus(actions.phase(for: request)) {
                                            actions.retry(request) { graph.refreshNodes(for: projectID) }
                                        }
                                    }
                                }
                            }
                        }
                    }.padding(.leading, Space.s)
                }
                if let nodeID = graph.nodeID,
                   let latest = graph.nodes.first(where: { $0.id == nodeID })?.latest_attempt,
                   let selected = graph.attempt, latest > 0 {
                    Stepper(value: Binding(get: { selected }, set: { graph.selectAttempt($0) }), in: 1...latest) {
                        Text("尝试 \(selected)")
                    }
                    LazyVStack(alignment: .leading, spacing: Space.xxs) {
                        ForEach(graph.evidence) { item in
                            VStack(alignment: .leading, spacing: Space.xxs) {
                                Button { graph.selectEvidence(item.id) } label: {
                                    HStack {
                                        Text(verbatim: item.displayPath)
                                        if graph.evidenceID == item.id { Image(systemName: "checkmark") }
                                    }
                                }.buttonStyle(.plain)
                                Text(verbatim: "SHA-256: \(item.displayHash)")
                                    .textSelection(.enabled)
                                Text(graph.detail?.id == item.id ? "已核验" : "未核验")
                                    .foregroundStyle(ShellPalette.soft(scheme == .dark))
                            }
                        }
                    }
                }
            }
        }
        .font(.system(size: 12))
        .frame(maxWidth: .infinity, alignment: .leading)
        .task { await graph.run() }
    }

    @ViewBuilder private func actionStatus(_ phase: PanelActionPhase,
                                           retry: @escaping () -> Void) -> some View {
        switch phase {
        case .idle:
            EmptyView()
        case .running:
            Text("提交中…").font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark))
        case .succeeded(let result):
            HStack(spacing: Space.xxs) {
                Text(verbatim: result.message).font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                if result.status == "unknown" {
                    Button("核对本轮", action: retry).buttonStyle(.plain).font(.system(size: 11))
                }
            }
        case .failed(let failure):
            HStack(spacing: Space.xxs) {
                Text(verbatim: failure.message).font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                if !failure.isDefiniteNotStarted {
                    Button(failure.isRerunUnconfirmed ? "核对本轮" : "重试", action: retry)
                        .buttonStyle(.plain).font(.system(size: 11))
                }
            }
        }
    }
}
