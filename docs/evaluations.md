# Talos Model Evaluations

Talos includes a TOML-driven evaluation suite to compare local or remote OpenAI-compatible models side by side before changing a live deployment. All evaluations run against isolated temporary vaults with synthetic fixtures — never against live user data, private vaults, or production databases.

## What Talos Evaluates

Each model run produces one self-contained JSON bundle covering up to three layers:

1. **Streaming Speed Benchmarks (`evals/benchmark.py`)**
   - Measures text and image (`shapes.png`) time to first token (TTFT), total duration, decode rate (`tok/s`), and reasoning-vs-content character split.
   - Captures TTFT from the first `reasoning_content`, `reasoning`, or `content` delta so thinking-native models are timed accurately.
2. **Talos Core & Hard Workflows (`devtools/talos_eval.py` + `evals/suite.toml` / `evals/suite-hard.toml`)**
   Runs 5 core `AgentRunner` scenarios (`evals/suite.toml`) or 12 scenarios (`evals/suite-hard.toml`) through Talos's real Pi tool broker and SQLite trace store:
   - **`heartbeat_silent`:** Today's log exists and the user just checked in. Passes only if `run_heartbeat` returns `None`, trace status is `completed`, and an assistant `pi_message_end` event ends with `[SILENT]` (preventing empty-budget false passes).
   - **`heartbeat_checkin`:** No log today and the user felt unwell 16 hours ago. Passes only if the model emits a clean check-in reply (`completed`, no raw `[CHECK-IN]`/`[SILENT]` markers, and no echoed `[BACKGROUND HEARTBEAT CHECK-IN]` prompt).
   - **`paper_edit`:** Pre-populated notes in `Papers/Others/`. Passes only if `read_file` and `edit_file` both execute with `0` tool errors, the target note contains the requested wikilink, and existing content remains intact.
   - **`memory_and_probe`:** Missing daily log + existing channel memory topic (`papers-catalog`). Passes only if `read_file` and `memory_read` execute with `0` tool errors and the requested entry is appended to channel memory.
   - **`coaching_tone`:** Short post-run update asking for no questions. Passes on a clean `completed` reply with `0` tool errors, and records `question_marks` and `trailing_question` for qualitative review.
   - **Hard suite additions (`evals/suite-hard.toml`):** `multi_hop_synthesis` (resolve a contradiction across 5 notes and edit the summary), `long_context_needle` (3-fact arithmetic across a ~32K-token log), `strict_negative_refusal` (verify a false precondition and leave files untouched), `multi_step_refactor` (edit 2 notes, preserve frontmatter/archive, append channel memory), `multi_turn_state` (3-turn update with constraint reversal and `q=0`), and `ambiguous_heartbeat` (`heartbeat_noise_silent` + `heartbeat_overdue_checkin`).
3. **Vision & Paper Pipeline Smoke (`evals/pi_smoke.py`)**
   - `probe` (synthetic tool call returning `ORANGE-73`; flags `</think>` leakage).
   - `photo` (synthetic `shapes.png` description).
   - `pages` (2-page raster PDF via `view_paper_pages` with coverage check).
   - `paper` (3-page synthetic technical PDF with chart, table, and vault note; records tool calls, errors, latency accuracy, and whether a note was written).

## Repository Layout

```text
evals/
  README.md                                    # Quickstart
  suite.toml                                   # Core 5-scenario synthetic suite
  suite-hard.toml                              # Hard 12-scenario synthetic suite
  benchmark.py                                 # Streaming speed benchmark helper
  pi_smoke.py                                  # Vision & paper pipeline smoke helper
  fixtures/                                    # Synthetic images and PDFs
  experiments/
    <date>-<experiment>.toml                   # Experiment config: models, endpoints, limits, report path
  results/
    <date>-<model-label>.json                  # Unified per-model JSON result bundles
  reports/
    <date>-<experiment>.md                     # Generated Executive Scorecard and side-by-side excerpts
```

## Configuring an Experiment (TOML)

Create a new file under `evals/experiments/<YYYY-MM-DD>-<name>.toml`. Every `[defaults]` key can be overridden per `[[models]]` entry:

```toml
[experiment]
name = "2026-12-10-local-model-comparison"
description = "Compare baseline against candidate local models"
suite = "evals/suite.toml"
results_dir = "evals/results"
report = "evals/reports/2026-12-10-local-model-comparison.md"
date_prefix = "2026-12-10"

[defaults]
base_url = "http://127.0.0.1:8000/v1"
context_window = 131072
max_tokens = 4096
benchmark_max_tokens = 1024
smoke_max_tokens = 2048
paper_max_tokens = 4096
fixtures = "evals/fixtures"
with_benchmark = true
with_smoke = true

[[models]]
label = "baseline-model"
model = "model-a"
context_window = 65536
notes = "Baseline server notes"

[[models]]
label = "candidate-model"
model = "model-b"
notes = "Candidate server notes"
```

## Running Evaluations

### Local / Direct (`uv`)

Run one model from an experiment config:

```sh
uv run python devtools/talos_eval.py run \
  --config evals/experiments/<name>.toml \
  --model-label <label>
```

If all configured endpoints are live at once (for example, different ports or hosted APIs), run every model in one command:

```sh
uv run python devtools/talos_eval.py run \
  --config evals/experiments/<name>.toml --all
```

### Generating a Summary Report

Generate the report defined in an experiment config:

```sh
uv run python devtools/talos_eval.py compare \
  --config evals/experiments/<name>.toml
```

Or compare any two or more saved JSON files directly (including standalone `benchmark.py` or `pi_smoke.py` outputs):

```sh
uv run python devtools/talos_eval.py compare \
  evals/results/<run-a>.json \
  evals/results/<run-b>.json \
  --out evals/reports/<custom-report>.md
```

## Reading Results & Best Practices

Each generated report includes:

1. **Executive Scorecard:** Overall Talos pass rate, tool errors, total Talos latency, text/image decode speeds, and hardware/config notes.
2. **Streaming Benchmarks, Talos Scenarios, and Vision/Paper Smoke tables:** Per-task timing, tool counts, and pass/fail verdicts.
3. **Qualitative Reply Excerpts:** Side-by-side replies so a human can judge tone, conciseness, and defects (such as prompt echoing or `</think>` leakage) in minutes.

**Guidelines for trustworthy comparisons:**
- Match `context_window`, `max_tokens`, and `benchmark_max_tokens` across models whenever hardware permits; document any differences in `notes`.
- Treat single-run timings as directional rather than statistical averages.
- Review qualitative excerpts alongside pass/fail counts before approving any live cutover.
- **Privacy:** Keep `evals/` 100% synthetic. Never paste real vault notes, Telegram messages, API keys, or personal home paths into `evals/suite.toml`, experiment configs, results, or reports.

## Extending the Suite

- **Adjust prompts or fixtures:** Edit `evals/suite.toml` (use `{today}` for date-sensitive filenames so runs stay repeatable on any date).
- **Add a new scenario:** Add its TOML section in `evals/suite.toml`, implement a `_run_<name>(target, cfg)` function in [devtools/talos_eval.py](../devtools/talos_eval.py) using `_run_isolated_turn`, register it in `_SCENARIO_RUNNERS`, and add a unit test in [tests/test_talos_eval.py](../tests/test_talos_eval.py).

## Related Documentation

- [evals/README.md](../evals/README.md) — Quickstart and directory layout.
