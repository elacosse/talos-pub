"""OpenAI Responses API agent backend."""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
from collections.abc import Callable
from typing import Any

from openai import OpenAIError

from ..config import AgentConfig, LoggingConfig
from ..conversation_store import ConversationStore
from ..photo_tools import normalize_jpeg_for_model
from ..tracing import (
    TraceEvent,
    current_trace,
    extract_openai_telemetry,
    mark_trace_outcome,
    record_model_event,
    seq_counter,
)
from ..vault import VaultSandbox

logger = logging.getLogger(__name__)


def step_limit_message(summary: str) -> str:
    detail = summary or "Unable to summarize completed work. Check the tool logs before retrying."
    return f"Tool-step limit reached. {detail}"


class OpenAIBackend:
    def __init__(
        self,
        config: AgentConfig,
        store: ConversationStore,
        get_client: Callable[[], Any],
        active_tools: Callable[[VaultSandbox], list[dict[str, Any]]],
        read_image: Callable[[VaultSandbox, str], bytes],
        runtime_context: Callable[[VaultSandbox], str],
        execute_tool: Callable[..., str],
        logging_cfg: LoggingConfig | None = None,
    ) -> None:
        self.agent_cfg = config
        self.store = store
        self._get_openai_client = get_client
        self._active_tools = active_tools
        self._read_image = read_image
        self.runtime_context = runtime_context
        self.execute_tool = execute_tool
        self.logging_cfg = logging_cfg or LoggingConfig()

    def _finalize_trace(
        self,
        channel_name: str,
        trace_events: list[TraceEvent],
        request_meta: dict[str, Any],
        final_text: str,
        status: str,
        started: float,
    ) -> None:
        state = current_trace()
        trace_id = state.trace_id if state is not None else None
        if trace_id is not None:
            self.store.log_trace_events(trace_id, trace_events)
            mark_trace_outcome(status, final_text if status != "completed" else "")
        self.store.log_model_call(
            channel_name,
            "openai_responses",
            self.agent_cfg.model,
            "openai_turn",
            request_meta,
            final_text,
            status,
            time.monotonic() - started,
            trace_id=trace_id,
        )

    def run(
        self,
        sandbox: VaultSandbox,
        sys_prompt: str,
        history: list[dict[str, str]],
        user_message: str,
        max_steps: int,
        image_history: list[list[tuple[str, str]]] | None = None,
        current_images: list[tuple[str, str]] | None = None,
    ) -> str:
        client = self._get_openai_client()
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": self.runtime_context(sandbox)},
        ]
        for item in history:
            messages.append({"role": item["role"], "content": item["content"]})
        messages.append({"role": "user", "content": user_message})

        image_sets = (image_history or [[] for _ in history]) + [current_images or []]
        remaining = 4
        for message, refs in reversed(list(zip(messages[2:], image_sets, strict=True))):
            if not refs:
                continue
            text = message["content"]
            parts: list[dict[str, Any]] = [{"type": "input_text", "text": text}]
            for path, digest in refs:
                try:
                    if remaining <= 0 or not digest:
                        raise ValueError("Image unavailable or limit reached")
                    data = self._read_image(sandbox, path)
                    if hashlib.sha256(data).hexdigest() != digest:
                        raise ValueError("Image changed")
                    url = "data:image/jpeg;base64," + base64.b64encode(normalize_jpeg_for_model(data)).decode("ascii")
                    parts.append({"type": "input_image", "image_url": url})
                    remaining -= 1
                except (OSError, ValueError, PermissionError):
                    parts[0]["text"] += "\n" + (
                        sandbox.operational_prompt("photo_unavailable") or "[Photo unavailable.]"
                    )
            message["content"] = parts

        active_tools = self._active_tools(sandbox)
        return self._run_responses(client, sandbox, sys_prompt, messages, active_tools, max_steps)

    def _run_responses(
        self,
        client: Any,
        sandbox: VaultSandbox,
        sys_prompt: str,
        messages: list[dict[str, Any]],
        active_tools: list[dict[str, Any]],
        max_steps: int,
    ) -> str:
        inputs: list[Any] = list(messages)
        tools = [{"type": "function", **tool["function"], "strict": False} for tool in active_tools]
        extra_kwargs: dict[str, Any] = (
            {"reasoning": {"effort": "none" if self.agent_cfg.reasoning == "off" else self.agent_cfg.reasoning}}
            if self.agent_cfg.reasoning is not None
            else {}
        )
        trace_events: list[TraceEvent] = []
        _next = seq_counter()

        started = time.monotonic()
        status = "error"
        final_text = ""
        last_telemetry: dict[str, Any] = {}
        try:
            for step in range(max_steps):
                record_model_event(
                    trace_events,
                    _next,
                    "model_request",
                    {
                        "model": self.agent_cfg.model,
                        "input": inputs,
                        "tools": tools,
                        "store": self.logging_cfg.openai_store,
                        **extra_kwargs,
                    },
                )
                response = client.responses.create(
                    model=self.agent_cfg.model,
                    input=inputs,
                    tools=tools,
                    store=self.logging_cfg.openai_store,
                    **extra_kwargs,
                )
                record_model_event(trace_events, _next, "model_response", response)
                tel = extract_openai_telemetry(response)
                last_telemetry = tel
                resp_status = getattr(response, "status", "completed")
                calls = [
                    item for item in getattr(response, "output", []) if getattr(item, "type", None) == "function_call"
                ]
                trace_events.append(
                    (
                        _next(),
                        "openai_step",
                        {"step": step + 1, **tel, "tool_calls": [c.name for c in calls]},
                    )
                )
                if resp_status != "completed":
                    raise RuntimeError(f"OpenAI response did not complete: {resp_status}")
                if not calls:
                    final_text = str(response.output_text or "").strip()
                    status = "completed"
                    return final_text
                inputs.extend(response.output)
                for call in calls:
                    try:
                        args = json.loads(call.arguments or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    output = self.execute_tool(sandbox, self.store, call.name, args)
                    trace_events.append((_next(), "openai_tool", {"name": call.name, "args": args, "output": output}))
                    inputs.append({"type": "function_call_output", "call_id": call.call_id, "output": output})
            step_prompt = sandbox.operational_prompt("step_limit")
            if not step_prompt:
                final_text = step_limit_message("")
                status = "step_limit"
                return final_text
            inputs.append({"role": "user", "content": step_prompt})
            record_model_event(
                trace_events,
                _next,
                "model_request",
                {"model": self.agent_cfg.model, "input": inputs, "store": self.logging_cfg.openai_store},
            )
            try:
                response = client.responses.create(
                    model=self.agent_cfg.model, input=inputs, store=self.logging_cfg.openai_store
                )
            except (OpenAIError, OSError) as exc:
                logger.warning("OpenAI step-limit summary call failed (%s)", type(exc).__name__)
                summary = ""
            else:
                record_model_event(trace_events, _next, "model_response", response)
                summary = (
                    str(response.output_text or "").strip()
                    if getattr(response, "status", "completed") == "completed"
                    else ""
                )
            final_text = step_limit_message(summary)
            status = "step_limit"
            return final_text
        except Exception as exc:
            final_text = f"{type(exc).__name__}: {exc}"
            trace_events.append((_next(), "error", {"text": final_text}))
            raise
        finally:
            self._finalize_trace(
                sandbox.channel.name,
                trace_events,
                {
                    "system_prompt": sys_prompt,
                    "reasoning": self.agent_cfg.reasoning,
                    "steps": len(trace_events),
                    **last_telemetry,
                },
                final_text,
                status,
                started,
            )
