# AGENTS.md — Repository Engineering & No-Slop Protocol

## Core Mandate
Optimize for **human comprehension, minimal diffs, and root-cause fixes**—not lines of code generated. Treat human review attention as the scarcest resource.

## Mechanical Guardrails (Mandatory Before Handoff)
Run these commands and resolve all errors before concluding any task:
- **Full Check (Recommended):** `make check` (runs `codespell`, `ruff check`, `ruff format --check`, `ty check`, `yamllint`, and `pytest` with 100% branch coverage)
- **Format & Lint:** `make format` (or `uv run ruff check --fix src tests devtools && uv run ruff format src tests devtools`)
- **Lint & Typecheck:** `make lint` (or `uv run ty check` for typechecking alone)
- **Targeted Tests:** `uv run pytest path/to/test.py` (pass `--no-cov` during fast iteration, as default `addopts` enforces 100% branch coverage across `talos`)

## Architectural & Anti-Slop Boundaries
- **Subtraction over addition:** Prefer deleting dead code or simplifying existing modules over adding new abstractions, wrapper classes, or helper files.
- **No silent workarounds:** Fix broken upstream logic rather than masking failures with broad `try/except`, fallback defaults, or type suppressions (`# type: ignore`).
- **Explore before writing:** Read existing module patterns and shared utilities before introducing new ones. Zero speculative features.
- **Dependency freeze:** Never add new packages to `pyproject.toml` without explicit human approval. When approved, use `uv add` (or `uv add --dev`) and commit `uv.lock`.
- **Two-strike rule:** If a mistake or lint failure occurs twice, propose a concrete rule addition to this file or a deterministic linter/test guardrail.

## Execution & Handoff Protocol
1. **Plan First (Non-Trivial Tasks):** For multi-file or architectural changes, output a 3–5 bullet plan (what changes, what gets deleted, key trade-offs) and wait for approval before writing code.
2. **Handoff Summary (<= 5 Bullets):**
   - **Intent / Root Cause:** What was actually broken or needed.
   - **Changes:** Exact files modified/deleted and why.
   - **Verification:** Commands run and pass status.
   - **Human Review Focus:** Specific high-stakes logic, edge cases, or assumptions requiring human judgment.

## Human Communication (ASD-STE100)
Write all human-facing prose (plans, status updates, handoff summaries, and explanations) in **ASD-STE100 (Simplified Technical English)**:
- **Sentence length:** Keep instructions to <= 20 words and descriptions to <= 25 words. Put one idea in each sentence.
- **Active voice & simple verbs:** Use active voice and simple tenses (imperative for steps; simple present, past, or future for facts). Replace weak verb phrases with direct verbs (`check`, not `perform a check`).
- **Noun clusters:** Limit noun clusters to <= 3 words.
- **Consistent, plain words:** Use one word for one meaning. Avoid idioms, filler, and vague pronouns (`this`, `it`). Use plain terms (`use`, `start`, `stop`, `before`, `if`).
- **Lists:** Use a vertical list for 3 or more items.
- **Technical exemptions:** Code identifiers, file paths, CLI commands, and verbatim error/spec quotes are Technical Names and do not change.

## Diagnostics & Local Logs
- **Execution traces (`talos.db`):** Inspect read-only with `talos traces list --db <path> --status error --limit 10` and `talos traces show <trace_id> --db <path> --full`. Never copy a live WAL database with `cp`.
- **Inference health:** If using a local OpenAI-compatible server on `127.0.0.1:8000`, verify with `curl --fail-with-body http://127.0.0.1:8000/health` and `/v1/models`.
- **Privacy:** Traces and logs are unredacted; never paste secrets or private user data into commits, PRs, or repo docs.
- **Runbooks:** See `docs/dev/components/storage-and-tracing.md` for tracing and storage details.

## Project Layout & Repo Notes
- Application code lives in `src/talos`, tests in `tests`, and development utilities in `devtools`.
- Run `make build` (`uv build`) to build distributions.
- CI workflows live in `.github/workflows/` (`ci.yml` and `publish.yml`).
- Versions come from Git tags via `uv-dynamic-versioning`; see `publishing.md` before creating a release.
