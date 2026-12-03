import Foundation

/// Counts work that is still running after a newer request superseded it.
/// Tests wait on it to reach the end of such a window; they never sleep first.
@MainActor
final class InFlightLoads {
    private(set) var count = 0
    private var waiters: [Int: [CheckedContinuation<Void, Never>]] = [:]

    @discardableResult
    func track(_ body: @escaping @MainActor () async -> Void) -> Task<Void, Never> {
        count += 1
        return Task {
            defer { self.finished() }
            await body()
        }
    }

    private func finished() {
        count -= 1
        (waiters.removeValue(forKey: count) ?? []).forEach { $0.resume() }
    }

    /// Resumes once `count` has come down to `value`; returns at once when it is already there.
    func wait(untilCountIs value: Int = 0) async {
        await withCheckedContinuation { continuation in
            if count <= value { continuation.resume() }
            else { waiters[value, default: []].append(continuation) }
        }
    }
}
