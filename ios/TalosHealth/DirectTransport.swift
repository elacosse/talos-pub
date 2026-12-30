import CryptoKit
import Foundation
import Security

struct DirectCredentials {
    let endpoint: URL
    let token: String

    init(address: String, token: String) throws {
        guard var parts = URLComponents(string: address), parts.scheme?.lowercased() == "https",
              let host = parts.host?.lowercased(), host.hasSuffix(".ts.net"), host.split(separator: ".").count >= 3,
              parts.user == nil, parts.password == nil, parts.query == nil, parts.fragment == nil,
              (parts.path.isEmpty || parts.path == "/"), token.utf8.count >= 32,
              token.utf8.allSatisfy({ $0 >= 33 && $0 <= 126 }) else { throw DirectError.invalidSettings }
        parts.path = "/v1/batches"
        guard let endpoint = parts.url else { throw DirectError.invalidSettings }
        self.endpoint = endpoint
        self.token = token
    }

    func targetsSameServer(as other: DirectCredentials) -> Bool {
        endpoint.host?.lowercased() == other.endpoint.host?.lowercased()
            && (endpoint.port ?? 443) == (other.endpoint.port ?? 443)
    }
}

enum DirectError: LocalizedError {
    case invalidSettings, keychain, rejected, invalidReceipt
    var errorDescription: String? {
        switch self {
        case .invalidSettings: return "Use your private Tailscale HTTPS address and pairing key."
        case .keychain: return "The pairing key could not be accessed."
        case .rejected: return "The server did not accept a batch. It remains queued."
        case .invalidReceipt: return "The server response could not be verified. The batch remains queued."
        }
    }
}

func directDeliveryStatus(_ error: Error) -> String {
    if let error = error as? URLError {
        switch error.code {
        case .cannotFindHost, .dnsLookupFailed, .cannotConnectToHost:
            return "Could not reach the sync server. Check that Tailscale is connected. Files are queued to retry."
        case .timedOut:
            return "Sending timed out. Check that Tailscale is connected. Files are queued to retry."
        case .notConnectedToInternet, .networkConnectionLost:
            return "No internet connection. Files are queued to retry."
        default:
            break
        }
    }
    if let error = error as? DirectError {
        switch error {
        case .rejected:
            return "The server could not accept a batch. Files are queued to retry."
        case .keychain, .invalidSettings:
            return "Check your Sync server settings and pairing key. Files are queued to retry."
        case .invalidReceipt:
            break
        }
    }
    return "Waiting to send to the server. Files are queued to retry."
}

struct DirectKeychain {
    private let account = "local.talos.health.receiver"
    func save(_ token: String) throws {
        let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrAccount as String: account]
        let attributes: [String: Any] = [kSecValueData as String: Data(token.utf8),
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly]
        let status = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
        if status == errSecItemNotFound {
            var add = query
            for (key, value) in attributes { add[key] = value }
            guard SecItemAdd(add as CFDictionary, nil) == errSecSuccess else { throw DirectError.keychain }
        } else if status != errSecSuccess { throw DirectError.keychain }
    }
    func load() throws -> String {
        let query: [String: Any] = [kSecClass as String: kSecClassGenericPassword, kSecAttrAccount as String: account,
            kSecReturnData as String: true, kSecMatchLimit as String: kSecMatchLimitOne]
        var result: CFTypeRef?
        guard SecItemCopyMatching(query as CFDictionary, &result) == errSecSuccess,
              let data = result as? Data, let token = String(data: data, encoding: .utf8) else { throw DirectError.keychain }
        return token
    }
}

final class NoRedirects: NSObject, URLSessionTaskDelegate {
    func urlSession(_ session: URLSession, task: URLSessionTask, willPerformHTTPRedirection response: HTTPURLResponse,
                    newRequest request: URLRequest, completionHandler: @escaping (URLRequest?) -> Void) {
        completionHandler(nil)
    }
}

private struct AcknowledgedRecord: Codable {
    let local: String
    let server: String
}

private struct AcknowledgedState: Codable {
    let endpoint: String
    var records: [String: AcknowledgedRecord]
}

struct AcknowledgedLedger {
    private let file: URL
    private let endpoint: String
    private var records: [String: AcknowledgedRecord]

    init(folder: URL, endpoint: URL) throws {
        self.file = folder.appendingPathComponent("acknowledged.ledger")
        self.endpoint = endpoint.absoluteString
        if FileManager.default.fileExists(atPath: file.path) {
            let state = try JSONDecoder().decode(AcknowledgedState.self, from: Data(contentsOf: file))
            records = state.endpoint == self.endpoint ? state.records : [:]
        } else {
            records = [:]
        }
    }

    private func samples(_ data: Data) throws -> ([String: Any], [[String: Any]]) {
        guard let root = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let samples = root["samples"] as? [[String: Any]] else { throw DirectError.invalidReceipt }
        return (root, samples)
    }

    private func fingerprint(_ sample: [String: Any]) throws -> String {
        let data = try JSONSerialization.data(withJSONObject: sample, options: [.sortedKeys, .withoutEscapingSlashes])
        return SHA256.hash(data: data).map { String(format: "%02x", $0) }.joined()
    }

    func reduced(_ data: Data) throws -> Data {
        var (root, samples) = try samples(data)
        var retained: [[String: Any]] = []
        var references: [[String: String]] = []
        for sample in samples {
            guard let id = sample["id"] as? String else { throw DirectError.invalidReceipt }
            if let record = records[id], try fingerprint(sample) == record.local {
                references.append(["id": id, "fingerprint": record.server])
            } else {
                retained.append(sample)
            }
        }
        guard !references.isEmpty else { return data }
        root["version"] = 2
        root["samples"] = retained
        root["sample_count"] = retained.count
        root["references"] = references
        return try JSONSerialization.data(withJSONObject: root, options: [.sortedKeys, .withoutEscapingSlashes])
    }

    mutating func record(_ data: Data, fingerprints: [String: String]) throws {
        let (_, samples) = try samples(data)
        var indexed: [String: [String: Any]] = [:]
        for sample in samples {
            guard let id = sample["id"] as? String, indexed[id] == nil else { throw DirectError.invalidReceipt }
            indexed[id] = sample
        }
        for (id, server) in fingerprints {
            guard let sample = indexed[id], server.count == 64,
                  server.utf8.allSatisfy({ (48...57).contains($0) || (97...102).contains($0) }) else { throw DirectError.invalidReceipt }
            records[id] = AcknowledgedRecord(local: try fingerprint(sample), server: server)
        }
        let overflow = max(0, records.count - 100_000)
        for key in records.keys.sorted().prefix(overflow) { records.removeValue(forKey: key) }
        let state = AcknowledgedState(endpoint: endpoint, records: records)
        let encoded = try JSONEncoder().encode(state)
        try encoded.write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
    }
}

private func wireFile(_ item: OutboxItem) -> URL {
    item.file.appendingPathExtension("wire")
}

func prepareWire(_ item: OutboxItem, ledger: AcknowledgedLedger, referencesSupported: Bool) throws -> Data {
    let file = wireFile(item)
    if FileManager.default.fileExists(atPath: file.path) {
        let data = try Data(contentsOf: file)
        guard let root = try JSONSerialization.jsonObject(with: data) as? [String: Any],
              let version = root["version"] as? Int else { throw DirectError.invalidReceipt }
        if version == 2 && !referencesSupported { throw DirectError.rejected }
        return data
    }
    let original = try Data(contentsOf: item.file)
    let payload = referencesSupported ? try ledger.reduced(original) : original
    try payload.write(to: file, options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
    return payload
}

func restoreFullWire(_ item: OutboxItem) throws -> Data {
    let original = try Data(contentsOf: item.file)
    try original.write(to: wireFile(item), options: [.atomic, .completeFileProtectionUntilFirstUserAuthentication])
    return original
}

struct DirectTransport {
    let outbox: DirectOutbox
    let credentials: DirectCredentials
    var configuration: URLSessionConfiguration = .ephemeral

    private func supportsReferences(_ session: URLSession) async throws -> Bool {
        var request = URLRequest(url: credentials.endpoint.deletingLastPathComponent().appendingPathComponent("capabilities"))
        request.setValue("Bearer " + credentials.token, forHTTPHeaderField: "Authorization")
        do {
            let (data, response) = try await session.data(for: request)
            guard let response = response as? HTTPURLResponse, response.statusCode == 200,
                  let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else { return false }
            return object["reference_batches"] as? Int == 1
        } catch let error as URLError {
            throw error
        } catch {
            return false
        }
    }

    func sendPending(progress: (@MainActor @Sendable (Int, Int) -> Void)? = nil) async throws -> Int {
        let config = configuration
        config.timeoutIntervalForRequest = 30
        config.timeoutIntervalForResource = 120
        let session = URLSession(configuration: config, delegate: NoRedirects(), delegateQueue: nil)
        defer { session.invalidateAndCancel() }
        var count = 0
        var blockedStreams: Set<String> = []
        let items = try outbox.pending()
        guard !items.isEmpty else { return 0 }
        await progress?(0, items.count)
        let compatible = try await supportsReferences(session)
        var ledger = try AcknowledgedLedger(folder: outbox.folder, endpoint: credentials.endpoint)
        for item in items {
            try Task.checkCancellation()
            if blockedStreams.contains(item.stream) { continue }
            let original = try Data(contentsOf: item.file)
            var payload = try prepareWire(item, ledger: ledger, referencesSupported: compatible)
            var request = URLRequest(url: credentials.endpoint)
            request.httpMethod = "POST"
            request.setValue("application/json", forHTTPHeaderField: "Content-Type")
            request.setValue("Bearer " + credentials.token, forHTTPHeaderField: "Authorization")
            if compatible { request.setValue("fingerprints-v1", forHTTPHeaderField: "X-Talos-Receipt") }
            var (data, response) = try await session.upload(for: request, from: payload)
            if compatible, let http = response as? HTTPURLResponse, http.statusCode == 409,
               let error = try? JSONSerialization.jsonObject(with: data) as? [String: String],
               error["error"] == "references unavailable" {
                payload = try restoreFullWire(item)
                (data, response) = try await session.upload(for: request, from: payload)
            }
            if let response = response as? HTTPURLResponse, response.statusCode == 409 {
                blockedStreams.insert(item.stream)
                continue
            }
            guard let response = response as? HTTPURLResponse, [200, 201].contains(response.statusCode) else { throw DirectError.rejected }
            let expectedHash = SHA256.hash(data: payload).map { String(format: "%02x", $0) }.joined()
            guard let receipt = try JSONSerialization.jsonObject(with: data) as? [String: Any],
                  receipt["batch_id"] as? String == item.id, receipt["sha256"] as? String == expectedHash,
                  let status = receipt["status"] as? String,
                  ["imported", "already imported"].contains(status) else { throw DirectError.invalidReceipt }
            if let fingerprints = receipt["fingerprints"] as? [String: String], !fingerprints.isEmpty {
                try ledger.record(original, fingerprints: fingerprints)
            }
            try outbox.remove(item, matching: original)
            let wire = wireFile(item)
            if FileManager.default.fileExists(atPath: wire.path) { try FileManager.default.removeItem(at: wire) }
            count += 1
            await progress?(count, items.count)
        }
        if !blockedStreams.isEmpty { throw DirectError.rejected }
        return count
    }
}
