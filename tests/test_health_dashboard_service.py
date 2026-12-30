import json
import sqlite3
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from talos.health.dashboard import create_dashboard
from talos.health.healthkit_import import HealthKitImporter


def test_dashboard_api_reads_database_and_disables_caching(tmp_path):
    db = tmp_path / "health.db"
    HealthKitImporter(db)
    client = TestClient(create_dashboard(db, UTC, "owner@example.com"))
    denied = client.get("/api/health")
    assert denied.status_code == 403
    assert denied.headers["cache-control"] == "no-store"
    assert client.get("/", headers={"Tailscale-User-Login": "other@example.com"}).status_code == 403
    client.headers["Tailscale-User-Login"] = "owner@example.com"
    response = client.get("/api/health?days=7")
    assert response.status_code == 200
    assert response.json()["days"] == 7
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert client.get("/api/health?days=999").status_code == 422
    assert client.post("/api/health").status_code == 405
    assert client.get("/").status_code == 200
    assert "Health dashboard" in client.get("/").text
    assert client.get("/dashboard.js").headers["content-type"].startswith("text/javascript")
    assert client.get("/dashboard.css").status_code == 200
    assert client.get("/dashboard.py").status_code == 404


@pytest.mark.parametrize("login", ["", " owner@example.com", "é@example.com"])
def test_dashboard_rejects_unsafe_login_configuration(tmp_path, login):
    with pytest.raises(ValueError, match="login"):
        create_dashboard(tmp_path / "health.db", UTC, login)


def test_dashboard_reports_database_failure_without_private_details(tmp_path, monkeypatch):
    from talos.health import dashboard

    def fail(*args):
        raise sqlite3.OperationalError("private database path")

    monkeypatch.setattr(dashboard, "dashboard_data", fail)
    client = TestClient(create_dashboard(tmp_path / "health.db", UTC, "owner@example.com"))
    client.headers["Tailscale-User-Login"] = "owner@example.com"
    response = client.get("/api/health?days=30")
    assert response.status_code == 503
    assert response.json() == {"error": "Health data unavailable"}
    assert "private database path" not in response.text
    assert response.headers["cache-control"] == "no-store"


def test_dashboard_server_requires_configuration_and_binds_loopback(tmp_path, monkeypatch):
    import runpy

    import uvicorn

    from talos.health.dashboard import main

    monkeypatch.delenv("TALOS_HEALTH_DB_PATH", raising=False)
    with pytest.raises(ValueError, match="absolute"):
        main()
    monkeypatch.setenv("TALOS_HEALTH_DB_PATH", str(tmp_path / "health.db"))
    monkeypatch.delenv("TALOS_HEALTH_TIMEZONE", raising=False)
    with pytest.raises(ValueError, match="timezone"):
        main()
    monkeypatch.setenv("TALOS_HEALTH_TIMEZONE", "Asia/Bangkok")
    monkeypatch.delenv("TALOS_HEALTH_ALLOWED_LOGIN", raising=False)
    with pytest.raises(ValueError, match="login"):
        main()
    monkeypatch.setenv("TALOS_HEALTH_ALLOWED_LOGIN", "owner@example.com")
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append(kwargs))
    main()
    assert calls == [{"host": "127.0.0.1", "port": 8768, "access_log": False, "server_header": False}]
    runpy.run_module("talos.health.dashboard", run_name="__main__")
    assert len(calls) == 2


def test_imported_samples_appear_in_dashboard_and_deleted_samples_disappear(tmp_path):
    db = tmp_path / "health.db"
    importer = HealthKitImporter(db)
    now = datetime.now(UTC) - timedelta(minutes=5)
    sample = {
        "id": str(uuid.uuid4()),
        "start": now.isoformat(),
        "end": now.isoformat(),
        "value": 65,
        "unit": "bpm",
        "source_name": "Demo",
        "source_bundle_id": "example.demo",
    }
    first = {
        "version": 1,
        "batch_id": str(uuid.uuid4()),
        "stream_id": str(uuid.uuid4()),
        "sequence": 1,
        "created_at": now.isoformat(),
        "metric": "heart-rate",
        "samples": [sample],
        "sample_count": 1,
        "deleted_ids": [],
        "deleted_count": 0,
    }
    importer.import_batch(json.dumps(first).encode())
    workout = {
        "id": str(uuid.uuid4()),
        "start": now.isoformat(),
        "end": now.isoformat(),
        "activity_type": 37,
        "duration_seconds": 1800,
        "source_name": "Demo",
        "source_bundle_id": "example.demo",
    }
    workout_batch = dict(
        first, batch_id=str(uuid.uuid4()), stream_id=str(uuid.uuid4()), metric="workout", samples=[workout]
    )
    importer.import_batch(json.dumps(workout_batch).encode())
    old_sample = dict(sample, id=str(uuid.uuid4()), value=100, unit="count")
    old_batch = dict(
        first, batch_id=str(uuid.uuid4()), stream_id=str(uuid.uuid4()), metric="steps", samples=[old_sample]
    )
    importer.import_batch(json.dumps(old_batch).encode())
    client = TestClient(create_dashboard(db, UTC, "owner@example.com"))
    client.headers["Tailscale-User-Login"] = "owner@example.com"
    response = client.get("/api/health?days=7")
    day = now.date().isoformat()
    assert response.json()["series"]["heart-rate"][day]["value"] == 65
    assert response.json()["series"]["steps"][day]["value"] == 100
    assert response.json()["workouts"][0]["id"] == workout["id"]
    assert response.json()["last_import"] is not None
    deletion = dict(
        first,
        batch_id=str(uuid.uuid4()),
        sequence=2,
        previous_batch_id=first["batch_id"],
        samples=[],
        sample_count=0,
        deleted_ids=[sample["id"]],
        deleted_count=1,
    )
    importer.import_batch(json.dumps(deletion).encode())
    assert client.get("/api/health?days=7").json()["series"]["heart-rate"][day]["value"] is None
