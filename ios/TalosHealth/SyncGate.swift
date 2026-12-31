import Foundation

@MainActor
final class SyncGate {
    private var running = false
    private var waiters: [CheckedContinuation<Void, Never>] = []

    func run<T>(_ operation: @MainActor () async throws -> T) async throws -> T {
        if running {
            await withCheckedContinuation { waiters.append($0) }
        } else {
            running = true
        }
        defer {
            if waiters.isEmpty {
                running = false
            } else {
                waiters.removeFirst().resume()
            }
        }
        return try await operation()
    }
}

@MainActor
final class SyncCoalescer {
    private var current: Task<Bool, Never>?

    func run(_ operation: @escaping @MainActor () async -> Bool) async -> Bool {
        if let current { return await current.value }
        let task = Task { await operation() }
        current = task
        let result = await task.value
        current = nil
        return result
    }
}
