# iOS HealthKit App

## Overview

`ios/TalosHealth/` is a native SwiftUI iOS companion app that reads selected Apple HealthKit metrics on the user's iPhone, packages them into immutable version-1 JSON batches, and delivers them to Talos either through a user-selected synced folder (e.g., Obsidian Sync) or via direct HTTPS push to `talos.health.receiver` behind Tailscale Serve. `ios/Tests/` contains standalone Swift test suites runnable on macOS via `ios/test.sh`.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `ios/TalosHealth/TalosHealthApp.swift` | SwiftUI entry point and setup/status UI (permissions, folder picker, max file size, sync controls) | `TalosHealthApp`, `SetupView` |
| `ios/TalosHealth/BackgroundHealthSync.swift` | AppDelegate & background HealthKit delivery / BGTask coordination | `TalosHealthAppDelegate`, `HealthSyncCoordinator`, `BackgroundHealthSync`, `BackgroundCompletion` |
| `ios/TalosHealth/HealthExporter.swift` | Queries HealthKit anchored object queries and converts samples/deletions per metric | `HealthExporter`, `Metric`, `ExportError` |
| `ios/TalosHealth/HealthBatch.swift` | Version-1 JSON batch & record wire models (`samples`, `deleted_ids`, `stream_id`, `sequence`, `previous_batch_id`) | `HealthBatch`, `HealthRecord`, `HealthMetadataValue`, `HealthSyncProgress` |
| `ios/TalosHealth/ExportSizing.swift` | Splits large metric exports into size-bounded batches (1–60 MiB; default 4 MiB for Obsidian Sync Standard) | `ExportSizingError` |
| `ios/TalosHealth/ExportDateRange.swift` | Date-range selection and validation for historical/recovery exports | `ExportDateRange`, `ExportDateRangeError` |
| `ios/TalosHealth/ExportJournal.swift` | Persistent local journal tracking per-metric checkpoints, pending exports, range jobs, and retired syncs | `ExportJournal`, `JournalState`, `ExportCheckpoint`, `PendingExport`, `RangeExportJob`, `RetiredSync` |
| `ios/TalosHealth/BatchPublisher.swift` | Coordinated file publication into the selected folder | `BatchPublisher`, `BatchPublicationError` |
| `ios/TalosHealth/FolderAvailability.swift` | Security-scoped bookmark & folder availability verification | `FolderAccess`, `FolderAccessError` |
| `ios/TalosHealth/DirectOutbox.swift` | Local queued outbox for direct HTTPS delivery retries | `DirectOutbox`, `OutboxItem`, `OutboxError` |
| `ios/TalosHealth/DirectTransport.swift` | Direct HTTPS transport (no redirects), Keychain credentials, and acknowledged-batch ledger | `DirectTransport`, `DirectCredentials`, `DirectKeychain`, `NoRedirects`, `AcknowledgedLedger` |
| `ios/TalosHealth/SyncGate.swift` | Concurrency gate and coalescer preventing overlapping sync runs | `SyncGate`, `SyncCoalescer` |
| `ios/TalosHealth/SyncSchedule.swift` | Configurable background sync cadence | `SyncSchedule`, `SyncFrequency` |
| `ios/TalosHealth/Info.plist`, `TalosHealth.entitlements` | HealthKit usage descriptions, background modes, and HealthKit entitlement | — |
| `ios/Tests/*` & `ios/test.sh` | Swift unit test suites (`Concurrency`, `DateRange`, `Direct`, `Folder`, `HealthKit`, `Preferences`, `Schedule`, `Sizing`, `Transport`) | `ios/test.sh` |

## How It Works (Flow & Architecture)

```mermaid
flowchart LR
    HK["Apple HealthKit<br/>(Anchored Queries)"] --> EXP["HealthExporter"]
    EXP --> SIZE["ExportSizing<br/>(1-60 MiB, default 4 MiB)"]
    SIZE --> JRN["ExportJournal<br/>(checkpoints & pending batches)"]
    JRN --> MODE{"Delivery Mode"}
    MODE -->|"Folder Sync"| PUB["BatchPublisher + FolderAccess<br/>-> Obsidian Sync Folder"]
    MODE -->|"Direct Push"| OUT["DirectOutbox -> DirectTransport<br/>-> Tailscale Serve -> receiver.py"]
```

1. **Coalesced Execution**: `SyncGate` / `SyncCoalescer` serializes manual and background (`BackgroundHealthSync`) triggers so two exports never race on HealthKit anchors or journal state.
2. **Export & Sizing**: `HealthExporter` reads incremental samples and explicit deletions for supported metrics (steps, walking/running distance, sleep, blood oxygen, mindfulness, heart rate, resting heart rate, HRV, workouts, and iOS 18+ State of Mind), then `ExportSizing` chunks them into immutable `HealthBatch` JSON files carrying `stream_id`, `sequence`, and `previous_batch_id`.
3. **Delivery**:
   - **Folder mode**: `BatchPublisher` uses macOS/iOS file coordination (`NSFileCoordinator`) via `FolderAccess` to write `.json` batches into the user-picked synced folder.
   - **Direct mode**: `DirectOutbox` queues batches and `DirectTransport` POSTs them with redirects disabled (`NoRedirects`) to the Tailscale-fronted `talos.health.receiver`, recording server acknowledgments in `AcknowledgedLedger`.

## Configuration & Interfaces

- **Xcode project**: `ios/TalosHealth.xcodeproj` (select your Apple development team and unique bundle identifier locally; never commit personal team settings or provisioning profiles).
- **Wire contract**: Version-1 JSON batch format consumed by `src/talos/health/healthkit_import.py` (documented in detail in [ios/README.md](../../../ios/README.md#batch-format-version-1-under-development)).

## Invariants, Security & Gotchas

- **Best-effort background delivery**: iOS controls background execution timing; the app is not a guaranteed real-time health backup.
- **Explicit deletions only**: `deleted_ids` records explicit HealthKit deletions; absence of a sample is never treated as deletion. After a history re-export, `reconciliation_incomplete` flags potential deletion-history gaps.
- **No redirects on direct transport**: `DirectTransport` uses `NoRedirects` to prevent credential/payload leakage across unexpected HTTP redirects.
- **Simulator limitation**: An unsigned iOS Simulator build verifies compilation only — it does not prove signing, HealthKit permissions, folder bookmarks, or delivery to the server host.

## Testing & Related Docs

```bash
# Run on macOS with Xcode installed:
./ios/test.sh
```

- Related docs: [iPhone App Setup & Batch Contract](../../../ios/README.md), [Apple Health & Dashboard](health.md).
