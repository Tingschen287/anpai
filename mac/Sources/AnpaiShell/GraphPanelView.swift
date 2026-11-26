import SwiftUI

struct GraphPanelView: View {
    let panel: PluginPanel
    let graph: GraphPanelStore

    var body: some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            Text(verbatim: panel.title).font(.system(size: 13, weight: .semibold))
            if graph.loading { ProgressView().controlSize(.small) }
            if let error = graph.error {
                Text(verbatim: error.message).foregroundStyle(.secondary)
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
                                    Text(verbatim: project.displayID).foregroundStyle(.secondary)
                                }
                                if graph.projectID == project.id { Image(systemName: "checkmark") }
                            }
                        }.buttonStyle(.plain)
                    }
                }
                if graph.projectID != nil {
                    LazyVStack(alignment: .leading, spacing: Space.xxs) {
                        ForEach(graph.nodes) { node in
                            Button { graph.selectNode(node.id) } label: {
                                HStack {
                                    Text(verbatim: node.displayName)
                                    if node.short_name?.isEmpty == false {
                                        Text(verbatim: node.displayID).foregroundStyle(.secondary)
                                    }
                                    Text(verbatim: node.displayStatus).foregroundStyle(.secondary)
                                    if let latest = node.latest_attempt { Text("尝试 \(latest)").foregroundStyle(.secondary) }
                                    if graph.nodeID == node.id { Image(systemName: "checkmark") }
                                }
                            }.buttonStyle(.plain)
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
                                    .foregroundStyle(.secondary)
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
}
