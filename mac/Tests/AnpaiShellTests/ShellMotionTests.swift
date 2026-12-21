import AppKit
import Foundation
import LiangUI
import SwiftUI
import Testing
@testable import AnpaiShell

/// Motion on the shell and navigation (plan-part2 §2.2 动3). Everything here is windowless: what a
/// fade looks like in a window can only be judged there (M-2), so the sources are checked for where
/// each animation hangs, and the quota card's measured placement is checked through accessibility.
/// The project service as the right column reads it. Counts the access checks and holds every one
/// in flight, so the 2s poll cannot add another: a second check can only come from a second sender.
private actor AccessCountingService: APITransport {
    private(set) var accessChecks = 0
    private var held: [CheckedContinuation<Void, Never>] = []

    func release() {
        held.forEach { $0.resume() }
        held = []
    }

    func data(for request: URLRequest) async throws -> (Data, HTTPURLResponse) {
        guard let url = request.url else { throw APIClientError.invalidResponse }
        let panel: [String: Any] = ["id": "directory", "title": "Projects", "slot": "right", "kind": "list"]
        let plugin: [String: Any] = ["id": "graph", "name": "Graph", "version": "1",
                                     "manifest_hash": String(repeating: "a", count: 64), "enabled": true,
                                     "revision": 1, "activation": [], "events": [], "panels": [panel], "actions": [],
                                     "permissions": ["panels.update"], "grants": ["panels.update"], "subscriptions": []]
        let body: [String: Any]
        switch url.path {
        case "/v1/plugins": body = ["items": [plugin], "next_after": NSNull()]
        case "/v1/plugins/graph/panels/directory": body = panel.merging(["data": ["items": [Any]()]]) { $1 }
        case "/v1/plugins/graph":
            accessChecks += 1
            await withCheckedContinuation { held.append($0) }
            body = plugin
        default: throw APIClientError.invalidResponse
        }
        guard let response = HTTPURLResponse(url: url, statusCode: 200, httpVersion: "HTTP/1.1",
                                             headerFields: ["Content-Type": "application/json"]) else {
            throw APIClientError.invalidResponse
        }
        return (try JSONSerialization.data(withJSONObject: body), response)
    }

    func socket(for request: URLRequest) async throws -> any APIEventSocket { throw APIClientError.invalidRequest }
}

@MainActor struct ShellMotionTests {
    /// C1: the right column springs on an explicit toggle or dismissal. Dragging the window
    /// across the auto-open width still lands at once (N5).
    @Test func theRightColumnAnimatesOnlyFromAButtonPress() throws {
        let main = try rawSource("MainColumn.swift")
        let context = try rawSource("ContextColumn.swift")
        let shell = try source("ShellView.swift")
        #expect(main.contains("ChatIconButton(\"sidebar.right\", help: \"关联项目\", selected: showsContext) {\n                toggleContext()"))
        #expect(context.contains("ChatIconButton(\"xmark\", help: \"收起关联项目\", action: close)"))
        #expect(shell.contains(".transition(Motion.panel(.trailing))"))
        #expect(shell.contains(".onTapGesture { setContext(false) }"))
        #expect(shell.contains("setContext(!showsContext)"))
        #expect(shell.components(separatedBy: "withAnimation(Motion.panelChange(opening: open))").count == 2)
        #expect(shell.contains("if state.showsWork { workContextOverride = open }"))
        #expect(shell.contains("else { preferences.contextVisible = open }"))
        #expect(!shell.contains("withAnimation(Motion.animation(.structure)) { preferences.contextVisible"))
        #expect(!shell.contains("value: showsContext"))
        #expect(!shell.contains("value: preferences.contextVisible"))
        #expect(!shell.contains("value: geometry.size.width"))
    }

    /// C2: the rail width hangs on the numbers flag — widening at once, narrowing after the micro
    /// fade — and each ring button mirrors the flag with the opposite order for its numbers.
    @Test func numberModeSequencesWidthAndNumbers() throws {
        let rings = try source("RailRings.swift")
        let shell = try source("ShellView.swift")
        #expect(!shell.contains(".animation(Motion.animation(.structure), value: preferences.quotaNumbers)"), "隐式动画会盖掉按钮事务的先后")
        #expect(shell.contains("withAnimation(Motion.animation(.structure, after: .micro)) { ringActions.toggleNumbers() }"))
        #expect(rings.contains("withAnimation(Motion.animation(.micro, after: .structure)) { displayNumbers = true }"))
        #expect(rings.contains("withAnimation(Motion.animation(.micro)) { displayNumbers = false }"))
        #expect(rings.contains("let layoutNumbers = Motion.reduced ? state.numbers : displayNumbers"), "减少动态时边距和宽度立即到位")
        #expect(rings.contains(".contentTransition(Motion.content(.number(left)))"), "F1")
        #expect(rings.contains(".contentTransition(Motion.content(.text))"), "F1 非百分比时只换字")
    }

    /// E2, F3, J1: the day/moon swap, the failure count and the snapshot bar all take their motion
    /// from `Motion`, hung on the value that changes.
    @Test func symbolsCountsAndTheSnapshotBarUseMotion() throws {
        let rail = try source("RailView.swift")
        let shell = try source("ShellView.swift")
        #expect(rail.contains(".contentTransition(Motion.content(.symbol))"))
        #expect(rail.contains(".animation(Motion.animation(.micro), value: dark)"))
        #expect(shell.contains(".contentTransition(Motion.content(.number(Double(count))))"))
        #expect(shell.contains(".animation(Motion.animation(.micro), value: count)"))
        #expect(shell.contains(".transition(Motion.banner(.bottom))"))
        #expect(shell.contains(".motionPresence(count != nil)"))
        #expect(shell.contains(".motionPresence(state.showsBoard, tier: .fade)"))
        #expect(shell.contains(".animation(Motion.quotaCardChange(open: open != nil), value: open)"))
    }

    /// H1 (right column) and A3 (launch): both wait 300ms themselves through the shared slot, and
    /// the shell fades in over the fade curve, hung on the service being ready.
    @Test func firstReadsWaitThroughTheSharedSlot() throws {
        #expect(try source("ContextColumn.swift").contains("LoadingSlot(owner: ObjectIdentifier(panels), reading: panels.loading && panels.entries.isEmpty && !graphClosed)"))
        let launch = try String(contentsOf: appMain(), encoding: .utf8)
        #expect(launch.contains("LoadingSlot(owner: LoadingSlotOwner.startup, reading: service.state == .starting)"))
        #expect(launch.contains(".transition(Motion.fade)"))
        #expect(launch.contains(".animation(Motion.animation(.fade), value: service.state)"))
        #expect(launch.contains("ServiceFailureView(service: service).transition(Motion.fade)"))
        #expect(!launch.contains("case .starting: LoadingSlot"), "启动槽不能随 starting 分支一起被拆掉")
        #expect(launch.contains(".allowsHitTesting(false)"))
        #expect(launch.contains("if !screenshot && AppRuntime.packaged && !startFailed {"), "再试一次要从空槽开始")
    }

    /// H1: the project panel arriving while the right column's reading words still hold gets one
    /// access check, sent as it arrives, and none again when the hold ends and the panel shows.
    @Test func theGraphAccessCheckIsSentOnceAsThePanelArrives() async throws {
        let directory = try TestScratch.directory(fallback: URL(fileURLWithPath: "/private/tmp", isDirectory: true))
            .appendingPathComponent("shell-motion-\(UUID().uuidString.prefix(12))", isDirectory: true)
        try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: false,
                                                attributes: [.posixPermissions: 0o700])
        defer { try? FileManager.default.removeItem(at: directory) }
        let token = directory.appendingPathComponent("token")
        try Data("synthetic-graph-token\n".utf8).write(to: token)
        try FileManager.default.setAttributes([.posixPermissions: 0o600], ofItemAtPath: token.path)
        let service = AccessCountingService()
        let sidebar = SidebarPanelStore(client: try APIClient(baseURL: URL(string: "http://127.0.0.1:18762")!,
                                                              tokenFile: token, transport: service))
        let suite = "Anpai.ShellMotion.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let column = ContextColumn(store: ProjectStore(snapshot: .fixture),
                                   state: ShellState(preferences: ShellPreferences(defaults: defaults)),
                                   actions: sidebar.actions, panels: sidebar) {}
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: AnyView(column))
        host.frame = NSRect(x: 0, y: 0, width: 320, height: 700)
        func pump(_ milliseconds: Int) async throws {
            for _ in 0..<(milliseconds / 20) {
                host.layoutSubtreeIfNeeded()
                try await Task.sleep(for: .milliseconds(20))
            }
            host.layoutSubtreeIfNeeded()
        }

        try await pump(460) // past the 300ms: the reading words are up
        #expect(await service.accessChecks == 0)
        await sidebar.refresh() // the panel arrives while they still hold
        try await pump(100)
        let onArrival = await service.accessChecks
        #expect(onArrival == 1, "面板到达时检查发了 \(onArrival) 次")
        try await pump(700) // past the 400ms hold: the panel is on screen
        let checks = await service.accessChecks
        #expect(checks == 1, "图谱权限检查发了 \(checks) 次")

        host.rootView = AnyView(EmptyView())
        try await pump(40)
        await service.release()
    }

    /// A1: the card is shown only once the height measured for that very ring is in, centered on
    /// that ring — and switching rings re-measures instead of reusing the previous ring's height.
    @Test func theQuotaCardIsMeasuredForItsOwnRingBeforeItShows() throws {
        try withShell(quota: SyntheticQuotaModel()) { ring, settle, frames in
            for id in ["claude", "company"] {
                ring.open = id
                settle()
                let cards = frames("quota-card")
                let rings = frames("ring-\(id)")
                #expect(cards.count == 1, "\(id): \(cards.count) 张浮卡")
                if let card = cards.first, let ringFrame = rings.first {
                    #expect(abs(card.midY - ringFrame.midY) < 1, "\(id): 浮卡中线不在环上 \(card) \(ringFrame)")
                    #expect(abs(card.minX - (ringFrame.maxX + 8)) < 12, "\(id): 浮卡不在环边 \(card) \(ringFrame)")
                } else {
                    Issue.record("\(id): 缺浮卡或环 \(cards) \(rings)")
                }
            }
            ring.open = nil
            settle()
            #expect(frames("quota-card").isEmpty)
        }
    }

    /// A1, the equal-height switch, through the shell itself: going straight from one ring to another
    /// whose card is exactly as tall still shows the card, not one left hidden waiting for a height
    /// change that never comes.
    @Test func switchingStraightToACardOfTheSameHeightStillShowsIt() throws {
        // Two sources with nothing read yet draw the same card but for the name.
        let rows = ["claude", "codex"].map { id in
            var row = QuotaRow(id: id)
            row.available = true
            return row
        }
        try withShell(quota: SyntheticQuotaModel(rows: rows)) { ring, settle, frames in
            var heights: [CGFloat] = []
            for id in ["claude", "codex"] {
                ring.open = id
                settle()
                heights.append(try #require(frames("quota-card").first, "\(id): 从关着打开没有浮卡").height)
                ring.open = nil
                settle()
            }
            try #require(abs(heights[0] - heights[1]) < 0.5, "两张卡不等高，测不到：\(heights)")

            ring.open = "claude"
            settle()
            #expect(frames("quota-card").count == 1)
            ring.open = "codex" // straight over, without closing
            settle()
            let cards = frames("quota-card")
            #expect(cards.count == 1, "等高切环后看得到的浮卡有 \(cards.count) 张")
        }
    }

    // MARK: Helpers

    /// The real shell, windowless, on made-up quota data and no service.
    private func withShell(
        quota: SyntheticQuotaModel,
        _ body: (ShellRingState, () -> Void, (String) -> [NSRect]) throws -> Void
    ) throws {
        let keys = ["ANPAI_RENDER", "ANPAI_DATA_DIR", "ANPAI_API_PORT"]
        let saved = Dictionary(uniqueKeysWithValues: keys.map { ($0, getenv($0).map { String(cString: $0) }) })
        defer {
            for key in keys {
                if let value = saved[key] ?? nil { setenv(key, value, 1) } else { unsetenv(key) }
            }
        }
        setenv("ANPAI_RENDER", "1", 1)
        setenv("ANPAI_DATA_DIR", FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString).path, 1)
        setenv("ANPAI_API_PORT", "1", 1)
        let suite = "Anpai.ShellMotion.\(UUID().uuidString)"
        let defaults = try #require(UserDefaults(suiteName: suite))
        defer { defaults.removePersistentDomain(forName: suite) }
        let preferences = ShellPreferences(defaults: defaults)
        let ring = ShellRingState(numbers: false)
        let root = ShellView(store: ProjectStore(snapshot: .fixture), quota: quota, preferences: preferences,
                             state: ShellState(preferences: preferences), ringState: ring,
                             ringActions: ShellRingActions(state: ring, preferences: preferences) {})
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: root)
        host.frame = NSRect(x: 0, y: 0, width: 1440, height: 900)
        func settle() {
            host.layoutSubtreeIfNeeded()
            RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
            host.layoutSubtreeIfNeeded()
        }
        func frames(_ identifier: String) -> [NSRect] {
            nodes(host).compactMap { node in
                guard node.accessibilityIdentifier?() == identifier else { return nil }
                return node.accessibilityFrame?()
            }
        }
        settle()
        try body(ring, settle, frames)
    }

    private func source(_ name: String) throws -> String {
        ViewSourceGuard.code(try rawSource(name))
    }

    private func rawSource(_ name: String) throws -> String {
        let file = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell/\(name)")
        return try String(contentsOf: file, encoding: .utf8)
    }

    private func appMain() -> URL {
        URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/Anpai/main.swift")
    }

    private func nodes(_ root: Any) -> [AnyObject] {
        var result: [AnyObject] = []
        func walk(_ element: Any, _ depth: Int) {
            guard depth < 60 else { return }
            let node = element as AnyObject
            result.append(node)
            for child in (node.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
        }
        walk(root, 0)
        return result
    }
}
