import Foundation

@main
struct FolderTests {
    static func main() async {
        let access = FolderAccess()
        do {
            _ = try await access.folderName(from: Data("invalid bookmark".utf8))
            fatalError("An invalid bookmark must not be treated as available")
        } catch {}
        print("Invalid folder bookmark is reported")

        let suite = "talos.health.folder.test.\(UUID().uuidString)"
        let defaults = UserDefaults(suiteName: suite)!
        defer { defaults.removePersistentDomain(forName: suite) }
        let previousSuccess = "Exported 3 files locally · Nov 20, 2026 at 8:01 AM"
        defaults.set(previousSuccess, forKey: "healthLocalExportStatus")
        preserveLegacyFolderExportStatus(defaults)
        defaults.set("Export failed: Folder is unavailable.", forKey: "healthLocalExportStatus")
        preserveLegacyFolderExportStatus(defaults)
        defaults.set("No new files to export.", forKey: "healthLocalExportStatus")
        preserveLegacyFolderExportStatus(defaults)
        precondition(defaults.string(forKey: "healthLegacyFolderExportStatus") == previousSuccess)
        print("The previous folder export survives upgrade, failure, and an empty sync")
    }
}
