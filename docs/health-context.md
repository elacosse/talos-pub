# Health context for the agent

On every health-channel turn, Talos adds a read-only snapshot to the agent's runtime context. The `health_overview` tool uses the same format and the configured Talos timezone. Other channels do not receive this context. Steps, blood oxygen, and mindfulness remain in the export and database but are not included in this snapshot.

This fictional empty-data example is the complete output for 18 November 2026 at 09:00 UTC:

```text
## Health overview
As of: 2026-11-18 09:00 +00:00 (UTC)
Data status: Latest phone data may not have arrived yet. No data means unknown, not zero.

Sleep:
  Last night: no data
  Prior 7 nights: no data
  Latest observation: unknown
  Latest batch imported: unknown
  Deletion history: unknown

Walking/running distance:
  Today so far: no data
  Prior 7 days: no reliable daily totals
  Latest observation: unknown
  Latest batch imported: unknown
  Deletion history: unknown

State of Mind (last 7 days; 0 entries shown; 0 omitted):
  No entries recorded in the last 7 days.
  Latest observation: unknown
  Latest batch imported: unknown
  Deletion history: unknown
```

State of Mind entries cover the preceding seven days and include local time, kind, valence, recorded labels, and associations. Recognized integer codes follow the iPhoneOS 26.2 HealthKit SDK; unknown codes remain visible as `unknown code N`. At most 20 whole entries fit within the 16 KiB block; omitted entries are counted.

Observation times and batch-import times describe different events: a recent import does not establish that every phone record has arrived. Missing data is unknown, not zero. Overlapping movement samples and samples crossing reporting boundaries are not summed. A `potentially incomplete` deletion history means a recovery import reported uncertainty; `no known gap` does not prove complete history.

Health turns use the same unredacted trace and session logging as other channels. Existing redacted records cannot be recovered. Conversation storage, external model providers, and operating-system logs have separate retention properties.

## Channel prompt guidance

The channel's vault-managed `Agents/Channels/health-food-sport/SYSTEM.md` can include this guidance without changing its note templates:

> Use the health overview when relevant to the user's question. Distinguish recorded observations from inference, acknowledge missing or stale data, and do not diagnose or treat an absent entry as evidence of absence. Do not recite the snapshot by default. Keep Telegram replies short and in plain text, while retaining medically important details and uncertainty.

This file is guidance for the prompt rollout; deploying repository code does not change the vault-managed prompt. Review your prompt and apply this guidance separately, preserving its identity and note formats. Keep a copy of the prior prompt for rollback and verify the service loads the revised prompt on a subsequent turn.
