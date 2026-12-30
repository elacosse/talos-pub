"""Shared photo access for agent tool brokers."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from collections.abc import Callable
from typing import Any

from PIL import Image

from .vault import VaultSandbox

PHOTO_UNAVAILABLE_ERROR = "The photo could not be inspected; please resend it."

VIEW_PHOTO_TOOL: dict[str, Any] = {
    "name": "view_photo",
    "description": "Inspect a photo attached to this conversation.",
    "inputSchema": {
        "type": "object",
        "properties": {"rel_path": {"type": "string"}},
        "required": ["rel_path"],
    },
}


def prepare_broker_photos(
    sandbox: VaultSandbox,
    history: list[dict[str, str]],
    image_history: list[list[tuple[str, str]]],
    user_message: str,
    current_images: list[tuple[str, str]],
    read_image: Callable[[VaultSandbox, str], bytes],
) -> tuple[dict[str, str], list[dict[str, str]], str] | None:
    """Validate up to 4 recent photos and annotate history and user_message.

    Returns ``(available, annotated_history, annotated_user_message)``, or
    ``None`` when any current image is missing, changed, or exceeds the limit.
    """
    if len(current_images) > 4 or any(not digest for _, digest in current_images):
        return None
    available: dict[str, str] = {}
    for refs in reversed(image_history + [current_images]):
        for path, digest in refs:
            if digest and path not in available and len(available) < 4:
                try:
                    if hashlib.sha256(read_image(sandbox, path)).hexdigest() == digest:
                        available[path] = digest
                except (OSError, ValueError, PermissionError):
                    pass
    if any(available.get(path) != digest for path, digest in current_images):
        return None
    recent = [dict(item) for item in history]
    for item, refs in zip(recent, image_history, strict=True):
        for path, digest in refs:
            marker = (
                "[Photo: " + json.dumps(path) + "]"
                if digest and available.get(path) == digest
                else (sandbox.operational_prompt("photo_unavailable") or "[Photo unavailable.]")
            )
            item["content"] += "\n" + marker
    for path, _ in current_images:
        user_message += "\n[Photo: " + json.dumps(path) + "]"
    return available, recent, user_message


def normalize_jpeg_for_model(data: bytes) -> bytes:
    """Re-encode progressive JPEGs as baseline JPEG for stb_image compatibility."""
    if b"\xff\xc2" not in data:
        return data
    with Image.open(io.BytesIO(data)) as img:
        if not img.info.get("progressive"):
            return data
        out = io.BytesIO()
        img.convert("RGB").save(out, format="JPEG", quality=92, progressive=False)
        return out.getvalue()


def view_photo(
    sandbox: VaultSandbox,
    args: dict[str, Any],
    available: dict[str, str],
    viewed: set[str],
    read_image: Callable[[VaultSandbox, str], bytes],
) -> tuple[list[dict[str, str]] | str, bool]:
    """Return only an unchanged, authorized photo and record successful access."""
    path = args.get("rel_path")
    if not isinstance(path, str) or path not in available:
        return "Photo is unavailable.", True
    try:
        data = read_image(sandbox, path)
        if hashlib.sha256(data).hexdigest() != available[path]:
            raise ValueError("Photo changed")
    except (OSError, ValueError, PermissionError):
        return "Photo is unavailable.", True
    viewed.add(path)
    normalized = normalize_jpeg_for_model(data)
    return [{"type": "image", "mimeType": "image/jpeg", "data": base64.b64encode(normalized).decode("ascii")}], False
