import json
import uuid

from fastapi.testclient import TestClient

from talos.health.receiver import create_health_receiver

TOKEN = "a" * 64


def batch(**changes):
    value = {
        "version": 1,
        "batch_id": str(uuid.uuid4()),
        "stream_id": str(uuid.uuid4()),
        "sequence": 1,
        "created_at": "2026-11-17T00:00:00Z",
        "metric": "steps",
        "samples": [],
        "deleted_ids": [],
        "sample_count": 0,
        "deleted_count": 0,
    }
    value.update(changes)
    return json.dumps(value, separators=(",", ":")).encode()


def test_auth_validation_and_replay(tmp_path):
    db = tmp_path / "health.db"
    client = TestClient(create_health_receiver(db, TOKEN))
    raw = batch()
    assert client.post("/v1/batches", content=raw).status_code == 401
    assert client.post("/v1/batches", content=raw, headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert not db.exists()
    headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}
    assert client.post("/v1/batches", content=b"bad", headers=headers).status_code == 422
    first = client.post("/v1/batches", content=raw, headers=headers)
    assert first.status_code == 201
    assert first.json()["batch_id"] == json.loads(raw)["batch_id"]
    assert client.post("/v1/batches", content=raw, headers=headers).status_code == 200
    conflict = json.loads(raw)
    conflict["created_at"] = "2026-11-18T00:00:00Z"
    assert client.post("/v1/batches", json=conflict, headers=headers).status_code == 409
    assert (
        client.post(
            "/v1/batches", content=batch(sequence=2, previous_batch_id=str(uuid.uuid4())), headers=headers
        ).status_code
        == 409
    )


def test_rejects_bad_configuration_and_oversized_request(tmp_path):
    import pytest

    with pytest.raises(ValueError):
        create_health_receiver(tmp_path / "health.db", "")
    client = TestClient(create_health_receiver(tmp_path / "health.db", TOKEN, max_bytes=16))
    headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}
    assert client.post("/v1/batches", content=b"x" * 17, headers=headers).status_code == 413


def test_rejects_unsupported_types_and_conflicts_without_private_details(tmp_path):
    client = TestClient(create_health_receiver(tmp_path / "health.db", TOKEN))
    headers = {"Authorization": "Bearer " + TOKEN}
    assert client.post("/v1/batches", content=b"{}", headers=headers).status_code == 415
    headers["Content-Type"] = "application/json"
    assert client.post("/v1/batches", content=b"{}", headers={**headers, "Content-Encoding": "gzip"}).status_code == 415
    assert client.post("/v1/batches", content=b"{}", headers=headers).status_code == 422


def test_database_failure_does_not_acknowledge(tmp_path, monkeypatch):
    import sqlite3

    from talos.health import receiver

    client = TestClient(create_health_receiver(tmp_path / "health.db", TOKEN))
    monkeypatch.setattr(
        receiver, "HealthKitImporter", lambda *_: (_ for _ in ()).throw(sqlite3.OperationalError("secret"))
    )
    response = client.post(
        "/v1/batches", content=batch(), headers={"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}
    )
    assert response.status_code == 503
    assert "secret" not in response.text


def test_main_uses_loopback_and_rejects_missing_configuration(tmp_path, monkeypatch):
    import pytest
    import uvicorn

    from talos.health.receiver import main

    monkeypatch.delenv("TALOS_HEALTH_DB_PATH", raising=False)
    with pytest.raises(ValueError, match="absolute"):
        main()
    monkeypatch.setenv("TALOS_HEALTH_DB_PATH", str(tmp_path / "health.db"))
    monkeypatch.setenv("TALOS_HEALTH_RECEIVER_TOKEN", TOKEN)
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda *args, **kwargs: calls.append(kwargs))
    main()
    assert calls == [{"host": "127.0.0.1", "port": 8767, "access_log": False, "server_header": False}]


def test_state_of_mind_receiver_preserves_fields_and_retry(tmp_path):
    import sqlite3

    db = tmp_path / "health.db"
    client = TestClient(create_health_receiver(db, TOKEN))
    sample = {
        "id": str(uuid.uuid4()),
        "start": "2026-11-17T00:00:00Z",
        "end": "2026-11-17T00:00:00Z",
        "value": -0.5,
        "category": 2,
        "unit": "valence",
        "labels": [7],
        "associations": [17],
        "source_name": "Health",
        "source_bundle_id": "com.apple.Health",
    }
    raw = batch(metric="state-of-mind", samples=[sample], sample_count=1)
    headers = {"Authorization": "Bearer " + TOKEN, "Content-Type": "application/json"}
    assert client.post("/v1/batches", content=raw, headers=headers).status_code == 201
    assert client.post("/v1/batches", content=raw, headers=headers).status_code == 200
    with sqlite3.connect(db) as conn:
        stored = json.loads(conn.execute("select sample_json from health_samples").fetchone()[0])
    assert stored["value"] == -0.5 and stored["labels"] == [7] and stored["associations"] == [17]


def test_client_disconnect_returns_499_without_traceback(tmp_path, caplog):
    import asyncio

    db = tmp_path / "health.db"
    app = create_health_receiver(db, TOKEN)
    events = iter(
        [
            {"type": "http.request", "body": b'{"partial":', "more_body": True},
            {"type": "http.disconnect"},
        ]
    )
    sent: list[dict[str, object]] = []

    async def receive():
        return next(events)

    async def send(message):
        sent.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/v1/batches",
        "raw_path": b"/v1/batches",
        "query_string": b"",
        "headers": [
            (b"authorization", ("Bearer " + TOKEN).encode("ascii")),
            (b"content-type", b"application/json"),
        ],
    }

    with caplog.at_level("INFO", logger="uvicorn.error"):
        asyncio.run(app(scope, receive, send))

    assert sent[0]["status"] == 499
    body = sent[1]["body"]
    assert isinstance(body, bytes)
    assert json.loads(body) == {"error": "client disconnected"}
    assert "Health batch upload disconnected after 11 bytes" in caplog.text
    assert not db.exists()
