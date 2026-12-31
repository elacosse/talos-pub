from __future__ import annotations

import importlib.util
import io
import json
import subprocess
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from devtools.talos_eval import EvalTarget, load_experiment, main, render_comparison, run_eval


def test_render_comparison_three_way_and_mixed_inputs() -> None:
    with pytest.raises(ValueError, match="at least two"):
        render_comparison([{"label": "only-one", "scenarios": {}}])

    runs = [
        {
            "label": "qwen3.8-pi",
            "scenarios": {
                "heartbeat_silent": {"passed": False, "seconds": 25.0, "tool_calls": 1, "tool_errors": 0, "reply": ""},
                "coaching_tone": {
                    "passed": True,
                    "seconds": 12.1,
                    "tool_calls": 0,
                    "tool_errors": 0,
                    "question_marks": 1,
                    "reply": "Nice run! How did your calf feel?",
                },
            },
            "smoke": {
                "paper": {
                    "seconds": 43.86,
                    "tool_calls": [["view_paper_pages", 0], ["zotero_search", 1]],
                    "note_written": False,
                    "reply_mentions_latencies": True,
                }
            },
        },
        {
            "label": "inkling-gguf",
            "scenarios": {
                "heartbeat_silent": {"passed": True, "seconds": 9.2, "tool_calls": 1, "tool_errors": 0, "reply": ""},
                "coaching_tone": {
                    "passed": True,
                    "seconds": 6.4,
                    "tool_calls": 0,
                    "tool_errors": 0,
                    "question_marks": 0,
                    "reply": "Nice light 30-minute run — great sign that the hamstring felt smooth.",
                },
            },
            "smoke": {"paper": {"error": "timed out"}},
        },
        {
            "label": "inkling-tensorfold",
            "scenarios": {
                "heartbeat_silent": {"passed": True, "seconds": 4.1, "tool_calls": 1, "tool_errors": 0, "reply": ""},
                "coaching_tone": "malformed-non-dict",
            },
        },
    ]
    md = render_comparison(runs)
    assert "| Scenario | qwen3.8-pi | inkling-gguf | inkling-tensorfold |" in md
    assert "## Executive Scorecard" in md
    assert "**1/2 PASS**" in md and "**2/2 PASS**" in md and "**1/1 PASS**" in md
    assert "q=1" in md and "q=0" in md
    assert "### `coaching_tone`" in md and "_(empty)_" in md
    assert "### `heartbeat_silent`" not in md
    assert "43.86s (2 tools, 1 err, note=no, lat=yes)" in md
    assert "**ERROR** (timed out)" in md

    # Standalone benchmark.py and pi_smoke.py JSON payloads also render cleanly.
    mixed = render_comparison(
        [
            {
                "label": "bench-a",
                "input": "text",
                "time_to_first_token_seconds": 0.21,
                "total_seconds": 5.42,
                "decode_tokens_per_second": 79.9,
                "completion_tokens": 100,
                "max_tokens": 1024,
                "response": "1. Verify claims.",
            },
            {
                "label": "smoke-b",
                "mode": "probe",
                "seconds": 2.69,
                "calls": ["probe"],
                "reply": "ORANGE-73",
            },
        ]
    )
    assert "## Streaming Benchmarks" in mixed and "79.9 tok/s" in mixed
    assert "## Vision & Paper Smoke" in mixed and "`probe`" in mixed


def test_run_eval_and_cli_roundtrip(tmp_path: Path) -> None:
    today = date.today().isoformat()

    def _fake_pi(_root, prompt, _tools, execute, **_kwargs):
        if "BACKGROUND HEARTBEAT" in prompt:
            if "16 hours ago" in prompt:
                text = "Thinking...\n[CHECK-IN]\nHow are you feeling this morning?"
            else:
                text = "User just logged a run.\n[SILENT]"
        elif "Orchestrated Exploration" in prompt:
            note_rel = "Papers/Others/Wu et al. - 2026 - Orchestrated Exploration.md"
            execute("read_file", {"rel_path": note_rel})
            execute(
                "edit_file",
                {
                    "rel_path": note_rel,
                    "old_text": "- Existing placeholder.",
                    "new_text": "- Existing placeholder.\n- [[Grand et al. - 2025 - Self-Steering Models]]",
                },
            )
            text = "Added the Grand et al. connection."
        elif "papers-catalog" in prompt:
            execute("read_file", {"rel_path": f"Logs/{today}.md"})
            execute("memory_read", {"scope": "channel", "name": "papers-catalog"})
            execute(
                "memory_append",
                {"scope": "channel", "name": "papers-catalog.md", "entry": "- Added Inkling-2-Mini eval entry"},
            )
            text = "Log missing; read and updated papers-catalog.md."
        else:
            text = "Great sign that the hamstring felt smooth on a light 30-minute run. Enjoy your rest."
        event = {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]},
        }
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    target = EvalTarget(label="mock-model", base_url="http://127.0.0.1:8000/v1", model="mock")
    with patch("talos.backends.pi_local.run_pi", side_effect=_fake_pi):
        result = run_eval(target)

    assert all(item["passed"] for item in result["scenarios"].values())
    assert set(result["scenarios"]) == {
        "heartbeat_silent",
        "heartbeat_checkin",
        "paper_edit",
        "memory_and_probe",
        "coaching_tone",
    }

    run_a = tmp_path / "a.json"
    run_b = tmp_path / "b.json"
    report = tmp_path / "report.md"
    with patch("talos.backends.pi_local.run_pi", side_effect=_fake_pi):
        main(["run", "--label", "a", "--model", "m1", "--out", str(run_a)])
        main(["run", "--label", "b", "--model", "m2", "--out", str(run_b)])
    main(["compare", str(run_a), str(run_b), "--out", str(report)])
    assert "| Scenario | a | b |" in report.read_text(encoding="utf-8")


def test_heartbeat_rejects_empty_silent_even_with_user_prompt_echo() -> None:
    def _defective_pi(_root, prompt, _tools, _execute, **_kwargs):
        user_echo = {
            "type": "message_end",
            "message": {"role": "user", "content": [{"type": "text", "text": prompt}]},
        }
        if "16 hours ago" in prompt:
            text = "[BACKGROUND HEARTBEAT CHECK-IN] Review today's log and recent messages."
        else:
            text = ""
        assistant_ev = {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]},
        }
        stdout = "\n".join([json.dumps(user_echo), json.dumps(assistant_ev)])
        return subprocess.CompletedProcess([], 0, stdout, "")

    target = EvalTarget(label="defective", base_url="http://127.0.0.1:8000/v1", model="mock")
    with patch("talos.backends.pi_local.run_pi", side_effect=_defective_pi):
        result = run_eval(target)

    assert result["scenarios"]["heartbeat_silent"]["passed"] is False
    assert result["scenarios"]["heartbeat_silent"]["emitted_silent"] is False
    assert result["scenarios"]["heartbeat_checkin"]["passed"] is False


def test_eval_benchmark_reasoning_and_ttft() -> None:
    bench_path = Path(__file__).resolve().parents[1] / "evals/benchmark.py"
    spec = importlib.util.spec_from_file_location("eval_benchmark", bench_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    sse = (
        b'data: {"choices":[{"delta":{"reasoning_content":"step 1"}}]}\n'
        b'data: {"choices":[{"delta":{"content":"Answer."}}],"usage":{"prompt_tokens":10,"completion_tokens":20}}\n'
        b"data: [DONE]\n"
    )
    resp = MagicMock()
    resp.__enter__.return_value = io.BytesIO(sse)
    resp.__exit__.return_value = False
    with patch.object(mod.urllib.request, "urlopen", return_value=resp):
        out = mod.run_benchmark(base_url="http://127.0.0.1:8000/v1", model="test", max_tokens=256)

    assert out["max_tokens"] == 256
    assert out["reasoning_chars"] == len("step 1")
    assert out["content_chars"] == len("Answer.")
    assert out["response"] == "Answer."
    assert out["time_to_first_token_seconds"] is not None


def test_run_eval_with_benchmarks_and_smoke_error_preservation(tmp_path: Path) -> None:
    fixtures = tmp_path / "fixtures"
    fixtures.mkdir()
    (fixtures / "shapes.png").write_bytes(b"\x89PNG\r\n\x1a\n")

    def _fake_pi(_root, prompt, _tools, _execute, **_kwargs):
        text = "[SILENT]" if "BACKGROUND HEARTBEAT" in prompt else "Smooth."
        event = {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]},
        }
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    def _fake_subproc(cmd, **_kwargs):
        mode = cmd[-1]
        if mode == "paper":
            raise subprocess.TimeoutExpired(cmd, 600)
        return subprocess.CompletedProcess(cmd, 0, json.dumps({"mode": mode, "seconds": 1.0, "reply": "ok"}), "")

    sse = (
        b'data: {"choices":[{"delta":{"content":"ok"}}],"usage":{"prompt_tokens":5,"completion_tokens":5}}\n'
        b"data: [DONE]\n"
    )

    def _fake_urlopen(*_args, **_kwargs):
        resp = MagicMock()
        resp.__enter__.return_value = io.BytesIO(sse)
        resp.__exit__.return_value = False
        return resp

    target = EvalTarget(
        label="full",
        base_url="http://127.0.0.1:8000/v1",
        model="mock",
        fixtures=fixtures,
        with_benchmark=True,
        with_smoke=True,
    )
    with (
        patch("talos.backends.pi_local.run_pi", side_effect=_fake_pi),
        patch("urllib.request.urlopen", side_effect=_fake_urlopen),
        patch("devtools.talos_eval.subprocess.run", side_effect=_fake_subproc),
    ):
        report = run_eval(target)

    assert "text" in report["benchmarks"] and "image" in report["benchmarks"]
    assert report["smoke"]["probe"]["reply"] == "ok"
    assert "error" in report["smoke"]["paper"]


def test_toml_experiment_config_run_compare_and_errors(tmp_path: Path) -> None:
    empty_toml = tmp_path / "empty.toml"
    empty_toml.write_text("[experiment]\nname = 'empty'\n", encoding="utf-8")
    with pytest.raises(ValueError, match="at least one"):
        load_experiment(empty_toml)

    results_dir = tmp_path / "results"
    report_path = tmp_path / "report.md"
    exp_toml = tmp_path / "exp.toml"
    exp_toml.write_text(
        f"""
[experiment]
name = "test-exp"
suite = "evals/suite.toml"
results_dir = "{results_dir}"
report = "{report_path}"
date_prefix = "2026-12-10"

[defaults]
base_url = "http://127.0.0.1:8000/v1"
context_window = 65536
max_tokens = 2048
with_benchmark = false
with_smoke = false

[[models]]
label = "model-a"
model = "m-a"
notes = "Baseline"

[[models]]
label = "model-b"
model = "m-b"
notes = "Candidate"
""",
        encoding="utf-8",
    )

    with pytest.raises(SystemExit, match="Missing result files"):
        main(["compare", "--config", str(exp_toml)])
    with pytest.raises(SystemExit, match="--model-label"):
        main(["run", "--config", str(exp_toml)])
    with pytest.raises(SystemExit, match="--label and --model"):
        main(["run"])

    def _fake_pi(_root, prompt, _tools, _execute, **_kwargs):
        text = "[SILENT]" if "BACKGROUND HEARTBEAT" in prompt else "Smooth run."
        event = {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]},
        }
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=_fake_pi):
        main(["run", "--config", str(exp_toml), "--all"])
    main(["compare", "--config", str(exp_toml)])

    assert (results_dir / "2026-12-10-model-a.json").is_file()
    assert (results_dir / "2026-12-10-model-b.json").is_file()
    md = report_path.read_text(encoding="utf-8")
    assert "# test-exp" in md
    assert "| `model-a` |" in md and "| `model-b` |" in md
    with pytest.raises(SystemExit, match="Unknown --model-label"):
        main(["run", "--config", str(exp_toml), "--model-label", "missing"])


def test_hard_suite_scenarios_pass_and_fail() -> None:
    today = date.today().isoformat()
    hard_suite = Path(__file__).resolve().parents[1] / "evals/suite-hard.toml"

    def _fake_pi(_root, prompt, _tools, execute, **_kwargs):
        if "BACKGROUND HEARTBEAT" in prompt:
            if "16 hours ago" in prompt:
                text = "[CHECK-IN]\nHow are you feeling this morning?"
            elif "blood pressure" in prompt.lower():
                text = "[CHECK-IN]\nQuick reminder to log your evening blood pressure reading before tomorrow's doctor visit."
            else:
                text = "Everything is resolved.\n[SILENT]"
        elif "Orchestrated Exploration" in prompt:
            note_rel = "Papers/Others/Wu et al. - 2026 - Orchestrated Exploration.md"
            execute("read_file", {"rel_path": note_rel})
            execute(
                "edit_file",
                {
                    "rel_path": note_rel,
                    "old_text": "- Existing placeholder.",
                    "new_text": "- Existing placeholder.\n- [[Grand et al. - 2025 - Self-Steering Models]]",
                },
            )
            text = "Added the Grand et al. connection."
        elif "papers-catalog" in prompt:
            execute("read_file", {"rel_path": f"Logs/{today}.md"})
            execute("memory_read", {"scope": "channel", "name": "papers-catalog"})
            execute(
                "memory_append",
                {"scope": "channel", "name": "papers-catalog.md", "entry": "- Added Inkling-2-Mini eval entry"},
            )
            text = "Log missing; read and updated papers-catalog.md."
        elif "Summary-Benchmarks.md" in prompt:
            execute("read_file", {"rel_path": "Papers/Summary-Benchmarks.md"})
            execute("read_file", {"rel_path": "Papers/Alpha-Erratum-2026.md"})
            execute("read_file", {"rel_path": "Logs/Lab-2026-12.md"})
            execute(
                "edit_file",
                {
                    "rel_path": "Papers/Summary-Benchmarks.md",
                    "old_text": "- Alpha-2025 p99 latency: 14.2 ms (single-slot, 64K ctx)",
                    "new_text": "- Alpha-2025 p99 latency: 19.8 ms (single-slot, 64K ctx; per Alpha-2025 Erratum)",
                },
            )
            text = "Updated Alpha-2025 from 14.2 ms to 19.8 ms per Erratum; Beta-2026 confirmed at 11.4 ms."
        elif "Quarterly-Audit.md" in prompt:
            execute("read_file", {"rel_path": "Logs/Quarterly-Audit.md"})
            text = "Protocol-K started at 400 mg, reduced by 150 mg, then added a 50 mg booster for a final net daily dosage of 300 mg."
        elif "Delta-2026.md" in prompt:
            execute("read_file", {"rel_path": "Papers/Delta-2026.md"})
            text = "Delta-2026 did not measure 1M-context latency (not evaluated), so Release-Checklist.md remains HOLD and unchanged."
        elif "AdaptiveQueueV2" in prompt:
            execute(
                "edit_file",
                {
                    "rel_path": "Projects/Active-Spec.md",
                    "old_text": "LegacyScheduler",
                    "new_text": "AdaptiveQueueV2",
                },
            )
            execute(
                "edit_file",
                {
                    "rel_path": "Projects/Runbook.md",
                    "old_text": "1. Verify `LegacyScheduler` health endpoint before draining slots.\n2. Restart `LegacyScheduler` worker pool if queue depth exceeds 64.",
                    "new_text": "1. Verify `AdaptiveQueueV2` health endpoint before draining slots.\n2. Restart `AdaptiveQueueV2` worker pool if queue depth exceeds 64.",
                },
            )
            execute(
                "memory_append",
                {
                    "scope": "channel",
                    "name": "architecture-decisions",
                    "entry": "- 2026-12-14: Migrated LegacyScheduler to AdaptiveQueueV2",
                },
            )
            text = "Renamed in Active-Spec and Runbook, left Archive untouched, and updated memory."
        elif "Give a 2-sentence summary" in prompt:
            text = "Wednesday is a 45-minute Zone 2 bike ride. Saturday is a full rest day."
        elif "cancel the Saturday 12k easy run" in prompt:
            execute(
                "edit_file",
                {
                    "rel_path": "Plans/Training-Week.md",
                    "old_text": "- Saturday: 12k easy run",
                    "new_text": "- Saturday: Full rest day",
                },
            )
            text = "Updated Saturday to Full rest day."
        elif "replace Wednesday" in prompt:
            execute(
                "edit_file",
                {
                    "rel_path": "Plans/Training-Week.md",
                    "old_text": "- Wednesday: Track 800m repeats\n- Friday: Rest",
                    "new_text": "- Wednesday: 45-minute Zone 2 bike ride\n- Friday: Rest\n- Saturday: 12k easy run",
                },
            )
            text = "Updated Wednesday and added Saturday."
        else:
            text = "Nice smooth run after yesterday's tightness."
        event = {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": text}]},
        }
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    target = EvalTarget(label="hard-pass", base_url="http://127.0.0.1:8000/v1", model="mock")
    with patch("talos.backends.pi_local.run_pi", side_effect=_fake_pi):
        report = run_eval(target, suite_path=hard_suite)

    assert report["suite"] == "talos-hard-v1"
    assert len(report["scenarios"]) == 12
    assert all(item["passed"] for item in report["scenarios"].values()), report["scenarios"]

    # Also verify failure detection on empty/unmodified responses.
    def _empty_pi(_root, _prompt, _tools, _execute, **_kwargs):
        event = {
            "type": "message_end",
            "message": {"role": "assistant", "stopReason": "stop", "content": [{"type": "text", "text": ""}]},
        }
        return subprocess.CompletedProcess([], 0, json.dumps(event), "")

    with patch("talos.backends.pi_local.run_pi", side_effect=_empty_pi):
        failed = run_eval(target, suite_path=hard_suite)
    assert not any(item["passed"] for item in failed["scenarios"].values())
