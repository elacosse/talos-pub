"""Async dream coordinator and background scheduler for periodic Channel and Global Dreaming."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from ..config import ChannelConfig, Config, VaultConfig, is_within_active_hours, load_channels
from ..conversation_store import ConversationStore
from .config import MemoryConfig
from .dream import DreamResult, DreamRunner
from .state import DreamState

logger = logging.getLogger(__name__)


def _interval_elapsed(state: DreamState, interval_hours: float, now_dt: datetime) -> bool:
    if not state.last_dream_at:
        return True
    try:
        last_dt = datetime.fromisoformat(state.last_dream_at)
    except ValueError:
        return True
    if last_dt.tzinfo is None and now_dt.tzinfo is not None:
        last_dt = last_dt.replace(tzinfo=now_dt.tzinfo)
    return (now_dt - last_dt).total_seconds() >= interval_hours * 3600.0


class DreamCoordinator:
    """Coordinates serialized Channel/Global dreaming and background dream tasks."""

    def __init__(
        self,
        config: Config,
        store: ConversationStore,
        memory_cfg: MemoryConfig,
        channel_lock_fn: Callable[[str], asyncio.Lock],
        await_worker_fn: Callable[[asyncio.Task[Any]], Awaitable[Any]],
        *,
        dream_runner: DreamRunner | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.memory_cfg = memory_cfg
        self._channel_lock = channel_lock_fn
        self._await_worker = await_worker_fn
        self._dream_runner = dream_runner
        self.global_lock = asyncio.Lock()
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def get_runner(self) -> DreamRunner:
        if self._dream_runner is None:
            self._dream_runner = DreamRunner(
                self.config.vault.path,
                self.memory_cfg,
                self.store,
                logging_cfg=self.config.logging,
                agent_cfg=self.config.agent,
            )
        return self._dream_runner

    async def run_channel_dream(self, channel: ChannelConfig, *, backfill: bool = False) -> DreamResult:
        runner = self.get_runner()
        async with self._channel_lock(channel.name):
            task = asyncio.create_task(asyncio.to_thread(runner.run_channel_dream, channel, backfill=backfill))
            result: DreamResult = await self._await_worker(task)
        return result

    async def run_global_dream(self, *, force: bool = False) -> DreamResult:
        runner = self.get_runner()
        channels = load_channels(self.config.vault)
        async with self.global_lock:
            task = asyncio.create_task(asyncio.to_thread(runner.run_global_dream, channels, force=force))
            result: DreamResult = await self._await_worker(task)
        return result

    def _on_bg_done(self, task: asyncio.Task[Any]) -> None:
        self._bg_tasks.discard(task)
        if not task.cancelled():
            exc = task.exception()
            if exc is not None:
                logger.warning("Background memory dream task failed: %s", exc)

    def schedule_channel_dream(self, channel: ChannelConfig) -> asyncio.Task[DreamResult]:
        task = asyncio.create_task(self.run_channel_dream(channel))
        self._bg_tasks.add(task)
        task.add_done_callback(self._on_bg_done)
        return task

    async def cancel_background_tasks(self) -> None:
        for task in list(self._bg_tasks):
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    @staticmethod
    def format_reply(result: DreamResult) -> str:
        return f"Dream `{result.scope}` [{result.status}]: {result.summary}"


async def dream_tick(
    vault_cfg: VaultConfig,
    memory_cfg: MemoryConfig,
    dream_runner: DreamRunner,
    channel_lock_fn: Callable[[str], asyncio.Lock],
    global_lock: asyncio.Lock,
    *,
    now_dt: datetime | None = None,
) -> list[DreamResult]:
    if not memory_cfg.dream_active or memory_cfg.dream.interval_hours <= 0:
        return []
    now = now_dt or datetime.now().astimezone()
    if not is_within_active_hours(memory_cfg.dream.active_hours, now_dt=now):
        return []

    channels = load_channels(vault_cfg)
    results: list[DreamResult] = []
    for ch in channels.values():
        policy = memory_cfg.policy_for(ch.name)
        if not policy.dream_enabled or not policy.write_channel:
            continue
        scope = f"channel:{ch.name}"
        async with channel_lock_fn(ch.name):
            state = await asyncio.to_thread(dream_runner.state_store.get_state, scope)
            if state is None:
                await asyncio.to_thread(dream_runner.state_store.seed_channel_cursor, ch.name)
                continue
            if state.blocked_message_id:
                continue
            if not _interval_elapsed(state, memory_cfg.dream.interval_hours, now):
                continue
            new_count = await asyncio.to_thread(
                dream_runner.state_store.count_new_messages, ch.name, state.last_message_id
            )
            if new_count < memory_cfg.dream.min_new_messages:
                continue
            result = await asyncio.to_thread(dream_runner.run_channel_dream, ch)
        results.append(result)

    async with global_lock:
        global_result = await asyncio.to_thread(dream_runner.run_global_dream, channels)
    if global_result.status != "skipped":
        results.append(global_result)
    return results


async def dream_loop(
    vault_cfg: VaultConfig,
    memory_cfg: MemoryConfig,
    dream_runner: DreamRunner,
    channel_lock_fn: Callable[[str], asyncio.Lock],
    global_lock: asyncio.Lock,
) -> None:
    if not memory_cfg.dream_active or memory_cfg.dream.interval_hours <= 0:
        return
    while True:
        await asyncio.sleep(900.0)
        try:
            await dream_tick(
                vault_cfg,
                memory_cfg,
                dream_runner,
                channel_lock_fn,
                global_lock,
            )
        except Exception as exc:
            logger.warning("Scheduled memory dream tick failed: %s", exc)
