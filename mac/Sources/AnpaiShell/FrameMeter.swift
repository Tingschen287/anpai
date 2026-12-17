import AppKit
import os
import QuartzCore
import SwiftUI

/// Frame timing for the windowed UI run (audit-2 §1.7). It is on only when the run asks for it:
/// `ANPAI_TEST_MODE=1` and `ANPAI_FRAME_LOG` naming an absolute path, both given by
/// `tests/ui/harness.py`'s `app_env()`. Otherwise no file is made and no display link runs.
/// It has no interface and no accessibility element.
///
/// Frames are taken from the window's display link and grouped into segments. An animation segment
/// lasts while SwiftUI actually runs a curve `Motion` handed out: a frame it runs one in is an animated
/// frame. The segment runs from its first animated frame to its last; a plain frame between two animated
/// ones counts, plain frames after the last don't. It is written once `quietFrames` plain frames and
/// `quiet` seconds have passed. Looking a curve up, a redraw, or words waiting hidden animate nothing. A stream segment lasts while the conversation says a turn is streaming. Each segment
/// is appended as one JSON line when it ends, so a crash keeps the segments before it. Launch empties
/// the file.
/// The pass lines are audit-2 §1.7's: no frame longer than two refresh intervals in an animation,
/// a 95th percentile within 1.25 intervals in a stream.
@MainActor public final class FrameMeter {
    public enum Kind: String, CaseIterable, Sendable { case animation, stream, scroll }

    /// Maximum allowed hitch time ratio (WWDC20 Eliminate Animation Hitches: < 5.0 ms/s).
    public static let maxHitchMsPerSecond = 5.0

    /// The log to write, or nil to stay off. Pure, so a test can feed it a dictionary.
    public nonisolated static func logURL(in environment: [String: String]) -> URL? {
        guard environment["ANPAI_TEST_MODE"] == "1",
              let path = environment["ANPAI_FRAME_LOG"], path.hasPrefix("/") else { return nil }
        return URL(fileURLWithPath: path)
    }

    /// The running meter: nil unless `start` succeeded.
    public private(set) static var shared: FrameMeter?

    /// For unit tests: the meter `Motion` reports to, or none.
    static func install(_ meter: FrameMeter?) {
        shared = meter
    }

    /// Empties the log and keeps the meter for `FrameMeterView`. Nil, and off, when the log can't be written.
    @discardableResult public static func start(writingTo url: URL) -> FrameMeter? {
        guard FileManager.default.createFile(atPath: url.path, contents: nil),
              let handle = try? FileHandle(forWritingTo: url) else { return nil }
        let meter = FrameMeter(origin: CACurrentMediaTime()) { line in
            _ = try? handle.seekToEnd()
            try? handle.write(contentsOf: line)
        }
        shared = meter
        return meter
    }

    /// `animation` as SwiftUI should run it. Unchanged while the meter is off; otherwise wrapped so each
    /// frame SwiftUI runs it beats the meter's pulse.
    static func metered(_ animation: Animation) -> Animation {
        guard let shared else { return animation }
        return Animation(MeteredAnimation(base: animation, pulse: shared.pulse))
    }

    /// The conversation's turn started or stopped streaming.
    public static func stream(_ active: Bool) {
        shared?.stream(active, at: CACurrentMediaTime())
    }

    /// A scroll view entered or left an active scroll phase (interacting, decelerating, animating).
    public static func scroll(_ active: Bool) {
        shared?.scroll(active, at: CACurrentMediaTime())
    }

    /// How long an animation segment waits after its last animated frame before it is written.
    static let quiet = 0.05
    /// How many plain frames an animation segment waits for before it is written.
    static let quietFrames = 2

    /// Beats from frames SwiftUI animated, taken by each `frame(at:refresh:)`.
    let pulse = FramePulse()

    private struct Segment {
        var start: Double
        var end: Double?
        var refresh = 0.0
        var intervals: [Double] = []
        var duringStream = false
        var reducedMotion = false
        /// Animation only: plain frames since the last animated one, counted if another animated frame comes.
        var pending: [Double] = []
        var pendingDuringStream = false
        var lastAnimated = 0.0
        var plainFrames = 0
    }

    private let origin: Double
    private let write: (Data) -> Void
    private var last: Double?
    private var open: [Kind: Segment] = [:]

    init(origin: Double, write: @escaping (Data) -> Void) {
        self.origin = origin
        self.write = write
    }

    func stream(_ active: Bool, at time: Double) {
        setActivity(.stream, active: active, at: time)
    }

    func scroll(_ active: Bool, at time: Double) {
        setActivity(.scroll, active: active, at: time)
    }

    private func setActivity(_ kind: Kind, active: Bool, at time: Double) {
        if active {
            if open[kind] == nil {
                open[kind] = Segment(start: time, reducedMotion: Motion.reduced)
            } else {
                open[kind]?.end = nil
            }
        } else if open[kind] != nil {
            open[kind]?.end = time
        }
    }

    /// A frame was shown at `time`, on a display that refreshes every `refresh` seconds.
    func frame(at time: Double, refresh: Double) {
        let animated = pulse.take()
        if let animated, open[.animation] == nil {
            open[.animation] = Segment(start: animated.first, reducedMotion: Motion.reduced)
        }
        defer { last = time }
        let streaming = open[.stream] != nil
        for kind in Kind.allCases {
            guard var segment = open[kind] else { continue }
            if let last, time > segment.start {
                if kind == .animation {
                    segment.pending.append(time - last)
                    if streaming { segment.pendingDuringStream = true }
                } else {
                    segment.intervals.append(time - last)
                }
                segment.refresh = refresh
            }
            if kind == .animation {
                if animated != nil {
                    // An animated frame: the plain frames since the last one were inside the animation.
                    segment.intervals += segment.pending
                    segment.duringStream = segment.duringStream || segment.pendingDuringStream
                    segment.pending = []
                    segment.pendingDuringStream = false
                    segment.lastAnimated = time
                    segment.plainFrames = 0
                } else {
                    segment.plainFrames += 1
                }
                if segment.plainFrames >= Self.quietFrames, time - segment.lastAnimated >= Self.quiet {
                    // Ends at its last animated frame; the plain frames after it are left out.
                    open[kind] = nil
                    record(kind, segment, at: segment.lastAnimated)
                    continue
                }
            } else if let end = segment.end, time >= end {
                open[kind] = nil
                record(kind, segment, at: time)
                continue
            }
            open[kind] = segment
        }
    }

    private func record(_ kind: Kind, _ segment: Segment, at time: Double) {
        guard !segment.intervals.isEmpty else { return }
        let sorted = segment.intervals.sorted()
        let p95 = sorted[max(0, Int((Double(sorted.count) * 0.95).rounded(.up)) - 1)]
        let longest = sorted[sorted.count - 1]
        let over = sorted.filter { $0 > 2 * segment.refresh }.count
        let hitchSeconds = sorted.reduce(0.0) { $0 + max(0.0, $1 - segment.refresh) }
        let duration = max(segment.refresh, time - segment.start)
        let hitchMsPerS = ((hitchSeconds * 1000 / duration) * 10).rounded() / 10
        let ok: Bool = switch kind {
        case .animation:
            over == 0 && hitchMsPerS < Self.maxHitchMsPerSecond
        case .stream, .scroll:
            p95 <= 1.25 * segment.refresh && over == 0 && hitchMsPerS < Self.maxHitchMsPerSecond
        }
        func ms(_ seconds: Double) -> Double { (seconds * 10_000).rounded() / 10 }
        var line: [String: Any] = [
            "kind": kind.rawValue,
            "start_s": ms(segment.start - origin) / 1000,
            "end_s": ms(time - origin) / 1000,
            "frames": sorted.count,
            "refresh_ms": ms(segment.refresh),
            "max_ms": ms(longest),
            "p95_ms": ms(p95),
            "over_2x": over,
            "hitch_ms_per_s": hitchMsPerS,
            "reduced_motion": segment.reducedMotion,
            "ok": ok,
        ]
        if kind == .animation { line["during_stream"] = segment.duringStream }
        guard var data = try? JSONSerialization.data(withJSONObject: line, options: [.sortedKeys]) else { return }
        data.append(0x0A)
        write(data)
    }
}

/// Frames SwiftUI animated. SwiftUI may run an animation off the main actor, so beats go through a lock;
/// the meter takes them on the main actor, once a frame.
final class FramePulse: Sendable {
    struct Beats: Sendable {
        var first: Double
        var last: Double
    }

    private let beats = OSAllocatedUnfairLock<Beats?>(initialState: nil)

    func beat(at time: Double) {
        beats.withLock { $0 = Beats(first: $0?.first ?? time, last: time) }
    }

    func take() -> Beats? {
        beats.withLock { beats in
            defer { beats = nil }
            return beats
        }
    }
}

/// A curve SwiftUI runs exactly as `base`, beating the pulse each time it does.
private struct MeteredAnimation: CustomAnimation {
    let base: Animation
    let pulse: FramePulse

    func animate<V: VectorArithmetic>(value: V, time: TimeInterval, context: inout AnimationContext<V>) -> V? {
        pulse.beat(at: CACurrentMediaTime())
        return base.animate(value: value, time: time, context: &context)
    }

    func velocity<V: VectorArithmetic>(value: V, time: TimeInterval, context: AnimationContext<V>) -> V? {
        base.velocity(value: value, time: time, context: context)
    }

    func shouldMerge<V: VectorArithmetic>(previous: Animation, value: V, time: TimeInterval,
                                          context: inout AnimationContext<V>) -> Bool {
        base.shouldMerge(previous: previous, value: value, time: time, context: &context)
    }

    static func == (lhs: Self, rhs: Self) -> Bool {
        lhs.base == rhs.base && lhs.pulse === rhs.pulse
    }

    func hash(into hasher: inout Hasher) {
        hasher.combine(ObjectIdentifier(pulse))
    }
}

extension View {
    /// Tells the frame meter while a turn streams. Nothing happens when the meter is off.
    public func measuresStream(_ streaming: Bool) -> some View {
        onAppear { FrameMeter.stream(streaming) }
            .onChange(of: streaming) { _, now in FrameMeter.stream(now) }
            .onDisappear { FrameMeter.stream(false) }
    }

    /// Tells the frame meter while a scroll view is scrolling. Nothing happens when the meter is off.
    public func measuresScroll() -> some View {
        onScrollPhaseChange { _, phase in
            FrameMeter.scroll(phase == .interacting || phase == .decelerating || phase == .animating)
        }
        .onDisappear { FrameMeter.scroll(false) }
    }
}

/// The meter's clock: an invisible view that takes each frame from its window's display link.
public struct FrameMeterView: NSViewRepresentable {
    let meter: FrameMeter

    public init(meter: FrameMeter) {
        self.meter = meter
    }

    public func makeNSView(context: Context) -> NSView { FrameMeterClock(meter: meter) }
    public func updateNSView(_ nsView: NSView, context: Context) {}
}

private final class FrameMeterClock: NSView {
    private let meter: FrameMeter
    private var link: CADisplayLink?

    init(meter: FrameMeter) {
        self.meter = meter
        super.init(frame: .zero)
    }

    required init?(coder: NSCoder) {
        return nil
    }

    override func hitTest(_ point: NSPoint) -> NSView? { nil }

    override func viewDidMoveToWindow() {
        super.viewDidMoveToWindow()
        link?.invalidate()
        link = nil
        guard window != nil else { return }
        let link = displayLink(target: self, selector: #selector(step(_:)))
        link.add(to: .main, forMode: .common)
        self.link = link
    }

    @objc private func step(_ link: CADisplayLink) {
        meter.frame(at: link.timestamp, refresh: link.targetTimestamp - link.timestamp)
    }
}
