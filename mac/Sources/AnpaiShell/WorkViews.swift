import SwiftUI

private func taskStatus(_ value: String) -> String {
    switch value {
    case "new": "待开始"
    case "running": "进行中"
    case "waiting": "等待中"
    case "done": "已完成"
    case "dropped": "已取消"
    case "queued": "排队中"
    case "failed", "fail": "失败"
    case "unknown": "状态不明"
    case "pending": "待验收"
    case "rework": "返工"
    case "pass": "通过"
    default: DisplayText.clean(value)
    }
}

/// A review verdict is not the same thing as a failed run; keep "不通过" apart
/// from "失败", and share the project panel's word for rework.
private func verdictText(_ value: String) -> String {
    switch value {
    case "pending": "待验收"
    case "pass": "通过"
    case "rework": "要返工"
    case "fail": "不通过"
    default: DisplayText.clean(value)
    }
}

/// Stored values stay low…max; only the label is translated.
private func effortText(_ value: String) -> String {
    switch value.lowercased() {
    case "low": "低"
    case "medium": "中"
    case "high": "高"
    case "xhigh": "更高"
    case "max": "最高"
    default: DisplayText.clean(value)
    }
}

/// Project node states, shared with the project panel.
private func nodeStatus(_ value: String) -> String {
    switch value {
    case "planned": "未开始"
    case "ready": "可以开工"
    case "running": "进行中"
    case "submitted": "待验收"
    case "accepted": "已通过"
    case "rework": "要返工"
    case "blocked": "卡住了"
    case "failed": "失败"
    case "superseded": "已被取代"
    default: DisplayText.clean(value)
    }
}

private func dispatchRole(_ value: String) -> String {
    switch value {
    case "code": "开发"
    case "lookup": "查询"
    case "review": "验收"
    default: DisplayText.clean(value)
    }
}

struct WorkList: View {
    let model: WorkModel
    @Environment(\.colorScheme) private var scheme
    var body: some View {
        VStack(alignment: .leading, spacing: 0) {
            HStack {
                Text("活").font(.headline); Spacer()
            }
                .padding(.horizontal, Space.m).frame(height: Metrics.header)
            ScrollView {
                LazyVStack(spacing: Space.xxs) {
                    ForEach(model.tasks, id: \.id) { task in
                        Button { Task { await model.select(task.id) } } label: {
                            ListRow(title: DisplayText.clean(task.title), selected: task.id == model.selectedID) {
                                Image(systemName: "checklist").frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                            }
                        }.buttonStyle(RowButtonStyle()).accessibilityIdentifier("work-task-\(task.id)")
                    }
                }.padding(.horizontal, Space.xs)
            }
        }.background(ShellPalette.sidebar(scheme == .dark)).overlay(alignment: .trailing) { Hairline(vertical: true) }
    }
}

struct WorkView: View {
    let model: WorkModel
    /// Supplied by the shell so the empty board can send the person to the
    /// conversation page. Left nil here because the shell owns that navigation.
    var onOpenConversation: (() -> Void)? = nil
    @State private var board = true
    @State private var showingContent = false
    /// Ties a card's old place to its new one when it changes column (B5).
    @Namespace private var cards
    @Environment(\.colorScheme) private var scheme
    /// The six state values the columns stand for. "状态不明" and "已取消" are
    /// only drawn when a card is actually in them; the other four stay.
    private let columns = ["new", "running", "waiting", "done", "unknown", "dropped"]
    private var visibleColumns: [String] {
        columns.filter { status in
            !["unknown", "dropped"].contains(status) || boardTasks.contains { model.state($0) == status }
        }
    }
    private var boardTasks: [AnpaiAPI.Task] { model.tasks.filter { model.isPlaceable($0) } }
    /// Which card is in which column. The board animates only when this changes, so a poll that reads
    /// the same states moves nothing.
    var placement: [String] { boardTasks.map { "\($0.id)|\(model.state($0))" }.sorted() }
    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text(board ? "看板" : (model.selected.map { DisplayText.clean($0.title) } ?? "活"))
                    .font(.system(size: 15, weight: .semibold)).lineLimit(1)
                Spacer()
                Button { board.toggle() } label: {
                    Image(systemName: board ? "list.bullet" : "rectangle.split.3x1")
                        .contentTransition(Motion.content(.symbol))
                        .animation(Motion.animation(.micro), value: board)
                }
                    .help(board ? "查看详情" : "看板")
                    .accessibilityIdentifier("work-view-toggle")
            }.padding(.horizontal, Space.m).frame(height: Metrics.header).overlay(alignment: .bottom) { Hairline() }
            if model.unreadableTasks > 0 {
                Text("有 \(model.unreadableTasks) 件活读不到").font(.caption).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                    .contentTransition(Motion.content(.number(Double(model.unreadableTasks))))
                    .animation(Motion.animation(.micro), value: model.unreadableTasks)
                    .accessibilityIdentifier("work-task-failures")
            }
            if board {
                // One slot over both, so the words stay their 400ms when the cards arrive. Cards already
                // on the board are never covered.
                LoadingSlot(waited: model.listShowsProgress && boardTasks.isEmpty) {
                    VStack(spacing: Space.s) {
                        ProgressView()
                        Text("正在读取…").foregroundStyle(ShellPalette.soft(scheme == .dark))
                    }.frame(maxWidth: .infinity, maxHeight: .infinity)
                } content: {
                    if boardTasks.isEmpty { boardEmpty } else { boardColumns }
                }
            } else if let task = model.selected {
                let note = model.note(task)
                ScrollView {
                    VStack(alignment: .leading, spacing: Space.m) {
                        HStack { Text(taskStatus(model.state(task))); Text("·"); Text(DisplayText.clean(model.name(task.owner_bot))) }
                        if let projection = model.projection {
                            VStack(alignment: .leading, spacing: Space.xxs) {
                                HStack { Text("项目状态"); Text(nodeStatus(projection.source_state)) }
                                if let sentence = note.sentence {
                                    Text(sentence).foregroundStyle(ShellPalette.warningText(scheme == .dark))
                                }
                            }.transition(Motion.appear)
                        } else if model.projectionUnavailable {
                            Text("项目状态暂不可用").foregroundStyle(ShellPalette.warningText(scheme == .dark))
                                .transition(Motion.appear)
                        }
                        if model.dispatchBlocksUnavailable {
                            Text("读不到派工记录").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                                .accessibilityIdentifier("work-dispatch-blocks-unavailable")
                                .transition(Motion.appear)
                        }
                        if !model.dispatchBlocks.isEmpty {
                            Text("派工受阻记录").font(.headline).transition(Motion.appear)
                            ForEach(model.dispatchBlocks.reversed()) { block in
                                VStack(alignment: .leading, spacing: Space.xs) {
                                    Text("\(dispatchRole(block.role)) · v\(block.task_revision) · \(SessionDate.label(block.created_at))")
                                        .foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    if let sentence = model.blockSentence(block) {
                                        Text(sentence)
                                    }
                                }.padding(Space.s).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                                    .accessibilityIdentifier("work-dispatch-block-\(block.id)")
                                    .transition(Motion.appear)
                            }
                        }
                        Text("执行").font(.headline)
                        if model.runs.isEmpty {
                            if model.detailPhase == .failed {
                                HStack {
                                    Text("读不到执行记录").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                                    Button("重新读取") { Task { await model.refreshDetail() } }
                                        .accessibilityIdentifier("work-detail-retry")
                                }.transition(Motion.appear)
                            } else if model.detailPhase == .loading, model.detailShowsProgress {
                                Text("正在读取执行记录…").foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    .transition(Motion.appear)
                            } else if model.detailPhase == .loaded {
                                Text("还没有执行记录").foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    .transition(Motion.appear)
                            }
                        }
                        ForEach(Array(model.runs.enumerated()), id: \.element.id) { index, run in
                            VStack(alignment: .leading, spacing: Space.xs) {
                                HStack {
                                    Text(DisplayText.clean(model.name(run.executor))).fontWeight(.medium)
                                    Text(DisplayText.clean(run.model)); Text(effortText(run.effort))
                                    if let label = model.runVersionLabel(at: index) {
                                        Text(label).accessibilityIdentifier("work-run-version-\(run.id)")
                                    }
                                    Spacer()
                                    Text(run.status == "done" ? "已结束" : taskStatus(run.status))
                                    Text(verdictText(run.verdict))
                                }
                                if index > 0 {
                                    let previous = model.runs[index - 1]
                                    if previous.executor != run.executor, model.reasons[previous.id] != nil {
                                        Text("上次失败：\(DisplayText.clean(model.reason(previous.id)))")
                                            .foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    }
                                }
                                if let submission = model.graphSubmissions[run.id] {
                                    Text(DisplayText.clean(submission))
                                        .accessibilityIdentifier("graph-submission-status-\(run.id)")
                                }
                                if model.handoffFailures.contains(run.id) { Text("读不到这一轮的交回").foregroundStyle(ShellPalette.blockedText(scheme == .dark)) }
                                ForEach(model.handoffs[run.id] ?? [], id: \.sha256) { ref in
                                    reference("交回", ref)
                                        .accessibilityIdentifier("work-handoff-\(run.id)-\(ref.sha256)")
                                }
                            }.padding(Space.s).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                                .transition(Motion.appear)
                        }
                        Text("验收").font(.headline)
                        if model.reviews.isEmpty {
                            if model.detailPhase == .loading, model.detailShowsProgress {
                                Text("正在读取验收记录…").foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    .transition(Motion.appear)
                            } else if model.detailPhase == .failed {
                                Text("读不到验收记录").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                                    .transition(Motion.appear)
                            } else if model.detailPhase == .loaded {
                                Text("还没有验收记录").foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    .transition(Motion.appear)
                            }
                        }
                        ForEach(model.reviews, id: \.id) { review in
                            HStack {
                                Text(DisplayText.clean(model.name(review.reviewer_bot)))
                                Text(verdictText(review.verdict))
                                Text("v\(review.revision)").foregroundStyle(ShellPalette.soft(scheme == .dark))
                                Spacer(); reference("查看", review.notes_ref)
                                    .accessibilityIdentifier("work-review-\(review.id)-notes")
                            }.padding(Space.s).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                                .transition(Motion.appear)
                        }
                        if !task.evidence.isEmpty {
                            Text("证据").font(.headline).transition(Motion.appear)
                            ForEach(task.evidence, id: \.sha256) { ref in
                                reference(ref.path, ref).accessibilityIdentifier("work-evidence-\(ref.sha256)")
                                    .transition(Motion.appear)
                            }
                        }
                    }.font(.system(size: 13)).frame(maxWidth: .infinity, alignment: .leading).padding(Space.m)
                        // What a read brings fades in (D5). Another task is another view, so
                        // nothing of the last one lingers.
                        .animation(Motion.animation(.micro), value: model.detailPhase)
                        .id(task.id)
                }
            } else { Text("选择一件活").foregroundStyle(ShellPalette.soft(scheme == .dark)).frame(maxWidth: .infinity, maxHeight: .infinity) }
        }
        .onChange(of: model.selectedID) { _, id in if id != nil { board = false } }
        .task {
            while !Task.isCancelled { await model.refresh(); try? await Task.sleep(for: .seconds(5)) }
        }
        .sheet(isPresented: $showingContent) {
            VStack(alignment: .leading, spacing: Space.m) {
                LoadingSlot(reading: model.content == nil && model.contentError == nil) {
                    ProgressView()
                } content: {
                    if let content = model.content {
                        Text(DisplayText.clean(content.body_ref.path)).font(.headline)
                        Text(String(content.body_ref.sha256.prefix(12))).font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark))
                        ScrollView { PlainExternalText(value: content.text).frame(maxWidth: .infinity, alignment: .leading) }
                            .modifier(FadesIn())
                    } else if let error = model.contentError { Text(error).foregroundStyle(ShellPalette.blockedText(scheme == .dark)) }
                }
                HStack {
                    Spacer()
                    Button("关闭") { showingContent = false }
                        .keyboardShortcut(.cancelAction)
                        .accessibilityIdentifier("work-content-close")
                }
            }.padding(Space.l).frame(minWidth: 500, minHeight: 350)
        }
    }

    private var boardColumns: some View {
        ScrollView(.horizontal) {
            HStack(alignment: .top, spacing: Space.s) {
                ForEach(visibleColumns, id: \.self) { status in
                    VStack(alignment: .leading, spacing: Space.s) {
                        Text(taskStatus(status)).font(.system(size: 13, weight: .semibold))
                        ForEach(boardTasks.filter { model.state($0) == status }, id: \.id) { task in
                            card(task)
                        }
                        Spacer()
                    }.frame(width: 180, alignment: .topLeading)
                        // Only "状态不明" and "已取消" ever come and go. A column leaves at once: fading
                        // out, it would keep the card that just moved, test id and all.
                        .transition(Motion.appear)
                }
            }.padding(Space.m)
                .animation(Motion.animation(.structure), value: placement)
        }
    }

    /// A card travels to its new column. The one it leaves behind goes at once, so its test id is
    /// never there twice.
    private func card(_ task: AnpaiAPI.Task) -> some View {
        let note = model.note(task)
        return Button { board = false; model.beginSelecting(task.id); Task { await model.refreshDetail() } } label: {
            VStack(alignment: .leading, spacing: Space.xxs) {
                Text(DisplayText.clean(task.title)).font(.system(size: 13, weight: .medium))
                if let word = note.word {
                    Text(word).font(.caption).foregroundStyle(noteColor(word))
                }
                if let sentence = note.sentence {
                    Text(sentence).font(.caption2).lineLimit(1)
                        .foregroundStyle(ShellPalette.soft(scheme == .dark))
                }
                Text(DisplayText.clean(model.name(task.owner_bot))).font(.caption)
                    .foregroundStyle(ShellPalette.soft(scheme == .dark))
            }.frame(maxWidth: .infinity, alignment: .leading).padding(Space.s)
                .background(Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
        }.buttonStyle(RowButtonStyle()).accessibilityIdentifier("work-card-\(task.id)")
            .motionMatched(id: task.id, in: cards)
            .transition(Motion.appear)
    }

    /// An empty board is blank until the read is slow; the slot above then says it is reading.
    /// Only a complete read may say there is nothing; a failure offers a read again.
    @ViewBuilder private var boardEmpty: some View {
        VStack(spacing: Space.s) {
            switch model.listPhase {
            case .none, .loading:
                EmptyView()
            case .failed:
                Text("读不到活的列表").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                Button("重新读取") { Task { await model.refresh() } }
                    .accessibilityIdentifier("work-board-retry")
            case .loaded:
                if !model.tasks.isEmpty {
                    // Project state for a newly received task is not ready yet.
                    EmptyView()
                } else if model.unreadableTasks > 0 {
                    Text("有 \(model.unreadableTasks) 件活读不到").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                    Button("重新读取") { Task { await model.refresh() } }
                        .accessibilityIdentifier("work-board-retry")
                } else {
                    Text("还没有活").font(.system(size: 15, weight: .semibold))
                    if let onOpenConversation {
                        Button("去对话", action: onOpenConversation)
                            .accessibilityIdentifier("work-open-conversation")
                    } else {
                        Text("去对话").foregroundStyle(ShellPalette.soft(scheme == .dark))
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private func noteColor(_ word: String) -> Color {
        switch word {
        case "失败", "卡住了", "派不出去": ShellPalette.warningText(scheme == .dark)
        default: ShellPalette.soft(scheme == .dark)
        }
    }

    private func reference(_ label: String, _ ref: AnpaiAPI.Ref) -> some View {
        Button { showingContent = true; Task { await model.open(ref) } } label: {
            Label(DisplayText.clean(label), systemImage: "doc.text").lineLimit(1)
        }.buttonStyle(TextButtonStyle())
    }
}

/// A body that was just read fades in (H6). It does so itself, because the loading slot may hand it over
/// after the change that brought it. Never fully clear, so accessibility has it from the start.
private struct FadesIn: ViewModifier {
    @State private var shown = false

    func body(content: Content) -> some View {
        content
            .opacity(shown ? 1 : 0.001)
            .animation(Motion.animation(.micro), value: shown)
            .onAppear { shown = true }
    }
}
