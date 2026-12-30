# Talos Evaluations

Synthetic-only evaluation configs, results, and side-by-side summary reports for Talos models. Never commit private vault data or real user logs here. For the full methodology, pass/fail criteria, and TOML schema reference, see [docs/evaluations.md](../docs/evaluations.md).

## Directory layout

- `suite.toml` — shared synthetic scenarios, prompts, fixtures, and expectations.
- `suite-hard.toml` — extended 12-scenario synthetic evaluation suite.
- `benchmark.py` — streaming Chat Completions latency and decode-rate helper.
- `pi_smoke.py` — synthetic Pi vision and paper-pipeline smoke runner.
- `fixtures/` — synthetic images and PDFs used by `benchmark.py` and `pi_smoke.py`.
- `experiments/<name>.toml` — experiment configs listing models, endpoints, context/token limits, and report output paths.
- `results/<date>-<label>.json` — unified per-model JSON bundles (benchmarks, Talos workflows, and vision/PDF smoke metrics).
- `reports/<name>.md` — generated executive scorecards and side-by-side reply excerpts.

## Quickstart

1. Create an experiment config under `evals/experiments/<name>.toml` (see [docs/evaluations.md](../docs/evaluations.md) for the TOML schema).
2. Run one model against your active OpenAI-compatible server:

   ```sh
   uv run python devtools/talos_eval.py run \
     --config evals/experiments/<name>.toml \
     --model-label <model-label>
   ```

3. Generate the side-by-side summary report:

   ```sh
   uv run python devtools/talos_eval.py compare \
     --config evals/experiments/<name>.toml
   ```
