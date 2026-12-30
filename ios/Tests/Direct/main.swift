import Foundation

let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
try FileManager.default.createDirectory(at: root, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: root) }
let outbox = DirectOutbox(folder: root)
let payload = Data("{\"batch_id\":\"de305d54-75b4-431b-adb2-eb6b9e546014\",\"stream_id\":\"fd305d54-75b4-431b-adb2-eb6b9e546014\",\"sequence\":1,\"metric\":\"steps\"}".utf8)
try outbox.enqueue(payload)
try outbox.enqueue(payload)
let waiting = try outbox.pending()
precondition(waiting.count == 1)
let storedPayload = try Data(contentsOf: waiting[0].file)
precondition(storedPayload == payload)
let conflict = Data(String(decoding: payload, as: UTF8.self).replacingOccurrences(of: "steps", with: "sleep").utf8)
do { try outbox.enqueue(conflict); fatalError("Conflicting batches must fail") } catch {}
let preserved = try outbox.pending()
precondition(preserved.count == 1)
try outbox.remove(waiting[0], matching: payload)
let remaining = try outbox.pending()
precondition(remaining.isEmpty)
let mood = Data(String(decoding: payload, as: UTF8.self).replacingOccurrences(of: "steps", with: "state-of-mind").utf8)
try outbox.enqueue(mood)
let moods = try outbox.pending()
precondition(moods.count == 1 && moods[0].metric == "state-of-mind")
try outbox.remove(moods[0], matching: mood)
for metric in ["heart-rate", "resting-heart-rate", "heart-rate-variability", "workout"] {
    let data = Data(String(decoding: payload, as: UTF8.self).replacingOccurrences(of: "steps", with: metric).utf8)
    try outbox.enqueue(data)
    let queued = try outbox.pending()
    precondition(queued.count == 1 && queued[0].metric == metric)
    try outbox.remove(queued[0], matching: data)
}
print("Direct outbox persists, replays, and detects conflicts")
