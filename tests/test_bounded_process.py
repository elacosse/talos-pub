import subprocess
import sys
import time

import pytest

from talos.bounded_process import run_bounded


def test_bounded_process_returns_stdout_and_reports_failures() -> None:
    assert run_bounded([sys.executable, "-c", "print('ok')"], max_bytes=100, timeout=5) == b"ok\n"
    with pytest.raises(subprocess.CalledProcessError):
        run_bounded([sys.executable, "-c", "raise SystemExit(2)"], max_bytes=100, timeout=5)


def test_bounded_process_stops_oversized_and_stalled_output() -> None:
    with pytest.raises(ValueError, match="exceeds"):
        run_bounded(
            [sys.executable, "-c", "import sys,time; sys.stdout.write('x'*4096); sys.stdout.flush(); time.sleep(10)"],
            max_bytes=100,
            timeout=3,
        )
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded([sys.executable, "-c", "import time; time.sleep(10)"], max_bytes=100, timeout=0.2)


def test_bounded_process_timeout_with_inherited_stdout() -> None:
    script = (
        "import subprocess,sys,time; "
        "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(3)']); "
        "time.sleep(10)"
    )
    start = time.monotonic()
    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded([sys.executable, "-c", script], max_bytes=100, timeout=0.3)
    assert time.monotonic() - start < 2


def test_bounded_process_propagates_read_errors(monkeypatch) -> None:
    from unittest.mock import MagicMock

    process = MagicMock()
    process.stdout.read.side_effect = OSError("read failed")
    process.poll.return_value = 0
    monkeypatch.setattr("talos.bounded_process.subprocess.Popen", lambda *args, **kwargs: process)
    monkeypatch.setattr("talos.bounded_process.os.killpg", lambda *args: None, raising=False)
    with pytest.raises(OSError, match="read failed"):
        run_bounded(["fake"], max_bytes=100, timeout=1)
    process.stdout.close.assert_called_once()
