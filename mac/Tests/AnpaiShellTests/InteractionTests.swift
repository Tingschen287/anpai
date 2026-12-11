import AppKit
import LiangUI
import SwiftUI
import Testing
@testable import AnpaiShell

@Suite(.serialized)
@MainActor
struct InteractionTests {
    @Test func cardCentersOnTheRingAndStaysInsideTheWindow() {
        #expect(PopoverPlacement.top(midY: 420, height: 400, windowHeight: 900) == 220)
        // A ring near the top cannot push the card out of the window.
        #expect(PopoverPlacement.top(midY: 10, height: 400, windowHeight: 900) == 8)
        // A ring near the bottom keeps the card's own height inside.
        #expect(PopoverPlacement.top(midY: 880, height: 400, windowHeight: 900) == 492)
        // A card taller than the window keeps its top.
        #expect(PopoverPlacement.top(midY: 300, height: 1200, windowHeight: 700) == 8)
    }

    /// O1: every rail control — the two sections, each ring, settings — is one
    /// 32-point square on one center line.
    @Test(.windowTest) func railControlsAreOneSizeOnOneLine() throws {
        let harness = try ShellHarness()
        defer { harness.close() }
        var frames: [String: NSRect] = [:]
        for id in ["section-conversation", "ring-claude", "ring-opencode-go", "ring-company", "open-settings"] {
            guard let frame = harness.host.axFrame(id) else {
                Issue.record("no \(id) in \(harness.host.axIdentifiers())")
                continue
            }
            frames[id] = frame
            #expect(abs(frame.width - Metrics.control) < 0.5 && abs(frame.height - Metrics.control) < 0.5, "\(id) \(frame)")
        }
        let centers = frames.values.map(\.midX)
        #expect((centers.max() ?? 0) - (centers.min() ?? 0) < 0.5)
        #expect(frames.values.allSatisfy { $0.maxX <= Metrics.rail })
    }

    /// O3: the rail's logo, main title and context title share one center line.
    @Test(.windowTest) func everyColumnHeaderSharesOneCenterLine() throws {
        let harness = try ShellHarness()
        defer { harness.close() }
        var centers: [String: CGFloat] = [:]
        for id in ["rail-logo", "main-title", "context-title"] {
            guard let frame = harness.host.axFrame(id) else {
                Issue.record("no \(id) in \(harness.host.axIdentifiers())")
                continue
            }
            centers[id] = frame.midY
        }
        let line = harness.host.window.contentLayoutRect.height - Metrics.header / 2
        for (id, center) in centers {
            #expect(abs(center - line) < 1, "\(id) center \(center), header line \(line)")
        }
        // The empty list header still reserves the same 48 points.
        let pinned = try #require(harness.host.axFrame("decisions"))
        #expect(abs(pinned.maxY - (harness.host.window.contentLayoutRect.height - Metrics.header)) < 1)
        #expect(harness.host.axFrame("bot-search") == nil)
        #expect(!harness.host.axLabels().contains("添加 bot"))
        #expect(harness.host.axFrame("bot-add") != nil)
    }

    /// O3: the lead row and「要你定」start on one left edge with one height.
    @Test(.windowTest) func leadAndDecisionRowsShareALeftEdge() throws {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-only\n".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        defer { try? FileManager.default.removeItem(at: token) }
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:9")!, tokenFile: token)
        let model = ConversationModel(client: client, proof: LeftColumnProof())
        let supervisor: [String: Any] = [
            "id": "main", "name": "主管", "avatar": "circle", "type": "supervisor", "mode": "resident", "version": 1,
            "executors": [], "studio": "ai", "brief": "说明", "listen": ["version": 1, "rules": []], "trust": "owner",
        ]
        model.bots = [try JSONDecoder().decode(AnpaiAPI.Bot.self, from: JSONSerialization.data(withJSONObject: supervisor))]
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        let store = ProjectStore(snapshot: .fixture)
        let state = ShellState(preferences: preferences) { store.selectedNode = nil }
        let host = try ViewHost(HStack(spacing: 0) {
            Color.clear.frame(width: Metrics.rail)
            ConversationList(store: store, preferences: preferences, state: state, model: model,
                             decisionsShown: .constant(false), eventsShown: .constant(false)).frame(width: 320)
        }, size: CGSize(width: 1440, height: 900))
        defer { host.close() }
        let lead = try #require(host.axFrame("lead-main"), "\(host.axIdentifiers())")
        let decisions = try #require(host.axFrame("decisions"), "\(host.axIdentifiers())")
        #expect(abs(lead.minX - decisions.minX) < 0.5)
        #expect(abs(lead.width - decisions.width) < 0.5)
        #expect(abs(lead.height - Metrics.row) < 0.5 && abs(decisions.height - Metrics.row) < 0.5)
        #expect(abs(lead.minX - (Metrics.rail + Space.xs)) < 0.5)
    }

    /// O2: hovering a ring lights its own square and draws nothing else — the
    /// line of quota is the system tooltip — so nothing lands on the list.
    @Test(.windowTest) func hoveringARingDrawsNothingOverTheList() async throws {
        let harness = try ShellHarness()
        defer { harness.close() }
        let before = harness.host.axElements().filter { $0.frame.minX >= Metrics.rail - 0.5 }
        for id in ["claude", "company"] {
            harness.ringState.hover = id
            await harness.settle()
            let after = harness.host.axElements().filter { $0.frame.minX >= Metrics.rail - 0.5 }
            #expect(after.map(\.id).sorted() == before.map(\.id).sorted(), "hover \(id) added \(after.map(\.id))")
            #expect(harness.host.axFrame("quota-card") == nil)
        }
        harness.ringState.hover = nil
    }

    /// Pressing a ring opens its card beside the rail, centered on that ring.
    @Test(.windowTest) func pressingARingOpensItsCardBesideIt() async throws {
        let harness = try ShellHarness()
        defer { harness.close() }
        let ring = try #require(harness.host.axFrame("ring-claude"), "\(harness.host.axIdentifiers())")
        harness.host.click(at: NSPoint(x: ring.midX, y: ring.midY))
        await harness.settle()
        if harness.ringState.open != "claude" { Issue.record("ring click hit \(harness.host.lastHit)") }
        #expect(harness.ringState.open == "claude")
        let card = try #require(harness.host.axFrame("quota-card"), "\(harness.host.axIdentifiers())")
        #expect(abs(card.minX - (Metrics.rail + Space.xs)) < 0.5)
        #expect(abs(card.midY - ring.midY) < 1)
    }

    /// O5: the board's back button closes it, and in the narrowest window the
    /// back button, range tabs, data time and refresh neither overlap nor leave the window.
    @Test(.windowTest) func theBoardsBackButtonClosesItAndTheHeaderNeverOverlaps() async throws {
        let harness = try ShellHarness(size: CGSize(width: 1100, height: 700))
        defer { harness.close() }
        harness.state.showsBoard = true
        await harness.settle()
        var frames: [(String, NSRect)] = []
        for id in ["board-close", "board-range", "board-freshness", "board-refresh"] {
            guard let frame = harness.host.axFrame(id) else {
                Issue.record("no \(id) in \(harness.host.axIdentifiers())")
                continue
            }
            frames.append((id, frame))
            #expect(frame.minX >= Metrics.rail && frame.maxX <= 1100, "\(id) \(frame)")
        }
        for (index, (first, a)) in frames.enumerated() {
            for (second, b) in frames.dropFirst(index + 1) {
                #expect(!a.intersects(b), "\(first) \(a) overlaps \(second) \(b)")
            }
        }
        // The back button opens the header, on the columns' 48-point line.
        let back = try #require(frames.first { $0.0 == "board-close" }?.1)
        #expect(frames.allSatisfy { $0.0 == "board-close" || $0.1.minX > back.maxX })
        #expect(abs(back.midY - (700 - Metrics.header / 2)) < 1)
        harness.host.click(at: NSPoint(x: back.midX, y: back.midY))
        await harness.settle()
        if harness.state.showsBoard { Issue.record("back click hit \(harness.host.lastHit)") }
        #expect(!harness.state.showsBoard)
    }

    @Test(.windowTest) func clickingANodeThenRestartingRestoresIt() async throws {
        let harness = try ShellHarness()
        defer { harness.close() }
        let label = NodeSummary(id: "n079_gui_shell", shortName: "SwiftUI 外壳", status: "running").displayName
        harness.host.click(identifier: "node-n079_gui_shell", fallback: harness.host.topNodeRow())
        await harness.settle()
        if harness.state.route.nodeID == nil { Issue.record("node click hit \(harness.host.lastHit) ids \(harness.host.axIdentifiers())") }
        #expect(harness.state.route.nodeID == "n079_gui_shell")
        #expect(harness.store.selectedNode?.id == "n079_gui_shell")

        let restarted = ShellPreferences(defaults: harness.defaults)
        let store = ProjectStore(snapshot: .fixture)
        let state = ShellState(preferences: restarted)
        await store.restoreSelection(state.route)
        #expect(state.route.section == .conversation)
        #expect(store.selectedNode?.displayName == label)
    }

    @Test(.windowTest) func clickingUploadImportsALogo() async throws {
        try WindowTestGate.require()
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
                                size: CGSize(width: 520, height: 340))
        defer { host.close() }
        host.click(identifier: "upload-logo", fallback: NSPoint(x: 184, y: 128))
        if preferences.logo != .custom { Issue.record("upload hit \(host.lastHit) ids \(host.axIdentifiers())") }
        #expect(preferences.logo == .custom)
        let saved = try #require(preferences.customLogoPath)
        #expect(saved.hasPrefix(folder.path))
        #expect(FileManager.default.fileExists(atPath: saved))
        let restarted = ShellPreferences(defaults: defaults)
        #expect(restarted.logo == .custom)
        #expect(restarted.customLogoPath == saved)
    }

    @Test(.windowTest) func clickingTheCardSwitchesNumberMode() async throws {
        setenv("ANPAI_UITEST", "1", 1)
        defer { unsetenv("ANPAI_UITEST") }
        let harness = try ShellHarness()
        defer { harness.close() }
        harness.host.click(identifier: "ring-claude", fallback: NSPoint(x: Metrics.rail / 2, y: 900 - 600))
        await harness.settle()
        if harness.ringState.open != "claude" { Issue.record("ring click hit \(harness.host.lastHit) ids \(harness.host.axIdentifiers())") }
        #expect(harness.ringState.open == "claude")

        // Same action as the card menu. The menu itself does not open for a sent click.
        harness.host.click(identifier: "toggle-numbers", fallback: harness.host.numberButton())
        if !harness.ringState.numbers { Issue.record("number click hit \(harness.host.lastHit) ids \(harness.host.axIdentifiers())") }
        #expect(harness.ringState.numbers)
        #expect(harness.preferences.quotaNumbers)

        let restarted = ShellPreferences(defaults: harness.defaults)
        #expect(restarted.quotaNumbers)
    }
}

@Suite
@MainActor
struct LeftColumnTests {
    @Test func rememberedLeadWinsWhenItIsStillListed() {
        #expect(ConversationList.rememberedLead(routeLeadID: "b", botIDs: ["a", "b"], selectedBotID: "a") == "b")
        #expect(ConversationList.rememberedLead(routeLeadID: "b", botIDs: ["a", "b"], selectedBotID: "b") == nil)
        #expect(ConversationList.rememberedLead(routeLeadID: "gone", botIDs: ["a"], selectedBotID: "a") == nil)
        #expect(ConversationList.rememberedLead(routeLeadID: "gone", botIDs: [], selectedBotID: nil) == nil)
    }

    @Test func hiredPersonStaysWhenTheListIsRebuilt() throws {
        let token = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        try Data("fixture-only\n".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        defer { try? FileManager.default.removeItem(at: token) }
        let client = try APIClient(baseURL: URL(string: "http://127.0.0.1:9")!, tokenFile: token)
        let model = ConversationModel(client: client, proof: LeftColumnProof())
        #expect(model.leadToRestore(routeLeadID: "b", botIDs: []) == nil)
        #expect(!model.rememberedLeadApplied)
        model.selectBot("a")
        #expect(model.leadToRestore(routeLeadID: "b", botIDs: ["a", "b"]) == "b")
        model.selectBot("b")
        model.selectBot("c")
        #expect(model.leadToRestore(routeLeadID: "b", botIDs: ["a", "b", "c"]) == nil)
        #expect(model.selectedBotID == "c")
        #expect(model.rememberedLeadApplied)
    }

    @Test func searchStaysHiddenBelowSevenLeads() {
        #expect(!ConversationList.showsBotSearch(count: 0))
        #expect(!ConversationList.showsBotSearch(count: 6))
        #expect(ConversationList.showsBotSearch(count: 7))
    }

    @Test func nodeStatusUsesTheHumanWords() {
        #expect(MainColumn.nodeStatusWord("planned") == "未开始")
        #expect(MainColumn.nodeStatusWord("ready") == "可以开工")
        #expect(MainColumn.nodeStatusWord("running") == "进行中")
        #expect(MainColumn.nodeStatusWord("submitted") == "待验收")
        #expect(MainColumn.nodeStatusWord("accepted") == "已通过")
        #expect(MainColumn.nodeStatusWord("rework") == "要返工")
        #expect(MainColumn.nodeStatusWord("blocked") == "卡住了")
        #expect(MainColumn.nodeStatusWord("failed") == "失败")
        #expect(MainColumn.nodeStatusWord("superseded") == "已被取代")
        #expect(MainColumn.nodeStatusWord("other") == "状态不明")
    }

    @Test func projectErrorDetailIsCleanedAndClipped() {
        #expect(MainColumn.projectErrorDetail("service_unavailable") == "service_unavailable")
        #expect(MainColumn.projectErrorDetail(String(repeating: "a", count: 80)).count == 64)
    }

    @Test func staffSectionStillClearsTheSelectedNode() {
        let suite = "AnpaiTests.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        let store = ProjectStore(snapshot: .fixture)
        let node = store.snapshot?.nodes.first
        store.selectedNode = node
        let state = ShellState(preferences: preferences) { store.selectedNode = nil }
        state.select(nodeID: node?.id)
        #expect(state.route.nodeID == node?.id)
        state.select(section: .staff)
        #expect(state.route.section == .staff)
        #expect(state.route.nodeID == nil)
        #expect(store.selectedNode == nil)
        let restarted = ShellPreferences(defaults: defaults)
        #expect(restarted.route.section == .staff)
        #expect(restarted.route.nodeID == nil)
    }
}

private struct LeftColumnProof: HumanProofProviding {
    func answer(decisionID: String, answer: String) async throws -> String { "" }
    func resume(sessionID: String, lease: AnpaiAPI.LeaseHandle) async throws -> String { "" }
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

    init(size: CGSize = CGSize(width: 1440, height: 900)) throws {
        try WindowTestGate.require()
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
                            size: size)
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

/// Real-window tests stay off unless `ANPAI_WINDOW_TESTS=1`.
/// `require()` is the only gate: call it before `ViewHost.init`. It does not touch AppKit.
/// This CLT has no XCTest, and Swift Testing counts a skip only from `.enabled(if:)`,
/// so each window test also carries `.windowTest`. The throw is what stops a window
/// if a body still reaches this gate.
enum WindowTestGate {
    static var isEnabled: Bool {
        ProcessInfo.processInfo.environment["ANPAI_WINDOW_TESTS"] == "1"
    }

    static func require() throws {
        guard isEnabled else {
            throw XCTSkip("默认不显示窗口。里程碑验收手动跑 ANPAI_WINDOW_TESTS=1 swift test，两次间隔至少 10 分钟。")
        }
    }
}

/// Hard stop before `NSApplication.shared` and before any `NSWindow`.
private struct XCTSkip: Error, CustomStringConvertible, Sendable {
    var message: String
    init(_ message: String) { self.message = message }
    var description: String { message }
}

private extension Trait where Self == ConditionTrait {
    static var windowTest: Self {
        .enabled(if: WindowTestGate.isEnabled,
                 "默认不显示窗口。里程碑验收手动跑 ANPAI_WINDOW_TESTS=1 swift test，两次间隔至少 10 分钟。")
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
        try WindowTestGate.require()
        let app = NSApplication.shared
        app.setActivationPolicy(.accessory)
        // SwiftUI builds its accessibility tree only for an assistive client;
        // this flag, set in-process, asks for it so tests can find elements by identifier.
        app.setValue(true, forKey: "accessibilityEnhancedUserInterface")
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

    /// SwiftUI's accessibility tree, read in this process: every element that
    /// has an identifier, with its frame in window coordinates.
    func axElements() -> [(id: String, frame: NSRect)] {
        var out: [(id: String, frame: NSRect)] = []
        func walk(_ element: Any, depth: Int) {
            guard depth < 60 else { return }
            let object = element as AnyObject
            if let id = object.accessibilityIdentifier?(), !id.isEmpty, let screen = object.accessibilityFrame?() {
                out.append((id, window.convertFromScreen(screen)))
            }
            for child in (object.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth: depth + 1) }
        }
        if let content = window.contentView { walk(content, depth: 0) }
        return out
    }

    func axFrame(_ identifier: String) -> NSRect? {
        axElements().first { $0.id == identifier }?.frame
    }

    func axIdentifiers() -> String { axElements().map(\.id).joined(separator: ",") }

    func axLabels() -> [String] {
        var labels: [String] = []
        func walk(_ element: Any, depth: Int) {
            guard depth < 60 else { return }
            let object = element as AnyObject
            if let label = object.accessibilityLabel?(), !label.isEmpty { labels.append(label) }
            for child in (object.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth: depth + 1) }
        }
        if let content = window.contentView { walk(content, depth: 0) }
        return labels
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
        if let rect = frame(identifier: identifier) ?? axFrame(identifier) {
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
