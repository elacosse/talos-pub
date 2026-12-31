"""Standalone FastAPI service for the Talos developer observability dashboard."""

from __future__ import annotations

import http.client
import json
import os
import time
import urllib.error
import urllib.request
from hmac import compare_digest
from pathlib import Path
from typing import Any

import uvicorn
from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .db import DatabaseUnavailableError, InvalidParameterError
from .memory_queries import (
    MemoryBudgets,
    MemoryFileNotFoundError,
    MemoryUnavailableError,
    get_memory_overview,
    read_memory_file,
)
from .queries import (
    DEFAULT_LIMIT,
    DEFAULT_STALE_RUNNING_SECONDS,
    get_overview,
    get_raw_trace_events,
    get_trace_detail,
    list_traces,
)

LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def _validate_allowed_login(allowed_login: str | None) -> bytes | None:
    if allowed_login is None or allowed_login == "":
        return None
    if allowed_login != allowed_login.strip() or not allowed_login.isascii():
        raise ValueError("TALOS_OBS_ALLOWED_LOGIN must be an exact ASCII Tailscale login")
    return allowed_login.encode("ascii")


def _parse_positive_int_env(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        val = int(raw)
    except ValueError as exc:
        raise ValueError(f"{name} must be a positive integer") from exc
    if val < 1:
        raise ValueError(f"{name} must be a positive integer")
    return val


def _validate_inference_url(inference_url: str | None) -> str | None:
    cleaned = (inference_url or "").strip().rstrip("/")
    if not cleaned:
        return None
    if not cleaned.startswith(("http://", "https://")):
        raise ValueError("TALOS_OBS_INFERENCE_URL must start with http:// or https://")
    return cleaned


def probe_inference_health(base_url: str, *, timeout: float = 1.5) -> dict[str, Any]:
    started = time.monotonic()
    try:
        with urllib.request.urlopen(f"{base_url}/health", timeout=timeout) as resp:
            latency_ms = round((time.monotonic() - started) * 1000.0, 1)
            status_code = int(getattr(resp, "status", 200))
            body = resp.read(16384).decode("utf-8", errors="replace")
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        return {"state": "error", "error": f"{type(exc).__name__}: {exc}"}
    result: dict[str, Any] = {"state": "ok", "status_code": status_code, "latency_ms": latency_ms}
    try:
        parsed = json.loads(body) if body.strip() else {}
    except json.JSONDecodeError:
        parsed = {}
    if isinstance(parsed, dict):
        for key in ("model", "model_ids", "warming", "backend", "memory"):
            if key in parsed:
                result[key] = parsed[key]
    return result


def create_app(
    db_path: Path | str,
    *,
    memory_dir: Path | str | None = None,
    allowed_login: str | None = None,
    budgets: MemoryBudgets | None = None,
    stale_running_seconds: int = DEFAULT_STALE_RUNNING_SECONDS,
    inference_url: str | None = None,
) -> FastAPI:
    expected_login = _validate_allowed_login(allowed_login)
    validated_inference_url = _validate_inference_url(inference_url)
    active_budgets = budgets or MemoryBudgets()
    assets_dir = Path(__file__).parent / "assets"

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Any:
        if expected_login is not None:
            supplied = request.headers.get("Tailscale-User-Login", "").encode("utf-8")
            if not compare_digest(supplied, expected_login):
                response: Any = JSONResponse({"error": "Forbidden"}, status_code=403)
            else:
                response = await call_next(request)
        else:
            response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "default-src 'self'; object-src 'none'; frame-ancestors 'none'"
        return response

    @app.get("/api/overview")
    async def api_overview(range: str = "24h") -> JSONResponse:
        inference = (
            await run_in_threadpool(probe_inference_health, validated_inference_url)
            if validated_inference_url is not None
            else None
        )
        try:
            data = await run_in_threadpool(
                get_overview,
                db_path,
                range_key=range,
                stale_running_seconds=stale_running_seconds,
                inference=inference,
            )
        except InvalidParameterError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except DatabaseUnavailableError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        return JSONResponse(data)

    @app.get("/api/traces")
    async def api_traces(
        range: str = "24h",
        channel: str | None = None,
        kind: str | None = None,
        status: str | None = None,
        backend: str | None = None,
        problems_only: bool = False,
        q: str | None = None,
        limit: int = DEFAULT_LIMIT,
    ) -> JSONResponse:
        try:
            data = await run_in_threadpool(
                list_traces,
                db_path,
                range_key=range,
                channel=channel,
                kind=kind,
                status=status,
                backend=backend,
                problems_only=problems_only,
                q=q,
                limit=limit,
            )
        except InvalidParameterError as exc:
            return JSONResponse({"error": str(exc)}, status_code=422)
        except DatabaseUnavailableError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        return JSONResponse(data)

    @app.get("/api/traces/{trace_id}")
    async def api_trace_detail(trace_id: str, include_raw: bool = True) -> JSONResponse:
        try:
            data = await run_in_threadpool(get_trace_detail, db_path, trace_id, include_raw=include_raw)
        except DatabaseUnavailableError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        if data is None:
            return JSONResponse({"error": f"Trace not found: {trace_id}"}, status_code=404)
        return JSONResponse(data)

    @app.get("/api/traces/{trace_id}/raw-events")
    async def api_raw_trace_events(trace_id: str) -> JSONResponse:
        try:
            data = await run_in_threadpool(get_raw_trace_events, db_path, trace_id)
        except DatabaseUnavailableError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        if data is None:
            return JSONResponse({"error": f"Trace not found: {trace_id}"}, status_code=404)
        return JSONResponse(data)

    @app.get("/api/memory")
    async def api_memory() -> JSONResponse:
        try:
            data = await run_in_threadpool(
                get_memory_overview,
                db_path,
                memory_dir=memory_dir,
                budgets=active_budgets,
            )
        except DatabaseUnavailableError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        return JSONResponse(data)

    @app.get("/api/memory/file")
    async def api_memory_file(
        scope: str,
        channel: str | None = None,
        topic: str | None = None,
    ) -> JSONResponse:
        try:
            data = await run_in_threadpool(
                read_memory_file,
                memory_dir,
                scope=scope,
                channel=channel,
                topic=topic,
            )
        except MemoryUnavailableError as exc:
            return JSONResponse({"error": str(exc)}, status_code=503)
        except InvalidParameterError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except MemoryFileNotFoundError as exc:
            return JSONResponse({"error": str(exc)}, status_code=404)
        return JSONResponse(data)

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(assets_dir / "index.html", media_type="text/html")

    @app.get("/app.js")
    def javascript() -> FileResponse:
        return FileResponse(assets_dir / "app.js", media_type="text/javascript")

    @app.get("/styles.css")
    def stylesheet() -> FileResponse:
        return FileResponse(assets_dir / "styles.css", media_type="text/css")

    return app


def main() -> None:
    """Start the standalone observability server from environment configuration."""
    db_path = os.environ.get("TALOS_OBS_DB_PATH", "talos.db").strip() or "talos.db"
    memory_dir = os.environ.get("TALOS_OBS_MEMORY_DIR", "").strip() or None
    host = os.environ.get("TALOS_OBS_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = _parse_positive_int_env("TALOS_OBS_PORT", 8769)
    allowed_login = os.environ.get("TALOS_OBS_ALLOWED_LOGIN")

    if host not in LOOPBACK_HOSTS and not (allowed_login or "").strip():
        raise ValueError("Refusing to bind non-loopback TALOS_OBS_HOST without TALOS_OBS_ALLOWED_LOGIN")

    budgets = MemoryBudgets(
        global_max_lines=_parse_positive_int_env("TALOS_OBS_GLOBAL_MAX_LINES", 100),
        global_max_chars=_parse_positive_int_env("TALOS_OBS_GLOBAL_MAX_CHARS", 4000),
        channel_max_lines=_parse_positive_int_env("TALOS_OBS_CHANNEL_MAX_LINES", 100),
        channel_max_chars=_parse_positive_int_env("TALOS_OBS_CHANNEL_MAX_CHARS", 4000),
    )
    stale_running_seconds = _parse_positive_int_env("TALOS_OBS_STALE_RUNNING_SECONDS", DEFAULT_STALE_RUNNING_SECONDS)
    inference_url = os.environ.get("TALOS_OBS_INFERENCE_URL")

    app = create_app(
        db_path,
        memory_dir=memory_dir,
        allowed_login=allowed_login,
        budgets=budgets,
        stale_running_seconds=stale_running_seconds,
        inference_url=inference_url,
    )
    uvicorn.run(app, host=host, port=port, access_log=False, server_header=False)
