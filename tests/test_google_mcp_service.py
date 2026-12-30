from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from telegram.error import TelegramError

from talos.agent import AgentRunner
from talos.config import AgentConfig, Config, TelegramConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.google_mcp.auth import GoogleMCPError
from talos.google_mcp.client import ApprovalChoice, ApprovalPrompt, GoogleMCPClient, MCPApprovalRequired
from talos.google_mcp.registry import GoogleMCPConfig, GoogleMCPServiceOverride
from talos.google_mcp.store import GoogleMCPApprovalStore
from talos.google_mcp.telegram import (
    GoogleMCPApprovalController,
    _clean_prompt_text,
    _safe_answer,
    _safe_edit,
    _safe_send,
    _truncate_telegram_text,
)


class _FakeBot:
    def __init__(self, *, fail_send: bool = False) -> None:
        self.sent: list[dict[str, Any]] = []
        self.fail_send = fail_send

    async def send_message(self, **kwargs: Any) -> Any:
        if self.fail_send:
            raise TelegramError("send failed")
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=100 + len(self.sent))


class _FakeQuery:
    def __init__(self, data: str, bot: _FakeBot | None = None, *, fail: bool = False) -> None:
        self.data = data
        self._bot = bot or _FakeBot()
        self.fail = fail
        self.answers: list[tuple[str, bool]] = []
        self.edits: list[str] = []

    def get_bot(self) -> _FakeBot:
        return self._bot

    async def answer(self, text: str, *, show_alert: bool = False) -> None:
        if self.fail:
            raise TelegramError("answer failed")
        self.answers.append((text, show_alert))

    async def edit_message_text(self, text: str) -> None:
        if self.fail:
            raise TelegramError("edit failed")
        self.edits.append(text)


def _make_update(data: str, user_id: int = 7, bot: _FakeBot | None = None) -> tuple[Any, _FakeQuery]:
    query = _FakeQuery(data, bot=bot)
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=user_id))
    return update, query


def _setup_controller(
    tmp_path: Path,
    *,
    services: list[str] | None = None,
    channel_services: list[str] | None = None,
    readonly: bool = False,
    gmail_readonly: bool | None = None,
    client: GoogleMCPClient | None = None,
) -> tuple[GoogleMCPApprovalController, ConversationStore, AgentRunner, Config]:
    ch_dir = tmp_path / "Agents" / "Channels" / "inbox"
    ch_dir.mkdir(parents=True, exist_ok=True)
    ch_svcs = ["gmail", "calendar"] if channel_services is None else channel_services
    yaml_svcs = "\n".join(f"  - {s}" for s in ch_svcs)
    (ch_dir / "channel.yaml").write_text(f"title: Inbox\ngoogle_mcp:\n{yaml_svcs}\n" if ch_svcs else "title: Inbox\n")
    overrides = {"gmail": GoogleMCPServiceOverride(readonly=gmail_readonly)} if gmail_readonly is not None else {}
    gmcp_cfg = GoogleMCPConfig(
        enabled=True,
        credentials_dir=str(tmp_path / "creds"),
        services=["gmail", "calendar"] if services is None else services,
        readonly=readonly,
        service_overrides=overrides,
    )
    cfg = Config(
        vault=VaultConfig(path=tmp_path),
        agent=AgentConfig(backend="openai", model="gpt-4o"),
        telegram=TelegramConfig(allowed_user_id=7, chat_id=100),
        google_mcp=gmcp_cfg,
    )
    store = ConversationStore(tmp_path / "talos.db")
    runner = AgentRunner(cfg.agent, store, google_mcp_cfg=gmcp_cfg, google_mcp_client=client, authorized_user_id=7)
    locks: dict[str, asyncio.Lock] = {}
    ctrl = GoogleMCPApprovalController(
        cfg,
        store,
        runner,
        is_authorized=lambda uid: uid == 7,
        channel_lock=lambda ch: locks.setdefault(ch, asyncio.Lock()),
        chunk_message=lambda text: [text],
    )
    return ctrl, store, runner, cfg


class _ScriptedClient(GoogleMCPClient):
    def __init__(self, cfg: GoogleMCPConfig, results: list[Any]) -> None:
        super().__init__(cfg)
        self.results = list(results)

    def call_tool(self, service: str, tool_name: str, arguments: dict[str, Any], **kwargs: Any) -> Any:
        nxt = self.results.pop(0)
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


@pytest.mark.anyio
async def test_helpers_and_post_pending_and_recovery(tmp_path: Path) -> None:
    assert _truncate_telegram_text("short", 10) == "short"
    assert _truncate_telegram_text("01234567890", 5) == "0123…"
    assert _clean_prompt_text('Allow **"foo"**?') == 'Allow "foo"?'

    fail_q = _FakeQuery("x", fail=True)
    fail_bot = _FakeBot(fail_send=True)
    await _safe_answer(fail_q, "hi")
    await _safe_edit(fail_q, "hi")
    await _safe_send(fail_bot, 1, None, "hi")

    ctrl, store, _, _ = _setup_controller(tmp_path)
    bot = _FakeBot()
    assert await ctrl.post_pending_approvals(bot, 100, 10, None) == 0

    row = GoogleMCPApprovalStore(store.db_path).create(
        service="gmail",
        channel="inbox",
        authorized_user_id=7,
        talos_tool_name="gws_gmail__search_messages",
        mcp_tool_name="search_messages",
        mcp_arguments={},
        request_state="rs-1",
        request_key="req1",
        field_name="decision",
        prompt_message="Allow **Gmail** read?",
        choices=[{"value": "ALLOW_ONCE", "label": "Allow once"}, {"value": "DENY_ONCE", "label": "Don't allow"}],
        is_mutating=False,
        origin_trace_id="t1",
    )
    assert await ctrl.post_pending_approvals(bot, 100, 10, "t1") == 1
    assert "Google gmail approval required:\nAllow Gmail read?" in bot.sent[0]["text"]

    # Startup recovery: in-flight write (with chat_id) + in-flight read
    w_row = GoogleMCPApprovalStore(store.db_path).create(
        service="gmail",
        channel="inbox",
        authorized_user_id=7,
        talos_tool_name="gws_gmail__send_message",
        mcp_tool_name="send_message",
        mcp_arguments={},
        request_state="rs-2",
        request_key="req1",
        field_name="decision",
        prompt_message="Send?",
        choices=[{"value": "ALLOW_ONCE", "label": "Allow once"}],
        is_mutating=True,
    )
    GoogleMCPApprovalStore(store.db_path).set_message(
        w_row["approval_id"], chat_id=100, topic_id=10, telegram_message_id=50
    )
    GoogleMCPApprovalStore(store.db_path).claim(w_row["approval_id"], user_id=7, selected_choice="ALLOW_ONCE")
    GoogleMCPApprovalStore(store.db_path).claim(row["approval_id"], user_id=7, selected_choice="ALLOW_ONCE")

    assert await ctrl.recover_on_startup(bot) == 2

    # Also cover recover_on_startup(bot=None) with an in-flight write row
    w_row2 = GoogleMCPApprovalStore(store.db_path).create(
        service="gmail",
        channel="inbox",
        authorized_user_id=7,
        talos_tool_name="gws_gmail__send_message",
        mcp_tool_name="send_message",
        mcp_arguments={},
        request_state="rs-3",
        request_key="req1",
        field_name="decision",
        prompt_message="Send?",
        choices=[{"value": "ALLOW_ONCE", "label": "Allow once"}],
        is_mutating=True,
    )
    GoogleMCPApprovalStore(store.db_path).claim(w_row2["approval_id"], user_id=7, selected_choice="ALLOW_ONCE")
    assert await ctrl.recover_on_startup(None) == 1


@pytest.mark.anyio
async def test_callback_validation_and_outcomes(tmp_path: Path) -> None:
    gmcp_cfg = GoogleMCPConfig(enabled=True, services=["gmail", "calendar"])
    chained_req = MCPApprovalRequired(
        service="gmail",
        tool_name="search_messages",
        arguments={},
        request_state="rs-next",
        prompt=ApprovalPrompt("req2", "decision", "Second check?", [ApprovalChoice("ALLOW_ONCE", "Allow once")]),
        mutating=False,
    )
    client = _ScriptedClient(
        gmcp_cfg,
        [
            {"messages": [{"id": "1"}]},  # completed_read
            {"id": "sent-1"},  # completed_write
            chained_req,  # approval_required
            {"denied": True},  # declined on 200 OK
            GoogleMCPError("denied by google", category="upstream"),  # declined on error
            GoogleMCPError("upstream boom", category="upstream"),  # failed
            GoogleMCPError("timeout", category="timeout", uncertain=True),  # uncertain write
        ],
    )
    ctrl, store, runner, cfg = _setup_controller(tmp_path, client=client)

    # Guard clauses: missing query/user, unauthorized, invalid format, missing row, wrong user, bad idx
    empty_upd: Any = SimpleNamespace(callback_query=None, effective_user=None)
    ctx: Any = None
    await ctrl.handle_callback(empty_upd, ctx)

    upd, q = _make_update("gmcp:abc:0", user_id=999)
    await ctrl.handle_callback(upd, ctx)
    assert q.answers[-1] == ("Unauthorized.", True)

    upd, q = _make_update("gmcp:bad")
    await ctrl.handle_callback(upd, ctx)
    assert "Invalid Google MCP" in q.answers[-1][0]

    upd, q = _make_update("gmcp:deadbeef:0")
    await ctrl.handle_callback(upd, ctx)
    assert "not found" in q.answers[-1][0]

    def _create(mutating: bool = False, user_id: int = 7, ttl: int = 15, service: str = "gmail") -> str:
        row = GoogleMCPApprovalStore(store.db_path).create(
            service=service,
            channel="inbox",
            authorized_user_id=user_id,
            talos_tool_name=f"gws_{service}__op",
            mcp_tool_name="op",
            mcp_arguments={},
            request_state="rs-1",
            request_key="req1",
            field_name="decision",
            prompt_message="Allow?",
            choices=[{"value": "ALLOW_ONCE", "label": "Allow once"}, {"value": "DENY_ONCE", "label": "Don't allow"}],
            is_mutating=mutating,
            origin_trace_id="orig-1",
            ttl_minutes=ttl,
        )
        GoogleMCPApprovalStore(store.db_path).set_message(
            row["approval_id"], chat_id=100, topic_id=10, telegram_message_id=1
        )
        return str(row["approval_id"])

    other_id = _create(user_id=88)
    upd, q = _make_update(f"gmcp:{other_id}:0")
    await ctrl.handle_callback(upd, ctx)
    assert q.answers[-1] == ("Unauthorized.", True)

    bad_idx_id = _create()
    upd, q = _make_update(f"gmcp:{bad_idx_id}:9")
    await ctrl.handle_callback(upd, ctx)
    assert "Invalid approval choice" in q.answers[-1][0]

    # Disabled service & readonly write guard
    cfg.google_mcp.enabled = False
    upd, q = _make_update(f"gmcp:{bad_idx_id}:0")
    await ctrl.handle_callback(upd, ctx)
    assert "disabled" in q.answers[-1][0]
    cfg.google_mcp.enabled = True

    ro_write_id = _create(mutating=True)
    cfg.google_mcp.readonly = True
    upd, q = _make_update(f"gmcp:{ro_write_id}:0")
    await ctrl.handle_callback(upd, ctx)
    assert "read-only" in q.answers[-1][0]
    cfg.google_mcp.readonly = False

    # Expired & duplicate
    exp_id = _create(ttl=-1)
    upd, q = _make_update(f"gmcp:{exp_id}:0")
    await ctrl.handle_callback(upd, ctx)
    assert "expired" in q.answers[-1][0]

    dup_id = _create()
    GoogleMCPApprovalStore(store.db_path).resolve(dup_id, "completed")
    upd, q = _make_update(f"gmcp:{dup_id}:0")
    await ctrl.handle_callback(upd, ctx)
    assert "Already completed" in q.answers[-1][0]

    # 1. Completed read -> follow-up agent turn (with and without chat_id)
    read_id = _create(mutating=False)
    bot = _FakeBot()
    upd, q = _make_update(f"gmcp:{read_id}:0", bot=bot)
    with patch.object(runner, "run_turn", return_value="You have 1 email."):
        await ctrl.handle_callback(upd, ctx)
    assert any("You have 1 email." in m["text"] for m in bot.sent)

    # Cover read followup and chained approval when chat_id is None
    with patch.object(runner, "run_turn", return_value="Silent."):
        await ctrl._deliver_read_followup(
            bot=bot,
            channel_cfg=SimpleNamespace(
                name="inbox",
                title="Inbox",
                exclude_folders=[],
                skills=[],
                system_prompt="",
                zotero_group_id=None,
                google_mcp=["gmail"],
            ),
            chat_id=None,
            topic_id=None,
            service="gmail",
            tool_name="gws_gmail__op",
            framed_result={"ok": True},
        )

    # 2. Completed write
    write_id = _create(mutating=True)
    upd, q = _make_update(f"gmcp:{write_id}:0")
    await ctrl.handle_callback(upd, ctx)
    assert "Completed Google gmail op" in q.edits[-1]

    # 3. Chained approval (with chat_id and without chat_id)
    chain_id = _create(mutating=False)
    bot2 = _FakeBot()
    upd, q = _make_update(f"gmcp:{chain_id}:0", bot=bot2)
    await ctrl.handle_callback(upd, ctx)
    assert "Additional Google gmail approval required" in q.edits[-1]
    assert len(bot2.sent) == 1

    client.results.insert(0, chained_req)
    chain_no_chat = GoogleMCPApprovalStore(store.db_path).create(
        service="gmail",
        channel="inbox",
        authorized_user_id=7,
        talos_tool_name="gws_gmail__op",
        mcp_tool_name="op",
        mcp_arguments={},
        request_state="rs-1",
        request_key="req1",
        field_name="decision",
        prompt_message="Allow?",
        choices=[{"value": "ALLOW_ONCE", "label": "Allow once"}],
        is_mutating=False,
    )
    upd, q = _make_update(f"gmcp:{chain_no_chat['approval_id']}:0", bot=bot2)
    await ctrl.handle_callback(upd, ctx)
    assert len(bot2.sent) == 1

    def _status(aid: str) -> str:
        rec = GoogleMCPApprovalStore(store.db_path).get(aid)
        assert rec is not None
        return str(rec["status"])

    # 4. Decline on 200 OK
    dec1_id = _create(mutating=False)
    upd, q = _make_update(f"gmcp:{dec1_id}:1")
    await ctrl.handle_callback(upd, ctx)
    assert _status(dec1_id) == "declined"

    # 5. Decline on error
    dec2_id = _create(mutating=False)
    upd, q = _make_update(f"gmcp:{dec2_id}:1")
    await ctrl.handle_callback(upd, ctx)
    assert _status(dec2_id) == "declined"

    # 6. Failed on error
    fail_id = _create(mutating=False)
    upd, q = _make_update(f"gmcp:{fail_id}:0")
    await ctrl.handle_callback(upd, ctx)
    assert _status(fail_id) == "failed"

    # 7. Uncertain write
    unc_id = _create(mutating=True)
    upd, q = _make_update(f"gmcp:{unc_id}:0")
    await ctrl.handle_callback(upd, ctx)
    assert _status(unc_id) == "uncertain"

    # 8. Channel no longer has service enabled at resume time
    ch_file = tmp_path / "Agents" / "Channels" / "inbox" / "channel.yaml"
    ch_file.write_text("title: Inbox\n")
    dis_id = _create(mutating=False)
    upd, q = _make_update(f"gmcp:{dis_id}:0")
    await ctrl.handle_callback(upd, ctx)
    assert _status(dis_id) == "failed"
