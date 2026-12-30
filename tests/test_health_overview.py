import contextlib
import json
import sqlite3
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from talos.health.healthkit_import import HealthKitImporter
from talos.health.overview import health_overview


def test_state_of_mind_codes_match_healthkit_and_preserve_unknown():
    from talos.health.overview import _ASSOCIATIONS, _KINDS, _LABELS, _decode_codes

    assert _KINDS == {1: "Momentary emotion", 2: "Daily mood"}
    assert _decode_codes([7, 8, 999], _LABELS) == "calm, content, unknown code 999"
    assert _decode_codes([5, 17, 999], _ASSOCIATIONS) == "family, work, unknown code 999"
    assert _decode_codes([], _LABELS) == "none recorded"


def record(db, metric, start, end, *, value=None, category=None, unit=None, source="watch", deleted=0, sample=None):
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "insert into health_samples (sample_id, metric, start, end, value, category, unit, source_name, source_bundle_id, sample_json, first_batch_id, deleted) values (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                str(uuid.uuid4()),
                metric,
                start,
                end,
                value,
                category,
                unit,
                source,
                source,
                json.dumps(sample or {}),
                "test",
                deleted,
            ),
        )


def test_overview_includes_detailed_mood_and_excludes_other_metrics(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    record(db, "sleep", "2026-11-17T23:00:00Z", "2026-11-18T06:15:00Z", category=3)
    record(db, "walking-running-distance", "2026-11-18T07:00:00Z", "2026-11-18T08:00:00Z", value=1800, unit="m")
    record(
        db,
        "state-of-mind",
        "2026-11-17T20:15:00Z",
        "2026-11-17T20:15:00Z",
        value=0.4,
        category=2,
        unit="valence",
        sample={"labels": [7, 8], "associations": [17, 5]},
    )
    record(
        db,
        "state-of-mind",
        "2026-11-16T11:30:00Z",
        "2026-11-16T11:30:00Z",
        value=-0.3,
        category=1,
        unit="valence",
        sample={"labels": [29, 999], "associations": []},
    )
    record(db, "steps", "2026-11-18T08:00:00Z", "2026-11-18T08:01:00Z", value=12345, unit="count")
    output = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-18T08:30:00+00:00"))
    assert "Last night: 7h 15m" in output
    assert "Today so far: 1.80 km" in output
    assert "State of Mind (last 7 days; 2 entries shown; 0 omitted):" in output
    assert "Daily mood | Valence: +0.40\n    Labels: calm, content\n    Associations: work, family" in output
    assert (
        "Momentary emotion | Valence: -0.30\n    Labels: stressed, unknown code 999\n    Associations: none recorded"
        in output
    )
    assert all(x not in output for x in ("Steps:", "Blood oxygen:", "Mindfulness:", "12345"))


def test_overview_caps_mood_entries_without_hiding_omissions(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    for minute in range(25):
        stamp = f"2026-11-18T08:{minute:02d}:00Z"
        record(
            db,
            "state-of-mind",
            stamp,
            stamp,
            value=0,
            category=1,
            unit="valence",
            sample={"labels": [7], "associations": []},
        )
    output = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-18T09:00:00+00:00"))
    assert "20 entries shown; 5 omitted" in output
    assert len(output.encode()) <= 16 * 1024
    assert "08:24" in output and "08:00" not in output


def test_metric_freshness_reconciliation_and_deleted_samples(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    record(db, "sleep", "2026-11-08T00:00:00Z", "2026-11-08T07:00:00Z", category=3)
    record(db, "sleep", "2026-11-18T01:00:00Z", "2026-11-18T07:00:00Z", category=3, deleted=1)
    with contextlib.closing(sqlite3.connect(db)) as conn, conn:
        conn.execute(
            "insert into health_batches (batch_id, stream_id, sequence, metric, content_hash, created_at, imported_at) values ('a','a',1,'sleep','h','2026-11-17T00:00:00Z','2026-11-17 01:30:00')"
        )
        conn.execute("insert into health_reconciliation values ('sleep','a')")
    output = health_overview(db, ZoneInfo("Asia/Bangkok"), datetime.fromisoformat("2026-11-18T09:00:00+07:00"))
    sleep = output.split("Sleep:\n", 1)[1].split("\n\n", 1)[0]
    assert "Last night: no data" in sleep
    assert "Latest observation: 2026-11-08 14:00 +07:00 (outside reporting window)" in sleep
    assert "Latest batch imported: 2026-11-17 08:30 +07:00" in sleep
    assert "Deletion history: potentially incomplete" in sleep


def test_oversized_mood_entry_is_omitted_without_discarding_smaller_entries(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    record(
        db,
        "state-of-mind",
        "2026-11-18T08:01:00Z",
        "2026-11-18T08:01:00Z",
        value=0,
        category=1,
        unit="valence",
        sample={"labels": [10**200] * 128, "associations": []},
    )
    record(
        db,
        "state-of-mind",
        "2026-11-18T08:00:00Z",
        "2026-11-18T08:00:00Z",
        value=0,
        category=1,
        unit="valence",
        sample={"labels": [7], "associations": []},
    )
    output = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-18T09:00:00+00:00"))
    assert "1 entries shown; 1 omitted" in output
    assert "Labels: calm" in output
    assert len(output.encode("utf-8")) <= 16 * 1024


def test_mood_window_missing_and_malformed_data(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    record(
        db,
        "state-of-mind",
        "2026-11-11T08:59:00Z",
        "2026-11-11T08:59:00Z",
        value=0,
        category=1,
        unit="valence",
        sample={"labels": [7], "associations": []},
    )
    record(
        db,
        "state-of-mind",
        "2026-11-18T08:00:00Z",
        "2026-11-18T08:00:00Z",
        value=0.1,
        category=1,
        unit="valence",
        sample={"labels": "bad", "associations": []},
    )
    output = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-18T09:00:00+00:00"))
    assert "1 entries shown; 0 omitted" in output
    assert "Labels: unavailable" in output
    assert "Associations: none recorded" in output
    assert "2026-11-11" not in output


def test_invalid_health_records_report_unavailability(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    record(db, "walking-running-distance", "2026-11-18T07:00:00Z", "2026-11-18T08:00:00Z", value=-1, unit="m")
    record(db, "state-of-mind", "2026-11-18T07:01:00Z", "2026-11-18T07:01:00Z", value=2, category=1, unit="valence")
    record(
        db,
        "state-of-mind",
        "2026-11-18T07:02:00Z",
        "2026-11-18T07:02:00Z",
        value=0,
        category=1,
        unit="valence",
        sample=[1],
    )
    record(
        db,
        "state-of-mind",
        "2026-11-18T07:03:00Z",
        "2026-11-18T07:03:00Z",
        value=0,
        category=1,
        unit="valence",
        sample={"labels": [0], "associations": []},
    )
    record(
        db,
        "state-of-mind",
        "2026-11-18T08:00:00Z",
        "2026-11-18T10:00:00Z",
        value=0,
        category=1,
        unit="valence",
        sample={"labels": [7], "associations": []},
    )
    output = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-18T09:00:00+00:00"))
    assert "Today so far: unavailable (invalid records)" in output
    assert "Some records unavailable (invalid records)" in output
    assert "2 entries shown; 0 omitted" in output
    assert "Labels: unavailable" in output
    assert "07:02 +00:00 | Momentary emotion" in output
    assert "08:00 +00:00 | Momentary emotion" not in output


def test_empty_context_full_block(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    actual = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-18T09:00:00+00:00"))
    assert (
        actual
        == """## Health overview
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
  Deletion history: unknown"""
    )
    documentation = (Path(__file__).resolve().parents[1] / "docs" / "health-context.md").read_text()
    assert f"```text\n{actual}\n```" in documentation


def test_context_size_counts_multibyte_timezone_names(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    zone = timezone(timedelta(hours=1), "été")
    output = health_overview(db, zone, datetime.fromisoformat("2026-11-18T09:00:00+00:00"))
    assert "(été)" in output
    assert len(output.encode("utf-8")) <= 16 * 1024


def test_missing_database_does_not_create_it(tmp_path):
    db = tmp_path / "absent.db"
    text = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-16T09:00:00+00:00"))
    assert "unavailable" in text.lower()
    assert not db.exists()


def test_sleep_union_and_missing_are_not_zero(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    record(db, "sleep", "2026-11-15T23:00:00Z", "2026-11-16T07:00:00Z", category=0)
    record(db, "sleep", "2026-11-15T23:30:00Z", "2026-11-16T03:00:00Z", category=3)
    record(db, "sleep", "2026-11-16T02:30:00Z", "2026-11-16T06:00:00Z", category=4, source="other")
    record(db, "sleep", "2026-11-16T06:00:00Z", "2026-11-16T07:00:00Z", category=2)
    output = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-16T09:00:00+00:00"))
    assert "6h 30m" in output
    assert "no data" in output.lower()
    assert "Deletion history: unknown" in output


def test_overlapping_movement_is_not_double_counted(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    record(db, "walking-running-distance", "2026-11-16T08:00:00Z", "2026-11-16T08:10:00Z", value=100, unit="m")
    record(
        db,
        "walking-running-distance",
        "2026-11-16T08:00:00Z",
        "2026-11-16T08:10:00Z",
        value=100,
        unit="m",
        source="phone",
    )
    output = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-16T09:00:00+00:00"))
    assert "overlap" in output.lower()
    assert "200" not in output


def test_timezone_and_deleted_records(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    record(db, "walking-running-distance", "2026-11-15T18:00:00Z", "2026-11-15T18:10:00Z", value=100, unit="m")
    record(
        db, "walking-running-distance", "2026-11-15T19:00:00Z", "2026-11-15T19:10:00Z", value=999, unit="m", deleted=1
    )
    output = health_overview(db, ZoneInfo("Asia/Bangkok"), datetime.fromisoformat("2026-11-16T02:00:00+07:00"))
    assert "0.10 km" in output
    assert "999" not in output
    assert "Latest batch imported: unknown" in output


def test_only_health_channel_receives_overview(tmp_path):
    from talos.agent import AgentRunner, ConversationStore
    from talos.config import AgentConfig, ChannelConfig, VaultConfig
    from talos.vault import VaultSandbox

    db = tmp_path / "health.db"
    HealthKitImporter(db)
    store = ConversationStore(db)
    runner = AgentRunner(AgentConfig(), store, timezone="Asia/Bangkok")
    vault = VaultConfig(path=tmp_path)
    health = VaultSandbox(vault, ChannelConfig(name="health-food-sport", title="Health"))
    other = VaultSandbox(vault, ChannelConfig(name="gtd", title="Tasks"))
    assert "## Health overview" in runner._runtime_context(health)
    assert "## Health overview" not in runner._runtime_context(other)


def test_tool_is_scoped_and_does_not_log_health_values(tmp_path, monkeypatch):
    import sqlite3

    from talos.agent import AgentRunner, ConversationStore
    from talos.config import AgentConfig, ChannelConfig, VaultConfig
    from talos.tool_executor import execute_tool
    from talos.vault import VaultSandbox

    monkeypatch.setenv("TZ", "UTC")
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    store = ConversationStore(db)
    runner = AgentRunner(AgentConfig(), store, timezone="UTC")
    vault = VaultConfig(path=tmp_path)
    health = VaultSandbox(vault, ChannelConfig(name="health-food-sport", title="Health"))
    other = VaultSandbox(vault, ChannelConfig(name="gtd", title="Tasks"))
    assert any(t["function"]["name"] == "health_overview" for t in runner._active_tools(health))
    assert all(t["function"]["name"] != "health_overview" for t in runner._active_tools(other))
    assert "## Health overview" in execute_tool(health, store, "health_overview", {})
    assert "not enabled" in execute_tool(other, store, "health_overview", {})
    with contextlib.closing(sqlite3.connect(db)) as conn:
        rows = conn.execute("select result_preview from tool_logs where tool_name='health_overview'").fetchall()
        assert "## Health overview" in rows[0][0]
        assert "not enabled" in rows[1][0]


def test_pi_tool_and_runtime_use_same_configured_timezone(tmp_path, monkeypatch):
    import subprocess
    from unittest.mock import patch

    from talos.agent import AgentRunner
    from talos.config import AgentConfig, ChannelConfig, VaultConfig
    from talos.conversation_store import ConversationStore
    from talos.vault import VaultSandbox

    zones = []

    def overview(_db, zone):
        zones.append(zone.key)
        return "health context"

    monkeypatch.setattr("talos.health.overview.health_overview", overview)
    monkeypatch.setenv("TZ", "UTC")
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url="http://localhost:8000/v1", model="local"),
        ConversationStore(tmp_path / "db"),
        timezone="Asia/Bangkok",
    )
    sandbox = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="health-food-sport", title="Health"))

    def fake_pi(_root, _prompt, _tools, execute, **_kwargs):
        assert execute("health_overview", {}) == ("health context", False)
        events = [
            {
                "type": "message_end",
                "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": "ok"}]},
            }
        ]
        return subprocess.CompletedProcess([], 0, "\n".join(map(json.dumps, events)), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=fake_pi):
        assert runner.run_turn(sandbox, "hello") == "ok"
        assert runner.run_heartbeat(sandbox, "heartbeat") == "ok"
    assert zones == ["Asia/Bangkok"] * 4


def test_overview_baselines_and_validation_edges(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    # Contained sleep interval + prior night sleep + steps crossing boundary + prior day steps + blood oxygen
    record(db, "sleep", "2026-11-15T23:00:00Z", "2026-11-16T07:00:00Z", category=3)
    record(db, "sleep", "2026-11-16T01:00:00Z", "2026-11-16T03:00:00Z", category=4)
    record(db, "sleep", "2026-11-14T23:00:00Z", "2026-11-15T06:00:00Z", category=3)
    record(db, "walking-running-distance", "2026-11-15T23:50:00Z", "2026-11-16T00:10:00Z", value=50, unit="m")
    record(db, "walking-running-distance", "2026-11-14T10:00:00Z", "2026-11-14T11:00:00Z", value=2000, unit="m")
    record(db, "blood-oxygen", "2026-11-16T08:00:00Z", "2026-11-16T08:01:00Z", value=0.98, unit="fraction")

    output = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-16T09:00:00+00:00"))
    assert "Last night: 8h 00m" in output
    assert "Prior 7 nights: 7h 00m average (1/7 nights recorded)" in output
    assert "Today so far: unavailable (a sample crosses the reporting boundary)" in output
    assert "Prior 7 days: 2.00 km/day average (1/7 days available)" in output
    assert "Blood oxygen" not in output


def test_overview_invalid_records_and_naive_now(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    with pytest.raises(ValueError, match="timezone"):
        health_overview(db, ZoneInfo("UTC"), datetime(2026, 11, 16, 9, 0))

    record(db, "sleep", "2026-11-16T01:00:00", "2026-11-16T02:00:00Z", category=3)
    record(db, "walking-running-distance", "2026-11-16T08:10:00Z", "2026-11-16T08:00:00Z", value=10, unit="m")
    record(db, "blood-oxygen", "2026-11-16T08:00:00Z", "2026-11-16T08:01:00Z", value=1.5, unit="fraction")
    output = health_overview(db, ZoneInfo("UTC"), datetime.fromisoformat("2026-11-16T09:00:00+00:00"))
    assert "Last night: unavailable (invalid records)" in output
    assert "Today so far: unavailable (invalid records)" in output
    assert "Blood oxygen" not in output


def test_tool_executor_invalid_tz_and_unavailable_local_tz(tmp_path, monkeypatch):
    from datetime import datetime as real_datetime
    from typing import Any

    from talos.agent import ConversationStore
    from talos.config import ChannelConfig, VaultConfig
    from talos.tool_executor import execute_tool
    from talos.vault import VaultSandbox

    db = tmp_path / "health.db"
    HealthKitImporter(db)
    store = ConversationStore(db)
    health = VaultSandbox(VaultConfig(path=tmp_path), ChannelConfig(name="health-food-sport", title="Health"))

    monkeypatch.setenv("TZ", "Invalid/Zone_Does_Not_Exist")
    assert "## Health overview" in execute_tool(health, store, "health_overview", {})

    class _NoTzDatetime:
        @staticmethod
        def now() -> Any:
            class _Naive:
                def astimezone(self):
                    return real_datetime(2026, 11, 16, 9, 0)

            return _Naive()

    monkeypatch.delenv("TZ", raising=False)
    monkeypatch.setattr("talos.tool_executor.datetime", _NoTzDatetime)
    result = execute_tool(health, store, "health_overview", {})
    assert "Local timezone is unavailable" in result
