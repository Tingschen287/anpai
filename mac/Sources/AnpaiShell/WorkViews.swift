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
    case "pass", "accept": "通过"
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

private func taskStateColor(_ state: String, dark: Bool) -> Color {
    switch state {
    case "running": ShellPalette.pendingText(dark)
    case "waiting", "pending": ShellPalette.warningText(dark)
    case "done": ChatTone.success.text(dark: dark)
    case "unknown": ShellPalette.blockedText(dark)
    default: ShellPalette.soft(dark)
    }
}

struct WorkList: View {
    let model: WorkModel
    var titleInset: CGFloat = Space.m
    @Environment(\.colorScheme) private var scheme
    var body: some View {
        let dark = scheme == .dark
        VStack(alignment: .leading, spacing: 0) {
            Text("活").font(.system(size: Metrics.chatTitle, weight: .semibold))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.leading, titleInset)
                .padding(.trailing, Space.m)
                .chatTitleBar()
                .overlay(alignment: .bottom) { Hairline() }
            if model.tasks.isEmpty, model.listPhase == .loaded, model.unreadableTasks == 0, !model.listReadFailed {
                Text("还没有活").font(.system(size: 13)).foregroundStyle(ShellPalette.soft(dark))
                    .padding(Space.m)
            }
            ScrollView {
                LazyVStack(spacing: Space.xxs) {
                    ForEach(model.tasks, id: \.id) { task in
                        let state = model.boardState(task)
                        Button { Task { await model.select(task.id) } } label: {
                            HStack(alignment: .top, spacing: Space.xs) {
                                Circle().fill(taskStateColor(state, dark: dark))
                                    .frame(width: 8, height: 8).padding(.top, 4)
                                    .accessibilityHidden(true)
                                VStack(alignment: .leading, spacing: Space.xxs) {
                                    Text(verbatim: DisplayText.clean(task.title))
                                        .font(.system(size: 13, weight: .semibold))
                                    Text("\(taskStatus(state)) · \(DisplayText.clean(model.name(task.owner_bot)))")
                                        .font(.system(size: 12)).foregroundStyle(ShellPalette.soft(dark))
                                }
                            }
                            .fixedSize(horizontal: false, vertical: true)
                            .padding(Space.s)
                            .frame(maxWidth: .infinity, alignment: .leading)
                        }
                        .buttonStyle(RowButtonStyle(selected: task.id == model.selectedID))
                        .accessibilityIdentifier("work-task-\(task.id)")
                    }
                }.padding(Space.xs)
            }
        }
        .background { ChatSidebarFill() }
        .overlay(alignment: .trailing) { Hairline(vertical: true) }
    }
}

struct WorkView: View {
    let model: WorkModel
    /// Supplied by the shell so the empty board can send the person to the
    /// conversation page. Left nil here because the shell owns that navigation.
    var onOpenConversation: (() -> Void)? = nil
    var showsContext = false
    var toggleContext: (() -> Void)?
    @State private var board = true
    @State private var shownReference: WorkContentReference?
    /// A verdict the person picked but has not confirmed yet.
    @State private var pendingVerdict: PendingOwnerVerdict?
    /// Ties a card's old place to its new one when it changes column (B5).
    @Namespace private var cards
    @Environment(\.colorScheme) private var scheme
    /// The four usual columns stay. Others appear when they contain a card.
    private let columns = ["new", "running", "pending", "waiting", "done", "unknown", "dropped"]
    private var boardTasks: [AnpaiAPI.Task] { model.tasks.filter { model.isPlaceable($0) } }
    private var groupedCards: [String: [AnpaiAPI.Task]] { Dictionary(grouping: boardTasks, by: model.boardState) }
    private var showingBoard: Bool { board || model.selected == nil }
    private var showsListWarning: Bool { model.listReadFailed || model.unreadableTasks > 0 }
    /// Which card is in which column. The board animates only when this changes, so a poll that reads
    /// the same states moves nothing.
    var placement: [String] { boardTasks.map { "\($0.id)|\(model.boardState($0))" }.sorted() }
    var body: some View {
        VStack(spacing: 0) {
            header
            listWarning
            if showingBoard {
                // One slot over both, so the words stay their 400ms when the cards arrive. Cards already
                // on the board are never covered.
                LoadingSlot(owner: ObjectIdentifier(model), waited: model.listShowsProgress && boardTasks.isEmpty) {
                    VStack(spacing: Space.s) {
                        ProgressView()
                        Text("正在读取…").foregroundStyle(ShellPalette.soft(scheme == .dark))
                    }.frame(maxWidth: .infinity, maxHeight: .infinity)
                } content: {
                    if boardTasks.isEmpty { boardEmpty } else { boardColumns }
                }
            } else if let task = model.selected {
                detail(task)
            }
        }
        .onChange(of: model.selectionRequest) { _, _ in board = false }
        .onChange(of: model.selectedID) { _, id in
            if id == nil { board = true }
        }
        .task {
            while !Task.isCancelled { await model.refresh(); try? await Task.sleep(for: .seconds(5)) }
        }
        .sheet(item: $shownReference) { reference in
            WorkContentSheet(model: model, reference: reference.value)
                .task(id: reference.id) { await model.open(reference.value) }
        }
        .sheet(item: $pendingVerdict) { pending in
            OwnerReviewSheet(model: model, pending: pending)
        }
    }

    private var header: some View {
        HStack(spacing: Space.s) {
            if !showingBoard {
                Button {
                    board = true
                } label: {
                    Label("看板", systemImage: "chevron.left").padding(.vertical, Space.xs)
                }
                .buttonStyle(TextButtonStyle())
                .accessibilityLabel("返回看板")
                .accessibilityIdentifier("work-view-toggle")
            } else {
                Text("看板").font(.system(size: Metrics.chatTitle, weight: .semibold))
            }
            Spacer(minLength: 0)
            if showingBoard, !model.tasks.isEmpty {
                SmallIconButton("list.bullet", help: "查看详情") {
                    if model.selected != nil {
                        board = false
                    } else if let first = model.tasks.first {
                        openTask(first.id)
                    }
                }
                .accessibilityIdentifier("work-view-toggle")
            }
            if let toggleContext {
                ChatIconButton("sidebar.right", help: "关联项目", selected: showsContext, action: toggleContext)
                    .accessibilityIdentifier("toggle-context")
            }
        }
        .padding(.horizontal, Space.m)
        .chatTitleBar()
        .overlay(alignment: .bottom) { Hairline() }
    }

    private var listWarning: some View {
        VStack(spacing: 0) {
            if showsListWarning {
                HStack(spacing: Space.s) {
                    Image(systemName: "exclamationmark.circle").accessibilityHidden(true)
                    VStack(alignment: .leading, spacing: Space.xxs) {
                        if model.unreadableTasks > 0 {
                            Text("有 \(model.unreadableTasks) 件活读不到")
                                .contentTransition(Motion.content(.number(Double(model.unreadableTasks))))
                                .animation(Motion.animation(.micro), value: model.unreadableTasks)
                                .accessibilityIdentifier("work-task-failures")
                        }
                        if model.listReadFailed {
                            Text(model.listPhase == .loaded ? "暂时连不上最新进展，当前显示上次结果" : "读不到活的列表")
                        }
                    }
                    Spacer(minLength: Space.xs)
                    Button("重新读取") { Task { await model.refresh() } }
                        .buttonStyle(TextButtonStyle())
                        .fixedSize()
                        .disabled(model.listIsRefreshing)
                        .accessibilityIdentifier("work-board-retry")
                }
                .font(.system(size: 12))
                .foregroundStyle(ShellPalette.warningText(scheme == .dark))
                .padding(.horizontal, Space.m)
                .padding(.vertical, Space.s)
                .background(ChatTone.warning.hint(dark: scheme == .dark) ?? .clear)
                .transition(Motion.banner)
            }
        }
        .animation(Motion.animation(.standard), value: showsListWarning)
    }

    private func detail(_ task: AnpaiAPI.Task) -> some View {
        let note = model.note(task)
        return GeometryReader { geometry in
            ScrollView {
                VStack(alignment: .leading, spacing: Space.m) {
                    VStack(alignment: .leading, spacing: Space.xxs) {
                        Text(verbatim: DisplayText.clean(task.title)).font(.title3.weight(.semibold))
                        Text("\(taskStatus(model.boardState(task))) · \(DisplayText.clean(model.name(task.owner_bot)))")
                            .foregroundStyle(ShellPalette.soft(scheme == .dark))
                    }
                    if let projection = model.projection {
                        VStack(alignment: .leading, spacing: Space.xxs) {
                            HStack { Text("项目状态"); Text(nodeStatus(projection.source_state)) }
                            if let sentence = note.sentence {
                                Text(sentence).foregroundStyle(ShellPalette.warningText(scheme == .dark))
                            }
                        }
                    } else if model.projectionUnavailable {
                        Text("项目状态暂不可用").foregroundStyle(ShellPalette.warningText(scheme == .dark))
                    }
                    if model.dispatchBlocksUnavailable {
                        Text("读不到派工记录").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                            .accessibilityIdentifier("work-dispatch-blocks-unavailable")
                    }
                    if !model.dispatchBlocks.isEmpty {
                        Text("派工受阻记录").font(.headline)
                        ForEach(model.dispatchBlocks.reversed()) { block in
                            VStack(alignment: .leading, spacing: Space.xs) {
                                Text("\(dispatchRole(block.role)) · \(SessionDate.label(block.created_at))")
                                    .foregroundStyle(ShellPalette.soft(scheme == .dark))
                                if let sentence = model.blockSentence(block) {
                                    Text(sentence)
                                }
                            }.padding(Space.s).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                                .accessibilityIdentifier("work-dispatch-block-\(block.id)")
                        }
                    }
                    if let error = model.detailError {
                        HStack {
                            Text(error).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                            Button("重新读取") { Task { await model.refreshDetail() } }
                                .buttonStyle(TextButtonStyle())
                                .accessibilityIdentifier("work-detail-retry")
                        }
                    }
                    LoadingSlot(owner: task.id, waited: model.detailShowsProgress) {
                        ProgressView("正在读取执行与验收记录…").controlSize(.small)
                            .foregroundStyle(ShellPalette.soft(scheme == .dark))
                    } content: {
                        records
                    }
                    ownerReviewControls(task)
                    if !task.evidence.isEmpty {
                        Text("证据").font(.headline)
                        ForEach(task.evidence, id: \.sha256) { ref in
                            reference(ref.path, ref).accessibilityIdentifier("work-evidence-\(ref.sha256)")
                        }
                    }
                }
                .font(.system(size: 13))
                .padding(.vertical, Space.m)
                .frame(width: ChatLayout.readingWidth(geometry.size.width), alignment: .leading)
                .frame(maxWidth: .infinity)
            }
            .id(task.id)
        }
    }

    /// 「通过」「要求返工」: only while the service still waits for this person's verdict, and only
    /// after a confirmation, because a verdict cannot be taken back.
    @ViewBuilder private func ownerReviewControls(_ task: AnpaiAPI.Task) -> some View {
        if model.awaitsOwnerReview(task) {
            VStack(alignment: .leading, spacing: Space.xs) {
                Text("你来验收").font(.headline)
                Text("通过或要求返工，记成你本人验收。").foregroundStyle(ShellPalette.soft(scheme == .dark))
                HStack(spacing: Space.s) {
                    Button("通过") {
                        if let confirmation = model.confirmOwnerReview(task) {
                            pendingVerdict = PendingOwnerVerdict(task: task, verdict: "accept",
                                                                 confirmation: confirmation)
                        }
                    }
                        .buttonStyle(ChatPrimaryButtonStyle())
                        .accessibilityIdentifier("work-accept-\(task.id)")
                    Button("要求返工") {
                        if let confirmation = model.confirmOwnerReview(task) {
                            pendingVerdict = PendingOwnerVerdict(task: task, verdict: "rework",
                                                                 confirmation: confirmation)
                        }
                    }
                        .buttonStyle(ChatSecondaryButtonStyle())
                        .accessibilityIdentifier("work-rework-\(task.id)")
                }
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(Space.s)
            .background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
        }
        if let error = model.ownerReviewError {
            Text(error).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                .accessibilityIdentifier("work-owner-review-error")
        }
    }

    private var records: some View {
        VStack(alignment: .leading, spacing: Space.m) {
            Text("执行").font(.headline)
            if model.runs.isEmpty && model.detailPhase == .loaded {
                Text("还没有执行记录").foregroundStyle(ShellPalette.soft(scheme == .dark))
            }
            ForEach(Array(model.runs.enumerated()), id: \.element.id) { index, run in
                VStack(alignment: .leading, spacing: Space.xs) {
                    runHeader(run, index: index)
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
            }
            Text("验收").font(.headline)
            if model.reviews.isEmpty && model.detailPhase == .loaded {
                Text("还没有验收记录").foregroundStyle(ShellPalette.soft(scheme == .dark))
            }
            ForEach(model.reviews, id: \.id) { review in
                HStack {
                    Text(DisplayText.clean(model.name(review.reviewer_bot)))
                    Text(verdictText(review.verdict))
                    Spacer(); reference("查看", review.notes_ref)
                        .accessibilityIdentifier("work-review-\(review.id)-notes")
                }.padding(Space.s).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
            }
            ForEach(model.ownerReviews, id: \.id) { record in
                VStack(alignment: .leading, spacing: Space.xxs) {
                    HStack {
                        Text("你本人")
                        Text(verdictText(record.verdict))
                        Spacer()
                    }
                    if !record.reason.isEmpty {
                        Text(DisplayText.clean(record.reason)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                    }
                }
                .padding(Space.s).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                .accessibilityIdentifier("work-owner-review-\(record.id)")
            }
        }
    }

    private func runHeader(_ run: AnpaiAPI.Run, index: Int) -> some View {
        let person = HStack {
            Text(verbatim: DisplayText.clean(model.name(run.executor))).fontWeight(.medium)
            Text(verbatim: DisplayText.clean(run.model))
            Text(effortText(run.effort))
            if let label = model.runVersionLabel(at: index) {
                Text(label).accessibilityIdentifier("work-run-version-\(run.id)")
            }
        }
        let status = HStack(spacing: Space.xxs) {
            Text(run.status == "done" ? "已结束" : taskStatus(run.status))
            Text("·").accessibilityHidden(true)
            Text(verdictText(run.verdict))
        }
        return ViewThatFits(in: .horizontal) {
            HStack { person; Spacer(minLength: Space.s); status }
            VStack(alignment: .leading, spacing: Space.xxs) { person; status }
        }
    }

    private func boardColumn(_ state: String, tasks: [AnpaiAPI.Task], width: CGFloat?) -> some View {
        VStack(alignment: .leading, spacing: Space.s) {
            HStack(spacing: Space.xs) {
                Text(taskStatus(state)).font(.system(size: 14, weight: .semibold))
                Text(tasks.count.formatted()).monospacedDigit()
                    .font(.system(size: 12)).foregroundStyle(ShellPalette.soft(scheme == .dark))
                    .accessibilityLabel("\(tasks.count) 件")
                    .accessibilityIdentifier("work-column-count-\(state)")
            }
            ForEach(tasks, id: \.id) { task in card(task) }
        }
        .frame(maxWidth: width == nil ? .infinity : WorkBoardLayout.maxCardWidth, alignment: .topLeading)
        .frame(width: width, alignment: .topLeading)
        .transition(Motion.appear)
    }

    private var boardColumns: some View {
        GeometryReader { geometry in
            let groups = groupedCards
            let visible = columns.filter { !["pending", "unknown", "dropped"].contains($0) || groups[$0] != nil }
            let available = max(0, geometry.size.width - 2 * Space.m)
            let width = WorkBoardLayout.columnWidth(available: available,
                                                    count: visible.count, spacing: Space.s)
            let fits = width * CGFloat(visible.count) + Space.s * CGFloat(visible.count - 1) <= available + 0.5
            ScrollView(.vertical) {
                Group {
                    if fits {
                        HStack(alignment: .top, spacing: Space.s) {
                            ForEach(visible, id: \.self) { state in
                                boardColumn(state, tasks: groups[state] ?? [], width: width)
                            }
                        }
                    } else {
                        let gridCount = available >= 460 ? 2 : 1
                        let gridColumns = Array(repeating: GridItem(.flexible(), spacing: Space.s, alignment: .top), count: gridCount)
                        LazyVGrid(columns: gridColumns, alignment: .leading, spacing: Space.m) {
                            ForEach(visible, id: \.self) { state in
                                boardColumn(state, tasks: groups[state] ?? [], width: nil)
                            }
                        }
                    }
                }
                .padding(Space.m)
                .animation(Motion.animation(.structure), value: placement)
                .background { OverlayScrollers(hideHorizontal: true).accessibilityHidden(true) }
            }
        }
    }

    /// A card travels to its new column. The one it leaves behind goes at once, so its test id is
    /// never there twice.
    private func card(_ task: AnpaiAPI.Task) -> some View {
        let note = model.note(task)
        return Button { openTask(task.id) } label: {
            VStack(alignment: .leading, spacing: Space.xxs) {
                Text(DisplayText.clean(task.title)).font(.system(size: 13, weight: .medium))
                if let word = note.word {
                    if word != taskStatus(model.boardState(task)) {
                        Text(word).font(.caption).foregroundStyle(noteColor(word))
                    }
                }
                if let sentence = note.sentence {
                    Text(sentence).font(.caption2)
                        .foregroundStyle(ShellPalette.soft(scheme == .dark))
                }
                Text(DisplayText.clean(model.name(task.owner_bot))).font(.caption)
                    .foregroundStyle(ShellPalette.soft(scheme == .dark))
            }
            .frame(maxWidth: .infinity, alignment: .leading)
            .padding(Space.s)
        }
            .buttonStyle(ChatButtonStyle(radius: 12))
            .background(ChatPalette.surface(.card, dark: scheme == .dark),
                        in: RoundedRectangle(cornerRadius: 12))
            .overlay {
                RoundedRectangle(cornerRadius: 12).strokeBorder(ChatPalette.edge(scheme == .dark))
                    .allowsHitTesting(false)
            }
            .accessibilityIdentifier("work-card-\(task.id)")
            .motionMatched(id: task.id, in: cards)
            .transition(Motion.appear)
    }

    /// An empty board is blank until the read is slow; the slot above then says it is reading.
    /// Only a complete read may say there is nothing; a failure offers a read again.
    @ViewBuilder private var boardEmpty: some View {
        VStack(spacing: Space.s) {
            switch model.listPhase {
            case .none, .loading, .failed:
                EmptyView()
            case .loaded:
                if model.tasks.isEmpty && !showsListWarning {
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

    private func openTask(_ id: String) {
        model.beginSelecting(id)
        board = false
        Task { await model.refreshDetail() }
    }

    private func reference(_ label: String, _ ref: AnpaiAPI.Ref) -> some View {
        Button { shownReference = WorkContentReference(value: ref) } label: {
            Label(DisplayText.clean(label), systemImage: "doc.text")
        }.buttonStyle(TextButtonStyle())
    }
}

private struct PendingOwnerVerdict: Identifiable {
    let task: AnpaiAPI.Task
    let verdict: String
    let confirmation: WorkModel.OwnerReviewConfirmation
    var id: String { "\(task.id)|\(verdict)|\(confirmation.runWatermark)" }
}

/// The confirmation before a verdict is recorded. A rework verdict needs a reason; nothing is sent
/// until the person confirms, and 「取消」 leaves the task as it was.
private struct OwnerReviewSheet: View {
    let model: WorkModel
    let pending: PendingOwnerVerdict
    @State private var reason = ""
    @Environment(\.dismiss) private var dismiss

    private var trimmed: String { reason.trimmingCharacters(in: .whitespacesAndNewlines) }

    var body: some View {
        VStack(alignment: .leading, spacing: Space.m) {
            Text(pending.verdict == "accept" ? "通过这件活？" : "要求返工").font(.headline)
            Text(verbatim: DisplayText.clean(pending.task.title))
                .font(.subheadline.weight(.medium))
            if pending.verdict == "accept" {
                Text("通过后记成你本人验收，这件活不再等你验收。")
            } else {
                Text("写一句返工理由。")
                TextField("返工理由", text: $reason)
                    .accessibilityIdentifier("work-rework-reason")
            }
            HStack {
                Spacer()
                Button("取消") { dismiss() }
                    .buttonStyle(ChatSecondaryButtonStyle())
                    .accessibilityIdentifier("work-owner-review-cancel")
                Button(pending.verdict == "accept" ? "确认通过" : "确认返工") {
                    let text = pending.verdict == "accept" ? "" : trimmed
                    dismiss()
                    Task {
                        await model.submitOwnerReview(pending.task, verdict: pending.verdict, reason: text,
                                                      confirmation: pending.confirmation)
                    }
                }
                .buttonStyle(ChatPrimaryButtonStyle())
                .disabled(pending.verdict == "rework" && trimmed.isEmpty)
                .accessibilityIdentifier("work-owner-review-confirm")
            }
        }
        .padding(Space.l)
        .frame(minWidth: 380)
    }
}

private struct WorkContentReference: Identifiable {
    let value: AnpaiAPI.Ref
    var id: String { value.sha256 }
}

private struct WorkContentSheet: View {
    let model: WorkModel
    let reference: AnpaiAPI.Ref
    @Environment(\.dismiss) private var dismiss
    @Environment(\.colorScheme) private var scheme
    @State private var showVerification = false

    private var content: AnpaiAPI.Content? {
        guard model.content?.body_ref == reference else { return nil }
        return model.content
    }

    private var contentError: String? {
        model.contentReference == reference ? model.contentError : nil
    }

    var body: some View {
        VStack(alignment: .leading, spacing: Space.m) {
            HStack(alignment: .top) {
                Text(verbatim: DisplayText.clean(reference.path)).font(.headline)
                Spacer(minLength: Space.xs)
                if let content {
                    CopyFeedbackButton(title: "复制", text: DisplayText.literal(content.text))
                }
            }
            LoadingSlot(owner: reference.sha256, reading: content == nil && contentError == nil) {
                ProgressView("正在读取…").controlSize(.small)
            } content: {
                if let content {
                    ScrollView {
                        PlainExternalText(value: content.text).frame(maxWidth: .infinity, alignment: .leading)
                    }
                    .modifier(FadesIn())
                    VStack(alignment: .leading, spacing: Space.xs) {
                        Button {
                            showVerification.toggle()
                        } label: {
                            Label("详细", systemImage: showVerification ? "chevron.down" : "chevron.right")
                        }
                        .buttonStyle(TextButtonStyle())
                        .accessibilityIdentifier("work-content-verification")
                        .accessibilityValue(showVerification ? "已展开" : "已收起")
                        if showVerification {
                            Text(String(content.body_ref.sha256.prefix(12))).textSelection(.enabled)
                        }
                    }
                    .font(.caption)
                } else if let error = contentError {
                    HStack {
                        Text(error).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                        Button("重新读取") { Task { await model.open(reference) } }
                            .buttonStyle(TextButtonStyle())
                            .accessibilityIdentifier("work-content-retry")
                    }
                }
            }
            HStack {
                Spacer()
                Button("关闭") { dismiss() }
                    .keyboardShortcut(.cancelAction)
                    .accessibilityIdentifier("work-content-close")
            }
        }
        .padding(Space.l)
        .frame(minWidth: 500, minHeight: 350)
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
