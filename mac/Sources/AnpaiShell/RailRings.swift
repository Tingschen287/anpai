import LiangUI
import SwiftUI

/// Each ring button's frame in the shell's coordinate space. The open card is
/// placed beside the ring that opened it.
struct RingFramesKey: PreferenceKey {
    static let defaultValue: [String: Anchor<CGRect>] = [:]
    static func reduce(value: inout [String: Anchor<CGRect>], nextValue: () -> [String: Anchor<CGRect>]) {
        value.merge(nextValue(), uniquingKeysWith: { $1 })
    }
}

/// Where a box beside a rail control goes: centered on the control, kept inside the window.
enum PopoverPlacement {
    static func top(midY: CGFloat, height: CGFloat, windowHeight: CGFloat, margin: CGFloat = Space.xs) -> CGFloat {
        let height = max(height, 1)
        let raw = midY - height / 2
        let floor = max(margin, windowHeight - height - margin)
        return min(max(raw, margin), floor)
    }
}

/// Positions follow the visible sources, but detail actions always carry the source ID.
struct RailQuota: Equatable {
    let id: String
    let number: Int
    let left: Double?
    let stale: Bool
    let customLabel: String?
    let customLogoID: String?

    init(id: String, number: Int, left: Double?, available: Bool, stale: Bool,
         label: String? = nil, logoID: String? = nil) {
        self.id = id
        self.number = number
        self.left = available && left.map { (0...100).contains($0) } == true ? left : nil
        self.stale = stale
        self.customLabel = label
        self.customLogoID = logoID
    }

    var currentLeft: Double? { stale ? nil : left }
    var progress: CGFloat { (currentLeft ?? 0) / 100 }

    var value: String {
        if stale { return "已过期" }
        return left.map { "\(Int($0.rounded()))%" } ?? "—"
    }

    var label: String {
        if let customLabel, !customLabel.isEmpty { return customLabel }
        return LiangUI.Theme.source(id).name
    }

    var resolvedLogoID: String {
        customLogoID ?? RailRings.logoID(for: id)
    }

    var accessibilityLabel: String {
        let status = value == "—" ? "暂无数据" : value
        let source = id == "company" ? "公司额度" : label
        return "\(number)，\(source)，\(status)"
    }

    @MainActor func open(_ actions: any QuotaRingActions) { actions.toggle(id) }
}

enum RailRingEntry: Identifiable {
    case personal(QuotaRow)
    case channel(ChannelReading)

    var id: String {
        switch self {
        case .personal(let row): row.id
        case .channel(let reading): QuotaRingPreferences.channelRingID(reading.id)
        }
    }
}

struct RailRings: View {
    let model: any QuotaDataSource
    let state: any QuotaRingState
    let actions: any QuotaRingActions
    var ringConfig: QuotaRingPreferences? = nil

    static let visibleLimit = 5
    static let rowHeight = Metrics.ring + 20
    static let spacing = Space.xs
    static let compactWidth = Metrics.rail - Space.xs

    static func height(rows: Int) -> CGFloat {
        CGFloat(rows) * rowHeight + CGFloat(max(0, rows - 1)) * spacing
    }

    nonisolated static func logoID(for sourceID: String) -> String {
        switch sourceID {
        case "minimax-code": return "minimax"
        case "channel:new-api", "channel:jwipc": return "jwipc"
        default:
            if let raw = QuotaRingPreferences.rawChannelID(from: sourceID) {
                return raw == "new-api" || raw == "jwipc" ? "jwipc" : raw
            }
            return sourceID
        }
    }

    static func logoID(for channel: ChannelReading) -> String {
        let lowerName = channel.name.lowercased()
        if channel.id == "new-api" || channel.id == "jwipc"
            || channel.type == "new-api"
            || lowerName.contains("jwipc") || channel.name.contains("员工订阅") {
            return "jwipc"
        }
        return channel.id
    }

    static func logoSize(for sourceID: String) -> CGFloat {
        let resolved = logoID(for: sourceID)
        if resolved == "company" || resolved == "jwipc" {
            return Metrics.ring * 0.36
        }
        return Metrics.ring * 0.52
    }

    static func channelDisplayName(_ reading: ChannelReading) -> String {
        let trimmed = reading.name.trimmingCharacters(in: .whitespacesAndNewlines)
        if !trimmed.isEmpty { return trimmed }
        return reading.id == "new-api" || reading.id == "jwipc" ? "JWIPC" : reading.id
    }

    static func channelTooltip(_ reading: ChannelReading, selectedTier: String? = nil) -> String {
        let name = channelDisplayName(reading)
        if reading.stale {
            if let restricted = reading.restrictedStatusText() {
                return "\(name) · \(restricted)"
            }
            return "\(name) · 数据已过期"
        }
        if !reading.quotaEnabled {
            return "\(name) · 未开启渠道额度读取"
        }
        let floating = FloatingChannel(reading: reading, selectedTier: selectedTier)
        if let left = floating.remaining {
            let finiteTiers = reading.tiers.filter { $0.amount != "不限额" && $0.left.isFinite }
            let chosen = selectedTier.flatMap { key in
                finiteTiers.first { FloatingChannel.tierKey($0) == key }
            } ?? finiteTiers.min { $0.left < $1.left }
            if let tier = chosen, let amount = tier.amount, !amount.isEmpty {
                return "\(name) · \(tier.label) \(amount)（\(Int(left.rounded()))%）"
            }
            return "\(name) · 剩余 \(Int(left.rounded()))%"
        }
        if reading.tiers.contains(where: { $0.amount == "不限额" }) {
            return "\(name) · 不限额"
        }
        return "\(name) · \(reading.status.label)"
    }

    @MainActor
    static func visibleEntries(model: any QuotaDataSource, ringConfig: QuotaRingPreferences?) -> [RailRingEntry] {
        let combined: [RailRingEntry] =
            model.shownPersonal.map(RailRingEntry.personal)
            + model.shellFloatingChannels.map(RailRingEntry.channel)
        guard let ringConfig else { return combined }
        let visible = combined.filter { ringConfig.isShown($0.id) }
        let ordered = ringConfig.orderedIDs(visible.map(\.id))
        var byID: [String: RailRingEntry] = [:]
        for entry in visible where byID[entry.id] == nil {
            byID[entry.id] = entry
        }
        return ordered.compactMap { byID[$0] }
    }

    @MainActor
    static func visibleRingIDs(model: any QuotaDataSource, ringConfig: QuotaRingPreferences?) -> [String] {
        let entries = visibleEntries(model: model, ringConfig: ringConfig)
        let showsCompany = model.showsCompany && (ringConfig?.isShown(QuotaRingPreferences.companyID) ?? true)
        return entries.map(\.id) + (showsCompany ? [QuotaRingPreferences.companyID] : [])
    }

    private var visibleEntries: [RailRingEntry] {
        Self.visibleEntries(model: model, ringConfig: ringConfig)
    }

    private var showsCompany: Bool {
        guard model.showsCompany else { return false }
        guard let ringConfig else { return true }
        return ringConfig.isShown(QuotaRingPreferences.companyID)
    }

    var body: some View {
        let entries = visibleEntries
        let showsCompany = showsCompany
        let visibleScrollRows = Self.visibleLimit - (showsCompany ? 1 : 0)
        let visibleIDs = entries.map(\.id) + (showsCompany ? [QuotaRingPreferences.companyID] : [])
        VStack(spacing: Self.spacing) {
            if entries.count > visibleScrollRows {
                ScrollViewReader { proxy in
                    ScrollView {
                        rows(entries)
                            .background { OverlayScrollers(hideVertical: true, hideHorizontal: true).accessibilityHidden(true) }
                    }
                    .scrollIndicators(.never)
                    .frame(height: Self.height(rows: visibleScrollRows))
                    .onChange(of: state.open, initial: true) { _, id in
                        guard let id, id != "company" else { return }
                        proxy.scrollTo(id)
                    }
                    .onScrollPhaseChange { _, phase in
                        if phase == .interacting, let open = state.open, open != "company" {
                            actions.close()
                        }
                    }
                }
            } else {
                rows(entries)
            }

            if showsCompany {
                let quota = RailQuota(id: "company", number: entries.count + 1,
                                      left: model.companyTightest?.percentRemaining, available: true,
                                      stale: model.companyIsStale)
                RailRingButton(quota: quota, tooltip: QuotaText.companyHoverText(model),
                               state: state, actions: actions)
            }
        }
        .onChange(of: visibleIDs) { _, ids in
            if let open = state.open, !ids.contains(open) {
                actions.close()
            }
        }
    }

    private func rows(_ entries: [RailRingEntry]) -> some View {
        let selectedTiers = (state as? ShellRingState)?.channelTiers ?? [:]
        return VStack(spacing: Self.spacing) {
            ForEach(Array(entries.enumerated()), id: \.element.id) { index, entry in
                switch entry {
                case .personal(let row):
                    let selection = model.shellRingSelection(row.id)
                    let quota = RailQuota(id: row.id, number: index + 1, left: selection.left,
                                          available: selection.available, stale: selection.stale)
                    RailRingButton(quota: quota, tooltip: QuotaText.hoverText(row: row, plan: model.plan(for: row.id)),
                                   state: state, actions: actions)
                        .id(row.id)
                case .channel(let reading):
                    let ringID = QuotaRingPreferences.channelRingID(reading.id)
                    let selectedTier = selectedTiers[reading.id]
                    let selection = model.shellRingSelection(ringID, selectedChannelTier: selectedTier)
                    let quota = RailQuota(id: ringID, number: index + 1, left: selection.left,
                                          available: selection.available, stale: selection.stale,
                                          label: Self.channelDisplayName(reading),
                                          logoID: Self.logoID(for: reading))
                    RailRingButton(quota: quota, tooltip: Self.channelTooltip(reading, selectedTier: selectedTier),
                                   state: state, actions: actions)
                        .id(ringID)
                }
            }
        }
    }
}

/// Renders a known LiangUI logo or falls back to a crisp first-character badge for unknown custom channels.
struct ShellRingLogoView: View {
    let logoID: String
    let label: String
    let size: CGFloat
    @Environment(\.colorScheme) private var scheme

    var body: some View {
        if LiangUI.Logos.image(for: logoID, dark: scheme == .dark) != nil {
            SourceLogo(id: logoID, size: size)
        } else if !label.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            let trimmed = label.trimmingCharacters(in: .whitespacesAndNewlines)
            let badge = String(trimmed.prefix(1)).uppercased()
            Text(badge)
                .font(.system(size: size * 0.72, weight: .bold))
                .foregroundStyle(LiangUI.Theme.source(logoID).color)
                .frame(width: size, height: size)
        } else {
            SourceLogo(id: logoID, size: size)
        }
    }
}

private struct RailRingButton: View {
    let quota: RailQuota
    let tooltip: String
    let state: any QuotaRingState
    let actions: any QuotaRingActions
    @Environment(\.colorScheme) private var scheme

    /// The rail lays out as soon as the mode changes. Only the number fades in later.
    @State private var displayNumbers = false

    private var valueColor: Color {
        quota.stale ? ChatTone.warning.text(dark: scheme == .dark) : ChatPalette.ink(.secondary, dark: scheme == .dark)
    }

    private var ring: some View {
        let resolvedLogo = quota.resolvedLogoID
        return ZStack {
            Circle().strokeBorder(ChatPalette.edge(scheme == .dark), lineWidth: Metrics.ringStroke)
                .opacity(quota.stale ? 0 : 1)
            Circle().strokeBorder(valueColor, style: StrokeStyle(lineWidth: Metrics.ringStroke, dash: [2, 2]))
                .opacity(quota.stale ? 1 : 0)
            Circle().trim(from: 0, to: quota.progress).rotation(.degrees(-90))
                .stroke(LiangUI.Theme.tone(left: quota.currentLeft ?? 0),
                        style: StrokeStyle(lineWidth: Metrics.ringStroke, lineCap: .round))
                .padding(Metrics.ringStroke / 2)
                .animation(Motion.animation(.standard), value: quota.progress)
                .opacity(quota.stale ? 0 : 1)
            ShellRingLogoView(logoID: resolvedLogo, label: quota.label,
                              size: RailRings.logoSize(for: resolvedLogo))
                .opacity(quota.stale ? 0.5 : 1)
        }
        .frame(width: Metrics.ring, height: Metrics.ring)
        .animation(Motion.animation(.micro), value: quota.stale)
    }

    @ViewBuilder private var number: some View {
        if let left = quota.currentLeft {
            Text(quota.value)
                .contentTransition(Motion.content(.number(left)))
                .animation(Motion.animation(.standard), value: left)
        } else {
            Text(quota.value)
                .contentTransition(Motion.content(.text))
        }
    }

    var body: some View {
        let layoutNumbers = Motion.reduced ? state.numbers : displayNumbers
        return Button {
            quota.open(actions)
        } label: {
            VStack(spacing: 2) {
                ring
                Text(quota.label)
                    .font(.system(size: 10))
                    .lineLimit(1).minimumScaleFactor(0.8)
                    .foregroundStyle(valueColor)
                    .animation(Motion.animation(.micro), value: quota.stale)
            }
            .frame(width: RailRings.compactWidth - 4, height: RailRings.rowHeight)
            .padding(.horizontal, 2)
            .frame(maxWidth: .infinity, alignment: state.numbers ? .leading : .center)
            .overlay(alignment: .trailing) {
                Group {
                    if layoutNumbers {
                        number
                            .font(.system(size: 12, weight: .semibold)).monospacedDigit()
                            .foregroundStyle(valueColor)
                            .lineLimit(1)
                            .padding(.trailing, Space.xxs)
                            .transition(Motion.fade)
                    }
                }
                .animation(Motion.animation(.micro), value: Motion.reduced && state.numbers)
            }
            .clipped()
        }
        .buttonStyle(RailButtonStyle(selected: state.open == quota.id, hovered: state.hover == quota.id))
        .onChange(of: state.numbers, initial: true) { old, numbers in
            if old == numbers {
                displayNumbers = numbers
            } else if numbers {
                withAnimation(Motion.animation(.micro, after: .structure)) { displayNumbers = true }
            } else {
                withAnimation(Motion.animation(.micro)) { displayNumbers = false }
            }
        }
        .onHover { actions.hover(quota.id, $0) }
        .help(quota.stale ? "\(quota.label) · 数据已过期" : tooltip)
        .accessibilityLabel(quota.accessibilityLabel)
        .accessibilityIdentifier("ring-\(quota.id)")
        .anchorPreference(key: RingFramesKey.self, value: .bounds) { [quota.id: $0] }
    }
}

/// The rule above settings: 8 points of air, a hairline, 8 more.
struct RailRule: View {
    var body: some View {
        Hairline(length: Metrics.separator)
            .padding(.vertical, Space.xs - Space.xxs)
    }
}
