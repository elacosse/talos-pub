import json
import logging
import sqlite3
import uuid

import pytest
from fastapi.testclient import TestClient

from talos.health.healthkit_import import BatchError, HealthKitImporter, _parse
from talos.health.receiver import create_health_receiver

TOKEN = "a" * 64
AUTH = {"Authorization": "Bearer " + TOKEN}
UPLOAD = {**AUTH, "Content-Type": "application/json", "X-Talos-Receipt": "fingerprints-v1"}


def identifier():
    return str(uuid.uuid4())


def sample():
    return {
        "id": identifier(),
        "start": "2026-01-01T00:00:00Z",
        "end": "2026-01-01T00:01:00Z",
        "value": 100,
        "unit": "count",
        "source_name": "Demo",
        "source_bundle_id": "example.demo",
    }


def batch(samples, *, version=1, references=None):
    result = {
        "version": version,
        "batch_id": identifier(),
        "stream_id": identifier(),
        "sequence": 1,
        "created_at": "2026-01-01T01:00:00Z",
        "metric": "steps",
        "samples": samples,
        "sample_count": len(samples),
        "deleted_ids": [],
        "deleted_count": 0,
    }
    if references is not None:
        result["references"] = references
    return result


def data(value):
    return json.dumps(value, separators=(",", ":")).encode()


def test_capability_and_reference_receipts_remain_compatible(tmp_path, caplog):
    caplog.set_level(logging.INFO, logger="uvicorn.error")
    db = tmp_path / "health.db"
    client = TestClient(create_health_receiver(db, TOKEN))
    assert client.get("/v1/capabilities").status_code == 401
    assert client.get("/v1/capabilities", headers=AUTH).json() == {"reference_batches": 1}
    original = sample()
    first = client.post("/v1/batches", content=data(batch([original])), headers=UPLOAD)
    assert first.status_code == 201
    fingerprint = first.json()["fingerprints"][original["id"]]
    ref = batch([], version=2, references=[{"id": original["id"], "fingerprint": fingerprint}])
    wire = data(ref)
    assert client.post("/v1/batches", content=wire, headers=UPLOAD).status_code == 201
    assert client.post("/v1/batches", content=wire, headers=UPLOAD).status_code == 200
    assert "Health batch accepted: 1 references, 0 full records" in caplog.text
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM health_samples").fetchone()[0] == 1
    legacy = client.post(
        "/v1/batches", content=data(batch([sample()])), headers={**AUTH, "Content-Type": "application/json"}
    )
    assert isinstance(legacy.json(), dict) and all(isinstance(value, str) for value in legacy.json().values())


def test_missing_changed_or_deleted_references_never_commit(tmp_path):
    db = tmp_path / "health.db"
    client = TestClient(create_health_receiver(db, TOKEN))
    original = sample()
    first = client.post("/v1/batches", content=data(batch([original])), headers=UPLOAD)
    fingerprint = first.json()["fingerprints"][original["id"]]
    for reference in [
        {"id": identifier(), "fingerprint": fingerprint},
        {"id": original["id"], "fingerprint": "0" * 64},
    ]:
        result = client.post("/v1/batches", content=data(batch([], version=2, references=[reference])), headers=UPLOAD)
        assert result.status_code == 409 and result.json()["error"] == "references unavailable"
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE health_samples SET deleted=1 WHERE sample_id=?", (original["id"],))
    ref = {"id": original["id"], "fingerprint": fingerprint}
    result = client.post("/v1/batches", content=data(batch([], version=2, references=[ref])), headers=UPLOAD)
    assert result.status_code == 409 and result.json()["error"] == "references unavailable"
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT count(*) FROM health_batches").fetchone()[0] == 1
    reset = TestClient(create_health_receiver(tmp_path / "reset.db", TOKEN))
    missing = batch([], version=2, references=[ref])
    result = reset.post("/v1/batches", content=data(missing), headers=UPLOAD)
    assert result.status_code == 409 and result.json()["error"] == "references unavailable"
    full = {**missing, "version": 1, "samples": [original], "sample_count": 1}
    full.pop("references")
    assert reset.post("/v1/batches", content=data(full), headers=UPLOAD).status_code == 201
    assert reset.post("/v1/batches", content=data(full), headers=UPLOAD).status_code == 200


def test_reference_validation_and_receipt_races(tmp_path):
    original = sample()
    valid = {"id": original["id"], "fingerprint": "a" * 64}
    invalid = [
        batch([], version=1, references=[valid]),
        batch([], version=2, references="invalid"),
        batch([], version=2, references=[{}]),
        batch([], version=2, references=[{**valid, "fingerprint": "bad"}]),
        batch([], version=2, references=[valid, valid]),
        batch([original], version=2, references=[valid]),
    ]
    for value in invalid:
        with pytest.raises(BatchError):
            _parse(data(value))
    importer = HealthKitImporter(tmp_path / "health.db")
    raw = data(batch([original]))
    parsed = _parse(raw)
    with pytest.raises(BatchError, match="Batch acknowledgement"):
        importer.sample_fingerprints(raw, parsed)
    assert importer.import_batch(raw)
    with pytest.raises(BatchError, match="Batch acknowledgement"):
        importer.sample_fingerprints(raw + b" ", parsed)
    with sqlite3.connect(importer.db_path) as conn:
        conn.execute("UPDATE health_samples SET sample_json = '{}' WHERE sample_id = ?", (original["id"],))
    with pytest.raises(BatchError, match="Sample acknowledgement"):
        importer.sample_fingerprints(raw, parsed)
    with sqlite3.connect(importer.db_path) as conn:
        conn.execute("DELETE FROM health_samples WHERE sample_id = ?", (original["id"],))
    with pytest.raises(BatchError, match="Sample acknowledgement"):
        importer.sample_fingerprints(raw, parsed)
