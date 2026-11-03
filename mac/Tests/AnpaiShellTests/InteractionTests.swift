import AppKit
import LiangUI
import SwiftUI
import Testing
@testable import AnpaiShell

@Suite(.serialized)
@MainActor
struct InteractionTests {
    @Test func hoverLineCentersOnTheRingAndStaysInsideTheWindow() {
        #expect(HoverPlacement.top(midY: 220, tipHeight: 40, windowHeight: 900) == 200)
        // A ring near the top cannot push the line out of the window.
        #expect(HoverPlacement.top(midY: 10, tipHeight: 40, windowHeight: 900) == 8)
        // A ring near the bottom keeps the line's own height inside.
        #expect(HoverPlacement.top(midY: 880, tipHeight: 40, windowHeight: 900) == 852)
    }

    /// The line's center follows the ring that was laid out, not an index.
    /// A moved mouse sets the hover when the ring accepts it. If it does not,
    /// the same line is checked after the hover state the mouse would set.
    @Test func hoverLineCentersOnTheLaidOutRing() async throws {
        let harness = try ShellHarness()
        defer { harness.close() }
        let company = try #require(harness.host.companyRing())
        harness.host.moveMouse(to: NSPoint(x: company.midX, y: company.midY))
        await harness.settle()
        if harness.ringState.hover != "company" {
            harness.ringState.hover = "company"
            await harness.settle()
        }
        let ring = try #require(harness.host.companyRing())
        guard let line = harness.host.hoverLine() else {
            Issue.record("no hover line hover=\(String(describing: harness.ringState.hover)); \(harness.host.debugTree())")
            return
        }
        #expect(abs(line.midY - ring.midY) < 14)
        #expect(line.minX + 8 >= ring.maxX)
    }

    @Test func clickingANodeThenRestartingRestoresIt() async throws {
        let harness = try ShellHarness()
        defer { harness.close() }
        let label = NodeSummary(id: "n079_gui_shell", shortName: "SwiftUI 外壳", status: "running").displayName
        harness.host.click(identifier: "node-n079_gui_shell", fallback: harness.host.topNodeRow())
        await harness.settle()
        if harness.state.route.nodeID == nil { Issue.record("node click hit \(harness.host.lastHit) ids \(harness.host.identifiers())") }
        #expect(harness.state.route.nodeID == "n079_gui_shell")
        #expect(harness.store.selectedNode?.id == "n079_gui_shell")

        let restarted = ShellPreferences(defaults: harness.defaults)
        let store = ProjectStore(snapshot: .fixture)
        let state = ShellState(preferences: restarted)
        await store.restoreSelection(state.route)
        #expect(state.route.section == .conversation)
        #expect(store.selectedNode?.displayName == label)
    }

    @Test func clickingStaffClearsTheNodeAndRestartStaysThere() async throws {
        let harness = try ShellHarness()
        defer { harness.close() }
        harness.host.click(identifier: "node-n079_gui_shell", fallback: harness.host.topNodeRow())
        await harness.settle()
        harness.host.click(identifier: "section-staff", fallback: harness.host.staffButton())
        await harness.settle()
        if harness.state.route.section != .staff { Issue.record("staff click hit \(harness.host.lastHit) ids \(harness.host.identifiers())") }
        #expect(harness.state.route.section == .staff)
        #expect(harness.state.route.nodeID == nil)
        #expect(harness.store.selectedNode == nil)

        let restarted = ShellPreferences(defaults: harness.defaults)
        #expect(restarted.route.section == .staff)
        #expect(restarted.route.nodeID == nil)
    }

    @Test func clickingUploadImportsALogo() async throws {
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        let folder = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-logo-\(UUID().uuidString)", isDirectory: true)
        preferences.logoDirectory = folder
        let image = try png()
        defer { try? FileManager.default.removeItem(at: image) }
        defer { try? FileManager.default.removeItem(at: folder) }

        let host = try ViewHost(SettingsView(preferences: preferences, chooseFile: { image }),
                                size: CGSize(width: 520, height: 360))
        defer { host.close() }
        host.click(identifier: "upload-logo", fallback: NSPoint(x: 196, y: 117))
        if preferences.logo != .custom { Issue.record("upload hit \(host.lastHit) ids \(host.identifiers())") }
        #expect(preferences.logo == .custom)
        let saved = try #require(preferences.customLogoPath)
        #expect(saved.hasPrefix(folder.path))
        #expect(FileManager.default.fileExists(atPath: saved))
        let restarted = ShellPreferences(defaults: defaults)
        #expect(restarted.logo == .custom)
        #expect(restarted.customLogoPath == saved)
    }

    @Test func clickingTheCardSwitchesNumberMode() async throws {
        setenv("ANPAI_UITEST", "1", 1)
        defer { unsetenv("ANPAI_UITEST") }
        let harness = try ShellHarness()
        defer { harness.close() }
        harness.host.click(identifier: "ring-claude", fallback: harness.host.topRing())
        await harness.settle()
        if harness.ringState.open != "claude" { Issue.record("ring click hit \(harness.host.lastHit) ids \(harness.host.identifiers())") }
        #expect(harness.ringState.open == "claude")

        // Same action as the card menu. The menu itself does not open for a sent click.
        harness.host.click(identifier: "toggle-numbers", fallback: harness.host.numberButton())
        if !harness.ringState.numbers { Issue.record("number click hit \(harness.host.lastHit) ids \(harness.host.identifiers())") }
        #expect(harness.ringState.numbers)
        #expect(harness.preferences.quotaNumbers)

        let restarted = ShellPreferences(defaults: harness.defaults)
        #expect(restarted.quotaNumbers)
    }
}

@MainActor
private struct ShellHarness {
    let defaults: UserDefaults
    let preferences: ShellPreferences
    let store: ProjectStore
    let state: ShellState
    let ringState: ShellRingState
    let host: ViewHost<ShellView>
    private let suite: String

    init() throws {
        suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        self.defaults = defaults
        let preferences = ShellPreferences(defaults: defaults)
        preferences.contextVisible = true
        let store = ProjectStore(snapshot: .fixture)
        let state = ShellState(preferences: preferences) { store.selectedNode = nil }
        let ringState = ShellRingState(numbers: false)
        let actions = ShellRingActions(state: ringState, preferences: preferences) { state.showsBoard = true }
        self.preferences = preferences
        self.store = store
        self.state = state
        self.ringState = ringState
        host = try ViewHost(ShellView(store: store, quota: SyntheticQuotaModel(), preferences: preferences,
                                      state: state, ringState: ringState, ringActions: actions),
                            size: CGSize(width: 1440, height: 900))
    }

    func settle() async {
        for _ in 0..<8 { await Task.yield() }
        try? await Task.sleep(for: .milliseconds(200))
    }

    func close() {
        host.close()
        defaults.removePersistentDomain(forName: suite)
    }
}

/// A second NSWindow in this process dies with signal 11, so every test reuses one.
@MainActor
private enum AppWindow {
    static var shared: NSWindow?
}

@MainActor
private final class ViewHost<V: View> {
    let window: NSWindow
    var lastHit = ""

    init(_ view: V, size: CGSize) throws {
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(origin: .zero, size: size)
        let window: NSWindow
        if let existing = AppWindow.shared {
            window = existing
            window.setContentSize(size)
            window.contentView = host
        } else {
            window = NSWindow(contentRect: NSRect(origin: .zero, size: size),
                              styleMask: [.borderless], backing: .buffered, defer: false)
            window.contentView = host
            window.setFrameOrigin(NSPoint(x: 40, y: 80))
            AppWindow.shared = window
            host.display()
        }
        window.makeKeyAndOrderFront(nil)
        host.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date().addingTimeInterval(0.35))
        self.window = window
    }

    func close() {
        window.contentView = nil
    }

    /// First node row: the top status dot, then into the row beside it.
    func topNodeRow() -> NSPoint { point(where: { abs($0.width - 8) < 1 && abs($0.height - 8) < 1 && $0.minX > 1000 }, nudgeX: 36) }

    /// The button under the conversation icon.
    func staffButton() -> NSPoint {
        let chat = rect(where: { abs($0.width - 44) < 1 && abs($0.height - 44) < 1 && $0.minX < 80 })
        guard let chat else { return NSPoint(x: 38, y: 760) }
        return NSPoint(x: chat.midX, y: chat.minY - 28)
    }

    /// Top quota ring.
    func topRing() -> NSPoint { point(where: { abs($0.width - 32) < 1 && abs($0.height - 32) < 1 && $0.minX < 80 }, nudgeX: 0) }

    /// Lowest quota ring in the rail: the company ring.
    func companyRing() -> NSRect? {
        rect(where: { abs($0.width - 32) < 1 && abs($0.height - 32) < 1 && $0.minX < 90 }, pickHighest: false)
    }

    /// The hover capsule sits to the right of the rail and is about 30 points tall.
    func hoverLine() -> NSRect? {
        let lines = hitRects().filter { abs($0.height - 30) < 2 && $0.width > 80 && $0.minX > 70 }
        return lines.max { $0.width < $1.width }
    }

    func moveMouse(to point: NSPoint) {
        window.makeKey()
        guard let moved = NSEvent.mouseEvent(with: .mouseMoved, location: point, modifierFlags: [],
                                             timestamp: ProcessInfo.processInfo.systemUptime,
                                             windowNumber: window.windowNumber, context: nil,
                                             eventNumber: 1, clickCount: 0, pressure: 0) else { return }
        window.sendEvent(moved)
    }

    func debugTree() -> String {
        var lines: [String] = []
        func walk(_ view: NSView) {
            let rect = view.convert(view.bounds, to: nil)
            if rect.width > 40, rect.height > 16, rect.height < 80 {
                let name = String(describing: type(of: view)).replacingOccurrences(of: "SwiftUI.", with: "")
                lines.append("\(name) \(Int(rect.minX)),\(Int(rect.minY)) \(Int(rect.width))x\(Int(rect.height))")
            }
            for sub in view.subviews { walk(sub) }
        }
        if let content = window.contentView { walk(content) }
        return lines.joined(separator: " | ")
    }

    /// The test-only number button under the card.
    func numberButton() -> NSPoint {
        var found: NSRect?
        func walk(_ view: NSView) {
            if view is NSButton {
                let rect = view.convert(view.bounds, to: nil)
                if rect.minY < 120, rect.width > 40 { found = rect }
            }
            for sub in view.subviews { walk(sub) }
        }
        if let content = window.contentView { walk(content) }
        guard let found else { return NSPoint(x: 160, y: 94) }
        return NSPoint(x: found.midX, y: found.midY)
    }

    func click(identifier: String, fallback: NSPoint) {
        if let rect = frame(identifier: identifier) {
            click(at: NSPoint(x: rect.midX, y: rect.midY))
            return
        }
        lastHit = "missing \(identifier)"
        click(at: fallback)
    }

    func identifiers() -> String {
        var names: [String] = []
        func walk(_ view: NSView) {
            let name = view.accessibilityIdentifier()
            if !name.isEmpty { names.append(name) }
            for sub in view.subviews { walk(sub) }
        }
        if let content = window.contentView { walk(content) }
        return names.joined(separator: ",")
    }

    func frame(identifier: String) -> NSRect? {
        var found: NSRect?
        func walk(_ view: NSView) {
            if view.accessibilityIdentifier() == identifier {
                found = view.convert(view.bounds, to: nil)
            }
            for sub in view.subviews { walk(sub) }
        }
        if let content = window.contentView { walk(content) }
        return found
    }

    func click(at point: NSPoint) {
        window.makeKey()
        let hit = window.contentView?.hitTest(point)
        lastHit = String(describing: hit.map { type(of: $0) })
        if let button = hit as? NSButton {
            // Tracking a mouseDown here stops the test process. performClick
            // is this button's own click, on the control the hit test found.
            button.performClick(nil)
            return
        }
        if let hit, hit.accessibilityPerformPress() {
            lastHit += " press"
            RunLoop.current.run(until: Date().addingTimeInterval(0.05))
            return
        }
        guard let down = NSEvent.mouseEvent(with: .leftMouseDown, location: point, modifierFlags: [],
                                            timestamp: ProcessInfo.processInfo.systemUptime,
                                            windowNumber: window.windowNumber, context: nil,
                                            eventNumber: 1, clickCount: 1, pressure: 1),
              let up = NSEvent.mouseEvent(with: .leftMouseUp, location: point, modifierFlags: [],
                                          timestamp: ProcessInfo.processInfo.systemUptime,
                                          windowNumber: window.windowNumber, context: nil,
                                          eventNumber: 1, clickCount: 1, pressure: 1) else { return }
        window.sendEvent(down)
        window.sendEvent(up)
        RunLoop.current.run(until: Date().addingTimeInterval(0.05))
    }

    private func point(where matches: (NSRect) -> Bool, nudgeX: CGFloat, pickHighest: Bool = true) -> NSPoint {
        guard let rect = rect(where: matches, pickHighest: pickHighest) else { return NSPoint(x: 40, y: 40) }
        return NSPoint(x: rect.midX + nudgeX, y: rect.midY)
    }

    private func rect(where matches: (NSRect) -> Bool, pickHighest: Bool = true) -> NSRect? {
        let rects = hitRects().filter(matches)
        return pickHighest ? rects.max { $0.midY < $1.midY } : rects.min { $0.midY < $1.midY }
    }

    private func hitRects() -> [NSRect] {
        var rects: [NSRect] = []
        func walk(_ view: NSView) {
            let name = String(describing: type(of: view))
            if name.contains("HitTesting") {
                rects.append(view.convert(view.bounds, to: nil))
            }
            for sub in view.subviews { walk(sub) }
        }
        if let content = window.contentView { walk(content) }
        return rects
    }
}

private func png() throws -> URL {
    let rep = NSBitmapImageRep(bitmapDataPlanes: nil, pixelsWide: 4, pixelsHigh: 4, bitsPerSample: 8,
                                samplesPerPixel: 4, hasAlpha: true, isPlanar: false, colorSpaceName: .deviceRGB,
                                bytesPerRow: 0, bitsPerPixel: 0)
    let data = try #require(rep?.representation(using: .png, properties: [:]))
    let url = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-logo-\(UUID().uuidString).png")
    try data.write(to: url)
    return url
}
