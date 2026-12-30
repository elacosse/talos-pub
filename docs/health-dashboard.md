# Health dashboard calculations

The dashboard reads the configured Talos database without changing it. Dates
use the configured local timezone. The import timestamp is the latest database
batch import, not confirmation that every phone record has arrived.
Each metric also shows its last data import. A successful sync with no new
samples does not update that timestamp, so an old timestamp does not establish
a sync failure. An unknown timestamp means there is no recorded import.
The deletion-history warning means past HealthKit deletions may be missing after
a history recovery. It does not prove that records are missing. A later import
does not clear that uncertainty.
The database connection uses SQLite's read-only mode and `query_only`; when
SQLite uses WAL, its directory must allow SQLite to create coordination files.
A filesystem read-only directory mount may prevent even read-only connections.

## Private access

Run the dashboard on `127.0.0.1:8768` with `TALOS_HEALTH_DB_PATH` set to the
absolute database path, `TALOS_HEALTH_TIMEZONE` set to an IANA timezone, and
`TALOS_HEALTH_ALLOWED_LOGIN` set to the exact Tailscale login of the owner:
`python -m talos.health.dashboard`. Expose it only through Tailscale Serve's
private HTTPS proxy. Serve removes incoming identity headers and inserts the
requester's Tailscale login; the dashboard rejects missing or different logins
on every route. Never expose the loopback port directly to the network, because
other local processes can forge the header. A tagged device has no user login
header and is rejected. Do not use Funnel.

- Sleep is the union of asleep intervals from noon on the previous day to
  noon on the named day; in-bed and awake intervals are not added as sleep.
- Steps and walking/running distance use the reference dashboard's source
  priority: Apple Health, then Apple Watch, then iPhone/iPad, then other
  sources. Overlapping sources and samples crossing day boundaries are
  apportioned in proportion to time and labeled estimates; they may differ
  from Apple Health. Overlaps within one source remain unavailable.
- Heart rate, resting heart rate, and HRV are averages of recorded samples on
  the local day. Blood oxygen uses the latest recorded reading on that day.
- Mindfulness is the union of recorded session intervals. Workout totals are
  recorded durations, not necessarily active time; a day without a workout
  does not establish data coverage or a rest day.
- The personal baseline averages the previous 30 complete local days with a
  recorded value; it is withheld unless at least 24 days have values. A day
  with a value can still be incomplete. Today's activity is a partial-day
  value, and its baseline represents completed full days.

Missing values are not zero. A sample with a HealthKit deletion is excluded.
Legacy Shortcut observations are not combined with HealthKit samples because
their identities and overlap cannot be resolved reliably.

The interface adapts the Monthly Report's paper palette, layout, range controls,
SVG chart construction and accessible daily tables from the local `applehealth`
repository. Its month-based data payload and coverage code were examined, but
Talos supplies live SQLite data and calculates the rolling baseline itself.
