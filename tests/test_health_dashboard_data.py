import json
import sqlite3
from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from talos.health.dashboard_data import dashboard_data
from talos.health.healthkit_import import HealthKitImporter


def test_dashboard_reports_per_metric_import_and_uncertainty(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO health_batches (batch_id, stream_id, sequence, metric, content_hash, created_at, imported_at) "
            "VALUES ('b', 's', 1, 'steps', 'h', '2026-11-01T00:00:00Z', '2026-11-02 03:04:05')"
        )
        conn.execute("INSERT INTO health_reconciliation (metric, first_batch_id) VALUES ('steps', 'b')")
    result = dashboard_data(db, UTC, datetime(2026, 11, 17, 9, tzinfo=UTC), 7)
    assert result["metric_status"]["steps"] == {
        "last_import": "2026-11-02T03:04:05+00:00",
        "reconciliation_incomplete": True,
    }
    assert result["metric_status"]["sleep"] == {"last_import": None, "reconciliation_incomplete": False}


def insert(
    db, metric, start, end, *, value=None, category=None, unit=None, deleted=0, raw="{}", source="Watch", bundle="watch"
):
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO health_samples (sample_id, metric, start, end, value, category, unit, source_name, "
            "source_bundle_id, sample_json, first_batch_id, deleted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                f"{metric}-{start}-{end}-{value}",
                metric,
                start,
                end,
                value,
                category,
                unit,
                source,
                bundle,
                raw,
                "x",
                deleted,
            ),
        )


def test_dashboard_reads_local_days_and_merges_overlapping_sleep(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    insert(db, "sleep", "2026-11-16T23:00:00+00:00", "2026-11-17T04:00:00+00:00", category=3)
    insert(db, "sleep", "2026-11-17T03:00:00+00:00", "2026-11-17T05:00:00+00:00", category=4)
    insert(db, "steps", "2026-11-17T02:00:00+00:00", "2026-11-17T02:30:00+00:00", value=100, unit="count")
    insert(db, "steps", "2026-11-17T02:10:00+00:00", "2026-11-17T02:40:00+00:00", value=80, unit="count")
    result = dashboard_data(db, ZoneInfo("UTC"), datetime(2026, 11, 17, 9, tzinfo=UTC), 7)
    assert result["today"] == "2026-11-17"
    assert result["series"]["sleep"]["2026-11-17"]["value"] == 6 * 3600
    assert result["series"]["steps"]["2026-11-17"]["status"] == "overlapping samples"
    assert result["series"]["steps"]["2026-11-16"]["value"] is None


def test_dashboard_excludes_deleted_and_preserves_zero(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    insert(db, "heart-rate", "2026-11-17T05:00:00Z", "2026-11-17T05:00:00Z", value=70, unit="bpm", deleted=1)
    insert(db, "steps", "2026-11-17T06:00:00Z", "2026-11-17T06:15:00Z", value=0, unit="count")
    result = dashboard_data(db, ZoneInfo("UTC"), datetime(2026, 11, 17, 9, tzinfo=UTC), 7)
    assert result["series"]["steps"]["2026-11-17"]["value"] == 0
    assert result["series"]["heart-rate"]["2026-11-17"]["value"] is None


def test_dashboard_rejects_unbounded_range_and_does_not_create_database(tmp_path):
    db = tmp_path / "absent.db"
    with pytest.raises(ValueError):
        dashboard_data(db, UTC, datetime(2026, 11, 17, tzinfo=UTC), 1000)
    with pytest.raises(sqlite3.Error):
        dashboard_data(db, UTC, datetime(2026, 11, 17, tzinfo=UTC), 7)
    assert not db.exists()


def test_dashboard_ignores_unknown_metrics_and_marks_corrupt_records_unavailable(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    insert(db, "unknown", "2026-11-17T01:00:00Z", "2026-11-17T01:00:00Z")
    insert(db, "sleep", "2026-11-17T03:00:00Z", "2026-11-17T02:00:00Z", category=3)
    insert(db, "mindful-session", "2026-11-17T04:00:00Z", "2026-11-17T05:00:00Z")
    insert(db, "workout", "2026-11-17T06:00:00Z", "2026-11-17T07:00:00Z", raw="{}")
    result = dashboard_data(db, UTC, datetime(2026, 11, 17, 9, tzinfo=UTC), 7)
    for metric in ("sleep", "mindful-session", "workout"):
        assert result["series"][metric]["2026-11-17"]["status"] == "invalid records"


def test_dashboard_respects_daylight_saving_time_and_record_units(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    insert(db, "sleep", "2026-03-08T06:00:00Z", "2026-03-08T09:00:00Z", category=3)
    insert(db, "heart-rate", "2026-03-08T06:30:00Z", "2026-03-08T06:30:00Z", value=60, unit="bpm")
    insert(db, "heart-rate", "2026-03-08T08:30:00Z", "2026-03-08T08:30:00Z", value=80, unit="bpm")
    insert(db, "blood-oxygen", "2026-03-08T06:00:00Z", "2026-03-08T06:00:00Z", value=0.96, unit="fraction")
    result = dashboard_data(db, ZoneInfo("America/New_York"), datetime(2026, 3, 8, 16, tzinfo=UTC), 7)
    assert result["series"]["sleep"]["2026-03-08"]["value"] == 10800
    assert result["series"]["heart-rate"]["2026-03-08"]["value"] == 70
    assert result["series"]["blood-oxygen"]["2026-03-08"]["value"] == 0.96


def test_dashboard_reports_unreliable_values_and_workouts(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    insert(db, "resting-heart-rate", "2026-11-17T02:00:00Z", "2026-11-17T02:00:00Z", value=55, unit="bad")
    insert(db, "walking-running-distance", "2026-11-16T23:50:00Z", "2026-11-17T00:10:00Z", value=100, unit="m")
    workout = {"start": "2026-11-17T03:00:00Z", "duration_seconds": 600, "activity_type": 37}
    insert(db, "workout", workout["start"], "2026-11-17T03:10:00Z", raw=json.dumps(workout))
    result = dashboard_data(db, UTC, datetime(2026, 11, 17, 9, tzinfo=UTC), 7)
    assert result["series"]["resting-heart-rate"]["2026-11-17"]["status"] == "invalid records"
    assert result["series"]["walking-running-distance"]["2026-11-17"]["status"] == "estimated"
    assert result["series"]["walking-running-distance"]["2026-11-17"]["value"] == 50
    assert result["series"]["workout"]["2026-11-17"]["value"] == 600
    assert result["workouts"] == [workout]


def test_movement_estimates_prioritize_watch_and_flag_proration(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    insert(
        db,
        "steps",
        "2026-11-17T01:00:00Z",
        "2026-11-17T02:00:00Z",
        value=80,
        unit="count",
        source="iPhone",
        bundle="phone",
    )
    insert(
        db,
        "steps",
        "2026-11-17T01:15:00Z",
        "2026-11-17T01:45:00Z",
        value=60,
        unit="count",
        source="Watch Series 11",
        bundle="watch",
    )
    result = dashboard_data(db, UTC, datetime(2026, 11, 17, 9, tzinfo=UTC), 7)
    assert result["series"]["steps"]["2026-11-17"] == {"value": 100, "status": "estimated"}


def test_movement_preserves_instantaneous_zero_and_prioritizes_health(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    instant = "2026-11-17T01:00:00Z"
    insert(db, "steps", instant, instant, value=0, unit="count", source="Apple Health", bundle="health")
    insert(db, "steps", instant, instant, value=50, unit="count", source="iPhone", bundle="phone")
    result = dashboard_data(db, UTC, datetime(2026, 11, 17, 9, tzinfo=UTC), 7)
    assert result["series"]["steps"]["2026-11-17"] == {"value": 0, "status": "estimated"}


@pytest.mark.parametrize(("recorded", "expected"), [(24, 100.0), (23, None)])
def test_baseline_uses_prior_thirty_completed_days_even_for_seven_day_view(tmp_path, recorded, expected):
    from datetime import timedelta

    db = tmp_path / "health.db"
    HealthKitImporter(db)
    now = datetime(2026, 11, 17, 9, tzinfo=UTC)
    for offset in range(1, recorded + 1):
        start = (now - timedelta(days=offset)).isoformat()
        end = (now - timedelta(days=offset) + timedelta(minutes=1)).isoformat()
        insert(db, "steps", start, end, value=100, unit="count")
    result = dashboard_data(db, UTC, now, 7)
    assert result["baseline"]["steps"]["value"] == expected
    assert result["baseline"]["steps"]["recorded_days"] == recorded
    assert result["baseline"]["steps"]["current_is_partial"] is True
    assert result["baseline"]["steps"]["start"] == "2026-10-18"
    assert result["baseline"]["steps"]["end"] == "2026-11-16"
    assert len(result["series"]["steps"]) == 7


def test_dashboard_reports_last_database_import(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO health_batches (batch_id,stream_id,sequence,metric,content_hash,created_at,imported_at) "
            "VALUES ('a','b',1,'steps','hash','2026-11-17T01:00:00Z','2026-11-17 02:00:00')"
        )
    result = dashboard_data(db, UTC, datetime(2026, 11, 17, 9, tzinfo=UTC), 7)
    assert result["last_import"] == "2026-11-17T02:00:00+00:00"
