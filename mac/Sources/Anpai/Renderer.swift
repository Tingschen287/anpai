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
            let nodes = store.snapshot?.nodes.count ?? -1
            let revision = store.snapshot?.graphRevision ?? -1
            print("live read: error=\(store.errorCode ?? "none") nodes=\(nodes) graphRevision=\(revision)")
            await snap(width: 1440, height: 900, dark: false,
                       to: base.appendingPathComponent("live-read-service-1440.png"),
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
        let down = ProjectStore(client: DownReader())
        await down.refresh()
        await snap(width: 1440, height: 900, dark: false,
                   to: base.appendingPathComponent("service-down-1440.png"),
                   store: down, quota: quota, preferences: preferences, state: state,
                   ringState: ringState, ringActions: ringActions)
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
        host.layoutSubtreeIfNeeded()
        try? await Task.sleep(for: .milliseconds(450))
        let window = ScaledWindow(contentRect: host.bounds, styleMask: .borderless, backing: .buffered, defer: false)
        window.scale = 2
        window.contentView = host
        host.frame = NSRect(origin: .zero, size: size)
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

private struct DownReader: ProjectReading {
    func readProject() async throws -> ProjectSnapshot { throw ReadServiceError.unavailable }
    func readNode(id: String) async throws -> NodeSummary { throw ReadServiceError.unavailable }
}
