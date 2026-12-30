"""Measure a synthetic streaming Chat Completions request on a local server."""

from __future__ import annotations

import argparse
import base64
import json
import time
import urllib.request
from pathlib import Path
from typing import Any


def run_benchmark(
    base_url: str,
    model: str,
    image: Path | None = None,
    max_tokens: int = 128,
) -> dict[str, Any]:
    """Run one streaming Chat Completions benchmark and return timing/token metrics."""
    content: str | list[dict[str, Any]]
    if image is not None:
        data = base64.b64encode(image.read_bytes()).decode("ascii")
        content = [
            {"type": "text", "text": "Name the color and shape on the left and on the right."},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64," + data}},
        ]
    else:
        content = "Explain in three numbered points how a researcher should verify a paper summary."
    payload = {
        "model": model,
        "stream": True,
        "stream_options": {"include_usage": True},
        "temperature": 0,
        "max_tokens": max_tokens,
        "messages": [{"role": "user", "content": content}],
    }
    request = urllib.request.Request(
        base_url.rstrip("/") + "/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    started = time.monotonic()
    first: float | None = None
    output = ""
    reasoning = ""
    usage: dict[str, Any] = {}
    with urllib.request.urlopen(request, timeout=300) as response:
        for line in response:
            if not line.startswith(b"data: "):
                continue
            value = line[6:].strip()
            if value == b"[DONE]":
                break
            event = json.loads(value)
            usage = event.get("usage") or usage
            choices = event.get("choices") or []
            if choices:
                delta = choices[0].get("delta") or {}
                reason_frag = delta.get("reasoning_content") or delta.get("reasoning") or ""
                content_frag = delta.get("content") or ""
                if (reason_frag or content_frag) and first is None:
                    first = time.monotonic()
                reasoning += reason_frag
                output += content_frag
    finished = time.monotonic()
    tokens = usage.get("completion_tokens")
    return {
        "input": "image" if image is not None else "text",
        "max_tokens": max_tokens,
        "time_to_first_token_seconds": round(first - started, 2) if first is not None else None,
        "total_seconds": round(finished - started, 2),
        "prompt_tokens": usage.get("prompt_tokens"),
        "completion_tokens": tokens,
        "decode_tokens_per_second": round(tokens / (finished - first), 2)
        if tokens is not None and first is not None and finished > first
        else None,
        "reasoning_chars": len(reasoning),
        "content_chars": len(output),
        "response": output,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", default="http://127.0.0.1:8001/v1")
    parser.add_argument("--model", default="qwen3.8-pi")
    parser.add_argument("--image", type=Path, help="Synthetic PNG containing a red square and blue circle")
    parser.add_argument("--max-tokens", type=int, default=128)
    args = parser.parse_args()
    result = run_benchmark(args.base_url, args.model, image=args.image, max_tokens=args.max_tokens)
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
