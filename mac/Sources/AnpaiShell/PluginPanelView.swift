import SwiftUI

/// Preserve every node and its order even when a plugin sends an orphan,
/// duplicate ID or a cycle. A node is displayed at most once.
struct PanelTreeRow: Equatable {
    let index: Int
    let depth: Int

    static func flatten(_ nodes: [PluginPanel.TreeNode]) -> [PanelTreeRow] {
        let ids = Set(nodes.map(\.id))
        var children: [String: [Int]] = [:]
        for (index, node) in nodes.enumerated() {
            if let parent = node.parentID { children[parent, default: []].append(index) }
        }
        let roots = nodes.indices.filter { nodes[$0].parentID.map { !ids.contains($0) } ?? true }
        var visited: Set<Int> = [], expanded: Set<String> = [], result: [PanelTreeRow] = []
        for root in roots + Array(nodes.indices) where !visited.contains(root) {
            var stack: [(Int, Int)] = [(root, 0)]
            while let (index, depth) = stack.popLast() {
                guard visited.insert(index).inserted else { continue }
                result.append(PanelTreeRow(index: index, depth: depth))
                if expanded.insert(nodes[index].id).inserted {
                    for child in (children[nodes[index].id] ?? []).reversed() where !visited.contains(child) {
                        stack.append((child, depth + 1))
                    }
                }
            }
        }
        return result
    }
}

struct PluginPanelView: View {
    let panel: PluginPanel
    let actions: PanelActionStore
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            Text(verbatim: panel.title).font(.system(size: 13, weight: .semibold))
            content.font(.system(size: 12))
            if panel.isTruncated {
                Text(verbatim: "内容已截断").font(.system(size: 11)).foregroundStyle(ShellPalette.soft(scheme == .dark))
            }
        }
        .frame(maxWidth: .infinity, alignment: .leading)
    }

    @ViewBuilder private var content: some View {
        switch panel.content {
        case .list(let items):
            VStack(alignment: .leading, spacing: Space.xxs) {
                ForEach(Array(items.enumerated()), id: \.offset) { _, item in
                    Text(verbatim: item.label)
                }
            }
        case .tree(let nodes):
            VStack(alignment: .leading, spacing: Space.xxs) {
                ForEach(PanelTreeRow.flatten(nodes), id: \.index) { row in
                    Text(verbatim: nodes[row.index].label)
                        .padding(.leading, CGFloat(min(row.depth, 8)) * 10)
                }
            }
        case .table(let columns, let rows):
            ScrollView(.horizontal) {
                Grid(alignment: .leading, horizontalSpacing: Space.m, verticalSpacing: Space.xxs) {
                    GridRow {
                        ForEach(Array(columns.enumerated()), id: \.offset) { _, value in
                            Text(verbatim: value).fontWeight(.semibold)
                        }
                    }
                    ForEach(Array(rows.enumerated()), id: \.offset) { _, row in
                        GridRow {
                            ForEach(Array(row.enumerated()), id: \.offset) { _, value in
                                Text(verbatim: value)
                            }
                        }
                    }
                }
            }
        case .kv(let entries):
            Grid(alignment: .leading, horizontalSpacing: Space.m, verticalSpacing: Space.xxs) {
                ForEach(Array(entries.enumerated()), id: \.offset) { _, entry in
                    GridRow {
                        Text(verbatim: entry.key).fontWeight(.medium)
                        Text(verbatim: entry.value)
                    }
                }
            }
        case .markdown(let text):
            // Treat Markdown and embedded HTML/resources as inert, selectable text.
            Text(verbatim: text).textSelection(.enabled)
        case .buttons(let buttons):
            VStack(alignment: .leading, spacing: Space.xxs) {
                ForEach(Array(buttons.enumerated()), id: \.offset) { _, button in
                    // Every button submits through the service action gate. The
                    // title was already cleaned during panel decoding.
                    let request = PanelActionRequest.button(pluginID: panel.id.pluginID,
                                                            panelID: panel.id.panelID, button: button)
                    VStack(alignment: .leading, spacing: Space.xxs) {
                        Button { actions.press(request) } label: { Text(verbatim: button.title) }
                            .buttonStyle(ChatPrimaryButtonStyle())
                            .disabled(actions.isRunning(request.key))
                        actionStatus(actions.phase(for: request)) { actions.retry(request) }
                    }
                }
            }
        }
    }

    /// Result and refusal text is mapped display text, never a service-chosen
    /// control sequence or credential shape.
    private func actionStatus(_ phase: PanelActionPhase, retry: @escaping () -> Void) -> some View {
        let dark = scheme == .dark
        return VStack(alignment: .leading, spacing: 0) {
            if let message = phase.statusMessage {
                HStack(alignment: .firstTextBaseline, spacing: Space.xs) {
                    Text(verbatim: message)
                        .foregroundStyle(phase.hasFailure ? ShellPalette.blockedText(dark) : ShellPalette.soft(dark))
                        .contentTransition(Motion.content(.text))
                        .animation(Motion.animation(.micro), value: message)
                    if phase.hasFailure {
                        Button("再试一次", action: retry).buttonStyle(TextButtonStyle()).fixedSize()
                    }
                }
                .font(.system(size: 11))
                .transition(Motion.insert(.micro))
            }
        }
        .animation(Motion.animation(.micro), value: phase.statusMessage != nil)
    }
}
