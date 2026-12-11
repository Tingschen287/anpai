import AppKit
import Foundation
import LiangUI
import SwiftUI
import Testing
@testable import AnpaiShell

/// Motion on the shell and navigation (plan-part2 §2.2 动3). Everything here is windowless: what a
/// fade looks like in a window can only be judged there (M-2), so the sources are checked for where
/// each animation hangs, and the quota card's measured placement is checked through accessibility.
@MainActor struct ShellMotionTests {
    /// C1: the right column springs only from a button press. Nothing in the shell wraps a change in
    /// an animation, and no animation hangs on the width or on whether the column shows, so dragging
    /// the window across the auto-open width lands at once (N5).
    @Test func theRightColumnAnimatesOnlyFromAButtonPress() throws {
        let main = try source("MainColumn.swift")
        let context = try source("ContextColumn.swift")
        let shell = try source("ShellView.swift")
        #expect(main.contains("withAnimation(Motion.animation(.structure)) { toggleContext() }"))
        #expect(context.contains("withAnimation(Motion.animation(.structure)) { close() }"))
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
        #expect(shell.contains(".animation(Motion.animation(.structure), value: preferences.quotaNumbers)"))
        #expect(shell.contains("withAnimation(Motion.animation(.structure, after: .micro)) { ringActions.toggleNumbers() }"))
        #expect(rings.contains("withAnimation(Motion.animation(.micro, after: .structure)) { displayNumbers = true }"))
        #expect(rings.contains("withAnimation(Motion.animation(.micro)) { displayNumbers = false }"))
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
        #expect(shell.contains(".transition(Motion.banner)"))
        #expect(shell.contains(".animation(Motion.animation(.standard), value: count)"))
    }

    /// H1 (right column) and A3 (launch): both wait 300ms themselves through the shared slot, and
    /// the shell fades in over the fade curve, hung on the service being ready.
    @Test func firstReadsWaitThroughTheSharedSlot() throws {
        #expect(try source("ContextColumn.swift").contains("LoadingSlot(reading: panels.loading && panels.entries.isEmpty && !graphClosed)"))
        let launch = try String(contentsOf: appMain(), encoding: .utf8)
        #expect(launch.contains("LoadingSlot(reading: service.state == .starting)"))
        #expect(launch.contains(".transition(Motion.fade)"))
        #expect(launch.contains(".animation(Motion.animation(.fade), value: service.state == .ready)"))
    }

    /// A1: the card is shown only once the height measured for that very ring is in, centered on
    /// that ring — and switching rings re-measures instead of reusing the previous ring's height.
    @Test func theQuotaCardIsMeasuredForItsOwnRingBeforeItShows() throws {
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
        let store = ProjectStore(snapshot: .fixture)
        let state = ShellState(preferences: preferences)
        let ring = ShellRingState(numbers: false)
        let root = ShellView(store: store, quota: SyntheticQuotaModel(), preferences: preferences, state: state,
                             ringState: ring, ringActions: ShellRingActions(state: ring, preferences: preferences) {})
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

    // MARK: Helpers

    private func source(_ name: String) throws -> String {
        let file = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell/\(name)")
        return ViewSourceGuard.code(try String(contentsOf: file, encoding: .utf8))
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
