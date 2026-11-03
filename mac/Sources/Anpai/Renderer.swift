import AnpaiShell
import AppKit
import LiangUI
import SwiftUI

@MainActor
enum Renderer {
    static func runIfAsked(store: ProjectStore, quota: any QuotaDataSource, preferences: ShellPreferences,
                           state: ShellState, ringState: ShellRingState, ringActions: ShellRingActions) async -> Bool {
        if let folder = ProcessInfo.processInfo.environment["ANPAI_RENDER_LIVE"] {
            let base = URL(fileURLWithPath: folder)
            try? FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
            preferences.appearance = .light
            preferences.contextVisible = true
            state.showsBoard = false
            state.showsSettings = false
            ringState.hover = nil
            ringState.open = nil
            await store.refresh()
            if let live = quota as? LiveQuotaModel { await live.refresh() }
            let nodes = store.snapshot?.nodes.count ?? -1
            let revision = store.snapshot?.graphRevision ?? -1
            print("live read: error=\(store.errorCode ?? "none") nodes=\(nodes) graphRevision=\(revision)")
            await snap(width: 1440, height: 900, dark: false,
                       to: base.appendingPathComponent("live-read-service-1440.png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            return true
        }
        if let folder = ProcessInfo.processInfo.environment["ANPAI_RENDER_QUOTA"] {
            let base = URL(fileURLWithPath: folder)
            try? FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
            let unknown = ProcessInfo.processInfo.environment["ANPAI_QUOTA_UNKNOWN"] == "1"
            // The fixture is injected into the same shared model as normal launch.
            guard let live = quota as? LiveQuotaModel else {
                print("quota fixture: missing shared model")
                exit(1)
            }
            await live.refresh()
            if !unknown {
                let ids = ["grok", "kimi", "antigravity", "opencode-go"]
                guard ids.allSatisfy({ id in
                    guard let row = live.rows.first(where: { $0.id == id }) else { return false }
                    return (row.today ?? 0) > 0 && row.days.contains { !$0.isEmpty }
                        && row.hours.contains { $0.total > 0 }
                }) else {
                    print("quota fixture: missing card history")
                    exit(1)
                }
                let quotaIDs = ["grok", "kimi", "antigravity", "grok-team", "minimax", "zai", "deepseek"]
                guard quotaIDs.allSatisfy({ id in
                    live.rows.first(where: { $0.id == id })?.snapshot?.quotas.contains { $0.percentRemaining > 0 } == true
                }), live.plan(for: "opencode-go")?.quota?.percentRemaining == 86 else {
                    print("quota fixture: missing quota figures or OpenCode plan")
                    exit(1)
                }
            }
            for dark in [false, true] {
                preferences.appearance = dark ? .dark : .light
                preferences.contextVisible = true
                preferences.quotaNumbers = false
                state.showsBoard = false
                ringState.hover = nil
                ringState.open = nil
                ringState.numbers = false
                let name = unknown ? "quota-unknown-1440" : "quota-shell-1440"
                await snap(width: 1440, height: 900, dark: dark,
                           to: base.appendingPathComponent("\(name)\(dark ? "-dark" : "").png"),
                           store: store, quota: quota, preferences: preferences, state: state,
                           ringState: ringState, ringActions: ringActions)
            }
            guard !unknown else {
                preferences.appearance = .light
                ringState.open = "claude"
                await snap(width: 1440, height: 900, dark: false,
                           to: base.appendingPathComponent("quota-unknown-card.png"),
                           store: store, quota: quota, preferences: preferences, state: state,
                           ringState: ringState, ringActions: ringActions)
                ringState.open = nil
                state.showsBoard = true
                await snap(width: 2000, height: 1100, dark: false,
                           to: base.appendingPathComponent("quota-unknown-board.png"),
                           store: store, quota: quota, preferences: preferences, state: state,
                           ringState: ringState, ringActions: ringActions)
                return true
            }
            preferences.appearance = .light
            ringState.hover = "grok"
            await snap(width: 1440, height: 900, dark: false,
                       to: base.appendingPathComponent("quota-hover-grok.png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            ringState.hover = "company"
            await snap(width: 1440, height: 900, dark: false,
                       to: base.appendingPathComponent("quota-hover-company.png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            ringState.hover = nil
            for id in ["grok", "kimi", "antigravity", "opencode-go", "company"] {
                ringState.open = id
                await snap(width: 1440, height: 900, dark: false,
                           to: base.appendingPathComponent("quota-card-\(id).png"),
                           store: store, quota: quota, preferences: preferences, state: state,
                           ringState: ringState, ringActions: ringActions)
            }
            ringState.open = nil
            ringState.numbers = true
            preferences.quotaNumbers = true
            await snap(width: 1440, height: 900, dark: false,
                       to: base.appendingPathComponent("quota-numbers-1440.png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            ringState.numbers = false
            preferences.quotaNumbers = false
            // 看板先读近一年再截：验收要的是「加载完成」后的状态，不是
            // 「正在读取近一年的记录…」。
            await live.showYear()
            let historyIDs = ["grok", "kimi", "antigravity", "opencode-go"]
            guard live.wantsYear, historyIDs.allSatisfy({ id in
                live.rows.first(where: { $0.id == id })?.year.contains { !$0.isEmpty } == true
            }) else {
                print("quota fixture: missing board history")
                exit(1)
            }
            print("quota fixture: card and board history loaded for \(historyIDs.count) sources")
            state.showsBoard = true
            await snap(width: 2000, height: 1100, dark: false,
                       to: base.appendingPathComponent("quota-board-2000.png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            return true
        }
        guard let folder = ProcessInfo.processInfo.environment["ANPAI_RENDER"] else { return false }
        let base = URL(fileURLWithPath: folder)
        try? FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
        for dark in [false, true] {
            preferences.appearance = dark ? .dark : .light
            preferences.contextVisible = nil
            state.showsBoard = false
            state.showsSettings = false
            ringState.hover = nil
            ringState.open = nil
            for width in [1440, 2000] {
                let height = width == 1440 ? 900 : 1100
                await snap(width: width, height: height, dark: dark,
                           to: base.appendingPathComponent("shell-\(width)\(dark ? "-dark" : "").png"),
                           store: store, quota: quota, preferences: preferences, state: state,
                           ringState: ringState, ringActions: ringActions)
            }
            ringState.hover = "claude"
            await snap(width: 1440, height: 900, dark: dark,
                       to: base.appendingPathComponent("hover-claude\(dark ? "-dark" : "").png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            // R5: the same hover on the last ring — the line follows the ring
            // it explains instead of sitting at one fixed height.
            ringState.hover = "company"
            await snap(width: 1440, height: 900, dark: dark,
                       to: base.appendingPathComponent("hover-company\(dark ? "-dark" : "").png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            ringState.hover = nil
            ringState.open = "claude"
            await snap(width: 1440, height: 900, dark: dark,
                       to: base.appendingPathComponent("card-claude\(dark ? "-dark" : "").png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            ringState.open = nil
            state.showsBoard = true
            await snap(width: 2000, height: 1100, dark: dark,
                       to: base.appendingPathComponent("board-2000\(dark ? "-dark" : "").png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            state.showsBoard = false
            state.showsSettings = true
            await draw(view: SettingsView(preferences: preferences)
                .environment(\.colorScheme, dark ? .dark : .light),
                       size: CGSize(width: 520, height: 360), dark: dark,
                       to: base.appendingPathComponent("settings\(dark ? "-dark" : "").png"))
            state.showsSettings = false
        }
        preferences.appearance = .light
        preferences.contextVisible = true
        await snap(width: 1440, height: 900, dark: false,
                   to: base.appendingPathComponent("shell-1440-four-columns.png"),
                   store: store, quota: quota, preferences: preferences, state: state,
                   ringState: ringState, ringActions: ringActions)
        preferences.contextVisible = nil
        for dark in [false, true] {
            preferences.appearance = dark ? .dark : .light
            preferences.accent = .orange
            await snap(width: 1440, height: 900, dark: dark,
                       to: base.appendingPathComponent("accent-orange-1440\(dark ? "-dark" : "").png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
        }
        preferences.accent = .neutral
        preferences.appearance = .light
        return true
    }

    private static func snap(width: Int, height: Int, dark: Bool, to url: URL,
                             store: ProjectStore, quota: any QuotaDataSource, preferences: ShellPreferences,
                             state: ShellState, ringState: ShellRingState, ringActions: ShellRingActions) async {
        let root = ShellView(store: store, quota: quota, preferences: preferences, state: state,
                             ringState: ringState, ringActions: ringActions)
        await draw(view: root, size: CGSize(width: width, height: height), dark: dark, to: url)
    }

    private static func draw<V: View>(view: V, size: CGSize, dark: Bool, to url: URL) async {
        let host = NSHostingView(rootView: view.environment(\.displayScale, 2))
        host.appearance = NSAppearance(named: dark ? .darkAqua : .aqua)
        host.frame = NSRect(origin: .zero, size: size)
        let window = ScaledWindow(contentRect: host.bounds, styleMask: .borderless, backing: .buffered, defer: false)
        window.scale = 2
        window.contentView = host
        window.setFrameOrigin(NSPoint(x: 40, y: 80))
        window.orderFrontRegardless()
        host.frame = NSRect(origin: .zero, size: size)
        host.layoutSubtreeIfNeeded()
        // Preferences (ring frames, tip size) land on the next turn of the loop.
        try? await Task.sleep(for: .milliseconds(350))
        host.layoutSubtreeIfNeeded()
        host.display()
        guard let bitmap = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: Int(size.width * 2), pixelsHigh: Int(size.height * 2),
                                            bitsPerSample: 8, samplesPerPixel: 4, hasAlpha: true, isPlanar: false,
                                            colorSpaceName: .deviceRGB, bytesPerRow: 0, bitsPerPixel: 0) else { return }
        bitmap.size = size
        host.cacheDisplay(in: host.bounds, to: bitmap)
        try? bitmap.representation(using: .png, properties: [:])?.write(to: url)
    }
}

private final class ScaledWindow: NSWindow {
    var scale: CGFloat = 2
    override var backingScaleFactor: CGFloat { scale }
}
