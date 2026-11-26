import SwiftUI

struct GraphPanelView: View {
    let panel: PluginPanel
    let graph: GraphPanelStore

    private func display(_ value: String) -> String {
        String(String.UnicodeScalarView(value.unicodeScalars.filter {
            !CharacterSet.controlCharacters.contains($0)
        }.prefix(4096)))
    }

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
                                Text(verbatim: display(project.short_name?.isEmpty == false ? project.short_name! : project.id))
                                if project.short_name?.isEmpty == false {
                                    Text(verbatim: display(project.id)).foregroundStyle(.secondary)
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
                                    Text(verbatim: display(node.short_name?.isEmpty == false ? node.short_name! : node.id))
                                    if node.short_name?.isEmpty == false {
                                        Text(verbatim: display(node.id)).foregroundStyle(.secondary)
                                    }
                                    Text(verbatim: display(node.status)).foregroundStyle(.secondary)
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
                                        Text(verbatim: display(item.path))
                                        if graph.evidenceID == item.id { Image(systemName: "checkmark") }
                                    }
                                }.buttonStyle(.plain)
                                Text(verbatim: "SHA-256: \(item.submitted_sha256)")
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
