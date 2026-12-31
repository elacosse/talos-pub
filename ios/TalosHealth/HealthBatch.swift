import Foundation

struct HealthSyncProgress: Sendable {
    let label: String
    let completed: Int
    let total: Int
}

enum HealthMetadataValue: Codable {
    case text(String)
    case number(Double)
    case boolean(Bool)

    init(from decoder: Decoder) throws {
        let value = try decoder.singleValueContainer()
        if let boolean = try? value.decode(Bool.self) { self = .boolean(boolean) }
        else if let number = try? value.decode(Double.self) { self = .number(number) }
        else { self = .text(try value.decode(String.self)) }
    }

    func encode(to encoder: Encoder) throws {
        var value = encoder.singleValueContainer()
        switch self {
        case .text(let text): try value.encode(text)
        case .number(let number): try value.encode(number)
        case .boolean(let boolean): try value.encode(boolean)
        }
    }
}

struct HealthRecord: Codable {
    let id: String
    let start: String
    let end: String
    let value: Double?
    let category: Int?
    let unit: String?
    let sourceName: String
    let sourceBundleID: String
    let timezone: String?
    var labels: [Int]? = nil
    var associations: [Int]? = nil
    var activityType: UInt? = nil
    var durationSeconds: Double? = nil
    var activeDurationSeconds: Double? = nil
    var distanceMeters: Double? = nil
    var activeEnergyKilocalories: Double? = nil
    var metadata: [String: HealthMetadataValue]? = nil

    enum CodingKeys: String, CodingKey {
        case id, start, end, value, category, unit, timezone, labels, associations, metadata
        case sourceName = "source_name"
        case sourceBundleID = "source_bundle_id"
        case activityType = "activity_type"
        case durationSeconds = "duration_seconds"
        case activeDurationSeconds = "active_duration_seconds"
        case distanceMeters = "distance_m"
        case activeEnergyKilocalories = "active_energy_kcal"
    }
}

struct HealthBatch: Encodable {
    let version = 1
    let batchID: String
    let streamID: String
    let sequence: Int
    let previousBatchID: String?
    let createdAt: String
    let metric: String
    let samples: [HealthRecord]
    let deletedIDs: [String]
    var reconciliationIncomplete: Bool? = nil
    var rangeStart: String? = nil
    var rangeEndExclusive: String? = nil
    var sampleCount: Int { samples.count }
    var deletedCount: Int { deletedIDs.count }

    enum CodingKeys: String, CodingKey {
        case version, sequence, metric, samples
        case batchID = "batch_id"
        case streamID = "stream_id"
        case previousBatchID = "previous_batch_id"
        case createdAt = "created_at"
        case deletedIDs = "deleted_ids"
        case sampleCount = "sample_count"
        case deletedCount = "deleted_count"
        case reconciliationIncomplete = "reconciliation_incomplete"
        case rangeStart = "range_start"
        case rangeEndExclusive = "range_end_exclusive"
    }

    func encoded() throws -> Data {
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.sortedKeys, .withoutEscapingSlashes]
        return try encoder.encode(self)
    }

    func encode(to encoder: Encoder) throws {
        var container = encoder.container(keyedBy: CodingKeys.self)
        try container.encode(version, forKey: .version)
        try container.encode(batchID, forKey: .batchID)
        try container.encode(streamID, forKey: .streamID)
        try container.encode(sequence, forKey: .sequence)
        try container.encodeIfPresent(previousBatchID, forKey: .previousBatchID)
        try container.encode(createdAt, forKey: .createdAt)
        try container.encode(metric, forKey: .metric)
        try container.encode(samples, forKey: .samples)
        try container.encode(deletedIDs, forKey: .deletedIDs)
        try container.encode(sampleCount, forKey: .sampleCount)
        try container.encode(deletedCount, forKey: .deletedCount)
        try container.encodeIfPresent(reconciliationIncomplete, forKey: .reconciliationIncomplete)
        try container.encodeIfPresent(rangeStart, forKey: .rangeStart)
        try container.encodeIfPresent(rangeEndExclusive, forKey: .rangeEndExclusive)
    }
}
