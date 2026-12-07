import Foundation
import Testing

/// Every wait a test makes has to come to an end. A wait parked on an event the
/// fixture never produces holds the whole run open: `.timeLimit` only cancels the
/// test, and a continuation that ignores cancellation stays parked. Each wait therefore
/// runs under `BoundedWait.until`, which returns when the waited work returns and ends
/// when that work fails, when the caller is cancelled, or when the deadline passes.
enum BoundedWait {
    struct TimedOut: Error, CustomStringConvertible {
        let what: String
        let limit: Duration
        var description: String { "timed out after \(limit) waiting for \(what)" }
    }

    /// A minute matches the tightest `.timeLimit` in the suites and leaves room for a loaded machine.
    static let limit: Duration = .seconds(60)

    /// Waits for `body`. Throws what `body` throws, throws as soon as the caller is
    /// cancelled, and throws `TimedOut` when `limit` passes first.
    static func until(_ what: String, limit: Duration = BoundedWait.limit,
                      _ body: @escaping @Sendable () async throws -> Void) async throws {
        try Task.checkCancellation()
        let (events, mark) = AsyncThrowingStream<Void, Error>.makeStream(of: Void.self)
        // Unstructured on purpose: a task group cannot leave before its children end,
        // and leaving while `body` has not is the whole point.
        let worker = Task {
            defer { mark.finish() }
            do { try await body(); mark.yield(()) } catch { mark.finish(throwing: error) }
        }
        defer { worker.cancel() }
        let outcome = await withTaskGroup(of: Result<Void, Error>.self) { group in
            group.addTask {
                do { for try await _ in events { return .success(()) } }
                catch { return .failure(error) }
                return .failure(CancellationError())
            }
            group.addTask {
                do { try await Task.sleep(for: limit) } catch { return .failure(CancellationError()) }
                return .failure(TimedOut(what: what, limit: limit))
            }
            defer { group.cancelAll() }
            return await group.next()!
        }
        try Task.checkCancellation()
        try outcome.get()
    }
}

/// A one-shot gate for sequencing a test against work that runs in another task.
/// Opening is remembered, so a wait that comes later returns at once. Nothing here
/// reads the clock.
final class TestLatch: @unchecked Sendable {
    private struct Waiter {
        let id: UUID
        let continuation: CheckedContinuation<Void, Never>
    }
    private let lock = NSLock()
    private var opened = false
    private var waiters: [Waiter] = []

    func open() {
        let woken: [Waiter] = lock.withLock {
            opened = true
            defer { waiters = [] }
            return waiters
        }
        woken.forEach { $0.continuation.resume() }
    }

    func wait(limit: Duration = BoundedWait.limit) async throws {
        let id = UUID()
        try await BoundedWait.until("a test latch to open", limit: limit) { await self.park(id) }
    }

    private func park(_ id: UUID) async {
        await withTaskCancellationHandler {
            await withCheckedContinuation { continuation in
                let resumeNow = lock.withLock {
                    guard !Task.isCancelled else { return true }
                    if opened { return true }
                    waiters.append(Waiter(id: id, continuation: continuation))
                    return false
                }
                if resumeNow { continuation.resume() }
            }
        } onCancel: {
            let woken: Waiter? = lock.withLock {
                guard let index = waiters.firstIndex(where: { $0.id == id }) else { return nil }
                return waiters.remove(at: index)
            }
            woken?.continuation.resume()
        }
    }
}

/// Self-tests of the waiting helpers live next to them, inside the scratch suite,
/// so that the suite whitelist of the no-window runs stays as it is.
/// The deadlines are real time, so these use tiny limits and check the outcome, never the elapsed time.
extension TestScratchTests {
    private struct Marker: Error {}
    private final class Log: @unchecked Sendable {
        private let lock = NSLock()
        private var lines: [String] = []
        func add(_ line: String) { lock.withLock { lines.append(line) } }
        var all: [String] { lock.withLock { lines } }
    }

    /// A lost event with no producer. The iterator exits when its task is cancelled.
    private static func never() async throws {
        let stream = AsyncStream<Void>(Void.self) { _ in }
        for await _ in stream {}
        try Task.checkCancellation()
    }

    @Test func boundedWaitReturnsWhenTheWaitedWorkReturns() async throws {
        try await BoundedWait.until("work that returns") {}
        let finished = Log()
        // The sleep only makes the work suspend once; how long it takes is not what is checked.
        try await BoundedWait.until("work that returns after suspending") {
            try await Task.sleep(for: .milliseconds(1))
            finished.add("done")
        }
        #expect(finished.all == ["done"])
    }

    @Test func boundedWaitPassesOnTheFailureOfTheWaitedWork() async {
        await #expect(throws: Marker.self) {
            try await BoundedWait.until("work that fails") { throw Marker() }
        }
    }

    @Test func boundedWaitGivesUpAtTheDeadlineAndLeavesTheWorkBehind() async throws {
        let (release, signal) = AsyncStream<Void>.makeStream()
        let blocked = Task { for await _ in release {} }
        defer { signal.finish() }
        await #expect(throws: BoundedWait.TimedOut.self) {
            try await BoundedWait.until("a lost event", limit: .milliseconds(50)) { await blocked.value }
        }
        // The abandoned work does not hold the caller: the next wait still runs and still ends.
        try await BoundedWait.until("work after a lost event") {}
    }

    /// The guard is real time because the property under test is the guard itself:
    /// a wait that ignored cancellation would show up as "hung", not as a hung self-test.
    @Test func boundedWaitEndsWhenTheCallerIsCancelled() async throws {
        let started = TestLatch()
        let waiter = Task {
            try await BoundedWait.until("a lost event") {
                started.open()
                try await Self.never()
            }
        }
        defer { waiter.cancel() }
        try await started.wait()
        waiter.cancel()
        await #expect(throws: CancellationError.self) {
            try await BoundedWait.until("the cancelled waiter to return", limit: .seconds(5)) { try await waiter.value }
        }
    }

    /// An open latch ends its wait at once, so the limit here only matters when the latch is broken.
    @Test func testLatchRemembersThatItWasOpened() async throws {
        let latch = TestLatch()
        latch.open(); latch.open()
        try await latch.wait(limit: .seconds(5))
        try await latch.wait(limit: .seconds(5))
    }

    @Test func testLatchReleasesItsWaiterWhenOpened() async throws {
        let latch = TestLatch()
        let waiter = Task { try await latch.wait(limit: .seconds(5)) }
        latch.open()
        try await BoundedWait.until("the latch waiter to return") { try await waiter.value }
    }
}
