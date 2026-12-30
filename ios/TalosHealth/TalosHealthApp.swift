import HealthKit
import SwiftUI
import UniformTypeIdentifiers

@main
struct TalosHealthApp: App {
    @UIApplicationDelegateAdaptor(TalosHealthAppDelegate.self) private var appDelegate
    var body: some Scene {
        WindowGroup { SetupView() }
    }
}

struct SetupView: View {
    @ObservedObject private var coordinator = HealthSyncCoordinator.shared
    @State private var selectingFolder = false
    @AppStorage("healthAccessRequested") private var healthAccessRequested = false
    @State private var healthError: String?
    @State private var healthHelpPresented = false
    @State private var folderStatus = "No export folder selected."
    @State private var folderChecking = false
    @State private var folderAvailable = false
    @State private var folderCheckID = UUID()
    @AppStorage("healthLocalExportStatus") private var syncStatus = ""
    @AppStorage("healthLastFolderExport") private var lastFolderExport = 0.0
    @AppStorage("healthLegacyFolderExportStatus") private var legacyFolderExportStatus = ""
    @AppStorage("healthLastDirectImport") private var lastServerImport = 0.0
    @State private var syncing = false
    @AppStorage("healthReconciliationIncomplete") private var reconciliationIncomplete = false
    @AppStorage("healthMaxFileSizeMiB") private var maxFileSizeMiB = 4
    @FocusState private var editingFileSize: Bool
    @AppStorage("healthBackgroundStatus") private var backgroundStatus = "Background setup has not completed."
    @AppStorage("healthBackgroundError") private var backgroundError = ""
    @AppStorage("healthPendingChangeToken") private var pendingChangeToken = ""
    @AppStorage("healthRangeInProgress") private var rangeInProgress = false
    @AppStorage("healthRangeStart") private var savedRangeStart = 0.0
    @AppStorage("healthRangeEnd") private var savedRangeEnd = 0.0
    @AppStorage("healthRangeTimeZone") private var savedRangeTimeZone = ""
    @AppStorage("healthRangeJobID") private var rangeJobID = ""
    @AppStorage("healthScheduleFrequency") private var scheduleFrequency = SyncFrequency.daily.rawValue
    @AppStorage("healthScheduleHour") private var scheduleHour = 8
    @AppStorage("healthScheduleMinute") private var scheduleMinute = 0
    @AppStorage("healthScheduleWeekday") private var scheduleWeekday = 1
    @AppStorage("healthScheduleNextDue") private var scheduleNextDue = 0.0
    @AppStorage("healthDirectEnabled") private var directEnabled = false
    @AppStorage("healthDirectAddress") private var savedDirectAddress = ""
    @State private var directAddress = ""
    @State private var pairingKey = ""
    @State private var pairingError: String?
    @State private var directStart = Date()
    @State private var rangePresented = false
    @State private var freshPresented = false
    @State private var confirmFreshStart = false
    @State private var freshStart = Date()
    @State private var recoveryStarted = false
    @State private var rangeStart = Calendar.current.date(byAdding: .day, value: -30, to: Date()) ?? Date()
    @State private var rangeEnd = Date()
    private let folderKey = "exportFolderBookmark"

    private enum SyncAction: String {
        case allowHealth = "Allow Health access"
        case checkingFolder = "Checking folder…"
        case chooseFolder = "Choose export folder"
        case sync = "Sync now"
    }

    private var busy: Bool { syncing || coordinator.isRunning }
    private var syncAction: SyncAction {
        if !healthAccessRequested { return .allowHealth }
        if !directEnabled {
            if folderChecking { return .checkingFolder }
            if !folderAvailable { return .chooseFolder }
        }
        return .sync
    }

    private var canExportRange: Bool { !busy && syncAction == .sync }
    private var canConnectToServer: Bool {
        !busy && !folderChecking && (!rangeInProgress || (!directEnabled && !folderAvailable))
    }

    private var lastSuccess: Double { directEnabled ? lastServerImport : lastFolderExport }
    private var latestSyncStatus: String {
        if !directEnabled && syncStatus == legacyFolderExportStatus { return "" }
        switch syncStatus {
        case "Spark could not accept a batch. Files are queued to retry.":
            return "The server could not accept a batch. Files are queued to retry."
        case "Waiting to send to Spark. Files are queued to retry.":
            return "Waiting to send to the server. Files are queued to retry."
        default:
            if lastServerImport > 0 && directEnabled {
                if syncStatus.hasPrefix("Imported by Spark ·") { return "" }
                if syncStatus.hasPrefix("No files waiting · Last imported") { return "No files waiting to send." }
            }
            return syncStatus
        }
    }

    private var rangeError: String? {
        guard !rangeInProgress else { return nil }
        do {
            _ = try ExportDateRange(startDay: rangeStart, endDay: rangeEnd)
            return nil
        } catch {
            return error.localizedDescription
        }
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 28) {
                    syncSection
                    connections
                }
                .padding(.horizontal, 20)
                .padding(.vertical, 16)
                .frame(maxWidth: 560)
                .frame(maxWidth: .infinity)
            }
            .background(Color(uiColor: .systemBackground))
            .navigationTitle("Talos Health")
            .toolbar {
                ToolbarItem(placement: .topBarTrailing) {
                    NavigationLink {
                        settingsScreen
                    } label: {
                        Label("Settings", systemImage: "gearshape")
                            .labelStyle(.iconOnly)
                    }
                }
            }
        }
        .tint(.primary)
        .onAppear {
            restoreFolder()
            directAddress = savedDirectAddress
            if savedRangeStart > 0 { directStart = Date(timeIntervalSince1970: savedRangeStart) }
            if rangeInProgress && savedRangeEnd > savedRangeStart {
                rangeStart = Date(timeIntervalSince1970: savedRangeStart)
                rangeEnd = Date(timeIntervalSince1970: savedRangeEnd - 1)
            }
        }
        .sheet(isPresented: $rangePresented) { dateRangeScreen }
        .sheet(isPresented: $freshPresented) { freshStartScreen }
        .fileImporter(isPresented: $selectingFolder, allowedContentTypes: [.folder]) { result in
            switch result {
            case .success(let url): saveFolder(url)
            case .failure(let error): folderStatus = "Could not select folder: \(error.localizedDescription)"
            }
        }
    }

    private var syncSection: some View {
        VStack(alignment: .leading, spacing: 12) {
            Text("Sync")
                .font(.title2.bold())
                .accessibilityAddTraits(.isHeader)
            if lastSuccess > 0 {
                VStack(alignment: .leading, spacing: 4) {
                    Text(directEnabled ? "Last imported by sync server" : "Last exported to folder")
                        .font(.subheadline)
                        .foregroundStyle(.secondary)
                    Text(Date(timeIntervalSince1970: lastSuccess), format: .dateTime.month(.abbreviated).day().hour().minute())
                        .font(.headline)
                }
                .accessibilityElement(children: .combine)
            } else if !directEnabled && !legacyFolderExportStatus.isEmpty {
                Text(legacyFolderExportStatus)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            } else if latestSyncStatus.isEmpty {
                Text("Not synced yet.")
                    .foregroundStyle(.secondary)
            }
            if busy {
                if let progress = coordinator.progress {
                    VStack(alignment: .leading, spacing: 6) {
                        Text("\(progress.label) · \(progress.completed) of \(progress.total)")
                            .font(.subheadline)
                            .foregroundStyle(.secondary)
                            .accessibilityHidden(true)
                        ProgressView(value: Double(progress.completed), total: Double(max(1, progress.total)))
                            .accessibilityLabel(progress.label)
                            .accessibilityValue("\(progress.completed) of \(progress.total)")
                    }
                } else {
                    ProgressView("Preparing sync…")
                }
            } else if !latestSyncStatus.isEmpty {
                Text(latestSyncStatus)
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
            if !busy && !pendingChangeToken.isEmpty && !backgroundError.isEmpty {
                Text("A background update is waiting to retry.")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
            }
            let action = syncAction
            Button {
                switch action {
                case .allowHealth: requestHealthAccess()
                case .chooseFolder: selectingFolder = true
                case .sync: runSync()
                case .checkingFolder: break
                }
            } label: {
                Text(action.rawValue)
                    .font(.body.weight(.semibold))
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(HealthButtonStyle(filled: true))
            .disabled(busy || action == .checkingFolder)

            Button {
                rangePresented = true
            } label: {
                Text(rangeInProgress ? "Resume date-range export" : "Export a date range")
                    .font(.body.weight(.medium))
                    .frame(maxWidth: .infinity)
            }
            .buttonStyle(HealthButtonStyle())
            .disabled(!canExportRange)
        }
    }

    private var connections: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("Connections")
                .font(.title2.bold())
                .accessibilityAddTraits(.isHeader)
            Button {
                if healthAccessRequested { healthHelpPresented.toggle() }
                else { requestHealthAccess() }
            } label: {
                connectionLabel(
                    title: "Apple Health",
                    detail: healthError ?? (healthAccessRequested
                        ? "Manage access"
                        : "Allow Talos to read selected Health data.")
                )
            }
            .buttonStyle(HealthButtonStyle())
            if healthHelpPresented {
                Text("In Health, tap your profile picture, then Apps, then Talos Health to review the data you share.")
                    .font(.subheadline)
                    .foregroundStyle(.secondary)
                    .padding(.horizontal, 14)
            }
            if !directEnabled {
                Button { selectingFolder = true } label: {
                    connectionLabel(title: "Export folder", detail: folderStatus)
                }
                .buttonStyle(HealthButtonStyle())
                .disabled(busy || folderChecking)
            }
            NavigationLink {
                serverScreen
            } label: {
                connectionLabel(title: "Sync server", detail: directEnabled ? "Manage connection" : "Set up direct sync")
            }
            .buttonStyle(HealthButtonStyle())
        }
    }

    private func connectionLabel(title: String, detail: String) -> some View {
        VStack(alignment: .leading, spacing: 4) {
            Text(title).font(.body.weight(.semibold))
            Text(detail).font(.subheadline).foregroundStyle(.secondary)
        }
        .frame(maxWidth: .infinity, alignment: .leading)
        .accessibilityElement(children: .combine)
    }

    private var serverScreen: some View {
        Form {
            Section("Pairing") {
                TextField("Tailscale HTTPS address", text: $directAddress)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                    .keyboardType(.URL)
                SecureField("Pairing key", text: $pairingKey)
                    .textInputAutocapitalization(.never)
                    .autocorrectionDisabled()
                if !directEnabled {
                    DatePicker("Sync from", selection: $directStart, in: ...Date(), displayedComponents: .date)
                }
                Button(directEnabled ? "Update connection" : "Connect to server") { configureDirect() }
                    .disabled(!canConnectToServer)
                if let pairingError { Text(pairingError).foregroundStyle(.secondary) }
            }
        }
        .scrollContentBackground(.hidden)
        .background(Color(uiColor: .systemBackground))
        .navigationTitle("Sync server")
        .navigationBarTitleDisplayMode(.inline)
    }

    private var settingsScreen: some View {
        Form {
            Section {
                HStack {
                    Text("Maximum file size (MiB)")
                    TextField("4", value: $maxFileSizeMiB, format: .number)
                        .keyboardType(.numberPad)
                        .multilineTextAlignment(.trailing)
                        .focused($editingFileSize)
                    Stepper("Maximum file size", value: $maxFileSizeMiB, in: 1...60)
                        .labelsHidden()
                }
                .disabled(busy)
            } footer: {
                Text("1–60 MiB · Default 4 MiB")
            }
            Section("Background updates") {
                Picker("Frequency", selection: $scheduleFrequency) {
                    ForEach(SyncFrequency.allCases) { frequency in
                        Text(frequency.title).tag(frequency.rawValue)
                    }
                }
                if scheduleFrequency == SyncFrequency.daily.rawValue || scheduleFrequency == SyncFrequency.weekly.rawValue {
                    DatePicker("Preferred time", selection: scheduleTime, displayedComponents: .hourAndMinute)
                }
                if scheduleFrequency == SyncFrequency.weekly.rawValue {
                    Picker("Day", selection: $scheduleWeekday) {
                        ForEach(1...7, id: \.self) { day in
                            Text(Calendar.current.weekdaySymbols[day - 1]).tag(day)
                        }
                    }
                }
                Text(backgroundStatus)
                if !backgroundError.isEmpty {
                    Text(backgroundError)
                        .foregroundStyle(.secondary)
                }
                if scheduleFrequency != SyncFrequency.manual.rawValue && scheduleNextDue > 0 {
                    Text("Requested after \(Date(timeIntervalSince1970: scheduleNextDue).formatted()).")
                        .foregroundStyle(.secondary)
                }
                Text("iOS may run sync later than requested.")
                    .foregroundStyle(.secondary)
            }
            Section("Recovery") {
                Button("Start a new sync from a date") {
                    freshStart = savedRangeStart > 0 ? Date(timeIntervalSince1970: savedRangeStart) : Date()
                    freshPresented = true
                }
                .disabled(busy || folderChecking || rangeInProgress)
                Text("Starts a new sync stream from the date you choose.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                Button("Re-export available history") {
                    recoveryStarted = true
                    runSync(reconcile: true)
                }
                    .disabled(busy || folderChecking)
                Text("Scans available Health history again.")
                    .font(.footnote)
                    .foregroundStyle(.secondary)
                if recoveryStarted {
                    HStack {
                        Text(busy ? "Exporting…" : (latestSyncStatus.isEmpty ? "Export finished." : latestSyncStatus))
                        if busy { Spacer(); ProgressView() }
                    }
                    .foregroundStyle(.secondary)
                }
                if reconciliationIncomplete {
                    Text("Some past deletions may be missing.")
                        .foregroundStyle(.secondary)
                }
            }
        }
        .scrollContentBackground(.hidden)
        .background(Color(uiColor: .systemBackground))
        .navigationTitle("Settings")
        .navigationBarTitleDisplayMode(.inline)
        .onChange(of: scheduleFrequency) { _, _ in BackgroundHealthSync.shared.scheduleChanged() }
        .onChange(of: scheduleHour) { _, _ in BackgroundHealthSync.shared.scheduleChanged() }
        .onChange(of: scheduleMinute) { _, _ in BackgroundHealthSync.shared.scheduleChanged() }
        .onChange(of: scheduleWeekday) { _, _ in BackgroundHealthSync.shared.scheduleChanged() }
        .toolbar {
            ToolbarItemGroup(placement: .keyboard) {
                Spacer()
                Button("Done") { editingFileSize = false }
            }
        }
    }

    private func configureDirect() {
        guard canConnectToServer else { return }
        do {
            // Older builds could save a range selection before a destination was available.
            // An unstarted range can be resumed after pairing. A journaled export stays with its destination.
            if rangeInProgress, try HealthExporter.hasActiveRange() {
                pairingError = "Choose an export folder and finish the date-range export before connecting to the server."
                return
            }
            let credentials = try DirectCredentials(address: directAddress, token: pairingKey)
            let previous = try? DirectCredentials(address: savedDirectAddress, token: pairingKey)
            try DirectKeychain().save(pairingKey)
            if previous?.targetsSameServer(as: credentials) != true {
                lastServerImport = 0
                syncStatus = ""
            }
            savedDirectAddress = directAddress
            pairingKey = ""
            if !directEnabled {
                UserDefaults.standard.set(Calendar.current.startOfDay(for: directStart).timeIntervalSince1970, forKey: "healthFreshSyncStart")
                UserDefaults.standard.set(UUID().uuidString.lowercased(), forKey: "healthFreshSyncID")
                directEnabled = true
            }
            pairingError = nil
            BackgroundHealthSync.shared.refreshRegistration()
            runSync()
        } catch {
            pairingError = error.localizedDescription
        }
    }

    private var freshStartScreen: some View {
        NavigationStack {
            Form {
                DatePicker("From", selection: $freshStart, in: ...Date(), displayedComponents: .date)
                Text("Some past deletions may be missing.")
                    .foregroundStyle(.secondary)
                Button("Start new sync") { confirmFreshStart = true }
                    .disabled(busy || folderChecking || rangeInProgress)
            }
            .scrollContentBackground(.hidden)
            .background(Color(uiColor: .systemBackground))
            .navigationTitle("New sync")
            .alert("Start a new sync?", isPresented: $confirmFreshStart) {
                Button("Cancel", role: .cancel) {}
                Button("Start new sync") {
                    let start = Calendar.current.startOfDay(for: freshStart)
                    UserDefaults.standard.set(start.timeIntervalSince1970, forKey: "healthFreshSyncStart")
                    UserDefaults.standard.set(UUID().uuidString.lowercased(), forKey: "healthFreshSyncID")
                    freshPresented = false
                    recoveryStarted = true
                    runSync()
                }
                .disabled(busy || folderChecking || rangeInProgress)
            } message: {
                Text("Future syncs will use a new stream starting \(freshStart.formatted(date: .long, time: .omitted)).")
            }
            .navigationBarTitleDisplayMode(.inline)
            .toolbar { ToolbarItem(placement: .cancellationAction) { Button("Cancel") { freshPresented = false } } }
        }
        .tint(.primary)
        .presentationBackground(Color(uiColor: .systemBackground))
    }

    private var scheduleTime: Binding<Date> {
        Binding {
            Calendar.current.date(bySettingHour: scheduleHour, minute: scheduleMinute, second: 0, of: Date()) ?? Date()
        } set: { date in
            scheduleHour = Calendar.current.component(.hour, from: date)
            scheduleMinute = Calendar.current.component(.minute, from: date)
        }
    }

    private var dateRangeScreen: some View {
        NavigationStack {
            Form {
                Section {
                    DatePicker("From", selection: $rangeStart, displayedComponents: .date)
                    DatePicker("Through", selection: $rangeEnd, displayedComponents: .date)
                } footer: {
                    if let rangeError {
                        Label(rangeError, systemImage: "exclamationmark.circle")
                    } else {
                        Text("Includes records overlapping these dates.")
                    }
                }
                .disabled(rangeInProgress)
                if rangeInProgress {
                    Text("Resume these dates to finish the interrupted export.")
                        .foregroundStyle(.secondary)
                }
                Button(rangeInProgress ? "Resume export" : "Export") { runRange() }
                    .disabled(!canExportRange || rangeError != nil)
            }
            .scrollContentBackground(.hidden)
            .background(Color(uiColor: .systemBackground))
            .navigationTitle("Export a date range")
            .navigationBarTitleDisplayMode(.inline)
            .toolbar {
                ToolbarItem(placement: .cancellationAction) {
                    Button("Cancel") { rangePresented = false }
                }
            }
        }
        .tint(.primary)
        .presentationBackground(Color(uiColor: .systemBackground))
        .environment(\.timeZone, rangeInProgress ? (TimeZone(identifier: savedRangeTimeZone) ?? .current) : .current)
    }

    private func runRange() {
        guard canExportRange else { return }
        let range: ExportDateRange
        do {
            if rangeInProgress {
                range = try ExportDateRange(start: Date(timeIntervalSince1970: savedRangeStart), endExclusive: Date(timeIntervalSince1970: savedRangeEnd))
            } else {
                range = try ExportDateRange(startDay: rangeStart, endDay: rangeEnd)
                savedRangeStart = range.start.timeIntervalSince1970
                savedRangeEnd = range.end.timeIntervalSince1970
                savedRangeTimeZone = TimeZone.current.identifier
                rangeJobID = UUID().uuidString.lowercased()
                rangeInProgress = true
            }
        } catch {
            syncStatus = "Export failed: \(error.localizedDescription)"
            return
        }
        rangePresented = false
        syncing = true
        Task {
            do {
                _ = try await coordinator.exportRange(range, jobID: rangeJobID, maxFileSizeMiB: maxFileSizeMiB)
                rangeInProgress = false
            } catch {
                syncStatus = "Date-range export paused: \(error.localizedDescription)"
            }
            syncing = false
        }
    }

    private func runSync(reconcile: Bool = false) {
        syncing = true
        Task {
            do {
                _ = try await coordinator.sync(reconcile: reconcile, maxFileSizeMiB: maxFileSizeMiB)
                if reconcile { reconciliationIncomplete = true }
            } catch {
                syncStatus = "Export failed: \(error.localizedDescription)"
            }
            syncing = false
        }
    }

    private func requestHealthAccess() {
        guard HKHealthStore.isHealthDataAvailable() else {
            healthError = "Apple Health data is not available on this device."
            return
        }
        let types: Set<HKObjectType> = Set(healthMetrics().map(\.type))
        HKHealthStore().requestAuthorization(toShare: [], read: types) { _, error in
            DispatchQueue.main.async {
                if let error {
                    healthError = "Health access request failed: \(error.localizedDescription)"
                } else {
                    healthAccessRequested = true
                    healthError = nil
                    BackgroundHealthSync.shared.authorizationChanged()
                }
            }
        }
    }

    private func saveFolder(_ url: URL) {
        let checkID = UUID()
        folderCheckID = checkID
        folderChecking = true
        folderStatus = "Checking folder…"
        Task {
            do {
                let bookmark = try await FolderAccess().bookmark(for: url)
                guard folderCheckID == checkID else { return }
                UserDefaults.standard.set(bookmark, forKey: folderKey)
                folderAvailable = true
                folderStatus = "Selected: \(url.lastPathComponent)"
                folderChecking = false
                BackgroundHealthSync.shared.refreshRegistration()
                await BackgroundHealthSync.shared.retryIfPending()
            } catch {
                guard folderCheckID == checkID else { return }
                folderStatus = "Could not save folder access: \(error.localizedDescription)"
                folderChecking = false
            }
        }
    }

    private func restoreFolder() {
        guard let bookmark = UserDefaults.standard.data(forKey: folderKey) else { return }
        let checkID = UUID()
        folderCheckID = checkID
        folderChecking = true
        folderStatus = "Checking folder…"
        Task {
            do {
                let name = try await FolderAccess().folderName(from: bookmark)
                guard folderCheckID == checkID else { return }
                folderAvailable = true
                folderStatus = "Selected: \(name)"
            } catch {
                guard folderCheckID == checkID else { return }
                folderAvailable = false
                folderStatus = "Folder access is unavailable. Choose the folder again."
            }
            folderChecking = false
        }
    }
}

private struct HealthButtonStyle: ButtonStyle {
    @Environment(\.isEnabled) private var isEnabled
    var filled = false

    func makeBody(configuration: Configuration) -> some View {
        let background = Color(uiColor: .systemBackground)
        configuration.label
            .padding(.horizontal, 14)
            .padding(.vertical, 10)
            .frame(minHeight: 48)
            .foregroundStyle(filled ? background : Color.primary)
            .background(filled ? Color.primary : .clear, in: RoundedRectangle(cornerRadius: 10))
            .overlay {
                RoundedRectangle(cornerRadius: 10)
                    .strokeBorder(Color.primary.opacity(filled ? 0 : 0.24))
                    .allowsHitTesting(false)
            }
            .contentShape(Rectangle())
            .opacity(isEnabled ? (configuration.isPressed ? 0.6 : 1) : 0.45)
    }
}
