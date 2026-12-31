import Foundation
import BackgroundTasks
import HealthKit
import SwiftUI
import UIKit

@MainActor
final class HealthSyncCoordinator: ObservableObject {
    static let shared = HealthSyncCoordinator()
    @Published private(set) var isRunning = false
    @Published private(set) var progress: HealthSyncProgress?
    private let gate = SyncGate()
    private let pendingKey = "healthPendingChangeToken"

    func sync(reconcile: Bool = false, maxFileSizeMiB: Int) async throws -> Int {
        try await gate.run {
            self.isRunning = true
            defer { self.isRunning = false; self.progress = nil }
            let pendingToken = UserDefaults.standard.string(forKey: self.pendingKey)
            let defaults = UserDefaults.standard
            let freshID = defaults.string(forKey: "healthFreshSyncID")
            let freshStart = freshID.map { (date: Date(timeIntervalSince1970: defaults.double(forKey: "healthFreshSyncStart")), id: $0) }
            let count = try await HealthExporter().sync(reconcile: reconcile && freshStart == nil, freshStart: freshStart, maxFileSizeMiB: maxFileSizeMiB) { [weak self] progress in self?.progress = progress }
            if let freshID, defaults.string(forKey: "healthFreshSyncID") == freshID {
                defaults.removeObject(forKey: "healthFreshSyncID")
                defaults.removeObject(forKey: "healthFreshSyncStart")
            }
            if let pendingToken, pendingToken == UserDefaults.standard.string(forKey: self.pendingKey) {
                UserDefaults.standard.removeObject(forKey: self.pendingKey)
                UserDefaults.standard.removeObject(forKey: "healthBackgroundError")
            }
            await self.finishExport(fileCount: count)
            BackgroundHealthSync.shared.syncSucceeded()
            return count
        }
    }

    func exportRange(_ range: ExportDateRange, jobID: String, maxFileSizeMiB: Int) async throws -> Int {
        try await gate.run {
            self.isRunning = true
            defer { self.isRunning = false; self.progress = nil }
            let count = try await HealthExporter().exportRange(range, jobID: jobID, maxFileSizeMiB: maxFileSizeMiB) { [weak self] progress in self?.progress = progress }
            await self.finishExport(fileCount: count)
            return count
        }
    }

    private func finishExport(fileCount: Int) async {
        let defaults = UserDefaults.standard
        if defaults.bool(forKey: "healthDirectEnabled") {
            await deliver()
        } else {
            if fileCount > 0 {
                defaults.set(Date.now.timeIntervalSince1970, forKey: "healthLastFolderExport")
            }
            defaults.set(fileCount > 0 ? "" : "No new files to export.", forKey: "healthLocalExportStatus")
        }
    }

    private func deliver() async {
        do {
            let support = try FileManager.default.url(for: .applicationSupportDirectory, in: .userDomainMask, appropriateFor: nil, create: true)
            let outbox = DirectOutbox(folder: support.appendingPathComponent("health-outbox", isDirectory: true))
            let address = UserDefaults.standard.string(forKey: "healthDirectAddress") ?? ""
            let credentials = try DirectCredentials(address: address, token: DirectKeychain().load())
            let sent = try await DirectTransport(outbox: outbox, credentials: credentials).sendPending { [weak self] done, total in
                self?.progress = HealthSyncProgress(label: "Sending to server", completed: done, total: total)
            }
            if sent > 0 {
                UserDefaults.standard.set(Date.now.timeIntervalSince1970, forKey: "healthLastDirectImport")
            }
            UserDefaults.standard.set(sent > 0 ? "" : "No files waiting to send.", forKey: "healthLocalExportStatus")
        } catch {
            UserDefaults.standard.set(directDeliveryStatus(error), forKey: "healthLocalExportStatus")
        }
    }
}

@MainActor
final class BackgroundHealthSync {
    static let shared = BackgroundHealthSync()
    private let store = HKHealthStore()
    private var queries: [HKObserverQuery] = []
    private var started = false
    private let coalescer = SyncCoalescer()
    private let pendingKey = "healthPendingChangeToken"
    private let backgroundStatusKey = "healthBackgroundStatus"
    private let taskID = "local.talos.health.refresh"
    private let dueKey = "healthScheduleNextDue"
    private var schedulerRegistered = false
    private var deliveryGeneration = UUID()
    private var registeredFrequency: SyncFrequency?
    private var scheduleChangeTask: Task<Void, Never>?

    private var schedule: SyncSchedule {
        let defaults = UserDefaults.standard
        let frequency = SyncFrequency(rawValue: defaults.string(forKey: "healthScheduleFrequency") ?? "daily") ?? .daily
        let hour = min(23, max(0, defaults.object(forKey: "healthScheduleHour") as? Int ?? 8))
        let minute = min(59, max(0, defaults.object(forKey: "healthScheduleMinute") as? Int ?? 0))
        let weekday = min(7, max(1, defaults.object(forKey: "healthScheduleWeekday") as? Int ?? 1))
        return SyncSchedule(frequency: frequency, hour: hour, minute: minute, weekday: weekday)
    }

    func registerScheduler() {
        guard !schedulerRegistered else { return }
        schedulerRegistered = BGTaskScheduler.shared.register(forTaskWithIdentifier: taskID, using: nil) { task in
            guard let refresh = task as? BGAppRefreshTask else { task.setTaskCompleted(success: false); return }
            Task { @MainActor in BackgroundHealthSync.shared.handleRefresh(refresh) }
        }
        if !schedulerRegistered {
            UserDefaults.standard.set("iOS could not register background scheduling. Use Sync new changes.", forKey: "healthBackgroundError")
        }
    }

    private var types: [HKSampleType] {
        healthMetrics().map(\.type)
    }

    func start() {
        guard !started, UserDefaults.standard.bool(forKey: "healthAccessRequested"),
              HKHealthStore.isHealthDataAvailable() else { return }
        started = true
        for type in types {
            let query = HKObserverQuery(sampleType: type, predicate: nil) { _, completion, error in
                UserDefaults.standard.set(UUID().uuidString, forKey: "healthPendingChangeToken")
                Task { @MainActor in
                    defer { completion() }
                    if let error {
                        UserDefaults.standard.set("Background update is waiting: \(error.localizedDescription)", forKey: "healthBackgroundError")
                    } else {
                        await BackgroundHealthSync.shared.retryIfPending()
                    }
                }
            }
            queries.append(query)
            store.execute(query)
        }
        configureSchedule(reset: false)
    }

    func refreshRegistration() {
        if started { configureSchedule(reset: false) } else { start() }
    }

    func authorizationChanged() {
        for query in queries { store.stop(query) }
        queries.removeAll()
        deliveryGeneration = UUID()
        registeredFrequency = nil
        started = false
        start()
    }

    func scheduleChanged() {
        scheduleChangeTask?.cancel()
        scheduleChangeTask = Task { @MainActor in
            try? await Task.sleep(nanoseconds: 500_000_000)
            guard !Task.isCancelled else { return }
            configureSchedule(reset: true)
        }
    }

    func syncSucceeded() {
        configureNextDue(after: Date())
    }

    private func configureSchedule(reset: Bool) {
        guard started else { return }
        let signature = "\(schedule.frequency.rawValue)|\(schedule.hour)|\(schedule.minute)|\(schedule.weekday)|\(TimeZone.current.identifier)"
        let changed = UserDefaults.standard.string(forKey: "healthScheduleSignature") != signature
        UserDefaults.standard.set(signature, forKey: "healthScheduleSignature")
        if schedule.frequency == .manual {
            deliveryGeneration = UUID()
            BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: taskID)
            UserDefaults.standard.removeObject(forKey: dueKey)
            store.disableAllBackgroundDelivery { _, _ in }
            registeredFrequency = nil
            UserDefaults.standard.set("Background sync is off. Use Sync new changes when you want.", forKey: backgroundStatusKey)
            return
        }
        guard UserDefaults.standard.bool(forKey: "healthDirectEnabled") || UserDefaults.standard.data(forKey: "exportFolderBookmark") != nil else {
            deliveryGeneration = UUID()
            BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: taskID)
            store.disableAllBackgroundDelivery { _, _ in }
            registeredFrequency = nil
            UserDefaults.standard.set("Choose an export folder to enable background sync.", forKey: backgroundStatusKey)
            return
        }
        if registeredFrequency != schedule.frequency {
            let generation = UUID()
            deliveryGeneration = generation
            registeredFrequency = schedule.frequency
            enableDelivery(generation: generation)
        }
        let due = UserDefaults.standard.double(forKey: dueKey)
        if reset || changed || due <= 0 {
            configureNextDue(after: Date())
        } else {
            requestRefresh(at: Date(timeIntervalSince1970: due))
        }
    }

    private func configureNextDue(after date: Date) {
        guard let next = schedule.next(after: date) else {
            UserDefaults.standard.removeObject(forKey: dueKey)
            BGTaskScheduler.shared.cancel(taskRequestWithIdentifier: taskID)
            return
        }
        UserDefaults.standard.set(next.timeIntervalSince1970, forKey: dueKey)
        requestRefresh(at: next)
    }

    private func requestRefresh(at date: Date) {
        guard schedulerRegistered, started, schedule.frequency != .manual else { return }
        guard UserDefaults.standard.bool(forKey: "healthDirectEnabled") || UserDefaults.standard.data(forKey: "exportFolderBookmark") != nil else {
            UserDefaults.standard.set("Choose an export folder to enable background sync.", forKey: "healthBackgroundStatus")
            return
        }
        let request = BGAppRefreshTaskRequest(identifier: taskID)
        request.earliestBeginDate = date
        do {
            try BGTaskScheduler.shared.submit(request)
        } catch {
            UserDefaults.standard.set("iOS could not schedule a background refresh. Use Sync new changes to retry.", forKey: "healthBackgroundError")
        }
    }

    private func enableDelivery(generation: UUID) {
        guard started else { return }
        var remaining = types.count
        var failed = false
        let frequency: HKUpdateFrequency
        switch schedule.frequency {
        case .manual: return
        case .fifteenMinutes, .thirtyMinutes: frequency = .immediate
        case .hourly: frequency = .hourly
        case .daily: frequency = .daily
        case .weekly: frequency = .weekly
        }
        for type in types {
            store.enableBackgroundDelivery(for: type, frequency: frequency) { success, _ in
                DispatchQueue.main.async {
                    guard self.deliveryGeneration == generation else { return }
                    failed = failed || !success
                    remaining -= 1
                    if remaining == 0 {
                        if failed { self.registeredFrequency = nil }
                        let message = failed
                            ? "Some background updates are unavailable. Use Sync Now to retry."
                            : "Background updates are requested; iOS controls when they run."
                        UserDefaults.standard.set(message, forKey: self.backgroundStatusKey)
                    }
                }
            }
        }
    }

    func retryIfPending(force: Bool = false) async {
        guard UserDefaults.standard.string(forKey: pendingKey) != nil else { return }
        guard schedule.frequency != .manual else { return }
        let due = UserDefaults.standard.double(forKey: dueKey)
        if !force && !schedule.isDue(at: Date(), requestedAfter: due > 0 ? Date(timeIntervalSince1970: due) : nil) {
            requestRefresh(at: Date(timeIntervalSince1970: due))
            return
        }
        let completed = await coalescer.run {
            while UserDefaults.standard.string(forKey: self.pendingKey) != nil {
                let limit = UserDefaults.standard.object(forKey: "healthMaxFileSizeMiB") as? Int ?? 4
                do {
                    _ = try await HealthSyncCoordinator.shared.sync(maxFileSizeMiB: limit)
                } catch {
                    UserDefaults.standard.set("Background update is waiting: \(error.localizedDescription)", forKey: "healthBackgroundError")
                    self.requestRetry()
                    return false
                }
            }
            return true
        }
        if completed && UserDefaults.standard.string(forKey: pendingKey) != nil {
            await retryIfPending()
        }
    }

    private func handleRefresh(_ task: BGAppRefreshTask) {
        let completion = BackgroundCompletion(task)
        let work = Task { @MainActor in
            let success = await performScheduledRefresh()
            completion.finish(success)
        }
        task.expirationHandler = {
            work.cancel()
            completion.finish(false)
            Task { @MainActor in BackgroundHealthSync.shared.requestRetry() }
        }
    }

    private func performScheduledRefresh() async -> Bool {
        guard schedule.frequency != .manual else { return true }
        let due = UserDefaults.standard.double(forKey: dueKey)
        if !schedule.isDue(at: Date(), requestedAfter: due > 0 ? Date(timeIntervalSince1970: due) : nil) {
            requestRefresh(at: Date(timeIntervalSince1970: due))
            return true
        }
        do {
            try Task.checkCancellation()
            let limit = UserDefaults.standard.object(forKey: "healthMaxFileSizeMiB") as? Int ?? 4
            _ = try await HealthSyncCoordinator.shared.sync(maxFileSizeMiB: limit)
            return true
        } catch {
            UserDefaults.standard.set("Background update is waiting: \(error.localizedDescription)", forKey: "healthBackgroundError")
            requestRetry()
            return false
        }
    }

    private func requestRetry() {
        guard schedule.frequency != .manual else { return }
        if UserDefaults.standard.string(forKey: pendingKey) == nil {
            UserDefaults.standard.set(UUID().uuidString, forKey: pendingKey)
        }
        let retry = Date().addingTimeInterval(15 * 60)
        UserDefaults.standard.set(retry.timeIntervalSince1970, forKey: dueKey)
        requestRefresh(at: retry)
    }
}

private final class BackgroundCompletion {
    private let lock = NSLock()
    private let task: BGTask
    private var finished = false
    init(_ task: BGTask) { self.task = task }
    func finish(_ success: Bool) {
        lock.lock()
        guard !finished else { lock.unlock(); return }
        finished = true
        lock.unlock()
        task.setTaskCompleted(success: success)
    }
}

final class TalosHealthAppDelegate: NSObject, UIApplicationDelegate {
    func application(_ application: UIApplication, didFinishLaunchingWithOptions launchOptions: [UIApplication.LaunchOptionsKey: Any]? = nil) -> Bool {
        applyFileSizeDefault(.standard)
        preserveLegacyFolderExportStatus(.standard)
        BackgroundHealthSync.shared.registerScheduler()
        BackgroundHealthSync.shared.start()
        return true
    }

    func applicationDidBecomeActive(_ application: UIApplication) {
        Task { @MainActor in await BackgroundHealthSync.shared.retryIfPending() }
    }

    func applicationProtectedDataDidBecomeAvailable(_ application: UIApplication) {
        Task { @MainActor in
            let retryAfterFailure = !(UserDefaults.standard.string(forKey: "healthBackgroundError") ?? "").isEmpty
            await BackgroundHealthSync.shared.retryIfPending(force: retryAfterFailure)
        }
    }
}
