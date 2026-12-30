import Foundation

struct ExportCheckpoint: Codable {
    let batchID: String
    let streamID: String
    let sequence: Int
    let anchor: Data
}

struct PendingExport: Codable {
    let batch: Data
    let batchID: String
    let streamID: String
    let sequence: Int
    let anchor: Data
}

struct RangeExportJob: Codable {
    let id: String
    let start: Date
    let end: Date
    var anchors: [String: Data] = [:]
    var completed: Set<String> = []
}

private struct RetiredSync: Codable {
    let checkpoints: [String: ExportCheckpoint]
    let pending: [String: PendingExport]
}

private struct JournalState: Codable {
    var checkpoints: [String: ExportCheckpoint] = [:]
    var pending: [String: PendingExport] = [:]
    var reconciliationIncomplete: Bool?
    var rangeJob: RangeExportJob?
    var lastCompletedRangeID: String?
    var syncStart: Date?
    var freshSyncID: String?
    var scanAnchors: [String: Data]?
    var retiredSyncs: [RetiredSync]?
}

enum JournalError: LocalizedError {
    case pendingAlreadyExists
    case pendingNotFound
    case pendingMustBePublished
    case differentRangeInProgress
    case rangeNotFound
    case rangeIncomplete

    var errorDescription: String? {
        switch self {
        case .pendingAlreadyExists: return "An export is already waiting to be saved."
        case .pendingNotFound: return "The pending export could not be found."
        case .pendingMustBePublished: return "Sync pending exports before re-exporting history."
        case .differentRangeInProgress: return "Finish the previous date-range export before starting a different range."
        case .rangeNotFound: return "The date-range export could not be resumed."
        case .rangeIncomplete: return "The date-range export has not finished all categories."
        }
    }
}

struct ExportJournal {
    private let url: URL
    private var state: JournalState

    init(url: URL) throws {
        self.url = url
        if FileManager.default.fileExists(atPath: url.path) {
            state = try JSONDecoder().decode(JournalState.self, from: Data(contentsOf: url))
        } else {
            state = JournalState()
        }
    }

    func checkpoint(metric: String) -> ExportCheckpoint? { state.checkpoints[metric] }
    func pending(metric: String) -> PendingExport? { state.pending[metric] }
    var reconciliationIncomplete: Bool { state.reconciliationIncomplete ?? true }
    var activeRange: RangeExportJob? { state.rangeJob }
    var syncStart: Date? { state.syncStart }
    var retiredPendingCount: Int { (state.retiredSyncs ?? []).reduce(0) { $0 + $1.pending.count } }
    func scanAnchor(metric: String) -> Data? { state.scanAnchors?[metric] }

    mutating func beginFreshSync(from start: Date, id: String) throws {
        if state.freshSyncID == id {
            guard state.syncStart == start else { throw JournalError.differentRangeInProgress }
            return
        }
        guard state.rangeJob == nil else { throw JournalError.differentRangeInProgress }
        var next = state
        let checkpoints = next.checkpoints.filter { !$0.key.hasPrefix("range/") }
        let pending = next.pending.filter { !$0.key.hasPrefix("range/") }
        if !checkpoints.isEmpty || !pending.isEmpty {
            var retired = next.retiredSyncs ?? []
            retired.append(RetiredSync(checkpoints: checkpoints, pending: pending))
            next.retiredSyncs = retired
        }
        next.checkpoints = next.checkpoints.filter { $0.key.hasPrefix("range/") }
        next.pending = next.pending.filter { $0.key.hasPrefix("range/") }
        next.syncStart = start
        next.freshSyncID = id
        next.scanAnchors = [:]
        next.reconciliationIncomplete = true
        try persist(next)
        state = next
    }

    mutating func advanceScan(metric: String, anchor: Data) throws {
        guard state.pending[metric] == nil else { throw JournalError.pendingMustBePublished }
        var next = state
        next.scanAnchors?[metric] = anchor
        try persist(next)
        state = next
    }

    static func rangeKey(jobID: String, metric: String) -> String { "range/\(jobID)/\(metric)" }

    mutating func beginRange(_ range: ExportDateRange, id: String) throws -> RangeExportJob? {
        if let active = state.rangeJob {
            guard active.id == id, active.start == range.start, active.end == range.end else { throw JournalError.differentRangeInProgress }
            return active
        }
        if state.lastCompletedRangeID == id { return nil }
        let job = RangeExportJob(id: id, start: range.start, end: range.end)
        var next = state
        next.rangeJob = job
        try persist(next)
        state = next
        return job
    }

    func rangeAnchor(metric: String) -> Data? { state.rangeJob?.anchors[metric] }

    mutating func advanceRangeAnchor(metric: String, anchor: Data) throws {
        guard state.rangeJob != nil else { throw JournalError.rangeNotFound }
        var next = state
        next.rangeJob?.anchors[metric] = anchor
        try persist(next)
        state = next
    }

    mutating func commitRangePending(metric: String) throws {
        guard let job = state.rangeJob else { throw JournalError.rangeNotFound }
        let key = Self.rangeKey(jobID: job.id, metric: metric)
        guard let pending = state.pending[key] else { throw JournalError.pendingNotFound }
        var next = state
        next.checkpoints[key] = ExportCheckpoint(batchID: pending.batchID, streamID: pending.streamID, sequence: pending.sequence, anchor: pending.anchor)
        next.rangeJob?.anchors[metric] = pending.anchor
        next.pending.removeValue(forKey: key)
        try persist(next)
        state = next
    }

    mutating func finishRangeMetric(_ metric: String) throws {
        guard state.rangeJob != nil else { throw JournalError.rangeNotFound }
        var next = state
        next.rangeJob?.completed.insert(metric)
        try persist(next)
        state = next
    }

    mutating func finishRange(expectedMetrics: Set<String>) throws {
        guard let job = state.rangeJob else { throw JournalError.rangeNotFound }
        guard job.completed.isSuperset(of: expectedMetrics) else { throw JournalError.rangeIncomplete }
        let prefix = "range/\(job.id)/"
        guard !state.pending.keys.contains(where: { $0.hasPrefix(prefix) }) else { throw JournalError.pendingMustBePublished }
        var next = state
        next.checkpoints = next.checkpoints.filter { !$0.key.hasPrefix(prefix) }
        next.lastCompletedRangeID = job.id
        next.rangeJob = nil
        try persist(next)
        state = next
    }

    mutating func beginReconciliation() throws {
        guard state.pending.isEmpty else { throw JournalError.pendingMustBePublished }
        var next = state
        next.checkpoints = next.checkpoints.filter { $0.key.hasPrefix("range/") }
        next.syncStart = nil
        next.freshSyncID = nil
        next.scanAnchors = nil
        next.reconciliationIncomplete = true
        try persist(next)
        state = next
    }

    mutating func stage(_ pending: PendingExport, metric: String) throws {
        guard state.pending[metric] == nil else { throw JournalError.pendingAlreadyExists }
        var next = state
        next.pending[metric] = pending
        try persist(next)
        state = next
    }

    mutating func commitPending(metric: String) throws {
        guard let pending = state.pending[metric] else { throw JournalError.pendingNotFound }
        var next = state
        next.checkpoints[metric] = ExportCheckpoint(
            batchID: pending.batchID, streamID: pending.streamID,
            sequence: pending.sequence, anchor: pending.anchor
        )
        next.pending.removeValue(forKey: metric)
        if next.syncStart != nil { next.scanAnchors?[metric] = pending.anchor }
        try persist(next)
        state = next
    }

    private func persist(_ next: JournalState) throws {
        let data = try JSONEncoder().encode(next)
        try data.write(to: url, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
    }
}
