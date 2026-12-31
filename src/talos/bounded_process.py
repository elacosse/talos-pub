"""Run a subprocess with a bounded stdout and a wall-clock deadline."""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from pathlib import Path


def run_bounded(
    command: list[str], *, max_bytes: int, timeout: float, cwd: Path | None = None, env: dict[str, str] | None = None
) -> bytes:
    deadline = time.monotonic() + timeout
    process = subprocess.Popen(
        command,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        cwd=cwd,
        env=env,
        start_new_session=os.name == "posix",
    )
    assert process.stdout is not None
    chunks: list[bytes] = []
    errors: list[Exception] = []

    def read_output() -> None:
        stdout = process.stdout
        assert stdout is not None
        try:
            chunks.append(stdout.read(max_bytes + 1))
        except Exception as exc:
            errors.append(exc)
        finally:
            stdout.close()

    reader = threading.Thread(target=read_output, daemon=True)
    reader.start()
    completed = False
    try:
        reader.join(timeout)
        if reader.is_alive():
            raise subprocess.TimeoutExpired(command, timeout)
        if errors:
            raise errors[0]
        data = chunks[0]
        if len(data) > max_bytes:
            raise ValueError("Subprocess output exceeds the configured limit")
        code = process.wait(timeout=max(0.0, deadline - time.monotonic()))
        if code:
            raise subprocess.CalledProcessError(code, command)
        completed = True
        return data
    finally:
        if not completed and os.name == "posix":
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if process.poll() is None:
            process.kill()
        process.wait()
