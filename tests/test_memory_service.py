from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from telegram.ext import CommandHandler
from typer.testing import CliRunner

from talos.agent import AgentRunner
from talos.cli import app as cli_app
from talos.config import AgentConfig, Config, StorageConfig, TelegramConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.memory.config import ChannelMemoryPolicy, DreamConfig, MemoryConfig, StorageMemoryConfig
from talos.memory.dream import DreamResult, DreamRunner
from talos.memory.scheduler import _interval_elapsed, dream_loop, dream_tick
from talos.memory.state import DreamState, MemoryDreamStateStore
from talos.memory.store import MemoryStore
from talos.service import TelegramRouter, is_within_active_hours, service_lifespan


def _make_channel(vault: Path, name: str, topic_id: int = 10) -> None:
    ch_dir = vault / "Agents/Channels" / name
    ch_dir.mkdir(parents=True, exist_ok=True)
    (ch_dir / "channel.yaml").write_text(f"title: {name.title()}\ntopic_id: {topic_id}\n", encoding="utf-8")


def test_interval_elapsed_edge_cases() -> None:
    now = datetime.fromisoformat("2026-11-22T03:00:00+07:00")
    assert _interval_elapsed(DreamState(scope="channel:a", last_dream_at=""), 24.0, now) is True
    assert _interval_elapsed(DreamState(scope="channel:a", last_dream_at="bad-date"), 24.0, now) is True
    assert _interval_elapsed(DreamState(scope="channel:a", last_dream_at="2026-11-21T02:00:00"), 24.0, now) is True
    assert (
        _interval_elapsed(DreamState(scope="channel:a", last_dream_at="2026-11-22T02:30:00+07:00"), 24.0, now) is False
    )
    assert is_within_active_hours("23:00-04:00", now_dt=datetime.fromisoformat("2026-11-22T23:30:00+07:00")) is True
    assert is_within_active_hours("23:00-04:00", now_dt=datetime.fromisoformat("2026-11-22T02:00:00+07:00")) is True
    assert is_within_active_hours("23:00-04:00", now_dt=datetime.fromisoformat("2026-11-22T12:00:00+07:00")) is False


@pytest.mark.anyio
async def test_dream_tick_and_loop(tmp_path: Path) -> None:
    _make_channel(tmp_path, "general", 1)
    _make_channel(tmp_path, "disabled_ch", 2)
    vault_cfg = VaultConfig(path=tmp_path)
    conv = ConversationStore(tmp_path / "talos.db")
    locks: dict[str, asyncio.Lock] = {}
    global_lock = asyncio.Lock()

    def get_lock(name: str) -> asyncio.Lock:
        return locks.setdefault(name, asyncio.Lock())

    cfg_off = MemoryConfig(enabled=False)
    runner_off = DreamRunner(tmp_path, cfg_off, conv, openai_client=MagicMock())
    assert await dream_tick(vault_cfg, cfg_off, runner_off, get_lock, global_lock) == []
    # dream_loop self-exits immediately when disabled.
    await dream_loop(vault_cfg, cfg_off, runner_off, get_lock, global_lock)

    cfg = MemoryConfig(
        enabled=True,
        dream=DreamConfig(interval_hours=1.0, active_hours="02:00-05:00", min_new_messages=2),
        channels={"disabled_ch": ChannelMemoryPolicy(dream_enabled=False)},
    )
    client = MagicMock()
    client.chat.completions.create.return_value = SimpleNamespace(
        choices=[SimpleNamespace(message=SimpleNamespace(content="Consolidated.", tool_calls=None))]
    )
    runner = DreamRunner(tmp_path, cfg, conv, openai_client=client)

    out_dt = datetime.fromisoformat("2026-11-22T14:00:00+07:00")
    assert await dream_tick(vault_cfg, cfg, runner, get_lock, global_lock, now_dt=out_dt) == []

    in_dt = datetime.fromisoformat("2026-11-22T03:00:00+07:00")
    conv.add_message("general", "user", "old message")
    assert await dream_tick(vault_cfg, cfg, runner, get_lock, global_lock, now_dt=in_dt) == []
    assert runner.state_store.get_state("channel:general") is not None

    conv.add_message("general", "user", "new 1")
    conv.add_message("general", "assistant", "new 2")
    assert await dream_tick(vault_cfg, cfg, runner, get_lock, global_lock, now_dt=in_dt) == []

    runner.state_store.save_state(
        "channel:general",
        last_message_id=2,
        last_dream_at="2026-11-21T01:00:00+07:00",
        last_status="seeded",
    )
    assert await dream_tick(vault_cfg, cfg, runner, get_lock, global_lock, now_dt=in_dt) == []

    conv.add_message("general", "user", "new 3")
    MemoryStore(tmp_path).write("channel", "General durable fact\n", "general", allow_overwrite_index=True)
    results = await dream_tick(vault_cfg, cfg, runner, get_lock, global_lock, now_dt=in_dt)
    assert {r.scope for r in results} == {"channel:general", "global"}

    runner.state_store.save_state("channel:general", last_message_id=2, blocked_message_id=3)
    with patch.object(runner, "run_channel_dream") as channel_dream:
        await dream_tick(vault_cfg, cfg, runner, get_lock, global_lock, now_dt=in_dt)
        channel_dream.assert_not_called()

    ticks = 0

    async def fake_sleep(_sec: float) -> None:
        nonlocal ticks
        ticks += 1
        if ticks > 1:
            raise asyncio.CancelledError

    with (
        patch("talos.memory.scheduler.asyncio.sleep", side_effect=fake_sleep),
        patch("talos.memory.scheduler.dream_tick", side_effect=RuntimeError("boom")),
        pytest.raises(asyncio.CancelledError),
    ):
        await dream_loop(vault_cfg, cfg, runner, get_lock, global_lock)


@pytest.mark.anyio
async def test_telegram_dream_command_new_hook_bg_error_and_lifespan(tmp_path: Path) -> None:
    _make_channel(tmp_path, "general", 42)
    cfg = Config(
        storage=StorageConfig(db_path=str(tmp_path / "talos.db")),
        vault=VaultConfig(path=tmp_path),
        telegram=TelegramConfig(allowed_user_id=7, chat_id=100),
    )
    conv = ConversationStore(cfg.storage.db_path)
    mem_cfg = MemoryConfig(
        enabled=True,
        storage=StorageMemoryConfig(dir="Custom/Memory"),
        dream=DreamConfig(interval_hours=1.0, run_on_new_epoch=True),
    )
    agent_runner = AgentRunner(AgentConfig(), conv, memory_cfg=mem_cfg)

    fake_dream_runner = MagicMock()
    fake_dream_runner.run_channel_dream.return_value = DreamResult(
        scope="channel:general", status="ok", summary="Channel dreamed."
    )
    fake_dream_runner.run_global_dream.return_value = DreamResult(
        scope="global", status="ok", summary="Global dreamed."
    )

    router = TelegramRouter(cfg, conv, agent_runner, memory_cfg=mem_cfg, dream_runner=fake_dream_runner)
    assert cfg.vault.memory_dir == "Custom/Memory"
    tg_app = router.build_telegram_application("fake-token")
    handlers = {next(iter(h.commands)): h.callback for h in tg_app.handlers[0] if isinstance(h, CommandHandler)}
    cmd_new = handlers["new"]
    cmd_dream = handlers["dream"]

    def make_update(user_id: int = 7, thread_id: int | None = 42) -> tuple[SimpleNamespace, AsyncMock]:
        reply = AsyncMock()
        msg = SimpleNamespace(chat_id=100, message_thread_id=thread_id, reply_text=reply)
        upd = SimpleNamespace(effective_message=msg, effective_user=SimpleNamespace(id=user_id))
        return upd, reply

    unauth_upd, unauth_reply = make_update(user_id=999)
    await cmd_dream(unauth_upd, SimpleNamespace(args=[]))
    unauth_reply.assert_not_called()

    upd, reply = make_update()
    await cmd_dream(upd, SimpleNamespace(args=[]))
    assert "channel:general" in reply.call_args.args[0]

    upd_g, reply_g = make_update()
    await cmd_dream(upd_g, SimpleNamespace(args=["global", "force"]))
    assert "global" in reply_g.call_args.args[0]

    upd_none, reply_none = make_update(thread_id=9999)
    await cmd_dream(upd_none, SimpleNamespace(args=[]))
    reply_none.assert_not_called()

    upd_new, reply_new = make_update()
    await cmd_new(upd_new, SimpleNamespace(args=[]))
    assert "fresh context window" in reply_new.call_args.args[0]
    await asyncio.gather(*list(router.dreams._bg_tasks))
    assert fake_dream_runner.run_channel_dream.call_count == 2

    # Background task exception is logged cleanly and cancel_background_tasks cancels pending tasks.
    fake_dream_runner.run_channel_dream.side_effect = RuntimeError("unexpected bg error")
    ch = router.resolve_channel(topic_id=42)
    assert ch is not None
    err_task = router.dreams.schedule_channel_dream(ch)
    with pytest.raises(RuntimeError, match="unexpected bg error"):
        await err_task
    await asyncio.sleep(0)

    slow_task = asyncio.create_task(asyncio.sleep(60))
    router.dreams._bg_tasks.add(slow_task)
    slow_task.add_done_callback(router.dreams._on_bg_done)
    await router.dreams.cancel_background_tasks()
    assert slow_task.cancelled()

    router_off = TelegramRouter(cfg, conv, AgentRunner(AgentConfig(), conv), memory_cfg=MemoryConfig(enabled=False))
    tg_off = router_off.build_telegram_application("fake-token")
    cmd_dream_off = next(
        h.callback for h in tg_off.handlers[0] if isinstance(h, CommandHandler) and "dream" in h.commands
    )
    upd_off, reply_off = make_update()
    await cmd_dream_off(upd_off, SimpleNamespace(args=[]))
    assert "disabled" in reply_off.call_args.args[0].lower()

    assert isinstance(TelegramRouter(cfg, conv, agent_runner).dreams.get_runner(), DreamRunner)
    with (
        patch("talos.service.dream_loop", new_callable=AsyncMock) as mock_dream_loop,
        patch("talos.service.granola_poll_loop", new_callable=AsyncMock),
        patch("talos.service.zotero_poll_loop", new_callable=AsyncMock),
    ):
        async with service_lifespan(cfg, conv, agent_runner, memory_cfg=mem_cfg):
            await asyncio.sleep(0)
        mock_dream_loop.assert_called_once()


def test_cli_memory_status_dream_and_serve(tmp_path: Path) -> None:
    _make_channel(tmp_path, "general", 1)
    db_file = tmp_path / "talos.db"
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        f'[storage]\ndb_path = "{db_file.as_posix()}"\n[vault]\npath = "{tmp_path.as_posix()}"\n',
        encoding="utf-8",
    )
    runner = CliRunner()

    res_off = runner.invoke(cli_app, ["memory", "status", "--config", str(cfg_path)])
    assert res_off.exit_code == 0
    assert "disabled" in res_off.output.lower()
    assert runner.invoke(cli_app, ["memory", "dream", "--config", str(cfg_path)]).exit_code == 1

    mem_path = tmp_path / "memory.toml"
    mem_path.write_text("enabled = true\n[storage]\ndir = 'Agents/Memory'\n", encoding="utf-8")
    # Before DB exists, `memory status` reports no runs without creating talos.db.
    res_no_db = runner.invoke(cli_app, ["memory", "status", "--config", str(cfg_path)])
    assert res_no_db.exit_code == 0
    assert "dream_model=gpt-4o" in res_no_db.output
    assert "No dream runs recorded yet." in res_no_db.output
    assert not db_file.exists()

    # Empty DB with table initialized also reports no runs.
    MemoryDreamStateStore(db_file)
    res_empty = runner.invoke(cli_app, ["memory", "status", "--config", str(cfg_path)])
    assert res_empty.exit_code == 0
    assert "No dream runs recorded yet." in res_empty.output

    res_missing = runner.invoke(cli_app, ["memory", "dream", "--channel", "nope", "--config", str(cfg_path)])
    assert res_missing.exit_code == 1

    fake_ch_res = DreamResult(scope="channel:general", status="ok", summary="ok")
    fake_gl_res = DreamResult(scope="global", status="ok", summary="global ok")
    with (
        patch.object(DreamRunner, "run_channel_dream", return_value=fake_ch_res),
        patch.object(DreamRunner, "run_global_dream", return_value=fake_gl_res),
    ):
        assert (
            runner.invoke(cli_app, ["memory", "dream", "--channel", "general", "--config", str(cfg_path)]).exit_code
            == 0
        )
        assert runner.invoke(cli_app, ["memory", "dream", "--global", "--config", str(cfg_path)]).exit_code == 0
        res_all = runner.invoke(cli_app, ["memory", "dream", "--config", str(cfg_path)])
        assert res_all.exit_code == 0
        assert "channel:general" in res_all.output
        assert "global" in res_all.output

    MemoryDreamStateStore(db_file).save_state(
        "channel:general", last_message_id=5, last_status="error", last_error="timeout"
    )
    res_status = runner.invoke(cli_app, ["memory", "status", "--config", str(cfg_path)])
    assert res_status.exit_code == 0
    assert "error=timeout" in res_status.output

    with patch("talos.cli.run_service", new_callable=AsyncMock) as mock_run_service:
        res_serve = runner.invoke(cli_app, ["serve", "--config", str(cfg_path)])
    assert res_serve.exit_code == 0
    mock_run_service.assert_called_once()
