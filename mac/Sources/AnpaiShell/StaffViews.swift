import Observation
import SwiftUI

/// What the independent staff configuration page is showing on the right.
enum StaffSelection: Equatable, Hashable {
    case bot(String)
    case creating(UUID)
}

/// Destination held while waiting for the user to confirm discarding unsaved staff edits.
enum StaffSwitchTarget: Equatable {
    case selection(StaffSelection)
    case empty
}

/// Shared state for the `.staff` configuration page: owns the live embedded `BotEditorModel` and
/// guards switching between staff members or entering create mode when edits are unsaved, saving,
/// or waiting for an unconfirmed retry.
@MainActor
@Observable
final class StaffPageState {
    enum SwitchOutcome: Equatable {
        case switched
        case unchanged
        case needsConfirmation(StaffSwitchTarget)
        case blocked(String)
    }

    private(set) var selection: StaffSelection?
    private(set) var editor: BotEditorModel?
    var pendingSwitch: StaffSwitchTarget?
    var blockedNotice: String?

    init(selection: StaffSelection? = nil) {
        self.selection = selection
    }

    var showsDiscardAlert: Bool { pendingSwitch != nil }

    func reconcile(client: APIClient, bots: [AnpaiAPI.Bot]) {
        let staff = bots.filter { !BotAvatarStyle.supervisorTypes.contains($0.type) }
        switch selection {
        case .creating:
            if editor == nil || editor?.original != nil {
                editor = BotEditorModel(client: client, bot: nil, defaultRole: "worker")
            }
        case .bot(let id):
            if let bot = staff.first(where: { $0.id == id }) {
                if editor == nil || editor?.original?.id != bot.id {
                    editor = BotEditorModel(client: client, bot: bot, defaultRole: "worker")
                }
            } else {
                if let editor, editor.closeDisposition != .dismiss { return }
                commit(staff.first.map { .bot($0.id) }, client: client, bots: bots)
            }
        case nil:
            if let first = staff.first {
                commit(.bot(first.id), client: client, bots: bots)
            } else {
                editor = nil
            }
        }
    }

    @discardableResult
    func requestSelect(_ target: StaffSelection, client: APIClient, bots: [AnpaiAPI.Bot]) -> SwitchOutcome {
        if case .bot(let currentID) = selection, case .bot(let nextID) = target, currentID == nextID {
            blockedNotice = nil
            return .unchanged
        }
        return guardedSwitch(to: .selection(target), client: client, bots: bots)
    }

    @discardableResult
    func requestCancelCreate(client: APIClient, bots: [AnpaiAPI.Bot]) -> SwitchOutcome {
        guard case .creating = selection else { return .unchanged }
        let staff = bots.filter { !BotAvatarStyle.supervisorTypes.contains($0.type) }
        let target: StaffSwitchTarget = staff.first.map { .selection(.bot($0.id)) } ?? .empty
        return guardedSwitch(to: target, client: client, bots: bots)
    }

    func cancelSwitch() {
        pendingSwitch = nil
    }

    func confirmDiscardAndSwitch(client: APIClient, bots: [AnpaiAPI.Bot]) {
        guard let target = pendingSwitch else { return }
        pendingSwitch = nil
        blockedNotice = nil
        switch target {
        case .selection(let next):
            commit(next, client: client, bots: bots)
        case .empty:
            commit(nil, client: client, bots: bots)
        }
    }

    func handleSaved(_ saved: AnpaiAPI.Bot, model: ConversationModel) {
        editor?.applySaved(saved)
        model.botChanged(saved)
        blockedNotice = nil
        pendingSwitch = nil
        if !BotAvatarStyle.supervisorTypes.contains(saved.type) {
            selection = .bot(saved.id)
        } else {
            let staff = model.bots.filter { !BotAvatarStyle.supervisorTypes.contains($0.type) }
            commit(staff.first.map { .bot($0.id) }, client: model.client, bots: model.bots)
        }
    }

    func clearBlockedNoticeIfUnblocked() {
        if editor?.closeDisposition != .blocked {
            blockedNotice = nil
        }
    }

    private func guardedSwitch(to target: StaffSwitchTarget, client: APIClient,
                               bots: [AnpaiAPI.Bot]) -> SwitchOutcome {
        if let editor {
            switch editor.closeDisposition {
            case .blocked:
                let reason = editor.busy
                    ? "正在保存当前员工，请稍候再切换"
                    : "上次保存尚未确认，请先重试或处理完再切换"
                blockedNotice = reason
                pendingSwitch = nil
                return .blocked(reason)
            case .confirmDiscard:
                blockedNotice = nil
                pendingSwitch = target
                return .needsConfirmation(target)
            case .dismiss:
                break
            }
        }
        blockedNotice = nil
        pendingSwitch = nil
        switch target {
        case .selection(let next):
            commit(next, client: client, bots: bots)
        case .empty:
            commit(nil, client: client, bots: bots)
        }
        return .switched
    }

    private func commit(_ next: StaffSelection?, client: APIClient, bots: [AnpaiAPI.Bot]) {
        selection = next
        let staff = bots.filter { !BotAvatarStyle.supervisorTypes.contains($0.type) }
        switch next {
        case .creating:
            editor = BotEditorModel(client: client, bot: nil, defaultRole: "worker")
        case .bot(let id):
            if let bot = staff.first(where: { $0.id == id }) {
                editor = BotEditorModel(client: client, bot: bot, defaultRole: "worker")
            } else {
                editor = nil
            }
        case nil:
            editor = nil
        }
    }
}

/// Filterable list of non-supervisor staff members for the dedicated `.staff` configuration page.
struct StaffDirectory: Equatable {
    let items: [AnpaiAPI.Bot]
    let noMatch: String?

    init(_ bots: [AnpaiAPI.Bot], query: String) {
        let staff = bots.filter { !BotAvatarStyle.supervisorTypes.contains($0.type) }
        let term = query.trimmingCharacters(in: .whitespacesAndNewlines)
        items = staff.filter { bot in
            guard !term.isEmpty else { return true }
            if DisplayText.clean(bot.name).localizedCaseInsensitiveContains(term) { return true }
            return StaffModelSubtitle.resolve(for: bot).text.localizedCaseInsensitiveContains(term)
        }
        noMatch = !term.isEmpty && items.isEmpty ? "没找到「\(term)」" : nil
    }
}

/// Left column of the `.staff` configuration page: searchable list of all non-supervisor staff
/// members (colorful avatar + name + brand logo + clean model name + Chinese effort suffix) and a
/// `+` button to create a new staff member on the right.
struct StaffListView: View {
    let model: ConversationModel
    let pageState: StaffPageState
    let railWidth: CGFloat
    var shellBrand: CGRect?
    @State private var query = ""
    @FocusState private var searchFocused: Bool
    @State private var buttonsRight: CGFloat = 72
    @Environment(\.colorScheme) private var scheme

    private var dark: Bool { scheme == .dark }
    private var allStaff: [AnpaiAPI.Bot] {
        model.bots.filter { !BotAvatarStyle.supervisorTypes.contains($0.type) }
    }
    private var directory: StaffDirectory { StaffDirectory(model.bots, query: query) }

    var body: some View {
        let list = directory
        VStack(alignment: .leading, spacing: 0) {
            head
            searchBar
            Hairline().padding(.horizontal, Space.s).padding(.vertical, Space.xs)
            ScrollView {
                VStack(alignment: .leading, spacing: Space.xxs) {
                    if let noMatch = list.noMatch {
                        Text(verbatim: noMatch)
                            .font(.system(size: Metrics.chatNote))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .padding(Space.s)
                    } else if model.bots.isEmpty && model.connection == .unavailable {
                        Text("连不上本机服务")
                            .font(.system(size: Metrics.chatNote))
                            .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            .padding(Space.s)
                    } else if model.bots.isEmpty && !model.hasLoadedSnapshot {
                        LoadingSlot(owner: "staff-list-bots", reading: true) {
                            Text("正在读取员工…")
                                .font(.system(size: Metrics.chatCaption))
                                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                                .padding(Space.s)
                        }
                    } else if allStaff.isEmpty {
                        VStack(alignment: .leading, spacing: Space.xs) {
                            Text("还没有员工")
                                .font(.system(size: Metrics.chatNote))
                                .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                            Button("新建员工") {
                                pageState.requestSelect(.creating(UUID()), client: model.client, bots: model.bots)
                            }
                            .buttonStyle(ChatSecondaryButtonStyle(compact: true))
                        }
                        .padding(Space.s)
                    } else {
                        ForEach(list.items, id: \.id) { bot in
                            staffRow(bot)
                        }
                    }
                }
                .frame(maxWidth: .infinity, alignment: .leading)
                .padding(.vertical, Space.xxs)
                .background { OverlayScrollers().accessibilityHidden(true) }
            }
            .contentMargins(.horizontal, Space.xxs, for: .scrollContent)
            .padding(.horizontal, -Space.xxs)
        }
        .padding(.horizontal, Space.xs)
        .frame(maxHeight: .infinity)
        .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
        .background { ChatSidebarFill() }
        .overlay(alignment: .trailing) { Hairline(vertical: true) }
        .onChange(of: allStaff.map(\.id), initial: true) { _, _ in
            pageState.reconcile(client: model.client, bots: model.bots)
        }
    }

    private var head: some View {
        let brand = shellBrand ?? ChatLayout.brandFrame(rail: railWidth, buttonsRight: buttonsRight)
        let reserved = max(0, brand.maxX - railWidth + Space.xxs)
        return HStack(spacing: Space.xxs) {
            Text("员工")
                .font(.system(size: Metrics.chatTitle, weight: .semibold))
                .padding(.leading, Space.xxs)
                .lineLimit(1)
            Spacer(minLength: 0)
            ChatIconButton("plus", help: "新建员工") {
                pageState.requestSelect(.creating(UUID()), client: model.client, bots: model.bots)
            }
            .accessibilityIdentifier("staff-add")
        }
        .padding(.leading, shellBrand == nil ? Space.xs : reserved)
        .padding(.trailing, Space.xxs)
        .chatTitleBar()
        .background {
            if shellBrand == nil {
                WindowButtonBounds(right: $buttonsRight, search: nil)
            }
        }
    }

    private var searchBar: some View {
        ChatFieldBox(focused: searchFocused, minHeight: Metrics.chatAction) {
            HStack(spacing: Space.xxs) {
                Image(systemName: "magnifyingglass")
                    .font(.system(size: 12.5))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                    .accessibilityHidden(true)
                TextField("搜索员工", text: $query)
                    .textFieldStyle(.plain)
                    .focused($searchFocused)
                    .accessibilityIdentifier("staff-search")
                ChatFieldClearButton(visible: !query.isEmpty, help: "清空搜索") { query = "" }
            }
        }
        .padding(.horizontal, Space.xs)
        .padding(.bottom, Space.xxs)
    }

    private func staffRow(_ bot: AnpaiAPI.Bot) -> some View {
        let selected = pageState.selection == .bot(bot.id)
        let detail = model.detail(for: bot)
        let style = BotAvatarStyle.resolve(id: bot.id, type: bot.type, avatar: bot.avatar, dark: dark)
        return Button {
            pageState.requestSelect(.bot(bot.id), client: model.client, bots: model.bots)
        } label: {
            HStack(spacing: Space.s) {
                BotAvatar(style: style,
                          status: detail.status,
                          statusAlignment: .topLeading,
                          ringColor: ChatPalette.surface(selected ? .selected : .sidebar, dark: dark))
                VStack(alignment: .leading, spacing: Space.xxs) {
                    Text(DisplayText.clean(bot.name))
                        .font(.system(size: Metrics.chatList, weight: .semibold))
                    if !detail.line.isEmpty {
                        HStack(spacing: 4) {
                            if let brand = detail.modelBrand {
                                ModelBrandIcon(brand: brand, size: 12.5)
                            }
                            Text(verbatim: detail.line)
                                .font(.system(size: 12.5))
                                .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                        }
                    }
                }
                .lineLimit(1)
                .frame(maxWidth: .infinity, alignment: .leading)
            }
            .padding(.horizontal, Space.s)
            .frame(height: Metrics.chatPerson)
        }
        .buttonStyle(ChatRowButtonStyle(selected: selected))
        .accessibilityIdentifier("staff-\(bot.id)")
        .accessibilityAddTraits(selected ? .isSelected : [])
        .id(bot.id)
    }
}

/// Right column of the `.staff` configuration page: embeds the full `BotEditor` configuration form
/// directly (never mixing in chat timelines) and guards unsaved or in-flight switches.
struct StaffDetailView: View {
    let model: ConversationModel
    let pageState: StaffPageState
    @Environment(\.colorScheme) private var scheme

    private var dark: Bool { scheme == .dark }

    var body: some View {
        Group {
            if let editor = pageState.editor {
                BotEditor(
                    editor: editor,
                    embedded: true,
                    blockedNotice: pageState.blockedNotice,
                    onCancel: {
                        pageState.requestCancelCreate(client: model.client, bots: model.bots)
                    },
                    onSave: { saved in
                        pageState.handleSaved(saved, model: model)
                    }
                )
                .id(ObjectIdentifier(editor))
            } else {
                emptyPane
            }
        }
        .onChange(of: pageState.editor?.closeDisposition) { _, _ in
            pageState.clearBlockedNoticeIfUnblocked()
        }
        .onAppear {
            pageState.reconcile(client: model.client, bots: model.bots)
        }
        .alert("放弃未保存的改动？",
               isPresented: Binding(get: { pageState.showsDiscardAlert },
                                    set: { if !$0 { pageState.cancelSwitch() } })) {
            Button("放弃并切换", role: .destructive) {
                pageState.confirmDiscardAndSwitch(client: model.client, bots: model.bots)
            }
            .accessibilityIdentifier("staff-switch-discard")
            Button("继续编辑", role: .cancel) {
                pageState.cancelSwitch()
            }
            .accessibilityIdentifier("staff-switch-cancel")
        } message: {
            Text("当前员工的改动还没有保存，切换后会丢掉这些改动。")
        }
    }

    private var emptyPane: some View {
        VStack(spacing: 0) {
            HStack(spacing: Space.xs) {
                Image(systemName: "person.2")
                    .font(.system(size: Metrics.railSymbol))
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                    .frame(width: Metrics.rowIcon, height: Metrics.rowIcon)
                Text("员工配置")
                    .font(.system(size: Metrics.chatTitle, weight: .semibold))
                    .accessibilityIdentifier("staff-editor-title")
                Spacer(minLength: 0)
            }
            .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
            .padding(.leading, Space.l).padding(.trailing, Space.m)
            .chatTitleBar()
            .overlay(alignment: .bottom) { Hairline() }

            VStack(spacing: Space.s) {
                Image(systemName: "person.2")
                    .font(.system(size: 28, weight: .light))
                    .foregroundStyle(ChatPalette.ink(.mute, dark: dark))
                Text("选择一位员工查看配置，或新建员工")
                    .font(.system(size: Metrics.chatNote))
                    .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                Button("新建员工") {
                    pageState.requestSelect(.creating(UUID()), client: model.client, bots: model.bots)
                }
                .buttonStyle(ChatPrimaryButtonStyle())
                .accessibilityIdentifier("staff-empty-add")
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .background(ChatPalette.surface(.paper, dark: dark))
    }
}
