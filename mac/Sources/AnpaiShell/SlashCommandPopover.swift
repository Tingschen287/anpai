import AppKit
import SwiftUI

/// Native macOS floating slash-command completion popover anchored above the composer.
struct SlashCommandPopover: View {
    static let cornerRadius: CGFloat = 12
    static let maxHeight: CGFloat = 240
    static let rowHeight: CGFloat = 34
    static let rowSpacing: CGFloat = 2
    static let verticalPadding: CGFloat = 6

    let items: [SlashCommandItem]
    let selectedIndex: Int
    let dark: Bool
    let onSelect: (SlashCommandItem) -> Void
    var onHover: ((Int) -> Void)? = nil

    private var clampedIndex: Int {
        guard !items.isEmpty else { return 0 }
        return min(max(0, selectedIndex), items.count - 1)
    }

    private var listHeight: CGFloat {
        let count = CGFloat(items.count)
        let gaps = CGFloat(max(0, items.count - 1)) * Self.rowSpacing
        let ideal = count * Self.rowHeight + gaps + Self.verticalPadding * 2
        return min(Self.maxHeight, max(Self.rowHeight + Self.verticalPadding * 2, ideal))
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: Self.cornerRadius, style: .continuous)
        ScrollViewReader { proxy in
            ScrollView(.vertical, showsIndicators: true) {
                LazyVStack(alignment: .leading, spacing: Self.rowSpacing) {
                    ForEach(Array(items.enumerated()), id: \.element.id) { index, item in
                        SlashCommandRow(
                            item: item,
                            selected: index == clampedIndex,
                            dark: dark,
                            onSelect: { onSelect(item) },
                            onHover: { hovering in
                                if hovering { onHover?(index) }
                            }
                        )
                        .id(item.id)
                    }
                }
                .padding(.horizontal, Space.xxs + 2)
                .padding(.vertical, Self.verticalPadding)
            }
            .frame(height: listHeight)
            .background { OverlayScrollers().accessibilityHidden(true) }
            .onChange(of: clampedIndex) { _, next in
                guard items.indices.contains(next) else { return }
                proxy.scrollTo(items[next].id)
            }
            .onChange(of: items.map(\.id)) { _, _ in
                guard items.indices.contains(clampedIndex) else { return }
                proxy.scrollTo(items[clampedIndex].id)
            }
        }
        .background(ChatPalette.surface(.card, dark: dark), in: shape)
        .clipShape(shape)
        .overlay {
            shape.strokeBorder(ChatPalette.edge(dark), lineWidth: 1)
                .allowsHitTesting(false)
                .accessibilityHidden(true)
        }
        .shadow(
            color: .black.opacity(dark ? 0.34 : 0.12),
            radius: 14,
            y: 4
        )
        .accessibilityElement(children: .contain)
        .accessibilityLabel("斜杠指令菜单")
        .accessibilityIdentifier("slash-command-popover")
    }
}

private struct SlashCommandRow: View {
    let item: SlashCommandItem
    let selected: Bool
    let dark: Bool
    let onSelect: () -> Void
    let onHover: (Bool) -> Void
    @State private var hovered = false

    private var fillColor: Color {
        if selected { return ChatPalette.surface(.selected, dark: dark) }
        if hovered { return ChatPalette.rowHover(dark) }
        return .clear
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: Metrics.radius, style: .continuous)
        Button(action: onSelect) {
            HStack(spacing: Space.xs) {
                Text(verbatim: "/\(item.name)")
                    .font(.system(size: Metrics.chatNote, weight: selected ? .semibold : .medium, design: .monospaced))
                    .foregroundStyle(ChatPalette.ink(.primary, dark: dark))
                    .lineLimit(1)
                    .fixedSize(horizontal: true, vertical: false)

                SlashCommandCategoryBadge(category: item.category, dark: dark)

                if !item.summary.isEmpty {
                    Text(verbatim: item.summary)
                        .font(.system(size: Metrics.chatCaption))
                        .foregroundStyle(ChatPalette.ink(.secondary, dark: dark))
                        .lineLimit(1)
                        .truncationMode(.tail)
                        .frame(maxWidth: .infinity, alignment: .leading)
                } else {
                    Spacer(minLength: 0)
                }
            }
            .padding(.horizontal, Space.xs + 2)
            .frame(maxWidth: .infinity, minHeight: SlashCommandPopover.rowHeight, maxHeight: SlashCommandPopover.rowHeight, alignment: .leading)
            .background(shape.fill(fillColor))
            .contentShape(shape)
        }
        .buttonStyle(.plain)
        .onHover { isHovering in
            hovered = isHovering
            onHover(isHovering)
        }
        .animation(Motion.animation(.micro), value: selected)
        .animation(Motion.animation(.micro), value: hovered)
        .accessibilityLabel("/\(item.name)，\(item.category.badgeTitle)\(item.summary.isEmpty ? "" : "，\(item.summary)")")
        .accessibilityAddTraits(selected ? [.isSelected] : [])
        .accessibilityIdentifier("slash-command-item-\(item.name)")
    }
}

private struct SlashCommandCategoryBadge: View {
    let category: SlashCommandCategory
    let dark: Bool

    private var background: Color {
        switch category {
        case .builtin:
            return ChatPalette.surface(.selected, dark: dark)
        case .skill:
            return ChatPalette.surface(.hover, dark: dark)
        case .command:
            return ChatPalette.surface(.hover, dark: dark)
        }
    }

    private var foreground: Color {
        switch category {
        case .builtin:
            return ChatPalette.ink(.primary, dark: dark)
        case .skill:
            return ChatPalette.ink(.secondary, dark: dark)
        case .command:
            return ChatPalette.ink(.mute, dark: dark)
        }
    }

    var body: some View {
        let shape = RoundedRectangle(cornerRadius: 5, style: .continuous)
        Text(verbatim: category.badgeTitle)
            .font(.system(size: 10.5, weight: .medium))
            .foregroundStyle(foreground)
            .padding(.horizontal, 5)
            .padding(.vertical, 1.5)
            .background(background, in: shape)
            .overlay {
                shape.strokeBorder(ChatPalette.line(dark), lineWidth: 0.75)
                    .allowsHitTesting(false)
            }
            .fixedSize(horizontal: true, vertical: false)
    }
}

/// Pure keyboard action mapping for the open slash-command popover.
enum SlashCommandKeyAction: Equatable, Sendable {
    case moveUp
    case moveDown
    case complete
    case dismiss

    static func resolve(keyCode: UInt16, modifiers: NSEvent.ModifierFlags) -> SlashCommandKeyAction? {
        let clean = modifiers.intersection(.deviceIndependentFlagsMask)
        if clean.contains(.command) || clean.contains(.control) || clean.contains(.option) {
            return nil
        }
        switch keyCode {
        case 126: return .moveUp      // Up arrow
        case 125: return .moveDown    // Down arrow
        case 48:                      // Tab (without Shift)
            return clean.contains(.shift) ? nil : .complete
        case 53: return .dismiss      // Escape
        default: return nil
        }
    }
}

/// Manages a local keyDown monitor solely while the slash popover is visible so `↑`/`↓`/`Tab`/`Esc`
/// operate smoothly while `PictureTextView` holds first responder, without modifying `ChatImageInput.swift`.
@MainActor
private final class SlashCommandKeyMonitorBox {
    nonisolated(unsafe) private var token: Any?
    var editorID: UUID?
    var isActive: Bool = false
    var onAction: ((SlashCommandKeyAction) -> Void)?

    func sync(active: Bool, editorID: UUID, onAction: @escaping (SlashCommandKeyAction) -> Void) {
        self.isActive = active
        self.editorID = editorID
        self.onAction = onAction
        if active {
            installIfNeeded()
        } else {
            stop()
        }
    }

    private func installIfNeeded() {
        guard token == nil else { return }
        token = NSEvent.addLocalMonitorForEvents(matching: .keyDown) { [weak self] event in
            let keyCode = event.keyCode
            let modifiers = event.modifierFlags
            let consumed = MainActor.assumeIsolated { () -> Bool in
                guard let self, self.isActive else { return false }
                guard let textView = NSApp.keyWindow?.firstResponder as? PictureTextView,
                      textView.editor == self.editorID,
                      !textView.hasMarkedText() else {
                    return false
                }
                guard let action = SlashCommandKeyAction.resolve(
                    keyCode: keyCode,
                    modifiers: modifiers
                ) else {
                    return false
                }
                self.onAction?(action)
                return true
            }
            return consumed ? nil : event
        }
    }

    func stop() {
        if let token {
            NSEvent.removeMonitor(token)
            self.token = nil
        }
    }

    deinit {
        if let token {
            NSEvent.removeMonitor(token)
        }
    }
}

private struct SlashCommandKeyMonitorModifier: ViewModifier {
    let active: Bool
    let editorID: UUID
    let onAction: (SlashCommandKeyAction) -> Void
    @State private var box = SlashCommandKeyMonitorBox()

    func body(content: Content) -> some View {
        content
            .onAppear {
                box.sync(active: active, editorID: editorID, onAction: onAction)
            }
            .onChange(of: active) { _, next in
                box.sync(active: next, editorID: editorID, onAction: onAction)
            }
            .onChange(of: editorID) { _, next in
                box.sync(active: active, editorID: next, onAction: onAction)
            }
            .onDisappear {
                box.stop()
            }
    }
}

extension View {
    func slashCommandKeyMonitor(
        active: Bool,
        editorID: UUID,
        onAction: @escaping (SlashCommandKeyAction) -> Void
    ) -> some View {
        modifier(SlashCommandKeyMonitorModifier(active: active, editorID: editorID, onAction: onAction))
    }
}
