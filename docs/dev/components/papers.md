# Papers & Zotero

## Overview

`src/talos/papers/` implements Talos's end-to-end academic paper workflow: detecting paper inputs (URLs, DOIs, arXiv/Zotero links, or uploaded Telegram PDFs), acquiring PDFs safely with SSRF protection, syncing Zotero group libraries incrementally into the vault, inspecting PDFs via high-detail multimodal models, Poppler text extraction, or Pi's `pdfvision` broker, and tracking durable channel-scoped paper jobs and review checkpoints in SQLite.

## Module & File Map

| File | Responsibility | Key Symbols |
| --- | --- | --- |
| `src/talos/papers/pipeline.py` | Python-owned paper acquisition, optional separate-model analysis, and turn orchestration | `acquire_paper_job`, `analyze_paper`, `PaperTurnContext`, `prepare_paper_turn` |
| `src/talos/papers/metadata.py` | Paper input detection (PDF, arXiv, DOI, URL) and external metadata resolvers (arXiv, Crossref, HTML) | `PaperInput`, `detect_paper_input`, `_resolve_metadata` |
| `src/talos/papers/publish.py` | Vault Markdown frontmatter, tag extraction, managed note merging, and idempotent review publication | `publish_paper_review` |
| `src/talos/papers/download.py` | SSRF-safe HTTPS PDF acquisition pinning validated public IP addresses; `citation_pdf_url` discovery | `safe_get`, `acquire_pdf`, `save_pdf` |
| `src/talos/papers/reader.py` | Size-bounded PDF reader (49 MiB cap) and Poppler `pdftotext` page extraction | `read_model_pdf`, `extract_pdf_pages` |
| `src/talos/papers/text.py` | Page-addressable extracted text reader for Pi paper reviews | `read_paper_text` |
| `src/talos/papers/pdfvision.py` | Scoped, bounded PDF page-image inspection for Pi's tool broker | `paper_digest`, `inspect_page`, `inspect_pages` |
| `src/talos/papers/session.py` | Per-turn Pi paper state enforcing distinct-source lookup limits and checkpoint/write budget reservations | `PaperSession` |
| `src/talos/papers/tools.py` | Pi paper-review prompt and tool definitions (`view_paper_pages`, `paper_text`, `view_paper_page`) | Pi paper tool schema definitions |
| `src/talos/papers/jobs.py` | Durable channel-scoped paper job & receipt store (`paper_jobs`, `paper_job_receipts`) | `PaperJobs` |
| `src/talos/papers/progress.py` | Durable channel-scoped review checkpoints (`paper_review_pages`, `paper_review_text`) | `PaperProgress` |
| `src/talos/papers/zotero.py` | Zotero REST API client and locally synced / Zotero-hosted PDF attachment locator | `ZOTERO_API_BASE`, `ZoteroClient`, `find_zotero_pdf` |
| `src/talos/papers/zotero_sync.py` | Incremental Zotero group library sync to vault notes with managed-section updates & backoff | `sync_library`, `fetch_incremental_items`, `download_attachment`, `update_managed_section`, `ZoteroBackoff`, `check_backoff` |

## How It Works (Flow & Architecture)

```mermaid
flowchart LR
    IN["Telegram URL / DOI / PDF<br/>or Zotero Item"] --> DET["detect_paper_input<br/>(metadata.py)"]
    DET --> ACQ["acquire_paper_job<br/>(pipeline.py / download.py / zotero.py)"]
    ACQ --> PDF["Vault DataLake/Papers/<sha256>.pdf"]
    PDF --> ROUTE{"Analysis Path"}
    ROUTE -->|"paper_analysis_model"| AN["analyze_paper<br/>(OpenAI / Google / Anthropic)"]
    ROUTE -->|"Pi broker"| SES["PaperSession<br/>(pdfvision.py + text.py)"]
    AN --> PUB["publish_paper_review<br/>(publish.py -> vault note + Zotero)"]
    SES --> PUB
```

1. **Intake & Acquisition (`metadata.py`, `pipeline.py`, `download.py`, `zotero.py`)**: On paper-enabled channels, `prepare_paper_turn` runs `detect_paper_input` and `acquire_paper_job`. Open-access URLs are fetched via `safe_get` (which resolves DNS, validates public IPs, and pins the connection via `_PinnedHTTPSConnection` / `_PinnedHTTPConnection` across redirects) and saved by SHA-256 under `DataLake/Papers/`.
2. **Inspection & Analysis**:
   - **Dedicated analysis model**: If `paper_analysis_model` is set in `channel.yaml`, `analyze_paper` sends the paper to the configured provider (`openai`, `google`, or `anthropic`) with optional `paper_analysis_reasoning`.
   - **Pi session (`session.py`, `pdfvision.py`, `text.py`, `tools.py`)**: `PaperSession` exposes `view_paper_page`, `view_paper_pages`, and `paper_text` over the MCP broker, tracking page coverage in `PaperProgress`.
3. **Durable State (`jobs.py`, `progress.py`)**: `PaperJobs` records job lifecycle and vault write receipts (`paper_jobs`, `paper_job_receipts`); `PaperProgress` checkpoints inspected pages and extracted text (`paper_review_pages`, `paper_review_text`).
4. **Zotero Sync (`zotero_sync.py`)**: `sync_library` polls Zotero group libraries incrementally using `zotero_sync_versions` and `zotero_sync_items`, updating only the managed section of vault notes (`update_managed_section`) so user notes and ratings are preserved.

## Configuration & Interfaces

- **`config.toml`**: `[zotero].poll_interval_minutes`.
- **`channel.yaml`**: `zotero_group_id`, `max_tool_steps` (default `40` when Zotero is enabled), `paper_analysis_provider` (`openai` | `google` | `anthropic`), `paper_analysis_model`, `paper_analysis_reasoning`.
- **Environment variables**: `ZOTERO_API_KEY`, plus provider keys (`OPENAI_API_KEY`, `GEMINI_API_KEY`, `ANTHROPIC_API_KEY`) when using separate analysis providers.
- **Host dependency**: Poppler (`pdftotext` / `pdftoppm`) is required for local text extraction and page rendering.

## Invariants, Security & Gotchas

- **SSRF protection**: `download.py` rejects private/loopback/link-local IPs and pins the validated IP on every redirect hop.
- **No silent truncation**: Oversized PDFs (>49 MiB) or Poppler extractions (>8 MiB or >120s) fail explicitly rather than returning partial text silently; incomplete inspections must be labeled provisional.
- **Pi lookup & write budget**: Pi paper turns allow at most 8 distinct source lookups (duplicate lookups on the same source are rejected) and reserve 25% of the tool-call limit (up to 8 calls) for checkpoints and writes.
- **User rating protection**: `VaultSandbox._protect_paper_ratings` and `update_managed_section` ensure automated syncs and reviews do not clobber user-authored ratings or commentary.

## Testing & Related Docs

```bash
uv run pytest tests/test_paper_download.py tests/test_paper_jobs.py \
  tests/test_paper_pipeline.py tests/test_paper_progress.py \
  tests/test_paper_providers.py tests/test_paper_ratings.py \
  tests/test_paper_reader.py tests/test_paper_session.py \
  tests/test_paper_text.py tests/test_pdfvision.py \
  tests/test_zotero_duplicates.py tests/test_zotero_incremental.py \
  tests/test_zotero_sync.py --no-cov
```

- Related docs: [Paper PDF Workflow](../../paper-pdf-workflow.md), [Agent Backends](backends.md), [CLI](cli.md).
