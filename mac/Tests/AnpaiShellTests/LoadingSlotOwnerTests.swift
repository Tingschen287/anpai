import AppKit
import Foundation
import SwiftUI
import Testing
@testable import AnpaiShell

@Suite(.serialized) @MainActor struct LoadingSlotOwnerTests {
    @Test func theSameOwnerKeepsThe300And400msRules() {
        let start = ContinuousClock.now
        var rule = LoadingSlotRule(.reading, input: true, at: start)
        #expect(rule.phase(true, at: start + .milliseconds(299)) == .waiting)
        rule.tick(true, at: start + .milliseconds(300))
        #expect(rule.phase(true, at: start + .milliseconds(300)) == .shown)
        rule.note(false, at: start + .milliseconds(350))
        #expect(rule.phase(false, at: start + .milliseconds(699)) == .shown)
        rule.tick(false, at: start + .milliseconds(700))
        #expect(rule.phase(false, at: start + .milliseconds(700)) == .content)
    }

    @Test func theSameOwnerShowsAndThenHidesItsReadingWords() async throws {
        let state = LoadingSlotProbeState(input: true)
        let host = host(LoadingSlotProbe(state: state, waited: false))
        #expect(text(host, "owner-loading") == nil)
        await pump(host, until: { self.text(host, "owner-loading") != nil })
        #expect(text(host, "owner-loading") == "正在读取…")

        state.input = false
        await pump(host, until: { self.text(host, "owner-loading") == nil })
        #expect(text(host, "owner-loading") == nil)
        #expect(text(host, "owner-content") == "内容")
    }

    @Test func aNewOwnerStartsEmptyInsteadOfInheritingThePreviousTimer() async throws {
        let state = LoadingSlotProbeState(input: true)
        let host = host(LoadingSlotProbe(state: state, waited: false))
        await pump(host, until: { self.text(host, "owner-loading") != nil })
        #expect(text(host, "owner-loading") == "正在读取…")

        state.owner = "B"
        settle(host)
        #expect(text(host, "owner-loading") == nil)
        #expect(text(host, "owner-content") == nil)

        await pump(host, until: { self.text(host, "owner-loading") != nil })
        #expect(text(host, "owner-loading") == "正在读取…")
    }

    @Test func waitedWordsAppearWhenTheOwnerChangesWithoutRebuildingTheView() async throws {
        let state = LoadingSlotProbeState(input: true)
        let host = host(LoadingSlotProbe(state: state, waited: true))
        #expect(text(host, "owner-loading") == "正在读取…")
        #expect(text(host, "owner-identity") == "A")

        state.owner = "B"
        await pump(host, until: { self.text(host, "owner-identity") == "B" })
        #expect(text(host, "owner-loading") == "正在读取…")
        #expect(text(host, "owner-identity") == "B")
    }

    private func pump(_ host: NSView, until condition: () -> Bool) async {
        let deadline = ContinuousClock.now + .seconds(10)
        while !condition(), ContinuousClock.now < deadline {
            host.layoutSubtreeIfNeeded()
            try? await Task.sleep(for: .milliseconds(20))
        }
        host.layoutSubtreeIfNeeded()
    }

    private func host<V: View>(_ view: V) -> NSHostingView<V> {
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 400, height: 100)
        host.layoutSubtreeIfNeeded()
        return host
    }

    private func settle(_ host: NSView) {
        host.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: 0.04))
        host.layoutSubtreeIfNeeded()
    }

    private func text(_ root: Any, _ identifier: String) -> String? {
        var found: String?
        func walk(_ element: Any, _ depth: Int) {
            guard depth < 60, found == nil else { return }
            let node = element as AnyObject
            if node.accessibilityIdentifier?() == identifier {
                let value = (node as? NSObject).flatMap { item -> String? in
                    guard item.responds(to: NSSelectorFromString("accessibilityValue")) else { return nil }
                    return item.perform(NSSelectorFromString("accessibilityValue"))?.takeUnretainedValue() as? String
                }
                found = value ?? node.accessibilityLabel?() ?? ""
                return
            }
            for child in (node.accessibilityChildren?() ?? nil) ?? [] { walk(child, depth + 1) }
        }
        walk(root, 0)
        return found
    }
}

@MainActor @Observable private final class LoadingSlotProbeState {
    var owner = "A"
    var input: Bool

    init(input: Bool) {
        self.input = input
    }
}

private struct LoadingSlotProbe: View {
    let state: LoadingSlotProbeState
    let waited: Bool

    var body: some View {
        if waited {
            LoadingSlot(owner: state.owner, waited: state.input) {
                Text("正在读取…").accessibilityIdentifier("owner-loading")
                Text(state.owner).accessibilityIdentifier("owner-identity")
            } content: {
                Text("内容").accessibilityIdentifier("owner-content")
            }
        } else {
            LoadingSlot(owner: state.owner, reading: state.input) {
                Text("正在读取…").accessibilityIdentifier("owner-loading")
                Text(state.owner).accessibilityIdentifier("owner-identity")
            } content: {
                Text("内容").accessibilityIdentifier("owner-content")
            }
        }
    }
}

private struct LegacyLoadingSlotOwner: Hashable {}

// Test-target compatibility for the unchanged motion tests. The product module has no ownerless initializer.
extension LoadingSlot {
    init(waited: Bool, @ViewBuilder label: () -> Label, @ViewBuilder content: () -> Content) {
        self.init(owner: LegacyLoadingSlotOwner(), waited: waited, label: label, content: content)
    }

    init(reading: Bool, @ViewBuilder label: () -> Label, @ViewBuilder content: () -> Content) {
        self.init(owner: LegacyLoadingSlotOwner(), reading: reading, label: label, content: content)
    }
}

extension LoadingSlot where Content == EmptyView {
    init(waited: Bool, @ViewBuilder label: () -> Label) {
        self.init(owner: LegacyLoadingSlotOwner(), waited: waited, label: label)
    }

    init(reading: Bool, @ViewBuilder label: () -> Label) {
        self.init(owner: LegacyLoadingSlotOwner(), reading: reading, label: label)
    }
}
