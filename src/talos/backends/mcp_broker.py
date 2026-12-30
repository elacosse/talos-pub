"""A per-turn socket broker for an isolated agent's Talos tools."""

from __future__ import annotations

import contextvars
import json
import os
import socketserver
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

MAX_REQUEST = 2 * 1024 * 1024
TOOL_STEP_LIMIT = "Tool-step limit reached"
ToolContent = list[dict[str, str]]
ToolOutput = str | tuple[str | ToolContent, bool]


class _Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.connection.settimeout(10)
        try:
            raw = self.rfile.readline(MAX_REQUEST + 1)
            if len(raw) > MAX_REQUEST or not raw.endswith(b"\n"):
                raise ValueError("invalid request")
            request = json.loads(raw)
            self.connection.settimeout(180)
            result = cast(_Server, self.server).broker.dispatch(request)
        except (OSError, ValueError, TypeError):
            result = {"text": "Invalid tool request", "isError": True}
        try:
            self.wfile.write(json.dumps(result).encode() + b"\n")
        except OSError:
            pass


class _Server(socketserver.UnixStreamServer):
    # A single connection at a time bounds resource use and serializes tool calls.

    def __init__(self, path: Path, broker: ToolBroker) -> None:
        self.broker = broker
        super().__init__(str(path), _Handler)


class ToolBroker:
    """Expose only supplied tools and enforce a per-turn call budget."""

    def __init__(
        self,
        path: Path,
        tools: list[dict[str, Any]],
        execute: Callable[[str, dict[str, Any]], ToolOutput],
        *,
        max_steps: int,
        on_reject: Callable[[str, dict[str, Any] | None, str], None] | None = None,
    ) -> None:
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            raise ValueError("max_steps must be a positive integer")
        self.path = path
        self.tools = tools
        self._names = {tool["name"] for tool in tools}
        self._execute = execute
        self._remaining = max_steps
        self._on_reject = on_reject
        self._ctx = contextvars.copy_context()
        self._lock = threading.Lock()
        self._server: _Server | None = None
        self._thread: threading.Thread | None = None

    def _reject(self, name: str, args: dict[str, Any] | None, reason: str) -> dict[str, Any]:
        if self._on_reject is not None:
            self._ctx.run(self._on_reject, name, args, reason)
        return {"text": reason, "isError": True}

    def dispatch(self, request: object) -> dict[str, Any]:
        if not isinstance(request, dict):
            return self._reject("<invalid>", None, "Invalid tool request")
        if request.get("op") == "list":
            return {"tools": self.tools}
        name, args = request.get("name"), request.get("arguments")
        if (
            request.get("op") != "call"
            or not isinstance(name, str)
            or name not in self._names
            or not isinstance(args, dict)
        ):
            return self._reject(
                name if isinstance(name, str) else "<unknown>",
                cast(dict[str, Any], args) if isinstance(args, dict) else None,
                "Tool not available",
            )
        with self._lock:
            if self._remaining <= 0:
                return self._reject(name, cast(dict[str, Any], args), TOOL_STEP_LIMIT)
            self._remaining -= 1
        try:
            output = self._ctx.run(self._execute, name, cast(dict[str, Any], args))
            if isinstance(output, tuple):
                content, failed = output
                if isinstance(content, list):
                    return {"content": content, "isError": failed}
                return {"text": content, "isError": failed}
            return {"text": output, "isError": output.startswith("Error:")}
        except Exception:
            return self._reject(name, cast(dict[str, Any], args), "Tool execution failed")

    def __enter__(self) -> ToolBroker:
        self._server = _Server(self.path, self)
        os.chmod(self.path, 0o600)
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        assert self._server is not None and self._thread is not None
        self._server.shutdown()
        self._server.server_close()
        self._thread.join()
        self.path.unlink(missing_ok=True)
