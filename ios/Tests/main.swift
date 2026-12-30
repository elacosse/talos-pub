import Foundation

// Folder-provider access must not run on the UI's main actor.
let _: any Actor = FolderAccess()

let folder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true)
precondition(folderIsAvailable(folder), "An existing folder must be available")
try FileManager.default.removeItem(at: folder)
precondition(!folderIsAvailable(folder), "A removed folder must not be shown as available")
print("Folder availability checks passed")

let batch = HealthBatch(
    batchID: "batch-1", streamID: "stream-1", sequence: 1, previousBatchID: nil,
    createdAt: "2026-01-01T00:00:00Z", metric: "steps",
    samples: [HealthRecord(id: "sample-1", start: "2025-12-31T23:59:00Z", end: "2026-01-01T00:00:00Z", value: 12, category: nil, unit: "count", sourceName: "Watch", sourceBundleID: "com.example.watch", timezone: nil)],
    deletedIDs: ["sample-2"])
let data = try batch.encoded()
precondition(!String(decoding: data, as: UTF8.self).contains("\n"), "New batches should use compact JSON")
let json = try JSONSerialization.jsonObject(with: data) as! [String: Any]
precondition(json["version"] as? Int == 1)
precondition(json["batch_id"] as? String == "batch-1")
precondition((json["deleted_ids"] as? [String]) == ["sample-2"])
let records = json["samples"] as! [[String: Any]]
precondition(records[0]["id"] as? String == "sample-1")
precondition(records[0]["value"] as? Double == 12)
precondition(records[0]["source_bundle_id"] as? String == "com.example.watch")
print("Health batch encoding checks passed")
var ranged = batch
ranged.rangeStart = "2025-12-31T00:00:00Z"
ranged.rangeEndExclusive = "2026-01-02T00:00:00Z"
let rangedJSON = try JSONSerialization.jsonObject(with: ranged.encoded()) as! [String: Any]
precondition(rangedJSON["range_start"] as? String == "2025-12-31T00:00:00Z")
precondition(rangedJSON["range_end_exclusive"] as? String == "2026-01-02T00:00:00Z")

let journalFolder = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
try FileManager.default.createDirectory(at: journalFolder, withIntermediateDirectories: true)
defer { try? FileManager.default.removeItem(at: journalFolder) }
let journalURL = journalFolder.appendingPathComponent("journal.json")
var journal = try ExportJournal(url: journalURL)
precondition(journal.reconciliationIncomplete, "A missing checkpoint must not imply complete deletion history")
let pending = PendingExport(batch: data, batchID: "batch-1", streamID: "stream-1", sequence: 1, anchor: Data([1, 2, 3]))
try journal.stage(pending, metric: "steps")
var reloaded = try ExportJournal(url: journalURL)
precondition(reloaded.pending(metric: "steps")?.batch == data, "Pending data must survive a restart")
precondition(reloaded.checkpoint(metric: "steps") == nil, "A staged export must not advance its checkpoint")
try reloaded.commitPending(metric: "steps")
let committed = try ExportJournal(url: journalURL)
precondition(committed.pending(metric: "steps") == nil)
precondition(committed.checkpoint(metric: "steps")?.batchID == "batch-1")
print("Export journal recovery checks passed")
precondition(json["sample_count"] as? Int == 1)
precondition(json["deleted_count"] as? Int == 1)
precondition(records[0]["start"] as? String == "2025-12-31T23:59:00Z")
precondition(records[0]["end"] as? String == "2026-01-01T00:00:00Z")
let brokenURL = journalFolder.appendingPathComponent("missing-parent/journal.json")
var brokenJournal = try ExportJournal(url: brokenURL)
do {
    try brokenJournal.stage(pending, metric: "steps")
    fatalError("Writing into a missing directory should fail")
} catch {
    precondition(brokenJournal.pending(metric: "steps") == nil)
    precondition(brokenJournal.checkpoint(metric: "steps") == nil)
}
print("Failed journal write does not advance state")
let publishedFolder = journalFolder.appendingPathComponent("published", isDirectory: true)
try FileManager.default.createDirectory(at: publishedFolder, withIntermediateDirectories: true)
let publisher = BatchPublisher()
try publisher.publish(pending, metric: "steps", to: publishedFolder)
try publisher.publish(pending, metric: "steps", to: publishedFolder)
let publishedFiles = try FileManager.default.contentsOfDirectory(at: publishedFolder, includingPropertiesForKeys: nil)
precondition(publishedFiles.count == 1)
precondition(publishedFiles[0].pathExtension == "json", "New exports must not be Markdown notes")
let publishedData = try Data(contentsOf: publishedFiles[0])
precondition(publishedData == data)
let legacyFolder = journalFolder.appendingPathComponent("legacy-published", isDirectory: true)
try FileManager.default.createDirectory(at: legacyFolder, withIntermediateDirectories: true)
let legacyFile = legacyFolder.appendingPathComponent("apple-health-v1-2026-01-01-steps-batch-1.md")
try data.write(to: legacyFile)
try publisher.publish(pending, metric: "steps", to: legacyFolder)
let legacyFiles = try FileManager.default.contentsOfDirectory(at: legacyFolder, includingPropertiesForKeys: nil)
precondition(legacyFiles.count == 1 && legacyFiles[0].lastPathComponent == legacyFile.lastPathComponent, "Retrying an old published batch must not create another file")
try Data("different".utf8).write(to: legacyFile)
do {
    try publisher.publish(pending, metric: "steps", to: legacyFolder)
    fatalError("A conflicting legacy batch must not be replaced")
} catch {}
var alteredJSON = json
alteredJSON["sample_count"] = 2
let alteredData = try JSONSerialization.data(withJSONObject: alteredJSON)
let conflicting = PendingExport(batch: alteredData, batchID: "batch-1", streamID: "stream-1", sequence: 1, anchor: Data([1]))
do {
    try publisher.publish(conflicting, metric: "steps", to: publishedFolder)
    fatalError("Invalid or conflicting batch must fail")
} catch {}
let missingFolder = journalFolder.appendingPathComponent("missing-folder")
let retryURL = journalFolder.appendingPathComponent("retry-journal.json")
var retryJournal = try ExportJournal(url: retryURL)
try retryJournal.stage(pending, metric: "steps")
do {
    try publisher.publish(pending, metric: "steps", to: missingFolder)
    fatalError("Publishing to a missing folder must fail")
} catch {}
let retryState = try ExportJournal(url: retryURL)
precondition(retryState.checkpoint(metric: "steps") == nil)
precondition(retryState.pending(metric: "steps")?.batch == data)
print("Batch publication and replay checks passed")
let resetURL = journalFolder.appendingPathComponent("reset-journal.json")
var resetJournal = try ExportJournal(url: resetURL)
try resetJournal.stage(pending, metric: "steps")
do {
    try resetJournal.beginReconciliation()
    fatalError("Reconciliation must not discard pending exports")
} catch {}
precondition(resetJournal.pending(metric: "steps") != nil)
try resetJournal.commitPending(metric: "steps")
try resetJournal.beginReconciliation()
let resetState = try ExportJournal(url: resetURL)
precondition(resetState.checkpoint(metric: "steps") == nil)
precondition(resetState.reconciliationIncomplete)
print("Reconciliation keeps pending work and records uncertainty")

let backfillURL = journalFolder.appendingPathComponent("backfill-journal.json")
var backfillJournal = try ExportJournal(url: backfillURL)
try backfillJournal.stage(pending, metric: "steps")
try backfillJournal.commitPending(metric: "steps")
let backfill = PendingExport(batch: data, batchID: "range-1", streamID: "range-stream", sequence: 1, anchor: Data())
try backfillJournal.stage(backfill, metric: "range/steps")
var interrupted = try ExportJournal(url: backfillURL)
precondition(interrupted.pending(metric: "range/steps")?.batchID == "range-1")
precondition(interrupted.checkpoint(metric: "steps")?.batchID == "batch-1")
try interrupted.commitPending(metric: "range/steps")
let afterBackfill = try ExportJournal(url: backfillURL)
precondition(afterBackfill.checkpoint(metric: "steps")?.batchID == "batch-1", "Backfill must not advance lightweight checkpoints")
print("Range export keeps the lightweight checkpoint separate")

let expandedURL = journalFolder.appendingPathComponent("expanded-journal.json")
var expanded = try ExportJournal(url: expandedURL)
let expandedMetrics = ["heart-rate", "resting-heart-rate", "heart-rate-variability", "workout"]
for (index, metric) in expandedMetrics.enumerated() {
    let item = PendingExport(batch: data, batchID: metric, streamID: metric, sequence: 1, anchor: Data([UInt8(index)]))
    try expanded.stage(item, metric: metric)
    try expanded.commitPending(metric: metric)
}
let reloadedExpanded = try ExportJournal(url: expandedURL)
for (index, metric) in expandedMetrics.enumerated() {
    precondition(reloadedExpanded.checkpoint(metric: metric)?.anchor == Data([UInt8(index)]))
}

let jobURL = journalFolder.appendingPathComponent("range-job.json")
var jobJournal = try ExportJournal(url: jobURL)
try jobJournal.stage(pending, metric: "steps")
try jobJournal.commitPending(metric: "steps")
let jobRange = try ExportDateRange(startDay: Date(timeIntervalSince1970: 1_700_000_000), endDay: Date(timeIntervalSince1970: 1_700_000_000))
let jobID = UUID().uuidString.lowercased()
let job = try jobJournal.beginRange(jobRange, id: jobID)!
let jobKey = ExportJournal.rangeKey(jobID: job.id, metric: "steps")
let jobPending = PendingExport(batch: data, batchID: "range-batch", streamID: "range-stream", sequence: 1, anchor: Data([7]))
try jobJournal.stage(jobPending, metric: jobKey)
var restoredJob = try ExportJournal(url: jobURL)
precondition(restoredJob.activeRange?.id == job.id)
precondition(restoredJob.pending(metric: jobKey)?.batchID == "range-batch")
try restoredJob.commitRangePending(metric: "steps")
let committedJob = try ExportJournal(url: jobURL)
precondition(committedJob.rangeAnchor(metric: "steps") == Data([7]))
precondition(committedJob.checkpoint(metric: "steps")?.batchID == "batch-1")
precondition(committedJob.checkpoint(metric: jobKey)?.batchID == "range-batch")
var finishedJob = committedJob
do {
    try finishedJob.finishRange(expectedMetrics: ["steps"])
    fatalError("An unfinished range must not be marked complete")
} catch {}
let differentRange = try ExportDateRange(start: jobRange.start.addingTimeInterval(86400), endExclusive: jobRange.end.addingTimeInterval(86400))
do {
    _ = try finishedJob.beginRange(differentRange, id: jobID)
    fatalError("A different range must not replace an unfinished export")
} catch {}
try finishedJob.finishRangeMetric("steps")
try finishedJob.finishRange(expectedMetrics: ["steps"])
var afterJob = try ExportJournal(url: jobURL)
precondition(afterJob.activeRange == nil)
precondition(afterJob.checkpoint(metric: "steps")?.batchID == "batch-1")
precondition(afterJob.checkpoint(metric: jobKey) == nil)
let replayedJob = try afterJob.beginRange(jobRange, id: jobID)
precondition(replayedJob == nil, "A completed range must not be exported again after a restart")
print("Range job resumes without changing lightweight progress")

let freshURL = journalFolder.appendingPathComponent("fresh-start.json")
var fresh = try ExportJournal(url: freshURL)
try fresh.stage(pending, metric: "steps")
try fresh.commitPending(metric: "steps")
try fresh.stage(pending, metric: "sleep")
let baseline = Date(timeIntervalSince1970: 1_700_000_000)
try fresh.beginFreshSync(from: baseline, id: "reset-1")
precondition(fresh.syncStart == baseline && fresh.checkpoint(metric: "steps") == nil)
precondition(fresh.pending(metric: "sleep") == nil && fresh.retiredPendingCount == 1)
try fresh.advanceScan(metric: "steps", anchor: Data([4]))
var resumed = try ExportJournal(url: freshURL)
try resumed.beginFreshSync(from: baseline, id: "reset-1")
precondition(resumed.scanAnchor(metric: "steps") == Data([4]))
precondition(resumed.retiredPendingCount == 1 && resumed.reconciliationIncomplete)
try resumed.stage(pending, metric: "steps")
do {
    try resumed.advanceScan(metric: "steps", anchor: Data([9]))
    fatalError("Unpublished changes must prevent advancing the scan")
} catch {}
precondition(resumed.scanAnchor(metric: "steps") == Data([4]))
let interruptedFresh = try ExportJournal(url: freshURL)
precondition(interruptedFresh.pending(metric: "steps")?.batchID == pending.batchID)
precondition(interruptedFresh.scanAnchor(metric: "steps") == Data([4]))
try resumed.commitPending(metric: "steps")
precondition(resumed.scanAnchor(metric: "steps") == pending.anchor)
print("Fresh sync preserves prior pending work and resumes scan progress")
