"""Pi backend: compose a turn, expose channel tools, and interpret Pi events."""

from __future__ import annotations

import base64
import json
import logging
import re
import sqlite3
import subprocess
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..config import AgentConfig, LoggingConfig
from ..conversation_store import ConversationStore
from ..papers.pipeline import prepare_paper_turn
from ..papers.publish import publish_paper_review
from ..papers.session import PaperSession
from ..papers.tools import PAPER_TOOLS
from ..photo_tools import PHOTO_UNAVAILABLE_ERROR, VIEW_PHOTO_TOOL, prepare_broker_photos, view_photo
from ..tool_schemas import mcp_tools
from ..tracing import current_trace, current_trace_id, mark_trace_outcome, seq_counter
from ..vault import VaultSandbox
from .mcp_broker import TOOL_STEP_LIMIT

logger = logging.getLogger(__name__)
PI_TOOL_FAILED_PREFIX = "A Pi tool failed; the request may be incomplete. Check before retrying."
PI_UNPARSED_TOOL_CALL_ERROR = (
    "Pi emitted an unparsed tool call instead of a reply. Earlier actions may have completed; check before retrying."
)
PI_UNPARSED_RETRY_NOTE = (
    "\n\nYour previous attempt emitted raw `<tool_call>` XML for an unoffered tool name. "
    "Call tools only with the exact offered tool names."
)
_UNPARSED_TOOL_CALL_RE = re.compile(r"<tool_call>\s*<function=")


def _failure_reason(message: dict[str, Any]) -> str:
    """Classify model failures without exposing prompts or provider error text."""
    reason = message.get("stopReason")
    error = str(message.get("errorMessage", "")).lower()
    if reason == "length":
        return "Pi reached the model output limit."
    if "context" in error and ("limit" in error or "length" in error or "exceed" in error):
        return "Pi reached the model context limit."
    if "image" in error and ("limit" in error or "too many" in error or "maximum" in error):
        return "Pi reached the model image limit."
    if "image" in error and ("failed to load" in error or "decode" in error):
        return "Pi could not load the attached image."
    if "timeout" in error or "timed out" in error:
        return "Pi's model request timed out."
    return "Pi failed to complete the request."


def _parse_pi_events(stdout: str) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            parsed = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            events.append(parsed)
    return events


def _timeout_evidence(events: list[dict[str, Any]]) -> tuple[str, dict[str, int]]:
    """Describe bounded tool outcomes without including arguments or results."""
    calls: dict[str, tuple[str, str]] = {}
    truncations = 0
    for event in events:
        if event.get("type") == "message_end":
            message = event.get("message")
            if isinstance(message, dict) and message.get("stopReason") == "length":
                truncations += 1
        if event.get("type") not in ("tool_execution_start", "tool_execution_end"):
            continue
        ident, name = event.get("toolCallId"), event.get("toolName")
        if not isinstance(ident, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,80}", ident):
            continue
        safe_names = {"edit_file", "write_file", "append_file", "delete_file", "save_improvement_bundle"}
        if name not in safe_names:
            name = "tool"
        if event["type"] == "tool_execution_start" or not isinstance(event.get("isError"), bool):
            state = "unresolved"
        else:
            state = "failed" if event["isError"] else "completed"
        calls[ident] = (name, state)
    lines = [f"{name} #{index}: {state}" for index, (name, state) in enumerate(list(calls.values())[:6], 1)]
    if len(calls) > 6:
        lines.append(f"{len(calls) - 6} additional tool calls omitted")
    return "; ".join(lines), {"tool_calls": len(calls), "output_limit_events": truncations}


def _collect_pi_trace_events(
    events: list[dict[str, Any]],
    stderr_text: str,
) -> tuple[list[tuple[int, str, Any]], str]:
    """Convert Pi JSONL events and stderr into (seq, kind, payload) tuples and optional session_id."""
    collected: list[tuple[int, str, Any]] = []
    _next = seq_counter()

    session_id = ""
    for event in events:
        etype = event.get("type")
        if etype == "session" and isinstance(event.get("id"), str):
            session_id = event["id"]
            collected.append((_next(), "pi_session", {"id": session_id}))
        elif etype == "message_end":
            msg = event.get("message")
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                content = msg.get("content")
                parts = content if isinstance(content, list) else []
                thinking = [p.get("thinking", "") for p in parts if isinstance(p, dict) and p.get("type") == "thinking"]
                tool_calls = [
                    {"id": p.get("id"), "name": p.get("name"), "arguments": p.get("arguments")}
                    for p in parts
                    if isinstance(p, dict) and p.get("type") == "toolCall"
                ]
                text = "\n".join(
                    p.get("text", "") for p in parts if isinstance(p, dict) and p.get("type") == "text"
                ).strip()
                payload: dict[str, Any] = {
                    "stopReason": msg.get("stopReason"),
                    "errorMessage": msg.get("errorMessage"),
                    "usage": msg.get("usage"),
                }
                if thinking:
                    payload["thinking"] = "\n".join(t for t in thinking if t)
                if tool_calls:
                    payload["toolCalls"] = tool_calls
                if text:
                    payload["text"] = text
                collected.append((_next(), "pi_message_end", payload))
        elif etype in ("tool_execution_start", "tool_execution_end"):
            collected.append(
                (
                    _next(),
                    f"pi_{etype}",
                    {k: event.get(k) for k in ("toolCallId", "toolName", "args", "result", "isError") if k in event},
                )
            )
    if stderr_text.strip():
        collected.append((_next(), "stderr", {"text": stderr_text.strip()}))
    return collected, session_id


def _find_session_file(session_dir: Path | None, session_id: str) -> str:
    if session_dir is None or not session_id or not session_dir.is_dir():
        return ""
    matches = sorted(session_dir.glob(f"*{session_id}*.jsonl"))
    return str(matches[-1]) if matches else ""


def _decode_stream(stream: str | bytes | None) -> str:
    if isinstance(stream, str):
        return stream
    return stream.decode("utf-8", errors="replace") if stream else ""


def _raw_bytes(value: str | bytes | None) -> bytes:
    return value.encode("utf-8") if isinstance(value, str) else (value or b"")


def _extract_assistant_text(content: Any) -> str:
    return "\n".join(
        part.get("text", "") for part in content if isinstance(part, dict) and part.get("type") == "text"
    ).strip()


@dataclass(frozen=True, slots=True)
class _PreparedPiTurn:
    prompt: str
    user_message: str
    available: dict[str, str]
    tools: list[dict[str, Any]]
    paper: PaperSession | None
    paper_job_id: str | None
    frontier_analyzed: bool


@dataclass(frozen=True, slots=True)
class _BlockedTurn:
    reply: str


@dataclass(slots=True)
class _ToolStats:
    calls: int = 0
    failures: int = 0


@dataclass(slots=True)
class _PiRunResult:
    trace_status: str = "error"
    trace_output: str = ""
    parsed_events: list[dict[str, Any]] = field(default_factory=list)
    rejected_events: list[tuple[int, str, Any]] = field(default_factory=list)
    stdout_text: str = ""
    stderr_text: str = ""
    decode_error: dict[str, Any] | None = None
    timeout_counts: dict[str, int] | None = None


class PiBackend:
    def __init__(
        self,
        config: AgentConfig,
        store: ConversationStore,
        active_tools: Callable[[VaultSandbox], list[dict[str, Any]]],
        read_image: Callable[[VaultSandbox, str], bytes],
        runtime_context: Callable[[VaultSandbox], str],
        execute_tool: Callable[..., str],
        logging_cfg: LoggingConfig | None = None,
    ) -> None:
        self.agent_cfg = config
        self.store = store
        self._active_tools = active_tools
        self._read_image = read_image
        self.build_runtime_context = runtime_context
        self.execute_tool = execute_tool
        self.logging_cfg = logging_cfg or LoggingConfig()

    def _prepare_turn(
        self,
        sandbox: VaultSandbox,
        history: list[dict[str, str]],
        image_history: list[list[tuple[str, str]]],
        user_message: str,
        current_images: list[tuple[str, str]],
    ) -> _PreparedPiTurn | _BlockedTurn:
        prepared = prepare_broker_photos(
            sandbox, history, image_history, user_message, current_images, self._read_image
        )
        if prepared is None:
            mark_trace_outcome("error", PHOTO_UNAVAILABLE_ERROR)
            return _BlockedTurn(PHOTO_UNAVAILABLE_ERROR)
        available, recent, user_message = prepared
        history_block = "\n".join(f"[{item['role']}]: {item['content']}" for item in recent)
        prompt = f"{self.build_runtime_context(sandbox)}\n\n## Recent Conversation\n{history_block}\n\n## User Message\n{user_message}"
        if current_images:
            prompt += "\nUse the view_photo tool to inspect every attached photo before responding."
        paper_turn = prepare_paper_turn(sandbox, self.store, user_message)
        if paper_turn.blocked_reply is not None:
            mark_trace_outcome("blocked", paper_turn.blocked_reply)
            return _BlockedTurn(paper_turn.blocked_reply)
        prompt += paper_turn.prompt_suffix
        paper = (
            PaperSession(sandbox, self.store)
            if sandbox.channel.zotero_group_id and not sandbox.channel.paper_analysis_model
            else None
        )
        tools = mcp_tools(self._active_tools(sandbox), exclude=paper_turn.excluded_tools)
        if paper is not None:
            tools.extend(PAPER_TOOLS)
        if available:
            tools.append(dict(VIEW_PHOTO_TOOL))
        return _PreparedPiTurn(
            prompt=prompt,
            user_message=user_message,
            available=available,
            tools=tools,
            paper=paper,
            paper_job_id=paper_turn.job_id,
            frontier_analyzed=paper_turn.frontier_analyzed,
        )

    def _build_tool_executor(
        self,
        sandbox: VaultSandbox,
        available: dict[str, str],
        paper: PaperSession | None,
    ) -> tuple[Callable[[str, dict[str, Any]], Any], set[str], _ToolStats]:
        viewed: set[str] = set()
        stats = _ToolStats()
        paper_names = {tool["name"] for tool in PAPER_TOOLS}

        def execute(name: str, args: dict[str, Any]) -> Any:
            stats.calls += 1
            t0 = time.monotonic()
            try:
                if name == "view_photo":
                    result = view_photo(sandbox, args, available, viewed, self._read_image)
                    self.store.log_tool_call(
                        sandbox.channel.name,
                        name,
                        json.dumps(args, ensure_ascii=False),
                        json.dumps(result, ensure_ascii=False, default=str),
                        is_error=bool(isinstance(result, tuple) and result[1]),
                        duration_ms=(time.monotonic() - t0) * 1000.0,
                    )
                elif paper is not None and name in paper_names:
                    result = paper.execute(name, args)
                else:
                    status: list[bool] = []
                    text = self.execute_tool(sandbox, self.store, name, args, status_out=status)
                    result = text, status[0]
            except Exception:
                stats.failures += 1
                raise
            if isinstance(result, tuple) and result[1]:
                stats.failures += 1
            return result

        return execute, viewed, stats

    def _finalize_response(
        self,
        sandbox: VaultSandbox,
        turn: _PreparedPiTurn,
        run_result: _PiRunResult,
        *,
        current_images: list[tuple[str, str]],
        viewed: set[str],
    ) -> tuple[str, str]:
        try:
            if run_result.stdout_text.strip() and not run_result.parsed_events:
                raise ValueError("Invalid Pi JSONL output")
            messages: list[dict[str, Any]] = [
                msg
                for event in run_result.parsed_events
                if event.get("type") == "message_end"
                and isinstance((msg := event.get("message")), dict)
                and msg.get("role") == "assistant"
            ]
            if not messages or messages[-1].get("stopReason") != "stop":
                last = messages[-1] if messages else {}
                reason = _failure_reason(last) if messages else "Pi failed to complete the request."
                detail = str(last.get("errorMessage", "")).replace("\n", " ")[:200]
                logger.warning(
                    "Pi turn failed: %s (stopReason=%s, error=%s)",
                    reason,
                    last.get("stopReason"),
                    detail or "<none>",
                )
                if (
                    messages
                    and messages[-1].get("stopReason") == "length"
                    and all(path in viewed for path, _ in current_images)
                ):
                    content = messages[-1].get("content", [])
                    partial = _extract_assistant_text(content) if isinstance(content, list) else ""
                    if partial:
                        return (
                            "error",
                            reason
                            + " The following response is incomplete. Earlier actions may have completed; check before retrying.\n\n"
                            + partial,
                        )
                return ("error", reason + " Earlier actions may have completed; check before retrying.")
            response = _extract_assistant_text(messages[-1].get("content", []))
            if not response:
                return ("error", "Pi returned an empty response. Earlier actions may have completed.")
            if _UNPARSED_TOOL_CALL_RE.search(response):
                return ("error", PI_UNPARSED_TOOL_CALL_ERROR)
            if any(path not in viewed for path, _ in current_images):
                return (
                    "error",
                    "The photo could not be inspected. Earlier actions may have completed; check before retrying.",
                )
            tool_events = [event for event in run_result.parsed_events if event.get("type") == "tool_execution_end"]
            tool_failed = bool(tool_events and tool_events[-1].get("isError"))
            if (
                turn.paper_job_id is not None
                and not turn.frontier_analyzed
                and not tool_failed
                and not response.startswith("[SILENT]")
            ):
                pub_status = publish_paper_review(sandbox, self.store, turn.paper_job_id, response)
                response = f"{response}\n\n{pub_status}"
            if tool_failed:
                logger.warning("Pi tool failed in channel %s", sandbox.channel.name)
                response = f"{PI_TOOL_FAILED_PREFIX}\n\n{response}"
            if (
                turn.paper is not None
                and not turn.frontier_analyzed
                and not response.startswith("[SILENT]")
                and (turn.paper_job_id is not None or bool(turn.paper.papers) or ".pdf" in turn.user_message.lower())
            ):
                response = (
                    "Provisional: complete visual PDF coverage has not been verified."
                    + turn.paper.coverage()
                    + "\n\n"
                    + response
                )
            return ("error" if tool_failed else "completed", response)
        except (ValueError, TypeError, AttributeError):
            return ("error", "Pi returned an invalid response. Earlier actions may have completed.")

    def _record_turn_telemetry(
        self,
        sandbox: VaultSandbox,
        turn: _PreparedPiTurn,
        run_result: _PiRunResult,
        stats: _ToolStats,
        *,
        trace_id: str | None,
        resolved_session_dir: Path | None,
        sys_prompt: str,
        step_limit: int,
        elapsed: float,
    ) -> None:
        trace_events, session_id = _collect_pi_trace_events(run_result.parsed_events, run_result.stderr_text)
        trace_events.extend(run_result.rejected_events)
        next_seq = seq_counter()
        if run_result.timeout_counts is not None:
            trace_events.append(
                (next_seq(), "pi_timeout_diagnostics", {**run_result.timeout_counts, "elapsed_seconds": elapsed})
            )
        if run_result.decode_error is not None:
            kind = "pi_timeout_output" if run_result.decode_error.get("kind") == "timeout_output" else "pi_decode_error"
            trace_events.append((next_seq(), kind, run_result.decode_error))
        trace_events.append((next_seq(), "pi_stdout", {"text": run_result.stdout_text}))
        trace_events.extend((next_seq(), "pi_raw_event", event) for event in run_result.parsed_events)
        session_path = _find_session_file(resolved_session_dir, session_id)
        if trace_id is not None:
            self.store.log_trace_events(trace_id, trace_events)
            mark_trace_outcome(
                run_result.trace_status,
                error_summary=run_result.trace_output if run_result.trace_status != "completed" else "",
                session_path=session_path,
            )
        try:
            self.store.log_model_call(
                sandbox.channel.name,
                "pi",
                self.agent_cfg.model,
                "pi_turn",
                {
                    "prompt": turn.prompt,
                    "system_prompt": sys_prompt,
                    "reasoning": self.agent_cfg.reasoning,
                    "max_steps": step_limit,
                    "tool_calls": stats.calls,
                    "tool_failures": stats.failures,
                    "session_path": session_path,
                },
                run_result.trace_output,
                run_result.trace_status,
                elapsed,
                trace_id=trace_id,
            )
        except sqlite3.Error:
            logger.warning("Could not record Pi model call trace")

    def run(
        self,
        sandbox: VaultSandbox,
        sys_prompt: str,
        history: list[dict[str, str]],
        image_history: list[list[tuple[str, str]]],
        user_message: str,
        current_images: list[tuple[str, str]],
        max_steps: int | None,
    ) -> str:
        from .pi_local import run_pi

        turn = self._prepare_turn(sandbox, history, image_history, user_message, current_images)
        if isinstance(turn, _BlockedTurn):
            return turn.reply
        execute, viewed, stats = self._build_tool_executor(sandbox, turn.available, turn.paper)

        trace_id = current_trace_id()
        resolved_session_dir = self.logging_cfg.resolve_pi_session_dir(self.store.db_path)
        run_result = _PiRunResult()

        def on_reject(name: str, args: dict[str, Any] | None, reason: str) -> None:
            state = current_trace()
            seq = state.next_seq() if state is not None else len(run_result.rejected_events) + 1
            run_result.rejected_events.append((seq, "tool_rejected", {"name": name, "args": args, "reason": reason}))
            self.store.log_tool_call(
                sandbox.channel.name,
                name,
                json.dumps(args or {}, ensure_ascii=False),
                reason,
                is_error=True,
            )

        started = time.monotonic()
        step_limit = sandbox.channel.max_tool_steps if max_steps is None else max_steps
        attempt_sys_prompt = sys_prompt
        retried_unparsed = False
        try:
            while True:
                try:
                    context_window, max_output_tokens, timeout_seconds = sandbox.channel.effective_pi_limits()
                    proc = run_pi(
                        sandbox.root,
                        turn.prompt,
                        turn.tools,
                        execute,
                        max_steps=step_limit,
                        base_url=self.agent_cfg.base_url or "",
                        model=self.agent_cfg.model,
                        api_key=self.agent_cfg.resolve_api_key() or "local",
                        system_prompt=attempt_sys_prompt,
                        timeout_seconds=timeout_seconds,
                        max_output_tokens=max_output_tokens,
                        context_window=context_window,
                        reasoning=self.agent_cfg.reasoning,
                        session_dir=resolved_session_dir,
                        on_reject=on_reject,
                    )
                except FileNotFoundError:
                    run_result.trace_output = "Pi is not installed or is unavailable."
                    return run_result.trace_output
                except subprocess.TimeoutExpired as exc:
                    run_result.stdout_text = _decode_stream(exc.stdout)
                    run_result.stderr_text = _decode_stream(exc.stderr)
                    if isinstance(exc.stdout, bytes) or isinstance(exc.stderr, bytes):
                        run_result.decode_error = {
                            "kind": "timeout_output",
                            "stdout_base64": base64.b64encode(_raw_bytes(exc.stdout)).decode("ascii"),
                            "stderr_base64": base64.b64encode(_raw_bytes(exc.stderr)).decode("ascii"),
                        }
                    run_result.parsed_events = _parse_pi_events(run_result.stdout_text)
                    evidence, run_result.timeout_counts = _timeout_evidence(run_result.parsed_events)
                    run_result.trace_output = "Pi timed out. Earlier actions may have completed; check before retrying."
                    if evidence:
                        run_result.trace_output += " Tool activity: " + evidence
                    return run_result.trace_output
                except ValueError:
                    run_result.trace_output = (
                        "Pi configuration is invalid. Check the model, endpoint, and tool-step limit."
                    )
                    return run_result.trace_output
                try:
                    run_result.stdout_text = (
                        proc.stdout.decode("utf-8") if isinstance(proc.stdout, bytes) else proc.stdout
                    )
                    run_result.stderr_text = (
                        proc.stderr.decode("utf-8") if isinstance(proc.stderr, bytes) else (proc.stderr or "")
                    )
                except UnicodeDecodeError as exc:
                    run_result.decode_error = {
                        "encoding": exc.encoding,
                        "position": exc.start,
                        "reason": exc.reason,
                        "stdout_base64": base64.b64encode(_raw_bytes(proc.stdout)).decode("ascii"),
                        "stderr_base64": base64.b64encode(_raw_bytes(proc.stderr)).decode("ascii"),
                    }
                    run_result.trace_output = (
                        "Pi returned invalid UTF-8 output. Earlier actions may have completed; check before retrying."
                    )
                    return run_result.trace_output
                run_result.parsed_events = _parse_pi_events(run_result.stdout_text)
                if any(
                    (event["name"], event["reason"]) == ("zotero_save_note", TOOL_STEP_LIMIT)
                    for _, _, event in run_result.rejected_events
                ):
                    run_result.trace_output = "The Zotero note save did not run because Pi reached the tool step limit."
                    return run_result.trace_output
                if proc.returncode:
                    reason = _failure_reason({"errorMessage": run_result.stderr_text})
                    logger.warning("Pi process failed: %s", reason)
                    run_result.trace_output = reason + " Earlier actions may have completed; check before retrying."
                    return run_result.trace_output
                run_result.trace_status, run_result.trace_output = self._finalize_response(
                    sandbox,
                    turn,
                    run_result,
                    current_images=current_images,
                    viewed=viewed,
                )
                if not retried_unparsed and stats.calls == 0 and run_result.trace_output == PI_UNPARSED_TOOL_CALL_ERROR:
                    retried_unparsed = True
                    attempt_sys_prompt = sys_prompt + PI_UNPARSED_RETRY_NOTE
                    logger.warning("Pi emitted unparsed tool call before any tool ran; retrying once")
                    continue
                return run_result.trace_output
        finally:
            self._record_turn_telemetry(
                sandbox,
                turn,
                run_result,
                stats,
                trace_id=trace_id,
                resolved_session_dir=resolved_session_dir,
                sys_prompt=sys_prompt,
                step_limit=step_limit,
                elapsed=time.monotonic() - started,
            )
