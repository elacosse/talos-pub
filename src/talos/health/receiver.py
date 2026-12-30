"""Loopback-only health ingestion behind a private, authenticated TLS proxy."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import sqlite3
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from .healthkit_import import BatchError, HealthKitImporter, MissingReference, _parse


def create_health_receiver(db_path: Path | str, token: str, *, max_bytes: int = 64 * 1024 * 1024) -> FastAPI:
    if len(token) < 32 or not token.isascii() or not token.isprintable() or max_bytes < 1:
        raise ValueError("A strong ASCII receiver token and a positive size limit are required")
    expected = ("Bearer " + token).encode("ascii")
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    gate = asyncio.Semaphore(1)

    def authorized(request: Request) -> bool:
        return hmac.compare_digest(request.headers.get("authorization", "").encode("utf-8"), expected)

    @app.get("/v1/capabilities")
    async def capabilities(request: Request) -> JSONResponse:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        return JSONResponse({"reference_batches": 1})

    @app.post("/v1/batches")
    async def upload(request: Request) -> JSONResponse:
        if not authorized(request):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
            return JSONResponse({"error": "unsupported content type"}, status_code=415)
        if request.headers.get("content-encoding", "identity").lower() != "identity":
            return JSONResponse({"error": "unsupported content encoding"}, status_code=415)
        async with gate:
            raw = bytearray()
            try:
                async for chunk in request.stream():
                    if len(raw) + len(chunk) > max_bytes:
                        return JSONResponse({"error": "batch too large"}, status_code=413)
                    raw.extend(chunk)
            except ClientDisconnect:
                logging.getLogger("uvicorn.error").info("Health batch upload disconnected after %d bytes", len(raw))
                return JSONResponse({"error": "client disconnected"}, status_code=499)
            data = bytes(raw)
            try:
                parsed = _parse(data)
            except BatchError:
                return JSONResponse({"error": "invalid batch"}, status_code=422)
            try:
                include_fingerprints = request.headers.get("x-talos-receipt") == "fingerprints-v1"

                def ingest() -> tuple[bool, dict[str, str] | None]:
                    importer = HealthKitImporter(db_path)
                    changed = importer.import_batch(data)
                    return changed, importer.sample_fingerprints(data, parsed) if include_fingerprints else None

                changed, fingerprints = await run_in_threadpool(ingest)
            except MissingReference:
                logging.getLogger("uvicorn.error").info(
                    "Health batch references unavailable: %d references", len(parsed.get("references", []))
                )
                return JSONResponse({"error": "references unavailable"}, status_code=409)
            except BatchError:
                return JSONResponse({"error": "batch conflict or missing predecessor"}, status_code=409)
            except (OSError, sqlite3.Error):
                return JSONResponse({"error": "temporarily unavailable"}, status_code=503)
            logging.getLogger("uvicorn.error").info(
                "Health batch accepted: %d references, %d full records",
                len(parsed.get("references", [])),
                len(parsed["samples"]),
            )
            receipt: dict[str, object] = {
                "batch_id": parsed["batch_id"],
                "sha256": hashlib.sha256(data).hexdigest(),
                "status": "imported" if changed else "already imported",
            }
            if fingerprints is not None:
                receipt["fingerprints"] = fingerprints
            return JSONResponse(receipt, status_code=201 if changed else 200)

    return app


def main() -> None:
    """Run only on loopback; a private TLS proxy provides external access."""
    import uvicorn

    token = os.environ.get("TALOS_HEALTH_RECEIVER_TOKEN", "")
    db_path = os.environ.get("TALOS_HEALTH_DB_PATH", "")
    if not db_path or not Path(db_path).is_absolute():
        raise ValueError("TALOS_HEALTH_DB_PATH must be an absolute path")
    app = create_health_receiver(db_path, token)
    uvicorn.run(app, host="127.0.0.1", port=8767, access_log=False, server_header=False)
