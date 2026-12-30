import Foundation

func applyFileSizeDefault(_ defaults: UserDefaults) {
    guard !defaults.bool(forKey: "healthDefault4Applied") else { return }
    defaults.set(4, forKey: "healthMaxFileSizeMiB")
    defaults.set(true, forKey: "healthDefault4Applied")
}

enum ExportSizingError: LocalizedError {
    case oversizedItem
    case pendingExceedsLimit

    var errorDescription: String? {
        switch self {
        case .oversizedItem: return "One health record is larger than the selected file limit. Increase the limit and try again."
        case .pendingExceedsLimit: return "A pending file exceeds the selected limit. Increase the limit temporarily to finish syncing it."
        }
    }
}

func fitExportPage<T>(
    maxBytes: Int,
    initialLimit: Int,
    fetch: (Int) async throws -> (T, Data)
) async throws -> (T, Data) {
    var limit = max(1, initialLimit)
    while true {
        let result = try await fetch(limit)
        if result.1.count <= maxBytes { return result }
        guard limit > 1 else { throw ExportSizingError.oversizedItem }
        let estimated = Int(Double(limit) * Double(maxBytes) / Double(result.1.count) * 0.95)
        limit = max(1, min(limit - 1, estimated))
    }
}
