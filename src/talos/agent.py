from __future__ import annotations

import copy
import hashlib
import logging
import re
import time
import uuid
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime
from functools import partial
from typing import Any
from zoneinfo import ZoneInfo

from openai import APIError, OpenAI

from .backends.openai import OpenAIBackend
from .backends.pi import PI_TOOL_FAILED_PREFIX, PiBackend
from .config import _VALID_BACKENDS, AgentConfig, LoggingConfig
from .conversation_store import ConversationStore
from .google_mcp.client import GoogleMCPClient
from .google_mcp.registry import GoogleMCPConfig
from .google_mcp.tools import build_google_mcp_tools, enabled_channel_services
from .improvements import IMPROVEMENTS_CHANNEL
from .memory.config import MemoryConfig
from .memory.prompt import build_memory_context
from .memory.store import MemoryStore
from .memory.tools import active_memory_tools
from .tool_executor import execute_tool
from .tool_schemas import HEALTH_TOOLS, IMPROVEMENTS_TOOLS, OPENAI_TOOLS, ZOTERO_TOOLS
from .tracing import mark_trace_outcome, trace_scope
from .vault import VaultSandbox

logger = logging.getLogger(__name__)
_MALFORMED_HEARTBEAT_RE = re.compile(r"</think>|\[SYSTEM(?![a-z])", re.IGNORECASE)
_TOOL_CALL_TEXT_RE = re.compile(r"\[\s*tool\s+calls?\s*:", re.IGNORECASE)
_HEARTBEAT_CHECK_IN_RE = re.compile(r"(?m)^\s*\[CHECK-IN\]\s*")


def build_system_prompt(sandbox: VaultSandbox) -> str:
    return sandbox.channel.system_prompt


def build_runtime_context(sandbox: VaultSandbox, now_str: str | None = None) -> str:
    current_time = now_str or datetime.now().astimezone().strftime("%A, %Y-%m-%d %H:%M %Z")
    sections = [
        f"# Channel: {sandbox.channel.title} ({sandbox.channel.name})",
        f"- Current Local Time: {current_time}",
    ]
    if sandbox.channel.zotero_group_id:
        sections.append(
            f"- Zotero Group Library ID: {sandbox.channel.zotero_group_id} "
            f"(https://www.zotero.org/groups/{sandbox.channel.zotero_group_id})"
        )
    skills = sandbox.load_skills()
    if skills:
        skill_blocks = "\n\n".join(f"### Skill: {s.name} ({s.path})\n{s.content}" for s in skills)
        sections.append(f"## Enabled Skills\n{skill_blocks}")
    sections.append(f"## Vault File Tree\n{sandbox.build_file_tree()}")
    return "\n\n".join(sections)


class AgentRunner:
    def __init__(
        self,
        agent_cfg: AgentConfig,
        store: ConversationStore,
        openai_client: Any | None = None,
        timezone: str | None = None,
        logging_cfg: LoggingConfig | None = None,
        memory_cfg: MemoryConfig | None = None,
        google_mcp_cfg: GoogleMCPConfig | None = None,
        google_mcp_client: GoogleMCPClient | None = None,
        authorized_user_id: int = 0,
    ) -> None:
        if agent_cfg.backend not in _VALID_BACKENDS:
            raise ValueError(f"Unsupported agent backend: '{agent_cfg.backend}'")
        self.agent_cfg = agent_cfg
        self.store = store
        self._openai_client = openai_client
        self.timezone = timezone
        self.logging_cfg = logging_cfg or LoggingConfig()
        self.memory_cfg = memory_cfg or MemoryConfig()
        self.google_mcp_cfg = google_mcp_cfg or GoogleMCPConfig()
        self._google_mcp_client = google_mcp_client
        self.authorized_user_id = authorized_user_id
        self._pruned = False

    def _maybe_prune_traces(self) -> None:
        if self._pruned or self.logging_cfg.trace_retention_days <= 0:
            return
        self._pruned = True
        sess_dir = self.logging_cfg.resolve_pi_session_dir(self.store.db_path)
        self.store.prune_traces(self.logging_cfg.trace_retention_days, session_dir=sess_dir)

    def _run_traced(
        self,
        sandbox: VaultSandbox,
        kind: str,
        prompt_payload: dict[str, Any],
        fn: Callable[[], str | None],
        *,
        trace_id_out: list[str] | None = None,
    ) -> str | None:
        self._maybe_prune_traces()
        trace_id = uuid.uuid4().hex[:16]
        if trace_id_out is not None:
            trace_id_out.append(trace_id)
        started = time.monotonic()
        self.store.start_trace(trace_id, sandbox.channel.name, kind, self.agent_cfg.backend, self.agent_cfg.model)
        with trace_scope(
            trace_id,
            openai_store=self.logging_cfg.openai_store,
        ) as state:
            assert state is not None
            self.store.log_trace_events(trace_id, [(state.next_seq(), "user_prompt", prompt_payload)])
            try:
                result = fn()
                self.store.log_trace_events(trace_id, [(state.next_seq(), "final_reply", {"text": result or ""})])
                return result
            except Exception as exc:
                mark_trace_outcome("error", f"{type(exc).__name__}: {exc}")
                raise
            finally:
                self.store.finish_trace(
                    trace_id,
                    state.status,
                    time.monotonic() - started,
                    error_summary=state.error_summary,
                    session_path=state.session_path,
                )

    def _for_channel(self, sandbox: VaultSandbox) -> AgentRunner:
        backend = sandbox.channel.agent_backend or self.agent_cfg.backend
        model = self.agent_cfg.model if sandbox.channel.agent_model is None else sandbox.channel.agent_model
        reasoning = (
            sandbox.channel.agent_reasoning if sandbox.channel.agent_reasoning is not None else self.agent_cfg.reasoning
        )
        if (
            backend == self.agent_cfg.backend
            and model == self.agent_cfg.model
            and reasoning == self.agent_cfg.reasoning
        ):
            return self
        return AgentRunner(
            replace(self.agent_cfg, backend=backend, model=model, reasoning=reasoning),
            self.store,
            self._openai_client,
            self.timezone,
            self.logging_cfg,
            self.memory_cfg,
            self.google_mcp_cfg,
            self._google_mcp_client,
            self.authorized_user_id,
        )

    def _runtime_context(self, sandbox: VaultSandbox) -> str:
        now = datetime.now(ZoneInfo(self.timezone)) if self.timezone else datetime.now().astimezone()
        context = build_runtime_context(sandbox, now.strftime("%A, %Y-%m-%d %H:%M %Z"))
        if self.memory_cfg.enabled:
            context += "\n\n" + build_memory_context(
                MemoryStore(sandbox.root, self.memory_cfg.storage.dir),
                self.memory_cfg,
                sandbox.channel.name,
            )
        if sandbox.channel.name == "health-food-sport":
            from .health.overview import health_overview

            zone = ZoneInfo(self.timezone) if self.timezone else datetime.now().astimezone().tzinfo
            assert zone is not None
            context += "\n\n" + health_overview(self.store.db_path, zone)
        return context

    def _get_openai_client(self) -> Any:
        if self._openai_client is not None:
            return self._openai_client
        api_key = self.agent_cfg.resolve_api_key()
        if api_key is not None:
            return OpenAI(base_url=self.agent_cfg.base_url, api_key=api_key)
        return OpenAI(base_url=self.agent_cfg.base_url)

    def run_turn(
        self,
        sandbox: VaultSandbox,
        user_message: str,
        max_steps: int | None = None,
        attachments: list[str] | None = None,
        trace_id_out: list[str] | None = None,
    ) -> str:
        runner = self._for_channel(sandbox)
        if runner is not self:
            return runner.run_turn(
                sandbox, user_message, max_steps=max_steps, attachments=attachments, trace_id_out=trace_id_out
            )
        channel_name = sandbox.channel.name

        def _execute() -> str:
            history, history_attachments = self.store.recent_messages_with_attachments(
                channel_name, limit=sandbox.channel.history_messages
            )
            message_id = self.store.add_message(channel_name, "user", user_message)
            current_attachments = []
            for path in attachments or []:
                try:
                    data = self._read_image(sandbox, path)
                    current_attachments.append((path, hashlib.sha256(data).hexdigest()))
                except (OSError, ValueError, PermissionError):
                    current_attachments.append((path, ""))
            self.store.add_attachments(message_id, current_attachments)
            sys_prompt = build_system_prompt(sandbox)

            if self.agent_cfg.backend in ("openai", "openai-compat"):
                try:
                    reply = self._run_openai(
                        sandbox,
                        sys_prompt,
                        history,
                        user_message,
                        max_steps=sandbox.channel.max_tool_steps if max_steps is None else max_steps,
                        image_history=history_attachments,
                        current_images=current_attachments,
                    )
                except APIError:
                    if not current_attachments and not any(history_attachments):
                        raise
                    reply = "The model request failed while processing this conversation. Earlier tool actions may have completed; please check before retrying."
            else:
                reply = self._run_pi(
                    sandbox, sys_prompt, history, history_attachments, user_message, current_attachments, max_steps
                )

            if _TOOL_CALL_TEXT_RE.search(reply):
                logger.warning("Suppressed tool-call text in channel %s", channel_name)
                mark_trace_outcome("error", "Model returned tool-call text")
                reply = "The request could not be completed. Earlier actions may have completed; check before retrying."
            self.store.add_message(channel_name, "assistant", reply)
            return reply

        result = self._run_traced(
            sandbox,
            "turn",
            {"text": user_message, "attachments": attachments or []},
            _execute,
            trace_id_out=trace_id_out,
        )
        assert result is not None
        return result

    def _run_pi(
        self,
        sandbox: VaultSandbox,
        sys_prompt: str,
        history: list[dict[str, str]],
        image_history: list[list[tuple[str, str]]],
        user_message: str,
        current_images: list[tuple[str, str]],
        max_steps: int | None,
    ) -> str:
        if not self.agent_cfg.base_url or not self.agent_cfg.model:
            reply = "Pi configuration is invalid. Set the local model and endpoint before running Pi."
            mark_trace_outcome("error", reply)
            return reply
        backend = PiBackend(
            self.agent_cfg,
            self.store,
            self._channel_active_tools,
            self._read_image,
            self._runtime_context,
            self._tool_executor(sandbox),
            logging_cfg=self.logging_cfg,
        )
        return backend.run(sandbox, sys_prompt, history, image_history, user_message, current_images, max_steps)

    @staticmethod
    def _read_image(sandbox: VaultSandbox, path: str) -> bytes:
        root = (sandbox.root / sandbox.vault_cfg.attachments_dir).resolve()
        candidate = sandbox.resolve_path(path)
        if not root.is_relative_to(sandbox.root) or not candidate.is_relative_to(root):
            raise PermissionError("Image outside attachment directory")
        with candidate.open("rb") as file:
            data = file.read(10 * 1024 * 1024 + 1)
        if len(data) > 10 * 1024 * 1024 or not data.startswith(b"\xff\xd8\xff"):
            raise ValueError("Invalid or oversized JPEG")
        return data

    def run_heartbeat(self, sandbox: VaultSandbox, heartbeat_prompt: str, max_steps: int | None = None) -> str | None:
        runner = self._for_channel(sandbox)
        if runner is not self:
            return runner.run_heartbeat(sandbox, heartbeat_prompt, max_steps=max_steps)
        channel_name = sandbox.channel.name

        def _execute() -> str | None:
            history = self.store.get_recent_messages(channel_name, limit=sandbox.channel.history_messages)
            sys_prompt = build_system_prompt(sandbox)
            if self.agent_cfg.backend in ("openai", "openai-compat"):
                reply = self._run_openai(
                    sandbox, sys_prompt, history, heartbeat_prompt, max_steps=6 if max_steps is None else max_steps
                )
            else:
                reply = self._run_pi(
                    sandbox,
                    sys_prompt,
                    history,
                    [[] for _ in history],
                    heartbeat_prompt,
                    [],
                    6 if max_steps is None else max_steps,
                )

            def _reject_heartbeat(reason: str = "Malformed heartbeat response") -> None:
                logger.warning("Suppressed heartbeat in channel %s: %s", channel_name, reason)
                mark_trace_outcome("error", reason)

            cleaned = reply.strip()
            if cleaned.startswith(PI_TOOL_FAILED_PREFIX):
                _reject_heartbeat("Heartbeat tool failure")
                return None
            if _MALFORMED_HEARTBEAT_RE.search(cleaned) or _TOOL_CALL_TEXT_RE.search(cleaned):
                _reject_heartbeat()
                return None
            if not cleaned:
                return None
            if cleaned.splitlines()[-1].strip() == "[SILENT]":
                return None
            matches = list(_HEARTBEAT_CHECK_IN_RE.finditer(cleaned))
            if matches:
                cleaned = cleaned[matches[-1].end() :].strip()
                if not cleaned or "[SILENT]" in cleaned:
                    _reject_heartbeat()
                    return None
            elif "[SILENT]" in cleaned or "[CHECK-IN]" in cleaned:
                _reject_heartbeat()
                return None
            self.store.add_message(channel_name, "assistant", cleaned)
            return cleaned

        return self._run_traced(sandbox, "heartbeat", {"text": heartbeat_prompt}, _execute)

    @staticmethod
    def _active_tools(sandbox: VaultSandbox) -> list[dict[str, Any]]:
        active_tools = copy.deepcopy(OPENAI_TOOLS + ZOTERO_TOOLS if sandbox.channel.zotero_group_id else OPENAI_TOOLS)
        if sandbox.channel.name == "health-food-sport":
            active_tools.extend(copy.deepcopy(HEALTH_TOOLS))
        if sandbox.channel.name == IMPROVEMENTS_CHANNEL:
            active_tools.extend(copy.deepcopy(IMPROVEMENTS_TOOLS))
        tool_text = sandbox.operational_config().get("tools", {})
        if not isinstance(tool_text, dict):
            raise ValueError("Operational tool descriptions must be a mapping")
        for tool in active_tools:
            function = tool["function"]
            description = tool_text.get(function["name"], {})
            if not isinstance(description, dict):
                raise ValueError("Operational tool description must be a mapping")
            if description.get("description"):
                function["description"] = str(description["description"])
            for name, text in description.get("parameters", {}).items():
                if name in function["parameters"]["properties"]:
                    function["parameters"]["properties"][name]["description"] = str(text)
        return active_tools

    def google_mcp_client(self) -> GoogleMCPClient:
        if self._google_mcp_client is None:
            self._google_mcp_client = GoogleMCPClient(self.google_mcp_cfg)
        return self._google_mcp_client

    def _channel_active_tools(self, sandbox: VaultSandbox) -> list[dict[str, Any]]:
        tools = self._active_tools(sandbox)
        if self.memory_cfg.live_tools_active:
            tools = list(tools) + active_memory_tools(self.memory_cfg.policy_for(sandbox.channel.name))
        if enabled_channel_services(self.google_mcp_cfg, sandbox.channel.google_mcp):
            tools = list(tools) + build_google_mcp_tools(
                self.google_mcp_cfg, sandbox.channel.google_mcp, self.google_mcp_client()
            )
        return tools

    def _tool_executor(self, sandbox: VaultSandbox) -> Callable[..., str]:
        kwargs: dict[str, Any] = {}
        if sandbox.channel.name == "health-food-sport" and self.timezone:
            kwargs["timezone_name"] = self.timezone
        if self.memory_cfg.enabled:
            kwargs["memory_cfg"] = self.memory_cfg
        if enabled_channel_services(self.google_mcp_cfg, sandbox.channel.google_mcp):
            kwargs["google_mcp_cfg"] = self.google_mcp_cfg
            kwargs["google_mcp_client"] = self.google_mcp_client()
            kwargs["authorized_user_id"] = self.authorized_user_id
        return partial(execute_tool, **kwargs) if kwargs else execute_tool

    def _run_openai(
        self,
        sandbox: VaultSandbox,
        sys_prompt: str,
        history: list[dict[str, str]],
        user_message: str,
        max_steps: int,
        image_history: list[list[tuple[str, str]]] | None = None,
        current_images: list[tuple[str, str]] | None = None,
    ) -> str:
        backend = OpenAIBackend(
            self.agent_cfg,
            self.store,
            self._get_openai_client,
            self._channel_active_tools,
            self._read_image,
            self._runtime_context,
            self._tool_executor(sandbox),
            logging_cfg=self.logging_cfg,
        )
        return backend.run(sandbox, sys_prompt, history, user_message, max_steps, image_history, current_images)
