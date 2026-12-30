import Foundation
import HealthKit
import CoreFoundation

struct Metric {
    let name: String
    let type: HKSampleType
    let unit: HKUnit?
    let unitName: String?
}

private enum ExportError: LocalizedError {
    case healthUnavailable, folderUnavailable, incompleteQuery, unexpectedSample, invalidSizeLimit

    var errorDescription: String? {
        switch self {
        case .healthUnavailable: return "Apple Health is unavailable on this device."
        case .folderUnavailable: return "Export folder is unavailable. Choose it again."
        case .incompleteQuery: return "Apple Health did not return a complete result. Try again."
        case .unexpectedSample: return "Apple Health returned an unsupported sample. Nothing was skipped."
        case .invalidSizeLimit: return "Choose a maximum file size between 1 and 60 MiB."
        }
    }
}

func healthMetrics() -> [Metric] {
        var result = [
            Metric(name: "sleep", type: HKObjectType.categoryType(forIdentifier: .sleepAnalysis)!, unit: nil, unitName: nil),
            Metric(name: "steps", type: HKObjectType.quantityType(forIdentifier: .stepCount)!, unit: .count(), unitName: "count"),
            Metric(name: "walking-running-distance", type: HKObjectType.quantityType(forIdentifier: .distanceWalkingRunning)!, unit: .meter(), unitName: "m"),
            Metric(name: "blood-oxygen", type: HKObjectType.quantityType(forIdentifier: .oxygenSaturation)!, unit: .percent(), unitName: "fraction"),
            Metric(name: "mindful-session", type: HKObjectType.categoryType(forIdentifier: .mindfulSession)!, unit: nil, unitName: nil),
            Metric(name: "heart-rate", type: HKObjectType.quantityType(forIdentifier: .heartRate)!, unit: HKUnit.count().unitDivided(by: .minute()), unitName: "bpm"),
            Metric(name: "resting-heart-rate", type: HKObjectType.quantityType(forIdentifier: .restingHeartRate)!, unit: HKUnit.count().unitDivided(by: .minute()), unitName: "bpm"),
            Metric(name: "heart-rate-variability", type: HKObjectType.quantityType(forIdentifier: .heartRateVariabilitySDNN)!, unit: .secondUnit(with: .milli), unitName: "ms"),
            Metric(name: "workout", type: HKObjectType.workoutType(), unit: nil, unitName: nil)
        ]
        if #available(iOS 18.0, macOS 15.0, *) {
            result.append(Metric(name: "state-of-mind", type: HKObjectType.stateOfMindType(), unit: nil, unitName: "valence"))
        }
        return result
}

actor HealthExporter {
    private let store = HKHealthStore()
    private var metrics: [Metric] { healthMetrics() }

    func sync(reconcile: Bool = false, freshStart: (date: Date, id: String)? = nil, maxFileSizeMiB: Int = 4, progress: (@MainActor @Sendable (HealthSyncProgress) -> Void)? = nil) async throws -> Int {
        try Task.checkCancellation()
        guard (1...60).contains(maxFileSizeMiB) else { throw ExportError.invalidSizeLimit }
        let maxBytes = maxFileSizeMiB * 1_048_576
        let folder = UserDefaults.standard.bool(forKey: "healthDirectEnabled") ? nil : try openFolder()
        defer { folder?.stopAccessingSecurityScopedResource() }
        var journal = try Self.openJournal()
        let sampleDateFormatter = ISO8601DateFormatter()
        sampleDateFormatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        if journal.reconciliationIncomplete {
            UserDefaults.standard.set(true, forKey: "healthReconciliationIncomplete")
        }
        if reconcile {
            try journal.beginReconciliation()
            UserDefaults.standard.set(true, forKey: "healthReconciliationIncomplete")
        }
        if let freshStart {
            try journal.beginFreshSync(from: freshStart.date, id: freshStart.id)
            UserDefaults.standard.set(true, forKey: "healthReconciliationIncomplete")
        }
        var exported = try publishPendingRanges(journal: &journal, folder: folder, maxBytes: maxBytes)
        for (index, metric) in metrics.enumerated() {
            await progress?(HealthSyncProgress(label: "Preparing \(metric.name.replacingOccurrences(of: "-", with: " ").capitalized)", completed: index, total: metrics.count))
            try Task.checkCancellation()
            if let pending = journal.pending(metric: metric.name) {
                guard pending.batch.count <= maxBytes else { throw ExportSizingError.pendingExceedsLimit }
                try publish(pending, metric: metric.name, folder: folder)
                try journal.commitPending(metric: metric.name)
                exported += 1
            }
            while true {
                try Task.checkCancellation()
                let checkpoint = journal.checkpoint(metric: metric.name)
                let anchor: HKQueryAnchor?
                if let data = journal.scanAnchor(metric: metric.name) ?? checkpoint?.anchor {
                    guard let decoded = try NSKeyedUnarchiver.unarchivedObject(ofClass: HKQueryAnchor.self, from: data) else { throw ExportError.incompleteQuery }
                    anchor = decoded
                } else {
                    anchor = nil
                }
                let needsReconciliation = journal.reconciliationIncomplete
                let start = journal.syncStart
                let (page, encoded) = try await fitExportPage(maxBytes: maxBytes, initialLimit: min(400_000, max(1_000, maxBytes / 160))) { limit in
                    let (samples, deletions, newAnchor) = try await self.query(type: metric.type, predicate: nil, anchor: anchor, limit: limit)
                    if samples.isEmpty && deletions.isEmpty {
                        return (nil as (HealthBatch?, HKQueryAnchor)?, Data())
                    }
                    let selected = samples.filter { includeHealthSample($0, since: start) }
                    if selected.isEmpty && deletions.isEmpty {
                        return ((nil as HealthBatch?, newAnchor), Data())
                    }
                    let records = try selected.map { try convertHealthSample($0, metric: metric, formatter: sampleDateFormatter) }
                    let now = ISO8601DateFormatter().string(from: Date())
                    let batch = HealthBatch(batchID: UUID().uuidString.lowercased(), streamID: checkpoint?.streamID ?? UUID().uuidString.lowercased(), sequence: (checkpoint?.sequence ?? 0) + 1, previousBatchID: checkpoint?.batchID, createdAt: now, metric: metric.name, samples: records, deletedIDs: deletions.map { $0.uuid.uuidString.lowercased() }, reconciliationIncomplete: needsReconciliation ? true : nil)
                    return ((batch as HealthBatch?, newAnchor), try batch.encoded())
                }
                guard let (batch, newAnchor) = page else { break }
                let anchorData = try NSKeyedArchiver.archivedData(withRootObject: newAnchor, requiringSecureCoding: true)
                guard let batch else {
                    try journal.advanceScan(metric: metric.name, anchor: anchorData)
                    continue
                }
                let pending = PendingExport(batch: encoded, batchID: batch.batchID, streamID: batch.streamID, sequence: batch.sequence, anchor: anchorData)
                try journal.stage(pending, metric: metric.name)
                try publish(pending, metric: metric.name, folder: folder)
                try journal.commitPending(metric: metric.name)
                exported += 1
            }
        }
        await progress?(HealthSyncProgress(label: "Preparing health data", completed: metrics.count, total: metrics.count))
        return exported
    }

    func exportRange(_ range: ExportDateRange, jobID: String, maxFileSizeMiB: Int = 4, progress: (@MainActor @Sendable (HealthSyncProgress) -> Void)? = nil) async throws -> Int {
        try Task.checkCancellation()
        guard (1...60).contains(maxFileSizeMiB) else { throw ExportError.invalidSizeLimit }
        let maxBytes = maxFileSizeMiB * 1_048_576
        let folder = UserDefaults.standard.bool(forKey: "healthDirectEnabled") ? nil : try openFolder()
        defer { folder?.stopAccessingSecurityScopedResource() }
        var journal = try Self.openJournal()
        guard let job = try journal.beginRange(range, id: jobID) else { return 0 }
        var exported = try publishPendingRanges(journal: &journal, folder: folder, maxBytes: maxBytes)
        let predicate = HKQuery.predicateForSamples(withStart: range.start, end: range.end, options: [])
        let dateFormatter = ISO8601DateFormatter()
        dateFormatter.formatOptions = [.withInternetDateTime, .withFractionalSeconds]
        let rangeStart = dateFormatter.string(from: range.start)
        let rangeEnd = dateFormatter.string(from: range.end)
        let uncertain = journal.reconciliationIncomplete

        for (index, metric) in metrics.enumerated() {
            await progress?(HealthSyncProgress(label: "Preparing \(metric.name.replacingOccurrences(of: "-", with: " ").capitalized)", completed: index, total: metrics.count))
            try Task.checkCancellation()
            if journal.activeRange?.completed.contains(metric.name) == true { continue }
            let key = ExportJournal.rangeKey(jobID: job.id, metric: metric.name)
            while true {
                try Task.checkCancellation()
                let anchor: HKQueryAnchor?
                if let data = journal.rangeAnchor(metric: metric.name) {
                    guard let decoded = try NSKeyedUnarchiver.unarchivedObject(ofClass: HKQueryAnchor.self, from: data) else { throw ExportError.incompleteQuery }
                    anchor = decoded
                } else {
                    anchor = nil
                }
                let checkpoint = journal.checkpoint(metric: key)
                let (page, encoded) = try await fitExportPage(maxBytes: maxBytes, initialLimit: min(400_000, max(1_000, maxBytes / 160))) { limit in
                    let (samples, deletions, nextAnchor) = try await self.query(type: metric.type, predicate: predicate, anchor: anchor, limit: limit)
                    guard !samples.isEmpty else {
                        return ((nil as HealthBatch?, nextAnchor, !deletions.isEmpty), Data())
                    }
                    let records = try samples.map { try convertHealthSample($0, metric: metric, formatter: dateFormatter) }
                    let batch = HealthBatch(
                        batchID: UUID().uuidString.lowercased(), streamID: checkpoint?.streamID ?? UUID().uuidString.lowercased(),
                        sequence: (checkpoint?.sequence ?? 0) + 1, previousBatchID: checkpoint?.batchID, createdAt: ISO8601DateFormatter().string(from: Date()),
                        metric: metric.name, samples: records, deletedIDs: [],
                        reconciliationIncomplete: uncertain ? true : nil,
                        rangeStart: rangeStart, rangeEndExclusive: rangeEnd
                    )
                    return ((batch as HealthBatch?, nextAnchor, true), try batch.encoded())
                }
                let (batch, nextAnchor, hasChanges) = page
                guard hasChanges else {
                    try journal.finishRangeMetric(metric.name)
                    break
                }
                let anchorData = try NSKeyedArchiver.archivedData(withRootObject: nextAnchor, requiringSecureCoding: true)
                if let batch {
                    let pending = PendingExport(batch: encoded, batchID: batch.batchID, streamID: batch.streamID, sequence: batch.sequence, anchor: anchorData)
                    try journal.stage(pending, metric: key)
                    try publish(pending, metric: metric.name, folder: folder)
                    try journal.commitRangePending(metric: metric.name)
                    exported += 1
                } else {
                    try journal.advanceRangeAnchor(metric: metric.name, anchor: anchorData)
                }
            }
        }
        try journal.finishRange(expectedMetrics: Set(metrics.map(\.name)))
        await progress?(HealthSyncProgress(label: "Preparing health data", completed: metrics.count, total: metrics.count))
        return exported
    }

    private func openFolder() throws -> URL {
        guard HKHealthStore.isHealthDataAvailable() else { throw ExportError.healthUnavailable }
        guard let bookmark = UserDefaults.standard.data(forKey: "exportFolderBookmark") else { throw ExportError.folderUnavailable }
        var stale = false
        let folder = try URL(resolvingBookmarkData: bookmark, options: [], relativeTo: nil, bookmarkDataIsStale: &stale)
        guard !stale, folder.startAccessingSecurityScopedResource() else { throw ExportError.folderUnavailable }
        guard folderIsAvailable(folder) else {
            folder.stopAccessingSecurityScopedResource()
            throw ExportError.folderUnavailable
        }
        return folder
    }

    static func hasActiveRange() throws -> Bool {
        try openJournal().activeRange != nil
    }

    private static func openJournal() throws -> ExportJournal {
        let support = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask, appropriateFor: nil, create: true)
        try FileManager.default.createDirectory(at: support, withIntermediateDirectories: true)
        return try ExportJournal(url: support.appendingPathComponent("health-export-journal.json"))
    }

    private func publishPendingRanges(journal: inout ExportJournal, folder: URL?, maxBytes: Int) throws -> Int {
        var count = 0
        guard let job = journal.activeRange else { return 0 }
        for metric in metrics {
            let key = ExportJournal.rangeKey(jobID: job.id, metric: metric.name)
            guard let pending = journal.pending(metric: key) else { continue }
            guard pending.batch.count <= maxBytes else { throw ExportSizingError.pendingExceedsLimit }
            try publish(pending, metric: metric.name, folder: folder)
            try journal.commitRangePending(metric: metric.name)
            count += 1
        }
        return count
    }

    private func publish(_ pending: PendingExport, metric: String, folder: URL?) throws {
        if let folder {
            try BatchPublisher().publish(pending, metric: metric, to: folder)
        } else {
            let support = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask, appropriateFor: nil, create: true)
            try DirectOutbox(folder: support.appendingPathComponent("health-outbox", isDirectory: true)).enqueue(pending.batch)
        }
    }

    private func query(type: HKSampleType, predicate: NSPredicate?, anchor: HKQueryAnchor?, limit: Int) async throws -> ([HKSample], [HKDeletedObject], HKQueryAnchor) {
        try await withCheckedThrowingContinuation { continuation in
            let query = HKAnchoredObjectQuery(type: type, predicate: predicate, anchor: anchor, limit: limit) { _, samples, deletions, nextAnchor, error in
                if let error { continuation.resume(throwing: error); return }
                guard let samples, let deletions, let nextAnchor else { continuation.resume(throwing: ExportError.incompleteQuery); return }
                continuation.resume(returning: (samples, deletions, nextAnchor))
            }
            store.execute(query)
        }
    }



}

func includeHealthSample(_ sample: HKSample, since start: Date?) -> Bool {
    guard let start else { return true }
    return sample.endDate >= start
}

func convertHealthSample(_ sample: HKSample, metric: Metric, formatter: ISO8601DateFormatter) throws -> HealthRecord {
    if let workout = sample as? HKWorkout, metric.name == "workout" {
        var metadata: [String: HealthMetadataValue] = [:]
        for (key, value) in workout.metadata ?? [:] {
            guard !key.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty && key.unicodeScalars.count <= 256 else { throw ExportError.unexpectedSample }
            if let text = value as? String {
                guard text.unicodeScalars.count <= 4096 else { throw ExportError.unexpectedSample }
                metadata[key] = .text(text)
            } else if let number = value as? NSNumber {
                if CFGetTypeID(number) == CFBooleanGetTypeID() {
                    metadata[key] = .boolean(number.boolValue)
                } else {
                    guard number.doubleValue.isFinite else { throw ExportError.unexpectedSample }
                    metadata[key] = .number(number.doubleValue)
                }
            }
        }
        guard metadata.count <= 128 else { throw ExportError.unexpectedSample }
        let energyType = HKObjectType.quantityType(forIdentifier: .activeEnergyBurned)!
        let distanceIdentifier: HKQuantityTypeIdentifier?
        switch workout.workoutActivityType {
        case .walking, .running, .hiking: distanceIdentifier = .distanceWalkingRunning
        case .cycling: distanceIdentifier = .distanceCycling
        case .swimming: distanceIdentifier = .distanceSwimming
        default: distanceIdentifier = nil
        }
        let distance = distanceIdentifier.flatMap { HKObjectType.quantityType(forIdentifier: $0) }
            .flatMap { workout.statistics(for: $0)?.sumQuantity()?.doubleValue(for: .meter()) }
            ?? workout.totalDistance?.doubleValue(for: .meter())
        let energy = workout.statistics(for: energyType)?.sumQuantity()?.doubleValue(for: .kilocalorie())
            ?? workout.totalEnergyBurned?.doubleValue(for: .kilocalorie())
        return HealthRecord(id: workout.uuid.uuidString.lowercased(), start: formatter.string(from: workout.startDate), end: formatter.string(from: workout.endDate), value: nil, category: nil, unit: nil, sourceName: workout.sourceRevision.source.name, sourceBundleID: workout.sourceRevision.source.bundleIdentifier, timezone: workout.metadata?[HKMetadataKeyTimeZone] as? String, activityType: workout.workoutActivityType.rawValue, durationSeconds: workout.duration, distanceMeters: distance, activeEnergyKilocalories: energy, metadata: metadata.isEmpty ? nil : metadata)
    }
    if #available(iOS 18.0, macOS 15.0, *), let mood = sample as? HKStateOfMind, metric.name == "state-of-mind" {
        return HealthRecord(id: mood.uuid.uuidString.lowercased(), start: formatter.string(from: mood.startDate), end: formatter.string(from: mood.endDate), value: mood.valence, category: mood.kind.rawValue, unit: "valence", sourceName: mood.sourceRevision.source.name, sourceBundleID: mood.sourceRevision.source.bundleIdentifier, timezone: mood.metadata?[HKMetadataKeyTimeZone] as? String, labels: mood.labels.map(\.rawValue), associations: mood.associations.map(\.rawValue))
    }
    let value: Double?
    let category: Int?
    if let sample = sample as? HKQuantitySample, let unit = metric.unit {
        value = sample.quantity.doubleValue(for: unit)
        category = nil
    } else if let sample = sample as? HKCategorySample {
        value = nil
        category = sample.value
    } else { throw ExportError.unexpectedSample }
    return HealthRecord(id: sample.uuid.uuidString.lowercased(), start: formatter.string(from: sample.startDate), end: formatter.string(from: sample.endDate), value: value, category: category, unit: metric.unitName, sourceName: sample.sourceRevision.source.name, sourceBundleID: sample.sourceRevision.source.bundleIdentifier, timezone: sample.metadata?[HKMetadataKeyTimeZone] as? String)
}
