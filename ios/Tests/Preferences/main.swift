import Foundation

let suite = "talos.health.test.\(UUID().uuidString)"
let defaults = UserDefaults(suiteName: suite)!
defer { defaults.removePersistentDomain(forName: suite) }
defaults.set(5, forKey: "healthMaxFileSizeMiB")
applyFileSizeDefault(defaults)
precondition(defaults.integer(forKey: "healthMaxFileSizeMiB") == 4)
defaults.set(7, forKey: "healthMaxFileSizeMiB")
applyFileSizeDefault(defaults)
precondition(defaults.integer(forKey: "healthMaxFileSizeMiB") == 7, "Later changes must be retained")
print("Default file size is applied only once")
