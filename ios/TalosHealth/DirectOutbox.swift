import Foundation

struct OutboxItem {
    let id: String
    let metric: String
    let stream: String
    let sequence: Int
    let file: URL
}

enum OutboxError: LocalizedError {
    case invalidBatch, conflict
    var errorDescription: String? { "A queued health batch needs review." }
}

struct DirectOutbox {
    let folder: URL

    private func item(_ data: Data, file: URL) throws -> OutboxItem {
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = object["batch_id"] as? String, let uuid = UUID(uuidString: id),
              let stream = object["stream_id"] as? String, UUID(uuidString: stream) != nil,
              let metric = object["metric"] as? String,
              ["steps", "sleep", "walking-running-distance", "blood-oxygen", "mindful-session", "state-of-mind", "heart-rate", "resting-heart-rate", "heart-rate-variability", "workout"].contains(metric),
              let sequence = object["sequence"] as? Int, sequence > 0,
              uuid.uuidString.lowercased() == id.lowercased() else { throw OutboxError.invalidBatch }
        return OutboxItem(id: id.lowercased(), metric: metric, stream: stream.lowercased(), sequence: sequence, file: file)
    }

    func enqueue(_ data: Data) throws {
        let candidate = try item(data, file: folder)
        try FileManager.default.createDirectory(at: folder, withIntermediateDirectories: true,
            attributes: [.protectionKey: FileProtectionType.completeUntilFirstUserAuthentication])
        let target = folder.appendingPathComponent(candidate.id + ".json")
        if FileManager.default.fileExists(atPath: target.path) {
            guard try Data(contentsOf: target) == data else { throw OutboxError.conflict }
        } else {
            try data.write(to: target, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
        }
    }

    func pending() throws -> [OutboxItem] {
        guard FileManager.default.fileExists(atPath: folder.path) else { return [] }
        let files = try FileManager.default.contentsOfDirectory(at: folder, includingPropertiesForKeys: nil)
        for file in files where file.pathExtension == "wire" {
            let original = file.deletingPathExtension()
            guard original.pathExtension == "json", UUID(uuidString: original.deletingPathExtension().lastPathComponent) != nil,
                  !FileManager.default.fileExists(atPath: original.path) else { continue }
            try FileManager.default.removeItem(at: file)
        }
        return try files
            .filter { $0.pathExtension == "json" }
            .map { try item(Data(contentsOf: $0), file: $0) }
            .sorted { ($0.metric, $0.stream, $0.sequence) < ($1.metric, $1.stream, $1.sequence) }
    }

    func remove(_ item: OutboxItem, matching data: Data) throws {
        guard item.file.deletingLastPathComponent().standardizedFileURL.path == folder.standardizedFileURL.path,
              item.file.lastPathComponent == item.id + ".json",
              try Data(contentsOf: item.file) == data else { throw OutboxError.conflict }
        try FileManager.default.removeItem(at: item.file)
    }
}
