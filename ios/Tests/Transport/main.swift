import CryptoKit
import Foundation

@MainActor final class ProgressLog {
    var events: [(Int, Int)] = []
}

final class MockProtocol: URLProtocol {
    static var status = 500
    static var body = Data()
    static var responses: [Int] = []
    static var bodies: [Data] = []
    static var capability = false
    static var offline = false
    override class func canInit(with request: URLRequest) -> Bool { true }
    override class func canonicalRequest(for request: URLRequest) -> URLRequest { request }
    override func startLoading() {
        if Self.offline {
            client?.urlProtocol(self, didFailWithError: URLError(.notConnectedToInternet))
            return
        }
        let isCapability = Self.capability && request.url?.path.hasSuffix("/capabilities") == true
        let code = isCapability ? 200 : (Self.responses.isEmpty ? Self.status : Self.responses.removeFirst())
        let response = HTTPURLResponse(url: request.url!, statusCode: code, httpVersion: nil, headerFields: nil)!
        client?.urlProtocol(self, didReceive: response, cacheStoragePolicy: .notAllowed)
        let body = isCapability ? Data("{\"reference_batches\":1}".utf8) : (Self.bodies.isEmpty ? Self.body : Self.bodies.removeFirst())
        client?.urlProtocol(self, didLoad: body)
        client?.urlProtocolDidFinishLoading(self)
    }
    override func stopLoading() {}
}

@main struct TestTransport {
    static func main() async throws {
        let token = String(repeating: "a", count: 40)
        for invalid in ["http://example.ts.net", "https://example.com", "https://example.ts.net/path", "https://u:p@example.ts.net"] {
            do { _ = try DirectCredentials(address: invalid, token: token); fatalError("unsafe URL accepted") } catch {}
        }
        let credentials = try DirectCredentials(address: "https://host.example.ts.net:8443", token: token)
        let rotatedToken = String(repeating: "b", count: 40)
        let sameServer = try DirectCredentials(address: "HTTPS://HOST.example.ts.net:8443/", token: rotatedToken)
        let otherServer = try DirectCredentials(address: "https://other.example.ts.net:8443", token: token)
        let otherPort = try DirectCredentials(address: "https://host.example.ts.net", token: token)
        let explicitHTTPS = try DirectCredentials(address: "https://host.example.ts.net:443/", token: token)
        precondition(credentials.targetsSameServer(as: sameServer))
        precondition(!credentials.targetsSameServer(as: otherServer))
        precondition(!credentials.targetsSameServer(as: otherPort))
        precondition(otherPort.targetsSameServer(as: explicitHTTPS))
        let ledgerRoot = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        try FileManager.default.createDirectory(at: ledgerRoot, withIntermediateDirectories: true)
        defer { try? FileManager.default.removeItem(at: ledgerRoot) }
        let sampleID = "de305d54-75b4-431b-adb2-eb6b9e546020"
        let originalBatch = Data("{\"version\":1,\"batch_id\":\"de305d54-75b4-431b-adb2-eb6b9e546014\",\"stream_id\":\"fd305d54-75b4-431b-adb2-eb6b9e546014\",\"sequence\":1,\"metric\":\"steps\",\"samples\":[{\"id\":\"\(sampleID)\",\"value\":42}],\"sample_count\":1,\"deleted_ids\":[\"keep-deletion\"]}".utf8)
        var ledger = try AcknowledgedLedger(folder: ledgerRoot, endpoint: credentials.endpoint)
        let initial = try ledger.reduced(originalBatch)
        precondition(initial == originalBatch)
        try ledger.record(originalBatch, fingerprints: [sampleID: String(repeating: "f", count: 64)])
        ledger = try AcknowledgedLedger(folder: ledgerRoot, endpoint: credentials.endpoint)
        let compact = try JSONSerialization.jsonObject(with: ledger.reduced(originalBatch)) as! [String: Any]
        precondition(compact["version"] as? Int == 2 && compact["sample_count"] as? Int == 0)
        precondition((compact["references"] as? [[String: String]])?.first?["id"] == sampleID)
        precondition(compact["deleted_ids"] as? [String] == ["keep-deletion"])
        let changed = Data(String(decoding: originalBatch, as: UTF8.self).replacingOccurrences(of: "42", with: "43").utf8)
        let changedResult = try ledger.reduced(changed)
        precondition(changedResult == changed)
        let different = try AcknowledgedLedger(folder: ledgerRoot, endpoint: URL(string: "https://other.example.ts.net:8443")!)
        let otherResult = try different.reduced(originalBatch)
        precondition(otherResult == originalBatch)
        let wireOutbox = DirectOutbox(folder: ledgerRoot)
        try wireOutbox.enqueue(originalBatch)
        let wireItem = try wireOutbox.pending()[0]
        let wire = try prepareWire(wireItem, ledger: ledger, referencesSupported: true)
        let retriedWire = try prepareWire(wireItem, ledger: different, referencesSupported: true)
        precondition(wire == retriedWire, "A retry must use exactly the original wire representation")
        do { _ = try prepareWire(wireItem, ledger: different, referencesSupported: false); fatalError("A downgraded receiver must not receive a reference batch") } catch {}
        let fallback = try restoreFullWire(wireItem)
        precondition(fallback == originalBatch)
        let retriedFull = try prepareWire(wireItem, ledger: ledger, referencesSupported: true)
        precondition(retriedFull == originalBatch, "A missing reference fallback must survive retry")
        try FileManager.default.removeItem(at: wireItem.file.appendingPathExtension("wire"))
        let firstFull = try prepareWire(wireItem, ledger: different, referencesSupported: true)
        let repeatedFull = try prepareWire(wireItem, ledger: ledger, referencesSupported: true)
        precondition(firstFull == originalBatch && repeatedFull == originalBatch, "A lost full-batch receipt must not change its retry")
        try wireOutbox.remove(wireItem, matching: originalBatch)
        _ = try wireOutbox.pending()
        precondition(!FileManager.default.fileExists(atPath: wireItem.file.appendingPathExtension("wire").path), "Orphaned wire data must be removed")
        let delegate = NoRedirects()
        let original = URLRequest(url: credentials.endpoint)
        let task = URLSession.shared.dataTask(with: original)
        let redirect = HTTPURLResponse(url: credentials.endpoint, statusCode: 307, httpVersion: nil, headerFields: nil)!
        var allowedRedirect: URLRequest? = original
        delegate.urlSession(URLSession.shared, task: task, willPerformHTTPRedirection: redirect,
                            newRequest: original) { allowedRedirect = $0 }
        precondition(allowedRedirect == nil)
        let root = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        defer { try? FileManager.default.removeItem(at: root) }
        let outbox = DirectOutbox(folder: root)
        let id = "de305d54-75b4-431b-adb2-eb6b9e546014"
        let payload = Data("{\"version\":1,\"batch_id\":\"\(id)\",\"stream_id\":\"fd305d54-75b4-431b-adb2-eb6b9e546014\",\"sequence\":1,\"metric\":\"steps\"}".utf8)
        try outbox.enqueue(payload)
        let config = URLSessionConfiguration.ephemeral
        config.protocolClasses = [MockProtocol.self]
        let transport = DirectTransport(outbox: outbox, credentials: credentials, configuration: config)
        let progress = await MainActor.run { ProgressLog() }
        MockProtocol.offline = true
        do { _ = try await transport.sendPending(progress: { done, total in progress.events.append((done, total)) }); fatalError("offline upload acknowledged") } catch {}
        let offlineProgress = await MainActor.run { progress.events }
        precondition(offlineProgress.count == 1 && offlineProgress[0].0 == 0 && offlineProgress[0].1 == 1)
        let pendingAfterOffline = try DirectOutbox(folder: root).pending()
        precondition(pendingAfterOffline.count == 1, "Offline data must survive a new outbox instance")
        precondition(directDeliveryStatus(URLError(.cannotFindHost)).contains("Tailscale"))
        precondition(directDeliveryStatus(URLError(.dnsLookupFailed)).contains("Tailscale"))
        precondition(directDeliveryStatus(URLError(.cannotConnectToHost)).contains("Tailscale"))
        precondition(directDeliveryStatus(URLError(.timedOut)).contains("timed out"))
        precondition(directDeliveryStatus(URLError(.timedOut)).contains("Tailscale"))
        precondition(directDeliveryStatus(URLError(.notConnectedToInternet)).contains("No internet"))
        precondition(directDeliveryStatus(DirectError.rejected).contains("could not accept"))
        precondition(directDeliveryStatus(DirectError.keychain).contains("pairing key"))
        MockProtocol.offline = false
        do { _ = try await transport.sendPending(); fatalError("failed upload acknowledged") } catch {}
        let pendingAfterError = try outbox.pending()
        precondition(pendingAfterError.count == 1)
        MockProtocol.status = 200
        MockProtocol.body = Data("{}".utf8)
        do { _ = try await transport.sendPending(); fatalError("invalid receipt accepted") } catch {}
        let pendingAfterBadReceipt = try outbox.pending()
        precondition(pendingAfterBadReceipt.count == 1)
        let digest = SHA256.hash(data: payload).map { String(format: "%02x", $0) }.joined()
        MockProtocol.body = Data("{\"batch_id\":\"\(id)\",\"sha256\":\"\(digest)\",\"status\":\"imported\"}".utf8)
        let sent = try await transport.sendPending(progress: { done, total in progress.events.append((done, total)) })
        precondition(sent == 1)
        let deliveredProgress = await MainActor.run { progress.events.last }
        precondition(deliveredProgress?.0 == 1 && deliveredProgress?.1 == 1)
        let remaining = try outbox.pending()
        precondition(remaining.isEmpty)
        let sleepID = "aa305d54-75b4-431b-adb2-eb6b9e546014"
        let sleep = Data("{\"version\":1,\"batch_id\":\"\(sleepID)\",\"stream_id\":\"aa305d54-75b4-431b-adb2-eb6b9e546015\",\"sequence\":1,\"metric\":\"sleep\"}".utf8)
        try outbox.enqueue(sleep)
        try outbox.enqueue(payload)
        MockProtocol.responses = [200, 409, 200]
        do { _ = try await transport.sendPending(); fatalError("blocked stream reported success") } catch {}
        let blocked = try outbox.pending()
        precondition(blocked.count == 1 && blocked[0].id == sleepID, "A blocked stream must not prevent other streams from syncing")
        let recoveryRoot = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString, isDirectory: true)
        defer { try? FileManager.default.removeItem(at: recoveryRoot) }
        let recoveryOutbox = DirectOutbox(folder: recoveryRoot)
        try recoveryOutbox.enqueue(originalBatch)
        var recoveryLedger = try AcknowledgedLedger(folder: recoveryRoot, endpoint: credentials.endpoint)
        try recoveryLedger.record(originalBatch, fingerprints: [sampleID: String(repeating: "f", count: 64)])
        MockProtocol.capability = true
        MockProtocol.responses = [409, 201]
        let fullHash = SHA256.hash(data: originalBatch).map { String(format: "%02x", $0) }.joined()
        MockProtocol.bodies = [Data("{\"error\":\"references unavailable\"}".utf8),
            Data("{\"batch_id\":\"\(id)\",\"sha256\":\"\(fullHash)\",\"status\":\"imported\",\"fingerprints\":{\"\(sampleID)\":\"\(String(repeating: "e", count: 64))\"}}".utf8)]
        let recoveryTransport = DirectTransport(outbox: recoveryOutbox, credentials: credentials, configuration: config)
        let recovered = try await recoveryTransport.sendPending()
        precondition(recovered == 1 && MockProtocol.responses.isEmpty && MockProtocol.bodies.isEmpty,
                     "Missing references must retry with the complete original batch")
        print("Direct transport retains failures and verifies receipts")
    }
}
