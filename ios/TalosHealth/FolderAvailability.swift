import Foundation

func folderIsAvailable(_ url: URL) -> Bool {
    guard (try? url.checkResourceIsReachable()) == true else { return false }
    return (try? url.resourceValues(forKeys: [.isDirectoryKey]).isDirectory) == true
}

enum FolderAccessError: LocalizedError {
    case unavailable

    var errorDescription: String? { "Folder access is unavailable. Choose the folder again." }
}

actor FolderAccess {
    func bookmark(for url: URL) throws -> Data {
        guard url.startAccessingSecurityScopedResource() else { throw FolderAccessError.unavailable }
        defer { url.stopAccessingSecurityScopedResource() }
        guard folderIsAvailable(url) else { throw FolderAccessError.unavailable }
        return try url.bookmarkData(options: [], includingResourceValuesForKeys: nil, relativeTo: nil)
    }

    func folderName(from bookmark: Data) throws -> String {
        var stale = false
        let url = try URL(resolvingBookmarkData: bookmark, options: [], relativeTo: nil, bookmarkDataIsStale: &stale)
        guard !stale, url.startAccessingSecurityScopedResource() else { throw FolderAccessError.unavailable }
        defer { url.stopAccessingSecurityScopedResource() }
        guard folderIsAvailable(url) else { throw FolderAccessError.unavailable }
        return url.lastPathComponent
    }
}

func preserveLegacyFolderExportStatus(_ defaults: UserDefaults) {
    guard !defaults.bool(forKey: "healthDirectEnabled"),
          defaults.double(forKey: "healthLastFolderExport") == 0,
          defaults.string(forKey: "healthLegacyFolderExportStatus") == nil,
          let status = defaults.string(forKey: "healthLocalExportStatus"),
          status.hasPrefix("Exported "), status.contains(" files locally · ") else { return }
    // The original timestamp was formatted in the locale in use at export time.
    defaults.set(status, forKey: "healthLegacyFolderExportStatus")
}
