import Foundation

@main
struct SizingTests {
    static func main() async throws {
        var cursor = 0
        let total = 37
        var consumed: [Int] = []
        while cursor < total {
            let (page, bytes) = try await fitExportPage(maxBytes: 60, initialLimit: 37) { limit in
                let page = Array(cursor..<min(cursor + limit, total))
                return (page, Data(repeating: 0, count: page.count * 10))
            }
            precondition(bytes.count <= 60)
            consumed.append(contentsOf: page)
            cursor += page.count
        }
        precondition(consumed == Array(0..<total), "Splitting must preserve every sample exactly once")
        do {
            _ = try await fitExportPage(maxBytes: 5, initialLimit: 10) { _ in (0, Data(repeating: 0, count: 6)) }
            fatalError("A single oversized item must fail instead of being skipped")
        } catch {}
        let (onePage, _) = try await fitExportPage(maxBytes: 100, initialLimit: 10) { limit in
            (min(limit, 7), Data(repeating: 0, count: min(limit, 7) * 10))
        }
        precondition(onePage == 7, "A category that fits should use one file")
        var sampleCursor = 0
        var exported = 0
        while sampleCursor < 200 {
            let (count, encoded) = try await fitExportPage(maxBytes: 8_192, initialLimit: 200) { limit in
                let count = min(limit, 200 - sampleCursor)
                let records = (0..<count).map { index in
                    HealthRecord(id: "sample-\(sampleCursor + index)", start: "2026-01-01T00:00:00Z", end: "2026-01-01T00:01:00Z", value: 1, category: nil, unit: "count", sourceName: "Watch", sourceBundleID: "example.watch", timezone: nil)
                }
                let batch = HealthBatch(batchID: "batch", streamID: "stream", sequence: 1, previousBatchID: nil, createdAt: "2026-01-01T00:00:00Z", metric: "steps", samples: records, deletedIDs: [])
                return (count, try batch.encoded())
            }
            precondition(encoded.count <= 8_192)
            sampleCursor += count
            exported += count
        }
        precondition(exported == 200, "Every encoded record must fit into exactly one page")
        print("Adjustable batch sizing checks passed")
    }
}
