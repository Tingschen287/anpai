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
            HStack {
                Text("项目").font(.system(size: 14, weight: .semibold))
                Spacer()
                SmallIconButton("arrow.clockwise", help: "刷新") { Task { await store.refresh() } }
                SmallIconButton("xmark", help: "收起", action: close)
            }
            .padding(.horizontal, 18)
            .frame(height: 60)
            .overlay(alignment: .bottom) { Rectangle().fill(ShellPalette.line(dark)).frame(height: 1) }

            if let error = store.errorCode {
                Text("读取失败 · \(error)")
                    .font(.system(size: 12)).foregroundStyle(ShellPalette.muted(dark))
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
                    .padding(20)
            } else if let snapshot = store.snapshot {
                ScrollView {
                    VStack(alignment: .leading, spacing: 8) {
                        HStack {
                            Text(snapshot.project.displayName).font(.system(size: 13, weight: .semibold))
                            Spacer()
                            Text("\(snapshot.nodes.count)").font(.system(size: 12)).foregroundStyle(ShellPalette.muted(dark))
                        }
                        .padding(.bottom, 4)
                        ForEach(snapshot.nodes) { node in
                            Button {
                                state.select(nodeID: node.id)
                                Task { await store.selectNode(id: node.id) }
                            } label: {
                                HStack(spacing: 10) {
                                    Circle().fill(StatusColor.color(node.status)).frame(width: 8, height: 8)
                                    Text(node.displayName).lineLimit(1).truncationMode(.middle)
                                    Spacer(minLength: 6)
                                    Text(node.status).font(.system(size: 12)).foregroundStyle(ShellPalette.muted(dark))
                                }
                                .font(.system(size: 13))
                                .padding(.horizontal, 10).padding(.vertical, 9)
                                .background(RoundedRectangle(cornerRadius: 10)
                                    .fill(state.route.nodeID == node.id ? ShellPalette.selected(dark) : .clear))
                                .contentShape(Rectangle())
                            }
                            .buttonStyle(.plain)
                            .accessibilityLabel(node.displayName)
                            .accessibilityIdentifier("node-\(node.id)")
                        }
                    }
                    .padding(.horizontal, 14).padding(.vertical, 16)
                }
            } else {
                ProgressView().controlSize(.small).frame(maxWidth: .infinity, maxHeight: .infinity)
            }
        }
        .frame(maxHeight: .infinity)
        .background(ShellPalette.background(dark))
        .overlay(alignment: .leading) { Rectangle().fill(ShellPalette.line(dark)).frame(width: 1) }
    }
}
