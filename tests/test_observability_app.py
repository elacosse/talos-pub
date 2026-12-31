from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

import talos_observability.__main__  # noqa: F401
from talos_observability import create_app
from talos_observability.app import main


def _seed_db(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    with conn:
        conn.executescript(
            """
            CREATE TABLE traces (
                trace_id TEXT PRIMARY KEY, channel TEXT, kind TEXT, backend TEXT, model TEXT,
                status TEXT, error_summary TEXT, duration_seconds REAL, created_at TEXT, created_ts REAL
            );
            CREATE TABLE trace_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT, trace_id TEXT, seq INTEGER, kind TEXT,
                payload_json TEXT, created_at TEXT
            );
            CREATE TABLE tool_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, tool_name TEXT, args_json TEXT,
                result_preview TEXT, created_at TEXT, trace_id TEXT, is_error INTEGER, duration_ms REAL
            );
            CREATE TABLE model_calls (
                id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, backend TEXT, model TEXT,
                purpose TEXT, request_json TEXT, response_text TEXT, status TEXT,
                duration_seconds REAL, created_at TEXT, trace_id TEXT
            );
            """
        )
        conn.execute(
            "INSERT INTO traces VALUES ('t1', 'alpha', 'turn', 'pi', 'qwen', 'completed', '', 1.2, '2026-11-24T10:00:00+00:00', 1900000000.0)"
        )
    conn.close()


def test_api_endpoints_and_security_headers(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    _seed_db(db)
    mem_dir = tmp_path / "Memory"
    mem_dir.mkdir()
    (mem_dir / "global.md").write_text("# Global\n", encoding="utf-8")

    client = TestClient(create_app(db, memory_dir=mem_dir))

    r_idx = client.get("/")
    assert r_idx.status_code == 200
    assert "talos / observability" in r_idx.text
    assert r_idx.headers["cache-control"] == "no-store"
    assert r_idx.headers["x-content-type-options"] == "nosniff"
    assert r_idx.headers["x-frame-options"] == "DENY"
    assert "default-src 'self'" in r_idx.headers["content-security-policy"]

    assert client.get("/app.js").status_code == 200
    assert client.get("/styles.css").status_code == 200

    r_ov = client.get("/api/overview?range=all")
    assert r_ov.status_code == 200
    assert r_ov.json()["kpis"]["total_runs"] == 1
    assert client.get("/api/overview?range=bad").status_code == 422

    r_tr = client.get("/api/traces?range=all&problems_only=false")
    assert r_tr.status_code == 200
    assert len(r_tr.json()["traces"]) == 1
    assert client.get("/api/traces?limit=0").status_code == 422

    assert client.get("/api/traces/t1").status_code == 200
    assert client.get("/api/traces/missing").status_code == 404

    r_mem = client.get("/api/memory")
    assert r_mem.status_code == 200
    assert r_mem.json()["filesystem_available"] is True

    r_file = client.get("/api/memory/file?scope=global")
    assert r_file.status_code == 200
    assert r_file.json()["content"] == "# Global\n"
    assert client.get("/api/memory/file?scope=invalid").status_code == 400
    assert client.get("/api/memory/file?scope=global&topic=Missing.md").status_code == 404


def test_unavailable_db_and_memory_return_503(tmp_path: Path) -> None:
    client = TestClient(create_app(tmp_path / "missing.db", memory_dir=None))
    assert client.get("/api/overview").status_code == 503
    assert client.get("/api/traces").status_code == 503
    assert client.get("/api/traces/t1").status_code == 503
    assert client.get("/api/traces/t1/raw-events").status_code == 503
    assert client.get("/api/memory").status_code == 503
    assert client.get("/api/memory/file?scope=global").status_code == 503


def test_tailscale_login_guard_and_validation(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    _seed_db(db)

    with pytest.raises(ValueError, match="exact ASCII"):
        create_app(db, allowed_login=" alice@example.com ")
    with pytest.raises(ValueError, match="exact ASCII"):
        create_app(db, allowed_login="üser@example.com")

    client = TestClient(create_app(db, allowed_login="owner@example.com"))
    r_denied = client.get("/api/overview")
    assert r_denied.status_code == 403
    assert r_denied.headers["x-frame-options"] == "DENY"

    r_wrong = client.get("/api/overview", headers={"Tailscale-User-Login": "other@example.com"})
    assert r_wrong.status_code == 403

    r_ok = client.get("/api/overview?range=all", headers={"Tailscale-User-Login": "owner@example.com"})
    assert r_ok.status_code == 200


def test_main_env_validation_and_startup(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    captured: dict[str, Any] = {}

    def fake_run(app: Any, *, host: str, port: int, access_log: bool, server_header: bool) -> None:
        captured.update(
            {"app": app, "host": host, "port": port, "access_log": access_log, "server_header": server_header}
        )

    monkeypatch.setattr("talos_observability.app.uvicorn.run", fake_run)
    monkeypatch.setenv("TALOS_OBS_DB_PATH", str(tmp_path / "talos.db"))
    monkeypatch.setenv("TALOS_OBS_PORT", "8770")
    monkeypatch.delenv("TALOS_OBS_HOST", raising=False)
    monkeypatch.delenv("TALOS_OBS_ALLOWED_LOGIN", raising=False)

    main()
    assert captured["host"] == "127.0.0.1"
    assert captured["port"] == 8770
    assert captured["access_log"] is False
    assert captured["server_header"] is False

    # Non-loopback without allowed login must fail fast
    monkeypatch.setenv("TALOS_OBS_HOST", "0.0.0.0")
    with pytest.raises(ValueError, match="Refusing to bind non-loopback"):
        main()

    # Non-loopback WITH allowed login succeeds
    monkeypatch.setenv("TALOS_OBS_ALLOWED_LOGIN", "owner@example.com")
    main()
    assert captured["host"] == "0.0.0.0"

    # Invalid positive int env vars fail fast
    monkeypatch.setenv("TALOS_OBS_PORT", "abc")
    with pytest.raises(ValueError, match="positive integer"):
        main()
    monkeypatch.setenv("TALOS_OBS_PORT", "0")
    with pytest.raises(ValueError, match="positive integer"):
        main()


def test_calendar_confirm_traces_visible_in_observability(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    _seed_db(db)
    conn = sqlite3.connect(db)
    with conn:
        conn.execute(
            "INSERT INTO traces VALUES ('t_cal', 'gtd', 'calendar_confirm', 'telegram_callback', '', 'completed', '', 0.4, '2026-11-24T10:05:00+00:00', 1900000300.0)"
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                "t_cal",
                1,
                "calendar_confirmation",
                json.dumps(
                    {
                        "action_id": "abc123def456",
                        "origin_trace_id": "t1",
                        "action_type": "DELETE",
                        "decision": "confirm",
                        "summary": 'Delete "Dentist"',
                    }
                ),
                "2026-11-24T10:05:00+00:00",
            ),
        )
    conn.close()

    client = TestClient(create_app(db))
    ov = client.get("/api/overview?range=all").json()
    assert any(k["kind"] == "calendar_confirm" for k in ov["kinds"])

    tr_list = client.get("/api/traces?range=all&kind=calendar_confirm").json()
    assert [t["trace_id"] for t in tr_list["traces"]] == ["t_cal"]

    detail = client.get("/api/traces/t_cal").json()
    assert detail["events"][0]["kind"] == "calendar_confirmation"
    assert detail["events"][0]["payload"]["origin_trace_id"] == "t1"

    js = client.get("/app.js").text
    assert "calendar_confirmation" in js
    assert "calendar_approval" in js
    assert "google_mcp_approval" in js
    assert "Open origin trace" in js


def test_runtime_isolation_no_talos_imports() -> None:
    code = (
        "import json, sys; "
        "import talos_observability; "
        "import talos_observability.__main__; "
        "loaded = sorted(m for m in sys.modules if m == 'talos' or m.startswith('talos.')); "
        "print(json.dumps(loaded))"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    loaded = json.loads(proc.stdout.strip())
    assert loaded == [], f"Expected zero talos imports, got: {loaded}"


def test_trace_details_can_defer_and_load_raw_events(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    _seed_db(db)
    with sqlite3.connect(db) as conn:
        conn.executemany(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            [
                ("t1", 3, "pi_raw_event", '{"text":"raw"}', "now"),
                ("t1", 1, "pi_message_end", '{"usage":{"input":10,"output":2}}', "now"),
                ("t1", 2, "pi_stdout", '{"text":"stdout"}', "now"),
            ],
        )
    client = TestClient(create_app(db, allowed_login="owner@example.com"))
    headers = {"Tailscale-User-Login": "owner@example.com"}
    full = client.get("/api/traces/t1", headers=headers).json()
    detail = client.get("/api/traces/t1?include_raw=false", headers=headers).json()
    assert len(full["events"]) == 3
    assert [e["kind"] for e in detail["events"]] == ["pi_message_end"]
    assert detail["raw_event_count"] == 2
    assert detail["tokens"] == full["tokens"]
    raw = client.get("/api/traces/t1/raw-events", headers=headers)
    assert [e["kind"] for e in raw.json()["events"]] == ["pi_stdout", "pi_raw_event"]
    assert client.get("/api/traces/t1/raw-events").status_code == 403
    assert client.get("/api/traces/missing/raw-events", headers=headers).status_code == 404
    assert client.get("/api/traces/t1/raw-events", headers=headers).headers["cache-control"] == "no-store"


def test_deferred_trace_with_missing_events_table(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    _seed_db(db)
    with sqlite3.connect(db) as conn:
        conn.execute("DROP TABLE trace_events")
    client = TestClient(create_app(db))
    assert client.get("/api/traces/t1?include_raw=false").json()["raw_event_count"] == 0
    assert client.get("/api/traces/t1/raw-events").json() == {"events": []}


def test_inference_health_probe_and_overview_integration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    import urllib.error
    from io import BytesIO
    from unittest.mock import patch

    from talos_observability.app import probe_inference_health

    db = tmp_path / "talos.db"
    _seed_db(db)

    with pytest.raises(ValueError, match="http:// or https://"):
        create_app(db, inference_url="ftp://127.0.0.1:8000")

    class _FakeResp(BytesIO):
        status = 200

    with patch(
        "talos_observability.app.urllib.request.urlopen",
        return_value=_FakeResp(b'{"status":"ok","model":"Inkling-2-Mini","warming":false,"backend":"cuda"}'),
    ):
        client = TestClient(create_app(db, inference_url="http://127.0.0.1:8000/"))
        ov = client.get("/api/overview").json()
        assert ov["inference"]["state"] == "ok"
        assert ov["inference"]["model"] == "Inkling-2-Mini"
        assert ov["inference"]["warming"] is False
        assert ov["inference"]["backend"] == "cuda"

    # Non-JSON and non-dict bodies still report state='ok'.
    with patch("talos_observability.app.urllib.request.urlopen", return_value=_FakeResp(b"ok")):
        assert probe_inference_health("http://127.0.0.1:8000")["state"] == "ok"
    with patch("talos_observability.app.urllib.request.urlopen", return_value=_FakeResp(b"[1, 2]")):
        assert probe_inference_health("http://127.0.0.1:8000")["state"] == "ok"

    # Unset URL makes no outbound request and returns inference=None.
    with patch("talos_observability.app.urllib.request.urlopen") as mock_open:
        client_unset = TestClient(create_app(db, inference_url=""))
        assert client_unset.get("/api/overview").json()["inference"] is None
        mock_open.assert_not_called()

    # Unreachable, timeout, and malformed HTTP responses return HTTP 200 with inference.state='error'.
    import http.client

    for exc in (urllib.error.URLError("refused"), TimeoutError("timed out"), http.client.BadStatusLine("bad")):
        with patch("talos_observability.app.urllib.request.urlopen", side_effect=exc):
            client = TestClient(create_app(db, inference_url="http://127.0.0.1:8000"))
            ov_err = client.get("/api/overview").json()
            assert ov_err["inference"]["state"] == "error"
            assert any(a["code"] == "inference_unhealthy" for a in ov_err["alerts"])

    # UI assets include new alert banner and system health markers.
    html = client.get("/").text
    js = client.get("/app.js").text
    assert "alerts-banner" in html and "paper-jobs-table" in html
    assert "health_ingestion" in js and "alerts-banner" in js
