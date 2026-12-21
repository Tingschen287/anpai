import AppKit
import Observation
import SwiftUI

/// The shell's one motion language (audit-2 §1.2–1.6): curves, transitions and content transitions,
/// each looked up by what it is for. Views name a use here; they never write a curve, a transition,
/// a transaction or a reduced-motion check of their own (`MotionTests` guards the sources for that).
///
/// Every lookup is one row of a pure table, `describe(use, reduced:)`, whose values can be compared in a
/// test; the SwiftUI value a view gets is a thin translation of that row. With reduced motion, space
/// changes land at once, fades and colors stay, numbers and symbols swap directly, scrolling jumps (§1.6).
public enum Motion {
    /// How strong a change is. The durations are starting values, to be judged in a window.
    public enum Tier: CaseIterable, Sendable {
        /// A button going down: ease out in 0.05s.
        case instant
        /// Hover, a press let go, a word or an icon changed in place, a tick: `easeOut` 0.12s.
        case micro
        /// A plain fade: ease out in 0.18s.
        case fade
        /// Frequent local changes such as a badge or a floating card: 0.18s, no bounce.
        case quick
        /// Rows added or removed within one column, open and close, banners, floating cards, reordering:
        /// a smooth spring, 0.24s.
        case standard
        /// A column opening or widening, a card crossing columns, launch to the shell: a smooth spring, 0.30s.
        case structure
    }

    public enum Edge: Equatable, Sendable { case top, bottom, trailing }

    /// What changes in place, for `content(_:)`.
    public enum Change: Equatable, Sendable {
        /// Words.
        case text
        /// A number; its new value tells which way the digits roll.
        case number(Double)
        /// One SF Symbol swapped for another.
        case symbol
    }

    /// Every lookup a view can make.
    public enum Use: Equatable, Sendable {
        case animation(Tier)
        /// Leaving: the same curve in 0.7 of the time.
        case exit(Tier)
        /// The first tier's change goes first; this one starts when it has arrived (C2).
        case after(Tier, first: Tier)
        case scroll
        case insert(Tier)
        case appear
        case banner
        case directionalBanner(Edge)
        case drawer
        case panel(Edge)
        case popover
        case fade
        case still
        case content(Change)
        case matched
    }

    /// A curve as a value. Springs never bounce.
    public struct Curve: Equatable, Sendable {
        public enum Shape: Equatable, Sendable { case easeOut, snappy, smooth }
        public var shape: Shape
        public var duration: Double
        public var delay: Double = 0
    }

    /// A transition as a value (`AnyTransition` cannot be compared).
    public enum Passage: Equatable, Sendable {
        /// Nothing changes on the way in or out.
        case identity
        /// Fades in and out on the change's own curve.
        case fade
        /// Fades in on its own curve, even in a change that has none; leaves with the change.
        case fadeIn(Curve)
        /// In: fades and rises this many points into place. Out: fades.
        case rise(Double)
        /// In: fades. Out: at once, so a control is never there twice.
        case appear
        /// In: comes down from its top edge and fades. Out: fades.
        case drop
        /// In and out along the same edge, with a fade.
        case edge(Edge)
        case drawer
        case popover
    }

    /// A content transition as a value.
    public enum Swap: Equatable, Sendable {
        case identity
        case opacity
        case numericText(Double)
        case symbolReplace
    }

    /// One row of the table.
    public enum Description: Equatable, Sendable {
        case curve(Curve?)
        case passage(Passage)
        case swap(Swap)
        case matched(Bool)
    }

    /// How far a new row rises into place.
    public static let rise: Double = 6

    /// The table: what a use looks like, with and without reduced motion.
    public static func describe(_ use: Use, reduced: Bool) -> Description {
        switch use {
        case .animation(let tier):
            return .curve(curve(tier, reduced: reduced))
        case .exit(let tier):
            return .curve(curve(tier, reduced: reduced).map { Curve(shape: $0.shape, duration: $0.duration * 0.7) })
        case .after(let tier, let first):
            // Reduced: the first change has already landed, so nothing waits.
            guard var second = curve(tier, reduced: reduced) else { return .curve(nil) }
            if !reduced, let lead = curve(first, reduced: false) { second.delay = lead.duration }
            return .curve(second)
        case .scroll:
            return .curve(curve(.standard, reduced: reduced))
        case .insert(let tier):
            if curve(tier, reduced: reduced) == nil, let micro = curve(.micro, reduced: reduced) {
                return .passage(.fadeIn(micro))
            }
            return .passage([.quick, .standard, .structure].contains(tier) ? .rise(rise) : .fade)
        case .appear:
            return .passage(.appear)
        case .banner:
            if reduced, let micro = curve(.micro, reduced: reduced) { return .passage(.fadeIn(micro)) }
            return .passage(.drop)
        case .directionalBanner(let edge):
            return fadeReduced(reduced, passage: .edge(edge))
        case .drawer:
            return fadeReduced(reduced, passage: .drawer)
        case .panel(let edge):
            return .passage(reduced ? .identity : .edge(edge))
        case .popover:
            return .passage(reduced ? .fade : .popover)
        case .fade:
            return .passage(.fade)
        case .still:
            return .passage(.identity)
        case .content(.text):
            return .swap(.opacity)
        case .content(.number(let value)):
            return .swap(reduced ? .identity : .numericText(value))
        case .content(.symbol):
            return .swap(reduced ? .identity : .symbolReplace)
        case .matched:
            return .matched(!reduced)
        }
    }

    private static func fadeReduced(_ reduced: Bool, passage: Passage) -> Description {
        guard reduced, let micro = curve(.micro, reduced: true) else { return .passage(passage) }
        return .passage(.fadeIn(micro))
    }

    private static func curve(_ tier: Tier, reduced: Bool) -> Curve? {
        switch tier {
        case .instant: reduced ? nil : Curve(shape: .easeOut, duration: 0.05)
        case .micro: Curve(shape: .easeOut, duration: 0.12)
        case .fade: Curve(shape: .easeOut, duration: 0.18)
        case .quick: reduced ? nil : Curve(shape: .snappy, duration: 0.18)
        case .standard: reduced ? nil : Curve(shape: .smooth, duration: 0.24)
        case .structure: reduced ? nil : Curve(shape: .smooth, duration: 0.30)
        }
    }
}

// MARK: - What views use

@MainActor extension Motion {
    /// Reduced motion, as every lookup below sees it.
    public static var reduced: Bool { MotionSwitch.shared.reduced }

    /// The curve for a change of this tier; nil means the change lands at once.
    public static func animation(_ tier: Tier) -> Animation? { animation(for: .animation(tier)) }

    /// `tier`, started once the `first` tier's change has arrived (C2). Reduced: no wait.
    public static func animation(_ tier: Tier, after first: Tier) -> Animation? {
        animation(for: .after(tier, first: first))
    }

    /// The curve for something leaving: 0.7 of the time.
    public static func exit(_ tier: Tier) -> Animation? { animation(for: .exit(tier)) }

    /// Scrolling to a place the person asked for (「↓ 新消息」, B4). Reduced: it jumps.
    public static var scroll: Animation? { animation(for: .scroll) }

    /// A new row, card, event or column (A4, A7, B7, B5). Reduced: it only fades in, on its own micro curve.
    public static func insert(_ tier: Tier) -> AnyTransition { transition(for: .insert(tier)) }

    /// A control with a test id: fades in, leaves at once.
    public static var appear: AnyTransition { transition(for: .appear) }

    /// The original top-banner transition. New bars name their edge explicitly.
    public static var banner: AnyTransition { transition(for: .banner) }

    public static func banner(_ edge: Edge) -> AnyTransition { transition(for: .directionalBanner(edge)) }
    public static var drawer: AnyTransition { transition(for: .drawer) }
    public static func panel(_ edge: Edge) -> AnyTransition { transition(for: .panel(edge)) }
    public static var popover: AnyTransition { transition(for: .popover) }

    /// Animate an explicit toggle. Width-driven layout changes never call this.
    static func panelChange(opening: Bool) -> Animation? {
        opening ? animation(.structure) : exit(.structure)
    }

    static func quotaCardChange(open: Bool) -> Animation? {
        open ? animation(.fade) : exit(reduced ? .fade : .quick)
    }

    /// A floating card, a detail or the shell coming in (A1, D4, D12, A3).
    public static var fade: AnyTransition { transition(for: .fade) }

    /// Nothing at all, for a view that is replaced and must not look new (B1).
    public static var still: AnyTransition { transition(for: .still) }

    /// Words, a number or a symbol changing in place.
    public static func content(_ change: Change) -> ContentTransition {
        guard case .swap(let swap) = describe(.content(change), reduced: reduced) else { return .identity }
        return swap.contentTransition
    }

    /// Runs `change` with animations off, for a change that must land at once (B1, a session's whole history).
    public static func withoutAnimation<Result>(_ change: () throws -> Result) rethrows -> Result {
        var transaction = Transaction(animation: nil)
        transaction.disablesAnimations = true
        return try withTransaction(transaction, change)
    }

    /// Whether a card may travel between places (B5).
    static var travels: Bool {
        guard case .matched(let on) = describe(.matched, reduced: reduced) else { return false }
        return on
    }

    /// Looking a curve up is not an animation: the frame meter hears only from frames SwiftUI runs it in.
    private static func animation(for use: Use) -> Animation? {
        guard case .curve(let curve) = describe(use, reduced: reduced), let curve else { return nil }
        return FrameMeter.metered(curve.animation)
    }

    private static func transition(for use: Use) -> AnyTransition {
        guard case .passage(let passage) = describe(use, reduced: reduced) else { return .identity }
        return passage.transition { FrameMeter.metered($0.animation) }
    }
}

extension Motion.Curve {
    var animation: Animation {
        let base: Animation = switch shape {
        case .easeOut: .easeOut(duration: duration)
        case .snappy: .snappy(duration: duration, extraBounce: 0)
        case .smooth: .smooth(duration: duration, extraBounce: 0)
        }
        return delay > 0 ? base.delay(delay) : base
    }
}

extension Motion.Passage {
    /// `animation` gives what SwiftUI runs for a curve the transition carries itself.
    func transition(_ animation: (Motion.Curve) -> Animation) -> AnyTransition {
        switch self {
        case .identity:
            .identity
        case .fade:
            .opacity
        case .fadeIn(let curve):
            .asymmetric(insertion: AnyTransition.opacity.animation(animation(curve)), removal: .opacity)
        case .rise(let points):
            .asymmetric(insertion: AnyTransition.opacity.combined(with: .offset(x: 0, y: points)), removal: .opacity)
        case .appear:
            .asymmetric(insertion: .opacity, removal: AnyTransition.identity.animation(nil))
        case .drop:
            .asymmetric(insertion: AnyTransition.move(edge: .top).combined(with: .opacity), removal: .opacity)
        case .edge(let edge):
            .move(edge: edge.swiftUIEdge).combined(with: .opacity)
        case .drawer:
            .asymmetric(insertion: AnyTransition.offset(y: 12).combined(with: .opacity),
                        removal: AnyTransition.offset(y: 8).combined(with: .opacity))
        case .popover:
            .asymmetric(insertion: AnyTransition.scale(scale: 0.96, anchor: .leading).combined(with: .opacity),
                        removal: AnyTransition.scale(scale: 0.97, anchor: .leading).combined(with: .opacity))
        }
    }
}

private extension Motion.Edge {
    var swiftUIEdge: SwiftUI.Edge {
        switch self {
        case .top: .top
        case .bottom: .bottom
        case .trailing: .trailing
        }
    }
}

extension Motion.Swap {
    var contentTransition: ContentTransition {
        switch self {
        case .identity: .identity
        case .opacity: .opacity
        case .numericText(let value): .numericText(value: value)
        case .symbolReplace: .symbolEffect(.replace)
        }
    }
}

extension View {
    /// A card that moves between places (B5) travels there; with reduced motion it doesn't, and the
    /// new place's `Motion.insert` fades it in instead.
    public func motionMatched<ID: Hashable>(id: ID, in namespace: Namespace.ID) -> some View {
        modifier(MotionMatched(id: id, namespace: namespace))
    }

    /// Use on stable containers so both the entry and exit see the change.
    public func motionPresence(_ present: Bool, tier: Motion.Tier = .standard) -> some View {
        animation(present ? Motion.animation(tier) : Motion.exit(tier), value: present)
    }

    public func motionDisclosureRotation(_ expanded: Bool) -> some View {
        rotationEffect(.degrees(expanded ? 90 : 0))
            .animation(Motion.reduced ? nil : Motion.animation(.micro), value: expanded)
    }

    public func motionPressScale(_ pressed: Bool) -> some View {
        scaleEffect(pressed && !Motion.reduced ? 0.97 : 1)
            .animation(Motion.reduced ? nil : Motion.animation(pressed ? .instant : .micro), value: pressed)
    }

    public func motionProgress<V: Equatable>(_ value: V) -> some View {
        animation(Motion.animation(.quick), value: value)
    }

    /// The card is already measured and positioned when its state changes to ready.
    func motionPopoverReady(_ ready: Bool) -> some View {
        scaleEffect(ready || Motion.reduced ? 1 : 0.96, anchor: .leading)
            .opacity(ready ? 1 : 0)
            .animation(Motion.animation(Motion.reduced ? .fade : .quick), value: ready)
    }

    /// Ensures a macOS sheet lands directly at its final frame/opacity in both foreground and
    /// background windows (and under Reduce Motion) without stalling on display-link reveal frames.
    public func motionSheetLanding() -> some View {
        background(SheetLandingView().allowsHitTesting(false).accessibilityHidden(true))
    }

    /// Observes sheets presented on this window so their system reveal animation is disabled
    /// before AppKit begins animating the sheet window.
    public func motionObserveWindowSheets() -> some View {
        background(WindowSheetObserver().allowsHitTesting(false).accessibilityHidden(true))
    }
}

extension Motion {
    /// Policy for macOS sheet presentation: whether AppKit's display-link-driven zoom/blur reveal
    /// must be suppressed so the sheet lands immediately at its final state (R2-04).
    public struct SheetLanding: Equatable, Sendable {
        public let disablesSystemAnimation: Bool
        public let landsImmediately: Bool

        public static func resolve(appActive: Bool, windowVisible: Bool, reduced: Bool) -> Self {
            // AppKit's zoom/blur sheet transition depends on WindowServer display-link frames and
            // can stall in a blurred, scaled starting frame when backgrounded or occluded. Always
            // suppress the system reveal so sheets land cleanly in both foreground and background,
            // and honor Reduce Motion identically.
            _ = (appActive, windowVisible, reduced)
            return Self(disablesSystemAnimation: true, landsImmediately: true)
        }
    }

    @MainActor static func landSheet(_ window: NSWindow) {
        let policy = SheetLanding.resolve(
            appActive: NSApp.isActive,
            windowVisible: window.occlusionState.contains(.visible),
            reduced: reduced
        )
        guard policy.disablesSystemAnimation else { return }
        if window.animationBehavior != .none { window.animationBehavior = .none }
        if !window.animations.isEmpty { window.animations = [:] }
        if policy.landsImmediately {
            NSAnimationContext.beginGrouping()
            NSAnimationContext.current.duration = 0
            NSAnimationContext.current.allowsImplicitAnimation = false
            window.alphaValue = 1
            window.contentView?.layer?.removeAllAnimations()
            window.contentView?.superview?.layer?.removeAllAnimations()
            NSAnimationContext.endGrouping()
            window.displayIfNeeded()
        }
    }
}

private struct SheetLandingView: NSViewRepresentable {
    func makeNSView(context: Context) -> Probe { Probe() }
    func updateNSView(_ view: Probe, context: Context) { view.apply() }

    final class Probe: NSView {
        nonisolated(unsafe) private var observer: (any NSObjectProtocol)?

        deinit {
            if let observer { NotificationCenter.default.removeObserver(observer) }
        }

        override func hitTest(_ point: NSPoint) -> NSView? { nil }

        override func viewWillMove(toWindow newWindow: NSWindow?) {
            super.viewWillMove(toWindow: newWindow)
            if let newWindow { Motion.landSheet(newWindow) }
        }

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            if let observer { NotificationCenter.default.removeObserver(observer); self.observer = nil }
            apply()
            guard let window else { return }
            observer = NotificationCenter.default.addObserver(
                forName: NSWindow.didChangeOcclusionStateNotification, object: window, queue: .main
            ) { [weak self] _ in
                MainActor.assumeIsolated { self?.apply() }
            }
        }

        @MainActor func apply() {
            guard let window else { return }
            Motion.landSheet(window)
        }
    }
}

private struct WindowSheetObserver: NSViewRepresentable {
    func makeNSView(context: Context) -> Probe { Probe() }
    func updateNSView(_ view: Probe, context: Context) {}

    final class Probe: NSView {
        nonisolated(unsafe) private var observers: [any NSObjectProtocol] = []

        deinit {
            observers.forEach(NotificationCenter.default.removeObserver)
        }

        override func hitTest(_ point: NSPoint) -> NSView? { nil }

        override func viewDidMoveToWindow() {
            super.viewDidMoveToWindow()
            observers.forEach(NotificationCenter.default.removeObserver)
            observers.removeAll()
            guard let window else { return }
            let center = NotificationCenter.default
            observers.append(center.addObserver(forName: NSWindow.willBeginSheetNotification, object: window, queue: .main) { [weak window] _ in
                MainActor.assumeIsolated {
                    guard let window else { return }
                    for sheet in window.sheets { Motion.landSheet(sheet) }
                    if let attached = window.attachedSheet { Motion.landSheet(attached) }
                }
            })
        }
    }
}

private struct MotionMatched<ID: Hashable>: ViewModifier {
    let id: ID
    let namespace: Namespace.ID

    @ViewBuilder func body(content: Content) -> some View {
        if Motion.travels {
            content.matchedGeometryEffect(id: id, in: namespace)
        } else {
            content
        }
    }
}

/// 「减少动态效果」: the system's setting, or a unit test's override. It is observable, so a view whose
/// body looked a transition up is drawn again when the setting changes, without a restart. The app
/// offers no switch of its own; the person changes the system setting.
@MainActor @Observable public final class MotionSwitch {
    public static let shared: MotionSwitch = {
        let shared = MotionSwitch(system: NSWorkspace.shared.accessibilityDisplayShouldReduceMotion)
        shared.followSystem()
        return shared
    }()

    /// The system's setting, kept current.
    public private(set) var system: Bool
    /// Set only by unit tests; nil follows the system.
    public var override: Bool?
    public var reduced: Bool { override ?? system }

    @ObservationIgnored private var observer: (any NSObjectProtocol)?

    init(system: Bool) {
        self.system = system
    }

    private func followSystem() {
        observer = NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.accessibilityDisplayOptionsDidChangeNotification, object: nil, queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.system = NSWorkspace.shared.accessibilityDisplayShouldReduceMotion
            }
        }
    }
}
