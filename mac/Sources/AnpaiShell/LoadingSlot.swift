import SwiftUI

public enum LoadingSlotOwner: String, Hashable, Sendable {
    case startup
}

/// The one loading line (audit-2 H1, §1.5): nothing for the first 300ms of a read, then the words; once
/// shown they stay at least 400ms; they always take the same place; then the content comes. It only
/// shows. It never tells a model anything, and nothing it remembers outlives the view or crosses owners.
///
/// Each read waits 300ms exactly once, so there are two ways in:
/// - `LoadingSlot(owner:waited:)` takes a flag its model already held back 300ms. True shows the words at
///   once, fully drawn on the first pass, so a host laid out once reads them. They fade in only when the
///   flag turns true while the slot is already there.
/// - `LoadingSlot(owner:reading:)` takes only "is it reading?" and waits the 300ms itself; meanwhile the
///   words' place is kept, empty and hidden from accessibility.
///
/// The caller supplies the object's identity, writes the words and their test id. A new owner starts with
/// an empty slot. Words and content each leave at once. The content is laid out by the caller's stack, as
/// if the slot weren't there.
public struct LoadingSlot<Label: View, Content: View>: View {
    private let owner: AnyHashable
    private let input: Bool
    private let label: Label
    private let content: Content
    /// What the slot remembers. Not observed: the body notes the input itself, so a slot whose content is
    /// empty still sees every change; the words' own timer redraws through `redraw`.
    @State private var memory: Memory
    @State private var redraw = 0

    /// For a flag the model already held back 300ms (`listShowsProgress`, `showsLoadingIndicator`, …).
    public init(owner: some Hashable, waited: Bool,
                @ViewBuilder label: () -> Label, @ViewBuilder content: () -> Content) {
        self.init(.waited, AnyHashable(owner), waited, label(), content())
    }

    /// For "is it reading?": the slot waits the 300ms itself.
    public init(owner: some Hashable, reading: Bool,
                @ViewBuilder label: () -> Label, @ViewBuilder content: () -> Content) {
        self.init(.reading, AnyHashable(owner), reading, label(), content())
    }

    private init(_ mode: LoadingSlotRule.Mode, _ owner: AnyHashable,
                 _ input: Bool, _ label: Label, _ content: Content) {
        self.owner = owner
        self.input = input
        self.label = label
        self.content = content
        _memory = State(initialValue: Memory(owner: owner, rule: LoadingSlotRule(mode, input: input, at: .now)))
    }

    public var body: some View {
        let _ = redraw
        let phase = memory.see(owner, input: input, at: .now)
        if phase == .content {
            content.transition(Motion.appear)
        } else {
            let wake = memory.rule.wake(input)
            label
                .opacity(phase == .shown ? 1 : 0)
                .accessibilityHidden(phase != .shown)
                .animation(Motion.animation(.micro), value: phase == .shown)
                .transition(Motion.appear)
                .onAppear {
                    if memory.arrive(owner, at: .now) { redraw += 1 }
                }
                .task(id: TaskIdentity(owner: owner, wake: wake)) {
                    if memory.arrive(owner, at: .now) {
                        redraw += 1
                        return
                    }
                    guard let wake else { return }
                    do { try await Task.sleep(until: wake, clock: .continuous) } catch { return }
                    guard memory.tick(owner, input: input, at: .now) else { return }
                    redraw += 1
                }
        }
    }

    private struct TaskIdentity: Hashable {
        let owner: AnyHashable
        let wake: ContinuousClock.Instant?
    }

    private final class Memory {
        private var owner: AnyHashable
        var rule: LoadingSlotRule

        init(owner: AnyHashable, rule: LoadingSlotRule) {
            self.owner = owner
            self.rule = rule
        }

        func see(_ owner: AnyHashable, input: Bool, at now: ContinuousClock.Instant) -> LoadingSlotRule.Phase {
            if self.owner != owner {
                self.owner = owner
                rule = LoadingSlotRule(rule.mode, input: false, at: now)
            }
            rule.note(input, at: now)
            return rule.phase(input, at: now)
        }

        func arrive(_ owner: AnyHashable, at now: ContinuousClock.Instant) -> Bool {
            self.owner == owner && rule.arrive(at: now)
        }

        func tick(_ owner: AnyHashable, input: Bool, at now: ContinuousClock.Instant) -> Bool {
            guard self.owner == owner else { return false }
            rule.tick(input, at: now)
            return true
        }
    }
}

extension LoadingSlot where Content == EmptyView {
    /// Words alone, for a slot whose content is drawn elsewhere.
    public init(owner: some Hashable, waited: Bool, @ViewBuilder label: () -> Label) {
        self.init(owner: owner, waited: waited, label: label) { EmptyView() }
    }

    /// Words alone, waiting the 300ms itself.
    public init(owner: some Hashable, reading: Bool, @ViewBuilder label: () -> Label) {
        self.init(owner: owner, reading: reading, label: label) { EmptyView() }
    }
}

/// When a `LoadingSlot` shows its words. Pure: the view passes the input and the time in, so the 300ms
/// and 400ms rules are tested without a clock.
struct LoadingSlotRule: Equatable, Sendable {
    typealias Instant = ContinuousClock.Instant

    enum Mode: Sendable { case waited, reading }

    enum Phase: Equatable, Sendable {
        /// The content.
        case content
        /// The words' place, kept but empty.
        case waiting
        /// The words.
        case shown
    }

    /// How long a read stays silent.
    static let delay: Duration = .milliseconds(300)
    /// How long the words stay once shown.
    static let hold: Duration = .milliseconds(400)

    let mode: Mode
    /// When the words came up; kept until they have stayed `hold`.
    private(set) var shownAt: Instant?
    /// When the input turned true while the words aren't up: a read waiting out `delay`, or a waited
    /// flag whose words fade in once their place is there.
    private(set) var askedAt: Instant?

    /// A slot that starts with `input`. A waited flag that is already true shows its words at once.
    init(_ mode: Mode, input: Bool, at now: Instant) {
        self.mode = mode
        if input, mode == .waited { shownAt = now } else { note(input, at: now) }
    }

    /// What the slot shows for `input` at `now`.
    func phase(_ input: Bool, at now: Instant) -> Phase {
        if let shownAt, input || now < shownAt + Self.hold { return .shown }
        guard input else { return .content }
        if mode == .reading, let askedAt, now >= askedAt + Self.delay { return .shown }
        return .waiting
    }

    /// The input is `input` from `now` on.
    mutating func note(_ input: Bool, at now: Instant) {
        if input {
            if shownAt == nil, askedAt == nil { askedAt = now }
            // A redraw past the delay draws the words before the timer fires: their hold starts now.
            if mode == .reading, shownAt == nil, let askedAt, now >= askedAt + Self.delay {
                shownAt = now
                self.askedAt = nil
            }
        } else {
            askedAt = nil
            if let shownAt, now >= shownAt + Self.hold { self.shownAt = nil }
        }
    }

    /// The words' place has appeared. A waited flag's words come up now; true when that changed anything.
    mutating func arrive(at now: Instant) -> Bool {
        guard mode == .waited, shownAt == nil, askedAt != nil else { return false }
        shownAt = now
        askedAt = nil
        return true
    }

    /// The time is `now`.
    mutating func tick(_ input: Bool, at now: Instant) {
        if mode == .reading, input, shownAt == nil, let askedAt, now >= askedAt + Self.delay {
            shownAt = now
            self.askedAt = nil
        }
        if !input, let shownAt, now >= shownAt + Self.hold { self.shownAt = nil }
    }

    /// The next moment the phase changes while the input stays `input`, if any.
    func wake(_ input: Bool) -> Instant? {
        if input { return mode == .reading && shownAt == nil ? askedAt.map { $0 + Self.delay } : nil }
        return shownAt.map { $0 + Self.hold }
    }
}
