"""Offline Channel and Global Dreaming runner using a transactional OpenAI-compatible tool loop."""

from __future__ import annotations

import json
import os
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from openai import OpenAI

from ..config import AgentConfig, ChannelConfig, LoggingConfig
from ..conversation_store import ConversationStore
from ..tracing import TraceEvent, record_model_event, seq_counter, trace_scope
from .config import ChannelMemoryPolicy, MemoryConfig, resolve_dream_endpoint
from .state import MemoryDreamStateStore
from .store import MemoryConflictError, MemoryStore, hash_channel_contents
from .tools import MEMORY_TOOL_NAMES, MEMORY_TOOLS, execute_memory_tool

_SEARCH_HISTORY_TOOL: dict[str, Any] = {
    "type": "function",
    "function": {
        "name": "search_history",
        "description": "Search older conversation transcripts for this channel to verify facts.",
        "parameters": {
            "type": "object",
            "properties": {"query": {"type": "string"}},
            "required": ["query"],
            "additionalProperties": False,
        },
    },
}


@dataclass(slots=True)
class DreamResult:
    scope: str
    status: str
    summary: str
    last_message_id: int = 0
    last_input_hash: str = ""


def _step_budget_hint(max_steps: int) -> str:
    return f"You have at most {max_steps} tool steps; prioritize concise reads and finish with a one-sentence summary."


class DreamRunner:
    def __init__(
        self,
        vault_root: Path | str,
        memory_cfg: MemoryConfig,
        conv_store: ConversationStore,
        *,
        openai_client: Any | None = None,
        logging_cfg: LoggingConfig | None = None,
        agent_cfg: AgentConfig | None = None,
    ) -> None:
        self.vault_root = Path(vault_root)
        self.memory_cfg = memory_cfg
        self.conv_store = conv_store
        self._openai_client = openai_client
        self.logging_cfg = logging_cfg or LoggingConfig()
        self.agent_cfg = agent_cfg
        self.mem_store = MemoryStore(self.vault_root, memory_cfg.storage.dir, db_path=conv_store.db_path)
        self.state_store = MemoryDreamStateStore(conv_store.db_path)

    def _get_client(self) -> Any:
        if self._openai_client is not None:
            return self._openai_client
        _, base_url = resolve_dream_endpoint(self.memory_cfg.dream, self.agent_cfg)
        api_key = os.environ.get(self.memory_cfg.dream.api_key_env) or ("not-needed" if base_url else None)
        return OpenAI(base_url=base_url, api_key=api_key)

    def _run_tool_loop(
        self,
        *,
        trace_channel: str,
        commit_scope: str,
        system_prompt: str,
        user_prompt: str,
        tools: list[dict[str, Any]],
        policy: ChannelMemoryPolicy,
        channel_name: str | None,
        snapshot: dict[Path, str | None],
        extra_prompts: list[str] | None = None,
        message_id: int = 0,
        input_hash: str = "",
    ) -> tuple[str, str]:
        client = self._get_client()
        dream_cfg = self.memory_cfg.dream
        model, base_url = resolve_dream_endpoint(dream_cfg, self.agent_cfg)
        backend = "local" if base_url else "openai"
        extra_kwargs: dict[str, Any] = (
            {"reasoning_effort": "none" if dream_cfg.reasoning == "off" else dream_cfg.reasoning}
            if dream_cfg.reasoning is not None
            else {}
        )
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ]
        remaining_prompts = list(extra_prompts or [])
        overlay: dict[Path, str | None] = {}
        trace_id = uuid.uuid4().hex[:16]
        started = time.monotonic()
        self.conv_store.start_trace(trace_id, trace_channel, "dream", backend, model)
        status = "error"
        summary = ""
        with trace_scope(
            trace_id,
            openai_store=self.logging_cfg.openai_store,
        ):
            events: list[TraceEvent] = []
            next_seq = seq_counter()
            try:
                section_steps = 0
                while section_steps < dream_cfg.max_steps:
                    section_steps += 1
                    is_final_step = section_steps == dream_cfg.max_steps
                    is_penultimate = dream_cfg.max_steps >= 2 and section_steps == dream_cfg.max_steps - 1
                    if is_final_step and section_steps > 1:
                        step_tools: list[dict[str, Any]] = []
                        messages.append(
                            {
                                "role": "user",
                                "content": "Final step: reply with a one-sentence completion summary without calling tools.",
                            }
                        )
                    elif is_penultimate or is_final_step:
                        step_tools = [t for t in tools if t["function"]["name"] != "search_history"]
                        if is_penultimate and section_steps > 1:
                            messages.append(
                                {
                                    "role": "user",
                                    "content": "Approaching step limit: finish any needed memory writes now.",
                                }
                            )
                    else:
                        step_tools = tools
                    req_kwargs: dict[str, Any] = {**extra_kwargs}
                    if step_tools:
                        req_kwargs["tools"] = step_tools
                    record_model_event(
                        events,
                        next_seq,
                        "model_request",
                        {"model": model, "messages": messages, **req_kwargs},
                    )
                    response = client.chat.completions.create(
                        model=model,
                        messages=messages,
                        **req_kwargs,
                    )
                    record_model_event(events, next_seq, "model_response", response)
                    msg = response.choices[0].message
                    finish_reason = getattr(response.choices[0], "finish_reason", None)
                    if finish_reason not in (None, "stop", "tool_calls"):
                        summary = "Dream model response was incomplete."
                        return status, summary
                    tool_calls = getattr(msg, "tool_calls", None)
                    if not tool_calls:
                        if finish_reason == "tool_calls":
                            summary = "Dream model response was incomplete."
                            return status, summary
                        if remaining_prompts:
                            messages = [
                                {"role": "system", "content": system_prompt},
                                {"role": "user", "content": remaining_prompts.pop(0)},
                            ]
                            section_steps = 0
                            continue
                        self.mem_store.commit_dream_overlay(
                            commit_scope, channel_name, snapshot, overlay, message_id, input_hash
                        )
                        summary = str(msg.content or "").strip() or "Dream pass complete."
                        status = "ok"
                        return status, summary
                    messages.append(
                        {
                            "role": "assistant",
                            "content": msg.content or "",
                            "tool_calls": [
                                {
                                    "id": tc.id,
                                    "type": "function",
                                    "function": {"name": tc.function.name, "arguments": tc.function.arguments},
                                }
                                for tc in tool_calls
                            ],
                        }
                    )
                    for tc in tool_calls:
                        t0 = time.monotonic()
                        try:
                            parsed = json.loads(tc.function.arguments or "{}")
                        except json.JSONDecodeError:
                            parsed = {}
                        args = parsed if isinstance(parsed, dict) else {}
                        is_error = False
                        try:
                            if tc.function.name == "search_history" and channel_name is not None:
                                tool_res: Any = self.conv_store.search_history(channel_name, str(args.get("query", "")))
                                output = json.dumps(tool_res, ensure_ascii=False)
                            elif tc.function.name in MEMORY_TOOL_NAMES:
                                tool_res = execute_memory_tool(
                                    self.mem_store,
                                    policy,
                                    channel_name,
                                    tc.function.name,
                                    args,
                                    allow_overwrite_index=True,
                                    overlay=overlay,
                                )
                                output = (
                                    tool_res if isinstance(tool_res, str) else json.dumps(tool_res, ensure_ascii=False)
                                )
                            else:
                                is_error = True
                                output = f"Error: Unknown tool '{tc.function.name}'"
                        except (OSError, ValueError, PermissionError, KeyError) as exc:
                            is_error = True
                            output = f"Error: {exc}"
                        self.conv_store.log_tool_call(
                            trace_channel,
                            tc.function.name,
                            json.dumps(args, ensure_ascii=False),
                            output[:500],
                            trace_id=trace_id,
                            is_error=is_error,
                            duration_ms=(time.monotonic() - t0) * 1000.0,
                        )
                        messages.append({"role": "tool", "tool_call_id": tc.id, "content": output})
                summary = "Dream step limit reached."
                status = "error"
                return status, summary
            except MemoryConflictError as exc:
                summary = str(exc)
                status = "conflict"
                return status, summary
            except Exception as exc:
                summary = f"{type(exc).__name__}: {exc}"
                status = "error"
                return status, summary
            finally:
                elapsed = time.monotonic() - started
                self.conv_store.log_trace_events(trace_id, events)
                self.conv_store.log_model_call(
                    trace_channel,
                    backend,
                    model,
                    "memory_dream",
                    {"scope": trace_channel, "steps": len(messages), "messages": messages},
                    summary,
                    status,
                    elapsed,
                    trace_id=trace_id,
                )
                self.conv_store.finish_trace(
                    trace_id,
                    "completed" if status == "ok" else status,
                    elapsed,
                    error_summary="" if status == "ok" else summary,
                )

    def run_channel_dream(self, channel: ChannelConfig, *, backfill: bool = False) -> DreamResult:
        scope = f"channel:{channel.name}"
        if not self.memory_cfg.dream_active:
            return DreamResult(scope=scope, status="skipped", summary="Memory dreaming is disabled.")
        policy = self.memory_cfg.policy_for(channel.name)
        if not policy.dream_enabled or not policy.write_channel:
            return DreamResult(scope=scope, status="skipped", summary="Dreaming is disabled for this channel.")

        self.mem_store.recover_scope("channel", channel.name)
        state = self.state_store.get_state(scope)
        prev_cursor = state.last_message_id if state is not None else 0
        after_id = 0 if backfill else prev_cursor
        max_messages = self.memory_cfg.dream.max_messages_per_dream
        batch = self.state_store.fetch_message_batch(
            channel.name,
            after_id,
            max_messages=min(state.batch_cap, max_messages) if state and state.batch_cap else max_messages,
            max_chars=self.memory_cfg.dream.max_transcript_chars,
        )
        if not batch:
            return DreamResult(
                scope=scope,
                status="skipped",
                summary="No new messages to dream.",
                last_message_id=prev_cursor,
            )

        snapshot = self.mem_store.snapshot_scope("channel", channel.name)
        current_index = self.mem_store.read("channel", channel.name, "index")
        topics = self.mem_store.list_topics("channel", channel.name)
        transcript = "\n".join(f"[{m['created_at']}] [{m['role']}]: {m['content']}" for m in batch)
        section_size = max(1, self.memory_cfg.dream.max_transcript_chars - 80)
        if len(batch) == 1 and len(batch[0]["content"]) > section_size:
            message = batch[0]
            sections = [
                f"[{message['created_at']}] [{message['role']}] (section {i // section_size + 1}): "
                + message["content"][i : i + section_size]
                for i in range(0, len(message["content"]), section_size)
            ]
        else:
            sections = [transcript]
        focus_line = f"\nChannel dream focus: {policy.dream_focus}" if policy.dream_focus else ""
        channel_sys = channel.system_prompt.strip()
        sys_prompt = (
            "You are consolidating channel memory from raw conversation transcripts.\n"
            "Verify existing memory against transcripts, correct inaccurate or stale entries, merge duplicates, "
            f"and keep the channel index within {self.memory_cfg.injection.max_channel_lines} lines / "
            f"{self.memory_cfg.injection.max_channel_chars} chars by moving bulky details into linked topic notes.\n"
            f"Use scope='channel' only. {_step_budget_hint(self.memory_cfg.dream.max_steps)}"
            f"{focus_line}"
        )
        prompt_prefix = (
            f"# Channel: {channel.title} ({channel.name})\n"
            + (f"\n## Channel Purpose\n{channel_sys[:1500]}\n" if channel_sys else "")
            + f"\n## Current Channel Memory Index\n{current_index or '(empty)'}\n"
            + f"\n## Existing Topic Notes\n{', '.join(topics) if topics else '(none)'}\n"
            + f"\n## New Transcript Messages ({len(batch)})\n"
        )
        dream_policy = ChannelMemoryPolicy(
            read_global=False,
            write_global=False,
            write_channel=True,
            dream_enabled=True,
            dream_focus=policy.dream_focus,
        )
        status, summary = self._run_tool_loop(
            trace_channel=channel.name,
            commit_scope="channel",
            system_prompt=sys_prompt,
            user_prompt=prompt_prefix + sections[0],
            tools=[*MEMORY_TOOLS, _SEARCH_HISTORY_TOOL],
            policy=dream_policy,
            channel_name=channel.name,
            snapshot=snapshot,
            extra_prompts=[prompt_prefix + section for section in sections[1:]],
            message_id=batch[-1]["id"],
        )
        safe_error = "" if status == "ok" else summary
        new_cursor = batch[-1]["id"] if status == "ok" else prev_cursor
        exhausted = summary == "Dream step limit reached."
        cap = max(1, len(batch) // 2) if exhausted and len(batch) > 1 else 0
        if status != "ok" and not exhausted and state:
            cap = state.batch_cap
        blocked_id = batch[0]["id"] if exhausted and len(batch) == 1 else 0
        if blocked_id:
            cap = 1
            safe_error = f"Dream step limit reached. Message {blocked_id} is blocked; retry manually."
        if status != "ok":
            lock_key = self.mem_store._scope_paths("channel", channel.name)[2]
            with self.mem_store._locked_scope(lock_key):
                recovered = self.state_store.get_state(scope)
                if recovered is not None and recovered.last_message_id != prev_cursor:
                    return DreamResult(
                        scope=scope,
                        status="ok",
                        summary="Dream commit recovered.",
                        last_message_id=recovered.last_message_id,
                    )
                self.state_store.save_state(
                    scope,
                    last_message_id=new_cursor,
                    last_status=status,
                    last_error=safe_error,
                    batch_cap=cap,
                    blocked_message_id=blocked_id,
                )
        return DreamResult(
            scope=scope,
            status=status,
            summary=summary if status == "ok" else safe_error,
            last_message_id=new_cursor,
        )

    def run_global_dream(
        self,
        channels: dict[str, ChannelConfig],
        *,
        force: bool = False,
    ) -> DreamResult:
        scope = "global"
        if not self.memory_cfg.dream_active:
            return DreamResult(scope=scope, status="skipped", summary="Memory dreaming is disabled.")

        eligible = sorted(
            name
            for name in channels
            if self.memory_cfg.policy_for(name).write_global and self.memory_cfg.policy_for(name).dream_enabled
        )
        if not eligible:
            return DreamResult(scope=scope, status="skipped", summary="No channels eligible for global dreaming.")

        self.mem_store.recover_scope("global")
        channel_contents = {ch_name: self.mem_store.read_consistent("channel", ch_name) for ch_name in eligible}
        current_hash = hash_channel_contents(channel_contents)
        prev_state = self.state_store.get_state(scope)
        if not force and prev_state is not None and prev_state.last_input_hash == current_hash:
            return DreamResult(
                scope=scope,
                status="skipped",
                summary="No channel memory changes since last global dream.",
                last_input_hash=current_hash,
            )

        channel_blocks = [
            f"### Channel: {ch_name}\n{content.strip()}"
            for ch_name, content in channel_contents.items()
            if content.strip()
        ]
        if not channel_blocks and not force:
            self.state_store.save_state(scope, last_input_hash=current_hash, last_status="skipped")
            return DreamResult(
                scope=scope,
                status="skipped",
                summary="Eligible channel memories are empty.",
                last_input_hash=current_hash,
            )

        snapshot = self.mem_store.snapshot_scope("global")
        current_global = self.mem_store.read("global")
        global_topics = self.mem_store.list_topics("global")
        sys_prompt = (
            "You are consolidating global memory across eligible channels.\n"
            "Promote durable personal preferences, identity/context, and recurring cross-channel facts into global memory, "
            "resolve contradictions, and keep global.md within "
            f"{self.memory_cfg.injection.max_global_lines} lines / {self.memory_cfg.injection.max_global_chars} chars "
            "by moving bulky reference material into linked global topic notes.\n"
            f"Use scope='global' only. {_step_budget_hint(self.memory_cfg.dream.max_steps)}"
        )
        user_prompt = (
            f"## Current Global Memory Index\n{current_global or '(empty)'}\n\n"
            f"## Existing Global Topic Notes\n{', '.join(global_topics) if global_topics else '(none)'}\n\n"
            "## Eligible Channel Memories\n" + ("\n\n".join(channel_blocks) if channel_blocks else "(none)")
        )
        global_policy = ChannelMemoryPolicy(
            read_global=True,
            write_global=True,
            write_channel=False,
            dream_enabled=True,
        )
        status, summary = self._run_tool_loop(
            trace_channel="global",
            commit_scope="global",
            system_prompt=sys_prompt,
            user_prompt=user_prompt,
            tools=list(MEMORY_TOOLS),
            policy=global_policy,
            channel_name=None,
            snapshot=snapshot,
            input_hash=current_hash,
        )
        saved_hash = current_hash if status == "ok" else (prev_state.last_input_hash if prev_state else "")
        if status != "ok":
            lock_key = self.mem_store._scope_paths("global")[2]
            with self.mem_store._locked_scope(lock_key):
                recovered = self.state_store.get_state(scope)
                if recovered is not None and recovered.last_input_hash == current_hash:
                    return DreamResult(
                        scope=scope, status="ok", summary="Dream commit recovered.", last_input_hash=current_hash
                    )
                self.state_store.save_state(scope, last_input_hash=saved_hash, last_status=status, last_error=summary)
        return DreamResult(
            scope=scope,
            status=status,
            summary=summary,
            last_input_hash=saved_hash,
        )
