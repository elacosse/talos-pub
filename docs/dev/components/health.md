# Apple Health & Dashboard

## Overview

`src/talos/health/` handles private ingestion, storage, summarization, and visualization of Apple Health data exported from the iOS `TalosHealth` companion app. It provides: (1) an atomic SQLite batch importer, (2) a bounded read-only `health_overview` snapshot injected into the designated health channel, (3) a loopback-only HTTP ingestion receiver, and (4) a standalone read-only web dashboard.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos/health/healthkit_import.py` | Validates and atomically imports versioned v1 HealthKit JSON batches, tracking chains and deletions | `HealthKitImporter`, `BatchError`, `MissingPredecessor`, `MissingReference` |
| `src/talos/health/overview.py` | Builds the bounded (16 KiB) read-only health snapshot injected into health-channel turns and returned by `health_overview` | `health_overview` |
| `src/talos/health/receiver.py` | Standalone loopback FastAPI receiver (`127.0.0.1:8767`) for direct iOS pushes behind Tailscale Serve | `create_health_receiver`, `main` |
| `src/talos/health/dashboard.py` | Standalone loopback read-only FastAPI dashboard (`127.0.0.1:8768`) behind Tailscale Serve | `create_dashboard`, `main` |
| `src/talos/health/dashboard_data.py` | Computes daily metrics, source-priority deduplication, and 30-day rolling baselines from read-only SQLite | `dashboard_data` |
| `src/talos/health/dashboard_assets/` | Static HTML/CSS/JS (`index.html`, `dashboard.css`, `dashboard.js`) for the paper-palette SVG dashboard UI | — |

## How It Works (Flow & Architecture)

```mermaid
flowchart LR
    IOS["iOS TalosHealth App"] -->|"Tailscale Serve HTTPS"| RCV["health/receiver.py<br/>(127.0.0.1:8767)"]
    RCV --> IMP["HealthKitImporter<br/>(healthkit_import.py)"]
    IMP --> DB[("SQLite talos.db<br/>health_batches, health_samples,<br/>health_deletions, ...")]
    DB --> OVR["health/overview.py<br/>(health channel context & tool)"]
    DB -->|"mode=ro + query_only"| DATA["health/dashboard_data.py"]
    DATA --> DASH["health/dashboard.py<br/>(127.0.0.1:8768)"]
```

- **Atomic Batch Import (`healthkit_import.py`)**: Validates batch schema v1, sample/deletion counts, and per-stream `stream_id` / `sequence` / `previous_batch_id` ordering (`MissingPredecessor`, `MissingReference`). Writes to `health_batches`, `health_samples`, `health_deletions`, and `health_reconciliation` atomically.
- **Agent Health Context (`overview.py`)**: On every health-channel turn (and via the `health_overview` tool), builds a read-only summary covering Sleep, Walking/Running distance, and State of Mind (last 7 days, capped at 20 whole entries within 16 KiB), clearly separating observation times from batch-import times and reporting deletion-history completeness.
- **Private Dashboard (`dashboard.py`, `dashboard_data.py`, `dashboard_assets/`)**: Opens SQLite in read-only mode (`mode=ro`, `PRAGMA query_only`), computes local-day metrics (sleep noon-to-noon union, source-priority steps/distance, HR/RHR/HRV averages, latest SpO2, mindfulness intervals, workouts, and 30-day baselines requiring >=24 populated days), and serves a single-page SVG/table UI.

## Configuration & Interfaces

- **Standalone services**:
  - `talos.health.receiver.main` — Loopback receiver (`127.0.0.1:8767`; env: `TALOS_HEALTH_DB_PATH`, `TALOS_HEALTH_RECEIVER_TOKEN`).
  - `python -m talos.health.dashboard` — Loopback dashboard (`127.0.0.1:8768`; env: `TALOS_HEALTH_DB_PATH`, `TALOS_HEALTH_TIMEZONE`, `TALOS_HEALTH_ALLOWED_LOGIN`).

## Invariants, Security & Gotchas

- **Loopback-only binding & auth**: Both `receiver.py` and `dashboard.py` bind only to `127.0.0.1` behind Tailscale Serve (never expose loopback ports directly or use Tailscale Funnel). `receiver.py` enforces constant-time bearer token auth (`Authorization: Bearer <TALOS_HEALTH_RECEIVER_TOKEN>`), while `dashboard.py` requires an exact match on `Tailscale-User-Login` (`TALOS_HEALTH_ALLOWED_LOGIN`; tagged devices have no user login header and are rejected).
- **Missing != zero**: Both `overview.py` and `dashboard_data.py` treat absent records as unknown rather than zero, exclude samples present in `health_deletions`, and never merge legacy Shortcut samples with HealthKit samples.
- **Privacy isolation**: Only the designated health channel receives `health_overview` context/tool access; health turns use the same trace and Pi session logging as other channels.
- **SQLite WAL + read-only dashboard**: Even though the dashboard opens SQLite read-only, the database directory must remain writable at the OS level if SQLite WAL coordination files need to be created.

## Testing & Related Docs

```bash
uv run pytest tests/test_healthkit_batches.py \
  tests/test_health_dedup.py tests/test_health_extended.py \
  tests/test_health_overview.py tests/test_health_receiver.py \
  tests/test_health_dashboard_data.py tests/test_health_dashboard_service.py --no-cov
```

- Related docs: [Health Context for the Agent](../../health-context.md), [Health Dashboard Guide](../../health-dashboard.md), [iOS HealthKit App](ios-app.md).
