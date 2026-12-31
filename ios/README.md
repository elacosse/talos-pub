# Talos Health for iPhone

The app requests read access to selected Health types and supports manual and
best-effort background exports. iOS decides when background work runs, so these
exports should not be treated as a complete health backup.

Open `TalosHealth.xcodeproj` in Xcode on a Mac. Under the TalosHealth target's
Signing & Capabilities, select your Apple development team and set a unique
bundle identifier if Xcode requires one. Connect your iPhone, select it as the
run destination, and follow Xcode's signing and device trust prompts. The app
requests the HealthKit entitlement. The initial app was installed on the intended
iPhone, and its signed device build contains the HealthKit entitlement. The
account type and any renewal limitations have not been verified. Do not commit
personal team settings or provisioning profiles.

An unsigned simulator build checks compilation only. It does not prove signing,
HealthKit access, folder access, or delivery to the sync server.

On a Mac with Xcode installed, run `ios/test.sh` from the repository root for
the synthetic HealthKit conversion, journal, and publication tests. File
coordination needs access to the macOS file-coordination service.

## Batch format (version 1, under development)

Each `.json` file contains a compact JSON object. Older `.md` exports contain
the same format and remain supported. The filename includes the UTC export
date, metric and batch UUID. `batch_id` identifies the immutable batch;
`stream_id`, `sequence`, and optional `previous_batch_id` order batches for a
single metric. `created_at` is an ISO 8601 UTC timestamp. `sample_count` and
`deleted_count` match the lengths of `samples` and `deleted_ids`.

The app groups each category's new records into one file when they fit, and
splits larger exports into multiple files. Change **Maximum file size** in the
app from 1 to 60 MiB; the default is 4 MiB for Obsidian Sync Standard. Existing
smaller files remain compatible and are not removed when this setting changes.
In Obsidian Sync, enable **Sync all other types** on each participating device
before exporting JSON files. This changes sync eligibility; it does not by itself
prove that the receiving device has received or imported the files.

Every sample carries its HealthKit UUID, ISO 8601 start and end timestamps,
source name and bundle identifier, and timezone only when HealthKit provides
it. Quantity samples have a numeric `value` and `unit`; category samples have
an integer `category`. Units are `count` for steps, `m` for walking/running
distance and `fraction` for blood oxygen. Sleep and mindful-session category
values are HealthKit's original integer values. `deleted_ids` contains only
explicit HealthKit deletions; absence is not evidence of deletion.
On iOS 18 and later, State of Mind entries use `state-of-mind`, with valence
from -1 to 1, the HealthKit mood/emotion kind in `category`, and the original
HealthKit integer codes in `labels` and `associations`. They remain available
in `health_samples.sample_json`; negative valence is valid. Apple Health must
be asked for read access to this additional type before entries can be exported.
After a history re-export, `reconciliation_incomplete` marks batches whose
earlier deletion history may no longer be available.

The extended v1 contract adds `heart-rate` and `resting-heart-rate` quantity
samples in `bpm`, and `heart-rate-variability` (HealthKit SDNN) in `ms`. A
`workout` sample keeps the common identity, source and timestamp fields and
uses an integer HealthKit `activity_type` and nonnegative `duration_seconds`.
Optional nonnegative summaries are `active_duration_seconds`, `distance_m`,
and `active_energy_kcal`. The reported workout duration is not necessarily
active time; elapsed time can be derived from the timestamps. Optional
`metadata` contains at most 128 scalar values with nonempty keys up to 256
characters and string values up to 4096 characters. Missing summaries remain
absent. For example (UUIDs and values are fictional):

```json
{"id":"f0bc36c6-65f5-4370-8765-27d99847d823","start":"2026-01-01T07:00:00Z","end":"2026-01-01T08:00:00Z","source_name":"Watch","source_bundle_id":"example.watch","activity_type":37,"duration_seconds":3500,"distance_m":5000,"active_energy_kcal":300}
```

The version-1 envelope is unchanged; these metric names are an additive
extension. Deploy the updated importer before the app exports these types;
older importers reject unknown metrics rather than silently accepting them.
After updating the app, tap **Apple Health** in settings to request access to
the additional types, then export a date range to backfill them. Incremental
sync and background observation use their own per-type checkpoints. Workout
metadata retains supported string, number and Boolean values; unsupported
HealthKit metadata object types are not included in the batch.

The app keeps a pending batch locally until it can publish the file and record
its checkpoint. An export on the iPhone does not confirm that Obsidian Sync or
the sync server received it. HealthKit may hide data based on user permissions and
may discard older deletion history. Never interpret an empty export as proof
that no measurements exist.

If checkpoints are lost, **Re-export available history** starts new streams
without erasing database records or inventing deletions. Any pending export must
first be published with **Sync Now**. The app and query view report that old
deletion history may be incomplete after this recovery.

## Talos import and queries

### Direct connection to a sync server

The direct receiver accepts batches on `127.0.0.1:8767` and must be placed
behind private Tailscale HTTPS. Run `talos.health.receiver.main` with absolute
`TALOS_HEALTH_DB_PATH` and a randomly generated `TALOS_HEALTH_RECEIVER_TOKEN`
in a restricted environment file. Do not put the token in source control,
logs, URLs, or chat. Tailscale Serve, not Funnel, should proxy private HTTPS
to the loopback receiver. Keep Tailscale access controls enabled.

After enabling Tailscale Serve for your tailnet, register the loopback service privately:

```sh
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8767
tailscale serve status
```

The status must say `tailnet only` and show your private `https://<host>.<tailnet>.ts.net:8443` address. An unauthenticated POST to `/v1/batches` must return `401`.

Retrieve the pairing key from your private environment file over a trusted terminal connection. Enter it into the app's secure field, not a chat, URL, log, or shared note. Keep Tailscale connected on the iPhone; VPN On Demand can reconnect it. Re-pair the app if the key is rotated or the iPhone is replaced.

The receiver verifies a bearer key before reading the request body, limits the
batch size, and uses the existing transactional importer. A successful reply
includes the batch ID and SHA-256 hash; the app removes the queued file only
after both match. Duplicate deliveries are safe. A missing predecessor stays
queued for review while other streams may continue. Neither receipt logs nor
normal receiver access logs contain health records. The queue and database
backups contain sensitive data and should remain private.

In the app's Sync server settings, provide the private `https://...ts.net`
address, pairing key, and start date. The key is stored in the device-only
Keychain. Batches remain in the app's protected outbox until the receiver
confirms their identifier and content hash. Failures leave batches queued for
retry; iOS may defer background work. Switching to direct sync starts a fresh
incremental stream from the selected date and retains prior pending work for
recovery. Earlier deletions that HealthKit no longer reports cannot be inferred.

### Vault import

In your Talos configuration, set `[health] folder` to the export folder's
path relative to the configured vault. Set the top-level `timezone` to the IANA
timezone used when producing older Shortcut exports; imports of those files
require it. Polling defaults to off; set `health.poll_interval_minutes` to a
positive value only after the manual path is verified.

Run `talos health import --config /path/to/config.toml` for an on-demand import,
and `talos status --config /path/to/config.toml` for the last import result.
Files that are malformed or missing a predecessor are retained and reported
for review. Repeating an import is safe. Keep the original files and use
SQLite-consistent backups for the configured database; both contain sensitive
health data.

On 2026-11-15 the manual path was verified with the personal iPhone, the selected
Obsidian vault, and the server's existing database. Re-importing the same files
created no duplicates. Previously deleted exports left gaps, so the remaining
incomplete files were retained in `incomplete-previous-export/` and the
re-export was marked as having uncertain earlier deletion history. Obsidian
Sync delivery and database import remain distinct from the phone's local status.

The `health_records` SQLite view exposes samples for later dashboards. Open the
database read-only, for example with `sqlite3 -readonly /path/to/talos.db`, and
query:

```sql
SELECT metric, start_time, end_time, value, category, unit, provenance,
       identity_quality, timezone, deleted, reconciliation_incomplete
FROM health_records
ORDER BY start_time DESC LIMIT 20;
```

HealthKit timestamps carry offsets; Shortcut timestamps are local and require
their recorded timezone. Shortcut identity is `inferred`: overlapping files
and overlapping HealthKit samples are not automatically deduplicated. Filter
deleted records deliberately, and treat missing records and unknown sources as
unknown rather than zero. This view does not grant agents database access.
