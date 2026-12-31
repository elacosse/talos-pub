"""Private, read-only dashboard service for a loopback TLS proxy."""

from __future__ import annotations

import os
import sqlite3
from datetime import UTC, datetime, tzinfo
from hmac import compare_digest
from pathlib import Path
from zoneinfo import ZoneInfo

from fastapi import FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse
from starlette.concurrency import run_in_threadpool

from .dashboard_data import dashboard_data


def create_dashboard(db_path: Path | str, zone: tzinfo, allowed_login: str) -> FastAPI:
    if not allowed_login or allowed_login != allowed_login.strip() or not allowed_login.isascii():
        raise ValueError("An exact ASCII Tailscale login is required")
    expected_login = allowed_login.encode("ascii")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    assets = Path(__file__).parent / "dashboard_assets"

    @app.middleware("http")
    async def private_headers(request: Request, call_next):
        supplied = request.headers.get("Tailscale-User-Login", "").encode("utf-8")
        if compare_digest(supplied, expected_login):
            response = await call_next(request)
        else:
            response = JSONResponse({"error": "Forbidden"}, status_code=403)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "default-src 'self'; object-src 'none'; frame-ancestors 'none'"
        return response

    @app.get("/api/health")
    async def health(days: int = 30) -> JSONResponse:
        if days not in (7, 30, 90):
            return JSONResponse({"error": "Invalid range"}, status_code=422)
        try:
            data = await run_in_threadpool(dashboard_data, db_path, zone, datetime.now(UTC), days)
        except (OSError, sqlite3.Error):
            return JSONResponse({"error": "Health data unavailable"}, status_code=503)
        return JSONResponse(data)

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(assets / "index.html", media_type="text/html")

    @app.get("/dashboard.js")
    def javascript() -> FileResponse:
        return FileResponse(assets / "dashboard.js", media_type="text/javascript")

    @app.get("/dashboard.css")
    def stylesheet() -> FileResponse:
        return FileResponse(assets / "dashboard.css", media_type="text/css")

    return app


def main() -> None:
    """Start the service on loopback; Tailscale enforces remote access."""
    import uvicorn

    db_path = os.environ.get("TALOS_HEALTH_DB_PATH", "")
    if not db_path or not Path(db_path).is_absolute():
        raise ValueError("TALOS_HEALTH_DB_PATH must be an absolute path")
    timezone = os.environ.get("TALOS_HEALTH_TIMEZONE", "")
    if not timezone:
        raise ValueError("Set TALOS_HEALTH_TIMEZONE to an IANA timezone")
    allowed_login = os.environ.get("TALOS_HEALTH_ALLOWED_LOGIN", "")
    if not allowed_login:
        raise ValueError("Set TALOS_HEALTH_ALLOWED_LOGIN to the owner's Tailscale login")
    uvicorn.run(
        create_dashboard(db_path, ZoneInfo(timezone), allowed_login),
        host="127.0.0.1",
        port=8768,
        access_log=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
