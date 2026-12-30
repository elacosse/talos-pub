import Foundation

@MainActor
final class Probe {
    var active = 0
    var maxActive = 0
    var completed = 0
}

enum ProbeFailure: Error { case expected }

@main
struct ConcurrencyTests {
    @MainActor static func main() async throws {
        let gate = SyncGate()
        let probe = Probe()
        await withTaskGroup(of: Void.self) { group in
            for i in 0..<6 {
                group.addTask { @MainActor in
                    do {
                        _ = try await gate.run {
                            probe.active += 1
                            probe.maxActive = max(probe.maxActive, probe.active)
                            try await Task.sleep(nanoseconds: 1_000_000)
                            probe.active -= 1
                            if i == 2 { throw ProbeFailure.expected }
                            probe.completed += 1
                            return i
                        }
                    } catch {}
                }
            }
        }
        let result = (probe.maxActive, probe.completed)
        precondition(result.0 == 1, "Exports must not run concurrently")
        precondition(result.1 == 5, "A failed export must not block later exports")
        let coalescer = SyncCoalescer()
        var runs = 0
        await withTaskGroup(of: Void.self) { group in
            for _ in 0..<6 {
                group.addTask { @MainActor in
                    _ = await coalescer.run {
                        runs += 1
                        try? await Task.sleep(nanoseconds: 5_000_000)
                        return true
                    }
                }
            }
        }
        precondition(runs == 1, "Simultaneous observer notifications must share one sync")
        print("Serialized sync and failure recovery passed")
    }
}
