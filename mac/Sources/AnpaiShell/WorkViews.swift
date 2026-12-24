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

private func taskStateDotColor(_ state: String, dark: Bool) -> Color {
    switch state {
    case "new": ShellPalette.muted(dark)
    case "running": ShellPalette.unread
    case "waiting", "pending": ShellPalette.waiting
    case "done": ShellPalette.running
    case "unknown": ShellPalette.blocked
    case "dropped": ShellPalette.muted(dark).opacity(0.65)
    default: ShellPalette.muted(dark)
    }
}

private func filterDotColor(_ filter: WorkModel.StatusFilter, dark: Bool) -> Color {
    switch filter {
    case .all: ChatPalette.ink(.secondary, dark: dark)
    case .new: taskStateDotColor("new", dark: dark)
    case .running: taskStateDotColor("running", dark: dark)
    case .waiting: taskStateDotColor("waiting", dark: dark)
    case .done: taskStateDotColor("done", dark: dark)
    }
}

private struct WorkBadgePill: View {
    let badge: WorkModel.CardBadge
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let colors = resolveColors(dark: dark)
        Text(verbatim: badge.text)
            .font(.system(size: 10.5, weight: .medium))
            .foregroundStyle(colors.text)
            .lineLimit(1)
            .padding(.horizontal, 6)
            .padding(.vertical, 2)
            .background(colors.fill, in: Capsule())
    }

    private func resolveColors(dark: Bool) -> (text: Color, fill: Color) {
        switch badge.tone {
        case .pending:
            return (ChatTone.pending.text(dark: dark), Color(hex: dark ? 0x1D2D4D : 0xEDF3FF))
        case .warning:
            return (ChatTone.warning.text(dark: dark),
                    ChatTone.warning.hint(dark: dark) ?? Color(hex: dark ? 0x3C2F1C : 0xFFF3DA))
        case .failure:
            return (ChatTone.failure.text(dark: dark),
                    ChatTone.failure.hint(dark: dark) ?? Color(hex: dark ? 0x412624 : 0xFDF1F0))
        case .success:
            return (ChatTone.success.text(dark: dark),
                    ChatTone.success.hint(dark: dark) ?? Color(hex: dark ? 0x1F382A : 0xEBF7EE))
        case .neutral:
            return (ChatPalette.ink(.secondary, dark: dark), ChatPalette.surface(.selected, dark: dark))
        }
    }
}

/// Interactive Kanban card surface: clean card fill, 10pt corners, 1pt restrained border,
/// subtle shadow, hover elevation, and emphasized selection border.
private struct WorkCardButtonStyle: ButtonStyle {
    var selected = false
    var radius: CGFloat = 10

    func makeBody(configuration: Configuration) -> some View {
        WorkCardButtonBody(configuration: configuration, selected: selected, radius: radius)
    }
}

private struct WorkCardButtonBody: View {
    let configuration: ButtonStyleConfiguration
    let selected: Bool
    let radius: CGFloat
    @State private var hovered = false
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let shape = RoundedRectangle(cornerRadius: radius, style: .continuous)
        let background = configuration.isPressed
            ? ChatPalette.rowPress(dark)
            : hovered
                ? (dark ? Color(hex: 0x262629) : Color(hex: 0xFCFCFD))
                : ChatPalette.surface(.card, dark: dark)
        let border = selected
            ? ChatPalette.focus(dark)
            : hovered
                ? ChatPalette.ink(.mute, dark: dark).opacity(0.55)
                : ChatPalette.edge(dark)
        let borderWidth: CGFloat = selected ? 1.5 : 1
        configuration.label
            .background(background, in: shape)
            .overlay {
                shape.strokeBorder(border, lineWidth: borderWidth)
                    .allowsHitTesting(false)
            }
            .shadow(
                color: Color.black.opacity(dark ? (hovered ? 0.34 : 0.22) : (hovered ? 0.08 : 0.04)),
                radius: hovered ? 6 : 3,
                y: hovered ? 2 : 1
            )
            .contentShape(shape)
            .onHover { hovered = $0 }
            .animation(Motion.animation(.micro), value: hovered)
    }
}

/// Minimal Linear-style filter navigation rail for the Work page:
/// restrained search + Status filter group + Supervisor filter group.
struct WorkList: View {
    let model: WorkModel
    var titleInset: CGFloat = Space.m
    @FocusState private var searchFocused: Bool
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        let dark = scheme == .dark
        let queryBinding = Binding(
            get: { model.searchQuery },
            set: { model.searchQuery = $0 }
        )
        VStack(alignment: .leading, spacing: 0) {
            Text("活")
                .font(.system(size: Metrics.chatTitle, weight: .semibold))
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.leading, titleInset)
                .padding(.trailing, Space.m)
                .chatTitleBar()
                .overlay(alignment: .bottom) { Hairline() }

            HStack(spacing: Space.xxs) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 12, weight: .medium))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .accessibilityHidden(true)
                TextField("搜索标题或主管", text: queryBinding)
                    .textFieldStyle(.plain)
                    .font(.system(size: 12.5))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .focused($searchFocused)
                    .accessibilityIdentifier("work-search")
                ChatFieldClearButton(visible: !model.searchQuery.isEmpty, help: "清除搜索") {
                    model.searchQuery = ""
                }
            }
            .padding(.horizontal, Space.xs)
            .frame(height: 32)
            .background(ChatPalette.surface(.paper, dark: dark),
                        in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
            .overlay {
                RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                    .strokeBorder(ChatPalette.edge(dark))
                    .allowsHitTesting(false)
            }
            .chatFocusRing(searchFocused)
            .padding(.horizontal, Space.s)
            .padding(.top, Space.s)
            .padding(.bottom, Space.xs)

            ScrollView {
                VStack(alignment: .leading, spacing: Space.s) {
                    VStack(alignment: .leading, spacing: 2) {
                        sectionHeader("状态", dark: dark)
                        ForEach(WorkModel.StatusFilter.allCases) { filter in
                            statusFilterRow(filter, dark: dark)
                        }
                    }

                    VStack(alignment: .leading, spacing: 2) {
                        sectionHeader("按主管", dark: dark)
                        ownerFilterRow(
                            id: "all",
                            title: "全部主管",
                            count: model.allOwnersCount,
                            selected: model.ownerFilter == nil,
                            dark: dark
                        ) {
                            Image(systemName: "person.2")
                                .font(.system(size: 11, weight: .medium))
                                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                                .frame(width: 18, height: 18)
                                .accessibilityHidden(true)
                        } action: {
                            model.ownerFilter = nil
                        }

                        ForEach(model.activeOwners) { owner in
                            let style = BotAvatarStyle.resolve(
                                id: owner.id,
                                type: owner.bot?.type ?? "supervisor",
                                avatar: owner.bot?.avatar ?? BotAvatarStyle.defaultAvatar,
                                dark: dark
                            )
                            ownerFilterRow(
                                id: owner.id,
                                title: owner.name,
                                count: owner.count,
                                selected: model.ownerFilter == owner.id,
                                dark: dark
                            ) {
                                BotAvatar(style: style, size: 18)
                                    .accessibilityHidden(true)
                            } action: {
                                model.ownerFilter = owner.id
                            }
                        }
                    }

                    if model.hasActiveFilters {
                        Button {
                            model.clearFilters()
                        } label: {
                            Label("重置筛选", systemImage: "arrow.counterclockwise")
                                .font(.system(size: 12, weight: .medium))
                                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                                .padding(.horizontal, Space.xs)
                                .padding(.vertical, Space.xxs)
                        }
                        .buttonStyle(TextButtonStyle())
                        .padding(.horizontal, Space.xxs)
                        .accessibilityIdentifier("work-filter-reset")
                    }
                }
                .padding(.horizontal, Space.xs)
                .padding(.vertical, Space.xxs)
                .background { OverlayScrollers(hideHorizontal: true).accessibilityHidden(true) }
            }
        }
        .background { ChatSidebarFill() }
        .overlay(alignment: .trailing) { Hairline(vertical: true) }
    }

    private func sectionHeader(_ title: String, dark: Bool) -> some View {
        Text(title)
            .font(.system(size: 11, weight: .semibold))
            .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
            .padding(.horizontal, Space.xs)
            .padding(.top, Space.xxs)
            .padding(.bottom, 2)
    }

    private func statusFilterRow(_ filter: WorkModel.StatusFilter, dark: Bool) -> some View {
        let selected = model.statusFilter == filter
        let count = model.statusCount(filter)
        return Button {
            model.statusFilter = filter
        } label: {
            HStack(spacing: Space.xs) {
                Circle()
                    .fill(filterDotColor(filter, dark: dark))
                    .frame(width: 8, height: 8)
                    .frame(width: 18, height: 18)
                    .accessibilityHidden(true)
                Text(filter.label)
                    .font(.system(size: 13, weight: selected ? .semibold : .regular))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .lineLimit(1)
                Spacer(minLength: Space.xxs)
                countCapsule(count, selected: selected, dark: dark)
            }
            .padding(.horizontal, Space.xs)
            .frame(maxWidth: .infinity, minHeight: Metrics.textRow, alignment: .leading)
        }
        .buttonStyle(RowButtonStyle(selected: selected))
        .accessibilityIdentifier("work-filter-status-\(filter.rawValue)")
    }

    private func ownerFilterRow<Icon: View>(
        id: String,
        title: String,
        count: Int,
        selected: Bool,
        dark: Bool,
        @ViewBuilder icon: () -> Icon,
        action: @escaping () -> Void
    ) -> some View {
        Button(action: action) {
            HStack(spacing: Space.xs) {
                icon()
                Text(verbatim: title)
                    .font(.system(size: 13, weight: selected ? .semibold : .regular))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .lineLimit(1)
                    .truncationMode(.tail)
                Spacer(minLength: Space.xxs)
                countCapsule(count, selected: selected, dark: dark)
            }
            .padding(.horizontal, Space.xs)
            .frame(maxWidth: .infinity, minHeight: Metrics.textRow, alignment: .leading)
        }
        .buttonStyle(RowButtonStyle(selected: selected))
        .accessibilityIdentifier("work-filter-owner-\(id)")
    }

    private func countCapsule(_ count: Int, selected: Bool, dark: Bool) -> some View {
        Text(count.formatted())
            .monospacedDigit()
            .font(.system(size: 11, weight: .medium))
            .foregroundStyle(ChatPalette.ink(selected ? .primary : .secondary, dark: dark))
            .padding(.horizontal, 7)
            .padding(.vertical, 2)
            .background(ChatPalette.surface(selected ? .paper : .selected, dark: dark), in: Capsule())
    }
}

struct WorkView: View {
    let model: WorkModel
    /// Supplied by the shell so the empty board can send the person to the
    /// conversation page. Left nil here because the shell owns that navigation.
    var onOpenConversation: (() -> Void)? = nil
    var showsContext = false
    var toggleContext: (() -> Void)?
    #if DEBUG
    var measureCard: ((String, CGSize) -> Void)? = nil
    #endif
    @State private var detailOpen = false
    @State private var shownReference: WorkContentReference?
    /// A verdict the person picked but has not confirmed yet.
    @State private var pendingVerdict: PendingOwnerVerdict?
    /// Ties a card's old place to its new one when it changes column (B5).
    @Namespace private var cards
    @Environment(\.colorScheme) private var scheme
    /// The four usual columns stay. Others appear when they contain a card.
    private let columns = ["new", "running", "pending", "waiting", "done", "unknown", "dropped"]
    private var placeableTasks: [AnpaiAPI.Task] { model.placeableTasks }
    private var boardTasks: [AnpaiAPI.Task] { model.filteredTasks }
    private var groupedCards: [String: [AnpaiAPI.Task]] { Dictionary(grouping: boardTasks, by: model.boardState) }
    private var showsDetailDrawer: Bool { detailOpen && model.selected != nil }
    private var showsListWarning: Bool { model.listReadFailed || model.unreadableTasks > 0 }
    /// Which card is in which column. The board animates only when this changes, so a poll that reads
    /// the same states moves nothing.
    var placement: [String] { boardTasks.map { "\($0.id)|\(model.boardState($0))" }.sorted() }

    var body: some View {
        let dark = scheme == .dark
        VStack(spacing: 0) {
            header
            listWarning
            GeometryReader { geometry in
                let dockSideBySide = geometry.size.width >= 900
                let drawerWidth = dockSideBySide ? min(440, max(340, geometry.size.width * 0.40)) : geometry.size.width
                HStack(spacing: 0) {
                    if !showsDetailDrawer || dockSideBySide {
                        mainCanvas
                            .frame(maxWidth: .infinity, maxHeight: .infinity)
                    }
                    if showsDetailDrawer, let task = model.selected {
                        if dockSideBySide {
                            Hairline(vertical: true)
                        }
                        detailDrawer(task)
                            .frame(width: drawerWidth, alignment: .topLeading)
                            .frame(maxHeight: .infinity)
                            .background(ChatPalette.surface(.paper, dark: dark))
                    }
                }
            }
            .background(ChatPalette.surface(.paper, dark: dark))
        }
        .onChange(of: model.selectionRequest) { _, _ in detailOpen = true }
        .onChange(of: model.selectedID) { _, id in
            if id == nil { detailOpen = false }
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

    private var mainCanvas: some View {
        // One slot over both, so the words stay their 400ms when the cards arrive. Cards already
        // on the board are never covered.
        LoadingSlot(owner: ObjectIdentifier(model), waited: model.listShowsProgress && placeableTasks.isEmpty) {
            VStack(spacing: Space.s) {
                ProgressView()
                Text("正在读取…").foregroundStyle(ShellPalette.soft(scheme == .dark))
            }.frame(maxWidth: .infinity, maxHeight: .infinity)
        } content: {
            if placeableTasks.isEmpty {
                boardEmpty
            } else if boardTasks.isEmpty && model.hasActiveFilters {
                filteredEmpty
            } else if model.displayMode == .list {
                taskListTable
            } else {
                boardColumns
            }
        }
    }

    private var header: some View {
        let dark = scheme == .dark
        return HStack(spacing: Space.s) {
            Text(model.displayMode.label)
                .font(.system(size: Metrics.chatTitle, weight: .semibold))
            if model.hasActiveFilters {
                Text("\(boardTasks.count) 件")
                    .monospacedDigit()
                    .font(.system(size: 11.5, weight: .medium))
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    .padding(.horizontal, Space.xs)
                    .padding(.vertical, 3)
                    .background(ChatPalette.surface(.selected, dark: dark), in: Capsule())
            }
            Spacer(minLength: 0)
            modeSwitcher(dark: dark)
            if !model.tasks.isEmpty {
                SmallIconButton(
                    showsDetailDrawer ? "sidebar.trailing" : "list.bullet",
                    help: showsDetailDrawer ? "收起详情" : "查看详情",
                    selected: showsDetailDrawer
                ) {
                    if showsDetailDrawer {
                        detailOpen = false
                    } else if model.selected != nil {
                        detailOpen = true
                    } else if let first = boardTasks.first ?? model.tasks.first {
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

    private func modeSwitcher(dark: Bool) -> some View {
        HStack(spacing: 2) {
            modeButton(.board, symbol: "square.grid.2x2", dark: dark)
            modeButton(.list, symbol: "list.bullet", dark: dark)
        }
        .padding(2)
        .background(ChatPalette.surface(.selected, dark: dark),
                    in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
    }

    private func modeButton(_ mode: WorkModel.DisplayMode, symbol: String, dark: Bool) -> some View {
        let active = model.displayMode == mode
        return Button {
            model.displayMode = mode
        } label: {
            HStack(spacing: 4) {
                Image(systemName: symbol)
                    .font(.system(size: 11, weight: .medium))
                    .accessibilityHidden(true)
                Text(mode.label)
                    .font(.system(size: 12, weight: active ? .semibold : .regular))
            }
            .foregroundStyle(ChatPalette.ink(active ? .primary : .secondary, dark: dark))
            .padding(.horizontal, Space.xs)
            .frame(height: 24)
            .background {
                if active {
                    RoundedRectangle(cornerRadius: 6, style: .continuous)
                        .fill(ChatPalette.surface(.paper, dark: dark))
                }
            }
        }
        .buttonStyle(ChatButtonStyle(radius: 6))
        .accessibilityIdentifier("work-mode-\(mode.rawValue)")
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

    // MARK: - Board View

    private func visibleColumns(groups: [String: [AnpaiAPI.Task]]) -> [String] {
        switch model.statusFilter {
        case .all:
            return columns.filter { !["pending", "unknown", "dropped"].contains($0) || groups[$0] != nil }
        case .new:
            return ["new"]
        case .running:
            return ["running"]
        case .waiting:
            return groups["pending"] != nil ? ["pending", "waiting"] : ["waiting"]
        case .done:
            return ["done"]
        }
    }

    private func boardColumn(_ state: String, tasks: [AnpaiAPI.Task], width: CGFloat?) -> some View {
        let dark = scheme == .dark
        return VStack(alignment: .leading, spacing: Space.xs) {
            HStack(spacing: Space.xs) {
                Circle()
                    .fill(taskStateDotColor(state, dark: dark))
                    .frame(width: 8, height: 8)
                    .accessibilityHidden(true)
                Text(taskStatus(state))
                    .font(.system(size: 13, weight: .semibold))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                Text(tasks.count.formatted())
                    .monospacedDigit()
                    .font(.system(size: 11, weight: .medium))
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    .padding(.horizontal, 7)
                    .padding(.vertical, 2)
                    .background(ChatPalette.surface(.selected, dark: dark), in: Capsule())
                    .accessibilityLabel("\(tasks.count) 件")
                    .accessibilityIdentifier("work-column-count-\(state)")
                Spacer(minLength: 0)
            }
            .padding(.horizontal, 2)
            .padding(.bottom, 2)

            if tasks.isEmpty {
                VStack(spacing: Space.xxs) {
                    Text("暂无")
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                }
                .frame(maxWidth: .infinity, minHeight: 112)
                .accessibilityIdentifier("work-column-empty-\(state)")
            } else {
                VStack(alignment: .leading, spacing: Space.xs) {
                    ForEach(tasks, id: \.id) { task in
                        card(task)
                    }
                }
            }
        }
        .padding(10)
        .frame(maxWidth: width == nil ? .infinity : max(width ?? 0, WorkBoardLayout.maxCardWidth), alignment: .topLeading)
        .frame(width: width, alignment: .topLeading)
        .background(
            ChatPalette.surface(.sidebar, dark: dark),
            in: RoundedRectangle(cornerRadius: 12, style: .continuous)
        )
        .overlay {
            RoundedRectangle(cornerRadius: 12, style: .continuous)
                .strokeBorder(ChatPalette.line(dark))
                .allowsHitTesting(false)
        }
        .transition(Motion.appear)
    }

    private var boardColumns: some View {
        GeometryReader { geometry in
            let groups = groupedCards
            let visible = visibleColumns(groups: groups)
            let available = max(0, geometry.size.width - 2 * Space.m)
            let singleColumnWidth = min(available, 360)
            let width = visible.count == 1
                ? singleColumnWidth
                : WorkBoardLayout.columnWidth(available: available, count: visible.count, spacing: Space.s)
            let fits = visible.count == 1
                || width * CGFloat(visible.count) + Space.s * CGFloat(visible.count - 1) <= available + 0.5
            ScrollView(.vertical) {
                Group {
                    if fits {
                        HStack(alignment: .top, spacing: Space.s) {
                            ForEach(visible, id: \.self) { state in
                                boardColumn(state, tasks: groups[state] ?? [], width: width)
                            }
                            if visible.count == 1 {
                                Spacer(minLength: 0)
                            }
                        }
                    } else {
                        let gridCount = available >= 460 ? 2 : 1
                        let gridColumns = Array(repeating: GridItem(.flexible(), spacing: Space.s, alignment: .top),
                                                count: gridCount)
                        LazyVGrid(columns: gridColumns, alignment: .leading, spacing: Space.s) {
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

    /// Compact, high-density Kanban card (strictly 2-line title + 1-line meta footer, <= 96pt tall).
    private func card(_ task: AnpaiAPI.Task) -> some View {
        let dark = scheme == .dark
        let assignee = model.cardAssignee(for: task)
        let badge = model.cardBadge(for: task)
        let avatarStyle = BotAvatarStyle.resolve(
            id: assignee.botID,
            type: assignee.bot?.type ?? (assignee.isExecutor ? "worker" : "supervisor"),
            avatar: assignee.bot?.avatar ?? BotAvatarStyle.defaultAvatar,
            dark: dark
        )
        let selected = task.id == model.selectedID && showsDetailDrawer
        return Button { openTask(task.id) } label: {
            VStack(alignment: .leading, spacing: Space.xs) {
                Text(verbatim: WorkModel.cardTitle(task.title))
                    .font(.system(size: 13.5, weight: .semibold))
                    .lineSpacing(2)
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .lineLimit(2)
                    .truncationMode(.tail)
                    .multilineTextAlignment(.leading)
                    .frame(maxWidth: .infinity, alignment: .leading)
                HStack(spacing: Space.xxs) {
                    BotAvatar(style: avatarStyle, size: 18)
                        .accessibilityHidden(true)
                    Text(verbatim: assignee.name)
                        .font(.system(size: 11.5, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .lineLimit(1)
                        .truncationMode(.tail)
                    Spacer(minLength: Space.xxs)
                    WorkBadgePill(badge: badge)
                    if assignee.isExecutor && assignee.botID != task.owner_bot {
                        Text(verbatim: model.shortOwnerLabel(task.owner_bot))
                            .font(.system(size: 11))
                            .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                            .lineLimit(1)
                            .truncationMode(.tail)
                    }
                }
            }
            .padding(.horizontal, Space.s)
            .padding(.vertical, 10)
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .buttonStyle(WorkCardButtonStyle(selected: selected, radius: 10))
        #if DEBUG
        .onGeometryChange(for: CGSize.self) { $0.size } action: { measureCard?(task.id, $0) }
        #endif
        .accessibilityIdentifier("work-card-\(task.id)")
        .motionMatched(id: task.id, in: cards)
        .transition(Motion.appear)
    }

    // MARK: - Compact List View

    private var taskListTable: some View {
        let dark = scheme == .dark
        return VStack(spacing: 0) {
            HStack(spacing: Space.s) {
                Text("任务")
                Spacer(minLength: Space.s)
                Text("执行 / 主管")
                    .frame(minWidth: 110, alignment: .trailing)
                Text("状态")
                    .frame(width: 76, alignment: .trailing)
            }
            .font(.system(size: 11, weight: .semibold))
            .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
            .padding(.horizontal, Space.m)
            .padding(.vertical, Space.xs)
            .background(ChatPalette.surface(.sidebar, dark: dark))
            .overlay(alignment: .bottom) { Hairline() }

            ScrollView(.vertical) {
                LazyVStack(spacing: 2) {
                    ForEach(boardTasks, id: \.id) { task in
                        listRow(task, dark: dark)
                    }
                }
                .padding(.horizontal, Space.xs)
                .padding(.vertical, Space.xs)
                .background { OverlayScrollers(hideHorizontal: true).accessibilityHidden(true) }
            }
        }
    }

    private func listRow(_ task: AnpaiAPI.Task, dark: Bool) -> some View {
        let state = model.boardState(task)
        let assignee = model.cardAssignee(for: task)
        let badge = model.cardBadge(for: task)
        let avatarStyle = BotAvatarStyle.resolve(
            id: assignee.botID,
            type: assignee.bot?.type ?? (assignee.isExecutor ? "worker" : "supervisor"),
            avatar: assignee.bot?.avatar ?? BotAvatarStyle.defaultAvatar,
            dark: dark
        )
        let selected = task.id == model.selectedID && showsDetailDrawer
        return Button { openTask(task.id) } label: {
            HStack(spacing: Space.s) {
                Circle()
                    .fill(taskStateDotColor(state, dark: dark))
                    .frame(width: 8, height: 8)
                    .accessibilityHidden(true)
                Text(verbatim: WorkModel.cardTitle(task.title))
                    .font(.system(size: 13, weight: .medium))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .lineLimit(1)
                    .truncationMode(.tail)
                    .frame(maxWidth: .infinity, alignment: .leading)
                HStack(spacing: Space.xxs) {
                    BotAvatar(style: avatarStyle, size: 18)
                        .accessibilityHidden(true)
                    Text(verbatim: assignee.name)
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .lineLimit(1)
                        .truncationMode(.tail)
                    if assignee.isExecutor && assignee.botID != task.owner_bot {
                        Text("·")
                            .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                            .accessibilityHidden(true)
                        Text(verbatim: model.shortOwnerLabel(task.owner_bot))
                            .font(.system(size: 11.5))
                            .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                            .lineLimit(1)
                            .truncationMode(.tail)
                    }
                }
                .frame(maxWidth: 210, alignment: .trailing)
                WorkBadgePill(badge: badge)
                    .frame(minWidth: 64, alignment: .trailing)
            }
            .padding(.horizontal, Space.s)
            .frame(maxWidth: .infinity, minHeight: Metrics.row, alignment: .leading)
        }
        .buttonStyle(RowButtonStyle(selected: selected))
        .accessibilityIdentifier("work-list-row-\(task.id)")
    }

    // MARK: - Right-side Detail Drawer

    private func detailDrawer(_ task: AnpaiAPI.Task) -> some View {
        let dark = scheme == .dark
        let state = model.boardState(task)
        let note = model.note(task)
        let shortTitle = WorkModel.cardTitle(task.title)
        let fullTitle = DisplayText.clean(task.title).trimmingCharacters(in: .whitespacesAndNewlines)
        let showsFullBody = !fullTitle.isEmpty && fullTitle != shortTitle
        let ownerBot = model.bot(task.owner_bot)
        let ownerStyle = BotAvatarStyle.resolve(
            id: task.owner_bot,
            type: ownerBot?.type ?? "supervisor",
            avatar: ownerBot?.avatar ?? BotAvatarStyle.defaultAvatar,
            dark: dark
        )

        return VStack(spacing: 0) {
            HStack(spacing: Space.xs) {
                HStack(spacing: 6) {
                    Circle()
                        .fill(taskStateDotColor(state, dark: dark))
                        .frame(width: 8, height: 8)
                        .accessibilityHidden(true)
                    Text(taskStatus(state))
                        .font(.system(size: 12, weight: .semibold))
                        .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                }
                .padding(.horizontal, Space.xs)
                .padding(.vertical, 4)
                .background(ChatPalette.surface(.selected, dark: dark), in: Capsule())

                HStack(spacing: 5) {
                    BotAvatar(style: ownerStyle, size: 18)
                        .accessibilityHidden(true)
                    Text(verbatim: DisplayText.clean(model.name(task.owner_bot)))
                        .font(.system(size: 12, weight: .medium))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .lineLimit(1)
                        .truncationMode(.tail)
                }

                Spacer(minLength: Space.xs)

                SmallIconButton("xmark", help: "关闭详情") {
                    detailOpen = false
                }
                .accessibilityIdentifier("work-detail-close")
            }
            .padding(.horizontal, Space.m)
            .padding(.vertical, Space.s)
            .overlay(alignment: .bottom) { Hairline() }

            ScrollView(.vertical) {
                VStack(alignment: .leading, spacing: Space.m) {
                    VStack(alignment: .leading, spacing: Space.xs) {
                        Text(verbatim: shortTitle.isEmpty ? fullTitle : shortTitle)
                            .font(.system(size: 16, weight: .semibold))
                            .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                            .textSelection(.enabled)
                        if showsFullBody {
                            VStack(alignment: .leading, spacing: Space.xxs) {
                                Text("完整说明")
                                    .font(.system(size: 11.5, weight: .semibold))
                                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                Text(verbatim: fullTitle)
                                    .font(.system(size: 13))
                                    .lineSpacing(3)
                                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                                    .textSelection(.enabled)
                                    .frame(maxWidth: .infinity, alignment: .leading)
                            }
                            .padding(Space.s)
                            .background(
                                ChatPalette.surface(.sidebar, dark: dark),
                                in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                            )
                            .overlay {
                                RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                                    .strokeBorder(ChatPalette.line(dark))
                                    .allowsHitTesting(false)
                            }
                            .accessibilityIdentifier("work-detail-full-body")
                        }
                    }

                    if let projection = model.projection {
                        VStack(alignment: .leading, spacing: Space.xxs) {
                            HStack(spacing: Space.xs) {
                                Text("项目状态")
                                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                Text(nodeStatus(projection.source_state))
                                    .fontWeight(.medium)
                            }
                            if let sentence = note.sentence {
                                Text(sentence).foregroundStyle(ShellPalette.warningText(dark))
                            }
                        }
                        .padding(Space.s)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(
                            ChatPalette.surface(.sidebar, dark: dark),
                            in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                        )
                    } else if model.projectionUnavailable {
                        Text("项目状态暂不可用").foregroundStyle(ShellPalette.warningText(dark))
                    }

                    if model.dispatchBlocksUnavailable {
                        Text("读不到派工记录").foregroundStyle(ShellPalette.blockedText(dark))
                            .accessibilityIdentifier("work-dispatch-blocks-unavailable")
                    }
                    if !model.dispatchBlocks.isEmpty {
                        Text("派工受阻记录").font(.system(size: 13, weight: .semibold))
                        ForEach(model.dispatchBlocks.reversed()) { block in
                            VStack(alignment: .leading, spacing: Space.xs) {
                                Text("\(dispatchRole(block.role)) · \(SessionDate.label(block.created_at))")
                                    .foregroundStyle(ShellPalette.soft(dark))
                                if let sentence = model.blockSentence(block) {
                                    Text(sentence)
                                }
                            }
                            .padding(Space.s)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(ChatPalette.surface(.sidebar, dark: dark),
                                        in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
                            .accessibilityIdentifier("work-dispatch-block-\(block.id)")
                        }
                    }

                    if let error = model.detailError {
                        HStack {
                            Text(error).foregroundStyle(ShellPalette.blockedText(dark))
                            Button("重新读取") { Task { await model.refreshDetail() } }
                                .buttonStyle(TextButtonStyle())
                                .accessibilityIdentifier("work-detail-retry")
                        }
                    }

                    LoadingSlot(owner: task.id, waited: model.detailShowsProgress) {
                        ProgressView("正在读取执行与验收记录…").controlSize(.small)
                            .foregroundStyle(ShellPalette.soft(dark))
                    } content: {
                        records
                    }

                    ownerReviewControls(task)

                    if !task.evidence.isEmpty {
                        VStack(alignment: .leading, spacing: Space.xs) {
                            Text("证据").font(.system(size: 13, weight: .semibold))
                            ForEach(task.evidence, id: \.sha256) { ref in
                                reference(ref.path, ref).accessibilityIdentifier("work-evidence-\(ref.sha256)")
                            }
                        }
                    }
                }
                .font(.system(size: 13))
                .padding(Space.m)
                .frame(maxWidth: .infinity, alignment: .leading)
                .background { OverlayScrollers(hideHorizontal: true).accessibilityHidden(true) }
            }
            .id(task.id)

            if model.canCloseOut(task) || model.taskActionError(for: task.id) != nil {
                detailActionFooter(task, dark: dark)
            }
        }
    }

    private func detailActionFooter(_ task: AnpaiAPI.Task, dark: Bool) -> some View {
        VStack(alignment: .leading, spacing: Space.xs) {
            if let actionError = model.taskActionError(for: task.id) {
                HStack(alignment: .top, spacing: Space.xs) {
                    Image(systemName: "exclamationmark.triangle.fill")
                        .font(.system(size: 12))
                        .foregroundStyle(ChatTone.failure.text(dark: dark))
                        .padding(.top, 2)
                        .accessibilityHidden(true)
                    Text(verbatim: actionError)
                        .font(.system(size: 12))
                        .foregroundStyle(ChatTone.failure.text(dark: dark))
                        .frame(maxWidth: .infinity, alignment: .leading)
                }
                .padding(Space.xs)
                .background(
                    ChatTone.failure.hint(dark: dark) ?? Color(hex: dark ? 0x412624 : 0xFDF1F0),
                    in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                )
                .accessibilityIdentifier("work-task-action-error")
            }

            if model.canCloseOut(task) {
                HStack(spacing: Space.xs) {
                    if model.canMarkDone(task) {
                        Button {
                            Task { await model.updateTaskState(task, to: "done") }
                        } label: {
                            Label("标记已完成", systemImage: "checkmark.circle")
                        }
                        .buttonStyle(ChatPrimaryButtonStyle())
                        .disabled(model.taskActionInFlight != nil)
                        .accessibilityIdentifier("work-mark-done-\(task.id)")
                    }

                    if model.canCancelTask(task) {
                        Button("取消任务") {
                            Task { await model.updateTaskState(task, to: "dropped") }
                        }
                        .buttonStyle(ChatSecondaryButtonStyle())
                        .disabled(model.taskActionInFlight != nil)
                        .accessibilityIdentifier("work-cancel-task-\(task.id)")
                    }

                    if model.taskActionInFlight == task.id {
                        ProgressView().controlSize(.small)
                    }
                    Spacer(minLength: 0)
                }
            }
        }
        .padding(.horizontal, Space.m)
        .padding(.vertical, Space.s)
        .background(ChatPalette.surface(.sidebar, dark: dark))
        .overlay(alignment: .top) { Hairline() }
    }

    /// 「通过」「要求返工」: only while the service still waits for this person's verdict, and only
    /// after a confirmation, because a verdict cannot be taken back.
    @ViewBuilder private func ownerReviewControls(_ task: AnpaiAPI.Task) -> some View {
        if model.awaitsOwnerReview(task) {
            VStack(alignment: .leading, spacing: Space.xs) {
                Text("你来验收").font(.system(size: 13, weight: .semibold))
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
            .background(ChatPalette.surface(.sidebar, dark: scheme == .dark),
                        in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
        }
        if let error = model.ownerReviewError {
            Text(error).foregroundStyle(ShellPalette.blockedText(scheme == .dark))
                .accessibilityIdentifier("work-owner-review-error")
        }
    }

    private var records: some View {
        let dark = scheme == .dark
        return VStack(alignment: .leading, spacing: Space.m) {
            VStack(alignment: .leading, spacing: Space.xs) {
                Text("执行").font(.system(size: 13, weight: .semibold))
                if model.runs.isEmpty && model.detailPhase == .loaded {
                    Text("还没有执行记录")
                        .font(.system(size: 12.5))
                        .foregroundStyle(ShellPalette.soft(dark))
                }
                ForEach(Array(model.runs.enumerated()), id: \.element.id) { index, run in
                    VStack(alignment: .leading, spacing: Space.xs) {
                        runHeader(run, index: index, dark: dark)
                        if index > 0 {
                            let previous = model.runs[index - 1]
                            if previous.executor != run.executor, model.reasons[previous.id] != nil {
                                Text("上次失败：\(DisplayText.clean(model.reason(previous.id)))")
                                    .font(.system(size: 12))
                                    .foregroundStyle(ShellPalette.soft(dark))
                            }
                        }
                        if let submission = model.graphSubmissions[run.id] {
                            Text(DisplayText.clean(submission))
                                .font(.system(size: 12))
                                .accessibilityIdentifier("graph-submission-status-\(run.id)")
                        }
                        if model.handoffFailures.contains(run.id) {
                            Text("读不到这一轮的交回")
                                .font(.system(size: 12))
                                .foregroundStyle(ShellPalette.blockedText(dark))
                        }
                        ForEach(model.handoffs[run.id] ?? [], id: \.sha256) { ref in
                            reference("交回", ref)
                                .accessibilityIdentifier("work-handoff-\(run.id)-\(ref.sha256)")
                        }
                    }
                    .padding(Space.s)
                    .frame(maxWidth: .infinity, alignment: .leading)
                    .background(ChatPalette.surface(.sidebar, dark: dark),
                                in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
                    .overlay {
                        RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
                            .strokeBorder(ChatPalette.line(dark))
                            .allowsHitTesting(false)
                    }
                }
            }

            VStack(alignment: .leading, spacing: Space.xs) {
                Text("验收").font(.system(size: 13, weight: .semibold))
                if model.reviews.isEmpty && model.ownerReviews.isEmpty && model.detailPhase == .loaded {
                    Text("还没有验收记录")
                        .font(.system(size: 12.5))
                        .foregroundStyle(ShellPalette.soft(dark))
                }
                ForEach(model.reviews, id: \.id) { review in
                    HStack {
                        Text(DisplayText.clean(model.name(review.reviewer_bot)))
                            .fontWeight(.medium)
                        Text(verdictText(review.verdict))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        Spacer()
                        reference("查看", review.notes_ref)
                            .accessibilityIdentifier("work-review-\(review.id)-notes")
                    }
                    .padding(Space.s)
                    .background(ChatPalette.surface(.sidebar, dark: dark),
                                in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
                }
                ForEach(model.ownerReviews, id: \.id) { record in
                    VStack(alignment: .leading, spacing: Space.xxs) {
                        HStack {
                            Text("你本人").fontWeight(.medium)
                            Text(verdictText(record.verdict))
                                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            Spacer()
                        }
                        if !record.reason.isEmpty {
                            Text(DisplayText.clean(record.reason)).foregroundStyle(ShellPalette.soft(dark))
                        }
                    }
                    .padding(Space.s)
                    .background(ChatPalette.surface(.sidebar, dark: dark),
                                in: RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous))
                    .accessibilityIdentifier("work-owner-review-\(record.id)")
                }
            }
        }
    }

    private func runHeader(_ run: AnpaiAPI.Run, index: Int, dark: Bool) -> some View {
        let executorBot = model.bot(run.executor)
        let avatarStyle = BotAvatarStyle.resolve(
            id: run.executor,
            type: executorBot?.type ?? "worker",
            avatar: executorBot?.avatar ?? BotAvatarStyle.defaultAvatar,
            dark: dark
        )
        let person = HStack(spacing: Space.xs) {
            BotAvatar(style: avatarStyle, size: 22)
                .accessibilityHidden(true)
            VStack(alignment: .leading, spacing: 2) {
                HStack(spacing: Space.xxs) {
                    Text(verbatim: DisplayText.clean(model.name(run.executor)))
                        .font(.system(size: 13, weight: .semibold))
                        .lineLimit(1)
                    if let label = model.runVersionLabel(at: index) {
                        Text(label)
                            .font(.system(size: 11, weight: .medium))
                            .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                            .accessibilityIdentifier("work-run-version-\(run.id)")
                    }
                }
                HStack(spacing: Space.xxs) {
                    Text(verbatim: DisplayText.clean(run.model))
                        .font(.system(size: 11.5))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .lineLimit(1)
                    Text("·")
                        .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                        .accessibilityHidden(true)
                    Text("思考 \(effortText(run.effort))")
                        .font(.system(size: 11.5))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                }
            }
        }
        let statusText = run.status == "done" ? "已结束" : (run.status == "unknown" ? "超时待确认" : taskStatus(run.status))
        let statusTone: WorkModel.BadgeTone = switch run.status {
        case "running", "queued": .pending
        case "unknown": .warning
        case "failed": .failure
        case "done": run.verdict == "pass" ? .success : (run.verdict == "fail" ? .failure : .warning)
        default: .neutral
        }
        let status = HStack(spacing: Space.xxs) {
            WorkBadgePill(badge: .init(text: statusText, tone: statusTone))
            if run.status == "done" {
                Text(verdictText(run.verdict))
                    .font(.system(size: 11))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
            }
        }
        return ViewThatFits(in: .horizontal) {
            HStack(alignment: .top) { person; Spacer(minLength: Space.s); status }
            VStack(alignment: .leading, spacing: Space.xs) { person; status }
        }
    }

    // MARK: - Empty States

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
                            .buttonStyle(ChatSecondaryButtonStyle())
                            .accessibilityIdentifier("work-open-conversation")
                    } else {
                        Text("去对话").foregroundStyle(ShellPalette.soft(scheme == .dark))
                    }
                }
            }
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private var filteredEmpty: some View {
        let dark = scheme == .dark
        return VStack(spacing: Space.s) {
            Text("没有符合当前筛选条件的活")
                .font(.system(size: 14, weight: .medium))
                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
            Button("清除筛选") {
                model.clearFilters()
            }
            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
            .accessibilityIdentifier("work-empty-clear-filters")
        }
        .frame(maxWidth: .infinity, maxHeight: .infinity)
    }

    private func openTask(_ id: String) {
        model.beginSelecting(id)
        detailOpen = true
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
            Text(verbatim: WorkModel.cardTitle(pending.task.title))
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
