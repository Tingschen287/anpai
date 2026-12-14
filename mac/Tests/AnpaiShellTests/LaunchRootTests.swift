import AppKit
import SwiftUI
import Testing
@testable import Anpai
@testable import AnpaiShell

/// The window's root, on a hosting view that is in no window. While the service started, the first window
/// once held nothing but an empty branch, and the service start hung on that same chain (PR #217); on
/// 12-14 the window never came and the service logged neither ready nor failed. The root now has solid
/// ground from its first frame, and the start hangs on that.
///
/// What a hosting view in no window can show: the empty branch already got the window's minimum size and
/// its start was entered, so neither tells the old root from the new one. What does is that the old root
/// drew nothing at all, and the new one draws its ground. Everything here is windowless: no App is
/// launched, and the start is a stand-in that only counts.
@MainActor struct LaunchRootTests {
    /// Stands in for the service start: counts, and touches nothing.
    @MainActor private final class StartCounter {
        var calls = 0
    }

    /// A launcher nothing was ever done to: `.starting`, no process, no file, no port.
    private func launcher() -> LocalServiceLauncher {
        let home = FileManager.default.temporaryDirectory.appendingPathComponent("anpai-launch-root-\(UUID().uuidString)")
        return LocalServiceLauncher(configuration: LocalServiceConfiguration(environment: ["ANPAI_API_PORT": "59938"],
                                                                             home: home, resources: home))
    }

    private func root(_ service: LocalServiceLauncher, packaged: Bool = true, screenshot: Bool = false,
                      start: @escaping () async -> Void) -> some View {
        WindowRoot(service: service, packaged: packaged, screenshot: screenshot, frameMeter: nil, start: start,
                   content: { Text(verbatim: "shell").accessibilityIdentifier("launch-root-shell") },
                   launchWords: { EmptyView() })
    }

    /// The root at the window's size, laid out once and in no window.
    private func host(_ root: some View) -> NSHostingView<AnyView> {
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: AnyView(root))
        host.frame = NSRect(x: 0, y: 0, width: 1440, height: 900)
        host.layoutSubtreeIfNeeded()
        return host
    }

    /// Lays the host out again every 20ms, for at most `milliseconds`, and gives up as soon as `done`
    /// holds. The start is run by SwiftUI once the main actor is free, so the wait has to yield.
    private func pump(_ host: NSView, until done: () -> Bool, milliseconds: Int) async throws {
        for _ in 0..<(milliseconds / 20) {
            if done() { break }
            try await Task.sleep(for: .milliseconds(20))
            host.layoutSubtreeIfNeeded()
        }
    }

    /// Whether an element with this identifier is in the tree.
    private func has(_ root: Any, _ identifier: String) -> Bool {
        var found = false
        func walk(_ element: Any, _ depth: Int) {
            guard depth < 60, !found else { return }
            let node = element as AnyObject
            if node.accessibilityIdentifier?() == identifier { found = true; return }
            for child in (node.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
        }
        walk(root, 0)
        return found
    }

    /// While the service starts, the window keeps its minimum and has its ground drawn: something is
    /// there from the first frame, not an empty branch. The old root drew nothing here.
    @Test func whileTheServiceStartsTheRootHasASizeAndSolidGround() {
        let host = host(root(launcher(), start: {}))
        let size = host.fittingSize
        #expect(size.width >= 1100 && size.height >= 700, "启动中根视图的尺寸是 \(size)")
        #expect(!host.subviews.isEmpty, "启动中根视图里没有画出来的东西，窗口首帧没有实体内容")
        #expect(!has(host, "launch-root-shell"), "服务没就绪就画了外壳")
    }

    /// The service start hangs on the root, so it runs once the root is there, and once only: the stand-in
    /// is entered one time while the service stays `.starting`, and the launcher itself is left alone.
    @Test func theServiceStartIsEnteredOnceTheRootIsThere() async {
        let counter = StartCounter()
        let service = launcher()
        let host = host(root(service, start: { counter.calls += 1 }))
        #expect(counter.calls == 0, "根视图还没上屏，启动就进了 \(counter.calls) 次")
        try? await pump(host, until: { counter.calls >= 1 }, milliseconds: 2_000)
        #expect(counter.calls == 1, "启动任务进入了 \(counter.calls) 次")
        try? await pump(host, until: { counter.calls >= 2 }, milliseconds: 400)
        #expect(counter.calls == 1, "状态没变，启动又进了 \(counter.calls) 次")
        #expect(service.state == .starting, "替身启动不该动服务的状态")
        #expect(service.startAttempts == 0)
    }

    /// A bare run and a rendering run show the shell at once and never start the service.
    @Test func aBareRunAndARenderingRunNeverStartTheService() async {
        for (packaged, screenshot) in [(false, false), (true, true)] {
            let counter = StartCounter()
            let host = host(root(launcher(), packaged: packaged, screenshot: screenshot, start: { counter.calls += 1 }))
            #expect(has(host, "launch-root-shell"), "packaged \(packaged), screenshot \(screenshot): 没有直接画外壳")
            try? await pump(host, until: { counter.calls >= 1 }, milliseconds: 300)
            #expect(counter.calls == 0, "packaged \(packaged), screenshot \(screenshot): 启动进了 \(counter.calls) 次")
        }
    }
}
