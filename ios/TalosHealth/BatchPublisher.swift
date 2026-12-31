import Foundation

enum BatchPublicationError: LocalizedError {
    case conflict, invalidBatch

    var errorDescription: String? {
        switch self {
        case .conflict: return "An export file already exists with different contents."
        case .invalidBatch: return "The pending export is invalid and needs review."
        }
    }
}

struct BatchPublisher {
    func publish(_ pending: PendingExport, metric: String, to folder: URL) throws {
        guard let envelope = try JSONSerialization.jsonObject(with: pending.batch) as? [String: Any],
              let createdAt = envelope["created_at"] as? String,
              let date = ISO8601DateFormatter().date(from: createdAt) else { throw BatchPublicationError.invalidBatch }
        let formatter = DateFormatter()
        formatter.locale = Locale(identifier: "en_US_POSIX")
        formatter.timeZone = TimeZone(secondsFromGMT: 0)
        formatter.dateFormat = "yyyy-MM-dd"
        let basename = "apple-health-v1-\(formatter.string(from: date))-\(metric)-\(pending.batchID)"
        let legacy = folder.appendingPathComponent(basename + ".md")
        if FileManager.default.fileExists(atPath: legacy.path) {
            var error: NSError?
            var readError: Error?
            NSFileCoordinator().coordinate(readingItemAt: legacy, options: [], error: &error) { url in
                do {
                    guard try Data(contentsOf: url) == pending.batch else { throw BatchPublicationError.conflict }
                } catch { readError = error }
            }
            if let error = error ?? readError as NSError? { throw error }
            return
        }
        let destination = folder.appendingPathComponent(basename + ".json")
        var coordinationError: NSError?
        var writeError: Error?
        NSFileCoordinator().coordinate(writingItemAt: destination, options: .forReplacing, error: &coordinationError) { url in
            do {
                if FileManager.default.fileExists(atPath: url.path) {
                    guard try Data(contentsOf: url) == pending.batch else { throw BatchPublicationError.conflict }
                } else {
                    try pending.batch.write(to: url, options: .atomic)
                }
            } catch { writeError = error }
        }
        if let error = coordinationError ?? writeError as NSError? { throw error }
    }
}
