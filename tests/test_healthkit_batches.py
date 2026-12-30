import json
import sqlite3
import uuid
from copy import deepcopy

import pytest

from talos.health.healthkit_import import BatchError, HealthKitImporter


def make_batch(**changes):
    batch = {
        "version": 1,
        "batch_id": str(uuid.uuid4()),
        "stream_id": str(uuid.uuid4()),
        "sequence": 1,
        "created_at": "2026-01-01T00:00:00Z",
        "metric": "steps",
        "samples": [
            {
                "id": str(uuid.uuid4()),
                "start": "2025-12-31T23:59:00Z",
                "end": "2026-01-01T00:00:00Z",
                "value": 12,
                "unit": "count",
                "source_name": "Watch",
                "source_bundle_id": "com.example.watch",
            }
        ],
        "deleted_ids": [],
        "sample_count": 1,
        "deleted_count": 0,
    }
    batch.update(changes)
    return batch


def data(batch):
    return json.dumps(batch).encode()


def test_import_replay_is_idempotent_and_preserves_source(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    batch = make_batch()
    assert importer.import_batch(data(batch)) is True
    assert importer.import_batch(data(batch)) is False
    with sqlite3.connect(db) as conn:
        assert conn.execute("select count(*) from health_samples").fetchone()[0] == 1
        assert conn.execute("select source_bundle_id from health_samples").fetchone()[0] == "com.example.watch"


def test_rejects_gap_and_conflicting_replay_without_partial_write(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    first = make_batch()
    importer.import_batch(data(first))
    missing = make_batch(stream_id=first["stream_id"], sequence=3, previous_batch_id=str(uuid.uuid4()))
    with pytest.raises(BatchError):
        importer.import_batch(data(missing))
    changed = deepcopy(first)
    changed["samples"][0]["value"] = 100
    with pytest.raises(BatchError):
        importer.import_batch(data(changed))
    with sqlite3.connect(db) as conn:
        assert conn.execute("select count(*) from health_samples").fetchone()[0] == 1
        assert conn.execute("select count(*) from health_batches").fetchone()[0] == 1


def test_deletion_keeps_sample_and_is_idempotent(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    first = make_batch()
    importer.import_batch(data(first))
    second = make_batch(
        stream_id=first["stream_id"],
        sequence=2,
        previous_batch_id=first["batch_id"],
        samples=[],
        sample_count=0,
        deleted_ids=[first["samples"][0]["id"]],
        deleted_count=1,
    )
    importer.import_batch(data(second))
    with sqlite3.connect(db) as conn:
        assert conn.execute("select deleted from health_samples").fetchone()[0] == 1
        assert conn.execute("select count(*) from health_deletions").fetchone()[0] == 1


def test_invalid_sample_rejects_whole_batch(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    batch = make_batch()
    batch["samples"].append({"id": "bad"})
    batch["sample_count"] = 2
    with pytest.raises(BatchError):
        importer.import_batch(data(batch))
    with sqlite3.connect(db) as conn:
        assert conn.execute("select count(*) from health_samples").fetchone()[0] == 0


def test_out_of_order_batch_can_be_retried_after_predecessor(tmp_path):
    importer = HealthKitImporter(tmp_path / "talos.db")
    first = make_batch()
    second = make_batch(stream_id=first["stream_id"], sequence=2, previous_batch_id=first["batch_id"])
    with pytest.raises(BatchError, match="predecessor"):
        importer.import_batch(data(second))
    assert importer.import_batch(data(first))
    assert importer.import_batch(data(second))


def test_conflicting_sample_rolls_back_entire_batch(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    first = make_batch()
    importer.import_batch(data(first))
    conflicting = deepcopy(first["samples"][0])
    conflicting["value"] = 999
    second = make_batch(
        stream_id=first["stream_id"],
        sequence=2,
        previous_batch_id=first["batch_id"],
        samples=[make_batch()["samples"][0], conflicting],
        sample_count=2,
    )
    with pytest.raises(BatchError, match="Sample identifier"):
        importer.import_batch(data(second))
    with sqlite3.connect(db) as conn:
        assert conn.execute("select count(*) from health_samples").fetchone()[0] == 1
        assert conn.execute("select count(*) from health_batches").fetchone()[0] == 1


def test_unknown_metric_or_malformed_counts_are_rejected(tmp_path):
    importer = HealthKitImporter(tmp_path / "talos.db")
    for batch in (make_batch(metric="unknown"), make_batch(sample_count=True), make_batch(version=True)):
        with pytest.raises(BatchError):
            importer.import_batch(data(batch))


def test_view_does_not_invent_missing_values(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    with sqlite3.connect(db) as conn:
        assert conn.execute("select count(*) from health_records").fetchone()[0] == 0
    importer.import_batch(data(make_batch()))
    with sqlite3.connect(db) as conn:
        assert conn.execute("select category, timezone from health_records").fetchone() == (None, None)


def test_sqlite_failure_rolls_back_batch_and_can_retry(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    batch = make_batch()
    with sqlite3.connect(db) as conn:
        conn.execute(
            "CREATE TRIGGER fail_health_insert BEFORE INSERT ON health_samples BEGIN SELECT RAISE(ABORT, 'simulated failure'); END"
        )
    with pytest.raises(sqlite3.IntegrityError):
        importer.import_batch(data(batch))
    with sqlite3.connect(db) as conn:
        assert conn.execute("select count(*) from health_batches").fetchone()[0] == 0
        assert conn.execute("select count(*) from health_samples").fetchone()[0] == 0
        conn.execute("DROP TRIGGER fail_health_insert")
    assert importer.import_batch(data(batch))


def test_reexport_does_not_restore_deleted_samples_and_marks_uncertainty(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    first = make_batch()
    importer.import_batch(data(first))
    deletion = make_batch(
        stream_id=first["stream_id"],
        sequence=2,
        previous_batch_id=first["batch_id"],
        samples=[],
        sample_count=0,
        deleted_ids=[first["samples"][0]["id"]],
        deleted_count=1,
    )
    importer.import_batch(data(deletion))
    reexport = make_batch(samples=deepcopy(first["samples"]), reconciliation_incomplete=True)
    assert importer.import_batch(data(reexport))
    with sqlite3.connect(db) as conn:
        row = conn.execute(
            "select deleted, reconciliation_incomplete from health_records where provenance='healthkit'"
        ).fetchone()
        assert row == (1, 1)
        assert conn.execute("select count(*) from health_samples").fetchone()[0] == 1


def test_range_backfill_is_independent_and_deduplicates_overlaps(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    first = make_batch()
    assert importer.import_batch(data(first))
    backfill = make_batch(
        samples=deepcopy(first["samples"]),
        range_start="2025-12-31T00:00:00Z",
        range_end_exclusive="2026-01-02T00:00:00Z",
    )
    assert importer.import_batch(data(backfill))
    second = make_batch(stream_id=first["stream_id"], sequence=2, previous_batch_id=first["batch_id"])
    assert importer.import_batch(data(second))
    with sqlite3.connect(db) as conn:
        assert conn.execute("select count(*) from health_samples").fetchone()[0] == 2
        assert conn.execute("select count(*) from health_batches").fetchone()[0] == 3


def test_fresh_stream_imports_without_missing_predecessor_and_tracks_future_deletions(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    existing = make_batch(range_start="2025-12-31T00:00:00Z", range_end_exclusive="2026-01-02T00:00:00Z")
    assert importer.import_batch(data(existing))
    orphan = make_batch(sequence=8, previous_batch_id=str(uuid.uuid4()))
    with pytest.raises(BatchError, match="predecessor"):
        importer.import_batch(data(orphan))
    fresh = make_batch(samples=deepcopy(existing["samples"]), reconciliation_incomplete=True)
    assert importer.import_batch(data(fresh))
    deletion = make_batch(
        stream_id=fresh["stream_id"],
        sequence=2,
        previous_batch_id=fresh["batch_id"],
        samples=[],
        sample_count=0,
        deleted_ids=[fresh["samples"][0]["id"]],
        deleted_count=1,
    )
    assert importer.import_batch(data(deletion))
    assert not importer.import_batch(data(deletion))
    with sqlite3.connect(db) as conn:
        assert conn.execute("select count(*), sum(deleted) from health_samples").fetchone() == (1, 1)
        assert conn.execute("select reconciliation_incomplete from health_records").fetchone() == (1,)


def test_invalid_range_metadata_rejects_batch_without_partial_import(tmp_path):
    db = tmp_path / "talos.db"
    importer = HealthKitImporter(db)
    for changes in (
        {"range_start": "2026-01-01T00:00:00Z"},
        {"range_start": "2026-01-02T00:00:00Z", "range_end_exclusive": "2026-01-01T00:00:00Z"},
        {"range_start": "2026-02-01T00:00:00Z", "range_end_exclusive": "2026-02-02T00:00:00Z"},
        {
            "range_start": "2025-12-31T00:00:00Z",
            "range_end_exclusive": "2026-01-02T00:00:00Z",
            "deleted_ids": [str(uuid.uuid4())],
            "deleted_count": 1,
        },
    ):
        with pytest.raises(BatchError):
            importer.import_batch(data(make_batch(**changes)))
    with sqlite3.connect(db) as conn:
        assert conn.execute("select count(*) from health_batches").fetchone()[0] == 0


def test_parse_validation_edges_and_cross_metric_conflicts(tmp_path):
    importer = HealthKitImporter(tmp_path / "talos.db")

    # Size limit on batch and legacy
    with pytest.raises(BatchError, match="size limit"):
        importer.import_batch(b"x" * (64 * 1024 * 1024 + 1))
    with pytest.raises(BatchError, match="encoding"):
        importer.import_batch(b"\xff")
    with pytest.raises(BatchError, match="Duplicate JSON key"):
        importer.import_batch(b'{"version":1,"version":1}')
    with pytest.raises(BatchError, match="JSON number"):
        importer.import_batch(b'{"version":1,"x":NaN}')
    bad_qty = make_batch()
    bad_qty["samples"][0]["value"] = -1
    with pytest.raises(BatchError, match="Invalid quantity sample"):
        importer.import_batch(data(bad_qty))

    dup_sample = make_batch()
    dup_sample["samples"].append(deepcopy(dup_sample["samples"][0]))
    dup_sample["sample_count"] = 2

    bad_end = make_batch()
    bad_end["samples"][0]["end"] = "2025-12-31T23:58:00Z"

    bad_cat = make_batch(
        metric="sleep",
        samples=[
            {
                "id": str(uuid.uuid4()),
                "start": "2025-12-31T23:59:00Z",
                "end": "2026-01-01T00:00:00Z",
                "category": "not-int",
                "source_name": "Watch",
                "source_bundle_id": "com.example.watch",
            }
        ],
    )

    dup_del_id = str(uuid.uuid4())
    for invalid_payload in (
        make_batch(batch_id=123),
        make_batch(created_at="2026-01-01T00:00:00"),
        make_batch(created_at="not-a-date"),
        make_batch(sequence=0),
        make_batch(reconciliation_incomplete="yes"),
        make_batch(samples="not-a-list"),
        make_batch(deleted_count=1),
        make_batch(samples=["not-a-dict"], sample_count=1),
        dup_sample,
        bad_end,
        make_batch(
            samples=[
                {
                    **make_batch()["samples"][0],
                    "source_name": "   ",
                }
            ]
        ),
        bad_cat,
        make_batch(samples=[], sample_count=0, deleted_ids=[dup_del_id, dup_del_id], deleted_count=2),
    ):
        with pytest.raises(BatchError):
            importer.import_batch(data(invalid_payload))

    # Valid sample with timezone metadata
    with_tz = make_batch()
    with_tz["samples"][0]["timezone"] = "Asia/Bangkok"
    assert importer.import_batch(data(with_tz))

    # Cross-metric conflicts between samples and deletions
    sample_id = with_tz["samples"][0]["id"]
    del_sleep = make_batch(
        metric="sleep",
        samples=[],
        sample_count=0,
        deleted_ids=[sample_id],
        deleted_count=1,
    )
    with pytest.raises(BatchError, match="existing sample"):
        importer.import_batch(data(del_sleep))

    del_only_id = str(uuid.uuid4())
    del_steps = make_batch(
        metric="steps",
        samples=[],
        sample_count=0,
        deleted_ids=[del_only_id],
        deleted_count=1,
    )
    assert importer.import_batch(data(del_steps))

    add_sleep_same_id = make_batch(
        metric="sleep",
        samples=[
            {
                "id": del_only_id,
                "start": "2025-12-31T23:59:00Z",
                "end": "2026-01-01T00:00:00Z",
                "category": 3,
                "source_name": "Watch",
                "source_bundle_id": "com.example.watch",
            }
        ],
    )
    with pytest.raises(BatchError, match="existing deletion"):
        importer.import_batch(data(add_sleep_same_id))

    del_sleep_same_id = make_batch(
        metric="sleep",
        samples=[],
        sample_count=0,
        deleted_ids=[del_only_id],
        deleted_count=1,
    )
    with pytest.raises(BatchError, match="existing deletion"):
        importer.import_batch(data(del_sleep_same_id))


def test_state_of_mind_round_trip_retry_and_deletion(tmp_path):
    importer = HealthKitImporter(tmp_path / "talos.db")
    sample = {
        "id": str(uuid.uuid4()),
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-01T00:00:00Z",
        "value": -0.5,
        "category": 1,
        "unit": "valence",
        "labels": [3, 7],
        "associations": [1, 17],
        "source_name": "Health",
        "source_bundle_id": "com.apple.Health",
    }
    first = make_batch(metric="state-of-mind", samples=[sample])
    assert importer.import_batch(data(first))
    assert not importer.import_batch(data(first))
    with sqlite3.connect(tmp_path / "talos.db") as conn:
        row = conn.execute("select value,category,unit,sample_json from health_samples").fetchone()
        assert row[:3] == (-0.5, 1, "valence")
        assert json.loads(row[3])["labels"] == [3, 7]
        assert json.loads(row[3])["associations"] == [1, 17]
    deletion = make_batch(
        metric="state-of-mind",
        stream_id=first["stream_id"],
        sequence=2,
        previous_batch_id=first["batch_id"],
        samples=[],
        sample_count=0,
        deleted_ids=[sample["id"]],
        deleted_count=1,
    )
    assert importer.import_batch(data(deletion))
    with sqlite3.connect(tmp_path / "talos.db") as conn:
        assert conn.execute("select deleted from health_samples").fetchone() == (1,)


@pytest.mark.parametrize(
    "field,value",
    [("value", -1.1), ("value", 1.1), ("category", 0), ("labels", "happy"), ("labels", [True]), ("associations", [-1])],
)
def test_state_of_mind_rejects_invalid_payload(tmp_path, field, value):
    sample = {
        "id": str(uuid.uuid4()),
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-01T00:00:00Z",
        "value": 0.0,
        "category": 1,
        "unit": "valence",
        "labels": [],
        "associations": [],
        "source_name": "Health",
        "source_bundle_id": "com.apple.Health",
    }
    sample[field] = value
    with pytest.raises(BatchError):
        HealthKitImporter(tmp_path / "talos.db").import_batch(
            data(make_batch(metric="state-of-mind", samples=[sample]))
        )
