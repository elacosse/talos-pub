from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

from talos.google_mcp.store import GoogleMCPApprovalStore


def test_google_mcp_approvals_lifecycle_and_recovery(tmp_path: Path) -> None:
    store = GoogleMCPApprovalStore(tmp_path / "talos.db")
    base = datetime(2026, 11, 28, 10, 0, tzinfo=UTC)

    row = store.create(
        service="gmail",
        channel="inbox",
        authorized_user_id=7,
        talos_tool_name="gws_gmail__send_message",
        mcp_tool_name="send_message",
        mcp_arguments={"to": "a@b.com"},
        request_state="rs-secret",
        request_key="req1",
        field_name="decision",
        prompt_message="Allow send?",
        choices=[{"value": "ALLOW_ONCE", "label": "Allow once"}],
        is_mutating=True,
        origin_trace_id="trace-1",
        ttl_minutes=15,
        now=base,
    )
    aid = row["approval_id"]
    assert row["service"] == "gmail"
    assert store.get(aid) is not None
    assert store.get("missing") is None
    assert len(store.list_trace_pending("trace-1")) == 1

    store.set_message(aid, chat_id=100, topic_id=20, telegram_message_id=99)
    assert store.list_trace_pending("trace-1") == []

    # Unauthorized & missing
    assert store.claim("missing", user_id=7, selected_choice="ALLOW_ONCE", now=base) == (
        False,
        "not_found",
        None,
    )
    assert store.claim(aid, user_id=999, selected_choice="ALLOW_ONCE", now=base) == (
        False,
        "unauthorized",
        None,
    )

    # Atomic claim & duplicate rejection
    claimed, status, claimed_row = store.claim(
        aid, user_id=7, selected_choice="ALLOW_ONCE", now=base + timedelta(minutes=1)
    )
    assert claimed is True and status == "in_flight" and claimed_row is not None
    dup, dup_status, _ = store.claim(aid, user_id=7, selected_choice="ALLOW_ONCE", now=base + timedelta(minutes=2))
    assert dup is False and dup_status == "in_flight"

    # Recovery marks in_flight write as uncertain and in_flight read as failed
    read_row = store.create(
        service="calendar",
        channel="gtd",
        authorized_user_id=7,
        talos_tool_name="gws_calendar__list_events",
        mcp_tool_name="list_events",
        mcp_arguments={},
        request_state="rs-2",
        request_key="req1",
        field_name="decision",
        prompt_message="Allow read?",
        choices=[{"value": "ALLOW_ONCE", "label": "Allow once"}],
        is_mutating=False,
        now=base,
    )
    store.claim(read_row["approval_id"], user_id=7, selected_choice="ALLOW_ONCE", now=base)
    recovered = store.recover_in_flight(now=base + timedelta(minutes=3))
    by_id = {r["approval_id"]: r["status"] for r in recovered}
    assert by_id == {aid: "uncertain", read_row["approval_id"]: "failed"}

    # Expiry check & resolve
    exp_row = store.create(
        service="drive",
        channel="docs",
        authorized_user_id=7,
        talos_tool_name="gws_drive__list_files",
        mcp_tool_name="list_files",
        mcp_arguments={},
        request_state="rs-3",
        request_key="req1",
        field_name="decision",
        prompt_message="Allow?",
        choices=[{"value": "ALLOW_ONCE", "label": "Allow once"}],
        is_mutating=False,
        ttl_minutes=5,
        now=base,
    )
    ok_exp, st_exp, _ = store.claim(
        exp_row["approval_id"], user_id=7, selected_choice="ALLOW_ONCE", now=base + timedelta(minutes=10)
    )
    assert ok_exp is False and st_exp == "expired"
    store.resolve(exp_row["approval_id"], "declined", now=base + timedelta(minutes=11))
    resolved = store.get(exp_row["approval_id"])
    assert resolved is not None and resolved["status"] == "declined"
