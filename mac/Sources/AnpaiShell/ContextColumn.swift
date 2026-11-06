import SwiftUI

public struct ContextColumn: View {
    let store: ProjectStore
    let state: ShellState
    let close: () -> Void
    @Environment(\.colorScheme) private var scheme

    public init(store: ProjectStore, state: ShellState, close: @escaping () -> Void) {
        self.store = store
        self.state = state
        self.close = close
    }

    public var body: some View {
        let dark = scheme == .dark
        VStack(spacing: 0) {
            HStack(spacing: Space.xxs) {
                Text("项目").font(.system(size: 15, weight: .semibold))
                    .accessibilityIdentifier("context-title")
                Spacer()
                SmallIconButton("arrow.clockwise", help: "刷新") { Task { await store.refresh() } }
                SmallIconButton("xmark", help: "收起", action: close)
            }
            .padding(.leading, Space.m).padding(.trailing, Space.xs)
            .frame(height: Metrics.header)
            .overlay(alignment: .bottom) { Hairline() }

            if let error = store.errorCode {
                Text("读取失败 · \(error)")
                    .font(.system(size: 12)).foregroundStyle(ShellPalette.muted(dark))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .padding(Space.l)
            } else if let snapshot = store.snapshot {
                ScrollView {
                    VStack(alignment: .leading, spacing: 0) {
                        HStack {
                            Text(snapshot.project.displayName).font(.system(size: 13, weight: .semibold))
                                .lineLimit(1).truncationMode(.middle)
                            Spacer(minLength: Space.xs)
                            Text("\(snapshot.nodes.count)").font(.system(size: 12)).foregroundStyle(ShellPalette.muted(dark))
                                .monospacedDigit()
                        }
                        .padding(.horizontal, Space.xs)
                        .frame(height: Metrics.textRow)
                        ForEach(snapshot.nodes) { node in
                            Button {
                                state.select(nodeID: node.id)
                                Task { await store.selectNode(id: node.id) }
                            } label: {
                                HStack(spacing: Space.xs) {
                                    Circle().fill(StatusColor.color(node.status)).frame(width: 8, height: 8)
                                    Text(node.displayName).lineLimit(1).truncationMode(.middle)
                                    Spacer(minLength: Space.xs)
                                    Text(node.status).font(.system(size: 12)).foregroundStyle(ShellPalette.muted(dark))
                                }
                                .font(.system(size: 13))
                                .padding(.horizontal, Space.xs)
                                .frame(height: Metrics.textRow)
                                .background(RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                                    .fill(state.route.nodeID == node.id ? ShellPalette.selected(dark) : .clear))
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel(node.displayName)
                            .accessibilityIdentifier("node-\(node.id)")
                        }
                    }
                    .padding(.horizontal, Space.xs).padding(.vertical, Space.xs)
                }
            } else {
                ProgressView().controlSize(.small).frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .frame(maxHeight: .infinity)
        .background(ShellPalette.background(dark))
        .overlay(alignment: .leading) { Hairline(vertical: true) }
    }
}
