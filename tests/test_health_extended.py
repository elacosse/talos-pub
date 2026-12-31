import json
import sqlite3
import uuid

import pytest

from talos.health.healthkit_import import BatchError, HealthKitImporter


def batch(metric, sample):
    return {
        "version": 1,
        "batch_id": str(uuid.uuid4()),
        "stream_id": str(uuid.uuid4()),
        "sequence": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "metric": metric,
        "samples": [sample],
        "sample_count": 1,
        "deleted_ids": [],
        "deleted_count": 0,
    }


def sample(**fields):
    return {
        "id": str(uuid.uuid4()),
        "start": "2025-12-31T23:00:00Z",
        "end": "2026-01-01T00:00:00Z",
        "source_name": "Watch",
        "source_bundle_id": "example.watch",
        **fields,
    }


def encoded(value):
    return json.dumps(value).encode()


@pytest.mark.parametrize(
    ("metric", "unit"), [("heart-rate", "bpm"), ("resting-heart-rate", "bpm"), ("heart-rate-variability", "ms")]
)
def test_heart_samples_are_imported_with_identity_and_unit(tmp_path, metric, unit):
    importer = HealthKitImporter(tmp_path / "health.db")
    measurement = sample(value=64.5, unit=unit)
    assert importer.import_batch(encoded(batch(metric, measurement)))
    with sqlite3.connect(tmp_path / "health.db") as conn:
        assert conn.execute("SELECT sample_id, metric, unit FROM health_samples").fetchone() == (
            measurement["id"],
            metric,
            unit,
        )


def test_workout_is_preserved_and_replay_is_idempotent(tmp_path):
    db = tmp_path / "health.db"
    importer = HealthKitImporter(db)
    workout = sample(activity_type=37, duration_seconds=3500, distance_m=5000, active_energy_kcal=300)
    record = batch("workout", workout)
    assert importer.import_batch(encoded(record))
    assert not importer.import_batch(encoded(record))
    with sqlite3.connect(db) as conn:
        (raw,) = conn.execute("SELECT sample_json FROM health_samples").fetchone()
        assert json.loads(raw) == workout


@pytest.mark.parametrize("field,value", [("activity_type", -1), ("duration_seconds", -1), ("distance_m", -1)])
def test_invalid_workout_does_not_commit(tmp_path, field, value):
    db = tmp_path / "health.db"
    importer = HealthKitImporter(db)
    workout = sample(activity_type=37, duration_seconds=3500)
    workout[field] = value
    with pytest.raises(BatchError):
        importer.import_batch(encoded(batch("workout", workout)))
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM health_batches").fetchone()[0] == 0


def test_workout_deletion_and_replayed_range_remain_deleted(tmp_path):
    db = tmp_path / "health.db"
    importer = HealthKitImporter(db)
    workout = sample(activity_type=37, duration_seconds=3500, metadata={"indoor": True})
    first = batch("workout", workout)
    assert importer.import_batch(encoded(first))
    deletion = batch("workout", workout)
    deletion.update(
        stream_id=first["stream_id"],
        sequence=2,
        previous_batch_id=first["batch_id"],
        samples=[],
        sample_count=0,
        deleted_ids=[workout["id"]],
        deleted_count=1,
    )
    assert importer.import_batch(encoded(deletion))
    assert importer.import_batch(encoded(batch("workout", workout)))
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*), max(deleted) FROM health_samples").fetchone() == (1, 1)


@pytest.mark.parametrize("metadata", [[], {"": "x"}, {"key": []}, {"key": "x" * 4097}])
def test_workout_rejects_invalid_metadata(tmp_path, metadata):
    importer = HealthKitImporter(tmp_path / "health.db")
    workout = sample(activity_type=37, duration_seconds=1, metadata=metadata)
    with pytest.raises(BatchError, match="metadata"):
        importer.import_batch(encoded(batch("workout", workout)))


def test_existing_database_accepts_extended_records_without_changing_old_samples(tmp_path):
    db = tmp_path / "health.db"
    importer = HealthKitImporter(db)
    original = sample(value=25, unit="count")
    importer.import_batch(encoded(batch("steps", original)))
    importer = HealthKitImporter(db)
    workout = sample(activity_type=37, duration_seconds=30)
    importer.import_batch(encoded(batch("workout", workout)))
    with sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True) as conn:
        rows = conn.execute("SELECT metric, sample_id FROM health_samples ORDER BY metric").fetchall()
    assert rows == [("steps", original["id"]), ("workout", workout["id"])]


def test_malformed_new_sample_rejects_entire_batch(tmp_path):
    db = tmp_path / "health.db"
    importer = HealthKitImporter(db)
    first = sample(activity_type=37, duration_seconds=30)
    invalid = sample(activity_type=37, duration_seconds="30")
    record = batch("workout", first)
    record.update(samples=[first, invalid], sample_count=2)
    with pytest.raises(BatchError):
        importer.import_batch(encoded(record))
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM health_samples").fetchone()[0] == 0
