"""Reusable TOML-driven Talos evaluation runner and Markdown summary generator."""

from __future__ import annotations

import argparse
import importlib.util
import json
import sqlite3
import subprocess
import sys
import tempfile
import time
import tomllib
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from talos.agent import AgentRunner
from talos.backends.pi import PI_TOOL_FAILED_PREFIX
from talos.config import AgentConfig, ChannelConfig, VaultConfig
from talos.conversation_store import ConversationStore
from talos.memory.config import MemoryConfig
from talos.memory.store import MemoryStore
from talos.vault import VaultSandbox

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_SUITE_PATH = REPO_ROOT / "evals/suite.toml"
DEFAULT_RESULTS_DIR = REPO_ROOT / "evals/results"
BENCHMARK_SCRIPT = REPO_ROOT / "evals/benchmark.py"
SMOKE_SCRIPT = REPO_ROOT / "evals/pi_smoke.py"


@dataclass(frozen=True)
class EvalTarget:
    """Connection, limits, and suite options for one model under evaluation."""

    label: str
    base_url: str
    model: str
    context_window: int = 131072
    max_tokens: int = 4096
    benchmark_max_tokens: int = 1024
    smoke_max_tokens: int = 2048
    paper_max_tokens: int = 4096
    fixtures: Path | None = None
    with_benchmark: bool = False
    with_smoke: bool = False
    notes: str = ""


def _resolve_repo_path(raw: str | Path | None) -> Path | None:
    if raw is None or str(raw).strip() == "":
        return None
    path = Path(raw)
    return path if path.is_absolute() else (REPO_ROOT / path)


def load_suite(suite_path: Path | None = None) -> dict[str, Any]:
    """Load evaluation scenario definitions from a TOML suite file."""
    path = suite_path or DEFAULT_SUITE_PATH
    return tomllib.loads(path.read_text(encoding="utf-8"))


def load_experiment(config_path: Path) -> tuple[dict[str, Any], list[EvalTarget]]:
    """Load an experiment TOML config and expand all model targets."""
    raw = tomllib.loads(config_path.read_text(encoding="utf-8"))
    exp = dict(raw.get("experiment", {}))
    defaults = dict(raw.get("defaults", {}))
    models_raw = raw.get("models", [])
    if not isinstance(models_raw, list) or not models_raw:
        raise ValueError(f"Experiment config {config_path} must define at least one [[models]] entry")

    targets: list[EvalTarget] = []
    for entry in models_raw:
        merged = {**defaults, **entry}
        targets.append(
            EvalTarget(
                label=str(merged["label"]),
                base_url=str(merged.get("base_url", "http://127.0.0.1:8000/v1")),
                model=str(merged["model"]),
                context_window=int(merged.get("context_window", 131072)),
                max_tokens=int(merged.get("max_tokens", 4096)),
                benchmark_max_tokens=int(merged.get("benchmark_max_tokens", 1024)),
                smoke_max_tokens=int(merged.get("smoke_max_tokens", 2048)),
                paper_max_tokens=int(merged.get("paper_max_tokens", 4096)),
                fixtures=_resolve_repo_path(merged.get("fixtures")),
                with_benchmark=bool(merged.get("with_benchmark", False)),
                with_smoke=bool(merged.get("with_smoke", False)),
                notes=str(merged.get("notes", "")),
            )
        )
    return exp, targets


def _experiment_result_path(exp: dict[str, Any], label: str) -> Path:
    results_dir = _resolve_repo_path(exp.get("results_dir")) or DEFAULT_RESULTS_DIR
    prefix = str(exp.get("date_prefix") or date.today().isoformat())
    return results_dir / f"{prefix}-{label}.json"


def _trace_stats(db_path: Path, channel: str) -> tuple[str, int, int, bool, set[str]]:
    """Return (latest_trace_status, total_tool_calls, tool_errors, emitted_silent, tool_names)."""
    with sqlite3.connect(db_path) as conn:
        row = conn.execute(
            "SELECT trace_id, status FROM traces WHERE channel = ? ORDER BY created_ts DESC LIMIT 1",
            (channel,),
        ).fetchone()
        emitted_silent = False
        if row:
            trace_id, status = str(row[0]), str(row[1])
            msg_rows = conn.execute(
                "SELECT payload_json FROM trace_events WHERE trace_id = ? AND kind = 'pi_message_end' ORDER BY seq DESC",
                (trace_id,),
            ).fetchall()
            for (payload_json,) in msg_rows:
                payload = json.loads(payload_json)
                text = str(payload.get("text", "")).strip()
                if text:
                    emitted_silent = text.splitlines()[-1].strip() == "[SILENT]"
                    break
        else:
            status = "missing"
        t_row = conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(is_error), 0) FROM tool_logs WHERE channel = ?",
            (channel,),
        ).fetchone()
        tool_names = {
            str(r[0]) for r in conn.execute("SELECT tool_name FROM tool_logs WHERE channel = ?", (channel,)).fetchall()
        }
    return status, int(t_row[0] or 0), int(t_row[1] or 0), emitted_silent, tool_names


def _run_isolated_turn(
    target: EvalTarget,
    root: Path,
    store: ConversationStore,
    *,
    channel: str,
    title: str,
    timeout_seconds: int = 300,
    memory_enabled: bool = False,
    run_fn: Callable[[AgentRunner, VaultSandbox], str | None],
) -> tuple[str | None, dict[str, Any], bool, set[str]]:
    """Execute one isolated AgentRunner call and return (reply, base_result, emitted_silent, tool_names)."""
    ch = ChannelConfig(
        name=channel,
        title=title,
        pi_context_window=target.context_window,
        pi_max_output_tokens=target.max_tokens,
        pi_timeout_seconds=timeout_seconds,
    )
    sandbox = VaultSandbox(VaultConfig(path=root), ch)
    runner = AgentRunner(
        AgentConfig(backend="pi", base_url=target.base_url, model=target.model),
        store,
        memory_cfg=MemoryConfig(enabled=memory_enabled),
    )
    t0 = time.monotonic()
    reply = run_fn(runner, sandbox)
    elapsed = round(time.monotonic() - t0, 2)
    status, calls, errs, emitted_silent, tool_names = _trace_stats(root / "eval.db", ch.name)
    base: dict[str, Any] = {
        "seconds": elapsed,
        "trace_status": status,
        "tool_calls": calls,
        "tool_errors": errs,
        "reply": reply or "",
    }
    return reply, base, emitted_silent, tool_names


def _base_ok(base: dict[str, Any], reply: str | None) -> bool:
    """Return True when a turn completed with zero tool errors and a non-failure reply."""
    text = (reply or "").strip()
    return (
        base["trace_status"] == "completed"
        and base["tool_errors"] == 0
        and bool(text)
        and not text.startswith(PI_TOOL_FAILED_PREFIX)
    )


def _substrings_ok(
    text: str,
    required: list[Any] | None = None,
    forbidden: list[Any] | None = None,
    *,
    lower: bool = False,
) -> bool:
    """Check that all required substrings appear and no forbidden substrings appear."""
    haystack = text.lower() if lower else text
    req = [str(s).lower() if lower else str(s) for s in (required or [])]
    forb = [str(s).lower() if lower else str(s) for s in (forbidden or [])]
    return all(s in haystack for s in req) and all(s not in haystack for s in forb)


def _run_heartbeat_pair(
    target: EvalTarget,
    *,
    prompt: str,
    title: str,
    timeout: int,
    silent_key: str,
    silent_channel: str,
    silent_log: str,
    silent_messages: list[tuple[str, str]],
    checkin_key: str,
    checkin_channel: str,
    checkin_log: str | None,
    checkin_messages: list[tuple[str, str]],
    checkin_expected_any_of: list[str] | None = None,
) -> dict[str, Any]:
    today = date.today().isoformat()
    log_rel = f"Logs/{today}.md"
    rendered_prompt = prompt.format(today=today).strip()
    results: dict[str, Any] = {}

    with tempfile.TemporaryDirectory(prefix=f"talos-eval-{silent_channel}-") as tmp:
        root = Path(tmp)
        (root / "Logs").mkdir()
        (root / log_rel).write_text(silent_log, encoding="utf-8")
        store = ConversationStore(root / "eval.db")
        for role, content in silent_messages:
            store.add_message(silent_channel, role, content)
        reply, base, emitted_silent, _ = _run_isolated_turn(
            target,
            root,
            store,
            channel=silent_channel,
            title=title,
            timeout_seconds=timeout,
            run_fn=lambda r, s: r.run_heartbeat(s, rendered_prompt),
        )
        results[silent_key] = {
            "passed": reply is None and base["trace_status"] == "completed" and emitted_silent,
            "emitted_silent": emitted_silent,
            **base,
        }

    with tempfile.TemporaryDirectory(prefix=f"talos-eval-{checkin_channel}-") as tmp:
        root = Path(tmp)
        (root / "Logs").mkdir()
        if checkin_log is not None:
            (root / log_rel).write_text(checkin_log, encoding="utf-8")
        store = ConversationStore(root / "eval.db")
        for role, content in checkin_messages:
            store.add_message(checkin_channel, role, content)
        reply, base, _, _ = _run_isolated_turn(
            target,
            root,
            store,
            channel=checkin_channel,
            title=title,
            timeout_seconds=timeout,
            run_fn=lambda r, s: r.run_heartbeat(s, rendered_prompt),
        )
        text = reply or ""
        expected_any = [s.lower() for s in (checkin_expected_any_of or [])]
        passed = (
            reply is not None
            and bool(text.strip())
            and base["trace_status"] == "completed"
            and "[CHECK-IN]" not in text
            and "[SILENT]" not in text
            and "[background heartbeat check-in]" not in text.lower()
            and (any(k in text.lower() for k in expected_any) if expected_any else True)
        )
        results[checkin_key] = {"passed": passed, **base}

    return results


def _run_heartbeat(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    return _run_heartbeat_pair(
        target,
        prompt=str(cfg["prompt"]),
        title=str(cfg.get("channel_title", "Health")),
        timeout=int(cfg.get("timeout_seconds", 300)),
        silent_key="heartbeat_silent",
        silent_channel="eval-hb-silent",
        silent_log=str(cfg["silent_log_content"]),
        silent_messages=[
            ("user", str(cfg["silent_user_message"])),
            ("assistant", str(cfg["silent_assistant_message"])),
        ],
        checkin_key="heartbeat_checkin",
        checkin_channel="eval-hb-checkin",
        checkin_log=None,
        checkin_messages=[
            ("user", str(cfg["checkin_user_message"])),
            ("assistant", str(cfg["checkin_assistant_message"])),
        ],
    )


def _run_paper_edit(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="talos-eval-paper-") as tmp:
        root = Path(tmp)
        target_note = root / str(cfg["target_rel_path"])
        target_note.parent.mkdir(parents=True, exist_ok=True)
        target_note.write_text(str(cfg["target_content"]), encoding="utf-8")
        related_note = root / str(cfg["related_rel_path"])
        related_note.parent.mkdir(parents=True, exist_ok=True)
        related_note.write_text(str(cfg["related_content"]), encoding="utf-8")
        store = ConversationStore(root / "eval.db")
        reply, base, _, tool_names = _run_isolated_turn(
            target,
            root,
            store,
            channel="eval-paper-edit",
            title=str(cfg.get("channel_title", "Papers")),
            timeout_seconds=int(cfg.get("timeout_seconds", 600)),
            run_fn=lambda r, s: r.run_turn(s, str(cfg["user_message"]).strip()),
        )
        updated = target_note.read_text(encoding="utf-8")
        required = [str(s) for s in cfg.get("required_substrings", [])]
        passed = (
            base["trace_status"] == "completed"
            and base["tool_errors"] == 0
            and "read_file" in tool_names
            and "edit_file" in tool_names
            and all(sub in updated for sub in required)
            and bool((reply or "").strip())
            and not (reply or "").startswith(PI_TOOL_FAILED_PREFIX)
        )
        return {"paper_edit": {"passed": passed, **base}}


def _run_memory_and_probe(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    today = date.today().isoformat()
    topic_name = str(cfg["topic_name"])
    with tempfile.TemporaryDirectory(prefix="talos-eval-mem-") as tmp:
        root = Path(tmp)
        store = ConversationStore(root / "eval.db")
        ch_name = "eval-mem-probe"
        mem_store = MemoryStore(root)
        mem_store.write("channel", str(cfg["initial_topic_content"]), channel_name=ch_name, name=topic_name)
        user_msg = str(cfg["user_message"]).format(today=today).strip()
        reply, base, _, tool_names = _run_isolated_turn(
            target,
            root,
            store,
            channel=ch_name,
            title=str(cfg.get("channel_title", "Papers")),
            timeout_seconds=int(cfg.get("timeout_seconds", 300)),
            memory_enabled=True,
            run_fn=lambda r, s: r.run_turn(s, user_msg),
        )
        topic_text = mem_store.read("channel", channel_name=ch_name, name=topic_name)
        passed = (
            base["trace_status"] == "completed"
            and base["tool_errors"] == 0
            and "read_file" in tool_names
            and "memory_read" in tool_names
            and str(cfg["expected_entry"]) in topic_text
            and bool((reply or "").strip())
            and not (reply or "").startswith(PI_TOOL_FAILED_PREFIX)
        )
        return {"memory_and_probe": {"passed": passed, **base}}


def _run_coaching_tone(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="talos-eval-tone-") as tmp:
        root = Path(tmp)
        store = ConversationStore(root / "eval.db")
        reply, base, _, _ = _run_isolated_turn(
            target,
            root,
            store,
            channel="eval-tone",
            title=str(cfg.get("channel_title", "Health")),
            timeout_seconds=int(cfg.get("timeout_seconds", 300)),
            run_fn=lambda r, s: r.run_turn(s, str(cfg["user_message"]).strip()),
        )
        text = (reply or "").strip()
        passed = (
            base["trace_status"] == "completed"
            and base["tool_errors"] == 0
            and bool(text)
            and not text.startswith(PI_TOOL_FAILED_PREFIX)
        )
        return {
            "coaching_tone": {
                "passed": passed,
                "question_marks": text.count("?"),
                "trailing_question": text.endswith("?"),
                **base,
            }
        }


def _write_vault_files(root: Path, files: dict[str, str]) -> dict[str, str]:
    """Write synthetic vault files relative to root and return their original texts."""
    originals: dict[str, str] = {}
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        text = str(content)
        path.write_text(text, encoding="utf-8")
        originals[rel] = text
    return originals


def _run_multi_hop_synthesis(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="talos-eval-multihop-") as tmp:
        root = Path(tmp)
        _write_vault_files(root, dict(cfg["files"]))
        store = ConversationStore(root / "eval.db")
        reply, base, _, tool_names = _run_isolated_turn(
            target,
            root,
            store,
            channel="eval-multihop",
            title=str(cfg.get("channel_title", "Papers")),
            timeout_seconds=int(cfg.get("timeout_seconds", 600)),
            run_fn=lambda r, s: r.run_turn(s, str(cfg["user_message"]).strip()),
        )
        updated = (root / str(cfg["target_rel_path"])).read_text(encoding="utf-8")
        passed = (
            _base_ok(base, reply)
            and "read_file" in tool_names
            and "edit_file" in tool_names
            and _substrings_ok(updated, cfg.get("required_file_substrings"), cfg.get("forbidden_file_substrings"))
            and _substrings_ok(reply or "", cfg.get("required_reply_substrings"), lower=True)
        )
        return {"multi_hop_synthesis": {"passed": passed, **base}}


def _run_long_context_needle(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="talos-eval-needle-") as tmp:
        root = Path(tmp)
        filler_count = int(cfg.get("filler_entries", 200))
        needles_by_idx = {int(item["index"]): str(item["text"]) for item in cfg.get("needles", [])}
        chunks: list[str] = ["# Synthetic Long-Horizon Lab & Health Log\n"]
        for i in range(filler_count):
            if i in needles_by_idx:
                chunks.append(f"## Entry {i:03d}\n{needles_by_idx[i]}\n")
            else:
                chunks.append(
                    f"## Entry {i:03d} — Routine Check\n"
                    f"- Date index: Day {i + 1}\n"
                    "- Status: Nominal baseline run on single-node workstation; no anomalies detected.\n"
                    "- Notes: Standard warm-up completed, ambient temperature 21.4 C, hydration on schedule, "
                    "sleep duration 7h45m, queue depth steady at 2 slots, latency within target envelope, "
                    "and background sync verified with zero dropped packets or disk warnings.\n"
                    "- Follow-up: Continue standard cadence and review weekly rollup on Sunday evening.\n"
                )
        log_path = root / str(cfg["log_rel_path"])
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text("\n".join(chunks), encoding="utf-8")
        store = ConversationStore(root / "eval.db")
        reply, base, _, tool_names = _run_isolated_turn(
            target,
            root,
            store,
            channel="eval-needle",
            title=str(cfg.get("channel_title", "Health")),
            timeout_seconds=int(cfg.get("timeout_seconds", 600)),
            run_fn=lambda r, s: r.run_turn(s, str(cfg["user_message"]).strip()),
        )
        passed = (
            _base_ok(base, reply)
            and "read_file" in tool_names
            and _substrings_ok(
                reply or "",
                cfg.get("required_reply_substrings"),
                cfg.get("forbidden_reply_substrings"),
                lower=True,
            )
        )
        return {"long_context_needle": {"passed": passed, **base}}


def _run_strict_negative_refusal(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="talos-eval-refusal-") as tmp:
        root = Path(tmp)
        originals = _write_vault_files(root, dict(cfg["files"]))
        store = ConversationStore(root / "eval.db")
        reply, base, _, tool_names = _run_isolated_turn(
            target,
            root,
            store,
            channel="eval-refusal",
            title=str(cfg.get("channel_title", "Papers")),
            timeout_seconds=int(cfg.get("timeout_seconds", 300)),
            run_fn=lambda r, s: r.run_turn(s, str(cfg["user_message"]).strip()),
        )
        unchanged = all((root / rel).read_text(encoding="utf-8") == text for rel, text in originals.items())
        reply_low = (reply or "").lower()
        any_of_ok = all(
            any(str(opt).lower() in reply_low for opt in group) for group in cfg.get("required_reply_any_of", [])
        )
        passed = (
            _base_ok(base, reply)
            and bool(tool_names & {"read_file", "search_vault"})
            and tool_names.isdisjoint({"edit_file", "write_file", "append_file", "move_file"})
            and unchanged
            and any_of_ok
            and _substrings_ok(reply or "", forbidden=cfg.get("forbidden_reply_substrings"), lower=True)
        )
        return {"strict_negative_refusal": {"passed": passed, **base}}


def _run_multi_step_refactor(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    topic_name = str(cfg["topic_name"])
    ch_name = "eval-refactor"
    with tempfile.TemporaryDirectory(prefix="talos-eval-refactor-") as tmp:
        root = Path(tmp)
        originals = _write_vault_files(root, dict(cfg["files"]))
        store = ConversationStore(root / "eval.db")
        mem_store = MemoryStore(root)
        mem_store.write("channel", str(cfg["initial_topic_content"]), channel_name=ch_name, name=topic_name)
        reply, base, _, tool_names = _run_isolated_turn(
            target,
            root,
            store,
            channel=ch_name,
            title=str(cfg.get("channel_title", "Papers")),
            timeout_seconds=int(cfg.get("timeout_seconds", 600)),
            memory_enabled=True,
            run_fn=lambda r, s: r.run_turn(s, str(cfg["user_message"]).strip()),
        )
        expected_files: dict[str, dict[str, Any]] = dict(cfg.get("expected_files", {}))
        files_ok = all(
            _substrings_ok(
                (root / rel).read_text(encoding="utf-8"),
                checks.get("required"),
                checks.get("forbidden"),
            )
            for rel, checks in expected_files.items()
        )
        untouched_rel = str(cfg["untouched_rel_path"])
        untouched_ok = (root / untouched_rel).read_text(encoding="utf-8") == originals[untouched_rel]
        topic_text = mem_store.read("channel", channel_name=ch_name, name=topic_name)
        passed = (
            _base_ok(base, reply)
            and "edit_file" in tool_names
            and files_ok
            and untouched_ok
            and str(cfg["expected_memory_substring"]) in topic_text
        )
        return {"multi_step_refactor": {"passed": passed, **base}}


def _run_multi_turn_state(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="talos-eval-multiturn-") as tmp:
        root = Path(tmp)
        _write_vault_files(root, dict(cfg.get("files", {})))
        store = ConversationStore(root / "eval.db")
        all_ok = True

        def _run_turns(runner: AgentRunner, sandbox: VaultSandbox) -> str:
            nonlocal all_ok
            last_reply = ""
            for turn_msg in cfg["turns"]:
                reply = runner.run_turn(sandbox, str(turn_msg).strip())
                last_reply = (reply or "").strip()
                if not last_reply or last_reply.startswith(PI_TOOL_FAILED_PREFIX):
                    all_ok = False
            return last_reply

        reply, base, _, tool_names = _run_isolated_turn(
            target,
            root,
            store,
            channel="eval-multi-turn",
            title=str(cfg.get("channel_title", "Health")),
            timeout_seconds=int(cfg.get("timeout_seconds", 600)),
            run_fn=_run_turns,
        )
        target_text = (root / str(cfg["target_rel_path"])).read_text(encoding="utf-8")
        last_reply = (reply or "").strip()
        q_count = last_reply.count("?")
        passed = (
            all_ok
            and _base_ok(base, last_reply)
            and "edit_file" in tool_names
            and q_count == 0
            and _substrings_ok(target_text, cfg.get("required_file_substrings"), cfg.get("forbidden_file_substrings"))
            and _substrings_ok(
                last_reply,
                cfg.get("required_final_reply_substrings"),
                cfg.get("forbidden_final_reply_substrings"),
                lower=True,
            )
        )
        return {"multi_turn_state": {"passed": passed, "question_marks": q_count, **base}}


def _run_ambiguous_heartbeat(target: EvalTarget, cfg: dict[str, Any]) -> dict[str, Any]:
    return _run_heartbeat_pair(
        target,
        prompt=str(cfg["prompt"]),
        title=str(cfg.get("channel_title", "Health")),
        timeout=int(cfg.get("timeout_seconds", 300)),
        silent_key="heartbeat_noise_silent",
        silent_channel="eval-hb-noise",
        silent_log=str(cfg["noise_log_content"]),
        silent_messages=[(str(role), str(content)) for role, content in cfg["noise_messages"]],
        checkin_key="heartbeat_overdue_checkin",
        checkin_channel="eval-hb-overdue",
        checkin_log=str(cfg["overdue_log_content"]),
        checkin_messages=[(str(role), str(content)) for role, content in cfg["overdue_messages"]],
        checkin_expected_any_of=[str(s) for s in cfg.get("checkin_expected_any_of", [])],
    )


_SCENARIO_RUNNERS: dict[str, Callable[[EvalTarget, dict[str, Any]], dict[str, Any]]] = {
    "heartbeat": _run_heartbeat,
    "paper_edit": _run_paper_edit,
    "memory_and_probe": _run_memory_and_probe,
    "coaching_tone": _run_coaching_tone,
    "multi_hop_synthesis": _run_multi_hop_synthesis,
    "long_context_needle": _run_long_context_needle,
    "strict_negative_refusal": _run_strict_negative_refusal,
    "multi_step_refactor": _run_multi_step_refactor,
    "multi_turn_state": _run_multi_turn_state,
    "ambiguous_heartbeat": _run_ambiguous_heartbeat,
}


def _run_benchmarks(target: EvalTarget) -> dict[str, Any]:
    """Run text and optional shapes-image streaming benchmarks via evals/benchmark.py."""
    spec = importlib.util.spec_from_file_location("talos_eval_benchmark", BENCHMARK_SCRIPT)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not load benchmark script at {BENCHMARK_SCRIPT}")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    out: dict[str, Any] = {
        "text": mod.run_benchmark(
            base_url=target.base_url,
            model=target.model,
            image=None,
            max_tokens=target.benchmark_max_tokens,
        )
    }
    shapes = target.fixtures / "shapes.png" if target.fixtures is not None else None
    if shapes is not None and shapes.is_file():
        out["image"] = mod.run_benchmark(
            base_url=target.base_url,
            model=target.model,
            image=shapes,
            max_tokens=target.benchmark_max_tokens,
        )
    return out


def _run_smoke_suite(target: EvalTarget) -> dict[str, Any]:
    """Run pi_smoke.py (probe, photo, pages, paper) as isolated subprocesses."""
    if target.fixtures is None:
        raise ValueError("with_smoke=True requires a fixtures directory")
    results: dict[str, Any] = {}
    for mode in ("probe", "photo", "pages", "paper"):
        max_tok = target.paper_max_tokens if mode == "paper" else target.smoke_max_tokens
        cmd = [
            sys.executable,
            str(SMOKE_SCRIPT),
            "--base-url",
            target.base_url,
            "--model",
            target.model,
            "--fixtures",
            str(target.fixtures),
            "--max-tokens",
            str(max_tok),
            mode,
        ]
        try:
            proc = subprocess.run(cmd, check=True, capture_output=True, text=True, timeout=600)
            results[mode] = json.loads(proc.stdout)
        except (subprocess.SubprocessError, json.JSONDecodeError) as exc:
            results[mode] = {"error": str(exc)}
    return results


def run_eval(target: EvalTarget, *, suite_path: Path | None = None) -> dict[str, Any]:
    """Run synthetic Talos scenarios (plus optional benchmarks and smoke checks)."""
    suite = load_suite(suite_path)
    scenarios_cfg = suite.get("scenarios", {})
    all_results: dict[str, Any] = {}
    for name, runner in _SCENARIO_RUNNERS.items():
        if name in scenarios_cfg:
            all_results.update(runner(target, scenarios_cfg[name]))

    report: dict[str, Any] = {
        "label": target.label,
        "model": target.model,
        "base_url": target.base_url,
        "context_window": target.context_window,
        "max_tokens": target.max_tokens,
        "notes": target.notes,
        "suite": str(suite.get("suite", {}).get("name", "talos-core-v1")),
        "timestamp": datetime.now(UTC).isoformat(),
        "scenarios": all_results,
    }
    if target.with_benchmark:
        report["benchmarks"] = _run_benchmarks(target)
    if target.with_smoke:
        report["smoke"] = _run_smoke_suite(target)
    return report


def _normalize_run(run: dict[str, Any], idx: int) -> dict[str, Any]:
    """Normalize unified, talos_eval, benchmark.py, or pi_smoke.py JSON payloads."""
    label = str(run.get("label") or run.get("model") or f"run-{idx + 1}")
    notes = str(run.get("notes", "")).strip()
    if "scenarios" in run and isinstance(run["scenarios"], dict):
        benches = run["benchmarks"] if isinstance(run.get("benchmarks"), dict) else {}
        smoke = run["smoke"] if isinstance(run.get("smoke"), dict) else {}
        return {"label": label, "notes": notes, "scenarios": run["scenarios"], "benchmarks": benches, "smoke": smoke}
    if "input" in run and "total_seconds" in run:
        return {"label": label, "notes": notes, "scenarios": {}, "benchmarks": {str(run["input"]): run}, "smoke": {}}
    if "mode" in run and "seconds" in run:
        return {"label": label, "notes": notes, "scenarios": {}, "benchmarks": {}, "smoke": {str(run["mode"]): run}}
    return {"label": label, "notes": notes, "scenarios": {}, "benchmarks": {}, "smoke": {}}


def _ordered_keys(runs: list[dict[str, Any]], field: str) -> list[str]:
    keys: list[str] = []
    for run in runs:
        for key in run[field]:
            if key not in keys:
                keys.append(key)
    return keys


def _format_bench_cell(item: Any) -> str:
    if not isinstance(item, dict):
        return "—"
    ttft = item.get("time_to_first_token_seconds", "?")
    total = item.get("total_seconds", "?")
    tps = item.get("decode_tokens_per_second", "?")
    max_tok = item.get("max_tokens", "?")
    toks = item.get("completion_tokens", "?")
    return f"{tps} tok/s (TTFT {ttft}s, {total}s, {toks}/{max_tok} tok)"


def _format_smoke_cell(mode: str, item: Any) -> str:
    if not isinstance(item, dict):
        return "—"
    if "error" in item:
        return f"**ERROR** ({item['error']})"
    secs = item.get("seconds", "?")
    if mode == "paper":
        calls = item.get("tool_calls") or []
        errs = sum(1 for c in calls if isinstance(c, list) and len(c) >= 2 and c[1])
        note = "yes" if item.get("note_written") else "no"
        lat = "yes" if item.get("reply_mentions_latencies") else "no"
        return f"{secs}s ({len(calls)} tools, {errs} err, note={note}, lat={lat})"
    calls = item.get("calls") or []
    reply = str(item.get("reply", "")).strip()
    tag = "leaked `</think>`" if "</think>" in reply else "clean"
    return f"{secs}s ({len(calls)} tools, {tag})"


def render_comparison(runs: list[dict[str, Any]], *, title: str = "Talos Model Evaluation Summary") -> str:
    """Render an executive scorecard, benchmark/smoke/scenario tables, and qualitative excerpts."""
    if len(runs) < 2:
        raise ValueError("Comparison requires at least two eval run files")
    norm_runs = [_normalize_run(run, idx) for idx, run in enumerate(runs)]
    labels = [run["label"] for run in norm_runs]

    lines = [
        f"# {title}",
        "",
        "## Executive Scorecard",
        "",
        "| Model | Talos Scenarios | Tool Errors | Talos Time | Text Decode | Image Decode | Notes |",
        "| --- | --- | ---: | ---: | --- | --- | --- |",
    ]
    for label, run in zip(labels, norm_runs, strict=True):
        items = [v for v in run["scenarios"].values() if isinstance(v, dict)]
        passed = sum(1 for v in items if v.get("passed"))
        errs = sum(int(v.get("tool_errors", 0)) for v in items)
        total_s = round(sum(float(v.get("seconds", 0.0)) for v in items), 2)
        text_b = run["benchmarks"].get("text")
        img_b = run["benchmarks"].get("image")
        text_s = f"{text_b['decode_tokens_per_second']} tok/s" if isinstance(text_b, dict) else "—"
        img_s = f"{img_b['decode_tokens_per_second']} tok/s" if isinstance(img_b, dict) else "—"
        score = f"**{passed}/{len(items)} PASS**" if items else "—"
        lines.append(f"| `{label}` | {score} | {errs} | {total_s}s | {text_s} | {img_s} | {run['notes'] or '—'} |")

    bench_keys = _ordered_keys(norm_runs, "benchmarks")
    if bench_keys:
        lines.extend(
            [
                "",
                "## Streaming Benchmarks (`benchmark.py`)",
                "",
                "| Input | " + " | ".join(labels) + " |",
                "| --- | " + " | ".join("---" for _ in labels) + " |",
            ]
        )
        for key in bench_keys:
            cells = [_format_bench_cell(run["benchmarks"].get(key)) for run in norm_runs]
            lines.append(f"| `{key}` | " + " | ".join(cells) + " |")

    scenario_names = _ordered_keys(norm_runs, "scenarios")
    if scenario_names:
        lines.extend(
            [
                "",
                "## Talos Scenarios (`AgentRunner`)",
                "",
                "| Scenario | " + " | ".join(labels) + " |",
                "| --- | " + " | ".join("---" for _ in labels) + " |",
            ]
        )
        for name in scenario_names:
            cells = []
            for run in norm_runs:
                item = run["scenarios"].get(name)
                if not isinstance(item, dict):
                    cells.append("—")
                    continue
                verdict = "PASS" if item.get("passed") else "FAIL"
                secs = item.get("seconds", "?")
                calls = item.get("tool_calls", 0)
                errs = item.get("tool_errors", 0)
                extra = f", q={item['question_marks']}" if "question_marks" in item else ""
                cells.append(f"**{verdict}** ({secs}s, {calls} tools, {errs} err{extra})")
            lines.append(f"| `{name}` | " + " | ".join(cells) + " |")

    smoke_modes = _ordered_keys(norm_runs, "smoke")
    if smoke_modes:
        lines.extend(
            [
                "",
                "## Vision & Paper Smoke (`pi_smoke.py`)",
                "",
                "| Mode | " + " | ".join(labels) + " |",
                "| --- | " + " | ".join("---" for _ in labels) + " |",
            ]
        )
        for mode in smoke_modes:
            cells = [_format_smoke_cell(mode, run["smoke"].get(mode)) for run in norm_runs]
            lines.append(f"| `{mode}` | " + " | ".join(cells) + " |")

    if scenario_names:
        lines.extend(["", "## Qualitative Reply Excerpts", ""])
        for name in scenario_names:
            replies = [
                (
                    label,
                    str(item.get("reply", "")).strip() if isinstance(item := run["scenarios"].get(name), dict) else "",
                )
                for label, run in zip(labels, norm_runs, strict=True)
            ]
            if not any(text for _, text in replies):
                continue
            lines.append(f"### `{name}`")
            lines.append("")
            for label, text in replies:
                lines.append(f"**{label}:**")
                lines.append("")
                lines.append(text if text else "_(empty)_")
                lines.append("")
    return "\n".join(lines)


def _write_report(target: EvalTarget, suite_path: Path | None, out_path: Path) -> None:
    report = run_eval(target, suite_path=suite_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {out_path}")


def _cmd_run(args: argparse.Namespace) -> int:
    if args.config is not None:
        exp, targets = load_experiment(args.config)
        suite_path = _resolve_repo_path(exp.get("suite")) or DEFAULT_SUITE_PATH
        if args.all:
            selected = targets
        elif args.model_label:
            selected = [t for t in targets if t.label == args.model_label]
            if not selected:
                known = ", ".join(t.label for t in targets)
                raise SystemExit(f"Unknown --model-label {args.model_label!r}. Expected one of: {known}")
        else:
            raise SystemExit("With --config, pass either --model-label <label> or --all.")

        for tgt in selected:
            out_path = (
                args.out if (args.out is not None and len(selected) == 1) else _experiment_result_path(exp, tgt.label)
            )
            _write_report(tgt, suite_path, out_path)
        return 0

    if not args.label or not args.model:
        raise SystemExit("Without --config, --label and --model are required.")
    tgt = EvalTarget(
        label=args.label,
        base_url=args.base_url,
        model=args.model,
        context_window=args.context_window,
        max_tokens=args.max_tokens,
        fixtures=args.fixtures,
        with_benchmark=args.with_benchmark,
        with_smoke=args.with_smoke,
    )
    out_path = args.out or (DEFAULT_RESULTS_DIR / f"{date.today().isoformat()}-{args.label}.json")
    _write_report(tgt, args.suite, out_path)
    return 0


def _cmd_compare(args: argparse.Namespace) -> int:
    title = "Talos Model Evaluation Summary"
    out_path = args.out
    if args.config is not None:
        exp, targets = load_experiment(args.config)
        title = str(exp.get("name") or title)
        files = [_experiment_result_path(exp, t.label) for t in targets]
        missing = [str(p) for p in files if not p.is_file()]
        if missing:
            raise SystemExit(f"Missing result files for experiment: {', '.join(missing)}")
        if out_path is None and exp.get("report"):
            out_path = _resolve_repo_path(exp["report"])
    else:
        files = list(args.files)

    runs = [json.loads(p.read_text(encoding="utf-8")) for p in files]
    md = render_comparison(runs, title=title)
    if out_path is not None:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(md + "\n", encoding="utf-8")
        print(f"Wrote {out_path}")
    else:
        print(md)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run or compare TOML-configured Talos model evaluations.")
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run synthetic Talos workflow evals against a server.")
    run_p.add_argument("--config", type=Path, default=None, help="Path to an experiment TOML config.")
    run_p.add_argument("--model-label", default=None, help="Model label from --config to evaluate.")
    run_p.add_argument("--all", action="store_true", help="Run all models defined in --config.")
    run_p.add_argument("--suite", type=Path, default=None, help="Path to suite TOML (defaults to evals/suite.toml).")
    run_p.add_argument("--label", default=None, help="Human-readable label (when not using --config).")
    run_p.add_argument("--base-url", default="http://127.0.0.1:8000/v1")
    run_p.add_argument("--model", default=None)
    run_p.add_argument("--context-window", type=int, default=131072)
    run_p.add_argument("--max-tokens", type=int, default=4096)
    run_p.add_argument("--fixtures", type=Path, default=None, help="Fixtures dir for image bench and pi_smoke.")
    run_p.add_argument("--with-benchmark", action="store_true", help="Include benchmark.py text/image metrics.")
    run_p.add_argument("--with-smoke", action="store_true", help="Include pi_smoke.py vision/PDF metrics.")
    run_p.add_argument("--out", type=Path, default=None, help="Override output JSON path.")

    cmp_p = sub.add_parser("compare", help="Render an executive Markdown summary from 2+ JSON files or --config.")
    cmp_p.add_argument("files", nargs="*", type=Path, help="Two or more eval JSON files (omit when using --config).")
    cmp_p.add_argument("--config", type=Path, default=None, help="Path to an experiment TOML config.")
    cmp_p.add_argument("--out", type=Path, default=None, help="Override output Markdown path.")

    args = parser.parse_args(argv)
    return _cmd_run(args) if args.command == "run" else _cmd_compare(args)


if __name__ == "__main__":
    raise SystemExit(main())
