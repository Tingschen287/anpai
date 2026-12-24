import SwiftUI

/// What the independent staff configuration page is showing on the right.
enum StaffSelection: Equatable, Hashable {
    case bot(String)
    case creating(UUID)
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
    @Binding var selection: StaffSelection?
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
                            Button("新建员工") { selection = .creating(UUID()) }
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
        .onChange(of: allStaff.map(\.id), initial: true) { _, ids in
            reconcileSelection(ids: ids)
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
                selection = .creating(UUID())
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
        let selected = selection == .bot(bot.id)
        let detail = model.detail(for: bot)
        let style = BotAvatarStyle.resolve(id: bot.id, type: bot.type, avatar: bot.avatar, dark: dark)
        return Button {
            selection = .bot(bot.id)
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

    private func reconcileSelection(ids: [String]) {
        switch selection {
        case .creating:
            return
        case .bot(let id) where ids.contains(id):
            return
        default:
            selection = ids.first.map(StaffSelection.bot)
        }
    }
}

/// Right column of the `.staff` configuration page: embeds the full `BotEditor` configuration form
/// directly (never mixing in chat timelines).
struct StaffDetailView: View {
    let model: ConversationModel
    @Binding var selection: StaffSelection?
    @Environment(\.colorScheme) private var scheme

    private var dark: Bool { scheme == .dark }
    private var staff: [AnpaiAPI.Bot] {
        model.bots.filter { !BotAvatarStyle.supervisorTypes.contains($0.type) }
    }
    private var fallbackSelection: StaffSelection? {
        staff.first.map { .bot($0.id) }
    }

    var body: some View {
        switch selection {
        case .creating(let token):
            BotEditor(client: model.client, bot: nil, defaultRole: "worker", embedded: true,
                      onCancel: { selection = fallbackSelection }) { created in
                model.botChanged(created)
                if !BotAvatarStyle.supervisorTypes.contains(created.type) {
                    selection = .bot(created.id)
                } else {
                    selection = fallbackSelection
                }
            }
            .id(token)
        case .bot(let id):
            if let bot = staff.first(where: { $0.id == id }) {
                BotEditor(client: model.client, bot: bot, defaultRole: "worker", embedded: true) { saved in
                    model.botChanged(saved)
                    if BotAvatarStyle.supervisorTypes.contains(saved.type) {
                        selection = fallbackSelection
                    }
                }
                .id(bot.id)
            } else {
                emptyPane
            }
        case nil:
            emptyPane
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
                Button("新建员工") { selection = .creating(UUID()) }
                    .buttonStyle(ChatPrimaryButtonStyle())
                    .accessibilityIdentifier("staff-empty-add")
            }
            .frame(maxWidth: .infinity, maxHeight: .infinity)
        }
        .background(ChatPalette.surface(.paper, dark: dark))
    }
}
