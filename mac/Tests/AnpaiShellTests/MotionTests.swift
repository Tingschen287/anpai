import AppKit
import Foundation
import Observation
import QuartzCore
import SwiftUI
import Testing
@testable import AnpaiShell

/// The motion language (plan-part2 §2.2 动0): the table, the switch, the loading slot's rules, the frame
/// meter, the source guard, and what a windowless host does with motion.
@MainActor struct MotionTests {
    private typealias Curve = Motion.Curve
    private static let instant = Curve(shape: .easeOut, duration: 0.05)
    private static let quick = Curve(shape: .snappy, duration: 0.18)
    private static let micro = Curve(shape: .easeOut, duration: 0.12)
    private static let fade = Curve(shape: .easeOut, duration: 0.18)
    private static let standard = Curve(shape: .smooth, duration: 0.24)
    private static let structure = Curve(shape: .smooth, duration: 0.30)

    /// plan-part2 §2.2's table, one row per use: (use, normal, reduced motion).
    private static let table: [(Motion.Use, Motion.Description, Motion.Description)] = [
        (.animation(.instant), .curve(instant), .curve(nil)),
        (.animation(.quick), .curve(quick), .curve(nil)),
        (.animation(.micro), .curve(micro), .curve(micro)),
        (.animation(.fade), .curve(fade), .curve(fade)),
        (.animation(.standard), .curve(standard), .curve(nil)),
        (.animation(.structure), .curve(structure), .curve(nil)),
        (.exit(.instant), .curve(Curve(shape: .easeOut, duration: 0.05 * 0.7)), .curve(nil)),
        (.exit(.quick), .curve(Curve(shape: .snappy, duration: 0.18 * 0.7)), .curve(nil)),
        (.exit(.micro), .curve(Curve(shape: .easeOut, duration: 0.12 * 0.7)), .curve(Curve(shape: .easeOut, duration: 0.12 * 0.7))),
        (.exit(.fade), .curve(Curve(shape: .easeOut, duration: 0.18 * 0.7)), .curve(Curve(shape: .easeOut, duration: 0.18 * 0.7))),
        (.exit(.standard), .curve(Curve(shape: .smooth, duration: 0.24 * 0.7)), .curve(nil)),
        (.exit(.structure), .curve(Curve(shape: .smooth, duration: 0.30 * 0.7)), .curve(nil)),
        (.after(.micro, first: .structure), .curve(Curve(shape: .easeOut, duration: 0.12, delay: 0.30)), .curve(micro)),
        (.after(.structure, first: .micro), .curve(Curve(shape: .smooth, duration: 0.30, delay: 0.12)), .curve(nil)),
        (.scroll, .curve(standard), .curve(nil)),
        (.insert(.quick), .passage(.rise(6)), .passage(.fadeIn(micro))),
        (.insert(.standard), .passage(.rise(6)), .passage(.fadeIn(micro))),
        (.insert(.structure), .passage(.rise(6)), .passage(.fadeIn(micro))),
        (.insert(.micro), .passage(.fade), .passage(.fade)),
        (.appear, .passage(.appear), .passage(.appear)),
        (.banner, .passage(.drop), .passage(.fadeIn(micro))),
        (.directionalBanner(.top), .passage(.edge(.top)), .passage(.fadeIn(micro))),
        (.directionalBanner(.bottom), .passage(.edge(.bottom)), .passage(.fadeIn(micro))),
        (.drawer, .passage(.drawer), .passage(.fadeIn(micro))),
        (.panel(.trailing), .passage(.edge(.trailing)), .passage(.identity)),
        (.popover, .passage(.popover), .passage(.fade)),
        (.fade, .passage(.fade), .passage(.fade)),
        (.still, .passage(.identity), .passage(.identity)),
        (.content(.text), .swap(.opacity), .swap(.opacity)),
        (.content(.number(42)), .swap(.numericText(42)), .swap(.identity)),
        (.content(.symbol), .swap(.symbolReplace), .swap(.identity)),
        (.matched, .matched(true), .matched(false)),
    ]

    @Test func everyUseMapsAsTheTableSaysWithAndWithoutReducedMotion() {
        for (use, normal, reduced) in Self.table {
            #expect(Motion.describe(use, reduced: false) == normal, "\(use)")
            #expect(Motion.describe(use, reduced: true) == reduced, "\(use) 减少动态")
        }
    }

    @Test func noCurveOrWaitIsLongerThanTheStructureTier() {
        var uses: [Motion.Use] = [.scroll]
        for tier in Motion.Tier.allCases {
            uses += [.animation(tier), .exit(tier)]
            uses += Motion.Tier.allCases.map { .after(tier, first: $0) }
        }
        for use in uses {
            for reduced in [false, true] {
                guard case .curve(let curve) = Motion.describe(use, reduced: reduced), let curve else { continue }
                #expect(curve.duration > 0 && curve.duration <= Self.structure.duration, "\(use)")
                #expect(curve.delay >= 0 && curve.delay <= Self.structure.duration, "\(use)")
                if reduced { #expect(curve.delay == 0, "减少动态时不等：\(use)") }
            }
        }
    }

    @Test func curvesTranslateToTheirAnimations() {
        #expect(Self.quick.animation == .snappy(duration: 0.18))
        #expect(Self.micro.animation == .easeOut(duration: 0.12))
        #expect(Self.standard.animation == .smooth(duration: 0.24))
        #expect(Curve(shape: .easeOut, duration: 0.12, delay: 0.30).animation == .easeOut(duration: 0.12).delay(0.30))
    }

    /// Views read the switch; flipping it changes what they get. Set and restored without suspending.
    @Test func lookupsFollowTheSwitch() {
        let shared = MotionSwitch.shared
        let before = shared.override
        defer { shared.override = before }
        shared.override = false
        #expect(!Motion.reduced)
        #expect(Motion.animation(.standard) == .smooth(duration: 0.24))
        #expect(Motion.scroll == .smooth(duration: 0.24))
        #expect(Motion.travels)
        #expect(Motion.panelChange(opening: true) == Motion.animation(.structure))
        #expect(Motion.panelChange(opening: false) == Motion.exit(.structure))
        #expect(Motion.quotaCardChange(open: false) == Motion.exit(.quick))
        shared.override = true
        #expect(Motion.reduced)
        #expect(Motion.animation(.standard) == nil)
        #expect(Motion.animation(.structure) == nil)
        #expect(Motion.scroll == nil)
        #expect(Motion.animation(.micro) == .easeOut(duration: 0.12))
        #expect(Motion.animation(.micro, after: .structure) == .easeOut(duration: 0.12))
        #expect(!Motion.travels)
        #expect(Motion.panelChange(opening: true) == nil)
        #expect(Motion.panelChange(opening: false) == nil)
        #expect(Motion.quotaCardChange(open: false) == Motion.exit(.fade))
    }

    /// A body that read the switch is drawn again when it changes (plan §2.2: no restart).
    @Test func aViewThatReadTheSwitchRedrawsWhenItChanges() throws {
        let local = MotionSwitch(system: false)
        let host = host(SwitchProbe(local: local))
        #expect(text(host, "switch-probe") == "full")
        local.override = true
        settle(host)
        #expect(text(host, "switch-probe") == "reduced")
        local.override = nil
        settle(host)
        #expect(text(host, "switch-probe") == "full")
    }

    // MARK: Frame meter

    @Test func theFrameMeterIsOnOnlyInTestModeWithAnAbsoluteLog() {
        let log = "/private/tmp/anpai-frames.jsonl"
        #expect(FrameMeter.logURL(in: ["ANPAI_TEST_MODE": "1", "ANPAI_FRAME_LOG": log]) == URL(fileURLWithPath: log))
        #expect(FrameMeter.logURL(in: ["ANPAI_TEST_MODE": "1"]) == nil)
        #expect(FrameMeter.logURL(in: ["ANPAI_FRAME_LOG": log]) == nil)
        #expect(FrameMeter.logURL(in: ["ANPAI_TEST_MODE": "0", "ANPAI_FRAME_LOG": log]) == nil)
        #expect(FrameMeter.logURL(in: ["ANPAI_TEST_MODE": "1", "ANPAI_FRAME_LOG": "results/LAST-FRAMES.jsonl"]) == nil)
        #expect(FrameMeter.logURL(in: ["ANPAI_TEST_MODE": "1", "ANPAI_FRAME_LOG": ""]) == nil)
        // The unit tests' own flag never turns it on.
        #expect(FrameMeter.logURL(in: ["ANPAI_UITEST": "1", "ANPAI_FRAME_LOG": log]) == nil)
        #expect(FrameMeter.logURL(in: ["ANPAI_UITEST": "1", "ANPAI_PACKAGE_TEST_MODE": "1", "ANPAI_FRAME_LOG": log]) == nil)
    }

    @Test func theFrameMeterWritesOneLinePerSegmentWithItsPassLine() throws {
        var lines: [[String: Any]] = []
        let meter = FrameMeter(origin: 100) { data in
            let text = String(decoding: data, as: UTF8.self)
            #expect(text.hasSuffix("\n") && !text.dropLast().contains("\n"))
            if let line = try? JSONSerialization.jsonObject(with: data) as? [String: Any] { lines.append(line) }
        }
        let refresh = 1.0 / 60
        // 60 frames a second from 100s to 103.2s, but nothing shown for two frames after 101.2s.
        var times: [Double] = []
        for step in 0...192 {
            let time = 100 + Double(step) * refresh
            if time > 101.2, time <= 101.2 + 2 * refresh { continue }
            times.append(time)
        }
        // Frames SwiftUI animated: an animation; another with that long frame in it; one inside a stream.
        let animated: [ClosedRange<Double>] = [100.5...100.74, 101.05...101.29, 102.4...102.52]
        var marks: [(Double, () -> Void)] = [
            (102.0, { meter.stream(true, at: 102.0) }),
            (103.0, { meter.stream(false, at: 103.0) }),
        ]
        for time in times {
            while let (when, mark) = marks.first, when <= time { mark(); marks.removeFirst() }
            if animated.contains(where: { $0.contains(time) }) { meter.pulse.beat(at: time) }
            meter.frame(at: time, refresh: refresh)
        }

        #expect(lines.count == 4)
        let kinds = lines.map { $0["kind"] as? String }
        #expect(kinds == ["animation", "animation", "animation", "stream"])
        #expect(lines[0]["ok"] as? Bool == true && lines[0]["over_2x"] as? Int == 0)
        #expect(lines[1]["ok"] as? Bool == false && lines[1]["over_2x"] as? Int == 1)
        #expect(lines[2]["during_stream"] as? Bool == true && lines[0]["during_stream"] as? Bool == false)
        #expect(lines[3]["ok"] as? Bool == true && lines[3]["during_stream"] == nil)
        #expect((lines[3]["frames"] as? Int ?? 0) >= 59)
        #expect(lines[0]["start_s"] as? Double == 0.5)
        for line in lines {
            #expect(Set(line.keys).isSuperset(of: ["kind", "start_s", "end_s", "frames", "refresh_ms",
                                                   "max_ms", "p95_ms", "over_2x", "hitch_ms_per_s",
                                                   "reduced_motion", "ok"]))
            #expect(line["refresh_ms"] as? Double == 16.7)
            #expect(line["reduced_motion"] as? Bool == false)
        }
        #expect(lines[0]["hitch_ms_per_s"] as? Double == 0)
        #expect((lines[1]["hitch_ms_per_s"] as? Double ?? 0) >= FrameMeter.maxHitchMsPerSecond)
    }

    @Test func theFrameMeterTracksScrollHitchRatioAndReducedMotion() {
        let shared = MotionSwitch.shared
        let before = shared.override
        defer { shared.override = before }
        shared.override = false

        var lines: [[String: Any]] = []
        let meter = FrameMeter(origin: 10) { data in
            if let line = try? JSONSerialization.jsonObject(with: data) as? [String: Any] { lines.append(line) }
        }
        let refresh = 1.0 / 120.0
        meter.scroll(true, at: 10.0)
        for step in 0...60 {
            meter.frame(at: 10.0 + Double(step) * refresh, refresh: refresh)
        }
        meter.scroll(false, at: 10.5)
        meter.frame(at: 10.5 + refresh, refresh: refresh)

        // Second scroll segment with a 3x hitch and reduced motion enabled.
        shared.override = true
        meter.frame(at: 11.0, refresh: refresh)
        meter.scroll(true, at: 11.0)
        var t = 11.0
        for step in 0..<40 {
            t += step == 20 ? 3 * refresh : refresh
            meter.frame(at: t, refresh: refresh)
        }
        meter.scroll(false, at: t)
        meter.frame(at: t + refresh, refresh: refresh)

        #expect(lines.count == 2)
        #expect(lines[0]["kind"] as? String == "scroll")
        #expect(lines[0]["ok"] as? Bool == true)
        #expect(lines[0]["over_2x"] as? Int == 0)
        #expect(lines[0]["hitch_ms_per_s"] as? Double == 0)
        #expect(lines[0]["reduced_motion"] as? Bool == false)
        #expect(lines[0]["refresh_ms"] as? Double == 8.3)

        #expect(lines[1]["kind"] as? String == "scroll")
        #expect(lines[1]["ok"] as? Bool == false)
        #expect(lines[1]["over_2x"] as? Int == 1)
        #expect((lines[1]["hitch_ms_per_s"] as? Double ?? 0) >= FrameMeter.maxHitchMsPerSecond)
        #expect(lines[1]["reduced_motion"] as? Bool == true)
    }

    /// R2-04: Sheets always suppress AppKit's display-link zoom/blur reveal and land directly at
    /// their final state, regardless of foreground/background or Reduce Motion.
    @Test func sheetLandingPolicyAndWindowConfigurationLandImmediately() {
        for active in [false, true] {
            for visible in [false, true] {
                for reduced in [false, true] {
                    let policy = Motion.SheetLanding.resolve(appActive: active, windowVisible: visible, reduced: reduced)
                    #expect(policy.disablesSystemAnimation)
                    #expect(policy.landsImmediately)
                }
            }
        }
        // Offscreen NSWindow (never ordered front or shown on screen).
        let window = NSWindow(contentRect: NSRect(x: 0, y: 0, width: 580, height: 480),
                              styleMask: [.titled], backing: .buffered, defer: true)
        window.animationBehavior = .alertPanel
        window.alphaValue = 0.25
        Motion.landSheet(window)
        #expect(window.animationBehavior == .none)
        #expect(window.animations.isEmpty)
        #expect(window.alphaValue == 1)
    }

    @Test func aStoppedMeterWritesNothingAndAnUnwritableLogLeavesItOff() {
        #expect(FrameMeter.start(writingTo: URL(fileURLWithPath: "/nonexistent-anpai-dir/frames.jsonl")) == nil)
        var written = 0
        let meter = FrameMeter(origin: 0) { _ in written += 1 }
        for step in 0..<30 { meter.frame(at: Double(step) / 60, refresh: 1.0 / 60) }
        #expect(written == 0)
    }

    /// A segment lasts while SwiftUI runs a curve: from its first animated frame to its last.
    @Test func anAnimationSegmentLastsWhileSwiftUIRunsTheCurve() {
        var lines: [[String: Any]] = []
        let meter = FrameMeter(origin: 0) { data in
            if let line = try? JSONSerialization.jsonObject(with: data) as? [String: Any] { lines.append(line) }
        }
        let refresh = 1.0 / 60
        for step in 0..<120 {
            let time = Double(step) * refresh
            if (30..<45).contains(step) { meter.pulse.beat(at: time) }
            meter.frame(at: time, refresh: refresh)
        }
        #expect(lines.count == 1)
        #expect(lines.first?["start_s"] as? Double == 0.5)
        let end = lines.first?["end_s"] as? Double ?? 0
        #expect(end == 0.7333, "the last animated frame is 0.7333s")
    }

    /// The second review's replay at 60 Hz: the last animated frame is 1.200s, then plain frames at 1.2167s
    /// and 1.2667s. The segment ends at 1.200s; the 50ms plain gap after it is not counted.
    @Test func anAnimationSegmentEndsAtItsLastAnimatedFrame() {
        var lines: [[String: Any]] = []
        let meter = FrameMeter(origin: 0) { data in
            if let line = try? JSONSerialization.jsonObject(with: data) as? [String: Any] { lines.append(line) }
        }
        let refresh = 1.0 / 60
        for step in 60...72 {
            let time = Double(step) * refresh
            meter.pulse.beat(at: time)
            meter.frame(at: time, refresh: refresh)
        }
        meter.frame(at: 1.2167, refresh: refresh)
        meter.frame(at: 1.2667, refresh: refresh)
        #expect(lines.count == 1)
        #expect(lines.first?["end_s"] as? Double == 1.2)
        #expect(lines.first?["over_2x"] as? Int == 0)
        #expect(lines.first?["ok"] as? Bool == true)
        #expect(lines.first?["frames"] as? Int == 12)
    }

    /// A long plain frame between two animated ones is inside the animation, so it counts.
    @Test func aLongFrameBetweenAnimatedFramesStillCounts() {
        var lines: [[String: Any]] = []
        let meter = FrameMeter(origin: 0) { data in
            if let line = try? JSONSerialization.jsonObject(with: data) as? [String: Any] { lines.append(line) }
        }
        let refresh = 1.0 / 60
        for step in 60...66 {
            let time = Double(step) * refresh
            meter.pulse.beat(at: time)
            meter.frame(at: time, refresh: refresh)
        }
        meter.frame(at: 1.15, refresh: refresh)
        for time in [1.1667, 1.1833] {
            meter.pulse.beat(at: time)
            meter.frame(at: time, refresh: refresh)
        }
        for time in [1.2, 1.2167, 1.2333, 1.25, 1.2667] { meter.frame(at: time, refresh: refresh) }
        #expect(lines.count == 1)
        #expect(lines.first?["end_s"] as? Double == 1.1833)
        #expect(lines.first?["over_2x"] as? Int == 1)
        #expect(lines.first?["ok"] as? Bool == false)
    }

    /// With the meter on, `Motion` hands out curves wrapped for it; with it off, the curves themselves.
    @Test func curvesAreWrappedOnlyWhileTheMeterIsOn() {
        let shared = MotionSwitch.shared
        let before = shared.override
        defer { shared.override = before }
        shared.override = false
        #expect(Motion.animation(.micro) == .easeOut(duration: 0.12))
        FrameMeter.install(FrameMeter(origin: 0) { _ in })
        defer { FrameMeter.install(nil) }
        #expect(Motion.animation(.micro) != nil)
        #expect(Motion.animation(.micro) != .easeOut(duration: 0.12))
        shared.override = true
        #expect(Motion.animation(.standard) == nil)
    }

    /// Every body looks its curves up; that is not an animation. With the meter on, lookups between
    /// frames neither open an animation segment nor keep one open (first review, 动0).
    @Test func lookingCurvesUpOpensNoAnimationSegment() {
        var written = 0
        let meter = FrameMeter(origin: 0) { _ in written += 1 }
        FrameMeter.install(meter)
        defer { FrameMeter.install(nil) }
        let start = CACurrentMediaTime()
        for step in 0..<90 {
            _ = Motion.animation(.micro)
            _ = Motion.animation(.standard, after: .micro)
            _ = Motion.exit(.fade)
            _ = Motion.scroll
            _ = Motion.insert(.standard)
            meter.frame(at: start + Double(step) / 60, refresh: 1.0 / 60)
        }
        #expect(written == 0)
    }

    /// Loading words waiting hidden are drawn, but nothing animates: no animation segment (first review).
    @Test func hiddenLoadingWordsOpenNoAnimationSegment() {
        var written = 0
        let meter = FrameMeter(origin: 0) { _ in written += 1 }
        FrameMeter.install(meter)
        defer { FrameMeter.install(nil) }
        // Laid out without turning the run loop, so no other test runs while this meter is installed.
        let host = host(LoadingSlot(reading: true) { Text("正在读取…").accessibilityIdentifier("hidden-words") })
        #expect(host.fittingSize.height > 0, "the words' place is drawn")
        let start = CACurrentMediaTime()
        for step in 0..<60 { meter.frame(at: start + Double(step) / 60, refresh: 1.0 / 60) }
        #expect(written == 0)
    }

    // MARK: Loading slot

    private typealias Rule = LoadingSlotRule
    private let t0 = ContinuousClock.now
    private func at(_ milliseconds: Int) -> ContinuousClock.Instant { t0 + .milliseconds(milliseconds) }

    @Test func aReadWaits300msThenStaysAtLeast400ms() {
        var rule = Rule(.reading, input: true, at: at(0))
        #expect(rule.phase(true, at: at(0)) == .waiting)
        #expect(rule.phase(true, at: at(299)) == .waiting)
        #expect(rule.wake(true) == at(300))
        rule.tick(true, at: at(300))
        #expect(rule.phase(true, at: at(300)) == .shown)
        #expect(rule.wake(true) == nil)
        rule.note(false, at: at(350))
        #expect(rule.phase(false, at: at(350)) == .shown)
        #expect(rule.phase(false, at: at(699)) == .shown)
        #expect(rule.wake(false) == at(700))
        rule.tick(false, at: at(700))
        #expect(rule.phase(false, at: at(700)) == .content)
        #expect(rule.wake(false) == nil)
    }

    @Test func aQuickReadNeverShowsTheWords() {
        var rule = Rule(.reading, input: true, at: at(0))
        rule.note(false, at: at(120))
        #expect(rule.phase(false, at: at(120)) == .content)
        #expect(rule.wake(false) == nil)
        rule.tick(false, at: at(400))
        #expect(rule.phase(false, at: at(400)) == .content)
    }

    @Test func wordsShownLongEnoughLeaveAtOnceAndComingBackDoesNotRestartTheHold() {
        var rule = Rule(.reading, input: true, at: at(0))
        rule.tick(true, at: at(300))
        rule.note(false, at: at(500))
        rule.note(true, at: at(600))
        #expect(rule.phase(true, at: at(600)) == .shown)
        rule.note(false, at: at(1_000))
        #expect(rule.phase(false, at: at(1_000)) == .content)
        #expect(rule.wake(false) == nil)
    }

    /// A redraw past the 300ms, before the timer fires, draws the words; then the read ends at once.
    /// The words still stay 400ms from when they were drawn (first review, 动0).
    @Test func wordsARedrawBringsUpStillStay400ms() {
        var rule = Rule(.reading, input: true, at: at(0))
        rule.note(true, at: at(310))
        #expect(rule.phase(true, at: at(310)) == .shown)
        rule.note(false, at: at(320))
        #expect(rule.phase(false, at: at(320)) == .shown)
        #expect(rule.phase(false, at: at(709)) == .shown)
        #expect(rule.wake(false) == at(710))
        rule.tick(false, at: at(710))
        #expect(rule.phase(false, at: at(710)) == .content)
    }

    @Test func aWaitedFlagShowsAtOnceOnTheFirstPassAndHolds400ms() {
        var rule = Rule(.waited, input: true, at: at(0))
        #expect(rule.phase(true, at: at(0)) == .shown)
        rule.note(false, at: at(100))
        #expect(rule.phase(false, at: at(399)) == .shown)
        rule.tick(false, at: at(400))
        #expect(rule.phase(false, at: at(400)) == .content)
        var long = Rule(.waited, input: true, at: at(0))
        long.note(false, at: at(2_000))
        #expect(long.phase(false, at: at(2_000)) == .content)
    }

    /// A waited flag that turns true while the slot is there: one empty pass, then the words fade in.
    @Test func aWaitedFlagTurningTrueComesUpWhenItsPlaceAppears() {
        var rule = Rule(.waited, input: false, at: at(0))
        #expect(rule.phase(false, at: at(0)) == .content)
        rule.note(true, at: at(50))
        #expect(rule.phase(true, at: at(50)) == .waiting)
        #expect(rule.wake(true) == nil)
        let arrived = rule.arrive(at: at(51))
        #expect(arrived)
        #expect(rule.phase(true, at: at(51)) == .shown)
        let again = rule.arrive(at: at(52))
        #expect(!again)
        var reading = Rule(.reading, input: true, at: at(0))
        let early = reading.arrive(at: at(1))
        #expect(!early)
        #expect(reading.phase(true, at: at(1)) == .waiting)
    }

    /// WorkCardNoteTests reads a host laid out once: a waited flag that is already true is fully there.
    @Test func aFreshSlotDrawsItsFirstPassWithoutWaiting() {
        let shown = host(slot(waited: true))
        #expect(text(shown, "slot-label") == "正在读取…")
        #expect(text(shown, "slot-content") == nil)
        let content = host(slot(waited: false))
        #expect(text(content, "slot-label") == nil)
        #expect(text(content, "slot-content") == "内容")
        let reading = host(slot(reading: true))
        #expect(text(reading, "slot-label") == nil)
        #expect(text(reading, "slot-content") == nil)
        let read = host(slot(reading: false))
        #expect(text(read, "slot-content") == "内容")
    }

    /// The slot notes its input in its body, so one whose content is empty still sees a flag turn true.
    @Test func aSlotWithEmptyContentStillSeesItsFlagTurnTrue() {
        let flag = SlotFlag()
        let host = host(SlotHost(flag: flag))
        #expect(text(host, "slot-label") == nil)
        flag.on = true
        settle(host)
        #expect(text(host, "slot-label") == "正在读取…")
    }

    private func slot(waited: Bool) -> some View {
        LoadingSlot(waited: waited) {
            Text("正在读取…").accessibilityIdentifier("slot-label")
        } content: {
            Text("内容").accessibilityIdentifier("slot-content")
        }
    }

    private func slot(reading: Bool) -> some View {
        LoadingSlot(reading: reading) {
            Text("正在读取…").accessibilityIdentifier("slot-label")
        } content: {
            Text("内容").accessibilityIdentifier("slot-content")
        }
    }

    // MARK: Button styles

    /// Hover and press change only the fill: a row or a text button takes the same space as before.
    @Test func rowAndTextButtonStylesKeepTheirSize() {
        func size<V: View>(_ view: V) -> NSSize { NSHostingView(rootView: view).fittingSize }
        #expect(size(Button {} label: { RowProbe() }.buttonStyle(RowButtonStyle()))
                == size(Button {} label: { RowProbe() }.buttonStyle(.plain)))
        #expect(size(Button("重新读取") {}.buttonStyle(TextButtonStyle())) == size(Button("重新读取") {}.buttonStyle(.plain)))
    }

    // MARK: Source guard

    @Test func viewsTakeEveryCurveTransitionAndSwitchFromMotion() throws {
        var found: [String] = []
        for file in try swiftSources() where file.lastPathComponent != "Motion.swift" {
            let source = try String(contentsOf: file, encoding: .utf8)
            found += try MotionSourceGuard.violations(in: source).map { "\(file.lastPathComponent): \($0)" }
        }
        #expect(found.isEmpty, "\(found.joined(separator: "\n"))")
    }

    /// Each rule catches its own sample; the line this batch replaced is caught.
    @Test func theSourceGuardCatchesWhatItForbids() throws {
        for rule in MotionSourceGuard.rules {
            let code = ViewSourceGuard.code(rule.sample)
            let own = try NSRegularExpression(pattern: rule.pattern).firstMatch(in: code, range: NSRange(code.startIndex..., in: code))
            #expect(own != nil, "\(rule.pattern) 没拦住：\(rule.sample)")
            #expect(try MotionSourceGuard.violations(in: rule.sample).contains { $0.hasSuffix("— \(rule.why)") })
        }
        let samples = [
            ".animation(.easeOut(duration: 0.12), value: lit)",
            "withAnimation { open = true }",
            "withAnimation(nil) { open = true }",
            ".animation(Motion.animation(.micro))",
            ".transition(.opacity)",
            ".contentTransition(.opacity)",
            "LoadingSlot(reading: model.listShowsProgress) { Text(\"x\") }",
            "LoadingSlot(reading:\n    model.timelineReading == .reading) { Text(\"x\") }",
            "LoadingSlot(owner: session.id, reading: model.listShowsProgress) { Text(\"x\") }",
            // Motion's value, then changed (first review): a fallback curve, an extra transition.
            "withAnimation(Motion.animation(.standard) ?? .default) { open = true }",
            ".animation(Motion.animation(.micro) ?? .default, value: lit)",
            ".transition(Motion.appear.combined(with: .scale))",
            ".transition(Motion.fade.animation(nil))",
            ".contentTransition(Motion.content(.text) == .identity ? .opacity : .identity)",
        ]
        for sample in samples {
            #expect(try !MotionSourceGuard.violations(in: sample).isEmpty, "没拦住：\(sample)")
        }
        let allowed = """
            .animation(Motion.animation(.micro), value: lit)
            withAnimation(Motion.animation(.standard)) { open = true }
            .transition(Motion.insert(.standard))
            .contentTransition(Motion.content(.number(Double(count))))
            Motion.withoutAnimation { history = rows }
            LoadingSlot(reading: graph.reading == .projects) { Text("x") }
            LoadingSlot(waited: model.listShowsProgress) { Text("x") }
            .animation(Motion.animation /* 注释 */ (.micro), value: lit)
            withAnimation(Motion.animation /* 注释 */ (.standard)) { open = true }
            // withAnimation(.spring) in a comment is only a word.
            Text("withAnimation(.spring) in a string")
            """
        #expect(try MotionSourceGuard.violations(in: allowed).isEmpty)
    }

    @Test func theSourceGuardAllowsWhitespaceBeforeTheReadingColon() throws {
        let source = "LoadingSlot(owner: session.id, reading : model.listShowsProgress) { Text(\"x\") }"
        let count = try MotionSourceGuard.violations(in: source).count
        #expect(count == 1)
    }

    // MARK: What a windowless host does (plan §2.2's probes; checked after one run-loop turn)

    /// A view that leaves is out of the accessibility tree at once, whatever its transition or curve:
    /// a windowless host never keeps a leaving view for its animation.
    @Test func windowlessRemovalLeavesTheTreeAtOnce() {
        let transitions: [(String, AnyTransition)] = [
            ("opacity", .opacity), ("identity", .identity), ("Motion.appear", Motion.appear),
            ("Motion.insert", Motion.insert(.standard)), ("Motion.banner", Motion.banner), ("Motion.fade", Motion.fade),
            ("top banner", Motion.banner(.top)), ("bottom banner", Motion.banner(.bottom)),
            ("drawer", Motion.drawer), ("panel", Motion.panel(.trailing)), ("popover", Motion.popover),
            ("opacity on its own curve", AnyTransition.opacity.animation(.linear(duration: 2))),
        ]
        for (name, transition) in transitions {
            let state = ProbeState(shown: true)
            let host = host(Probe(state: state) { shown, _ in
                if shown { Text(verbatim: "leaving").accessibilityIdentifier("probe-leaving").transition(transition) }
            })
            #expect(text(host, "probe-leaving") == "leaving")
            withAnimation(.linear(duration: 2)) { state.shown = false }
            settle(host)
            #expect(text(host, "probe-leaving") == nil, "\(name) 淡出中仍在辅助功能树里")
        }
    }

    /// A view that arrives is in the tree after one turn, even mid fade-in; only a view whose opacity is
    /// exactly 0 is hidden from accessibility.
    @Test func windowlessInsertionIsReadableAndOnlyZeroOpacityHides() {
        let state = ProbeState(shown: false)
        let host = host(Probe(state: state) { shown, _ in
            if shown { Text(verbatim: "arriving").accessibilityIdentifier("probe-arriving").transition(.opacity) }
        })
        withAnimation(.linear(duration: 2)) { state.shown = true }
        settle(host)
        #expect(text(host, "probe-arriving") == "arriving")
        let clear = self.host(Text(verbatim: "a").opacity(0).accessibilityIdentifier("probe-clear"))
        #expect(text(clear, "probe-clear") == nil)
        let faint = self.host(Text(verbatim: "a").opacity(0.001).accessibilityIdentifier("probe-faint"))
        #expect(text(faint, "probe-faint") == "a")
    }

    /// A windowless host does not run animations: an animated change lands at its end at the next update.
    /// The control (the same change without animation) reads the same.
    @Test func windowlessAnimationsLandAtTheirEnd() {
        for animated in [false, true] {
            let state = ProbeState(shown: true)
            let log = WidthLog()
            let host = host(Probe(state: state) { _, progress in
                Color.clear.frame(width: 10 + 90 * progress, height: 10)
                    .background(GeometryReader { geometry in
                        let _ = log.widths.append(geometry.size.width)
                        Color.clear
                    })
            })
            settle(host)
            #expect(log.widths.last == 10)
            if animated { withAnimation(.linear(duration: 1)) { state.progress = 1 } } else { state.progress = 1 }
            settle(host)
            settle(host, 0.3)
            #expect(log.widths.last == 100)
            #expect(!log.widths.contains { $0 > 10 && $0 < 100 }, "animated: \(animated) \(log.widths)")
        }
    }

    /// While a synchronous test holds the main actor, `.onAppear` and `.onChange` run but `.task` does not:
    /// a timer in `.task` cannot be tested through a windowless host this way.
    @Test func windowlessTasksWaitForTheMainActor() {
        let state = ProbeState(shown: false)
        let log = EventLog()
        let host = host(Probe(state: state) { shown, _ in
            Text(verbatim: shown ? "on" : "off")
                .onAppear { log.events.append("appear") }
                .onChange(of: shown) { _, _ in log.events.append("change") }
                .task(id: shown) { log.events.append("task") }
        })
        settle(host)
        state.shown = true
        settle(host, 0.2)
        #expect(log.events == ["appear", "change"])
    }

    /// The model and thinking-level layers take their transitions and curves from the table like every
    /// other view, and with reduced motion the layer only fades.
    @Test func thePickerLayersTakeTheirMotionFromTheTable() throws {
        let sources = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources/AnpaiShell")
        let editor = try String(contentsOf: sources.appendingPathComponent("BotEditor.swift"), encoding: .utf8)
        #expect(editor.contains(".transition(Motion.popover)"))
        #expect(editor.contains(".animation(Motion.animation(.micro), value: shown)"))
        #expect(try MotionSourceGuard.violations(in: editor).isEmpty)
        #expect(Motion.describe(.popover, reduced: true) == .passage(.fade))
    }

    // MARK: Helpers

    private func host<V: View>(_ view: V) -> NSHostingView<V> {
        NSApplication.shared.setValue(true, forKey: "accessibilityEnhancedUserInterface")
        let host = NSHostingView(rootView: view)
        host.frame = NSRect(x: 0, y: 0, width: 400, height: 300)
        host.layoutSubtreeIfNeeded()
        return host
    }

    private func settle(_ host: NSView, _ seconds: Double = 0.04) {
        host.layoutSubtreeIfNeeded()
        RunLoop.current.run(until: Date(timeIntervalSinceNow: seconds))
        host.layoutSubtreeIfNeeded()
    }

    /// The text of the element with this identifier, or nil when it is not in the tree.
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

    private func swiftSources() throws -> [URL] {
        let sources = URL(fileURLWithPath: #filePath).deletingLastPathComponent().deletingLastPathComponent()
            .deletingLastPathComponent().appendingPathComponent("Sources")
        let walker = try #require(FileManager.default.enumerator(at: sources, includingPropertiesForKeys: nil))
        var files: [URL] = []
        while let file = walker.nextObject() as? URL {
            if file.pathExtension == "swift" { files.append(file) }
        }
        #expect(files.count > 40)
        return files
    }
}

/// The rules every view source keeps (plan-part2 §2.2): curves, transitions, content transitions,
/// geometry tricks, transactions and the reduced-motion setting are `Motion`'s alone.
enum MotionSourceGuard {
    struct Rule {
        let pattern: String
        let sample: String
        let why: String
    }

    static let rules: [Rule] = [
        Rule(pattern: #"\.spring\b"#, sample: "withAnimation(.spring) {}", why: "writes its own curve"),
        Rule(pattern: #"\.smooth\b"#, sample: ".smooth(duration: 0.2)", why: "writes its own curve"),
        Rule(pattern: #"\.snappy\b"#, sample: ".snappy", why: "writes its own curve"),
        Rule(pattern: #"\.bouncy\b"#, sample: ".bouncy", why: "writes its own curve"),
        Rule(pattern: #"\.easeIn\w*"#, sample: ".easeInOut(duration: 0.2)", why: "writes its own curve"),
        Rule(pattern: #"\.easeOut\b"#, sample: ".easeOut(duration: 0.12)", why: "writes its own curve"),
        Rule(pattern: #"\.linear\b"#, sample: ".linear(duration: 1)", why: "writes its own curve"),
        Rule(pattern: #"\.interpolatingSpring\b"#, sample: ".interpolatingSpring(stiffness: 1, damping: 1)", why: "writes its own curve"),
        Rule(pattern: #"\.interactiveSpring\b"#, sample: ".interactiveSpring()", why: "writes its own curve"),
        Rule(pattern: #"\.timingCurve\b"#, sample: ".timingCurve(0, 0, 1, 1)", why: "writes its own curve"),
        Rule(pattern: #"\.delay\s*\("#, sample: "curve.delay(0.1)", why: "times its own curve"),
        Rule(pattern: #"\.speed\s*\("#, sample: "curve.speed(2)", why: "times its own curve"),
        Rule(pattern: #"\.repeatCount\s*\("#, sample: "curve.repeatCount(3)", why: "repeats a curve"),
        Rule(pattern: #"\brepeatForever\b"#, sample: "curve.repeatForever()", why: "repeats a curve"),
        Rule(pattern: #"\b(phaseAnimator|keyframeAnimator|PhaseAnimator|KeyframeAnimator)\b"#,
             sample: ".phaseAnimator([0, 1]) { view, _ in view }", why: "animates by itself"),
        Rule(pattern: #"\bAnyTransition\b"#, sample: "AnyTransition.opacity", why: "writes its own transition"),
        Rule(pattern: #"\.asymmetric\s*\("#, sample: ".asymmetric(insertion: .opacity, removal: .identity)", why: "writes its own transition"),
        Rule(pattern: #"\.move\s*\(\s*edge"#, sample: ".move(edge: .top)", why: "writes its own transition"),
        Rule(pattern: #"\.push\s*\(\s*from"#, sample: ".push(from: .top)", why: "writes its own transition"),
        Rule(pattern: #"\.slide\b"#, sample: ".slide", why: "writes its own transition"),
        Rule(pattern: #"\.blurReplace\b"#, sample: ".blurReplace", why: "writes its own transition"),
        Rule(pattern: #"\bmatchedGeometryEffect\b"#, sample: ".matchedGeometryEffect(id: 1, in: space)", why: "moves a view itself"),
        Rule(pattern: #"\bnumericText\b"#, sample: ".numericText(value: 1)", why: "rolls a number itself"),
        Rule(pattern: #"\bsymbolEffect\b"#, sample: ".symbolEffect(.bounce)", why: "animates a symbol itself"),
        Rule(pattern: #"\.scaleEffect\s*\("#, sample: ".scaleEffect(0.97)", why: "scales a view"),
        Rule(pattern: #"\.rotationEffect\s*\("#, sample: ".rotationEffect(.degrees(90))", why: "turns a view"),
        Rule(pattern: #"\bwithTransaction\s*\("#, sample: "withTransaction(transaction) {}", why: "sets its own transaction"),
        Rule(pattern: #"\bTransaction\s*\("#, sample: "Transaction(animation: nil)", why: "sets its own transaction"),
        Rule(pattern: #"\.transaction\s*[({]"#, sample: ".transaction { $0.animation = nil }", why: "sets its own transaction"),
        Rule(pattern: #"\baccessibilityReduceMotion\b"#, sample: "@Environment(\\.accessibilityReduceMotion) var reduce",
             why: "reads reduced motion itself"),
        Rule(pattern: #"\baccessibilityDisplayShouldReduceMotion\b"#,
             sample: "NSWorkspace.shared.accessibilityDisplayShouldReduceMotion", why: "reads reduced motion itself"),
        Rule(pattern: #"\bwithAnimation\s*\{"#, sample: "withAnimation { open = true }", why: "animates with the default curve"),
    ]

    /// Calls whose first argument has to be one of `Motion`'s values.
    private static let calls = [#"\bwithAnimation\s*\("#, #"(?<!Motion)\.animation\s*\("#, #"\.transition\s*\("#,
                                #"\.contentTransition\s*\("#]

    /// Read states only through the flags that have not waited already.
    private static let waitedFlags = #"\b(listShowsProgress|detailShowsProgress|showsLoadingIndicator|timelineReading)\b"#

    /// What `source` breaks, one `"text — why"` line each, comments and string literals left out.
    static func violations(in source: String) throws -> [String] {
        let text = ViewSourceGuard.code(source)
        var found: [String] = []
        func matches(_ pattern: String) throws -> [NSRange] {
            try NSRegularExpression(pattern: pattern).matches(in: text, range: NSRange(text.startIndex..., in: text))
                .map(\.range)
        }
        func snippet(_ range: NSRange) -> String {
            Range(range, in: text).map { String(text[$0]) } ?? "?"
        }
        for rule in rules {
            for range in try matches(rule.pattern) { found.append("\(snippet(range)) — \(rule.why)") }
        }
        for pattern in calls {
            for range in try matches(pattern) {
                let call = snippet(range).filter { !$0.isWhitespace }
                let arguments = argumentList(text, from: range.location + range.length)
                let first = arguments.first?.trimmingCharacters(in: .whitespacesAndNewlines) ?? ""
                if first.range(of: #"^Motion\s*\."#, options: .regularExpression) == nil {
                    found.append("\(call)\(first) — takes no curve or transition from Motion")
                } else if !isOneLookup(first) {
                    found.append("\(call)\(first) — changes what Motion gave")
                }
                if call == ".animation(", !arguments.dropFirst().contains(where: { $0.trimmingCharacters(in: .whitespacesAndNewlines).hasPrefix("value:") }) {
                    found.append(".animation( without value: — animates every change")
                }
            }
        }
        for range in try matches(#"\bLoadingSlot\s*\("#) {
            let arguments = argumentList(text, from: range.location + range.length)
                .map { $0.trimmingCharacters(in: .whitespacesAndNewlines) }
            guard let reading = arguments.first(where: {
                $0.range(of: #"^reading\s*:"#, options: .regularExpression) != nil
            }), let colon = reading.firstIndex(of: ":") else { continue }
            let argument = String(reading[reading.index(after: colon)...]).trimmingCharacters(in: .whitespacesAndNewlines)
            if try NSRegularExpression(pattern: waitedFlags).firstMatch(in: argument, range: NSRange(argument.startIndex..., in: argument)) != nil {
                found.append("LoadingSlot(reading:\(argument)) — waits 300ms again on a flag that already waited")
            }
        }
        return found
    }

    /// `Motion.name` or `Motion.name(…)` and nothing after it: no fallback, no added transition. Spaces,
    /// and comments (already spaces here), may sit around the dot and before the parenthesis.
    static func isOneLookup(_ argument: String) -> Bool {
        guard let head = argument.range(of: #"^Motion\s*\.\s*[A-Za-z_]\w*"#, options: .regularExpression) else { return false }
        let rest = Array(argument[head.upperBound...].drop(while: \.isWhitespace))
        if rest.isEmpty { return true }
        guard rest.first == "(" else { return false }
        var depth = 0
        for (offset, character) in rest.enumerated() {
            if character == "(" { depth += 1 }
            if character == ")" {
                depth -= 1
                if depth == 0 { return offset == rest.count - 1 }
            }
        }
        return false
    }

    /// The comma-separated arguments of the call whose opening parenthesis ends just before `start`.
    private static func argumentList(_ text: String, from start: Int) -> [String] {
        let characters = Array(text.utf16)
        var depth = 0
        var current: [UInt16] = []
        var arguments: [String] = []
        var index = start
        while index < characters.count {
            let unit = characters[index]
            switch unit {
            case 0x28, 0x5B, 0x7B: depth += 1
            case 0x29, 0x5D, 0x7D:
                if depth == 0 {
                    arguments.append(String(decoding: current, as: UTF16.self))
                    return arguments
                }
                depth -= 1
            case 0x2C where depth == 0:
                arguments.append(String(decoding: current, as: UTF16.self))
                current = []
                index += 1
                continue
            default: break
            }
            current.append(unit)
            index += 1
        }
        arguments.append(String(decoding: current, as: UTF16.self))
        return arguments
    }
}

// MARK: - Probe views

@MainActor @Observable private final class ProbeState {
    var shown: Bool
    var progress = 0.0
    init(shown: Bool) { self.shown = shown }
}

@MainActor private final class WidthLog { var widths: [CGFloat] = [] }
@MainActor private final class EventLog { var events: [String] = [] }

private struct Probe<Content: View>: View {
    let state: ProbeState
    @ViewBuilder let content: (Bool, Double) -> Content

    var body: some View {
        VStack {
            Text(verbatim: "anchor").accessibilityIdentifier("probe-anchor")
            content(state.shown, state.progress)
        }
    }
}

private struct SwitchProbe: View {
    let local: MotionSwitch

    var body: some View {
        Text(verbatim: local.reduced ? "reduced" : "full").accessibilityIdentifier("switch-probe")
    }
}

@MainActor @Observable private final class SlotFlag { var on = false }

private struct RowProbe: View {
    var body: some View {
        ListRow(title: "安排", selected: false) { Color.clear.frame(width: Metrics.rowIcon, height: Metrics.rowIcon) }
    }
}

private struct SlotHost: View {
    let flag: SlotFlag

    var body: some View {
        VStack {
            Text(verbatim: "anchor")
            LoadingSlot(waited: flag.on) {
                Text("正在读取…").accessibilityIdentifier("slot-label")
            }
        }
    }
}
