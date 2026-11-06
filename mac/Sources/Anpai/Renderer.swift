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
            printTooltips(quota)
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
            for dark in [false, true] {
                preferences.appearance = dark ? .dark : .light
                let tail = dark ? "-dark" : ""
                for (width, height) in [(2000, 1100), (1440, 900), (1100, 700)] {
                    let name = width == 2000 ? "quota-board-2000" : "quota-board-\(width)x\(height)"
                    await snap(width: width, height: height, dark: dark,
                               to: base.appendingPathComponent("\(name)\(tail).png"),
                               store: store, quota: quota, preferences: preferences, state: state,
                               ringState: ringState, ringActions: ringActions)
                }
            }
            state.showsBoard = false
            preferences.appearance = .light
            // The owner's real-machine frame: the read service not started, a ring hovered.
            // A socket that does not exist answers service_unavailable, as it did there.
            let down = ProjectStore(client: ReadServiceClient(
                socketPath: FileManager.default.temporaryDirectory.appendingPathComponent("anpai-render-no-service.sock").path,
                projectRoot: "/nonexistent"))
            await down.refresh()
            print("owner frame: read error=\(down.errorCode ?? "none")")
            preferences.contextVisible = nil
            ringState.hover = "claude"
            await snap(width: 1440, height: 900, dark: false,
                       to: base.appendingPathComponent("owner-compare-shell-1440.png"),
                       store: down, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
            ringState.hover = nil
            return true
        }
        guard let folder = ProcessInfo.processInfo.environment["ANPAI_RENDER"] else { return false }
        let base = URL(fileURLWithPath: folder)
        try? FileManager.default.createDirectory(at: base, withIntermediateDirectories: true)
        printTooltips(quota)
        func shot(_ name: String, width: Int, height: Int, dark: Bool) async {
            await snap(width: width, height: height, dark: dark,
                       to: base.appendingPathComponent("\(name)\(dark ? "-dark" : "").png"),
                       store: store, quota: quota, preferences: preferences, state: state,
                       ringState: ringState, ringActions: ringActions)
        }
        for dark in [false, true] {
            preferences.appearance = dark ? .dark : .light
            preferences.contextVisible = nil
            state.showsBoard = false
            state.showsSettings = false
            ringState.hover = nil
            ringState.open = nil
            // Narrow (the window's minimum), the owner's 1440, and wide.
            await shot("shell-1100x700", width: 1100, height: 700, dark: dark)
            await shot("shell-1440", width: 1440, height: 900, dark: dark)
            await shot("shell-2000", width: 2000, height: 1100, dark: dark)
            // A hovered ring: only its own square lights; the tooltip is the system's.
            ringState.hover = "claude"
            await shot("hover-claude", width: 1440, height: 900, dark: dark)
            ringState.hover = nil
            // A pressed ring: the card opens beside it, kept inside the window.
            ringState.open = "claude"
            await shot("card-claude", width: 1440, height: 900, dark: dark)
            ringState.open = "company"
            await shot("card-company-1100x700", width: 1100, height: 700, dark: dark)
            ringState.open = nil
            state.showsBoard = true
            await shot("board-1100x700", width: 1100, height: 700, dark: dark)
            await shot("board-2000", width: 2000, height: 1100, dark: dark)
            state.showsBoard = false
            ringState.numbers = true
            preferences.quotaNumbers = true
            await shot("numbers-1440", width: 1440, height: 900, dark: dark)
            ringState.numbers = false
            preferences.quotaNumbers = false
            state.showsSettings = true
            await draw(view: SettingsView(preferences: preferences)
                .environment(\.colorScheme, dark ? .dark : .light),
                       size: CGSize(width: 520, height: 340), dark: dark,
                       to: base.appendingPathComponent("settings\(dark ? "-dark" : "").png"))
            state.showsSettings = false
        }
        preferences.appearance = .light
        preferences.contextVisible = true
        await shot("shell-1440-four-columns", width: 1440, height: 900, dark: false)
        preferences.contextVisible = nil
        for dark in [false, true] {
            preferences.appearance = dark ? .dark : .light
            preferences.accent = .orange
            await shot("accent-orange-1440", width: 1440, height: 900, dark: dark)
        }
        preferences.accent = .neutral
        preferences.appearance = .light
        return true
    }

    /// What each ring's system tooltip says. A bitmap of the view cannot show
    /// the tooltip's own window, so the words go to the log instead.
    private static func printTooltips(_ quota: any QuotaDataSource) {
        for row in quota.shownPersonal {
            let text = QuotaText.hoverText(row: row, plan: quota.plan(for: row.id))
            print("tooltip ring-\(row.id): \(text.replacingOccurrences(of: "\n", with: " ⏎ "))")
        }
        if quota.showsCompany {
            print("tooltip ring-company: \(QuotaText.companyHoverText(quota).replacingOccurrences(of: "\n", with: " ⏎ "))")
        }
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
