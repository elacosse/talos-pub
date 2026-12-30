from __future__ import annotations

import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from talos_observability.db import DatabaseUnavailableError, InvalidParameterError
from talos_observability.memory_queries import (
    MemoryBudgets,
    MemoryFileNotFoundError,
    MemoryUnavailableError,
    get_memory_overview,
    read_memory_file,
)
from talos_observability.queries import (
    get_overview,
    get_trace_detail,
    list_traces,
    parse_range_cutoff,
)


def _create_full_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path)
    conn.executescript(
        """
        CREATE TABLE channel_epochs (
            channel TEXT PRIMARY KEY,
            epoch INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL,
            epoch INTEGER NOT NULL,
            role TEXT NOT NULL,
            content TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE traces (
            trace_id TEXT PRIMARY KEY,
            channel TEXT NOT NULL,
            kind TEXT NOT NULL,
            backend TEXT NOT NULL,
            model TEXT NOT NULL,
            status TEXT NOT NULL,
            error_summary TEXT NOT NULL DEFAULT '',
            duration_seconds REAL NOT NULL DEFAULT 0.0,
            session_path TEXT NOT NULL DEFAULT '',
            created_at TEXT NOT NULL,
            created_ts REAL NOT NULL
        );
        CREATE TABLE trace_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            trace_id TEXT NOT NULL,
            seq INTEGER NOT NULL,
            kind TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL
        );
        CREATE TABLE model_calls (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL,
            backend TEXT NOT NULL,
            model TEXT NOT NULL,
            purpose TEXT NOT NULL,
            request_json TEXT NOT NULL,
            response_text TEXT NOT NULL,
            status TEXT NOT NULL,
            duration_seconds REAL NOT NULL,
            created_at TEXT NOT NULL,
            trace_id TEXT
        );
        CREATE TABLE tool_logs (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            channel TEXT NOT NULL,
            tool_name TEXT NOT NULL,
            args_json TEXT NOT NULL,
            result_preview TEXT NOT NULL,
            created_at TEXT NOT NULL,
            trace_id TEXT,
            is_error INTEGER NOT NULL DEFAULT 0,
            duration_ms REAL
        );
        CREATE TABLE poll_status (
            integration TEXT PRIMARY KEY,
            state TEXT NOT NULL,
            last_attempt TEXT,
            last_success TEXT,
            last_count INTEGER,
            error_category TEXT
        );
        CREATE TABLE memory_dream_state (
            scope TEXT PRIMARY KEY,
            last_message_id INTEGER NOT NULL DEFAULT 0,
            last_input_hash TEXT NOT NULL DEFAULT '',
            last_dream_at TEXT NOT NULL DEFAULT '',
            last_status TEXT NOT NULL DEFAULT '',
            last_error TEXT NOT NULL DEFAULT ''
        );
        """
    )
    return conn


def test_missing_or_corrupt_db_raises(tmp_path: Path) -> None:
    with pytest.raises(DatabaseUnavailableError, match="Database not found"):
        get_overview(tmp_path / "missing.db")

    bad = tmp_path / "corrupt.db"
    bad.write_bytes(b"not-a-sqlite-file")
    with pytest.raises(DatabaseUnavailableError, match="Unable to open database"):
        get_overview(bad)


def test_parse_range_cutoff() -> None:
    assert parse_range_cutoff("all") is None
    assert parse_range_cutoff("1h", now_ts=10000.0) == 6400.0
    assert parse_range_cutoff("24h") is not None
    with pytest.raises(InvalidParameterError, match="Unsupported range"):
        parse_range_cutoff("999d")


def test_overview_empty_and_missing_tables(tmp_path: Path) -> None:
    db = tmp_path / "empty.db"
    sqlite3.connect(db).close()

    res = get_overview(db, range_key="all")
    assert res["kpis"]["total_runs"] == 0
    assert res["kpis"]["problem_rate"] == 0.0
    assert res["kpis"]["avg_duration_seconds"] == 0.0
    assert res["channels"] == []
    assert res["tools"] == []
    assert res["poll_status"] == []
    assert res["error_groups"] == []

    traces_res = list_traces(db)
    assert traces_res == {"traces": [], "filters": {"channels": [], "kinds": [], "statuses": [], "backends": []}}
    assert get_trace_detail(db, "t1") is None

    mem = get_memory_overview(db)
    assert mem["filesystem_available"] is False
    assert mem["channels"] == []
    assert mem["global"]["pending_update"] is None


def test_overview_metrics_token_dedup_friction_and_grouping(tmp_path: Path) -> None:
    db = tmp_path / "talos.db"
    now = 1_700_000_000.0
    conn = _create_full_db(db)
    with conn:
        conn.execute("INSERT INTO channel_epochs VALUES ('alpha', 2)")
        conn.execute("INSERT INTO messages VALUES (1, 'alpha', 1, 'user', 'old', '2026-11-24T09:00:00+00:00')")
        conn.execute("INSERT INTO messages VALUES (2, 'alpha', 2, 'user', 'hi', '2026-11-24T10:00:00+00:00')")
        conn.execute("INSERT INTO messages VALUES (3, 'beta', 0, 'user', 'hey', '2026-11-24T10:01:00+00:00')")

        # Completed Pi trace with pi_message_end + duplicate pi_raw_event (must NOT double count)
        conn.execute(
            "INSERT INTO traces VALUES ('t1', 'alpha', 'turn', 'pi', 'qwen', 'completed', '', 2.0, '', '2026-11-24T10:00:00+00:00', ?)",
            (now - 60,),
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                "t1",
                1,
                "pi_message_end",
                json.dumps({"usage": {"input": 100, "output": 50, "cacheRead": 20, "bad": True}}),
                "2026-11-24T10:00:01+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                "t1",
                2,
                "pi_raw_event",
                json.dumps({"usage": {"input": 100, "output": 50}}),
                "2026-11-24T10:00:01+00:00",
            ),
        )

        # OpenAI trace with model_response fallback (no openai_step) + tool_rejected
        conn.execute(
            "INSERT INTO traces VALUES ('t2', 'alpha', 'turn', 'openai', 'gpt-4o', 'error', 'Boom line 1\nline 2', 4.0, '', '2026-11-24T10:02:00+00:00', ?)",
            (now - 30,),
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (
                "t2",
                1,
                "model_response",
                json.dumps(
                    {
                        "usage": {
                            "prompt_tokens": 200,
                            "completion_tokens": 40,
                            "total_tokens": 240,
                            "reasoning_tokens": 10,
                        }
                    }
                ),
                "2026-11-24T10:02:01+00:00",
            ),
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t2", 2, "tool_rejected", json.dumps({"tool_name": "secret_tool"}), "2026-11-24T10:02:01+00:00"),
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t2", 3, "tool_rejected", json.dumps({}), "2026-11-24T10:02:01+00:00"),
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t2", 4, "tool_rejected", "not-json", "2026-11-24T10:02:01+00:00"),
        )

        # Repeated identical error + empty error summary + timeout + running (active and stale)
        conn.execute(
            "INSERT INTO traces VALUES ('t3', 'alpha', 'heartbeat', 'openai', 'gpt-4o', 'error', 'Boom line 1', 3.0, '', '2026-11-24T10:03:00+00:00', ?)",
            (now - 20,),
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t3", 1, "pi_timeout_output", json.dumps({"text": "timed out"}), "2026-11-24T10:03:01+00:00"),
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) VALUES (?, ?, ?, ?, ?)",
            ("t3", 2, "openai_step", "not-dict-json", "2026-11-24T10:03:01+00:00"),
        )
        conn.execute(
            "INSERT INTO traces VALUES ('t4', 'gamma', 'dream', 'openai', 'gpt-4o', 'conflict', '   ', 1.0, '', '2026-11-24T10:04:00+00:00', ?)",
            (now - 10,),
        )
        conn.execute(
            "INSERT INTO traces VALUES ('t5', 'beta', 'turn', 'pi', 'qwen', 'running', '', 0.0, '', '2026-11-24T10:04:30+00:00', ?)",
            (now - 5,),
        )
        conn.execute(
            "INSERT INTO traces VALUES ('t6', 'beta', 'turn', 'pi', 'qwen', 'running', '', 0.0, '', '2026-11-24T09:00:00+00:00', ?)",
            (now - 2000,),
        )
        # Old trace outside 1h window
        conn.execute(
            "INSERT INTO traces VALUES ('t_old', 'alpha', 'turn', 'pi', 'qwen', 'completed', '', 9.0, '', '2026-11-20T00:00:00+00:00', ?)",
            (now - 100_000,),
        )

        # Tool logs
        conn.execute(
            "INSERT INTO tool_logs (channel, tool_name, args_json, result_preview, created_at, trace_id, is_error, duration_ms) "
            "VALUES ('alpha', 'search_vault', '{}', 'ok', '2026-11-24T10:00:01+00:00', 't1', 0, 12.5)"
        )
        conn.execute(
            "INSERT INTO tool_logs (channel, tool_name, args_json, result_preview, created_at, trace_id, is_error, duration_ms) "
            "VALUES ('alpha', 'search_vault', '{}', 'err', '2026-11-24T10:02:01+00:00', 't2', 1, NULL)"
        )
        conn.execute(
            "INSERT INTO tool_logs (channel, tool_name, args_json, result_preview, created_at, trace_id, is_error, duration_ms) "
            "VALUES ('alpha', 'old_tool', '{}', 'ok', '2026-11-20T00:00:01+00:00', 't_old', 0, 50.0)"
        )
        conn.execute(
            "INSERT INTO poll_status VALUES ('granola', 'healthy', '2026-11-24T10:00:00+00:00', '2026-11-24T10:00:00+00:00', 2, NULL)"
        )
        conn.execute(
            "INSERT INTO poll_status VALUES ('zotero', 'healthy', NULL, NULL, 0, NULL), "
            "('health', 'failed', NULL, NULL, NULL, 'MissingPredecessor')"
        )
    conn.close()

    ov = get_overview(db, range_key="1h", stale_running_seconds=900, now_ts=now)
    assert ov["kpis"]["total_runs"] == 6
    assert ov["kpis"]["completed_runs"] == 1
    assert ov["kpis"]["problem_runs"] == 3
    assert ov["kpis"]["active_running"] == 1
    assert ov["kpis"]["stale_running"] == 1
    # Average duration strictly over non-running traces (2.0, 4.0, 3.0, 1.0) => 2.5
    assert ov["kpis"]["avg_duration_seconds"] == 2.5
    # Deduplicated tokens: t1 (100/50/150/20) + t2 (200/40/240/10)
    assert ov["kpis"]["tokens"] == {
        "input_tokens": 300,
        "output_tokens": 90,
        "total_tokens": 390,
        "cached_tokens": 20,
        "reasoning_tokens": 10,
    }
    assert ov["friction"]["tool_rejected_count"] == 3
    assert ov["friction"]["rejected_tools"] == [
        {"tool_name": "unknown", "count": 2},
        {"tool_name": "secret_tool", "count": 1},
    ]
    assert ov["friction"]["timeout_count"] == 1
    assert ov["friction"]["conflict_count"] == 1
    # Grouped error patterns: ('error', 'alpha', 'Boom line 1') has count 2
    assert ov["error_groups"][0]["count"] == 2
    assert ov["error_groups"][0]["error_summary"] == "Boom line 1"
    assert any(g["error_summary"] == "(no error summary)" for g in ov["error_groups"])
    # Channels include epoch stats (gamma has no messages -> None)
    ch_map = {c["channel"]: c for c in ov["channels"]}
    assert ch_map["alpha"]["epoch"] == 2
    assert ch_map["alpha"]["active_epoch_messages"] == 1
    assert ch_map["gamma"]["epoch"] is None
    # Tools windowed to 1h exclude old_tool
    assert [t["tool_name"] for t in ov["tools"]] == ["search_vault"]
    assert ov["tools"][0]["errors"] == 1
    assert [row["integration"] for row in ov["poll_status"]] == ["granola", "zotero"]
    with closing(sqlite3.connect(db)) as conn:
        assert conn.execute("SELECT error_category FROM poll_status WHERE integration = 'health'").fetchone() == (
            "MissingPredecessor",
        )

    # Also test range='all' and recent_problems cap (>15 problems)
    ov_all = get_overview(db, range_key="all", now_ts=now)
    assert ov_all["kpis"]["total_runs"] == 7
    assert {t["tool_name"] for t in ov_all["tools"]} == {"search_vault", "old_tool"}
    assert ov_all["health_ingestion"] is None
    assert ov_all["paper_jobs"] == []


def test_overview_health_ingestion_paper_jobs_and_alerts(tmp_path: Path) -> None:
    from talos_observability.queries import _parse_iso_ts

    assert _parse_iso_ts(None) is None
    assert _parse_iso_ts("not-a-timestamp") is None
    assert _parse_iso_ts("2026-12-13 00:00:00") is not None

    db = tmp_path / "obs_alerts.db"
    now = 1_765_584_000.0  # 2025-12-13T00:00:00Z
    conn = sqlite3.connect(db)
    with conn:
        conn.executescript(
            """
            CREATE TABLE traces (
                trace_id TEXT PRIMARY KEY, channel TEXT, kind TEXT, backend TEXT, model TEXT,
                status TEXT, error_summary TEXT, duration_seconds REAL, session_path TEXT,
                created_at TEXT, created_ts REAL
            );
            CREATE TABLE poll_status (
                integration TEXT PRIMARY KEY, state TEXT, last_attempt TEXT, last_success TEXT,
                last_count INTEGER, error_category TEXT
            );
            CREATE TABLE health_batches (
                batch_id TEXT PRIMARY KEY, metric TEXT, imported_at TEXT
            );
            CREATE TABLE paper_jobs (
                id TEXT PRIMARY KEY, channel TEXT, identity TEXT, stage TEXT, lease_owner TEXT
            );
            CREATE TABLE memory_dream_state (
                scope TEXT PRIMARY KEY, last_status TEXT, last_error TEXT, blocked_message_id INTEGER
            );
            """
        )
        conn.execute(
            "INSERT INTO traces VALUES ('stale1', 'gtd', 'turn', 'pi', 'm', 'running', '', 0.0, '', '2025-12-12T00:00:00Z', ?)",
            (now - 3600,),
        )
        conn.execute("INSERT INTO poll_status VALUES ('granola', 'failed', '2025-12-12T23:00:00Z', NULL, 0, 'timeout')")
        conn.execute("INSERT INTO health_batches VALUES ('b1', 'steps', '2025-12-10 00:00:00')")
        conn.execute("INSERT INTO paper_jobs VALUES ('p1', 'papers:0', 'arxiv:1', 'review', NULL)")
        conn.execute("INSERT INTO paper_jobs VALUES ('p2', 'papers:0', 'arxiv:2', 'complete', NULL)")
        conn.execute("INSERT INTO memory_dream_state VALUES ('channel:gtd', 'error', 'Dream step limit reached.', 0)")
        conn.execute("INSERT INTO memory_dream_state VALUES ('channel:papers', 'ok', '', 0)")
    conn.close()

    ov = get_overview(
        db,
        range_key="24h",
        now_ts=now,
        inference={"state": "error", "error": "URLError: refused"},
    )
    assert ov["health_ingestion"] == {
        "total_batches": 1,
        "batches_in_range": 0,
        "latest_imported_at": "2025-12-10 00:00:00",
        "metrics_count": 1,
    }
    assert [j["id"] for j in ov["paper_jobs"]] == ["p1"]
    codes = {a["code"] for a in ov["alerts"]}
    assert codes == {"inference_unhealthy", "stale_running_traces", "dream_error", "poller_unhealthy", "health_stale"}

    # Healthy system (and transient 'running' poller) emits empty alerts; range='all' counts all batches.
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM traces")
        conn.execute("UPDATE poll_status SET state = 'running'")
        conn.execute("UPDATE memory_dream_state SET last_status = 'ok', last_error = ''")
        conn.execute("UPDATE health_batches SET imported_at = '2025-12-12T23:30:00Z'")
    ov_ok = get_overview(db, range_key="all", now_ts=now, inference={"state": "ok", "status_code": 200})
    assert ov_ok["alerts"] == []
    assert ov_ok["health_ingestion"]["batches_in_range"] == 1

    # Blocked dream with last_status='ok' reports 'blocked' title, not 'ok'.
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE memory_dream_state SET blocked_message_id = 42 WHERE scope = 'channel:gtd'")
    ov_blocked = get_overview(db, range_key="24h", now_ts=now)
    assert ov_blocked["alerts"][0]["title"] == "Memory dream blocked (channel:gtd)"

    # Legacy memory_dream_state without blocked_message_id + fresh paper_jobs without lease_owner + empty health_batches.
    db_legacy = tmp_path / "legacy_dream.db"
    with sqlite3.connect(db_legacy) as conn:
        conn.executescript(
            """
            CREATE TABLE health_batches (batch_id TEXT PRIMARY KEY, metric TEXT, imported_at TEXT);
            CREATE TABLE memory_dream_state (scope TEXT PRIMARY KEY, last_status TEXT, last_error TEXT);
            CREATE TABLE paper_jobs (id TEXT PRIMARY KEY, channel TEXT, identity TEXT, stage TEXT);
            INSERT INTO memory_dream_state VALUES ('global', 'ok', '');
            INSERT INTO paper_jobs VALUES ('p3', 'papers:0', 'doi:10/1', 'blocked');
            """
        )
    ov_legacy = get_overview(db_legacy, range_key="24h", now_ts=now)
    assert ov_legacy["alerts"] == []
    assert ov_legacy["health_ingestion"]["total_batches"] == 0
    assert ov_legacy["paper_jobs"] == [
        {"id": "p3", "channel": "papers:0", "identity": "doi:10/1", "stage": "blocked", "lease_owner": None}
    ]


def test_overview_recent_problems_cap_and_no_channel_epochs(tmp_path: Path) -> None:
    db = tmp_path / "many.db"
    conn = sqlite3.connect(db)
    with conn:
        conn.executescript(
            """
            CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, channel TEXT, epoch INTEGER, role TEXT, content TEXT, created_at TEXT);
            CREATE TABLE traces (
                trace_id TEXT PRIMARY KEY, channel TEXT, kind TEXT, backend TEXT, model TEXT,
                status TEXT, error_summary TEXT, duration_seconds REAL, created_at TEXT, created_ts REAL
            );
            """
        )
        conn.execute("INSERT INTO messages VALUES (1, 'ch1', 0, 'user', 'hi', '2026-11-24T10:00:00+00:00')")
        for i in range(18):
            conn.execute(
                "INSERT INTO traces VALUES (?, 'ch1', 'turn', 'openai', 'm', 'error', 'e', 1.0, '2026-11-24T10:00:00+00:00', ?)",
                (f"t{i}", 1000.0 + i),
            )
    conn.close()

    ov = get_overview(db, range_key="all")
    assert len(ov["recent_problems"]) == 15
    assert ov["channels"][0]["epoch"] == 0
    assert ov["channels"][0]["active_epoch_messages"] == 1


def test_list_traces_filters_problems_only_search_and_detail(tmp_path: Path) -> None:
    db = tmp_path / "traces.db"
    now = 1_700_000_000.0
    conn = _create_full_db(db)
    with conn:
        # Completed clean trace
        conn.execute(
            "INSERT INTO traces VALUES ('ok1', 'alpha', 'turn', 'pi', 'qwen', 'completed', '', 1.0, '', '2026-11-24T10:00:00+00:00', ?)",
            (now - 10,),
        )
        # Completed trace WITH silent tool error
        conn.execute(
            "INSERT INTO traces VALUES ('silent1', 'alpha', 'turn', 'pi', 'qwen', 'completed', '', 1.5, '', '2026-11-24T10:01:00+00:00', ?)",
            (now - 5,),
        )
        conn.execute(
            "INSERT INTO tool_logs (channel, tool_name, args_json, result_preview, created_at, trace_id, is_error, duration_ms) "
            "VALUES ('alpha', 'fetch_url', '{\"url\": \"x\"}', 'fail', '2026-11-24T10:01:01+00:00', 'silent1', 1, 20.0)"
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) "
            "VALUES ('silent1', 1, 'tool_rejected', '{\"tool\": \"bad\"}', '2026-11-24T10:01:02+00:00')"
        )
        conn.execute(
            "INSERT INTO trace_events (trace_id, seq, kind, payload_json, created_at) "
            "VALUES ('silent1', 2, 'custom_kind', '', '2026-11-24T10:01:03+00:00')"
        )
        conn.execute(
            "INSERT INTO model_calls (channel, backend, model, purpose, request_json, response_text, status, duration_seconds, created_at, trace_id) "
            "VALUES ('alpha', 'pi', 'qwen', 'turn', '{\"prompt\": \"hi\"}', 'done', 'ok', 1.2, '2026-11-24T10:01:02+00:00', 'silent1')"
        )
        # Explicit error trace
        conn.execute(
            "INSERT INTO traces VALUES ('err1', 'beta', 'dream', 'openai', 'gpt-4o', 'error', 'boom', 2.0, '', '2026-11-24T10:02:00+00:00', ?)",
            (now - 1,),
        )
    conn.close()

    with pytest.raises(InvalidParameterError, match="limit"):
        list_traces(db, limit=0)
    with pytest.raises(InvalidParameterError, match="limit"):
        list_traces(db, limit=999)

    all_res = list_traces(db, range_key="all")
    assert [t["trace_id"] for t in all_res["traces"]] == ["err1", "silent1", "ok1"]
    assert all_res["filters"]["channels"] == ["alpha", "beta"]

    prob_res = list_traces(db, range_key="24h", problems_only=True, now_ts=now)
    assert [t["trace_id"] for t in prob_res["traces"]] == ["err1", "silent1"]
    assert prob_res["traces"][1]["tool_error_count"] == 1
    assert prob_res["traces"][1]["tool_rejected_count"] == 1

    filtered = list_traces(
        db,
        range_key="24h",
        channel="alpha",
        kind="turn",
        status="completed",
        backend="pi",
        q="fetch_url",
        now_ts=now,
    )
    assert [t["trace_id"] for t in filtered["traces"]] == ["silent1"]

    none_match = list_traces(db, range_key="all", q="nonexistent_xyz")
    assert none_match["traces"] == []

    detail = get_trace_detail(db, "silent1")
    assert detail is not None
    assert detail["trace"]["trace_id"] == "silent1"
    assert detail["events"][1]["payload"] is None
    assert detail["model_calls"][0]["request"] == {"prompt": "hi"}
    assert detail["tool_logs"][0]["is_error"] is True
    assert get_trace_detail(db, "does-not-exist") is None


def test_list_traces_and_detail_without_optional_tables(tmp_path: Path) -> None:
    db = tmp_path / "minimal.db"
    conn = sqlite3.connect(db)
    with conn:
        conn.execute(
            "CREATE TABLE traces (trace_id TEXT, channel TEXT, kind TEXT, backend TEXT, model TEXT, "
            "status TEXT, error_summary TEXT, duration_seconds REAL, created_at TEXT, created_ts REAL)"
        )
        conn.execute(
            "INSERT INTO traces VALUES ('t1', 'alpha', 'turn', 'openai', 'm', 'error', 'oops', 1.0, '2026-11-24T10:00:00+00:00', 100.0)"
        )
    conn.close()

    res = list_traces(db, range_key="all", problems_only=True, q="oops")
    assert [t["trace_id"] for t in res["traces"]] == ["t1"]
    detail = get_trace_detail(db, "t1")
    assert detail is not None
    assert detail["events"] == []
    assert detail["model_calls"] == []
    assert detail["tool_logs"] == []


def test_memory_overview_exact_backlog_global_pending_and_files(tmp_path: Path) -> None:
    db = tmp_path / "mem.db"
    mem_dir = tmp_path / "Memory"
    (mem_dir / "global").mkdir(parents=True)
    (mem_dir / "channels" / "Alpha").mkdir(parents=True)
    (mem_dir / "channels" / ".locks").mkdir(parents=True)

    (mem_dir / "global.md").write_text("# Global\nline 2\n", encoding="utf-8")
    (mem_dir / "global" / "Projects.md").write_text("# Projects\n", encoding="utf-8")
    (mem_dir / "global" / ".hidden.md").write_text("ignored", encoding="utf-8")
    outside = tmp_path / "secret.md"
    outside.write_text("top secret", encoding="utf-8")
    (mem_dir / "global" / "Escape.md").symlink_to(outside)

    alpha_index = mem_dir / "channels" / "Alpha.md"
    alpha_index.write_text("line1\nline2\n", encoding="utf-8")
    (mem_dir / "channels" / "Alpha" / "Notes.md").write_text("note", encoding="utf-8")
    (mem_dir / "channels" / "OnlyFile.md").write_text("x", encoding="utf-8")
    (mem_dir / "channels" / "OnlyDir").mkdir()

    # Set Alpha.md mtime ahead of global last_dream_at
    os.utime(alpha_index, (2_000_000_000, 2_000_000_000))

    conn = _create_full_db(db)
    with conn:
        # Interleaved messages across channels: Alpha has id 10, Beta gets 11..15, Alpha gets 16 => backlog for Alpha is 1 (NOT 6!)
        conn.execute("INSERT INTO channel_epochs VALUES ('Alpha', 1)")
        conn.execute("INSERT INTO messages VALUES (10, 'Alpha', 1, 'user', 'm10', '2026-11-24T09:00:00+00:00')")
        for mid in range(11, 16):
            conn.execute(
                "INSERT INTO messages VALUES (?, 'Beta', 0, 'user', 'b', '2026-11-24T09:01:00+00:00')",
                (mid,),
            )
        conn.execute("INSERT INTO messages VALUES (16, 'Alpha', 1, 'user', 'm16', '2026-11-24T09:02:00+00:00')")

        conn.execute(
            "INSERT INTO memory_dream_state VALUES ('global', 0, 'h1', '2026-11-24T08:00:00', 'completed', '')"
        )
        conn.execute(
            "INSERT INTO memory_dream_state VALUES ('channel:Alpha', 10, '', '2026-11-24T09:00:00+00:00', 'completed', '')"
        )
        conn.execute("INSERT INTO memory_dream_state VALUES ('channel:', 0, '', '', '', '')")
        # global trace must NOT create a 'global' channel scope
        conn.execute(
            "INSERT INTO traces VALUES ('d1', 'global', 'dream', 'openai', 'gpt-4o', 'completed', '', 1.2, '', '2026-11-24T08:00:00+00:00', 1000.0)"
        )
        conn.execute(
            "INSERT INTO traces VALUES ('d2', 'Alpha', 'dream', 'openai', 'gpt-4o', 'completed', '', 1.5, '', '2026-11-24T09:00:00+00:00', 1100.0)"
        )
        conn.execute(
            "INSERT INTO tool_logs (channel, tool_name, args_json, result_preview, created_at, trace_id, is_error, duration_ms) "
            "VALUES ('Alpha', 'memory_append', '{}', 'ok', '2026-11-24T09:05:00+00:00', 'd2', 0, 5.0)"
        )
    conn.close()

    ov = get_memory_overview(
        db,
        memory_dir=mem_dir,
        budgets=MemoryBudgets(global_max_lines=50, global_max_chars=2000, channel_max_lines=0, channel_max_chars=0),
    )
    assert ov["filesystem_available"] is True
    assert ov["global"]["pending_update"] is True
    assert ov["global"]["files"]["topics"] == ["Projects.md"]
    assert ov["global"]["files"]["lines"] == 2
    assert ov["global"]["files"]["line_pct"] == 4.0

    ch_names = [c["channel"] for c in ov["channels"]]
    assert "global" not in ch_names
    assert ".locks" not in ch_names
    assert set(ch_names) == {"Alpha", "Beta", "OnlyDir", "OnlyFile"}

    ch_map = {c["channel"]: c for c in ov["channels"]}
    assert ch_map["Alpha"]["undreamed_messages"] == 1
    assert ch_map["Alpha"]["epoch"] == 1
    assert ch_map["Alpha"]["active_epoch_messages"] == 2
    assert ch_map["Alpha"]["files"]["topics"] == ["Notes.md"]
    assert ch_map["Alpha"]["files"]["line_pct"] == 0.0
    assert ch_map["Beta"]["undreamed_messages"] == 5
    assert ch_map["Beta"]["files"]["index_exists"] is False
    assert len(ov["recent_dream_traces"]) == 2
    assert ov["recent_memory_tools"][0]["tool_name"] == "memory_append"
    assert ov["recent_memory_tools"][0]["is_error"] is False


def test_memory_global_pending_edge_cases(tmp_path: Path) -> None:
    db = tmp_path / "mem2.db"
    conn = _create_full_db(db)
    conn.close()

    # No channel indexes -> pending_update is False
    mem_empty = tmp_path / "EmptyMem"
    mem_empty.mkdir()
    ov1 = get_memory_overview(db, memory_dir=mem_empty)
    assert ov1["global"]["pending_update"] is False

    # Channel index exists, global never dreamed (or invalid timestamp) -> pending_update is True
    (mem_empty / "channels").mkdir()
    (mem_empty / "channels" / "ch1.md").write_text("hi", encoding="utf-8")
    ov2 = get_memory_overview(db, memory_dir=mem_empty)
    assert ov2["global"]["pending_update"] is True

    conn = sqlite3.connect(db)
    with conn:
        conn.execute("INSERT INTO memory_dream_state VALUES ('global', 0, '', 'not-a-timestamp', 'completed', '')")
    conn.close()
    ov3 = get_memory_overview(db, memory_dir=mem_empty)
    assert ov3["global"]["pending_update"] is True

    # Tz-aware global dream timestamp newer than channel mtime -> pending_update is False
    conn = sqlite3.connect(db)
    with conn:
        conn.execute("UPDATE memory_dream_state SET last_dream_at = '2099-01-01T00:00:00+00:00' WHERE scope = 'global'")
    conn.close()
    ov4 = get_memory_overview(db, memory_dir=mem_empty)
    assert ov4["global"]["pending_update"] is False

    # DB with traces only (no messages table) and no memory_dir
    db_no_msg = tmp_path / "no_msg.db"
    conn2 = sqlite3.connect(db_no_msg)
    with conn2:
        conn2.execute("CREATE TABLE traces (channel TEXT)")
        conn2.execute("INSERT INTO traces VALUES ('ch_only')")
    conn2.close()
    ov5 = get_memory_overview(db_no_msg, memory_dir=None)
    assert ov5["channels"][0]["undreamed_messages"] is None
    assert ov5["channels"][0]["files"] is None


def test_read_memory_file_validation_truncation_and_security(tmp_path: Path) -> None:
    with pytest.raises(MemoryUnavailableError):
        read_memory_file(None, scope="global")
    with pytest.raises(MemoryUnavailableError):
        read_memory_file(tmp_path / "missing", scope="global")

    mem_dir = tmp_path / "Mem"
    (mem_dir / "global").mkdir(parents=True)
    (mem_dir / "channels" / "Alpha").mkdir(parents=True)
    (mem_dir / "global.md").write_text("hello world", encoding="utf-8")
    (mem_dir / "global" / "Projects.md").write_text("x" * 100, encoding="utf-8")
    (mem_dir / "channels" / "Alpha.md").write_text("alpha index", encoding="utf-8")
    (mem_dir / "channels" / "Alpha" / "FAQ.md").write_text("faq body", encoding="utf-8")

    outside = tmp_path / "outside.md"
    outside.write_text("secret", encoding="utf-8")
    (mem_dir / "global" / "BadLink.md").symlink_to(outside)

    g_idx = read_memory_file(mem_dir, scope="global")
    assert g_idx["content"] == "hello world"
    assert g_idx["truncated"] is False
    assert g_idx["rel_path"] == "global.md"

    g_top = read_memory_file(mem_dir, scope="global", topic="Projects.md", max_bytes=10)
    assert g_top["content"] == "x" * 10
    assert g_top["truncated"] is True

    c_idx = read_memory_file(mem_dir, scope="channel", channel="Alpha")
    assert c_idx["content"] == "alpha index"
    c_top = read_memory_file(mem_dir, scope="channel", channel="Alpha", topic="FAQ.md")
    assert c_top["content"] == "faq body"

    with pytest.raises(InvalidParameterError, match="scope"):
        read_memory_file(mem_dir, scope="other")
    with pytest.raises(InvalidParameterError, match="channel must not"):
        read_memory_file(mem_dir, scope="global", channel="Alpha")
    with pytest.raises(InvalidParameterError, match="Invalid channel"):
        read_memory_file(mem_dir, scope="channel", channel=None)
    with pytest.raises(InvalidParameterError, match="Invalid channel"):
        read_memory_file(mem_dir, scope="channel", channel=".hidden")
    with pytest.raises(InvalidParameterError, match="Invalid topic"):
        read_memory_file(mem_dir, scope="global", topic="../escape.md")
    with pytest.raises(InvalidParameterError, match="escapes"):
        read_memory_file(mem_dir, scope="global", topic="BadLink.md")
    with pytest.raises(MemoryFileNotFoundError):
        read_memory_file(mem_dir, scope="global", topic="Missing.md")
