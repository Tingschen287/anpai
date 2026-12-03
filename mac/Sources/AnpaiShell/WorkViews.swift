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
    case "unknown": "状态未知"
    case "pending": "待验收"
    case "rework": "返工"
    case "pass": "通过"
    default: DisplayText.clean(value)
    }
}

private func dispatchRole(_ value: String) -> String {
    switch value {
    case "code": "开发"
    case "lookup": "查询"
    case "review": "审查"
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
                SmallIconButton("arrow.clockwise", help: "刷新") { Task { await model.refresh() } }
                    .accessibilityIdentifier("work-refresh")
            }
                .padding(.horizontal, Space.m).frame(height: Metrics.header)
            ScrollView {
                LazyVStack(spacing: Space.xxs) {
                    ForEach(model.tasks, id: \.id) { task in
                        Button { Task { await model.select(task.id) } } label: {
                            ListRow(title: DisplayText.clean(task.title), selected: task.id == model.selectedID) {
                                Image(systemName: "checklist").frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                            }
                        }.buttonStyle(.plain).accessibilityIdentifier("work-task-\(task.id)")
                    }
                }.padding(.horizontal, Space.xs)
            }
        }.background(ShellPalette.sidebar(scheme == .dark)).overlay(alignment: .trailing) { Hairline(vertical: true) }
    }
}

struct WorkView: View {
    let model: WorkModel
    @State private var board = true
    @State private var showingContent = false
    @Environment(\.colorScheme) private var scheme
    private let columns = ["new", "running", "waiting", "done", "unknown", "dropped"]
    var body: some View {
        VStack(spacing: 0) {
            HStack {
                Text(board ? "看板" : (model.selected.map { DisplayText.clean($0.title) } ?? "活"))
                    .font(.system(size: 15, weight: .semibold)).lineLimit(1)
                Spacer()
                Button { board.toggle() } label: { Image(systemName: board ? "list.bullet" : "rectangle.split.3x1") }
                    .help(board ? "查看详情" : "看板")
                    .accessibilityIdentifier("work-view-toggle")
            }.padding(.horizontal, Space.m).frame(height: Metrics.header).overlay(alignment: .bottom) { Hairline() }
            if let error = model.error { Text(error).foregroundStyle(ShellPalette.blockedText(scheme == .dark)).padding(Space.s) }
            if model.unreadableTasks > 0 {
                Text("活读取失败：\(model.unreadableTasks)").font(.caption).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                    .accessibilityIdentifier("work-task-failures")
            }
            if board {
                ScrollView(.horizontal) {
                    HStack(alignment: .top, spacing: Space.s) {
                        ForEach(columns, id: \.self) { status in
                            VStack(alignment: .leading, spacing: Space.s) {
                                Text(taskStatus(status)).font(.system(size: 13, weight: .semibold))
                                ForEach(model.tasks.filter { model.state($0) == status }, id: \.id) { task in
                                    Button { Task { await model.select(task.id); board = false } } label: {
                                        VStack(alignment: .leading, spacing: Space.xs) {
                                            Text(DisplayText.clean(task.title)).font(.system(size: 13, weight: .medium))
                                            Text(DisplayText.clean(model.name(task.owner_bot))).font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark))
                                        }.frame(maxWidth: .infinity, alignment: .leading).padding(Space.s)
                                            .background(Color.secondary.opacity(0.08), in: RoundedRectangle(cornerRadius: 8))
                                    }.buttonStyle(.plain).accessibilityIdentifier("work-card-\(task.id)")
                                }
                                Spacer()
                            }.frame(width: 180, alignment: .topLeading)
                        }
                    }.padding(Space.m)
                }
            } else if let task = model.selected {
                ScrollView {
                    VStack(alignment: .leading, spacing: Space.m) {
                        HStack { Text(taskStatus(model.state(task))); Text("·"); Text(DisplayText.clean(model.name(task.owner_bot))) }
                        if let projection = model.projection {
                            HStack {
                                Text("项目状态"); Text(DisplayText.clean(projection.source_state))
                                if !projection.applied { Text("未应用 · \(DisplayText.clean(projection.blocked_reason ?? ""))").foregroundStyle(ShellPalette.warningText(scheme == .dark)) }
                            }
                        } else if model.projectionUnavailable { Text("项目状态不可用").foregroundStyle(ShellPalette.warningText(scheme == .dark)) }
                        if model.dispatchBlocksUnavailable {
                            Text("派工记录读取失败").foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                                .accessibilityIdentifier("work-dispatch-blocks-unavailable")
                        }
                        if !model.dispatchBlocks.isEmpty {
                            Text("派工受阻记录").font(.headline)
                            ForEach(model.dispatchBlocks.reversed()) { block in
                                VStack(alignment: .leading, spacing: Space.xs) {
                                    Text("\(dispatchRole(block.role)) · v\(block.task_revision) · \(SessionDate.label(block.created_at))")
                                        .foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    Text(DisplayText.clean(block.summary))
                                    Text(DisplayText.clean(block.next_action))
                                }.padding(Space.s).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                                    .accessibilityIdentifier("work-dispatch-block-\(block.id)")
                            }
                        }
                        Text("执行").font(.headline)
                        if model.runs.isEmpty { Text("暂无执行").foregroundStyle(ShellPalette.soft(scheme == .dark)) }
                        ForEach(Array(model.runs.enumerated()), id: \.element.id) { index, run in
                            VStack(alignment: .leading, spacing: Space.xs) {
                                HStack {
                                    Text(DisplayText.clean(model.name(run.executor))).fontWeight(.medium)
                                    Text(DisplayText.clean(run.model)); Text(DisplayText.clean(run.effort))
                                    Text("v\(run.bot_version)"); Spacer()
                                    Text(run.status == "done" ? "已结束" : taskStatus(run.status))
                                    Text(taskStatus(run.verdict))
                                }
                                if index > 0 && model.runs[index - 1].executor != run.executor {
                                    let previous = model.runs[index - 1]
                                    HStack { Text("换人原因"); Text("未提供") }.foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    if model.reasons[previous.id] != nil {
                                        HStack { Text("上次执行错误"); Text(DisplayText.clean(model.reason(previous.id))) }.foregroundStyle(ShellPalette.soft(scheme == .dark))
                                    }
                                }
                                if let submission = model.graphSubmissions[run.id] {
                                    Text(DisplayText.clean(submission))
                                        .accessibilityIdentifier("graph-submission-status-\(run.id)")
                                }
                                if model.handoffFailures.contains(run.id) { Text("交回读取失败").foregroundStyle(ShellPalette.blockedText(scheme == .dark)) }
                                ForEach(model.handoffs[run.id] ?? [], id: \.sha256) { ref in
                                    reference("交回", ref)
                                        .accessibilityIdentifier("work-handoff-\(run.id)-\(ref.sha256)")
                                }
                            }.padding(Space.s).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                        }
                        Text("验收").font(.headline)
                        if model.reviews.isEmpty { Text("暂无验收").foregroundStyle(ShellPalette.soft(scheme == .dark)) }
                        ForEach(model.reviews, id: \.id) { review in
                            HStack {
                                Text(DisplayText.clean(model.name(review.reviewer_bot)))
                                Text(taskStatus(review.verdict))
                                Text("v\(review.revision)").foregroundStyle(ShellPalette.soft(scheme == .dark))
                                Spacer(); reference("查看", review.notes_ref)
                                    .accessibilityIdentifier("work-review-\(review.id)-notes")
                            }.padding(Space.s).background(Color.secondary.opacity(0.06), in: RoundedRectangle(cornerRadius: 8))
                        }
                        if !task.evidence.isEmpty {
                            Text("证据").font(.headline)
                            ForEach(task.evidence, id: \.sha256) { ref in
                                reference(ref.path, ref).accessibilityIdentifier("work-evidence-\(ref.sha256)")
                            }
                        }
                    }.font(.system(size: 13)).frame(maxWidth: .infinity, alignment: .leading).padding(Space.m)
                }
            } else { Text("选择一件活").foregroundStyle(ShellPalette.soft(scheme == .dark)).frame(maxWidth: .infinity, maxHeight: .infinity) }
        }
        .onChange(of: model.selectedID) { _, id in if id != nil { board = false } }
        .task {
            while !Task.isCancelled { await model.refresh(); try? await Task.sleep(for: .seconds(5)) }
        }
        .sheet(isPresented: $showingContent) {
            VStack(alignment: .leading, spacing: Space.m) {
                if let content = model.content {
                    Text(DisplayText.clean(content.body_ref.path)).font(.headline)
                    Text(String(content.body_ref.sha256.prefix(12))).font(.caption).foregroundStyle(ShellPalette.soft(scheme == .dark))
                    ScrollView { PlainExternalText(value: content.text).frame(maxWidth: .infinity, alignment: .leading) }
                } else if let error = model.contentError { Text(error).foregroundStyle(ShellPalette.blockedText(scheme == .dark)) }
                else { ProgressView() }
                HStack { Spacer(); Button("关闭") { showingContent = false }.accessibilityIdentifier("work-content-close") }
            }.padding(Space.l).frame(minWidth: 500, minHeight: 350)
        }
    }
    private func reference(_ label: String, _ ref: AnpaiAPI.Ref) -> some View {
        Button { showingContent = true; Task { await model.open(ref) } } label: {
            Label(DisplayText.clean(label), systemImage: "doc.text").lineLimit(1)
        }.buttonStyle(.plain)
    }
}
