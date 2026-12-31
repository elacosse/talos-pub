from __future__ import annotations

import asyncio
import contextlib
import functools
import importlib
import logging
import os
import signal
import tempfile
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from openai import OpenAI
from telegram import Message, Update
from telegram.error import NetworkError, TelegramError
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

from .agent import AgentRunner, ConversationStore
from .config import (
    ChannelConfig,
    Config,
    TranscriptionConfig,
    is_within_active_hours,
    load_channels,
    normalize_rel_path,
)
from .google_mcp.telegram import APPROVAL_CALLBACK_PATTERN, GoogleMCPApprovalController
from .granola import GranolaClient, granola_poll_loop
from .memory.config import MemoryConfig
from .memory.dream import DreamRunner
from .memory.scheduler import DreamCoordinator, dream_loop
from .papers.download import save_pdf
from .papers.reader import MAX_MODEL_PDF_BYTES
from .papers.zotero_sync import ZoteroBackoff, fetch_incremental_items, sync_library
from .tracing import configure_logging
from .vault import VaultSandbox

logger = logging.getLogger(__name__)


class ZoteroPartialSync(Exception):
    """Some Zotero items could not be reconciled and will be retried."""


def transcribe_audio(
    audio_path: Path,
    cfg: TranscriptionConfig,
    openai_client: Any | None = None,
) -> str:
    if cfg.backend == "openai":
        client = openai_client or OpenAI()
        with audio_path.open("rb") as audio_file:
            result = client.audio.transcriptions.create(
                model=cfg.model,
                file=audio_file,
            )
        text = getattr(result, "text", str(result))
        return str(text).strip()
    if cfg.backend == "local":
        fw_mod = importlib.import_module("faster_whisper")
        model = fw_mod.WhisperModel(cfg.model, device=cfg.device)
        segments, _ = model.transcribe(str(audio_path))
        return " ".join(str(seg.text).strip() for seg in segments).strip()
    raise ValueError(f"Unsupported transcription backend: '{cfg.backend}'")


def sync_zotero_groups(config: Config, api_key: str, store: ConversationStore) -> int:
    groups = {ch.zotero_group_id for ch in load_channels(config.vault).values() if ch.zotero_group_id}
    count = 0
    failures = 0
    with httpx.Client(timeout=30.0, follow_redirects=False) as client:
        for group_id in sorted(groups):
            snapshot, version, changed = fetch_incremental_items(
                client, group_id, api_key, *store.zotero_snapshot(group_id)
            )
            # Reconcile the cached snapshot even on 304 to retry missing attachments and skipped notes.
            failures += sync_library(config.vault.path, group_id, api_key, list(snapshot.values()), client)
            if changed:
                store.save_zotero_snapshot(group_id, version, snapshot)
            count += len(snapshot)
            logger.info("Zotero sync completed for group %s", group_id)
    if failures:
        raise ZoteroPartialSync(f"{failures} Zotero items need attention")
    return count


async def zotero_poll_loop(config: Config, store: ConversationStore) -> None:
    interval = config.zotero.poll_interval_minutes * 60
    if interval <= 0:
        return
    while True:
        delay = interval
        key = os.environ.get("ZOTERO_API_KEY", "").strip()
        if key:
            store.poll_started("zotero")
            try:
                count = await asyncio.to_thread(sync_zotero_groups, config, key, store)
            except ZoteroBackoff as exc:
                store.poll_failed("zotero", "ZoteroBackoff")
                delay = max(interval, exc.seconds)
                logger.warning("Zotero requested a backoff; retrying in %s seconds", delay)
            except Exception as exc:
                store.poll_failed("zotero", type(exc).__name__)
                logger.warning("Zotero sync failed (%s); will retry", type(exc).__name__)
            else:
                store.poll_succeeded("zotero", count)
        await asyncio.sleep(delay)


def _resolve_memory_cfg(runner: Any, memory_cfg: MemoryConfig | None) -> MemoryConfig:
    if memory_cfg is not None:
        return memory_cfg
    runner_mem = getattr(runner, "memory_cfg", None)
    return runner_mem if isinstance(runner_mem, MemoryConfig) else MemoryConfig()


@contextlib.asynccontextmanager
async def service_lifespan(
    config: Config,
    store: ConversationStore,
    runner: AgentRunner,
    granola_client: GranolaClient | None = None,
    memory_cfg: MemoryConfig | None = None,
) -> AsyncIterator[None]:
    g_client = granola_client or GranolaClient()
    active_memory_cfg = _resolve_memory_cfg(runner, memory_cfg)
    config.vault.memory_dir = active_memory_cfg.storage.dir
    router = TelegramRouter(config, store, runner, memory_cfg=active_memory_cfg)
    tg_apps: list[Any] = []
    tokens: list[tuple[str, str | None]] = [
        (os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(), None),
        *(
            (os.environ.get(ch.bot_token_env, "").strip(), ch.bot_token_env)
            for ch in load_channels(config.vault).values()
            if ch.bot_token_env
        ),
    ]
    for tok, env_name in tokens:
        if tok:
            tg_apps.append(router.build_telegram_application(tok, bot_token_env=env_name))
    for tg_app in tg_apps:
        await tg_app.initialize()
        await tg_app.start()
        await tg_app.updater.start_polling(allowed_updates=Update.ALL_TYPES)
    await router.google_mcp_approval.recover_on_startup(tg_apps[0].bot if tg_apps else None)
    bg_tasks = [
        *(asyncio.create_task(router.heartbeat_loop(tg_app.bot)) for tg_app in tg_apps),
        asyncio.create_task(granola_poll_loop(config, store, g_client)),
        asyncio.create_task(zotero_poll_loop(config, store)),
        asyncio.create_task(
            dream_loop(
                config.vault,
                active_memory_cfg,
                router.dreams.get_runner(),
                router.channel_lock,
                router.dreams.global_lock,
            )
        ),
    ]
    try:
        yield
    finally:
        for bg_task in bg_tasks:
            bg_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await bg_task
        await router.dreams.cancel_background_tasks()
        for tg_app in tg_apps:
            await tg_app.updater.stop()
            await tg_app.stop()
            await tg_app.shutdown()


async def run_service(
    config: Config,
    store: ConversationStore,
    runner: AgentRunner,
    *,
    granola_client: GranolaClient | None = None,
    memory_cfg: MemoryConfig | None = None,
    stop_event: asyncio.Event | None = None,
) -> None:
    configure_logging()
    logger.info("Talos service starting")
    wait_for = stop_event or asyncio.Event()
    loop = asyncio.get_running_loop()
    installed: list[signal.Signals] = []
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, wait_for.set)
            installed.append(sig)
    try:
        async with service_lifespan(config, store, runner, granola_client=granola_client, memory_cfg=memory_cfg):
            await wait_for.wait()
    finally:
        for sig in installed:
            loop.remove_signal_handler(sig)


async def _send_telegram_message(
    bot: Any,
    chat_id: int,
    thread_id: int | None,
    text: str,
    *,
    retry_delays: tuple[float, ...] = (1.0, 2.0),
) -> None:
    for delay in retry_delays:
        try:
            await bot.send_message(chat_id=chat_id, message_thread_id=thread_id, text=text)
            return
        except NetworkError:
            logger.warning("Telegram send failed; retrying in %.1fs", delay)
            await asyncio.sleep(delay)
    await bot.send_message(chat_id=chat_id, message_thread_id=thread_id, text=text)


def chunk_telegram_message(text: str, max_len: int = 4000) -> list[str]:
    cleaned = text.strip()
    if not cleaned:
        return ["(empty response)"]
    if len(cleaned) <= max_len:
        return [cleaned]
    chunks: list[str] = []
    remaining = cleaned
    while len(remaining) > max_len:
        split_at = remaining.rfind("\n", 0, max_len)
        if split_at <= 0:
            split_at = max_len
        chunks.append(remaining[:split_at].strip())
        remaining = remaining[split_at:].strip()
    chunks.append(remaining)
    return chunks


class MessageDebouncer:
    def __init__(
        self,
        handler: Callable[[str, str], Awaitable[None]],
        debounce_seconds: float = 1.0,
    ) -> None:
        self.handler = handler
        self.debounce_seconds = debounce_seconds
        self._buffers: dict[str, list[tuple[str, str | None]]] = {}
        self._timers: dict[str, asyncio.Task[None]] = {}
        self._in_flight: set[asyncio.Task[None]] = set()
        self._locks: dict[str, asyncio.Lock] = {}

    def get_lock(self, channel: str) -> asyncio.Lock:
        if channel not in self._locks:
            self._locks[channel] = asyncio.Lock()
        return self._locks[channel]

    async def enqueue(self, channel: str, text: str, attachment: str | None = None) -> None:
        self._buffers.setdefault(channel, []).append((text, attachment))
        existing = self._timers.get(channel)
        if existing and not existing.done():
            existing.cancel()
        task = asyncio.create_task(self._flush_after_delay(channel))
        self._timers[channel] = task
        self._in_flight.add(task)
        task.add_done_callback(self._in_flight.discard)

    async def _flush_after_delay(self, channel: str) -> None:
        await asyncio.sleep(self.debounce_seconds)
        self._timers.pop(channel, None)
        parts = self._buffers.pop(channel, [])
        if not parts:
            return
        combined = DebouncedMessage("\n".join(text for text, _ in parts), [p for _, p in parts if p])
        async with self.get_lock(channel):
            await self.handler(channel, combined)


class DebouncedMessage(str):
    attachments: list[str]

    def __new__(cls, text: str, attachments: list[str]) -> DebouncedMessage:
        obj = super().__new__(cls, text)
        obj.attachments = attachments
        return obj

    @property
    def text(self) -> str:
        return str(self)


class TelegramRouter:
    def __init__(
        self,
        config: Config,
        store: ConversationStore,
        runner: AgentRunner,
        debounce_seconds: float = 1.0,
        memory_cfg: MemoryConfig | None = None,
        dream_runner: DreamRunner | None = None,
    ) -> None:
        self.config = config
        self.store = store
        self.runner = runner
        self.debounce_seconds = debounce_seconds
        self.memory_cfg = _resolve_memory_cfg(runner, memory_cfg)
        self.config.vault.memory_dir = self.memory_cfg.storage.dir
        self._channel_locks: dict[str, asyncio.Lock] = {}
        self.dreams = DreamCoordinator(
            config,
            store,
            self.memory_cfg,
            self.channel_lock,
            self._await_worker,
            dream_runner=dream_runner,
        )
        self.google_mcp_approval = GoogleMCPApprovalController(
            config,
            store,
            runner,
            is_authorized=self.is_authorized,
            channel_lock=self.channel_lock,
            chunk_message=chunk_telegram_message,
        )

    def channel_lock(self, channel: str) -> asyncio.Lock:
        return self._channel_locks.setdefault(channel, asyncio.Lock())

    def resolve_channel(
        self,
        topic_id: int | None = None,
        bot_token_env: str | None = None,
    ) -> ChannelConfig | None:
        channels = load_channels(self.config.vault)
        for ch in channels.values():
            if bot_token_env and ch.bot_token_env == bot_token_env:
                return ch
            if topic_id is not None and ch.topic_id == topic_id:
                return ch
        if topic_id is None and len(channels) == 1:
            only_ch = next(iter(channels.values()))
            if only_ch.topic_id is None:
                return only_ch
        return None

    def resolve_general_channel(self) -> ChannelConfig | None:
        channels = {name: ch for name, ch in load_channels(self.config.vault).items() if not ch.bot_token_env}
        last_name = self.store.last_assistant_channel(channels)
        return channels[last_name] if last_name is not None else None

    def is_authorized(self, user_id: int | None) -> bool:
        if self.config.telegram.allowed_user_id == 0:
            return False
        return user_id == self.config.telegram.allowed_user_id

    def format_id_reply(self, chat_id: int, user_id: int, topic_id: int | None) -> str:
        return f"Chat ID: `{chat_id}`\nUser ID: `{user_id}`\nTopic ID: `{topic_id if topic_id is not None else 'None'}`"

    def handle_new_session(self, channel_name: str) -> str:
        epoch = self.store.increment_epoch(channel_name)
        return f"Started fresh context window (epoch {epoch}) for `{channel_name}`. Past messages remain searchable via `search_history`."

    def save_photo_attachment(self, photo_bytes: bytes, caption: str = "", now_dt: datetime | None = None) -> str:
        ts = (now_dt or datetime.now().astimezone()).strftime("%Y-%m-%d-%H%M%S")
        rel_path = normalize_rel_path(f"{self.config.vault.attachments_dir}/{ts}.jpg")
        full_path = (self.config.vault.path / rel_path).resolve()
        full_path.parent.mkdir(parents=True, exist_ok=True)
        suffix = 0
        while True:
            try:
                with full_path.open("xb") as photo:
                    photo.write(photo_bytes)
                break
            except FileExistsError:
                suffix += 1
                rel_path = normalize_rel_path(f"{self.config.vault.attachments_dir}/{ts}-{suffix}.jpg")
                full_path = (self.config.vault.path / rel_path).resolve()
        note_ref = f"![[{rel_path}]]"
        return f"{note_ref}\n{caption}".strip() if caption else note_ref

    @staticmethod
    async def _await_worker(task: asyncio.Task[Any]) -> Any:
        cancelled = False
        try:
            while True:
                try:
                    result = await asyncio.shield(task)
                    break
                except asyncio.CancelledError:
                    if task.cancelled():
                        raise
                    cancelled = True
        except Exception:
            if cancelled:
                raise asyncio.CancelledError from None
            raise
        if cancelled:
            raise asyncio.CancelledError
        return result

    async def process_channel_turn(
        self,
        channel: ChannelConfig,
        combined_text: str,
        trace_id_out: list[str] | None = None,
    ) -> list[str]:
        sandbox = VaultSandbox(self.config.vault, channel)
        attachments = getattr(combined_text, "attachments", [])
        async with self.channel_lock(channel.name):
            turn_kwargs: dict[str, Any] = {}
            if attachments:
                turn_kwargs["attachments"] = attachments
            if trace_id_out is not None:
                turn_kwargs["trace_id_out"] = trace_id_out
            task = asyncio.create_task(
                asyncio.to_thread(self.runner.run_turn, sandbox, str(combined_text), **turn_kwargs)
            )
            reply = await self._await_worker(task)
        return chunk_telegram_message(reply)

    async def run_channel_heartbeat(self, channel: ChannelConfig, now_dt: datetime | None = None) -> list[str]:
        if not is_within_active_hours(channel.heartbeat_active_hours, now_dt=now_dt):
            return []
        sandbox = VaultSandbox(self.config.vault, channel)
        prompt = sandbox.operational_prompt("heartbeat")
        if not prompt:
            return []
        async with self.channel_lock(channel.name):
            task = asyncio.create_task(asyncio.to_thread(self.runner.run_heartbeat, sandbox, prompt))
            reply = await self._await_worker(task)
        return chunk_telegram_message(reply) if reply else []

    async def heartbeat_loop(
        self,
        bot: Any,
        tick_seconds: float = 900.0,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        last_run: dict[str, float] = {}
        while True:
            await asyncio.sleep(tick_seconds)
            now_mono = clock()
            for ch in load_channels(self.config.vault).values():
                if not ch.heartbeat_interval_hours or ch.heartbeat_interval_hours <= 0:
                    continue
                interval_sec = ch.heartbeat_interval_hours * 3600.0
                if now_mono - last_run.get(ch.name, 0.0) < interval_sec:
                    continue
                last_run[ch.name] = now_mono
                chunks = await self.run_channel_heartbeat(ch)
                for chunk in chunks:
                    await _send_telegram_message(bot, self.config.telegram.chat_id, ch.topic_id, chunk)

    def _authorized_message(self, update: Update) -> Message | None:
        msg = update.effective_message
        user = update.effective_user
        if not msg or not user or not self.is_authorized(user.id):
            return None
        return msg

    async def _cmd_id(self, update: Update, _context: ContextTypes.DEFAULT_TYPE) -> None:
        msg = update.effective_message
        user = update.effective_user
        if msg and user:
            await msg.reply_text(self.format_id_reply(msg.chat_id, user.id, msg.message_thread_id))

    async def _cmd_new(self, update: Update, _context: ContextTypes.DEFAULT_TYPE, *, bot_token_env: str | None) -> None:
        msg = self._authorized_message(update)
        if msg is None:
            return
        ch = self.resolve_channel(topic_id=msg.message_thread_id, bot_token_env=bot_token_env)
        if ch:
            async with self.channel_lock(ch.name):
                result = self.handle_new_session(ch.name)
            await msg.reply_text(result)
            if self.memory_cfg.dream_active and self.memory_cfg.dream.run_on_new_epoch:
                self.dreams.schedule_channel_dream(ch)

    async def _cmd_dream(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE, *, bot_token_env: str | None
    ) -> None:
        msg = self._authorized_message(update)
        if msg is None:
            return
        if not self.memory_cfg.dream_active:
            await msg.reply_text("Memory dreaming is disabled.")
            return
        cmd_args = [str(a).strip().lower() for a in (getattr(context, "args", None) or [])]
        if cmd_args and cmd_args[0] == "global":
            res = await self.dreams.run_global_dream(force="force" in cmd_args)
            await msg.reply_text(self.dreams.format_reply(res))
            return
        ch = self.resolve_channel(topic_id=msg.message_thread_id, bot_token_env=bot_token_env)
        if ch:
            res = await self.dreams.run_channel_dream(ch, backfill="backfill" in cmd_args)
            await msg.reply_text(self.dreams.format_reply(res))

    async def _handle_voice(self, msg: Any, ch: ChannelConfig, debouncer: MessageDebouncer) -> None:
        tg_file = await msg.voice.get_file()
        with tempfile.NamedTemporaryFile(suffix=".ogg", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        try:
            await tg_file.download_to_drive(custom_path=tmp_path)
            transcript = await asyncio.to_thread(
                transcribe_audio,
                tmp_path,
                self.config.transcription,
            )
        finally:
            tmp_path.unlink(missing_ok=True)
        await msg.reply_text(f'🎤 "{transcript}"')
        await debouncer.enqueue(ch.name, transcript)

    async def _handle_photo(self, msg: Any, ch: ChannelConfig, debouncer: MessageDebouncer) -> None:
        tg_file = await msg.photo[-1].get_file()
        raw_bytes = await tg_file.download_as_bytearray()
        formatted = self.save_photo_attachment(bytes(raw_bytes), caption=msg.caption or "")
        await debouncer.enqueue(ch.name, formatted, attachment=formatted.split("]]", 1)[0][3:])

    async def _handle_document(self, msg: Any, document: Any, ch: ChannelConfig, debouncer: MessageDebouncer) -> None:
        if document.mime_type != "application/pdf" and not (document.file_name or "").lower().endswith(".pdf"):
            await msg.reply_text("Please send a PDF document.")
            return
        if not ch.zotero_group_id:
            await msg.reply_text("PDF paper reading is not enabled for this channel.")
            return
        if document.file_size is not None and document.file_size > MAX_MODEL_PDF_BYTES:
            await msg.reply_text("The PDF exceeds the 49 MiB paper inspection limit.")
            return
        try:
            tg_file = await document.get_file()
            data = bytes(await tg_file.download_as_bytearray())
            if len(data) > MAX_MODEL_PDF_BYTES:
                raise ValueError("PDF exceeds the 49 MiB paper inspection limit")
            sandbox = VaultSandbox(self.config.vault, ch)
            path = save_pdf(sandbox, data)
            sandbox.resolve_path(path)
        except (TelegramError, OSError, ValueError, PermissionError) as exc:
            logger.warning("Could not receive paper PDF: %s", exc)
            await msg.reply_text(
                "Could not receive or access the PDF. Check its size, validity, and channel permissions."
            )
            return
        await debouncer.enqueue(ch.name, f"PDF attachment: {path}\n{msg.caption or 'Please review this paper.'}")

    async def _forward_to_topic(self, bot: Any, msg: Any, topic_id: int) -> None:
        try:
            await bot.forward_message(
                chat_id=msg.chat_id,
                from_chat_id=msg.chat_id,
                message_id=msg.message_id,
                message_thread_id=topic_id,
            )
        except TelegramError as exc:
            logger.warning("Could not forward General message to topic %s: %s", topic_id, exc)

    async def _handle_message(
        self,
        update: Update,
        context: ContextTypes.DEFAULT_TYPE,
        *,
        bot_token_env: str | None,
        reply_targets: dict[str, tuple[ChannelConfig, int, int | None, Any]],
        debouncer: MessageDebouncer,
    ) -> None:
        raw_msg = update.effective_message
        msg = self._authorized_message(update)
        if raw_msg and getattr(raw_msg, "document", None):
            logger.warning(
                "Telegram document received: topic=%s authorized=%s",
                raw_msg.message_thread_id,
                msg is not None,
            )
        if msg is None:
            return
        ch = self.resolve_channel(topic_id=msg.message_thread_id, bot_token_env=bot_token_env)
        reply_thread_id = msg.message_thread_id
        if ch is None and bot_token_env is None and msg.message_thread_id is None:
            ch = self.resolve_general_channel()
            if ch is not None:
                reply_thread_id = ch.topic_id
                if ch.topic_id is not None:
                    await self._forward_to_topic(context.bot, msg, ch.topic_id)
        if not ch:
            if getattr(msg, "document", None):
                logger.warning("Telegram document rejected: channel not found")
            return
        reply_targets[ch.name] = (ch, msg.chat_id, reply_thread_id, context.bot)

        if msg.voice:
            await self._handle_voice(msg, ch, debouncer)
        elif msg.photo:
            await self._handle_photo(msg, ch, debouncer)
        elif (document := getattr(msg, "document", None)) is not None:
            await self._handle_document(msg, document, ch, debouncer)
        elif msg.text:
            await debouncer.enqueue(ch.name, msg.text)

    def build_telegram_application(
        self, token: str, bot_token_env: str | None = None
    ) -> Application[Any, Any, Any, Any, Any, Any]:
        reply_targets: dict[str, tuple[ChannelConfig, int, int | None, Any]] = {}

        async def _on_debounced(channel_name: str, combined_text: str) -> None:
            channel, chat_id, thread_id, bot = reply_targets[channel_name]
            turn_traces: list[str] = []

            chunks = await self.process_channel_turn(
                channel,
                combined_text,
                trace_id_out=turn_traces,
            )
            for chunk in chunks:
                await _send_telegram_message(bot, chat_id, thread_id, chunk)
            await self.google_mcp_approval.post_pending_approvals(
                bot, chat_id, thread_id, turn_traces[-1] if turn_traces else None
            )

        debouncer = MessageDebouncer(_on_debounced, debounce_seconds=self.debounce_seconds)

        tg_app = Application.builder().token(token).build()
        tg_app.add_handler(CommandHandler("id", self._cmd_id))
        tg_app.add_handler(CommandHandler("new", functools.partial(self._cmd_new, bot_token_env=bot_token_env)))
        tg_app.add_handler(
            MessageHandler(
                (filters.TEXT | filters.VOICE | filters.PHOTO | filters.Document.ALL) & ~filters.COMMAND,
                functools.partial(
                    self._handle_message,
                    bot_token_env=bot_token_env,
                    reply_targets=reply_targets,
                    debouncer=debouncer,
                ),
            )
        )
        tg_app.add_handler(CommandHandler("dream", functools.partial(self._cmd_dream, bot_token_env=bot_token_env)))
        tg_app.add_handler(
            CallbackQueryHandler(
                self.google_mcp_approval.handle_callback,
                pattern=APPROVAL_CALLBACK_PATTERN,
            )
        )
        return tg_app
